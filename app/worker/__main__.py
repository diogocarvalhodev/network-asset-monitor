import asyncio
import logging
import os
import signal
from concurrent.futures import ThreadPoolExecutor
from threading import Timer
from types import FrameType

from prometheus_client import start_http_server
from sqlalchemy import create_engine

from app.checks.policy import TargetPolicy
from app.checks.runner import CheckRunner
from app.notify.webhook import (
    WEBHOOK_CONCURRENCY,
    Notifier,
    WebhookResolver,
    WebhookSender,
    parse_webhook,
)
from app.settings import (
    allowed_private_networks,
    database_url,
    webhook_url,
    worker_concurrency,
    worker_metrics_port,
    worker_poll_interval_s,
)
from app.worker.loop import SHUTDOWN_TIMEOUT_S, run_worker
from app.worker.metrics import WorkerMetrics


def main() -> None:
    # Library logs (e.g. HTTP request URLs) can contain target or exception details.
    handler = logging.StreamHandler()
    handler.addFilter(logging.Filter("app.worker"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    concurrency = worker_concurrency()
    poll_interval_s = worker_poll_interval_s()
    port = worker_metrics_port()
    networks = allowed_private_networks()
    policy = TargetPolicy(networks)
    target = parse_webhook(policy, webhook_url())
    runner = CheckRunner(policy)
    engine = create_engine(
        database_url(),
        pool_pre_ping=True,
        pool_size=concurrency + 1,
        max_overflow=0,
        pool_timeout=5,
        hide_parameters=True,
        connect_args={
            "connect_timeout": 5,
            "options": "-c statement_timeout=5000",
            "keepalives": 1,
            "keepalives_idle": 5,
            "keepalives_interval": 2,
            "keepalives_count": 3,
            "tcp_user_timeout": 10000,
        },
    )
    # DNS lookups can occupy the default executor beyond the duration of a check.
    database_executor = ThreadPoolExecutor(max_workers=concurrency + 1, thread_name_prefix="db")
    metrics = WorkerMetrics()
    webhook_executor = ThreadPoolExecutor(
        max_workers=WEBHOOK_CONCURRENCY, thread_name_prefix="webhook-dns"
    )
    notifier = None
    if target is not None:
        webhook_policy = TargetPolicy(networks, resolver=WebhookResolver(webhook_executor))
        notifier = Notifier(WebhookSender(webhook_policy, target), metrics)

    # A blocked DNS or database thread can outlive cancellation of its asyncio task.
    # Allow graceful draining first, then bound process exit even in that case.
    watchdog = Timer(SHUTDOWN_TIMEOUT_S + 5, os._exit, args=(0,))
    watchdog.daemon = True

    async def run() -> None:
        loop = asyncio.get_running_loop()
        stop = asyncio.Event()
        stop_requested = False

        def shutdown(signum: int, frame: FrameType | None) -> None:
            nonlocal stop_requested
            if not stop_requested:
                stop_requested = True
                watchdog.start()
                loop.call_soon_threadsafe(stop.set)

        signal.signal(signal.SIGTERM, shutdown)
        signal.signal(signal.SIGINT, shutdown)
        await run_worker(
            engine, runner, concurrency, poll_interval_s, stop, database_executor, metrics, notifier
        )

    try:
        server, thread = start_http_server(port, registry=metrics.registry)
        try:
            asyncio.run(run())
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
    finally:
        webhook_executor.shutdown(wait=True, cancel_futures=True)
        database_executor.shutdown(wait=True, cancel_futures=True)
        engine.dispose()
        watchdog.cancel()


if __name__ == "__main__":
    main()
