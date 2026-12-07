from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from procurement_agent.db.models import Article, CostCenter
from procurement_agent.domain.rules import (
    Proposal,
    ProposedLine,
    RuleViolation,
    ValidatedProposal,
    ValidationError,
    evaluate_rules,
    money_str,
    parse_proposal,
    validate_proposal,
)

THRESHOLD = Decimal("5000")


def article_id(session: Session, sku: str) -> int:
    return session.scalar(select(Article.id).where(Article.sku == sku))


def proposal(session: Session, cost_center: str, *lines: tuple[str, int]) -> Proposal:
    return Proposal(
        cost_center_code=cost_center,
        lines=[ProposedLine(article_id=article_id(session, sku), quantity=q) for sku, q in lines],
        justification="test",
    )


def validated(session: Session, cost_center: str, *lines: tuple[str, int]) -> ValidatedProposal:
    result = validate_proposal(session, proposal(session, cost_center, *lines))
    assert isinstance(result, ValidatedProposal), result
    return result


def violations(session: Session, cost_center: str, *lines: tuple[str, int]) -> list[RuleViolation]:
    vp = validated(session, cost_center, *lines)
    return evaluate_rules(vp, session.get(CostCenter, cost_center), approval_threshold=THRESHOLD)


# --- validation and price recomputation ---------------------------------------------------


def test_valid_proposal_recomputes_prices_from_db(session: Session) -> None:
    vp = validated(session, "HR-400", ("FUR-CHR-ERG", 2))

    assert vp.cost_center_code == "HR-400"
    assert vp.total == Decimal("900.00")
    assert vp.lines_json() == [
        {
            "article_id": article_id(session, "FUR-CHR-ERG"),
            "sku": "FUR-CHR-ERG",
            "name": "Ergonomic Office Chair",
            "quantity": 2,
            "unit_price": "450.00",
            "line_total": "900.00",
        }
    ]


def test_multiple_lines_are_summed(session: Session) -> None:
    vp = validated(session, "IT-300", ("IT-LAP-14", 2), ("IT-MON-24", 3))
    assert vp.total == Decimal("2740.00")  # 2 x 1100 + 3 x 180


def test_prices_supplied_by_the_llm_are_ignored(session: Session) -> None:
    raw = {
        "cost_center_code": "HR-400",
        "justification": "chairs",
        "lines": [
            {
                "article_id": article_id(session, "FUR-CHR-ERG"),
                "quantity": 2,
                "unit_price": "1.00",
                "line_total": "2.00",
            }
        ],
        "total": "2.00",
    }
    vp = validate_proposal(session, parse_proposal(raw))
    assert isinstance(vp, ValidatedProposal)
    assert vp.total == Decimal("900.00")
    assert vp.lines_json()[0]["unit_price"] == "450.00"


def error_codes(result: ValidatedProposal | list[ValidationError]) -> list[str]:
    assert isinstance(result, list), result
    return [e.code for e in result]


def test_unknown_article(session: Session) -> None:
    p = Proposal("HR-400", [ProposedLine(article_id=99999, quantity=1)], "x")
    assert error_codes(validate_proposal(session, p)) == ["UNKNOWN_ARTICLE"]


def test_inactive_article(session: Session) -> None:
    chair = session.get(Article, article_id(session, "FUR-CHR-ERG"))
    chair.active = False
    session.commit()
    result = validate_proposal(session, proposal(session, "HR-400", ("FUR-CHR-ERG", 1)))
    assert error_codes(result) == ["UNKNOWN_ARTICLE"]


@pytest.mark.parametrize("quantity", [0, -1, 1.5, "2", True, None])
def test_invalid_quantity(session: Session, quantity: object) -> None:
    p = Proposal("HR-400", [ProposedLine(article_id(session, "FUR-CHR-ERG"), quantity)], "x")
    assert error_codes(validate_proposal(session, p)) == ["INVALID_QUANTITY"]


def test_unknown_cost_center(session: Session) -> None:
    result = validate_proposal(session, proposal(session, "XX-999", ("FUR-CHR-ERG", 1)))
    assert error_codes(result) == ["UNKNOWN_COST_CENTER"]


def test_empty_lines(session: Session) -> None:
    assert error_codes(validate_proposal(session, Proposal("HR-400", [], "x"))) == ["EMPTY_LINES"]


def test_duplicate_article(session: Session) -> None:
    result = validate_proposal(
        session, proposal(session, "HR-400", ("FUR-CHR-ERG", 1), ("FUR-CHR-ERG", 2))
    )
    assert error_codes(result) == ["DUPLICATE_ARTICLE"]


def test_all_errors_are_reported_at_once(session: Session) -> None:
    p = Proposal(
        "XX-999",
        [ProposedLine(99999, 1), ProposedLine(article_id(session, "IT-LAP-14"), 0)],
        "x",
    )
    result = validate_proposal(session, p)
    assert sorted(error_codes(result)) == [
        "INVALID_QUANTITY",
        "UNKNOWN_ARTICLE",
        "UNKNOWN_COST_CENTER",
    ]
    assert all(e.message for e in result)


def test_parse_proposal_tolerates_missing_keys() -> None:
    p = parse_proposal({})
    assert p == Proposal(cost_center_code="", lines=[], justification="")


# --- business rules ------------------------------------------------------------------------


def test_no_violations(session: Session) -> None:
    assert violations(session, "HR-400", ("FUR-CHR-ERG", 2)) == []  # 900 of 8,000 remaining


def test_budget_exceeded_only(session: Session) -> None:
    # MKT-100 has 3,500 left; 2 x 1,900 = 3,800 is below the 5,000 threshold.
    assert violations(session, "MKT-100", ("IT-LAP-16", 2)) == [RuleViolation.BUDGET_EXCEEDED]


def test_above_threshold_only(session: Session) -> None:
    # SAL-200 has 20,000 left; 3 x 1,900 = 5,700.
    assert violations(session, "SAL-200", ("IT-LAP-16", 3)) == [RuleViolation.ABOVE_THRESHOLD]


def test_both_violations(session: Session) -> None:
    # Demo scenario 3: 5 x 1,900 = 9,500 for marketing.
    assert violations(session, "MKT-100", ("IT-LAP-16", 5)) == [
        RuleViolation.BUDGET_EXCEEDED,
        RuleViolation.ABOVE_THRESHOLD,
    ]


def test_exactly_at_threshold_is_allowed(session: Session) -> None:
    assert violations(session, "IT-300", ("OFF-PAP-A4", 200)) == []  # 200 x 25 = 5,000


def test_exactly_the_remaining_budget_is_allowed(session: Session) -> None:
    assert violations(session, "MKT-100", ("OFF-PAP-A4", 140)) == []  # 140 x 25 = 3,500


# --- money ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [(Decimal("1100"), "1100.00"), (Decimal("0.125"), "0.13"), (Decimal("9500.5"), "9500.50")],
)
def test_money_str(value: Decimal, expected: str) -> None:
    assert money_str(value) == expected
