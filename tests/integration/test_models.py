import os
from collections.abc import Iterator
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import Connection, Engine, create_engine, delete, insert, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from alembic import command
from alembic.config import Config
from app.db.models import Asset, CheckResult, Incident

AT = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture(scope="module")
def database() -> Iterator[Engine]:
    url = make_url(os.environ["DATABASE_URL"])
    name = f"netmon_test_{uuid4().hex}"
    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    test_url = url.set(database=name)
    engine = create_engine(test_url)
    try:
        with admin.connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{name}"'))
        try:
            with pytest.MonkeyPatch.context() as patch:
                patch.setenv("DATABASE_URL", test_url.render_as_string(hide_password=False))
                command.upgrade(Config("alembic.ini"), "head")
                yield engine
        finally:
            engine.dispose()
            with admin.connect() as connection:
                connection.execute(text(f'DROP DATABASE "{name}"'))
    finally:
        admin.dispose()


@pytest.fixture
def connection(database: Engine) -> Iterator[Connection]:
    with database.connect() as conn:
        transaction = conn.begin()
        try:
            yield conn
        finally:
            transaction.rollback()


def add_asset(conn: Connection, **overrides: object) -> int:
    values = dict(
        name="synthetic asset",
        kind="http",
        target="https://example.invalid",
        interval_s=1,
        timeout_ms=1,
    )
    return conn.execute(
        insert(Asset).values(**(values | overrides)).returning(Asset.id)
    ).scalar_one()


def test_migration(database: Engine) -> None:
    config = Config("alembic.ini")
    command.check(config)
    command.downgrade(config, "base")
    assert set(inspect(database).get_table_names()) == {"alembic_version"}
    command.upgrade(config, "head")
    command.check(config)
    assert set(inspect(database).get_table_names()) == {
        "alembic_version",
        "asset",
        "check_result",
        "incident",
    }


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"kind": "bad"}, "ck_asset_kind"),
        ({"state": "bad"}, "ck_asset_state"),
        ({"interval_s": 0}, "ck_asset_interval"),
        ({"timeout_ms": 0}, "ck_asset_timeout"),
        ({"timeout_ms": 10001}, "ck_asset_timeout"),
        ({"fail_threshold": 0}, "ck_asset_fail_threshold"),
        ({"recover_threshold": 0}, "ck_asset_recover_threshold"),
        ({"claim_token": uuid4()}, "ck_asset_claim_pair"),
        ({"lease_until": AT}, "ck_asset_claim_pair"),
    ],
)
def test_asset_constraints(
    connection: Connection, overrides: dict[str, object], constraint: str
) -> None:
    with pytest.raises(IntegrityError, match=constraint):
        add_asset(connection, **overrides)


@pytest.mark.parametrize(
    ("kind", "state"), [("http", "unknown"), ("tcp", "ok"), ("ping", "degraded"), ("http", "down")]
)
def test_asset_valid_values(connection: Connection, kind: str, state: str) -> None:
    token = uuid4()
    asset_id = add_asset(
        connection,
        kind=kind,
        state=state,
        timeout_ms=10000,
        fail_threshold=1,
        recover_threshold=1,
        claim_token=token,
        lease_until=AT,
    )
    row = connection.execute(select(Asset).where(Asset.id == asset_id)).one()
    assert (row.kind, row.state, row.claim_token, row.lease_until) == (kind, state, token, AT)
    assert row.lease_until.tzinfo is not None


def test_asset_defaults(connection: Connection) -> None:
    asset_id = add_asset(connection)
    row = connection.execute(select(Asset).where(Asset.id == asset_id)).one()
    assert (row.state, row.fail_streak, row.success_streak) == ("unknown", 0, 0)
    assert (row.fail_threshold, row.recover_threshold, row.enabled) == (2, 2, True)
    assert row.claim_token is None and row.lease_until is None
    assert row.next_check_at.tzinfo is not None


def test_attempt_id_unique(connection: Connection) -> None:
    attempt = uuid4()
    first = add_asset(connection)
    second = add_asset(connection)
    result = dict(attempt_id=attempt, at=AT, success=True, latency_ms=1.25)
    connection.execute(insert(CheckResult).values(asset_id=first, **result))
    with pytest.raises(IntegrityError, match="check_result_attempt_id_key"):
        connection.execute(insert(CheckResult).values(asset_id=second, **result))


def test_only_one_open_incident(connection: Connection) -> None:
    first = add_asset(connection)
    second = add_asset(connection)
    incident = insert(Incident).values(opened_at=AT, reason="check_failed")
    connection.execute(incident.values(asset_id=first, closed_at=AT, close_reason="recovered"))
    connection.execute(incident.values(asset_id=first, closed_at=AT, close_reason="recovered"))
    connection.execute(incident.values(asset_id=first))
    connection.execute(incident.values(asset_id=second))
    with pytest.raises(IntegrityError, match="ix_incident_open_asset"):
        connection.execute(incident.values(asset_id=first))


def test_asset_delete_cascades(connection: Connection) -> None:
    first = add_asset(connection)
    second = add_asset(connection)
    for asset_id in (first, second):
        connection.execute(
            insert(CheckResult).values(
                asset_id=asset_id, attempt_id=uuid4(), at=AT, success=False, error="failed"
            )
        )
        connection.execute(
            insert(Incident).values(asset_id=asset_id, opened_at=AT, reason="failed")
        )
    connection.execute(delete(Asset).where(Asset.id == first))
    assert connection.execute(select(CheckResult.asset_id)).scalars().all() == [second]
    assert connection.execute(select(Incident.asset_id)).scalars().all() == [second]


def test_indexes_and_timestamp_types(database: Engine) -> None:
    inspector = inspect(database)
    indexes = {index["name"]: index for index in inspector.get_indexes("asset")}
    queue = indexes["ix_asset_enabled_next_check_at"]
    assert queue["column_names"] == ["next_check_at"]
    assert queue["dialect_options"]["postgresql_where"] == "enabled"
    indexes = {index["name"]: index for index in inspector.get_indexes("check_result")}
    assert indexes["ix_check_result_asset_at"]["column_names"] == ["asset_id", "at"]
    for table, columns in {
        "asset": ("next_check_at", "lease_until"),
        "check_result": ("at",),
        "incident": ("opened_at", "closed_at"),
    }.items():
        types = {column["name"]: column["type"] for column in inspector.get_columns(table)}
        for column in columns:
            assert types[column].timezone is True
