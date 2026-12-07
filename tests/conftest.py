import os
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from procurement_agent.db.models import Base
from procurement_agent.db.seed import init_db
from procurement_agent.db.session import make_session_factory
from procurement_agent.main import create_app

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")


@pytest.fixture
def engine() -> Iterator[Engine]:
    if TEST_DATABASE_URL:
        # Optional: run the suite against a real PostgreSQL (row locks, Numeric, time zones).
        # The database is wiped before and after every test.
        eng = create_engine(TEST_DATABASE_URL)
        Base.metadata.drop_all(eng)
        yield eng
        Base.metadata.drop_all(eng)
        eng.dispose()
        return

    # StaticPool + check_same_thread=False: every session and the TestClient thread see the same
    # in-memory database (SPEC §13).
    eng = create_engine(
        "sqlite+pysqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    yield eng
    eng.dispose()


@pytest.fixture
def session_factory(engine: Engine) -> sessionmaker[Session]:
    factory = make_session_factory(engine)
    init_db(engine, factory)
    return factory


@pytest.fixture
def session(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    with session_factory() as s:
        yield s


@pytest.fixture
def client(engine: Engine) -> Iterator[TestClient]:
    app = create_app(engine=engine)
    with TestClient(app) as c:  # the context manager runs the lifespan (create_all + seed)
        yield c
