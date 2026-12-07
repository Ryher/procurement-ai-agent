"""Tools exposed to the LLM (SPEC §7.1).

Tool handlers never write to the database. They return a `ToolOutcome`; the orchestrator
persists the turn and applies a terminal tool's status change in one transaction.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, get_args

from sqlalchemy.orm import Session

from procurement_agent.db.models import CostCenter
from procurement_agent.domain.rules import (
    ValidatedProposal,
    evaluate_rules,
    money_str,
    parse_proposal,
    validate_proposal,
)
from procurement_agent.domain.search import search_articles
from procurement_agent.domain.state import Status

Category = Literal["it_hardware", "office_supplies", "furniture", "software"]
CATEGORIES: list[str] = list(get_args(Category))


TOOLS: list[dict[str, Any]] = [
    {
        "name": "search_articles",
        "description": (
            "Search the company catalog. Returns up to 5 active articles ranked by how many "
            "keywords match. Use short English keywords in the singular."
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": 'Keywords, e.g. "office chair".'},
                "category": {
                    "type": "string",
                    "enum": ["any", *CATEGORIES],
                    "description": 'Restrict to one category, or "any".',
                },
            },
            "required": ["query", "category"],
            "additionalProperties": False,
        },
    },
    {
        "name": "check_budget",
        "description": (
            "Informational: remaining annual budget of a cost center and whether an amount "
            "would fit. The system applies the real budget rules itself when you propose."
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "cost_center_code": {"type": "string", "description": 'e.g. "MKT-100"'},
                "amount": {"type": "string", "description": 'EUR as a decimal, e.g. "1100.00"'},
            },
            "required": ["cost_center_code", "amount"],
            "additionalProperties": False,
        },
    },
    {
        "name": "ask_clarification",
        "description": (
            "Ask the requester one message with all missing or ambiguous points (article, "
            "quantity, cost center). Ends your turn; the requester's reply comes back later."
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {"question": {"type": "string"}},
            "required": ["question"],
            "additionalProperties": False,
        },
    },
    {
        "name": "propose_requisition",
        "description": (
            "Propose the purchase requisition. Prices are taken from the catalog. The system "
            "validates the proposal (errors come back to you) and then decides whether it is "
            "submitted to the ERP directly or needs human approval. Ends your turn if valid."
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "cost_center_code": {"type": "string"},
                "lines": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "article_id": {
                                "type": "integer",
                                "description": "id returned by search_articles",
                            },
                            "quantity": {"type": "integer"},
                        },
                        "required": ["article_id", "quantity"],
                        "additionalProperties": False,
                    },
                },
                "justification": {
                    "type": "string",
                    "description": "Short business reason, in the language of the request.",
                },
            },
            "required": ["cost_center_code", "lines", "justification"],
            "additionalProperties": False,
        },
    },
    {
        "name": "reject_request",
        "description": (
            "Reject the request: only if no catalog article fits at all, or if it is not a "
            "purchase request. Ends your turn and closes the request."
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {"reason": {"type": "string"}},
            "required": ["reason"],
            "additionalProperties": False,
        },
    },
]

TERMINAL_TOOLS = {"ask_clarification", "propose_requisition", "reject_request"}


@dataclass(frozen=True)
class ToolContext:
    session: Session
    approval_threshold: Decimal


@dataclass(frozen=True)
class ToolOutcome:
    content: str
    is_error: bool = False
    terminal: bool = False
    status: Status | None = None  # the status a terminal tool moves the request to
    fields: dict[str, Any] = field(default_factory=dict)
    event_data: dict[str, Any] = field(default_factory=dict)


def _json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False)


def _error(message: str, **extra: Any) -> ToolOutcome:
    return ToolOutcome(content=_json({"error": message, **extra}), is_error=True)


def _search_articles(ctx: ToolContext, tool_input: dict[str, Any]) -> ToolOutcome:
    category = tool_input.get("category")
    articles = search_articles(
        ctx.session,
        str(tool_input.get("query", "")),
        category=None if category in (None, "any") else category,
    )
    results = [
        {
            "id": a.id,
            "sku": a.sku,
            "name": a.name,
            "description": a.description,
            "category": a.category,
            "unit_price": money_str(a.unit_price),
            "unit": a.unit,
        }
        for a in articles
    ]
    payload: dict[str, Any] = {"results": results}
    if not results:
        payload["note"] = "No matching articles. Try other English singular keywords."
    return ToolOutcome(content=_json(payload))


def _check_budget(ctx: ToolContext, tool_input: dict[str, Any]) -> ToolOutcome:
    try:
        amount = Decimal(str(tool_input.get("amount", "")))
    except InvalidOperation:
        return _error("amount must be a decimal string such as '1100.00'")
    cost_center = ctx.session.get(CostCenter, str(tool_input.get("cost_center_code", "")))
    if cost_center is None:
        return ToolOutcome(content=_json({"exists": False}))
    return ToolOutcome(
        content=_json(
            {
                "exists": True,
                "name": cost_center.name,
                "remaining": money_str(cost_center.remaining),
                "sufficient": amount <= cost_center.remaining,
            }
        )
    )


def _ask_clarification(ctx: ToolContext, tool_input: dict[str, Any]) -> ToolOutcome:
    question = str(tool_input.get("question", "")).strip()
    if not question:
        return _error("question must not be empty")
    return ToolOutcome(
        content="Question sent to the requester; waiting for the reply.",
        terminal=True,
        status=Status.NEEDS_CLARIFICATION,
        fields={"clarification_question": question},
    )


def _reject_request(ctx: ToolContext, tool_input: dict[str, Any]) -> ToolOutcome:
    reason = str(tool_input.get("reason", "")).strip()
    if not reason:
        return _error("reason must not be empty")
    return ToolOutcome(
        content="Request rejected.",
        terminal=True,
        status=Status.REJECTED,
        fields={"rejection_reason": reason},
    )


def _propose_requisition(ctx: ToolContext, tool_input: dict[str, Any]) -> ToolOutcome:
    result = validate_proposal(ctx.session, parse_proposal(tool_input))
    if not isinstance(result, ValidatedProposal):
        return _error(
            "The proposal is invalid. Fix these errors and call propose_requisition again.",
            errors=[{"code": e.code, "message": e.message} for e in result],
        )

    cost_center = ctx.session.get(CostCenter, result.cost_center_code)
    violations = evaluate_rules(result, cost_center, approval_threshold=ctx.approval_threshold)
    status = Status.PENDING_APPROVAL if violations else Status.SUBMITTING
    reasons = [v.value for v in violations]
    total = money_str(result.total)
    if violations:
        content = (
            f"Requisition proposed (total {total} EUR). It needs human approval "
            f"({', '.join(reasons)}); status PENDING_APPROVAL. Nothing else to do."
        )
    else:
        content = (
            f"Requisition proposed (total {total} EUR). No approval needed; it is being "
            "submitted to the ERP. Nothing else to do."
        )
    return ToolOutcome(
        content=content,
        terminal=True,
        status=status,
        fields={
            "cost_center_code": result.cost_center_code,
            "lines": result.lines_json(),
            "total_amount": result.total,
            "justification": result.justification,
            "approval_reasons": reasons,
        },
        event_data={"total_amount": total, "approval_reasons": reasons},
    )


HANDLERS: dict[str, Callable[[ToolContext, dict[str, Any]], ToolOutcome]] = {
    "search_articles": _search_articles,
    "check_budget": _check_budget,
    "ask_clarification": _ask_clarification,
    "propose_requisition": _propose_requisition,
    "reject_request": _reject_request,
}


def execute_tool(ctx: ToolContext, name: str, tool_input: Any) -> ToolOutcome:
    handler = HANDLERS.get(name)
    if handler is None:
        return _error(f"unknown tool {name!r}")
    if not isinstance(tool_input, dict):
        return _error("tool input must be an object")
    return handler(ctx, tool_input)
