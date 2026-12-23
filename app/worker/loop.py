import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError

from app.checks.policy import CheckKind
from app.checks.runner import CheckRunner
from app.db.queue import Claim, apply_result, claim_due

logger = logging.getLogger(__name__)
SHUTDOWN_TIMEOUT_S = 15


async def check_one(
    engine: Engine, runner: CheckRunner, claim: Claim, database_executor: ThreadPoolExecutor
) -> None:
    try:
        outcome = await runner.run(CheckKind(claim.kind), claim.target, claim.timeout_ms)
    except Exception:
        logger.error("asset_id=%s code=check_unexpected", claim.asset_id)
        return

    try:
        result = await asyncio.get_running_loop().run_in_executor(
            database_executor, apply_result, engine, claim, outcome
        )
    except SQLAlchemyError:
        logger.error("asset_id=%s code=apply_database_error", claim.asset_id)
        return
    except Exception:
        logger.error("asset_id=%s code=apply_unexpected", claim.asset_id)
        return

    if not result.applied:
        logger.info("asset_id=%s code=discarded", claim.asset_id)
    else:
        logger.info("asset_id=%s code=%s", claim.asset_id, outcome.error or "ok")


async def run_worker(
    engine: Engine,
    runner: CheckRunner,
    concurrency: int,
    poll_interval_s: float,
    stop: asyncio.Event,
    database_executor: ThreadPoolExecutor,
) -> None:
    event_loop = asyncio.get_running_loop()
    tasks: set[asyncio.Task[None]] = set()
    try:
        while not stop.is_set():
            tasks = {task for task in tasks if not task.done()}
            free = concurrency - len(tasks)
            if free:
                try:
                    claims = await event_loop.run_in_executor(
                        database_executor, claim_due, engine, free
                    )
                except SQLAlchemyError:
                    logger.error("code=claim_database_error")
                else:
                    for claim in claims:
                        if stop.is_set():
                            break
                        tasks.add(
                            asyncio.create_task(check_one(engine, runner, claim, database_executor))
                        )

            try:
                await asyncio.wait_for(stop.wait(), timeout=poll_interval_s)
            except TimeoutError:
                pass
    finally:
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=SHUTDOWN_TIMEOUT_S)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
