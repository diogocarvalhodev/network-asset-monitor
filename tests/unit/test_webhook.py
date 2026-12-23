import asyncio
import json
import os
import socket
import ssl
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Event
from unittest.mock import AsyncMock, Mock
from urllib.request import urlopen

import anyio
import pytest
import trustme
from prometheus_client import start_http_server

from app.checks.policy import TargetPolicy
from app.checks.result import CheckError
from app.db.queue import IncidentEvent
from app.notify import webhook
from app.notify.webhook import Notifier, WebhookResolver, WebhookSender, parse_webhook
from app.worker.metrics import WorkerMetrics
from tests.unit.test_runner import (
    DEFAULT_CONTEXT,
    NAME,
    Answers,
    LoopbackPolicy,
    serve,
)

EVENT = IncidentEvent(
    "incident.opened", 1, 2, "synthetic asset", datetime(2000, 1, 1, tzinfo=UTC), "timeout"
)


@pytest.fixture
def anyio_backend():
    return "asyncio"


def sender(policy, url, ssl_context=DEFAULT_CONTEXT):
    return WebhookSender(policy, parse_webhook(policy, url), ssl_context)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://169.254.169.254/",
        "http://[::ffff:127.0.0.1]/",
        "http://10.0.0.1/",
        "file:///synthetic",
        "http://user:synthetic@asset.example/",
    ],
)
def test_invalid_literal_or_format_is_rejected(url):
    with pytest.raises(ValueError, match="WEBHOOK_URL:") as error:
        parse_webhook(TargetPolicy(), url)
    assert url not in str(error.value) and "synthetic" not in str(error.value)


def test_invalid_webhook_prevents_worker_startup():
    url = "http://127.0.0.1/synthetic"
    result = subprocess.run(
        [sys.executable, "-m", "app.worker"],
        env=os.environ
        | {
            "WEBHOOK_URL": url,
            "ALLOWED_PRIVATE_NETWORKS": "",
            "WORKER_METRICS_PORT": "9100",
            "WORKER_CONCURRENCY": "1",
            "WORKER_POLL_INTERVAL_S": "1",
        },
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode != 0
    assert "WEBHOOK_URL:" in result.stderr
    assert url not in result.stderr and "synthetic" not in result.stderr


def test_empty_url_disables_webhook():
    assert parse_webhook(TargetPolicy(), "") is None


@pytest.mark.anyio
@pytest.mark.parametrize("answers", [["10.0.0.1"], ["127.0.0.1", "169.254.169.254"]])
async def test_refuses_entire_dns_answer(monkeypatch, answers):
    connect = AsyncMock()
    monkeypatch.setattr(webhook, "pinned_http", connect)
    policy = LoopbackPolicy(resolver=Answers(answers))
    assert await sender(policy, f"http://{NAME}/").send(EVENT) == CheckError.BLOCKED_ADDRESS
    connect.assert_not_awaited()


class Receiver:
    def __init__(self, response=b"HTTP/1.1 200 OK\r\nContent-Length: 999999\r\n\r\n"):
        self.response = response
        self.requests = []
        self.started = asyncio.Event()
        self.closed = asyncio.Event()

    async def __call__(self, reader, writer):
        headers = await reader.readuntil(b"\r\n\r\n")
        length = next(
            int(line.split(b":", 1)[1])
            for line in headers.split(b"\r\n")
            if line.lower().startswith(b"content-length:")
        )
        body = await reader.readexactly(length)
        self.requests.append((headers, json.loads(body)))
        self.started.set()
        writer.write(self.response)
        await writer.drain()
        await reader.read()
        writer.close()
        self.closed.set()


@pytest.mark.anyio
async def test_post_pins_ip_resolves_again_and_preserves_host_and_body(monkeypatch):
    receiver = Receiver()
    answers = Answers(["127.0.0.1"], ["169.254.169.254"])
    policy = LoopbackPolicy(resolver=answers)

    def forbidden_lookup(*args, **kwargs):
        raise AssertionError("second DNS lookup")

    async with serve(receiver) as port:
        monkeypatch.setattr(socket, "getaddrinfo", forbidden_lookup)
        hook = sender(policy, f"http://{NAME}:{port}/notify?synthetic=1")
        assert await hook.send(EVENT) == "success"
        await asyncio.wait_for(receiver.closed.wait(), 2)
        assert await hook.send(EVENT) == "blocked_address"

    assert answers.names == [NAME, NAME]
    [(headers, payload)] = receiver.requests
    assert headers.startswith(b"POST /notify?synthetic=1 HTTP/1.1\r\n")
    assert f"Host: {NAME}:{port}\r\n".encode() in headers
    assert b"content-type: application/json" in headers.lower()
    assert payload == {
        "event": "incident.opened",
        "incident_id": 1,
        "asset_id": 2,
        "asset_name": "synthetic asset",
        "at": "2000-01-01T00:00:00+00:00",
        "reason": "timeout",
    }


@pytest.mark.anyio
async def test_redirect_and_environment_proxy_are_ignored(monkeypatch):
    internal = Receiver()
    async with serve(internal) as internal_port:
        location = f"http://127.0.0.1:{internal_port}/"
        redirect = Receiver(f"HTTP/1.1 302 Found\r\nLocation: {location}\r\n\r\n".encode())
        async with serve(redirect) as port:
            monkeypatch.setenv("HTTP_PROXY", location)
            monkeypatch.setenv("ALL_PROXY", location)
            monkeypatch.delenv("NO_PROXY", raising=False)
            hook = sender(LoopbackPolicy(resolver=Answers(["127.0.0.1"])), f"http://{NAME}:{port}/")
            assert await hook.send(EVENT) == "http_status"
    assert len(redirect.requests) == 1
    assert internal.requests == []


@pytest.mark.anyio
@pytest.mark.parametrize("certificate_name", [NAME, "wrong.example"])
async def test_webhook_tls_preserves_original_hostname(certificate_name):
    authority = trustme.CA()
    server_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    authority.issue_cert(certificate_name).configure_cert(server_context)
    names = []
    server_context.sni_callback = lambda _socket, name, _context: names.append(name)
    client_context = ssl.create_default_context()
    authority.configure_trust(client_context)
    async with serve(Receiver(), context=server_context) as port:
        policy = LoopbackPolicy(resolver=Answers(["127.0.0.1"]))
        hook = sender(policy, f"https://{NAME}:{port}/", client_context)
        assert await hook.send(EVENT) == ("success" if certificate_name == NAME else "tls_error")
    assert names == [NAME]


@pytest.mark.anyio
async def test_only_one_attempt_even_with_multiple_addresses(monkeypatch):
    connect = AsyncMock(return_value=CheckError.CONNECT_ERROR)
    monkeypatch.setattr(webhook, "pinned_http", connect)
    policy = LoopbackPolicy(resolver=Answers(["127.0.0.1", "127.0.0.2"]))
    assert await sender(policy, f"http://{NAME}/").send(EVENT) == "connect_error"
    connect.assert_awaited_once()


@pytest.mark.anyio
async def test_dns_timeout_is_included(monkeypatch):
    started = asyncio.Event()

    async def blocked(host):
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(webhook, "WEBHOOK_TIMEOUT_S", 0.1)
    hook = sender(TargetPolicy(resolver=blocked), f"http://{NAME}/")
    assert await hook.send(EVENT) == "timeout"
    assert started.is_set()


@pytest.mark.anyio
async def test_webhook_dns_can_retry_after_executor_submission_fails(monkeypatch):
    monkeypatch.setattr(webhook, "WEBHOOK_CONCURRENCY", 1)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        Mock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 0))]),
    )
    with ThreadPoolExecutor(max_workers=1) as executor:
        resolver = WebhookResolver(executor)
        failure = RuntimeError("synthetic executor failure")
        with monkeypatch.context() as patch:
            patch.setattr(executor, "submit", Mock(side_effect=failure))
            with pytest.raises(RuntimeError) as rejected:
                await resolver(NAME)
        assert rejected.value is failure
        assert await asyncio.wait_for(resolver(NAME), 1) == ["127.0.0.1"]


@pytest.mark.anyio
async def test_webhook_dns_does_not_use_check_executor(monkeypatch):
    loop = asyncio.get_running_loop()
    release = Event()
    started = asyncio.Event()

    def lookup(host, *args, **kwargs):
        if host == NAME:
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5)
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
    monkeypatch.setattr(webhook, "WEBHOOK_CONCURRENCY", 1)
    with ThreadPoolExecutor(max_workers=1) as executor:
        resolver = WebhookResolver(executor)
        hook = sender(TargetPolicy(resolver=resolver), f"http://{NAME}/")
        monkeypatch.setattr(webhook, "WEBHOOK_TIMEOUT_S", 0.1)
        task = asyncio.create_task(hook.send(EVENT))
        try:
            await asyncio.wait_for(started.wait(), 2)
            assert await task == "timeout"
            # A timeout cannot enqueue another blocked lookup in the executor.
            submit = Mock(wraps=executor.submit)
            monkeypatch.setattr(executor, "submit", submit)
            assert await hook.send(EVENT) == "timeout"
            submit.assert_not_called()
            # The normal resolver can still run while the webhook DNS thread is blocked.
            assert await asyncio.wait_for(loop.getaddrinfo("check.example", 80), 2)
        finally:
            release.set()
        # The timed-out lookup releases its slot when the thread actually returns.
        assert await asyncio.wait_for(resolver("check.example"), 1) == ["127.0.0.1"]


@pytest.mark.anyio
async def test_bounded_queue_concurrency_and_shutdown(monkeypatch, caplog):
    monkeypatch.setattr(webhook, "WEBHOOK_QUEUE_SIZE", 2)
    monkeypatch.setattr(webhook, "WEBHOOK_CONCURRENCY", 1)
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def blocked(event):
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    hook = Mock(spec=WebhookSender)
    hook.send = AsyncMock(side_effect=blocked)
    metrics = WorkerMetrics()
    notifier = Notifier(hook, metrics)
    notifier.start()
    notifier.enqueue(EVENT)
    await asyncio.wait_for(started.wait(), 2)
    for _ in range(3):
        notifier.enqueue(EVENT)
    assert metrics.registry.get_sample_value("netmon_webhooks_total", {"result": "queue_full"}) == 1
    assert "code=webhook_queue_full" in caplog.text
    await notifier.close(asyncio.get_running_loop().time())
    assert cancelled.is_set()
    hook.send.assert_awaited_once()
    assert metrics.registry.get_sample_value("netmon_webhooks_total", {"result": "shutdown"}) == 3


@pytest.mark.anyio
async def test_consumer_delivers_next_event_after_unexpected_error(monkeypatch, caplog):
    monkeypatch.setattr(webhook, "WEBHOOK_CONCURRENCY", 1)
    hook = Mock(spec=WebhookSender)
    hook.send = AsyncMock(side_effect=[RuntimeError("synthetic sender error"), "success"])
    metrics = WorkerMetrics()
    notifier = Notifier(hook, metrics)
    notifier.start()
    notifier.enqueue(EVENT)
    notifier.enqueue(EVENT)
    await notifier.close(asyncio.get_running_loop().time() + 1)

    assert hook.send.await_count == 2
    assert metrics.registry.get_sample_value("netmon_webhooks_total", {"result": "unexpected"}) == 1
    assert metrics.registry.get_sample_value("netmon_webhooks_total", {"result": "success"}) == 1
    assert "code=webhook_unexpected" in caplog.text and "synthetic" not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["offline", "slow", "error"])
async def test_failed_delivery_does_not_hold_check_slot(monkeypatch, mode):
    from app.checks.result import CheckOutcome
    from app.checks.runner import CheckRunner
    from app.db.queue import ApplyResult
    from app.worker import loop
    from tests.unit.test_worker import new_claim

    monkeypatch.setattr(webhook, "WEBHOOK_TIMEOUT_S", 0.3)
    metrics = WorkerMetrics()
    runner = Mock(spec=CheckRunner)
    runner.run = AsyncMock(return_value=CheckOutcome(True))
    monkeypatch.setattr(
        loop, "apply_result", Mock(side_effect=[ApplyResult(True, EVENT), ApplyResult(True)])
    )
    receiver = Receiver(
        b"HTTP/1.1 500 Error\r\nContent-Length: 0\r\n\r\n" if mode == "error" else b""
    )

    async def run(port):
        policy = LoopbackPolicy(resolver=Answers(["127.0.0.1"]))
        hook = sender(policy, f"http://{NAME}:{port}/")
        notifier = Notifier(hook, metrics)
        notifier.start()
        with ThreadPoolExecutor(max_workers=1) as executor:
            await asyncio.wait_for(
                loop.check_one(Mock(), runner, new_claim(1), executor, metrics, notifier), 2
            )
            if mode == "slow":
                await asyncio.wait_for(receiver.started.wait(), 2)
            await asyncio.wait_for(
                loop.check_one(Mock(), runner, new_claim(2), executor, metrics, notifier), 2
            )
            if mode == "slow":
                assert not receiver.closed.is_set()
        await notifier.close(asyncio.get_running_loop().time() + 2)

    if mode == "offline":
        monkeypatch.setattr(anyio, "connect_tcp", AsyncMock(side_effect=ConnectionRefusedError))
        await run(80)
    else:
        async with serve(receiver) as port:
            await run(port)
    expected = {"offline": "connect_error", "slow": "timeout", "error": "http_status"}[mode]
    assert metrics.registry.get_sample_value("netmon_webhooks_total", {"result": expected}) == 1
    assert (
        metrics.registry.get_sample_value(
            "netmon_checks_total", {"kind": "http", "result": "success"}
        )
        == 2
    )


def test_worker_metrics_http_server():
    metrics = WorkerMetrics()
    metrics.checks.labels("http", "success").inc()
    server, thread = start_http_server(0, addr="127.0.0.1", registry=metrics.registry)
    try:
        with urlopen(f"http://127.0.0.1:{server.server_port}/metrics", timeout=2) as response:
            assert b'netmon_checks_total{kind="http",result="success"} 1.0' in response.read()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
