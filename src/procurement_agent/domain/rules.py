"""Proposal validation and business rules (SPEC §6).

The LLM only proposes article IDs and quantities. Prices and totals are always recomputed from
the database, and whether approval is required is decided here, never by the model.
"""

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy.orm import Session

from procurement_agent.db.models import Article, CostCenter

CENT = Decimal("0.01")


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def money_str(value: Decimal) -> str:
    """Money in JSON, tool results and ERP payloads: a decimal string such as "1100.00"."""
    return format(money(value), "f")


class RuleViolation(StrEnum):
    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"
    ABOVE_THRESHOLD = "ABOVE_THRESHOLD"


@dataclass(frozen=True)
class ProposedLine:
    # Raw values from the LLM; validation checks the types.
    article_id: Any
    quantity: Any


@dataclass(frozen=True)
class Proposal:
    cost_center_code: str
    lines: list[ProposedLine]
    justification: str


@dataclass(frozen=True)
class ValidationError:
    code: str
    message: str


@dataclass(frozen=True)
class ValidatedLine:
    article_id: int
    sku: str
    name: str
    quantity: int
    unit_price: Decimal
    line_total: Decimal

    def to_json(self) -> dict[str, Any]:
        return {
            "article_id": self.article_id,
            "sku": self.sku,
            "name": self.name,
            "quantity": self.quantity,
            "unit_price": money_str(self.unit_price),
            "line_total": money_str(self.line_total),
        }


@dataclass(frozen=True)
class ValidatedProposal:
    cost_center_code: str
    lines: list[ValidatedLine]
    total: Decimal
    justification: str

    def lines_json(self) -> list[dict[str, Any]]:
        return [line.to_json() for line in self.lines]


def parse_proposal(data: dict[str, Any]) -> Proposal:
    """Build a Proposal from `propose_requisition` tool input. Extra keys (e.g. prices) are
    ignored on purpose."""
    return Proposal(
        cost_center_code=str(data.get("cost_center_code", "")),
        lines=[
            ProposedLine(article_id=line.get("article_id"), quantity=line.get("quantity"))
            for line in data.get("lines", [])
            if isinstance(line, dict)
        ],
        justification=str(data.get("justification", "")),
    )


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def validate_proposal(
    session: Session, proposal: Proposal
) -> ValidatedProposal | list[ValidationError]:
    """Return the validated proposal, or every validation error at once (so the LLM can fix all
    of them in one step)."""
    errors: list[ValidationError] = []

    if session.get(CostCenter, proposal.cost_center_code) is None:
        errors.append(
            ValidationError(
                "UNKNOWN_COST_CENTER", f"Unknown cost center {proposal.cost_center_code!r}."
            )
        )
    if not proposal.lines:
        errors.append(ValidationError("EMPTY_LINES", "The requisition has no lines."))

    seen: set[Any] = set()
    validated_lines: list[ValidatedLine] = []
    for line in proposal.lines:
        if line.article_id in seen:
            errors.append(
                ValidationError(
                    "DUPLICATE_ARTICLE",
                    f"Article {line.article_id} appears more than once; combine the quantities.",
                )
            )
            continue
        seen.add(line.article_id)

        article = (
            session.get(Article, line.article_id) if _is_positive_int(line.article_id) else None
        )
        if article is None or not article.active:
            errors.append(
                ValidationError(
                    "UNKNOWN_ARTICLE",
                    f"Article {line.article_id!r} does not exist or is not orderable. "
                    "Use an id returned by search_articles.",
                )
            )
            continue
        if not _is_positive_int(line.quantity):
            errors.append(
                ValidationError(
                    "INVALID_QUANTITY",
                    f"Quantity for {article.sku} must be a positive integer, "
                    f"got {line.quantity!r}.",
                )
            )
            continue

        unit_price = money(article.unit_price)
        validated_lines.append(
            ValidatedLine(
                article_id=article.id,
                sku=article.sku,
                name=article.name,
                quantity=line.quantity,
                unit_price=unit_price,
                line_total=money(unit_price * line.quantity),
            )
        )

    if errors:
        return errors
    return ValidatedProposal(
        cost_center_code=proposal.cost_center_code,
        lines=validated_lines,
        total=money(sum((line.line_total for line in validated_lines), Decimal("0"))),
        justification=proposal.justification,
    )


def evaluate_rules(
    proposal: ValidatedProposal, cost_center: CostCenter, *, approval_threshold: Decimal
) -> list[RuleViolation]:
    """Rules that require human approval. An empty list means the request can be submitted."""
    violations: list[RuleViolation] = []
    if proposal.total > cost_center.remaining:
        violations.append(RuleViolation.BUDGET_EXCEEDED)
    if proposal.total > approval_threshold:
        violations.append(RuleViolation.ABOVE_THRESHOLD)
    return violations
