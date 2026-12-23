import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event
from time import monotonic
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy import Engine, delete, event, func, insert, select, text, update
from sqlalchemy.orm import Session

from app.checks.result import CheckError, CheckOutcome
from app.checks.runner import CheckRunner
from app.db.models import Asset, CheckResult, Incident
from app.db.queue import ApplyResult, Claim, apply_result, claim_due
from app.worker import __main__ as entry
from app.worker.loop import run_worker

PAST = datetime(2000, 1, 1, tzinfo=UTC)
FUTURE = datetime(2099, 1, 1, tzinfo=UTC)
FAILURE = CheckOutcome(False, error=CheckError.TIMEOUT)
SUCCESS = CheckOutcome(True, latency_ms=2.5)


@pytest.fixture(autouse=True)
def clean_assets(database: Engine) -> None:
    with database.begin() as conn:
        conn.execute(delete(Asset))


def add_asset(database: Engine, **overrides: object) -> int:
    values = dict(
        name="synthetic asset",
        kind="http",
        target="https://example.invalid",
        interval_s=60,
        timeout_ms=1000,
        next_check_at=PAST,
    )
    with database.begin() as conn:
        return conn.execute(
            insert(Asset).values(**(values | overrides)).returning(Asset.id)
        ).scalar_one()


def change_asset(database: Engine, asset_id: int, **values: object) -> None:
    with database.begin() as conn:
        conn.execute(update(Asset).where(Asset.id == asset_id).values(**values))


def snapshot(database: Engine) -> tuple[list, list, list]:
    with database.connect() as conn:
        return (
            conn.execute(select(Asset).order_by(Asset.id)).all(),
            conn.execute(select(CheckResult).order_by(CheckResult.id)).all(),
            conn.execute(select(Incident).order_by(Incident.id)).all(),
        )


def wait_for_lock_waiters(database: Engine, count: int) -> None:
    # Observe the actual PostgreSQL lock wait, without timing assumptions.
    deadline = monotonic() + 5
    statement = text(
        "SELECT count(*) FROM pg_stat_activity "
        "WHERE datname = current_database() AND wait_event_type = 'Lock' "
        "AND cardinality(pg_blocking_pids(pid)) > 0"
    )
    with database.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        while monotonic() < deadline:
            if conn.execute(statement).scalar_one() >= count:
                return
    pytest.fail("workers did not reach the row lock")


def test_claim_order_limit_and_skip_locked(database: Engine) -> None:
    newest = add_asset(database, next_check_at=PAST + timedelta(minutes=2))
    oldest = add_asset(database, next_check_at=PAST - timedelta(minutes=2))
    middle = add_asset(database)
    expired = add_asset(
        database,
        next_check_at=PAST + timedelta(minutes=1),
        claim_token=uuid4(),
        lease_until=PAST,
    )
    add_asset(database, enabled=False, next_check_at=PAST - timedelta(days=1))
    add_asset(database, next_check_at=FUTURE)
    add_asset(database, claim_token=uuid4(), lease_until=FUTURE)
    assert claim_due(database, 0) == []

    locked = Event()
    release = Event()

    def hold_first_claim(conn, cursor, statement, parameters, context, executemany):
        if "FOR UPDATE SKIP LOCKED" in statement and not locked.is_set():
            locked.set()
            assert release.wait(5)

    with database.connect() as conn:
        before = conn.scalar(select(func.clock_timestamp()))
    event.listen(database, "after_cursor_execute", hold_first_claim)
    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(claim_due, database, 2)
            try:
                assert locked.wait(5)
                second = workers.submit(claim_due, database, 2).result(timeout=5)
            finally:
                release.set()
            first_claims = first.result(timeout=5)
    finally:
        event.remove(database, "after_cursor_execute", hold_first_claim)

    assert [claim.asset_id for claim in first_claims] == [oldest, middle]
    assert [claim.asset_id for claim in second] == [expired, newest]
    assert len({claim.token for claim in first_claims + second}) == 4
    assert claim_due(database, 10) == []
    with database.connect() as conn:
        after = conn.scalar(select(func.clock_timestamp()))
        for claim in first_claims + second:
            row = conn.execute(select(Asset).where(Asset.id == claim.asset_id)).one()
            assert row.claim_token == claim.token
            assert (
                before + timedelta(seconds=30) <= row.lease_until <= after + timedelta(seconds=30)
            )


def test_abandoned_claim_expires_and_late_result_is_discarded(database: Engine) -> None:
    asset_id = add_asset(database)
    (old,) = claim_due(database, 1)
    assert claim_due(database, 1) == []
    change_asset(database, asset_id, lease_until=PAST)
    expired = snapshot(database)
    assert apply_result(database, old, FAILURE) == ApplyResult(False)
    assert snapshot(database) == expired

    (new,) = claim_due(database, 1)
    assert new.asset_id == old.asset_id and new.token != old.token
    reclaimed = snapshot(database)
    assert apply_result(database, old, FAILURE) == ApplyResult(False)
    assert snapshot(database) == reclaimed

    assert apply_result(database, new, SUCCESS) == ApplyResult(True)
    applied = snapshot(database)
    assert apply_result(database, old, FAILURE) == ApplyResult(False)
    assert apply_result(database, new, SUCCESS) == ApplyResult(False)
    assert snapshot(database) == applied
    assets, results, incidents = applied
    assert len(results) == 1 and not incidents
    assert results[0].attempt_id == new.token
    assert results[0].success and results[0].latency_ms == 2.5
    assert assets[0].state == "ok"
    assert assets[0].claim_token is None and assets[0].lease_until is None
    assert assets[0].next_check_at == results[0].at + timedelta(seconds=60)
    assert claim_due(database, 1) == []


@pytest.mark.parametrize("deleted", [False, True])
def test_disabled_or_deleted_asset_discards_result(database: Engine, deleted: bool) -> None:
    asset_id = add_asset(database)
    (claim,) = claim_due(database, 1)
    if deleted:
        with database.begin() as conn:
            conn.execute(delete(Asset).where(Asset.id == asset_id))
    else:
        change_asset(database, asset_id, enabled=False)
    before = snapshot(database)
    assert apply_result(database, claim, FAILURE) == ApplyResult(False)
    assert snapshot(database) == before


def test_lease_expires_while_application_waits_for_lock(database: Engine) -> None:
    asset_id = add_asset(database)
    (claim,) = claim_due(database, 1)
    with ThreadPoolExecutor(max_workers=1) as workers:
        with database.begin() as locker:
            locker.execute(select(Asset).where(Asset.id == asset_id).with_for_update())
            result = workers.submit(apply_result, database, claim, FAILURE)
            wait_for_lock_waiters(database, 1)
            locker.execute(
                update(Asset).where(Asset.id == asset_id).values(lease_until=func.clock_timestamp())
            )
        assert result.result(timeout=5) == ApplyResult(False)
    assets, results, incidents = snapshot(database)
    assert not results and not incidents
    assert assets[0].state == "unknown" and assets[0].next_check_at == PAST
    assert assets[0].claim_token == claim.token


def apply_twice_concurrently(
    database: Engine, claim: Claim, outcome: CheckOutcome
) -> list[ApplyResult]:
    with ThreadPoolExecutor(max_workers=2) as workers:
        with database.begin() as locker:
            locker.execute(select(Asset).where(Asset.id == claim.asset_id).with_for_update())
            applications = [
                workers.submit(apply_result, database, claim, outcome) for _ in range(2)
            ]
            wait_for_lock_waiters(database, 2)
        return [future.result(timeout=5) for future in applications]


def test_concurrent_duplicate_opens_and_closes_incident_once(database: Engine) -> None:
    asset_id = add_asset(database)
    (claim,) = claim_due(database, 1)
    assert apply_result(database, claim, FAILURE) == ApplyResult(True)
    assert snapshot(database)[0][0].state == "degraded"
    change_asset(database, asset_id, next_check_at=PAST)
    (claim,) = claim_due(database, 1)
    results = apply_twice_concurrently(database, claim, FAILURE)
    assert results.count(ApplyResult(True, opened_incident=True)) == 1
    assert results.count(ApplyResult(False)) == 1
    assets, checks, incidents = snapshot(database)
    assert (assets[0].state, assets[0].fail_streak, assets[0].success_streak) == ("down", 2, 0)
    assert len(checks) == 2 and len(incidents) == 1
    assert incidents[0].reason == CheckError.TIMEOUT
    assert incidents[0].opened_at == checks[1].at and incidents[0].closed_at is None

    change_asset(database, asset_id, next_check_at=PAST)
    (claim,) = claim_due(database, 1)
    assert apply_result(database, claim, SUCCESS) == ApplyResult(True)
    assert snapshot(database)[0][0].state == "down"
    change_asset(database, asset_id, next_check_at=PAST)
    (claim,) = claim_due(database, 1)
    results = apply_twice_concurrently(database, claim, SUCCESS)
    assert results.count(ApplyResult(True, closed_incident=True)) == 1
    assert results.count(ApplyResult(False)) == 1
    assets, checks, incidents = snapshot(database)
    assert (assets[0].state, assets[0].fail_streak, assets[0].success_streak) == ("ok", 0, 2)
    assert len(checks) == 4 and len(incidents) == 1
    assert incidents[0].closed_at == checks[3].at
    assert incidents[0].close_reason == "recovered"


def test_application_rolls_back_all_writes_on_failure(database: Engine) -> None:
    add_asset(database, fail_threshold=1)
    (claim,) = claim_due(database, 1)
    before = snapshot(database)

    def fail_after_flush(session, flush_context):
        raise RuntimeError("synthetic failure after writes")

    event.listen(Session, "after_flush", fail_after_flush)
    try:
        with pytest.raises(RuntimeError, match="synthetic failure"):
            apply_result(database, claim, FAILURE)
    finally:
        event.remove(Session, "after_flush", fail_after_flush)

    assert snapshot(database) == before
    assert apply_result(database, claim, FAILURE) == ApplyResult(True, opened_incident=True)


def test_worker_checks_outside_transaction_and_drains_on_stop(database: Engine) -> None:
    asset_id = add_asset(database)

    async def scenario(database_executor):
        stop = asyncio.Event()

        async def check(kind, target, timeout_ms):
            # Another connection can see the committed claim and lock the row immediately.
            with database.begin() as conn:
                asset = conn.execute(
                    select(Asset).where(Asset.id == asset_id).with_for_update(nowait=True)
                ).one()
                assert asset.claim_token is not None
                assert asset.lease_until is not None
            stop.set()
            return SUCCESS

        runner = Mock(spec=CheckRunner)
        runner.run = AsyncMock(side_effect=check)
        await asyncio.wait_for(
            run_worker(database, runner, 1, 60, stop, database_executor), timeout=5
        )
        runner.run.assert_awaited_once()

    with ThreadPoolExecutor(max_workers=2) as executor:
        asyncio.run(scenario(executor))
    assets, results, incidents = snapshot(database)
    assert len(results) == 1 and not incidents
    assert assets[0].state == "ok" and assets[0].claim_token is None


def test_worker_database_work_survives_saturated_dns_executor(database: Engine) -> None:
    add_asset(database)

    async def scenario(database_executor):
        running_loop = asyncio.get_running_loop()
        running_loop.set_default_executor(ThreadPoolExecutor(max_workers=2))
        release = Event()
        started = [asyncio.Event(), asyncio.Event()]

        def blocked_dns(ready):
            running_loop.call_soon_threadsafe(ready.set)
            release.wait()

        blocked = [running_loop.run_in_executor(None, blocked_dns, ready) for ready in started]
        stop = asyncio.Event()

        async def check(kind, target, timeout_ms):
            stop.set()
            return SUCCESS

        runner = Mock(spec=CheckRunner)
        runner.run = AsyncMock(side_effect=check)
        try:
            await asyncio.wait_for(asyncio.gather(*(ready.wait() for ready in started)), timeout=2)
            await asyncio.wait_for(
                run_worker(database, runner, 1, 60, stop, database_executor), timeout=2
            )
            runner.run.assert_awaited_once()
            assets, results, incidents = snapshot(database)
            assert len(results) == 1 and not incidents
            assert assets[0].state == "ok" and assets[0].claim_token is None
            assert all(not future.done() for future in blocked)
        finally:
            release.set()
            await asyncio.gather(*blocked)

    with ThreadPoolExecutor(max_workers=2) as executor:
        asyncio.run(scenario(executor))


def test_worker_database_connection_timeouts(database: Engine, monkeypatch) -> None:
    async def inspect_connection(engine, *args):
        with engine.connect() as conn:
            assert conn.scalar(text("SHOW statement_timeout")) == "5s"
            parameters = conn.connection.driver_connection.info.get_parameters()
            assert parameters.get("keepalives", "1") == "1"
            assert parameters.get("keepalives_idle") == "5"
            assert parameters.get("keepalives_interval") == "2"
            assert parameters.get("keepalives_count") == "3"
            assert parameters.get("tcp_user_timeout") == "10000"

    monkeypatch.setattr(entry, "run_worker", inspect_connection)
    monkeypatch.setattr(entry.signal, "signal", Mock())
    monkeypatch.setenv("ALLOWED_PRIVATE_NETWORKS", "")
    monkeypatch.setenv("WORKER_CONCURRENCY", "1")
    monkeypatch.setenv("WORKER_POLL_INTERVAL_S", "1")
    entry.main()
