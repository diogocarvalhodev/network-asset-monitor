import asyncio
import logging
import os
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Event
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from app.checks.policy import CheckKind
from app.checks.result import CheckOutcome
from app.checks.runner import CheckRunner
from app.db.queue import ApplyResult, Claim, IncidentEvent
from app.notify import webhook
from app.notify.webhook import Notifier, WebhookSender
from app.worker import __main__ as entry
from app.worker import loop
from app.worker.metrics import WorkerMetrics


def new_claim(asset_id: int) -> Claim:
    return Claim(asset_id, uuid4(), "http", f"https://asset-{asset_id}.invalid", 1000)


def test_worker_retries_database_and_fills_free_slots(monkeypatch, caplog):
    engine = Mock(spec=Engine)
    first, second, third = (new_claim(asset_id) for asset_id in range(1, 4))
    claim_calls = []
    applied = []

    def claim_due(engine, limit):
        claim_calls.append(limit)
        return_value = {
            2: [first, second],
            3: [third],
        }.get(len(claim_calls))
        if len(claim_calls) == 1:
            raise SQLAlchemyError("synthetic database error details")
        assert return_value is not None
        return return_value

    def apply_result(engine, claim, outcome):
        applied.append(claim.asset_id)
        return ApplyResult(True)

    async def scenario(database_executor):
        stop = asyncio.Event()
        third_started = asyncio.Event()

        async def check(kind, target, timeout_ms):
            if target == first.target:
                raise RuntimeError("synthetic check error details")
            if target == second.target:
                await third_started.wait()
            else:
                stop.set()
                third_started.set()
            return CheckOutcome(True, latency_ms=1)

        runner = Mock(spec=CheckRunner)
        runner.run = AsyncMock(side_effect=check)
        monkeypatch.setattr(loop, "claim_due", claim_due)
        monkeypatch.setattr(loop, "apply_result", apply_result)
        await asyncio.wait_for(
            loop.run_worker(engine, runner, 2, 0.01, stop, database_executor, WorkerMetrics()),
            timeout=5,
        )

    with ThreadPoolExecutor(max_workers=3) as executor:
        asyncio.run(scenario(executor))
    assert claim_calls == [2, 2, 1]
    assert sorted(applied) == [2, 3]
    assert "code=claim_database_error" in caplog.text
    assert "asset_id=1 code=check_unexpected" in caplog.text
    assert "synthetic" not in caplog.text and ".invalid" not in caplog.text


def test_shutdown_cancels_unfinished_check(monkeypatch):
    engine = Mock(spec=Engine)
    claim = new_claim(1)
    applied = Mock()
    claims = Mock(return_value=[claim])
    monkeypatch.setattr(loop, "SHUTDOWN_TIMEOUT_S", 0)
    monkeypatch.setattr(loop, "apply_result", applied)
    monkeypatch.setattr(loop, "claim_due", claims)

    async def scenario(database_executor):
        stop = asyncio.Event()
        cancelled = asyncio.Event()

        async def check(kind, target, timeout_ms):
            stop.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        runner = Mock(spec=CheckRunner)
        runner.run = AsyncMock(side_effect=check)
        await asyncio.wait_for(
            loop.run_worker(engine, runner, 1, 60, stop, database_executor, WorkerMetrics()),
            timeout=5,
        )
        assert cancelled.is_set()

    with ThreadPoolExecutor(max_workers=2) as executor:
        asyncio.run(scenario(executor))
    claims.assert_called_once_with(engine, 1)
    applied.assert_not_called()


def test_application_database_failure_is_logged_without_details(monkeypatch, caplog):
    engine = Mock(spec=Engine)
    runner = Mock(spec=CheckRunner)
    runner.run = AsyncMock(return_value=CheckOutcome(True))
    monkeypatch.setattr(
        loop, "apply_result", Mock(side_effect=SQLAlchemyError("synthetic database error"))
    )
    metrics = WorkerMetrics()
    with ThreadPoolExecutor(max_workers=2) as executor:
        asyncio.run(loop.check_one(engine, runner, new_claim(1), executor, metrics))
    assert (
        metrics.registry.get_sample_value(
            "netmon_checks_total", {"kind": "http", "result": "success"}
        )
        == 1
    )
    assert "asset_id=1 code=apply_database_error" in caplog.text
    assert "synthetic" not in caplog.text and ".invalid" not in caplog.text


def test_discarded_result_is_logged(monkeypatch, caplog):
    engine = Mock(spec=Engine)
    runner = Mock(spec=CheckRunner)
    runner.run = AsyncMock(return_value=CheckOutcome(True))
    monkeypatch.setattr(loop, "apply_result", Mock(return_value=ApplyResult(False)))
    with caplog.at_level(logging.INFO, logger=loop.__name__):
        with ThreadPoolExecutor(max_workers=2) as executor:
            asyncio.run(loop.check_one(engine, runner, new_claim(1), executor, WorkerMetrics()))
    assert "asset_id=1 code=discarded" in caplog.text


def test_entrypoint_handles_sigterm_and_keeps_library_logs_private():
    # Use the real signal handler in an isolated process, with no network or database access.
    script = """
import asyncio
import logging
import signal
from app.worker import __main__ as entry

async def observe_shutdown(
    engine, runner, concurrency, poll_interval_s, stop, database_executor, metrics, notifier
):
    assert concurrency == 3 and poll_interval_s == 2
    logging.getLogger("httpx").info("synthetic target details")
    logging.getLogger("sqlalchemy.pool").critical("synthetic database details")
    logging.getLogger("app.worker.loop").info("asset_id=1 code=ok")
    signal.raise_signal(signal.SIGTERM)
    await asyncio.wait_for(stop.wait(), timeout=2)
    print("stopped")

from unittest.mock import Mock
entry.start_http_server = lambda *args, **kwargs: (Mock(), Mock())
entry.run_worker = observe_shutdown
entry.main()
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=os.environ
        | {
            "DATABASE_URL": "postgresql+psycopg://demo:demo_password@localhost:5432/netmon",
            "ALLOWED_PRIVATE_NETWORKS": "",
            "WORKER_CONCURRENCY": "3",
            "WORKER_POLL_INTERVAL_S": "2",
            "WEBHOOK_URL": "",
            "WORKER_METRICS_PORT": "9100",
        },
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 0, result.stderr
    assert "stopped" in result.stdout
    assert "asset_id=1 code=ok" in result.stderr
    assert "synthetic" not in result.stderr


def test_entrypoint_enables_webhook_with_isolated_dns_executor(monkeypatch):
    monkeypatch.setenv(
        "DATABASE_URL", "postgresql+psycopg://demo:demo_password@localhost:5432/netmon"
    )
    monkeypatch.setenv("ALLOWED_PRIVATE_NETWORKS", "10.20.0.0/24")
    monkeypatch.setenv("WORKER_CONCURRENCY", "1")
    monkeypatch.setenv("WORKER_POLL_INTERVAL_S", "1")
    monkeypatch.setenv("WORKER_METRICS_PORT", "9100")
    monkeypatch.setenv("WEBHOOK_URL", "http://webhook.example/")
    monkeypatch.setattr(entry, "start_http_server", Mock(return_value=(Mock(), Mock())))
    monkeypatch.setattr(entry.signal, "signal", Mock())
    post = AsyncMock(return_value=None)
    monkeypatch.setattr(webhook, "pinned_http", post)

    async def observe_worker(
        engine, runner, concurrency, poll_interval_s, stop, database_executor, metrics, notifier
    ):
        assert isinstance(notifier, Notifier)
        running_loop = asyncio.get_running_loop()
        running_loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        started, release = asyncio.Event(), Event()

        def lookup(host, *args, **kwargs):
            if host == "webhook.example":
                running_loop.call_soon_threadsafe(started.set)
                assert release.wait(5)
            return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("10.20.0.1", 0))]

        monkeypatch.setattr(socket, "getaddrinfo", lookup)
        monkeypatch.setattr(runner, "_attempt", AsyncMock(return_value=None))
        notification = IncidentEvent(
            "incident.opened", 1, 1, "synthetic", datetime(2000, 1, 1, tzinfo=UTC), "timeout"
        )
        notifier.start()
        notifier.enqueue(notification)
        try:
            await asyncio.wait_for(started.wait(), 2)
            check = await runner.run(CheckKind.HTTP, "http://check.example/", 1000)
            assert check.success
            post.assert_not_awaited()
        finally:
            release.set()
            await notifier.close(running_loop.time() + 2)

        post.assert_awaited_once()
        assert (
            metrics.registry.get_sample_value("netmon_webhooks_total", {"result": "success"}) == 1
        )

    monkeypatch.setattr(entry, "run_worker", observe_worker)
    entry.main()


@pytest.mark.parametrize("blocked_pool", ["default", "database", "webhook"])
def test_watchdog_exits_with_blocked_executor(blocked_pool):
    script = """
import asyncio
import signal
import sys
from threading import Event, Timer
from app.worker import __main__ as entry

# Keep the actual watchdog and shorten only its deadline.
entry.Timer = lambda interval, function, args: Timer(0.5, function, args=args)
pools = {}
executor_class = entry.ThreadPoolExecutor

def record_executor(*args, **kwargs):
    executor = executor_class(*args, **kwargs)
    pools[kwargs["thread_name_prefix"]] = executor
    return executor

entry.ThreadPoolExecutor = record_executor

async def observe_shutdown(
    engine, runner, concurrency, poll_interval_s, stop, database_executor, metrics, notifier
):
    running_loop = asyncio.get_running_loop()
    started = asyncio.Event()
    blocked = Event()

    def block():
        running_loop.call_soon_threadsafe(started.set)
        blocked.wait()

    pool = None
    if sys.argv[1] == "database":
        pool = database_executor
    elif sys.argv[1] == "webhook":
        pool = pools["webhook-dns"]
    running_loop.run_in_executor(pool, block)
    await asyncio.wait_for(started.wait(), timeout=2)
    signal.raise_signal(signal.SIGTERM)
    await asyncio.wait_for(stop.wait(), timeout=2)
    print("stopped with thread blocked", flush=True)

from unittest.mock import Mock
entry.start_http_server = lambda *args, **kwargs: (Mock(), Mock())
entry.run_worker = observe_shutdown
entry.main()
"""
    result = subprocess.run(
        [sys.executable, "-c", script, blocked_pool],
        env=os.environ
        | {
            "DATABASE_URL": "postgresql+psycopg://demo:demo_password@localhost:5432/netmon",
            "ALLOWED_PRIVATE_NETWORKS": "",
            "WORKER_CONCURRENCY": "1",
            "WORKER_POLL_INTERVAL_S": "1",
            "WEBHOOK_URL": "",
            "WORKER_METRICS_PORT": "9100",
        },
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 0, result.stderr
    assert "stopped with thread blocked" in result.stdout


def test_worker_drains_checks_and_webhooks_with_one_deadline(monkeypatch):
    first, second = new_claim(1), new_claim(2)
    monkeypatch.setattr(loop, "claim_due", Mock(return_value=[first, second]))
    notification = IncidentEvent(
        "incident.opened", 1, 1, "synthetic", datetime(2000, 1, 1, tzinfo=UTC), "timeout"
    )
    monkeypatch.setattr(loop, "apply_result", Mock(return_value=ApplyResult(True, notification)))
    monkeypatch.setattr(loop, "SHUTDOWN_TIMEOUT_S", 0)
    monkeypatch.setattr(webhook, "WEBHOOK_CONCURRENCY", 1)

    async def scenario(executor):
        stop, sending, cancelled, check_cancelled = (asyncio.Event() for _ in range(4))

        async def send(event):
            sending.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        async def check(kind, target, timeout_ms):
            if target == first.target:
                return CheckOutcome(False)
            await sending.wait()
            stop.set()
            try:
                await asyncio.Future()
            finally:
                # Notice cancellation must not wait for check cancellation cleanup.
                await cancelled.wait()
                check_cancelled.set()

        sender = Mock(spec=WebhookSender)
        sender.send = AsyncMock(side_effect=send)
        metrics = WorkerMetrics()
        notifier = Notifier(sender, metrics)
        wait_started = []
        original_wait = asyncio.wait
        original_close = notifier.close

        async def observe_wait(*args, **kwargs):
            wait_started.append(asyncio.get_running_loop().time())
            return await original_wait(*args, **kwargs)

        async def observe_close(deadline):
            assert deadline <= wait_started[0] + loop.SHUTDOWN_TIMEOUT_S
            await original_close(deadline)

        monkeypatch.setattr(asyncio, "wait", observe_wait)
        monkeypatch.setattr(notifier, "close", observe_close)
        runner = Mock(spec=CheckRunner)
        runner.run = AsyncMock(side_effect=check)
        await asyncio.wait_for(
            loop.run_worker(Mock(), runner, 2, 60, stop, executor, metrics, notifier), 2
        )
        assert cancelled.is_set() and check_cancelled.is_set()
        assert (
            metrics.registry.get_sample_value("netmon_webhooks_total", {"result": "shutdown"}) == 1
        )

    with ThreadPoolExecutor(max_workers=3) as executor:
        asyncio.run(scenario(executor))


def test_worker_delivers_notification_from_check_finished_during_drain(monkeypatch):
    claim = new_claim(1)
    notification = IncidentEvent(
        "incident.opened", 1, 1, "synthetic", datetime(2000, 1, 1, tzinfo=UTC), "timeout"
    )
    monkeypatch.setattr(loop, "claim_due", Mock(return_value=[claim]))
    monkeypatch.setattr(loop, "apply_result", Mock(return_value=ApplyResult(True, notification)))

    async def scenario(executor):
        stop = asyncio.Event()

        async def check(*args):
            stop.set()
            return CheckOutcome(False)

        runner = Mock(spec=CheckRunner)
        runner.run = AsyncMock(side_effect=check)
        sender = Mock(spec=WebhookSender)
        sender.send = AsyncMock(return_value="success")
        metrics = WorkerMetrics()
        notifier = Notifier(sender, metrics)
        await asyncio.wait_for(
            loop.run_worker(Mock(), runner, 1, 60, stop, executor, metrics, notifier), 2
        )
        sender.send.assert_awaited_once_with(notification)
        assert (
            metrics.registry.get_sample_value("netmon_webhooks_total", {"result": "success"}) == 1
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        asyncio.run(scenario(executor))
