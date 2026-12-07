import os
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from erp_simulator.main import SimulatorSettings
from erp_simulator.main import create_app as create_erp_app
from procurement_agent.config import Settings
from procurement_agent.db.models import Base
from procurement_agent.db.seed import init_db
from procurement_agent.db.session import make_session_factory
from procurement_agent.dependencies import get_app_settings
from procurement_agent.erp.client import ErpClient
from procurement_agent.main import create_app
from tests.fakes import FakeLLM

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
def test_settings() -> Settings:
    """Settings without the developer's .env file."""
    return Settings(_env_file=None)


@pytest.fixture
def erp_http() -> Iterator[TestClient]:
    """The real ERP simulator app, in-process. Also used to schedule failures and to count
    stored requisitions."""
    app = create_erp_app(SimulatorSettings(_env_file=None, erp_timeout_sleep_s=0))
    with TestClient(app, base_url="http://erp") as client:
        yield client


@pytest.fixture
def erp_client(erp_http: TestClient) -> ErpClient:
    return ErpClient(http_client=erp_http, max_attempts=3, backoff_initial_s=0)


@pytest.fixture
def llm() -> FakeLLM:
    """Empty script; tests append responses to `llm.responses`."""
    return FakeLLM()


@pytest.fixture
def client(
    engine: Engine,
    session_factory: sessionmaker[Session],
    erp_client: ErpClient,
    llm: FakeLLM,
    test_settings: Settings,
) -> Iterator[TestClient]:
    app = create_app(engine=engine, erp_client=erp_client, llm=llm)
    app.dependency_overrides[get_app_settings] = lambda: test_settings
    with TestClient(app) as c:  # the context manager runs the lifespan (create_all + seed)
        yield c
