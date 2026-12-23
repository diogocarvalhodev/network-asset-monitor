import asyncio
import ssl
from collections.abc import Sequence
from contextlib import suppress
from time import perf_counter
from typing import Any

import httpx

from app.checks.policy import CheckKind, IPAddress, Target, TargetPolicy, TargetRejected
from app.checks.result import CheckError, CheckOutcome

PING_COMMAND = ("ping", "-n", "-c", "1")


class CheckRunner:
    def __init__(
        self,
        policy: TargetPolicy,
        ssl_context: ssl.SSLContext | None = None,
        ping_command: Sequence[str] = PING_COMMAND,
    ) -> None:
        self._policy = policy
        # Loading the CA bundle is slow and blocking: do it once, not on every check.
        self._ssl_context = ssl_context or httpx.create_ssl_context(trust_env=False)
        self._ping_command = tuple(ping_command)

    async def run(self, kind: CheckKind, target: str, timeout_ms: int) -> CheckOutcome:
        """Run one check. timeout_ms covers DNS, connection and response together."""
        started = perf_counter()
        timeout_code = CheckError.DNS_TIMEOUT
        error: CheckError | None = None
        try:
            async with asyncio.timeout(timeout_ms / 1000):
                parsed = self._policy.parse(kind, target)
                addresses = await self._policy.resolve(parsed)
                timeout_code = CheckError.TIMEOUT
                for address in addresses:
                    error = await self._attempt(kind, parsed, address)
                    # Another address is only worth trying if this one refused the connection.
                    if error is not CheckError.CONNECT_ERROR:
                        break
        except TargetRejected as rejected:
            error = rejected.code
        except TimeoutError:
            error = timeout_code
        if error is not None:
            return CheckOutcome(success=False, error=error)
        return CheckOutcome(success=True, latency_ms=(perf_counter() - started) * 1000)

    async def _attempt(
        self, kind: CheckKind, target: Target, address: IPAddress
    ) -> CheckError | None:
        if kind is CheckKind.PING:
            return await self._ping(address)
        if target.url is not None:
            return await self._http(target.url, address)
        return await self._tcp(address, target.port)

    async def _http(self, url: httpx.URL, address: IPAddress) -> CheckError | None:
        return await pinned_http(url, address, self._ssl_context)

    async def _tcp(self, address: IPAddress, port: int | None) -> CheckError | None:
        try:
            _, writer = await asyncio.open_connection(str(address), port)
        except OSError:
            return CheckError.CONNECT_ERROR
        writer.close()
        return None

    async def _ping(self, address: IPAddress) -> CheckError | None:
        try:
            process = await asyncio.create_subprocess_exec(
                *self._ping_command,
                str(address),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError:
            return CheckError.PING_UNAVAILABLE
        try:
            return None if await process.wait() == 0 else CheckError.PING_FAILED
        finally:
            # Reached with the process alive only on timeout or cancellation.
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()


async def pinned_http(
    url: httpx.URL,
    address: IPAddress,
    ssl_context: ssl.SSLContext,
    method: str = "GET",
    payload: dict[str, object] | None = None,
) -> CheckError | None:
    # The URL carries the validated IP, so nothing is left to resolve. Host and SNI (which
    # is also the name the certificate is verified against) keep the original name.
    connections: list[Any] = []

    async def keep_connection(event: str, info: dict[str, Any]) -> None:
        if event == "connection.connect_tcp.complete":
            connections.append(info["return_value"])

    try:
        async with httpx.AsyncClient(
            verify=ssl_context, trust_env=False, follow_redirects=False, timeout=None
        ) as client:
            async with client.stream(
                method,
                url.copy_with(host=str(address)),
                headers={"Host": url.netloc.decode("ascii")},
                json=payload,
                extensions={
                    "sni_hostname": url.raw_host.decode("ascii"),
                    "trace": keep_connection,
                },
            ) as response:
                return None if response.is_success else CheckError.HTTP_STATUS
    except httpx.ConnectError as error:
        return CheckError.TLS_ERROR if _is_tls(error) else CheckError.CONNECT_ERROR
    except httpx.HTTPError:
        return CheckError.HTTP_PROTOCOL
    finally:
        # httpx leaves the socket open when it is cancelled during the TLS handshake.
        # Closing aborts the socket at once, and closing it twice is harmless.
        for connection in connections:
            await connection.aclose()


def _is_tls(error: BaseException | None) -> bool:
    while error is not None:
        if isinstance(error, ssl.SSLError):
            return True
        error = error.__cause__ or error.__context__
    return False
