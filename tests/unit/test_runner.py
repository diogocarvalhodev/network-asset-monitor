import asyncio
import gc
import socket
import ssl
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager, suppress

import httpx
import pytest
import trustme

from app.checks.policy import CheckKind, IPAddress, Resolver, TargetPolicy
from app.checks.result import CheckError, CheckOutcome
from app.checks.runner import PING_COMMAND, CheckRunner

pytestmark = pytest.mark.anyio

NAME = "asset.example"
PUBLIC = "8.8.8.8"
OK = b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"

type Handler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


class LoopbackPolicy(TargetPolicy):
    """Local servers need loopback, which the real policy can never release."""

    def permits(self, address: IPAddress) -> bool:
        return address.is_loopback or super().permits(address)


class Answers:
    """Resolver that gives one answer per call and records the names asked."""

    def __init__(self, *answers: list[str]) -> None:
        self.answers = list(answers)
        self.names: list[str] = []

    async def __call__(self, host: str) -> list[str]:
        self.names.append(host)
        return self.answers[len(self.names) - 1]


class HttpServer:
    def __init__(self, response: bytes = OK) -> None:
        self.response = response
        self.requests: list[bytes] = []

    async def __call__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.requests.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(self.response)
        await writer.drain()
        await reader.read()  # Wait for the client to hang up.
        writer.close()


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@asynccontextmanager
async def serve(
    handler: Handler, host: str = "127.0.0.1", context: ssl.SSLContext | None = None
) -> AsyncIterator[int]:
    async def quiet(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await handler(reader, writer)
        except (OSError, asyncio.IncompleteReadError):
            writer.close()

    server = await asyncio.start_server(quiet, host, 0, ssl=context)
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()


# Loading the CA bundle takes a while, so the tests share one context.
DEFAULT_CONTEXT = httpx.create_ssl_context(trust_env=False)


def runner(
    resolver: Resolver | None = None,
    ssl_context: ssl.SSLContext = DEFAULT_CONTEXT,
    ping_command: Sequence[str] = PING_COMMAND,
) -> CheckRunner:
    policy = LoopbackPolicy(resolver=resolver or Answers(["127.0.0.1"]))
    return CheckRunner(policy, ssl_context, ping_command)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def failed(error: CheckError) -> CheckOutcome:
    return CheckOutcome(success=False, latency_ms=None, error=error)


async def silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    await reader.read()
    writer.close()


# HTTP


async def test_http_connects_to_the_validated_ip_and_keeps_the_host() -> None:
    server, resolver = HttpServer(), Answers(["127.0.0.1"])
    async with serve(server) as port:
        outcome = await runner(resolver).run(
            CheckKind.HTTP, f"http://{NAME}:{port}/health?full=1", 5000
        )

    assert outcome.success
    assert outcome.error is None
    assert outcome.latency_ms is not None and 0 < outcome.latency_ms < 5000
    assert resolver.names == [NAME]
    lines = server.requests[0].split(b"\r\n")
    assert lines[0] == b"GET /health?full=1 HTTP/1.1"
    assert [line for line in lines if line.lower().startswith(b"host:")] == [
        f"Host: {NAME}:{port}".encode()
    ]


@pytest.mark.parametrize("kind", ["http", "tcp"])
async def test_ipv6_literal(kind: str) -> None:
    server = HttpServer()
    try:
        async with serve(server, host="::1") as port:
            target = f"http://[::1]:{port}/" if kind == "http" else f"[::1]:{port}"
            outcome = await runner().run(CheckKind(kind), target, 5000)
    except OSError:
        pytest.skip("IPv6 loopback is not available")

    assert outcome.success
    if kind == "http":
        assert f"Host: [::1]:{port}\r\n".encode() in server.requests[0]


@pytest.mark.parametrize("kind", ["http", "tcp"])
async def test_dns_change_after_validation_is_ignored(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    def no_second_lookup(*args: object, **kwargs: object) -> None:
        raise AssertionError("second DNS lookup")

    resolver = Answers(["127.0.0.1"], ["169.254.169.254"])
    async with serve(HttpServer()) as port:
        monkeypatch.setattr(socket, "getaddrinfo", no_second_lookup)
        target = f"http://{NAME}:{port}/" if kind == "http" else f"{NAME}:{port}"
        checks = runner(resolver)
        first = await checks.run(CheckKind(kind), target, 5000)
        second = await checks.run(CheckKind(kind), target, 5000)

    assert first.success
    assert second == failed(CheckError.BLOCKED_ADDRESS)
    assert resolver.names == [NAME, NAME]


@pytest.mark.parametrize("status", [301, 304, 404, 500, 503])
async def test_http_only_2xx_is_success(status: int) -> None:
    response = f"HTTP/1.1 {status} Any\r\nContent-Length: 0\r\n\r\n".encode()
    async with serve(HttpServer(response)) as port:
        outcome = await runner().run(CheckKind.HTTP, f"http://{NAME}:{port}/", 5000)

    assert outcome == failed(CheckError.HTTP_STATUS)


async def test_http_does_not_follow_redirect_to_forbidden_target() -> None:
    internal = HttpServer()
    async with serve(internal) as internal_port:
        location = f"http://127.0.0.1:{internal_port}/"
        redirect = HttpServer(f"HTTP/1.1 302 Found\r\nLocation: {location}\r\n\r\n".encode())
        async with serve(redirect) as port:
            outcome = await runner().run(CheckKind.HTTP, f"http://{NAME}:{port}/", 5000)

    assert outcome == failed(CheckError.HTTP_STATUS)
    assert len(redirect.requests) == 1
    assert internal.requests == []


async def test_http_ignores_proxy_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    proxy, server = HttpServer(), HttpServer()
    async with serve(proxy) as proxy_port, serve(server) as port:
        for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            monkeypatch.setenv(name, f"http://127.0.0.1:{proxy_port}")
        for name in ("NO_PROXY", "no_proxy"):
            monkeypatch.delenv(name, raising=False)
        outcome = await runner().run(CheckKind.HTTP, f"http://{NAME}:{port}/", 5000)

    assert outcome.success
    assert proxy.requests == []


async def test_http_does_not_read_the_body() -> None:
    # The promised body never arrives: reading it would end in a timeout.
    server = HttpServer(b"HTTP/1.1 200 OK\r\nContent-Length: 1000000\r\n\r\n")
    async with serve(server) as port:
        outcome = await runner().run(CheckKind.HTTP, f"http://{NAME}:{port}/", 2000)

    assert outcome.success


async def test_http_invalid_response() -> None:
    async with serve(HttpServer(b"not http\r\n\r\n")) as port:
        outcome = await runner().run(CheckKind.HTTP, f"http://{NAME}:{port}/", 5000)

    assert outcome == failed(CheckError.HTTP_PROTOCOL)


# TLS


@asynccontextmanager
async def tls_server(certificate_name: str) -> AsyncIterator[tuple[int, CheckRunner, list[str]]]:
    authority = trustme.CA()
    server_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    authority.issue_cert(certificate_name).configure_cert(server_context)
    names: list[str] = []
    server_context.sni_callback = lambda _socket, name, _context: names.append(name)
    client_context = ssl.create_default_context()
    authority.configure_trust(client_context)
    async with serve(HttpServer(), context=server_context) as port:
        yield port, runner(ssl_context=client_context), names


async def test_tls_uses_the_original_name_for_sni_and_certificate() -> None:
    async with tls_server(NAME) as (port, checks, names):
        outcome = await checks.run(CheckKind.HTTP, f"https://{NAME}:{port}/", 5000)

    assert outcome.success
    assert names == [NAME]


@pytest.mark.parametrize("certificate_name", ["other.example", "127.0.0.1"])
async def test_tls_refuses_certificate_for_another_name(certificate_name: str) -> None:
    async with tls_server(certificate_name) as (port, checks, _):
        outcome = await checks.run(CheckKind.HTTP, f"https://{NAME}:{port}/", 5000)

    assert outcome == failed(CheckError.TLS_ERROR)


async def test_tls_refuses_unknown_authority() -> None:
    async with tls_server(NAME) as (port, _, _):
        policy = LoopbackPolicy(resolver=Answers(["127.0.0.1"]))
        outcome = await CheckRunner(policy).run(CheckKind.HTTP, f"https://{NAME}:{port}/", 5000)

    assert outcome == failed(CheckError.TLS_ERROR)


# TCP


async def test_tcp_open_port() -> None:
    async with serve(silent) as port:
        outcome = await runner().run(CheckKind.TCP, f"{NAME}:{port}", 5000)

    assert outcome.success


@pytest.mark.parametrize("kind", ["http", "tcp"])
async def test_closed_port(kind: str) -> None:
    port = free_port()
    target = f"http://{NAME}:{port}/" if kind == "http" else f"{NAME}:{port}"

    outcome = await runner().run(CheckKind(kind), target, 5000)

    assert outcome == failed(CheckError.CONNECT_ERROR)


async def test_next_validated_address_is_tried_when_connection_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect, attempts = asyncio.open_connection, []

    async def refuse_first(host: str, port: int) -> object:
        attempts.append(host)
        if len(attempts) == 1:
            raise ConnectionRefusedError
        return await connect(host, port)

    monkeypatch.setattr(asyncio, "open_connection", refuse_first)
    async with serve(silent) as port:
        checks = runner(Answers(["127.0.0.2", "127.0.0.1"]))
        outcome = await checks.run(CheckKind.TCP, f"{NAME}:{port}", 5000)

    assert outcome.success
    assert attempts == ["127.0.0.2", "127.0.0.1"]


# Ping: a Python script stands in for the ping binary.


def fake_ping(script: str) -> tuple[str, ...]:
    return (sys.executable, "-c", script)


async def test_ping_receives_only_the_validated_ip() -> None:
    command = fake_ping("import sys; sys.exit(sys.argv[1:] != ['127.0.0.1'])")

    outcome = await runner(ping_command=command).run(CheckKind.PING, NAME, 10000)

    assert outcome.success


async def test_ping_without_reply() -> None:
    command = fake_ping("raise SystemExit(1)")

    outcome = await runner(ping_command=command).run(CheckKind.PING, NAME, 10000)

    assert outcome == failed(CheckError.PING_FAILED)


async def test_ping_binary_missing() -> None:
    checks = runner(ping_command=("no-such-ping-binary",))

    assert await checks.run(CheckKind.PING, NAME, 5000) == failed(CheckError.PING_UNAVAILABLE)


@pytest.mark.parametrize("cancel", [False, True])
async def test_ping_process_is_killed_on_timeout_or_cancellation(
    monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    create, processes = asyncio.create_subprocess_exec, []
    started = asyncio.Event()

    async def record(*args: str, **kwargs: int) -> asyncio.subprocess.Process:
        processes.append(await create(*args, **kwargs))
        started.set()
        return processes[0]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record)
    checks = runner(ping_command=fake_ping("import time; time.sleep(30)"))
    task = asyncio.create_task(checks.run(CheckKind.PING, NAME, 10000 if cancel else 500))
    if cancel:
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        assert await task == failed(CheckError.TIMEOUT)

    assert processes[0].returncode is not None


# Policy and total time


@pytest.mark.parametrize("kind", ["http", "tcp", "ping"])
@pytest.mark.parametrize("answers", [["10.0.0.1"], [PUBLIC, "169.254.169.254"]])
async def test_nothing_is_contacted_when_the_policy_refuses(
    monkeypatch: pytest.MonkeyPatch, kind: str, answers: list[str]
) -> None:
    async def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("contacted a refused target")

    checks = CheckRunner(TargetPolicy(resolver=Answers(answers)), DEFAULT_CONTEXT)
    monkeypatch.setattr(checks, "_attempt", forbidden)
    target = {"http": f"http://{NAME}/", "tcp": f"{NAME}:80", "ping": NAME}[kind]

    assert await checks.run(CheckKind(kind), target, 5000) == failed(CheckError.BLOCKED_ADDRESS)


async def test_slow_dns_times_out_without_blocking_the_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: time.sleep(2))
    checks = CheckRunner(TargetPolicy(), DEFAULT_CONTEXT)
    ticks = 0

    async def tick() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    ticker = asyncio.create_task(tick())
    started = time.perf_counter()
    outcome = await checks.run(CheckKind.TCP, f"{NAME}:80", 200)
    elapsed = time.perf_counter() - started
    ticker.cancel()

    assert outcome == failed(CheckError.DNS_TIMEOUT)
    assert elapsed < 1.5
    assert ticks >= 3


async def test_connection_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    async def never_connects(*args: object) -> None:
        await asyncio.sleep(30)

    monkeypatch.setattr(asyncio, "open_connection", never_connects)

    assert await runner().run(CheckKind.TCP, f"{NAME}:80", 100) == failed(CheckError.TIMEOUT)


@pytest.mark.parametrize("scheme", ["http", "https"])
async def test_tls_handshake_and_response_timeout(scheme: str) -> None:
    async with serve(silent) as port:
        outcome = await runner().run(CheckKind.HTTP, f"{scheme}://{NAME}:{port}/", 200)

    assert outcome == failed(CheckError.TIMEOUT)


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("scheme", ["http", "https"])
async def test_connection_is_closed_on_timeout_or_cancellation(scheme: str, cancel: bool) -> None:
    received: list[bytes] = []
    contacted, closed = asyncio.Event(), asyncio.Event()

    async def peer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        received.append(await reader.read(1))
        contacted.set()
        with suppress(ConnectionError):
            await reader.read()  # Returns at EOF.
        closed.set()
        writer.close()

    gc.disable()  # The check itself must close the connection, not the garbage collector.
    try:
        async with serve(peer) as port:
            target = f"{scheme}://{NAME}:{port}/"
            started = time.perf_counter()
            task = asyncio.create_task(
                runner().run(CheckKind.HTTP, target, 10000 if cancel else 500)
            )
            await asyncio.wait_for(contacted.wait(), 5)
            if cancel:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                assert await task == failed(CheckError.TIMEOUT)
                assert time.perf_counter() - started < 1.5
            await asyncio.wait_for(closed.wait(), 1)
    finally:
        gc.enable()

    # 0x16 is a TLS handshake record: the check stopped after sending its ClientHello.
    assert received == [b"\x16" if scheme == "https" else b"G"]


async def test_timeout_is_total_even_if_the_server_keeps_sending() -> None:
    async def drip(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"HTTP/1.1 200 OK\r\n")
        while not writer.is_closing():
            writer.write(b"X-Slow: 1\r\n")
            await writer.drain()
            await asyncio.sleep(0.05)

    async with serve(drip) as port:
        started = time.perf_counter()
        outcome = await runner().run(CheckKind.HTTP, f"http://{NAME}:{port}/", 300)

    assert outcome == failed(CheckError.TIMEOUT)
    assert time.perf_counter() - started < 2


async def test_dns_time_counts_towards_the_total() -> None:
    async def slow_resolver(host: str) -> list[str]:
        await asyncio.sleep(1)
        return ["127.0.0.1"]

    async with serve(silent) as port:
        started = time.perf_counter()
        outcome = await runner(slow_resolver).run(CheckKind.HTTP, f"http://{NAME}:{port}/", 1500)

    assert outcome == failed(CheckError.TIMEOUT)
    assert time.perf_counter() - started < 2.4
