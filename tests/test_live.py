"""Smoke test against the real Claude API (SPEC §13, optional).

Deselected by default; run with `uv run pytest -m live`. Uses the model and key from `.env`
and the in-process ERP simulator, so only the LLM calls leave the machine (a few cents at
most; well under one cent with claude-haiku-5-5).
"""

import pytest
from sqlalchemy.orm import Session

from procurement_agent.agent.llm import AnthropicLLMClient
from procurement_agent.agent.orchestrator import Orchestrator
from procurement_agent.config import Settings
from procurement_agent.domain.state import Status
from procurement_agent.erp.client import ErpClient

settings = Settings()

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(settings.anthropic_api_key is None, reason="ANTHROPIC_API_KEY not set"),
]


@pytest.fixture
def orchestrator(session: Session, erp_client: ErpClient) -> Orchestrator:
    return Orchestrator(session, AnthropicLLMClient(settings), erp_client, settings)


def test_live_happy_path(orchestrator: Orchestrator) -> None:
    request = orchestrator.create_request(
        "We need 2 ergonomic office chairs for HR, cost center HR-400.", "Jane Doe"
    )
    assert request.status == Status.SUBMITTED, request.last_error
    assert [(line["sku"], line["quantity"]) for line in request.lines] == [("FUR-CHR-ERG", 2)]


def test_live_out_of_catalog_is_rejected(orchestrator: Orchestrator) -> None:
    request = orchestrator.create_request("Please order a company car.", "Jane Doe")
    assert request.status == Status.REJECTED, request.last_error
