import os
from collections.abc import Iterator
from uuid import uuid4

import pytest
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import make_url

from alembic import command
from alembic.config import Config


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
