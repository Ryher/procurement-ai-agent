"""FastAPI dependencies. Tests override them through `app.dependency_overrides`.

`get_erp_client` (M3) and `get_llm` (M4) are added in later milestones.
"""

from collections.abc import Iterator

from fastapi import Request
from sqlalchemy.orm import Session

from procurement_agent.config import Settings, get_settings


def get_session(request: Request) -> Iterator[Session]:
    with request.app.state.session_factory() as session:
        yield session


def get_app_settings() -> Settings:
    return get_settings()
