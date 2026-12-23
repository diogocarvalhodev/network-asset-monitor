import asyncio
import logging
import socket
import ssl
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC

import httpx

from app.checks.policy import CheckKind, Target, TargetPolicy, TargetRejected
from app.checks.result import CheckError
from app.checks.runner import pinned_http
from app.db.queue import IncidentEvent
from app.worker.metrics import WorkerMetrics

logger = logging.getLogger("app.worker.notify")
WEBHOOK_TIMEOUT_S = 5
WEBHOOK_CONCURRENCY = 2
WEBHOOK_QUEUE_SIZE = 64


class WebhookResolver:
    """Keep blocked webhook DNS lookups out of the checks' executor."""

    def __init__(self, executor: ThreadPoolExecutor) -> None:
        self._executor = executor
        self._slots = asyncio.Semaphore(WEBHOOK_CONCURRENCY)

    async def __call__(self, host: str) -> list[str]:
        await self._slots.acquire()
        loop = asyncio.get_running_loop()

        def lookup() -> list[str]:
            infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
            return [str(info[4][0]) for info in infos]

        try:
            future = loop.run_in_executor(self._executor, lookup)
        except BaseException:
            self._slots.release()
            raise

        def release(done: asyncio.Future[list[str]]) -> None:
            # A timed-out DNS call retains its slot until the system resolver returns.
            self._slots.release()
            if not done.cancelled():
                done.exception()

        future.add_done_callback(release)
        return await asyncio.shield(future)


def parse_webhook(policy: TargetPolicy, value: str) -> Target | None:
    if not value:
        return None
    try:
        return policy.parse(CheckKind.HTTP, value)
    except TargetRejected as error:
        raise ValueError(f"WEBHOOK_URL: {error.code.value}") from None


class WebhookSender:
    def __init__(
        self, policy: TargetPolicy, target: Target, ssl_context: ssl.SSLContext | None = None
    ) -> None:
        self._policy = policy
        assert target.url is not None
        self._url = target.url
        self._target = target
        self._ssl_context = ssl_context or httpx.create_ssl_context(trust_env=False)

    async def send(self, event: IncidentEvent) -> str:
        try:
            async with asyncio.timeout(WEBHOOK_TIMEOUT_S):
                addresses = await self._policy.resolve(self._target)
                payload: dict[str, object] = {
                    "event": event.event,
                    "incident_id": event.incident_id,
                    "asset_id": event.asset_id,
                    "asset_name": event.asset_name,
                    "at": event.at.astimezone(UTC).isoformat(),
                    "reason": event.reason,
                }
                error = await pinned_http(
                    self._url, addresses[0], self._ssl_context, "POST", payload
                )
        except TargetRejected as rejected:
            return rejected.code.value
        except TimeoutError:
            return CheckError.TIMEOUT.value
        return error.value if error else "success"


class Notifier:
    def __init__(self, sender: WebhookSender, metrics: WorkerMetrics) -> None:
        self._sender = sender
        self._metrics = metrics
        self._queue: asyncio.Queue[IncidentEvent] = asyncio.Queue(maxsize=WEBHOOK_QUEUE_SIZE)
        self._tasks: list[asyncio.Task[None]] = []

    def start(self) -> None:
        self._tasks = [asyncio.create_task(self._consume()) for _ in range(WEBHOOK_CONCURRENCY)]

    def enqueue(self, event: IncidentEvent) -> None:
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            self._record("queue_full")

    def _record(self, result: str) -> None:
        self._metrics.webhooks.labels(result).inc()
        if result != "success":
            logger.warning("code=webhook_%s", result)

    async def _consume(self) -> None:
        while True:
            event = await self._queue.get()
            try:
                self._record(await self._sender.send(event))
            except asyncio.CancelledError:
                self._record("shutdown")
                raise
            except Exception:
                self._record("unexpected")
            finally:
                self._queue.task_done()

    async def close(self, deadline: float) -> None:
        try:
            if deadline > asyncio.get_running_loop().time():
                async with asyncio.timeout_at(deadline):
                    await self._queue.join()
        except TimeoutError:
            pass
        finally:
            for task in self._tasks:
                task.cancel()
            await asyncio.gather(*self._tasks, return_exceptions=True)
            while not self._queue.empty():
                self._queue.get_nowait()
                self._queue.task_done()
                self._record("shutdown")
