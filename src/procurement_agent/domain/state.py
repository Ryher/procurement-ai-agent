"""Request state machine (SPEC §5). `ALLOWED_TRANSITIONS` is the single source of truth."""

import uuid
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from procurement_agent.db.models import PurchaseRequest, RequestEvent


class Status(StrEnum):
    RECEIVED = "RECEIVED"
    PROCESSING = "PROCESSING"
    NEEDS_CLARIFICATION = "NEEDS_CLARIFICATION"
    PENDING_APPROVAL = "PENDING_APPROVAL"
    SUBMITTING = "SUBMITTING"
    SUBMITTED = "SUBMITTED"
    REJECTED = "REJECTED"
    ERP_FAILED = "ERP_FAILED"
    FAILED = "FAILED"


ALLOWED_TRANSITIONS: dict[Status, set[Status]] = {
    Status.RECEIVED: {Status.PROCESSING},
    Status.PROCESSING: {
        Status.NEEDS_CLARIFICATION,
        Status.PENDING_APPROVAL,
        Status.SUBMITTING,
        Status.REJECTED,
        Status.FAILED,
    },
    Status.NEEDS_CLARIFICATION: {Status.PROCESSING},
    Status.PENDING_APPROVAL: {Status.SUBMITTING, Status.REJECTED},
    Status.SUBMITTING: {Status.SUBMITTED, Status.ERP_FAILED},
    Status.ERP_FAILED: {Status.SUBMITTING},
    Status.FAILED: {Status.PROCESSING},
    Status.SUBMITTED: set(),
    Status.REJECTED: set(),
}

TERMINAL_STATUSES = {s for s, targets in ALLOWED_TRANSITIONS.items() if not targets}

# Statuses that only exist while a call is running; if one lasts too long, the call crashed.
STALE_CAPABLE_STATUSES = {Status.PROCESSING, Status.SUBMITTING}


class RequestNotFound(Exception):
    def __init__(self, request_id: uuid.UUID) -> None:
        super().__init__(f"purchase request {request_id} not found")
        self.request_id = request_id


class InvalidTransition(Exception):
    def __init__(self, request_id: uuid.UUID, current: Status, target: Status) -> None:
        super().__init__(f"cannot move request {request_id} from {current} to {target}")
        self.request_id = request_id
        self.current = current
        self.target = target


def transition(
    session: Session,
    request_id: uuid.UUID,
    new_status: Status,
    *,
    expected_from: Status | Iterable[Status] | None = None,
    fields: Mapping[str, Any] | None = None,
    event_data: Mapping[str, Any] | None = None,
    commit: bool = True,
) -> PurchaseRequest:
    """Move a request to `new_status` in a short transaction.

    Locks the row (`SELECT ... FOR UPDATE`, a no-op on SQLite) and re-reads it, so the status
    check sees the committed state. `expected_from` narrows the allowed source statuses to what
    the caller intends (e.g. `/reply` only from NEEDS_CLARIFICATION). With `commit=False` the
    caller commits, so a status change can be persisted together with other changes.
    """
    stmt = (
        select(PurchaseRequest)
        .where(PurchaseRequest.id == request_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    request = session.scalars(stmt).one_or_none()
    if request is None:
        raise RequestNotFound(request_id)

    current = Status(request.status)
    if expected_from is not None:
        allowed_from = {expected_from} if isinstance(expected_from, Status) else set(expected_from)
        if current not in allowed_from:
            raise InvalidTransition(request_id, current, new_status)
    if new_status not in ALLOWED_TRANSITIONS[current]:
        raise InvalidTransition(request_id, current, new_status)

    for name, value in (fields or {}).items():
        if name not in PurchaseRequest.__mapper__.columns:
            raise ValueError(f"PurchaseRequest has no column {name!r}")
        setattr(request, name, value)
    request.status = new_status
    session.add(
        RequestEvent(
            request_id=request.id,
            type="status_changed",
            data={"from": current.value, "to": new_status.value, **(event_data or {})},
        )
    )
    if commit:
        session.commit()
    return request


def is_stale(request: PurchaseRequest, *, stale_after_s: int, now: datetime | None = None) -> bool:
    """True if a transient status has outlived `stale_after_s` (SPEC §5, stale-state recovery)."""
    if Status(request.status) not in STALE_CAPABLE_STATUSES:
        return False
    now = now or datetime.now(UTC)
    updated_at = request.updated_at
    if updated_at.tzinfo is None:  # SQLite returns naive datetimes; we always store UTC
        updated_at = updated_at.replace(tzinfo=UTC)
    return (now - updated_at).total_seconds() > stale_after_s
