from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy import Engine

from procurement_agent.api.routes import router
from procurement_agent.config import get_settings
from procurement_agent.db.seed import init_db
from procurement_agent.db.session import make_engine, make_session_factory


def create_app(engine: Engine | None = None) -> FastAPI:
    """Build the app. Tests pass their own (SQLite) engine, so startup never touches PostgreSQL."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        db_engine = engine or make_engine(get_settings().database_url)
        app.state.session_factory = make_session_factory(db_engine)
        init_db(db_engine, app.state.session_factory)
        yield
        if engine is None:
            db_engine.dispose()

    app = FastAPI(
        title="Procurement AI Agent",
        description="Turns free-text purchase requests into ERP purchase requisitions.",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.include_router(router)
    return app


app = create_app()
