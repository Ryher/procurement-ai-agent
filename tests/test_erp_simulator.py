from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

import erp_simulator.main as erp_module
from erp_simulator.main import SimulatorSettings, create_app


def payload(external_id: str = "req-1") -> dict[str, Any]:
    return {
        "external_id": external_id,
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


@pytest.fixture
def erp() -> Iterator[TestClient]:
    with TestClient(create_app(SimulatorSettings(erp_timeout_sleep_s=0))) as client:
        yield client


def post(erp: TestClient, key: str | None = "key-1", body: dict | None = None):
    headers = {"Idempotency-Key": key} if key else {}
    return erp.post("/purchase-requisitions", json=body or payload(), headers=headers)


def schedule(erp: TestClient, mode: str, count: int) -> None:
    response = erp.post("/admin/failures", json={"mode": mode, "count": count})
    assert response.status_code == 200, response.text


def stored(erp: TestClient) -> list[dict[str, Any]]:
    return erp.get("/purchase-requisitions").json()


# --- happy path and idempotency --------------------------------------------------------------


def test_create_returns_201_with_sequential_numbers(erp: TestClient) -> None:
    first = post(erp, "key-1")
    second = post(erp, "key-2", payload("req-2"))

    assert first.status_code == 201
    assert first.json() == {
        "requisition_number": "PR-10001",
        "status": "created",
        "external_id": "req-1",
    }
    assert second.json()["requisition_number"] == "PR-10002"


def test_same_key_replays_the_stored_response(erp: TestClient) -> None:
    first = post(erp, "key-1")
    again = post(erp, "key-1")

    assert again.status_code == 200
    assert again.json() == first.json()
    assert len(stored(erp)) == 1


def test_get_requisition(erp: TestClient) -> None:
    post(erp, "key-1")
    response = erp.get("/purchase-requisitions/PR-10001")
    assert response.status_code == 200
    body = response.json()
    assert body["idempotency_key"] == "key-1"
    assert body["total_amount"] == "900.00"
    assert body["lines"][0]["unit_price"] == "450.00"
    assert erp.get("/purchase-requisitions/PR-99999").status_code == 404


def test_missing_idempotency_key_is_rejected_without_consuming_failures(erp: TestClient) -> None:
    schedule(erp, "503", 1)

    assert post(erp, key=None).status_code == 400
    assert post(erp).status_code == 503  # the scheduled failure is still there
    assert post(erp).status_code == 201


def test_invalid_body_is_422(erp: TestClient) -> None:
    response = erp.post(
        "/purchase-requisitions", json={"cost_center": "HR-400"}, headers={"Idempotency-Key": "k"}
    )
    assert response.status_code == 422


# --- failure injection ---------------------------------------------------------------------


def test_scheduled_failures_are_consumed_only_by_post(erp: TestClient) -> None:
    schedule(erp, "503", 2)

    assert post(erp).status_code == 503
    assert erp.get("/health").status_code == 200
    assert erp.get("/purchase-requisitions").status_code == 200
    assert post(erp).status_code == 503
    assert post(erp).status_code == 201
    assert erp.get("/admin/failures").json() == {"mode": None, "remaining": 0}


@pytest.mark.parametrize(("mode", "status"), [("500", 500), ("503", 503), ("400", 400)])
def test_error_modes_store_nothing(erp: TestClient, mode: str, status: int) -> None:
    schedule(erp, mode, 1)
    assert post(erp).status_code == status
    assert stored(erp) == []


def test_timeout_mode_stores_before_sleeping(
    erp: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_while_sleeping: list[int] = []
    state = erp.app.state.erp

    def fake_sleep(_seconds: float) -> None:
        seen_while_sleeping.append(len(state.requisitions))

    monkeypatch.setattr(erp_module.time, "sleep", fake_sleep)
    schedule(erp, "timeout", 1)

    response = post(erp)

    assert response.status_code == 201
    assert seen_while_sleeping == [1]  # the record existed while the client was waiting
    # A retry with the same key gets the stored response: the "lost response" case.
    assert post(erp).status_code == 200
    assert len(stored(erp)) == 1


def test_clear_failures(erp: TestClient) -> None:
    schedule(erp, "503", 5)
    assert erp.delete("/admin/failures").status_code == 204
    assert post(erp).status_code == 201


def test_admin_validates_mode_and_count(erp: TestClient) -> None:
    assert erp.post("/admin/failures", json={"mode": "418", "count": 1}).status_code == 422
    assert erp.post("/admin/failures", json={"mode": "503", "count": 0}).status_code == 422


def test_random_failure_rate() -> None:
    always = create_app(SimulatorSettings(erp_failure_rate=1.0))
    with TestClient(always) as client:
        assert post(client).status_code == 503
        assert client.get("/health").status_code == 200
