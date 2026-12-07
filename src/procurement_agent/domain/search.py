"""Article search, shared by the `search_articles` tool and `GET /articles` (SPEC §7.1).

The catalog is small (~30 articles), so scoring happens in Python after loading the active
articles. That keeps the behavior identical on PostgreSQL and SQLite.
"""

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from procurement_agent.db.models import Article

_SPLIT = re.compile(r"[\W_]+")


def normalize_terms(query: str) -> list[str]:
    """Lowercase, split on whitespace/punctuation, drop 1-char terms, strip a plural 's'."""
    terms: list[str] = []
    for raw in _SPLIT.split(query.lower()):
        if len(raw) < 2:
            continue
        term = raw[:-1] if len(raw) > 3 and raw.endswith("s") and not raw.endswith("ss") else raw
        if term not in terms:
            terms.append(term)
    return terms


def search_articles(
    session: Session, query: str, category: str | None = None, limit: int = 5
) -> list[Article]:
    """Active articles ranked by the number of distinct matching terms (OR semantics)."""
    terms = normalize_terms(query)
    if not terms:
        return []

    stmt = select(Article).where(Article.active.is_(True))
    if category:
        stmt = stmt.where(Article.category == category)

    scored: list[tuple[int, str, Article]] = []
    for article in session.scalars(stmt):
        haystack = " ".join(
            (article.name, article.description, article.sku, article.category)
        ).lower()
        score = sum(term in haystack for term in terms)
        if score:
            scored.append((score, article.name, article))

    scored.sort(key=lambda item: (-item[0], item[1]))
    return [article for _, _, article in scored[:limit]]
