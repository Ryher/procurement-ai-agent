from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from erp_simulator.main import app as erp_app
from procurement_agent.db.models import Article, CostCenter
from procurement_agent.db.seed import ARTICLES, COST_CENTERS, seed


def test_agent_health(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "db": "ok", "erp": "ok"}


def test_erp_health() -> None:
    with TestClient(erp_app) as erp:
        response = erp.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def _count(session: Session, model: type) -> int:
    return session.scalar(select(func.count()).select_from(model))


def test_seed_inserts_demo_data(session: Session) -> None:
    assert _count(session, Article) == len(ARTICLES)
    assert _count(session, CostCenter) == len(COST_CENTERS) == 4
    remaining = {cc.code: cc.remaining for cc in session.scalars(select(CostCenter))}
    assert remaining == {
        "MKT-100": Decimal("3500.00"),
        "SAL-200": Decimal("20000.00"),
        "IT-300": Decimal("40000.00"),
        "HR-400": Decimal("8000.00"),
    }


def test_seed_is_idempotent_and_never_resets_spent(session: Session) -> None:
    hr = session.get(CostCenter, "HR-400")
    hr.spent = Decimal("2900.00")
    session.commit()

    seed(session)

    assert _count(session, Article) == len(ARTICLES)
    assert _count(session, CostCenter) == 4
    session.refresh(hr)
    assert hr.spent == Decimal("2900.00")


def test_catalog_has_no_vehicles(session: Session) -> None:
    # Demo scenario 5 ("company car") relies on this.
    texts = [f"{a.name} {a.description} {a.sku}".lower() for a in session.scalars(select(Article))]
    assert not [t for t in texts if "car" in t.split() or "vehicle" in t]
