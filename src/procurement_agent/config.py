from decimal import Decimal
from functools import lru_cache
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Agent-service configuration, read from environment variables and `.env` (SPEC §11)."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # LLM
    anthropic_api_key: SecretStr | None = None
    llm_model: str = "claude-haiku-5-5"  # cheapest current model; passed all demo scenarios
    llm_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    llm_refusal_fallback: bool = False  # only Opus/Sonnet have server-side fallbacks
    max_agent_steps: int = 10

    # State handling
    stale_after_s: int = 120

    # Infrastructure
    database_url: str = "postgresql+psycopg://procurement:procurement@localhost:5432/procurement"
    erp_base_url: str = "http://localhost:8001"
    erp_timeout_s: float = 3.0
    erp_max_attempts: int = 3

    # Business rules
    approval_threshold_eur: Decimal = Decimal("5000")


@lru_cache
def get_settings() -> Settings:
    return Settings()
