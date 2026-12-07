from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from procurement_agent.db.models import PurchaseRequest, RequestEvent
from procurement_agent.domain.state import (
    ALLOWED_TRANSITIONS,
    TERMINAL_STATUSES,
    InvalidTransition,
    RequestNotFound,
    Status,
    is_stale,
    transition,
)

ALLOWED_PAIRS = [(src, dst) for src, targets in ALLOWED_TRANSITIONS.items() for dst in targets]

INVALID_PAIRS = [
    (Status.RECEIVED, Status.SUBMITTED),
    (Status.PROCESSING, Status.SUBMITTED),
    (Status.NEEDS_CLARIFICATION, Status.SUBMITTING),
    (Status.PENDING_APPROVAL, Status.PROCESSING),
    (Status.SUBMITTING, Status.PROCESSING),
    (Status.ERP_FAILED, Status.PROCESSING),
    (Status.FAILED, Status.SUBMITTING),
    (Status.SUBMITTED, Status.PROCESSING),
    (Status.REJECTED, Status.PROCESSING),
]


def make_request(session: Session, status: Status) -> PurchaseRequest:
    request = PurchaseRequest.new(original_text="2 chairs", requester="Jane", status=status)
    session.add(request)
    session.commit()
    return request


def events_of(session: Session, request: PurchaseRequest) -> list[RequestEvent]:
    stmt = select(RequestEvent).where(RequestEvent.request_id == request.id)
    return list(session.scalars(stmt))


def test_transition_table_matches_spec() -> None:
    assert ALLOWED_TRANSITIONS == {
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
    assert set(ALLOWED_TRANSITIONS) == set(Status)


def test_terminal_statuses_have_no_way_out() -> None:
    assert TERMINAL_STATUSES == {Status.SUBMITTED, Status.REJECTED}
    for status in TERMINAL_STATUSES:
        assert not ALLOWED_TRANSITIONS[status]


@pytest.mark.parametrize(("src", "dst"), ALLOWED_PAIRS, ids=lambda s: s.value)
def test_allowed_transition_sets_status_and_writes_event(
    session: Session, src: Status, dst: Status
) -> None:
    request = make_request(session, src)

    result = transition(session, request.id, dst)

    assert result.status == dst
    session.expire_all()
    assert session.get(PurchaseRequest, request.id).status == dst
    [event] = events_of(session, request)
    assert event.type == "status_changed"
    assert event.data == {"from": src.value, "to": dst.value}


@pytest.mark.parametrize(("src", "dst"), INVALID_PAIRS, ids=lambda s: s.value)
def test_invalid_transition_raises_and_changes_nothing(
    session: Session, src: Status, dst: Status
) -> None:
    request = make_request(session, src)

    with pytest.raises(InvalidTransition) as exc_info:
        transition(session, request.id, dst)

    assert exc_info.value.current == src
    assert exc_info.value.target == dst
    session.expire_all()
    assert session.get(PurchaseRequest, request.id).status == src
    assert events_of(session, request) == []


def test_expected_from_guards_the_endpoint_intent(session: Session) -> None:
    # FAILED -> PROCESSING is allowed in general, but /reply only accepts NEEDS_CLARIFICATION.
    request = make_request(session, Status.FAILED)

    with pytest.raises(InvalidTransition):
        transition(session, request.id, Status.PROCESSING, expected_from=Status.NEEDS_CLARIFICATION)

    transition(session, request.id, Status.PROCESSING, expected_from={Status.FAILED})
    assert session.get(PurchaseRequest, request.id).status == Status.PROCESSING


def test_transition_sets_fields_and_extra_event_data(session: Session) -> None:
    request = make_request(session, Status.PROCESSING)

    transition(
        session,
        request.id,
        Status.NEEDS_CLARIFICATION,
        fields={"clarification_question": "Which laptop?"},
        event_data={"reason": "ambiguous article"},
    )

    session.expire_all()
    stored = session.get(PurchaseRequest, request.id)
    assert stored.clarification_question == "Which laptop?"
    [event] = events_of(session, request)
    assert event.data == {
        "from": "PROCESSING",
        "to": "NEEDS_CLARIFICATION",
        "reason": "ambiguous article",
    }


def test_transition_rejects_unknown_fields(session: Session) -> None:
    request = make_request(session, Status.PROCESSING)
    with pytest.raises(ValueError, match="no_such_column"):
        transition(session, request.id, Status.FAILED, fields={"no_such_column": 1})


def test_transition_without_commit_can_be_rolled_back(session: Session) -> None:
    # Used by the orchestrator to persist a turn and its status change atomically (SPEC §7.2).
    request = make_request(session, Status.PROCESSING)

    transition(session, request.id, Status.REJECTED, commit=False)
    session.rollback()

    session.expire_all()
    assert session.get(PurchaseRequest, request.id).status == Status.PROCESSING
    assert events_of(session, request) == []


def test_transition_unknown_request(session: Session) -> None:
    import uuid

    with pytest.raises(RequestNotFound):
        transition(session, uuid.uuid4(), Status.PROCESSING)


NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("status", "age_s", "expected"),
    [
        (Status.PROCESSING, 121, True),
        (Status.SUBMITTING, 121, True),
        (Status.PROCESSING, 60, False),
        (Status.SUBMITTING, 119, False),
        (Status.FAILED, 3600, False),
        (Status.NEEDS_CLARIFICATION, 3600, False),
    ],
)
def test_is_stale(status: Status, age_s: int, expected: bool) -> None:
    request = PurchaseRequest.new(original_text="x", requester=None, status=status)
    request.updated_at = NOW - timedelta(seconds=age_s)
    assert is_stale(request, stale_after_s=120, now=NOW) is expected


def test_is_stale_handles_naive_datetimes_from_sqlite() -> None:
    request = PurchaseRequest.new(original_text="x", requester=None, status=Status.PROCESSING)
    request.updated_at = (NOW - timedelta(seconds=500)).replace(tzinfo=None)
    assert is_stale(request, stale_after_s=120, now=NOW) is True
