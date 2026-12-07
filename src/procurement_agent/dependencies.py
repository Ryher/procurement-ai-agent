"""FastAPI dependencies. Tests override them through `create_app(...)` arguments or
`app.dependency_overrides`.

`get_llm` follows in M4.
"""

from collections.abc import Iterator

from fastapi import Request
from sqlalchemy.orm import Session

from procurement_agent.config import Settings, get_settings
from procurement_agent.erp.client import ErpClient


def get_session(request: Request) -> Iterator[Session]:
    with request.app.state.session_factory() as session:
        yield session


def get_app_settings() -> Settings:
    return get_settings()


def get_erp_client(request: Request) -> ErpClient:
    return request.app.state.erp_client
