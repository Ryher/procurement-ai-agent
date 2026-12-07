import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from erp_simulator.main import SimulatorSettings
from erp_simulator.main import create_app as create_erp_app
from procurement_agent.agent import tools as tools_module
from procurement_agent.agent.orchestrator import NOT_EXECUTED, Orchestrator
from procurement_agent.config import Settings
from procurement_agent.db.models import Article, CostCenter, PurchaseRequest, RequestEvent
from procurement_agent.domain.state import InvalidTransition, Status
from procurement_agent.erp.client import ErpClient
from tests.fakes import FakeLLM, assistant, refusal, text, tool_use, truncated


@pytest.fixture
def erp_http() -> Iterator[TestClient]:
    app = create_erp_app(SimulatorSettings(_env_file=None, erp_timeout_sleep_s=0))
    with TestClient(app, base_url="http://erp") as client:
        yield client


@pytest.fixture
def erp_client(erp_http: TestClient) -> ErpClient:
    return ErpClient(http_client=erp_http, max_attempts=3, backoff_initial_s=0)


def make(
    session: Session, erp_client: ErpClient, *responses: Any, **settings: Any
) -> tuple[Orchestrator, FakeLLM]:
    llm = FakeLLM(*responses)
    return Orchestrator(session, llm, erp_client, Settings(_env_file=None, **settings)), llm


def aid(session: Session, sku: str) -> int:
    return session.scalar(select(Article.id).where(Article.sku == sku))


def search(query: str) -> dict:
    return tool_use("search_articles", {"query": query, "category": "any"})


def propose(session: Session, cost_center: str, *lines: tuple[str, int]) -> dict:
    return tool_use(
        "propose_requisition",
        {
            "cost_center_code": cost_center,
            "lines": [{"article_id": aid(session, sku), "quantity": q} for sku, q in lines],
            "justification": "test",
        },
    )


def events(session: Session, request: PurchaseRequest, event_type: str) -> list[dict]:
    stmt = (
        select(RequestEvent)
        .where(RequestEvent.request_id == request.id, RequestEvent.type == event_type)
        .order_by(RequestEvent.id)
    )
    return [e.data for e in session.scalars(stmt)]


def roles(request: PurchaseRequest) -> list[str]:
    return [m["role"] for m in request.conversation]


def spent(session: Session, code: str) -> Decimal:
    session.expire_all()
    return session.get(CostCenter, code).spent


# --- happy path ----------------------------------------------------------------------------


def test_happy_path_submits_and_charges_budget(
    session: Session, erp_client: ErpClient, erp_http: TestClient
) -> None:
    orch, llm = make(
        session,
        erp_client,
        assistant(search("ergonomic office chair")),
        assistant(propose(session, "HR-400", ("FUR-CHR-ERG", 2))),
    )

    request = orch.create_request("We need 2 ergonomic office chairs for HR, HR-400.", "Jane")

    assert request.status == Status.SUBMITTED
    assert request.erp_requisition_number == "PR-10001"
    assert request.total_amount == Decimal("900.00")
    assert request.lines[0]["unit_price"] == "450.00"
    assert spent(session, "HR-400") == Decimal("2900.00")  # 8,000 -> 7,100 remaining
    assert roles(request) == ["user", "assistant", "user", "assistant", "user"]
    assert len(erp_http.get("/purchase-requisitions").json()) == 1

    # First message format and the search result the model saw on step 2.
    first = llm.requests[0]["messages"][0]["content"][0]["text"]
    assert (
        first
        == "Requester: Jane\n\nPurchase request:\nWe need 2 ergonomic office chairs for HR, HR-400."
    )
    search_result = json.loads(llm.requests[1]["messages"][2]["content"][0]["content"])
    assert search_result["results"][0]["sku"] == "FUR-CHR-ERG"

    statuses = [e["to"] for e in events(session, request, "status_changed")]
    assert statuses == ["RECEIVED", "PROCESSING", "SUBMITTING", "SUBMITTED"]
    assert [e["outcome"] for e in events(session, request, "erp_attempt")] == ["success"]
    assert [e["name"] for e in events(session, request, "tool_call")] == [
        "search_articles",
        "propose_requisition",
    ]


def test_thinking_blocks_are_sent_back_unchanged(session: Session, erp_client: ErpClient) -> None:
    first = assistant(search("chair"))
    orch, llm = make(
        session, erp_client, first, assistant(propose(session, "HR-400", ("FUR-CHR-STD", 1)))
    )

    orch.create_request("1 chair, HR-400")

    sent_back = llm.requests[1]["messages"][1]["content"][0]
    assert sent_back == {
        "type": "thinking",
        "thinking": "",
        "signature": first.content[0].signature,
    }


def test_system_prompt_lists_cost_centers(session: Session, erp_client: ErpClient) -> None:
    orch, llm = make(session, erp_client, assistant(tool_use("reject_request", {"reason": "x"})))
    orch.create_request("hello")
    system = llm.requests[0]["system"]
    for line in ["- HR-400: HR", "- IT-300: IT", "- MKT-100: Marketing", "- SAL-200: Sales"]:
        assert line in system


# --- self-correction and terminal tools ----------------------------------------------------


def test_invalid_proposal_comes_back_as_tool_error_and_model_corrects_itself(
    session: Session, erp_client: ErpClient
) -> None:
    bad = tool_use(
        "propose_requisition",
        {
            "cost_center_code": "HR-400",
            "lines": [{"article_id": 99999, "quantity": 2}],
            "justification": "x",
        },
    )
    orch, llm = make(
        session,
        erp_client,
        assistant(bad),
        assistant(propose(session, "HR-400", ("FUR-CHR-ERG", 2))),
    )

    request = orch.create_request("2 chairs, HR-400")

    assert request.status == Status.SUBMITTED
    error_result = llm.requests[1]["messages"][-1]["content"][0]
    assert error_result["is_error"] is True
    assert json.loads(error_result["content"])["errors"][0]["code"] == "UNKNOWN_ARTICLE"


def test_only_the_first_terminal_tool_runs(session: Session, erp_client: ErpClient) -> None:
    orch, _ = make(
        session,
        erp_client,
        assistant(
            tool_use("ask_clarification", {"question": "Which model?"}),
            propose(session, "HR-400", ("FUR-CHR-ERG", 2)),
        ),
    )

    request = orch.create_request("chairs")

    assert request.status == Status.NEEDS_CLARIFICATION
    assert request.clarification_question == "Which model?"
    assert request.total_amount is None
    results = request.conversation[-1]["content"]
    assert [r["is_error"] for r in results] == [False, True]
    assert results[1]["content"] == NOT_EXECUTED


def test_non_terminal_tools_before_a_terminal_one_run(
    session: Session, erp_client: ErpClient
) -> None:
    orch, _ = make(
        session,
        erp_client,
        assistant(search("chair"), tool_use("reject_request", {"reason": "no"})),
    )
    request = orch.create_request("chairs")
    assert request.status == Status.REJECTED
    assert [r["is_error"] for r in request.conversation[-1]["content"]] == [False, False]


def test_reject_request_tool(session: Session, erp_client: ErpClient) -> None:
    orch, _ = make(
        session,
        erp_client,
        assistant(search("car")),
        assistant(tool_use("reject_request", {"reason": "The catalog has no vehicles."})),
    )
    request = orch.create_request("Please order a company car.")
    assert request.status == Status.REJECTED
    assert request.rejection_reason == "The catalog has no vehicles."


def test_check_budget_tool(session: Session, erp_client: ErpClient) -> None:
    orch, llm = make(
        session,
        erp_client,
        assistant(tool_use("check_budget", {"cost_center_code": "MKT-100", "amount": "9500.00"})),
        assistant(tool_use("reject_request", {"reason": "x"})),
    )
    orch.create_request("x")
    result = json.loads(llm.requests[1]["messages"][-1]["content"][0]["content"])
    assert result == {
        "exists": True,
        "name": "Marketing",
        "remaining": "3500.00",
        "sufficient": False,
    }


# --- clarification and reply ---------------------------------------------------------------


def test_reply_after_ask_clarification_keeps_tool_pairing(
    session: Session, erp_client: ErpClient
) -> None:
    orch, llm = make(
        session,
        erp_client,
        assistant(search("laptop")),
        assistant(tool_use("ask_clarification", {"question": "Which laptop and how many?"})),
        assistant(propose(session, "SAL-200", ("IT-LAP-14", 3))),
    )

    request = orch.create_request("I need laptops for the sales team.")
    assert request.status == Status.NEEDS_CLARIFICATION

    request = orch.reply(request.id, "3 of the 14 inch one")

    assert request.status == Status.SUBMITTED
    assert request.clarification_question is None
    last_user = llm.requests[2]["messages"][-1]["content"]
    assert [b["type"] for b in last_user] == ["tool_result", "text"]
    assert last_user[1]["text"] == "User reply: 3 of the 14 inch one"


def test_reply_after_end_turn_question(session: Session, erp_client: ErpClient) -> None:
    orch, llm = make(
        session,
        erp_client,
        assistant(text("Which cost center should I use?")),
        assistant(propose(session, "IT-300", ("IT-MON-24", 2))),
    )

    request = orch.create_request("2 monitors")
    assert request.status == Status.NEEDS_CLARIFICATION
    assert request.clarification_question == "Which cost center should I use?"
    assert roles(request) == ["user", "assistant"]

    request = orch.reply(request.id, "IT-300")

    assert request.status == Status.SUBMITTED
    assert llm.requests[1]["messages"][-1] == {
        "role": "user",
        "content": [{"type": "text", "text": "User reply: IT-300"}],
    }


def test_reply_in_wrong_status_is_rejected(session: Session, erp_client: ErpClient) -> None:
    orch, _ = make(session, erp_client, assistant(tool_use("reject_request", {"reason": "x"})))
    request = orch.create_request("x")
    with pytest.raises(InvalidTransition):
        orch.reply(request.id, "hello")


# --- approval ------------------------------------------------------------------------------


def test_rule_violations_require_approval_then_approve(
    session: Session, erp_client: ErpClient
) -> None:
    orch, _ = make(session, erp_client, assistant(propose(session, "MKT-100", ("IT-LAP-16", 5))))

    request = orch.create_request("5 Laptop 16 Pro for marketing, MKT-100.")

    assert request.status == Status.PENDING_APPROVAL
    assert request.total_amount == Decimal("9500.00")
    assert request.approval_reasons == ["BUDGET_EXCEEDED", "ABOVE_THRESHOLD"]
    assert spent(session, "MKT-100") == Decimal("16500.00")  # not charged yet

    request = orch.approve(request.id, "Max Boss", "ok for Q4")

    assert request.status == Status.SUBMITTED
    assert request.decided_by == "Max Boss"
    assert request.decision_comment == "ok for Q4"
    assert spent(session, "MKT-100") == Decimal("26000.00")  # approval overrides the budget


def test_approver_rejects(session: Session, erp_client: ErpClient) -> None:
    orch, _ = make(session, erp_client, assistant(propose(session, "MKT-100", ("IT-LAP-16", 5))))
    request = orch.create_request("5 laptops")

    request = orch.reject(request.id, "Max Boss", None)

    assert request.status == Status.REJECTED
    assert request.rejection_reason == "Rejected by approver"
    assert request.decided_by == "Max Boss"
    with pytest.raises(InvalidTransition):
        orch.approve(request.id, "Max Boss")


# --- failures and retries ------------------------------------------------------------------


def test_step_limit_is_per_run(session: Session, erp_client: ErpClient) -> None:
    orch, llm = make(
        session,
        erp_client,
        assistant(search("chair")),
        assistant(search("office chair")),
        max_agent_steps=2,
    )

    request = orch.create_request("chairs, HR-400")
    assert request.status == Status.FAILED
    assert "step limit" in request.last_error

    llm.responses.append(assistant(propose(session, "HR-400", ("FUR-CHR-STD", 1))))
    request = orch.retry(request.id)

    assert request.status == Status.SUBMITTED
    assert request.last_error is None


def test_refusal_is_not_persisted_and_retry_works(session: Session, erp_client: ErpClient) -> None:
    orch, llm = make(session, erp_client, refusal("cyber"))

    request = orch.create_request("2 chairs, HR-400")

    assert request.status == Status.FAILED
    assert "declined" in request.last_error and "cyber" in request.last_error
    assert roles(request) == ["user"]

    llm.responses += [assistant(propose(session, "HR-400", ("FUR-CHR-ERG", 2)))]
    assert orch.retry(request.id).status == Status.SUBMITTED


def test_max_tokens_fails_without_persisting(session: Session, erp_client: ErpClient) -> None:
    orch, _ = make(session, erp_client, truncated())
    request = orch.create_request("x")
    assert request.status == Status.FAILED
    assert "max_tokens" in request.last_error
    assert roles(request) == ["user"]


def test_tool_exception_fails_and_persists_nothing_partial(
    session: Session, erp_client: ErpClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(ctx: Any, tool_input: Any) -> Any:
        raise RuntimeError("db exploded")

    monkeypatch.setitem(tools_module.HANDLERS, "search_articles", broken)
    orch, _ = make(session, erp_client, assistant(search("chair")))

    request = orch.create_request("chairs")

    assert request.status == Status.FAILED
    assert "RuntimeError: db exploded" in request.last_error
    assert roles(request) == ["user"]
    assert events(session, request, "tool_call") == []
    assert events(session, request, "error")[0]["error"] == "RuntimeError: db exploded"


def test_llm_exception_fails(session: Session, erp_client: ErpClient) -> None:
    orch, _ = make(session, erp_client, ConnectionError("network down"))
    request = orch.create_request("x")
    assert request.status == Status.FAILED
    assert request.last_error == "ConnectionError: network down"


def test_erp_outage_then_manual_retry_creates_exactly_one_requisition(
    session: Session, erp_client: ErpClient, erp_http: TestClient
) -> None:
    erp_http.post("/admin/failures", json={"mode": "503", "count": 5})
    orch, _ = make(session, erp_client, assistant(propose(session, "HR-400", ("FUR-CHR-ERG", 2))))

    request = orch.create_request("2 chairs, HR-400")

    assert request.status == Status.ERP_FAILED
    assert "after 3 attempts" in request.last_error
    assert [e["outcome"] for e in events(session, request, "erp_attempt")] == [
        "retryable_error"
    ] * 3
    assert spent(session, "HR-400") == Decimal("2000.00")

    erp_http.delete("/admin/failures")
    request = orch.retry(request.id)

    assert request.status == Status.SUBMITTED
    assert len(erp_http.get("/purchase-requisitions").json()) == 1
    assert spent(session, "HR-400") == Decimal("2900.00")  # charged exactly once


def test_erp_recovers_within_the_retries(
    session: Session, erp_client: ErpClient, erp_http: TestClient
) -> None:
    erp_http.post("/admin/failures", json={"mode": "503", "count": 2})
    orch, _ = make(session, erp_client, assistant(propose(session, "HR-400", ("FUR-CHR-ERG", 2))))

    request = orch.create_request("2 chairs, HR-400")

    assert request.status == Status.SUBMITTED
    assert [e["outcome"] for e in events(session, request, "erp_attempt")] == [
        "retryable_error",
        "retryable_error",
        "success",
    ]


def test_retry_rejects_fresh_transient_state_and_recovers_stale_one(
    session: Session, erp_client: ErpClient
) -> None:
    orch, _ = make(session, erp_client, assistant(propose(session, "HR-400", ("FUR-CHR-ERG", 1))))
    stuck = PurchaseRequest.new(
        original_text="1 chair, HR-400", requester=None, status=Status.PROCESSING
    )
    session.add(stuck)
    session.commit()

    with pytest.raises(InvalidTransition):
        orch.retry(stuck.id)  # still fresh: maybe a call is running

    stuck.updated_at = datetime.now(UTC) - timedelta(minutes=10)
    session.commit()

    request = orch.retry(stuck.id)

    assert request.status == Status.SUBMITTED
    reasons = [e.get("reason") for e in events(session, request, "status_changed")]
    assert "recovered stale state" in reasons


def test_retry_in_terminal_status_is_rejected(session: Session, erp_client: ErpClient) -> None:
    orch, _ = make(session, erp_client, assistant(tool_use("reject_request", {"reason": "x"})))
    request = orch.create_request("x")
    with pytest.raises(InvalidTransition):
        orch.retry(request.id)
