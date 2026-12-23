from time import monotonic

import pytest
from sqlalchemy import Engine, text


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
    pytest.fail("transactions did not reach the row lock")
