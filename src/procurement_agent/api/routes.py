from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from procurement_agent.dependencies import get_session

router = APIRouter()

SessionDep = Annotated[Session, Depends(get_session)]


@router.get("/health", tags=["system"])
def health(session: SessionDep, response: Response) -> dict[str, str]:
    """Liveness and DB check. The ERP check follows in M5."""
    try:
        session.execute(text("SELECT 1"))
        db_status = "ok"
    except SQLAlchemyError:
        db_status = "error"
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return {"status": "ok" if db_status == "ok" else "degraded", "db": db_status}
