"""REST API (SPEC §10). A failed LLM or ERP call is not an HTTP error: the endpoint answers
200/201 with status FAILED / ERP_FAILED. 409 means the action is not allowed in the current
status, 404 an unknown request id."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Query, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from procurement_agent.agent.llm import LLMClient
from procurement_agent.agent.orchestrator import Orchestrator
from procurement_agent.agent.tools import Category
from procurement_agent.api.schemas import (
    ArticleOut,
    CostCenterOut,
    CreateRequestIn,
    DecisionIn,
    EventOut,
    HealthOut,
    ReplyIn,
    RequestOut,
)
from procurement_agent.config import Settings
from procurement_agent.db.models import Article, CostCenter, PurchaseRequest, RequestEvent
from procurement_agent.dependencies import get_app_settings, get_erp_client, get_llm, get_session
from procurement_agent.domain.search import search_articles
from procurement_agent.domain.state import InvalidTransition, RequestNotFound, Status
from procurement_agent.erp.client import ErpClient

router = APIRouter()

SessionDep = Annotated[Session, Depends(get_session)]


def get_orchestrator(
    session: SessionDep,
    llm: Annotated[LLMClient, Depends(get_llm)],
    erp: Annotated[ErpClient, Depends(get_erp_client)],
    settings: Annotated[Settings, Depends(get_app_settings)],
) -> Orchestrator:
    return Orchestrator(session, llm, erp, settings)


OrchestratorDep = Annotated[Orchestrator, Depends(get_orchestrator)]

CONFLICT = {409: {"description": "Action not allowed in the current status"}}
NOT_FOUND = {404: {"description": "Unknown request id"}}


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(InvalidTransition)
    async def invalid_transition(_: Request, exc: InvalidTransition) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={
                "detail": str(exc),
                "current_status": exc.current.value,
                "requested_status": exc.target.value,
            },
        )

    @app.exception_handler(RequestNotFound)
    async def request_not_found(_: Request, exc: RequestNotFound) -> JSONResponse:
        return JSONResponse(status_code=status.HTTP_404_NOT_FOUND, content={"detail": str(exc)})


# --- purchase requests ---------------------------------------------------------------------


@router.post(
    "/requests",
    response_model=RequestOut,
    status_code=status.HTTP_201_CREATED,
    tags=["requests"],
    summary="Submit a free-text purchase request",
)
def create_request(body: CreateRequestIn, orchestrator: OrchestratorDep) -> PurchaseRequest:
    """Stores the request and runs the agent synchronously. The response shows where it
    ended: SUBMITTED, NEEDS_CLARIFICATION, PENDING_APPROVAL, REJECTED, ERP_FAILED or FAILED."""
    return orchestrator.create_request(body.text, body.requester)


@router.get("/requests", response_model=list[RequestOut], tags=["requests"])
def list_requests(
    session: SessionDep, status_filter: Annotated[Status | None, Query(alias="status")] = None
) -> list[PurchaseRequest]:
    stmt = select(PurchaseRequest).order_by(PurchaseRequest.created_at.desc())
    if status_filter is not None:
        stmt = stmt.where(PurchaseRequest.status == status_filter)
    return list(session.scalars(stmt))


def _get_request(session: Session, request_id: uuid.UUID) -> PurchaseRequest:
    request = session.get(PurchaseRequest, request_id)
    if request is None:
        raise RequestNotFound(request_id)
    return request


@router.get(
    "/requests/{request_id}", response_model=RequestOut, responses=NOT_FOUND, tags=["requests"]
)
def get_request(request_id: uuid.UUID, session: SessionDep) -> PurchaseRequest:
    return _get_request(session, request_id)


@router.get(
    "/requests/{request_id}/events",
    response_model=list[EventOut],
    responses=NOT_FOUND,
    tags=["requests"],
    summary="Audit trail: status changes, LLM calls, tool calls, ERP attempts, errors",
)
def get_events(request_id: uuid.UUID, session: SessionDep) -> list[RequestEvent]:
    _get_request(session, request_id)
    stmt = (
        select(RequestEvent).where(RequestEvent.request_id == request_id).order_by(RequestEvent.id)
    )
    return list(session.scalars(stmt))


@router.post(
    "/requests/{request_id}/reply",
    response_model=RequestOut,
    responses={**CONFLICT, **NOT_FOUND},
    tags=["requests"],
    summary="Answer the agent's clarification question",
)
def reply(request_id: uuid.UUID, body: ReplyIn, orchestrator: OrchestratorDep) -> PurchaseRequest:
    return orchestrator.reply(request_id, body.message)


@router.post(
    "/requests/{request_id}/approve",
    response_model=RequestOut,
    responses={**CONFLICT, **NOT_FOUND},
    tags=["approval"],
)
def approve(
    request_id: uuid.UUID, body: DecisionIn, orchestrator: OrchestratorDep
) -> PurchaseRequest:
    return orchestrator.approve(request_id, body.approver, body.comment)


@router.post(
    "/requests/{request_id}/reject",
    response_model=RequestOut,
    responses={**CONFLICT, **NOT_FOUND},
    tags=["approval"],
)
def reject(
    request_id: uuid.UUID, body: DecisionIn, orchestrator: OrchestratorDep
) -> PurchaseRequest:
    return orchestrator.reject(request_id, body.approver, body.comment)


@router.post(
    "/requests/{request_id}/retry",
    response_model=RequestOut,
    responses={**CONFLICT, **NOT_FOUND},
    tags=["requests"],
    summary="Retry after FAILED or ERP_FAILED (or a stale PROCESSING/SUBMITTING)",
)
def retry(request_id: uuid.UUID, orchestrator: OrchestratorDep) -> PurchaseRequest:
    return orchestrator.retry(request_id)


# --- master data ---------------------------------------------------------------------------


@router.get("/articles", response_model=list[ArticleOut], tags=["master data"])
def list_articles(
    session: SessionDep,
    q: str | None = None,
    category: Category | None = None,
) -> list[Article]:
    """Without `q`: all active articles. With `q`: the same ranked search the agent uses."""
    if q:
        return search_articles(session, q, category=category, limit=10)
    stmt = select(Article).where(Article.active.is_(True)).order_by(Article.sku)
    if category:
        stmt = stmt.where(Article.category == category)
    return list(session.scalars(stmt))


@router.get("/cost-centers", response_model=list[CostCenterOut], tags=["master data"])
def list_cost_centers(session: SessionDep) -> list[CostCenter]:
    return list(session.scalars(select(CostCenter).order_by(CostCenter.code)))


# --- system --------------------------------------------------------------------------------


@router.get("/health", response_model=HealthOut, tags=["system"])
def health(
    session: SessionDep,
    erp: Annotated[ErpClient, Depends(get_erp_client)],
    response: Response,
) -> HealthOut:
    """503 if the database is down. An unreachable ERP only degrades the service: requests can
    still be processed and end in ERP_FAILED, to be retried later."""
    try:
        session.execute(text("SELECT 1"))
        db_status = "ok"
    except SQLAlchemyError:
        db_status = "error"
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    erp_status = "ok" if erp.health() else "unavailable"
    overall = "ok" if db_status == erp_status == "ok" else "degraded"
    return HealthOut(status=overall, db=db_status, erp=erp_status)
