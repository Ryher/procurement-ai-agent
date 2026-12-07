from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy import Engine

from procurement_agent.agent.llm import LLMClient
from procurement_agent.api.routes import register_exception_handlers, router
from procurement_agent.config import get_settings
from procurement_agent.db.seed import init_db
from procurement_agent.db.session import make_engine, make_session_factory
from procurement_agent.erp.client import ErpClient


def create_app(
    engine: Engine | None = None,
    erp_client: ErpClient | None = None,
    llm: LLMClient | None = None,
) -> FastAPI:
    """Build the app. Tests pass their own engine, ERP client and LLM, so startup never
    touches PostgreSQL or the network."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        settings = get_settings()
        db_engine = engine or make_engine(settings.database_url)
        app.state.session_factory = make_session_factory(db_engine)
        app.state.erp_client = erp_client or ErpClient(
            base_url=settings.erp_base_url,
            timeout_s=settings.erp_timeout_s,
            max_attempts=settings.erp_max_attempts,
        )
        app.state.llm = llm  # None: created on first use (see dependencies.get_llm)
        init_db(db_engine, app.state.session_factory)
        yield
        if erp_client is None:
            app.state.erp_client.close()
        if engine is None:
            db_engine.dispose()

    app = FastAPI(
        title="Procurement AI Agent",
        description="Turns free-text purchase requests into ERP purchase requisitions.",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.include_router(router)
    register_exception_handlers(app)
    return app


app = create_app()
