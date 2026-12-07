"""API request/response models (SPEC §10). Money is serialized as decimal strings."""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer

from procurement_agent.domain.rules import money_str
from procurement_agent.domain.state import Status

Money = Annotated[Decimal, PlainSerializer(money_str, return_type=str, when_used="json")]


class CreateRequestIn(BaseModel):
    text: str = Field(
        min_length=1,
        max_length=5000,
        examples=["We need 2 ergonomic office chairs for HR, cost center HR-400."],
    )
    requester: str | None = Field(default=None, max_length=200, examples=["Jane Doe"])


class ReplyIn(BaseModel):
    message: str = Field(min_length=1, max_length=5000, examples=["3 of the 14 inch one"])


class DecisionIn(BaseModel):
    approver: str = Field(min_length=1, max_length=200, examples=["Max Boss"])
    comment: str | None = Field(default=None, max_length=2000)


class LineOut(BaseModel):
    article_id: int
    sku: str
    name: str
    quantity: int
    unit_price: str
    line_total: str


class RequestOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    status: Status
    requester: str | None
    original_text: str
    cost_center_code: str | None
    lines: list[LineOut]
    total_amount: Money | None
    justification: str | None
    approval_reasons: list[str]
    clarification_question: str | None
    rejection_reason: str | None
    decided_by: str | None
    decision_comment: str | None
    erp_requisition_number: str | None
    last_error: str | None
    created_at: datetime
    updated_at: datetime


class EventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    type: str
    data: dict[str, Any]


class ArticleOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    sku: str
    name: str
    description: str
    category: str
    unit_price: Money
    unit: str


class CostCenterOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    code: str
    name: str
    annual_budget: Money
    spent: Money
    remaining: Money


class HealthOut(BaseModel):
    status: str
    db: str
    erp: str
