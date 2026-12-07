import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from procurement_agent.db.models import Article
from procurement_agent.domain.search import normalize_terms, search_articles


def skus(articles: list[Article]) -> list[str]:
    return [a.sku for a in articles]


@pytest.mark.parametrize(
    ("query", "terms"),
    [
        ("Laptops", ["laptop"]),
        ("ergonomic office chairs", ["ergonomic", "office", "chair"]),
        ('Laptop 16" Pro', ["laptop", "16", "pro"]),
        ("glass, pens; a", ["glass", "pen"]),  # 'ss' is not a plural; 1-char terms dropped
        ("chair chairs CHAIR", ["chair"]),  # de-duplicated
        ("", []),
    ],
)
def test_normalize_terms(query: str, terms: list[str]) -> None:
    assert normalize_terms(query) == terms


def test_plural_finds_both_laptops(session: Session) -> None:
    assert skus(search_articles(session, "laptops")[:2]) == ["IT-LAP-14", "IT-LAP-16"]


def test_best_match_ranks_first(session: Session) -> None:
    result = skus(search_articles(session, "ergonomic office chairs"))
    assert result[0] == "FUR-CHR-ERG"
    assert result[1] == "FUR-CHR-STD"


def test_specific_query_ranks_the_specific_article_first(session: Session) -> None:
    assert search_articles(session, "16 inch pro laptop")[0].sku == "IT-LAP-16"


def test_no_vehicles_in_catalog(session: Session) -> None:
    assert search_articles(session, "car") == []
    assert search_articles(session, "company car") == []


def test_returns_at_most_five(session: Session) -> None:
    assert len(search_articles(session, "office")) == 5


def test_category_filter(session: Session) -> None:
    result = search_articles(session, "office", category="furniture")
    assert result
    assert {a.category for a in result} == {"furniture"}


def test_inactive_articles_are_excluded(session: Session) -> None:
    chair = session.scalar(select(Article).where(Article.sku == "FUR-CHR-ERG"))
    chair.active = False
    session.commit()
    assert "FUR-CHR-ERG" not in skus(search_articles(session, "ergonomic office chair"))


def test_empty_query_returns_nothing(session: Session) -> None:
    assert search_articles(session, "  ") == []
