"""Database tables (SPEC §4.1).

Money columns are `Numeric` and map to `Decimal`. In JSON columns, money is stored as a
decimal string such as "1100.00", never as a float.
"""

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import JSON, DateTime, ForeignKey, Numeric, String, Text, Uuid
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class Article(Base):
    __tablename__ = "articles"

    id: Mapped[int] = mapped_column(primary_key=True)
    sku: Mapped[str] = mapped_column(String(32), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text)
    category: Mapped[str] = mapped_column(String(32), index=True)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    unit: Mapped[str] = mapped_column(String(16))
    active: Mapped[bool] = mapped_column(default=True)


class CostCenter(Base):
    __tablename__ = "cost_centers"

    code: Mapped[str] = mapped_column(String(16), primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    annual_budget: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    spent: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=Decimal("0.00"))

    @property
    def remaining(self) -> Decimal:
        return self.annual_budget - self.spent


class PurchaseRequest(Base):
    __tablename__ = "purchase_requests"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    status: Mapped[str] = mapped_column(String(32), index=True)
    requester: Mapped[str | None] = mapped_column(String(200))
    original_text: Mapped[str] = mapped_column(Text)

    cost_center_code: Mapped[str | None] = mapped_column(ForeignKey("cost_centers.code"))
    lines: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    total_amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    justification: Mapped[str | None] = mapped_column(Text)
    approval_reasons: Mapped[list[str]] = mapped_column(JSON, default=list)

    clarification_question: Mapped[str | None] = mapped_column(Text)
    rejection_reason: Mapped[str | None] = mapped_column(Text)

    erp_requisition_number: Mapped[str | None] = mapped_column(String(32))
    erp_idempotency_key: Mapped[str] = mapped_column(String(64), unique=True)
    last_error: Mapped[str | None] = mapped_column(Text)

    decided_by: Mapped[str | None] = mapped_column(String(200))
    decision_comment: Mapped[str | None] = mapped_column(Text)

    # Anthropic `messages` array (SPEC §7.2). JSON columns are reassigned, never mutated in place,
    # so SQLAlchemy detects the change.
    conversation: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    events: Mapped[list["RequestEvent"]] = relationship(
        back_populates="request", order_by="RequestEvent.id"
    )

    @classmethod
    def new(cls, *, original_text: str, requester: str | None, status: str) -> "PurchaseRequest":
        request_id = uuid.uuid4()
        return cls(
            id=request_id,
            status=status,
            original_text=original_text,
            requester=requester,
            erp_idempotency_key=f"pr-{request_id}",
            lines=[],
            approval_reasons=[],
            conversation=[],
        )


class RequestEvent(Base):
    __tablename__ = "request_events"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    request_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("purchase_requests.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    type: Mapped[str] = mapped_column(String(32))
    data: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    request: Mapped[PurchaseRequest] = relationship(back_populates="events")
