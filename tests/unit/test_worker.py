import asyncio
import logging
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from app.checks.result import CheckOutcome
from app.checks.runner import CheckRunner
from app.db.queue import ApplyResult, Claim
from app.worker import loop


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
            loop.run_worker(engine, runner, 2, 0.01, stop, database_executor), timeout=5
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
            loop.run_worker(engine, runner, 1, 60, stop, database_executor), timeout=5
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
    with ThreadPoolExecutor(max_workers=2) as executor:
        asyncio.run(loop.check_one(engine, runner, new_claim(1), executor))
    assert "asset_id=1 code=apply_database_error" in caplog.text
    assert "synthetic" not in caplog.text and ".invalid" not in caplog.text


def test_discarded_result_is_logged(monkeypatch, caplog):
    engine = Mock(spec=Engine)
    runner = Mock(spec=CheckRunner)
    runner.run = AsyncMock(return_value=CheckOutcome(True))
    monkeypatch.setattr(loop, "apply_result", Mock(return_value=ApplyResult(False)))
    with caplog.at_level(logging.INFO, logger=loop.__name__):
        with ThreadPoolExecutor(max_workers=2) as executor:
            asyncio.run(loop.check_one(engine, runner, new_claim(1), executor))
    assert "asset_id=1 code=discarded" in caplog.text


def test_entrypoint_handles_sigterm_and_keeps_library_logs_private():
    # Use the real signal handler in an isolated process, with no network or database access.
    script = """
import asyncio
import logging
import signal
from app.worker import __main__ as entry

async def observe_shutdown(engine, runner, concurrency, poll_interval_s, stop, database_executor):
    assert concurrency == 3 and poll_interval_s == 2
    logging.getLogger("httpx").info("synthetic target details")
    logging.getLogger("sqlalchemy.pool").critical("synthetic database details")
    logging.getLogger("app.worker.loop").info("asset_id=1 code=ok")
    signal.raise_signal(signal.SIGTERM)
    await asyncio.wait_for(stop.wait(), timeout=2)
    print("stopped")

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
        },
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 0, result.stderr
    assert "stopped" in result.stdout
    assert "asset_id=1 code=ok" in result.stderr
    assert "synthetic" not in result.stderr


@pytest.mark.parametrize("blocked_pool", ["default", "database"])
def test_watchdog_exits_with_blocked_executor(blocked_pool):
    script = """
import asyncio
import signal
import sys
from threading import Event, Timer
from app.worker import __main__ as entry

# Keep the actual watchdog and shorten only its deadline.
entry.Timer = lambda interval, function, args: Timer(0.5, function, args=args)

async def observe_shutdown(engine, runner, concurrency, poll_interval_s, stop, database_executor):
    running_loop = asyncio.get_running_loop()
    started = asyncio.Event()
    blocked = Event()

    def block():
        running_loop.call_soon_threadsafe(started.set)
        blocked.wait()

    pool = None
    if sys.argv[1] == "database":
        pool = database_executor
    running_loop.run_in_executor(pool, block)
    await asyncio.wait_for(started.wait(), timeout=2)
    signal.raise_signal(signal.SIGTERM)
    await asyncio.wait_for(stop.wait(), timeout=2)
    print("stopped with thread blocked", flush=True)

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
        },
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 0, result.stderr
    assert "stopped with thread blocked" in result.stdout
