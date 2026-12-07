import json
from collections.abc import Callable
from decimal import Decimal

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient

from erp_simulator.main import SimulatorSettings
from erp_simulator.main import create_app as create_erp_app
from procurement_agent.db.models import PurchaseRequest
from procurement_agent.erp.client import (
    AttemptInfo,
    ErpClient,
    ErpRejected,
    ErpUnavailable,
    requisition_payload,
)

PAYLOAD = {
    "external_id": "req-1",
    "cost_center": "HR-400",
    "requester": "Jane Doe",
    "currency": "EUR",
    "total_amount": "900.00",
    "lines": [
        {
            "sku": "FUR-CHR-ERG",
            "name": "Ergonomic Office Chair",
            "quantity": 2,
            "unit_price": "450.00",
            "line_total": "900.00",
        }
    ],
}
CREATED = {"requisition_number": "PR-10001", "status": "created", "external_id": "req-1"}

Responder = Callable[[httpx.Request], httpx.Response]


class Recorder:
    """MockTransport handler that replays a scripted sequence and records every request."""

    def __init__(self, *steps: int | type[Exception]) -> None:
        self.steps = list(steps)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        step = self.steps.pop(0)
        if isinstance(step, type) and issubclass(step, Exception):
            raise step("simulated", request=request)
        body = CREATED if step in (200, 201) else {"error": "simulated"}
        return httpx.Response(step, json=body)


def make_client(handler: Responder, max_attempts: int = 3) -> ErpClient:
    return ErpClient(
        base_url="http://erp",
        timeout_s=1.0,
        max_attempts=max_attempts,
        transport=httpx.MockTransport(handler),
        backoff_initial_s=0,
    )


def run(
    handler: Responder, max_attempts: int = 3
) -> tuple[list[AttemptInfo], Callable[[], object]]:
    attempts: list[AttemptInfo] = []
    client = make_client(handler, max_attempts)

    def call() -> object:
        return client.create_requisition(PAYLOAD, "pr-123", on_attempt=attempts.append)

    return attempts, call


def test_success_on_first_attempt() -> None:
    recorder = Recorder(201)
    attempts, call = run(recorder)

    result = call()

    assert result.requisition_number == "PR-10001"
    assert result.replayed is False
    assert [a.outcome for a in attempts] == ["success"]
    assert attempts[0].status_code == 201
    [request] = recorder.requests
    assert request.method == "POST"
    assert request.url.path == "/purchase-requisitions"
    assert request.headers["Idempotency-Key"] == "pr-123"
    assert json.loads(request.content) == PAYLOAD


def test_replayed_response_is_flagged() -> None:
    _, call = run(Recorder(200))
    assert call().replayed is True


def test_succeeds_after_two_503() -> None:
    recorder = Recorder(503, 503, 201)
    attempts, call = run(recorder)

    assert call().requisition_number == "PR-10001"
    assert [(a.attempt, a.outcome, a.status_code) for a in attempts] == [
        (1, "retryable_error", 503),
        (2, "retryable_error", 503),
        (3, "success", 201),
    ]


def test_same_key_and_payload_on_every_attempt() -> None:
    recorder = Recorder(503, httpx.ReadTimeout, 201)
    _, call = run(recorder)
    call()
    assert {r.headers["Idempotency-Key"] for r in recorder.requests} == {"pr-123"}
    assert {r.content for r in recorder.requests} == {recorder.requests[0].content}


def test_gives_up_after_max_attempts() -> None:
    recorder = Recorder(503, 500, 503)
    attempts, call = run(recorder)

    with pytest.raises(ErpUnavailable) as exc_info:
        call()

    assert exc_info.value.attempts == 3
    assert "503" in str(exc_info.value)
    assert len(recorder.requests) == 3
    assert [a.outcome for a in attempts] == ["retryable_error"] * 3


@pytest.mark.parametrize("exc", [httpx.ReadTimeout, httpx.ConnectTimeout, httpx.ConnectError])
def test_timeouts_and_connection_errors_are_retried(exc: type[Exception]) -> None:
    recorder = Recorder(exc, exc, 201)
    attempts, call = run(recorder)

    assert call().requisition_number == "PR-10001"
    assert attempts[0].status_code is None
    assert exc.__name__ in attempts[0].error


def test_429_is_retried() -> None:
    _, call = run(Recorder(429, 201))
    assert call().requisition_number == "PR-10001"


@pytest.mark.parametrize("status", [400, 404, 409, 422])
def test_4xx_is_not_retried(status: int) -> None:
    recorder = Recorder(status, 201)
    attempts, call = run(recorder)

    with pytest.raises(ErpRejected) as exc_info:
        call()

    assert exc_info.value.status_code == status
    assert exc_info.value.attempts == 1
    assert len(recorder.requests) == 1
    assert [a.outcome for a in attempts] == ["non_retryable_error"]


def test_malformed_success_response_is_rejected() -> None:
    client = make_client(lambda req: httpx.Response(201, json={"status": "created"}))
    with pytest.raises(ErpRejected):
        client.create_requisition(PAYLOAD, "pr-1")


def test_health() -> None:
    assert make_client(lambda req: httpx.Response(200, json={"status": "ok"})).health() is True
    assert make_client(lambda req: httpx.Response(503)).health() is False

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    assert make_client(down).health() is False


# --- against the real simulator app --------------------------------------------------------


def test_client_against_simulator_with_outage_and_retry() -> None:
    erp_app = create_erp_app(SimulatorSettings(erp_timeout_sleep_s=0))
    with TestClient(erp_app, base_url="http://erp") as http:
        client = ErpClient(http_client=http, max_attempts=3, backoff_initial_s=0)
        http.post("/admin/failures", json={"mode": "503", "count": 5})

        with pytest.raises(ErpUnavailable):
            client.create_requisition(PAYLOAD, "pr-abc")

        http.delete("/admin/failures")
        first = client.create_requisition(PAYLOAD, "pr-abc")
        again = client.create_requisition(PAYLOAD, "pr-abc")

        assert first.requisition_number == again.requisition_number == "PR-10001"
        assert again.replayed is True
        assert len(http.get("/purchase-requisitions").json()) == 1


# --- payload -------------------------------------------------------------------------------


def test_requisition_payload_matches_spec() -> None:
    request = PurchaseRequest.new(original_text="x", requester="Jane Doe", status="SUBMITTING")
    request.cost_center_code = "MKT-100"
    request.total_amount = Decimal("9500.00")
    request.lines = [
        {
            "article_id": 2,
            "sku": "IT-LAP-16",
            "name": 'Laptop 16" Pro',
            "quantity": 5,
            "unit_price": "1900.00",
            "line_total": "9500.00",
        }
    ]

    assert requisition_payload(request) == {
        "external_id": str(request.id),
        "cost_center": "MKT-100",
        "requester": "Jane Doe",
        "currency": "EUR",
        "total_amount": "9500.00",
        "lines": [
            {
                "sku": "IT-LAP-16",
                "name": 'Laptop 16" Pro',
                "quantity": 5,
                "unit_price": "1900.00",
                "line_total": "9500.00",
            }
        ],
    }
