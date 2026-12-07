"""Simulated ERP system (SPEC §8): an in-memory purchase-requisition API that fails on purpose.

Failure modes, scheduled via `POST /admin/failures`, affect only `POST /purchase-requisitions`:
- `503` / `500` / `400`: respond with that status and store nothing.
- `timeout`: store the requisition first, then sleep longer than the client's timeout. The
  ERP did the work but the client never sees the answer (a "lost response"); the client's
  retry with the same Idempotency-Key then gets the stored response.
"""

import random
import threading
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import FastAPI, Header, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

FailureMode = Literal["503", "500", "timeout", "400"]


class SimulatorSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    erp_failure_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    erp_latency_ms: int = Field(default=0, ge=0)
    erp_timeout_sleep_s: float = Field(default=10.0, ge=0.0)


# --- API models ----------------------------------------------------------------------------


class RequisitionLine(BaseModel):
    sku: str
    name: str
    quantity: int = Field(gt=0)
    unit_price: Decimal
    line_total: Decimal


class RequisitionIn(BaseModel):
    external_id: str
    cost_center: str
    requester: str | None = None
    currency: Literal["EUR"] = "EUR"
    total_amount: Decimal
    lines: list[RequisitionLine] = Field(min_length=1)


class RequisitionCreated(BaseModel):
    requisition_number: str
    status: Literal["created"] = "created"
    external_id: str


class StoredRequisition(RequisitionIn):
    requisition_number: str
    idempotency_key: str
    created_at: datetime


class FailureSchedule(BaseModel):
    mode: FailureMode
    count: int = Field(ge=1, le=100)


class FailureStatus(BaseModel):
    mode: FailureMode | None
    remaining: int


# --- in-memory state -----------------------------------------------------------------------


class ErpState:
    def __init__(self, settings: SimulatorSettings) -> None:
        self.settings = settings
        self.lock = threading.Lock()
        self.requisitions: dict[str, StoredRequisition] = {}
        self.number_by_key: dict[str, str] = {}
        self.next_number = 10001
        self.failure_mode: FailureMode | None = None
        self.failures_remaining = 0
        self.rng = random.Random()

    def consume_failure(self) -> FailureMode | None:
        """Scheduled failures first; otherwise a random 503 with ERP_FAILURE_RATE."""
        with self.lock:
            if self.failures_remaining > 0:
                self.failures_remaining -= 1
                mode = self.failure_mode
                if self.failures_remaining == 0:
                    self.failure_mode = None
                return mode
        if self.rng.random() < self.settings.erp_failure_rate:
            return "503"
        return None

    def store(self, key: str, body: RequisitionIn) -> tuple[StoredRequisition, bool]:
        """Return (requisition, created). An existing key returns the stored record."""
        with self.lock:
            if key in self.number_by_key:
                return self.requisitions[self.number_by_key[key]], False
            number = f"PR-{self.next_number}"
            self.next_number += 1
            record = StoredRequisition(
                **body.model_dump(),
                requisition_number=number,
                idempotency_key=key,
                created_at=datetime.now(UTC),
            )
            self.requisitions[number] = record
            self.number_by_key[key] = number
            return record, True


def _state(request: Request) -> ErpState:
    return request.app.state.erp


# --- app -----------------------------------------------------------------------------------


def create_app(settings: SimulatorSettings | None = None) -> FastAPI:
    app = FastAPI(
        title="ERP Simulator",
        description="Deliberately unreliable stand-in for an ERP purchase-requisition API.",
        version="0.1.0",
    )
    app.state.erp = ErpState(settings or SimulatorSettings())

    @app.post(
        "/purchase-requisitions",
        status_code=status.HTTP_201_CREATED,
        response_model=RequisitionCreated,
        tags=["requisitions"],
    )
    def create_requisition(
        body: RequisitionIn,
        request: Request,
        response: Response,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> Any:
        if not idempotency_key:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Idempotency-Key header is required")
        state = _state(request)

        failure = state.consume_failure()
        if state.settings.erp_latency_ms:
            time.sleep(state.settings.erp_latency_ms / 1000)
        if failure in ("503", "500"):
            return JSONResponse({"error": "simulated outage"}, status_code=int(failure))
        if failure == "400":
            return JSONResponse({"error": "simulated validation error"}, status_code=400)

        record, created = state.store(idempotency_key, body)
        if failure == "timeout":
            time.sleep(state.settings.erp_timeout_sleep_s)  # stored, but the answer arrives late
        if not created:
            response.status_code = status.HTTP_200_OK
        return RequisitionCreated(
            requisition_number=record.requisition_number, external_id=record.external_id
        )

    @app.get(
        "/purchase-requisitions",
        response_model=list[StoredRequisition],
        tags=["requisitions"],
    )
    def list_requisitions(request: Request) -> Any:
        return list(_state(request).requisitions.values())

    @app.get(
        "/purchase-requisitions/{number}",
        response_model=StoredRequisition,
        tags=["requisitions"],
    )
    def get_requisition(number: str, request: Request) -> Any:
        record = _state(request).requisitions.get(number)
        if record is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"requisition {number} not found")
        return record

    @app.get("/admin/failures", response_model=FailureStatus, tags=["admin"])
    def get_failures(request: Request) -> FailureStatus:
        state = _state(request)
        return FailureStatus(mode=state.failure_mode, remaining=state.failures_remaining)

    @app.post("/admin/failures", response_model=FailureStatus, tags=["admin"])
    def schedule_failures(schedule: FailureSchedule, request: Request) -> FailureStatus:
        """Make the next `count` POST /purchase-requisitions calls fail with `mode`."""
        state = _state(request)
        with state.lock:
            state.failure_mode = schedule.mode
            state.failures_remaining = schedule.count
        return FailureStatus(mode=schedule.mode, remaining=schedule.count)

    @app.delete("/admin/failures", status_code=status.HTTP_204_NO_CONTENT, tags=["admin"])
    def clear_failures(request: Request) -> None:
        state = _state(request)
        with state.lock:
            state.failure_mode = None
            state.failures_remaining = 0

    @app.get("/health", tags=["system"])
    def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
