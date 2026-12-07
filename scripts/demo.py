"""Run the demo scenarios (SPEC §14) against the running docker stack.

    docker compose up --build -d
    uv run python scripts/demo.py            # all scenarios
    uv run python scripts/demo.py 2 4        # only scenarios 2 and 4

Needs ANTHROPIC_API_KEY in .env. Reset the data between runs with `docker compose down -v`.
"""

import json
import sys
import time
from typing import Any

import httpx2 as httpx

agent = httpx.Client(base_url="http://localhost:8000", timeout=300)
erp = httpx.Client(base_url="http://localhost:8001", timeout=30)

CHAIRS = "We need 2 ergonomic office chairs for HR, cost center HR-400."


def show(request: dict[str, Any]) -> None:
    print(
        f"  -> {request['status']}  total={request['total_amount']}  "
        f"cost_center={request['cost_center_code']}  erp={request['erp_requisition_number']}"
    )
    if request["approval_reasons"]:
        print(f"     approval needed: {', '.join(request['approval_reasons'])}")
    for key in ("clarification_question", "rejection_reason", "last_error"):
        if request.get(key):
            print(f"     {key}: {request[key]}")
    if request["lines"]:
        lines = [
            f"{line['quantity']} x {line['sku']} = {line['line_total']}"
            for line in request["lines"]
        ]
        print(f"     lines: {'; '.join(lines)}")


def show_trace(request_id: str) -> None:
    events = agent.get(f"/requests/{request_id}/events").json()
    for event in events:
        data = event["data"]
        if event["type"] == "tool_call":
            print(
                f"     tool  {data['name']}({json.dumps(data['input'], ensure_ascii=False)[:80]})"
            )
        elif event["type"] == "erp_attempt":
            print(f"     erp   attempt {data['attempt']}: {data['outcome']} {data['status_code']}")


def call(method: str, path: str, body: dict | None = None) -> dict[str, Any]:
    started = time.monotonic()
    response = agent.request(method, path, json=body)
    response.raise_for_status()
    request = response.json()
    print(f"  {method} {path} ({time.monotonic() - started:.1f}s)")
    show(request)
    show_trace(request["id"])
    return request


def submit(text: str) -> dict[str, Any]:
    print(f'  "{text}"')
    return call("POST", "/requests", {"text": text, "requester": "Jane Doe"})


def remaining(code: str) -> str:
    return next(c["remaining"] for c in agent.get("/cost-centers").json() if c["code"] == code)


def scenario_1() -> None:
    print(f"== 1  Happy path (HR budget before: {remaining('HR-400')})")
    submit(CHAIRS)
    print(f"  HR budget after: {remaining('HR-400')}")


def scenario_2() -> None:
    print("== 2  Clarification")
    request = submit("I need laptops for the sales team.")
    if request["status"] == "NEEDS_CLARIFICATION":
        call("POST", f"/requests/{request['id']}/reply", {"message": "3 of the 14 inch one"})


def scenario_3() -> None:
    print("== 3  Approval")
    request = submit("5 Laptop 16 Pro for marketing, MKT-100.")
    if request["status"] == "PENDING_APPROVAL":
        call("POST", f"/requests/{request['id']}/approve", {"approver": "Max Boss"})


def scenario_4() -> None:
    print("== 4a ERP fails twice, the client's retries recover")
    erp.post("/admin/failures", json={"mode": "503", "count": 2})
    submit(CHAIRS)

    print("== 4b ERP down, manual retry later")
    erp.post("/admin/failures", json={"mode": "503", "count": 5})
    request = submit(CHAIRS)
    erp.delete("/admin/failures")
    if request["status"] == "ERP_FAILED":
        call("POST", f"/requests/{request['id']}/retry")

    print("== 4c ERP stores the requisition but the response is lost")
    before = len(erp.get("/purchase-requisitions").json())
    erp.post("/admin/failures", json={"mode": "timeout", "count": 1})
    submit(CHAIRS)
    after = len(erp.get("/purchase-requisitions").json())
    print(f"  ERP requisitions: {before} -> {after} (exactly one new, no duplicate)")


def scenario_5() -> None:
    print("== 5  Out of catalog")
    submit("Please order a company car.")


SCENARIOS = {"1": scenario_1, "2": scenario_2, "3": scenario_3, "4": scenario_4, "5": scenario_5}

if __name__ == "__main__":
    for key in sys.argv[1:] or list(SCENARIOS):
        SCENARIOS[key]()
        print()
