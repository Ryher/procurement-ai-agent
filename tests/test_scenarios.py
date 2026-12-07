"""Demo scenarios from SPEC §14, end to end through the HTTP API.

The LLM is scripted (FakeLLM validates every request like the real API); the ERP is the real
simulator app, so idempotency and failure modes are the ones the demo shows.
"""

from typing import Any

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from procurement_agent.db.models import Article, PurchaseRequest
from procurement_agent.dependencies import get_erp_client
from procurement_agent.domain.state import Status
from procurement_agent.erp.client import ErpClient
from tests.fakes import FakeLLM, assistant, tool_use

# --- helpers -------------------------------------------------------------------------------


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
            "justification": "demo",
        },
    )


def submit(client: TestClient, text: str, requester: str = "Jane Doe") -> dict[str, Any]:
    response = client.post("/requests", json={"text": text, "requester": requester})
    assert response.status_code == 201, response.text
    return response.json()


def remaining(client: TestClient, code: str) -> str:
    return next(cc["remaining"] for cc in client.get("/cost-centers").json() if cc["code"] == code)


def events(client: TestClient, request_id: str, event_type: str) -> list[dict]:
    response = client.get(f"/requests/{request_id}/events")
    assert response.status_code == 200
    return [e["data"] for e in response.json() if e["type"] == event_type]


def erp_requisitions(erp_http: TestClient) -> list[dict]:
    return erp_http.get("/purchase-requisitions").json()


CHAIRS_HR = "We need 2 ergonomic office chairs for HR, cost center HR-400."


def script_chairs(llm: FakeLLM, session: Session) -> None:
    llm.responses += [
        assistant(search("ergonomic office chair")),
        assistant(propose(session, "HR-400", ("FUR-CHR-ERG", 2))),
    ]


# --- scenario 1: happy path ----------------------------------------------------------------


def test_scenario_1_happy_path(
    client: TestClient, llm: FakeLLM, session: Session, erp_http: TestClient
) -> None:
    script_chairs(llm, session)
    assert remaining(client, "HR-400") == "8000.00"

    body = submit(client, CHAIRS_HR)

    assert body["status"] == "SUBMITTED"
    assert body["erp_requisition_number"] == "PR-10001"
    assert body["total_amount"] == "900.00"
    assert body["lines"] == [
        {
            "article_id": aid(session, "FUR-CHR-ERG"),
            "sku": "FUR-CHR-ERG",
            "name": "Ergonomic Office Chair",
            "quantity": 2,
            "unit_price": "450.00",
            "line_total": "900.00",
        }
    ]
    assert body["requester"] == "Jane Doe"
    assert remaining(client, "HR-400") == "7100.00"
    [stored] = erp_requisitions(erp_http)
    assert stored["external_id"] == body["id"]
    assert stored["total_amount"] == "900.00"


# --- scenario 2: clarification -------------------------------------------------------------


def test_scenario_2_clarification_then_reply(
    client: TestClient, llm: FakeLLM, session: Session
) -> None:
    question = (
        'Which laptop and how many? IT-LAP-14 Laptop 14" Standard (1,100 EUR) or '
        'IT-LAP-16 Laptop 16" Pro (1,900 EUR). I will use cost center SAL-200 (Sales).'
    )
    llm.responses += [
        assistant(search("laptop")),
        assistant(tool_use("ask_clarification", {"question": question})),
    ]

    body = submit(client, "I need laptops for the sales team.")

    assert body["status"] == "NEEDS_CLARIFICATION"
    assert body["clarification_question"] == question

    llm.responses.append(assistant(propose(session, "SAL-200", ("IT-LAP-14", 3))))
    response = client.post(
        f"/requests/{body['id']}/reply", json={"message": "3 of the 14 inch one"}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "SUBMITTED"
    assert body["cost_center_code"] == "SAL-200"
    assert body["total_amount"] == "3300.00"
    assert body["approval_reasons"] == []
    assert body["clarification_question"] is None


# --- scenario 3: approval ------------------------------------------------------------------


def test_scenario_3_approval_then_approve(
    client: TestClient, llm: FakeLLM, session: Session
) -> None:
    llm.responses += [
        assistant(search("laptop 16 pro")),
        assistant(propose(session, "MKT-100", ("IT-LAP-16", 5))),
    ]

    body = submit(client, "5 Laptop 16 Pro for marketing, MKT-100.")

    assert body["status"] == "PENDING_APPROVAL"
    assert body["total_amount"] == "9500.00"
    assert body["approval_reasons"] == ["BUDGET_EXCEEDED", "ABOVE_THRESHOLD"]
    assert body["erp_requisition_number"] is None
    pending = client.get("/requests", params={"status": "PENDING_APPROVAL"}).json()
    assert [r["id"] for r in pending] == [body["id"]]

    response = client.post(
        f"/requests/{body['id']}/approve", json={"approver": "Max Boss", "comment": "Q4 launch"}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "SUBMITTED"
    assert body["decided_by"] == "Max Boss"
    assert body["decision_comment"] == "Q4 launch"
    assert remaining(client, "MKT-100") == "-6000.00"  # approval overrides the budget rule


def test_scenario_3_variant_approver_rejects(
    client: TestClient, llm: FakeLLM, session: Session, erp_http: TestClient
) -> None:
    llm.responses.append(assistant(propose(session, "MKT-100", ("IT-LAP-16", 5))))
    body = submit(client, "5 Laptop 16 Pro for marketing, MKT-100.")

    response = client.post(
        f"/requests/{body['id']}/reject",
        json={"approver": "Max Boss", "comment": "Use the 14 inch model."},
    )

    body = response.json()
    assert body["status"] == "REJECTED"
    assert body["rejection_reason"] == "Use the 14 inch model."
    assert body["decided_by"] == "Max Boss"
    assert erp_requisitions(erp_http) == []
    assert remaining(client, "MKT-100") == "3500.00"


# --- scenario 4: ERP outages ---------------------------------------------------------------


def test_scenario_4a_erp_recovers_within_retries(
    client: TestClient, llm: FakeLLM, session: Session, erp_http: TestClient
) -> None:
    erp_http.post("/admin/failures", json={"mode": "503", "count": 2})
    script_chairs(llm, session)

    body = submit(client, CHAIRS_HR)

    assert body["status"] == "SUBMITTED"
    attempts = events(client, body["id"], "erp_attempt")
    assert [(a["attempt"], a["status_code"]) for a in attempts] == [(1, 503), (2, 503), (3, 201)]


def test_scenario_4b_erp_down_then_manual_retry(
    client: TestClient, llm: FakeLLM, session: Session, erp_http: TestClient
) -> None:
    erp_http.post("/admin/failures", json={"mode": "503", "count": 5})
    script_chairs(llm, session)

    body = submit(client, CHAIRS_HR)

    assert body["status"] == "ERP_FAILED"
    assert "after 3 attempts" in body["last_error"]
    assert remaining(client, "HR-400") == "8000.00"

    erp_http.delete("/admin/failures")
    body = client.post(f"/requests/{body['id']}/retry").json()

    assert body["status"] == "SUBMITTED"
    assert body["last_error"] is None
    assert len(erp_requisitions(erp_http)) == 1
    assert remaining(client, "HR-400") == "7100.00"


class LoseResponses(httpx.BaseTransport):
    """Forwards to the simulator but drops the first `count` POST responses, as if the
    connection timed out after the ERP had already stored the requisition."""

    def __init__(self, inner: httpx.BaseTransport, count: int) -> None:
        self.inner = inner
        self.count = count

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        response = self.inner.handle_request(request)
        if request.method == "POST" and self.count > 0:
            self.count -= 1
            response.read()
            raise httpx.ReadTimeout("simulated lost response", request=request)
        return response


def test_scenario_4c_lost_response_is_replayed_idempotently(
    client: TestClient, llm: FakeLLM, session: Session, erp_http: TestClient
) -> None:
    losing = httpx.Client(base_url="http://erp", transport=LoseResponses(erp_http._transport, 1))
    erp = ErpClient(http_client=losing, max_attempts=3, backoff_initial_s=0)
    client.app.dependency_overrides[get_erp_client] = lambda: erp
    script_chairs(llm, session)

    body = submit(client, CHAIRS_HR)

    assert body["status"] == "SUBMITTED"
    attempts = events(client, body["id"], "erp_attempt")
    assert [(a["outcome"], a["status_code"]) for a in attempts] == [
        ("retryable_error", None),
        ("success", 200),  # the ERP already had this Idempotency-Key
    ]
    [submitted] = [
        e for e in events(client, body["id"], "status_changed") if e["to"] == "SUBMITTED"
    ]
    assert submitted["replayed"] is True
    assert len(erp_requisitions(erp_http)) == 1
    assert remaining(client, "HR-400") == "7100.00"


# --- scenario 5: out of catalog ------------------------------------------------------------


def test_scenario_5_out_of_catalog_is_rejected(
    client: TestClient, llm: FakeLLM, erp_http: TestClient
) -> None:
    llm.responses += [
        assistant(search("car")),
        assistant(search("vehicle")),
        assistant(tool_use("reject_request", {"reason": "The catalog has no vehicles."})),
    ]

    body = submit(client, "Please order a company car.")

    assert body["status"] == "REJECTED"
    assert "no vehicles" in body["rejection_reason"]
    assert erp_requisitions(erp_http) == []


# --- API behavior --------------------------------------------------------------------------


def test_llm_failure_is_a_status_not_an_http_error(client: TestClient, llm: FakeLLM) -> None:
    llm.responses.append(ConnectionError("network down"))
    response = client.post("/requests", json={"text": "2 chairs"})
    assert response.status_code == 201
    assert response.json()["status"] == "FAILED"
    assert response.json()["last_error"] == "ConnectionError: network down"


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("approve", {"approver": "Max"}),
        ("reject", {"approver": "Max"}),
        ("retry", None),
    ],
)
def test_actions_in_wrong_status_are_409(
    client: TestClient, llm: FakeLLM, path: str, body: dict | None
) -> None:
    llm.responses.append(assistant(tool_use("ask_clarification", {"question": "Which?"})))
    request = submit(client, "laptops")

    response = client.post(f"/requests/{request['id']}/{path}", json=body)

    assert response.status_code == 409
    assert response.json()["current_status"] == "NEEDS_CLARIFICATION"


def test_reply_on_submitted_request_is_409(
    client: TestClient, llm: FakeLLM, session: Session
) -> None:
    script_chairs(llm, session)
    request = submit(client, CHAIRS_HR)
    response = client.post(f"/requests/{request['id']}/reply", json={"message": "hi"})
    assert response.status_code == 409


def test_retry_on_fresh_processing_is_409(client: TestClient, session: Session) -> None:
    stuck = PurchaseRequest.new(original_text="x", requester=None, status=Status.PROCESSING)
    session.add(stuck)
    session.commit()
    response = client.post(f"/requests/{stuck.id}/retry")
    assert response.status_code == 409


def test_unknown_request_is_404(client: TestClient) -> None:
    unknown = "00000000-0000-0000-0000-000000000000"
    assert client.get(f"/requests/{unknown}").status_code == 404
    assert client.get(f"/requests/{unknown}/events").status_code == 404
    assert client.post(f"/requests/{unknown}/retry").status_code == 404
    assert client.post(f"/requests/{unknown}/reply", json={"message": "x"}).status_code == 404


@pytest.mark.parametrize(
    "body", [{}, {"text": ""}, {"text": "x" * 5001}, {"text": "ok", "requester": "x" * 201}]
)
def test_invalid_create_body_is_422(client: TestClient, body: dict) -> None:
    assert client.post("/requests", json=body).status_code == 422


def test_events_show_the_whole_story(client: TestClient, llm: FakeLLM, session: Session) -> None:
    script_chairs(llm, session)
    request = submit(client, CHAIRS_HR)

    types = [e["type"] for e in client.get(f"/requests/{request['id']}/events").json()]

    assert types == [
        "status_changed",  # RECEIVED
        "status_changed",  # PROCESSING
        "llm_call",
        "tool_call",
        "tool_result",
        "llm_call",
        "tool_call",
        "tool_result",
        "status_changed",  # SUBMITTING
        "erp_attempt",
        "status_changed",  # SUBMITTED
    ]


def test_list_requests_newest_first(client: TestClient, llm: FakeLLM) -> None:
    for i in range(3):
        llm.responses.append(assistant(tool_use("reject_request", {"reason": f"r{i}"})))
        submit(client, f"request {i}")
    texts = [r["original_text"] for r in client.get("/requests").json()]
    assert texts == ["request 2", "request 1", "request 0"]


def test_articles_endpoint(client: TestClient) -> None:
    all_articles = client.get("/articles").json()
    assert len(all_articles) == 27
    assert all_articles[0]["unit_price"].count(".") == 1

    found = client.get("/articles", params={"q": "laptops"}).json()
    assert [a["sku"] for a in found[:2]] == ["IT-LAP-14", "IT-LAP-16"]

    furniture = client.get("/articles", params={"category": "furniture"}).json()
    assert {a["category"] for a in furniture} == {"furniture"}
    assert client.get("/articles", params={"category": "cars"}).status_code == 422


def test_cost_centers_endpoint(client: TestClient) -> None:
    centers = client.get("/cost-centers").json()
    assert [c["code"] for c in centers] == ["HR-400", "IT-300", "MKT-100", "SAL-200"]
    assert centers[2] == {
        "code": "MKT-100",
        "name": "Marketing",
        "annual_budget": "20000.00",
        "spent": "16500.00",
        "remaining": "3500.00",
    }


def test_health_reports_erp_outage_as_degraded(client: TestClient) -> None:
    class DownErp:
        def health(self) -> bool:
            return False

    client.app.dependency_overrides[get_erp_client] = lambda: DownErp()
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "degraded", "db": "ok", "erp": "unavailable"}
