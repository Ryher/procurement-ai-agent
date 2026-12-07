"""Orchestrator: state machine + tool-calling loop + ERP submission (SPEC §5, §7.2, §9).

Invariants:
- No DB transaction or row lock is held during an LLM or ERP call.
- A turn (assistant message + tool results + a terminal status change) is persisted in one
  transaction. Refusals, unexpected stop reasons and turns that fail half-way are never
  persisted, so the stored conversation always ends with a user message and can be retried.
- Any unexpected exception moves the request to FAILED (or ERP_FAILED while submitting).
"""

import copy
import logging
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from procurement_agent.agent.llm import LLMClient, LLMResponse
from procurement_agent.agent.prompts import first_user_message, system_prompt
from procurement_agent.agent.tools import TOOLS, ToolContext, ToolOutcome, execute_tool
from procurement_agent.config import Settings
from procurement_agent.db.models import CostCenter, PurchaseRequest, RequestEvent
from procurement_agent.domain.state import (
    InvalidTransition,
    RequestNotFound,
    Status,
    is_stale,
    transition,
)
from procurement_agent.erp.client import AttemptInfo, ErpClient, ErpError, requisition_payload

log = logging.getLogger(__name__)

NOT_EXECUTED = "not executed: a final action was already taken in this turn"


class AgentFailure(Exception):
    """The run cannot continue (refusal, unexpected stop reason, step limit)."""


def _dump(block: Any) -> dict[str, Any]:
    return block.model_dump(mode="json", exclude_none=True)


def append_reply(conversation: list[dict[str, Any]], message: str) -> list[dict[str, Any]]:
    """Add the requester's reply without breaking tool_use/tool_result pairing (SPEC §7.2).

    After ask_clarification the conversation ends with the user message that holds the tool
    results, so the reply is appended to that message. After an end_turn question it ends
    with the assistant message, so the reply becomes a new user message.
    """
    conversation = copy.deepcopy(conversation)
    block = {"type": "text", "text": f"User reply: {message}"}
    if conversation and conversation[-1]["role"] == "user":
        content = conversation[-1]["content"]
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        conversation[-1]["content"] = [*content, block]
    else:
        conversation.append({"role": "user", "content": [block]})
    return conversation


class Orchestrator:
    def __init__(
        self, session: Session, llm: LLMClient, erp: ErpClient, settings: Settings
    ) -> None:
        self.session = session
        self.llm = llm
        self.erp = erp
        self.settings = settings

    # --- public operations (one per API endpoint) ------------------------------------------

    def create_request(self, text: str, requester: str | None = None) -> PurchaseRequest:
        request = PurchaseRequest.new(
            original_text=text, requester=requester, status=Status.RECEIVED
        )
        self.session.add(request)
        self.session.flush()
        self._event(request.id, "status_changed", {"from": None, "to": Status.RECEIVED.value})
        self.session.commit()
        self._begin_run(request.id, Status.RECEIVED)
        return self._reload(request.id)

    def reply(self, request_id: uuid.UUID, message: str) -> PurchaseRequest:
        request = self._get(request_id)
        if Status(request.status) != Status.NEEDS_CLARIFICATION:
            raise InvalidTransition(request_id, Status(request.status), Status.PROCESSING)
        self._begin_run(
            request_id,
            Status.NEEDS_CLARIFICATION,
            fields={
                "conversation": append_reply(request.conversation, message),
                "clarification_question": None,
            },
            event_data={"reply": message},
        )
        return self._reload(request_id)

    def approve(
        self, request_id: uuid.UUID, approver: str, comment: str | None = None
    ) -> PurchaseRequest:
        transition(
            self.session,
            request_id,
            Status.SUBMITTING,
            expected_from=Status.PENDING_APPROVAL,
            fields={"decided_by": approver, "decision_comment": comment},
            event_data={"decision": "approved", "approver": approver},
        )
        self._submit(request_id)
        return self._reload(request_id)

    def reject(
        self, request_id: uuid.UUID, approver: str, comment: str | None = None
    ) -> PurchaseRequest:
        transition(
            self.session,
            request_id,
            Status.REJECTED,
            expected_from=Status.PENDING_APPROVAL,
            fields={
                "decided_by": approver,
                "decision_comment": comment,
                "rejection_reason": comment or "Rejected by approver",
            },
            event_data={"decision": "rejected", "approver": approver},
        )
        return self._reload(request_id)

    def retry(self, request_id: uuid.UUID) -> PurchaseRequest:
        request = self._get(request_id)
        status = Status(request.status)

        if status in (Status.PROCESSING, Status.SUBMITTING):
            if not is_stale(request, stale_after_s=self.settings.stale_after_s):
                raise InvalidTransition(request_id, status, status)
            recovered = Status.FAILED if status == Status.PROCESSING else Status.ERP_FAILED
            transition(
                self.session,
                request_id,
                recovered,
                expected_from=status,
                fields={"last_error": f"recovered stale state {status}"},
                event_data={"reason": "recovered stale state"},
            )
            status = recovered

        if status == Status.FAILED:
            self._begin_run(request_id, Status.FAILED, fields={"last_error": None})
        elif status == Status.ERP_FAILED:
            transition(
                self.session,
                request_id,
                Status.SUBMITTING,
                expected_from=Status.ERP_FAILED,
                event_data={"reason": "manual retry"},
            )
            self._submit(request_id)
        else:
            raise InvalidTransition(request_id, status, Status.PROCESSING)
        return self._reload(request_id)

    # --- agent run -------------------------------------------------------------------------

    def _begin_run(
        self,
        request_id: uuid.UUID,
        from_status: Status,
        *,
        fields: dict[str, Any] | None = None,
        event_data: dict[str, Any] | None = None,
    ) -> None:
        transition(
            self.session,
            request_id,
            Status.PROCESSING,
            expected_from=from_status,
            fields=fields,
            event_data=event_data,
        )
        try:
            self._run_loop(request_id)
        except Exception as exc:  # noqa: BLE001 - any failure must end in FAILED, not hang
            self.session.rollback()
            log.exception("agent run failed for request %s", request_id)
            self._fail(request_id, exc)
            return

        if Status(self._get(request_id).status) == Status.SUBMITTING:
            self._submit(request_id)

    def _run_loop(self, request_id: uuid.UUID) -> None:
        request = self._get(request_id)
        if not request.conversation:
            request.conversation = [first_user_message(request)]
            self.session.commit()

        system = system_prompt(self.session.scalars(select(CostCenter)))
        context = ToolContext(
            session=self.session, approval_threshold=self.settings.approval_threshold_eur
        )

        for step in range(1, self.settings.max_agent_steps + 1):
            conversation = self._get(request_id).conversation
            response = self.llm.create(system=system, messages=conversation, tools=TOOLS)
            self._record_llm_call(request_id, step, response)

            if response.stop_reason == "refusal":
                details = response.stop_details
                category = getattr(details, "category", None)
                raise AgentFailure(f"the model declined the request (category: {category})")

            tool_uses = [b for b in response.content if b.type == "tool_use"]
            assistant_message = {
                "role": "assistant",
                "content": [_dump(b) for b in response.content],
            }

            if response.stop_reason == "end_turn" and not tool_uses:
                question = "\n".join(b.text for b in response.content if b.type == "text").strip()
                self._persist_turn(
                    request_id,
                    [*conversation, assistant_message],
                    terminal=ToolOutcome(
                        content="",
                        terminal=True,
                        status=Status.NEEDS_CLARIFICATION,
                        fields={"clarification_question": question or "(no question text)"},
                        event_data={"via": "end_turn"},
                    ),
                )
                return

            if response.stop_reason != "tool_use" or not tool_uses:
                raise AgentFailure(f"unexpected stop_reason {response.stop_reason!r}")

            results, terminal = self._execute_tools(request_id, context, tool_uses)
            self._persist_turn(
                request_id,
                [*conversation, assistant_message, {"role": "user", "content": results}],
                terminal=terminal,
            )
            if terminal is not None:
                return

        raise AgentFailure(f"step limit exceeded ({self.settings.max_agent_steps} LLM calls)")

    def _execute_tools(
        self, request_id: uuid.UUID, context: ToolContext, tool_uses: list[Any]
    ) -> tuple[list[dict[str, Any]], ToolOutcome | None]:
        """Run tool calls in order; the first successful terminal tool wins (SPEC §7.2)."""
        results: list[dict[str, Any]] = []
        terminal: ToolOutcome | None = None
        for block in tool_uses:
            if terminal is not None:
                outcome = ToolOutcome(content=NOT_EXECUTED, is_error=True)
            else:
                outcome = execute_tool(context, block.name, block.input)
                if outcome.terminal and not outcome.is_error:
                    terminal = outcome
            self._event(request_id, "tool_call", {"name": block.name, "input": block.input})
            self._event(
                request_id,
                "tool_result",
                {
                    "name": block.name,
                    "is_error": outcome.is_error,
                    "content": outcome.content[:500],
                },
            )
            results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": block.id,
                    "content": outcome.content,
                    "is_error": outcome.is_error,
                }
            )
        return results, terminal

    def _persist_turn(
        self,
        request_id: uuid.UUID,
        conversation: list[dict[str, Any]],
        *,
        terminal: ToolOutcome | None,
    ) -> None:
        """Conversation, tool events and the terminal status change in one transaction."""
        request = self._get(request_id)
        request.conversation = conversation
        self.session.flush()
        if terminal is not None and terminal.status is not None:
            transition(
                self.session,
                request_id,
                terminal.status,
                expected_from=Status.PROCESSING,
                fields=terminal.fields,
                event_data=terminal.event_data,
                commit=False,
            )
        self.session.commit()

    def _record_llm_call(self, request_id: uuid.UUID, step: int, response: LLMResponse) -> None:
        usage = response.usage
        self._event(
            request_id,
            "llm_call",
            {
                "step": step,
                "model": response.model,
                "stop_reason": response.stop_reason,
                "input_tokens": usage.input_tokens,
                "output_tokens": usage.output_tokens,
                "cache_read_input_tokens": getattr(usage, "cache_read_input_tokens", None),
            },
        )
        self.session.commit()

    def _fail(self, request_id: uuid.UUID, exc: Exception) -> None:
        message = str(exc) if isinstance(exc, AgentFailure) else f"{type(exc).__name__}: {exc}"
        status = Status(self._get(request_id).status)
        if status not in (Status.PROCESSING, Status.SUBMITTING):
            log.error("not failing request %s: already in %s (%s)", request_id, status, message)
            return
        target = Status.ERP_FAILED if status == Status.SUBMITTING else Status.FAILED
        self._event(request_id, "error", {"error": message})
        transition(
            self.session,
            request_id,
            target,
            expected_from=status,
            fields={"last_error": message},
            commit=False,
        )
        self.session.commit()

    # --- ERP submission --------------------------------------------------------------------

    def _submit(self, request_id: uuid.UUID) -> None:
        """SUBMITTING -> SUBMITTED (number stored, budget charged) or ERP_FAILED."""
        request = self._get(request_id)
        payload = requisition_payload(request)

        def on_attempt(info: AttemptInfo) -> None:
            self._event(
                request_id,
                "erp_attempt",
                {
                    "attempt": info.attempt,
                    "outcome": info.outcome,
                    "status_code": info.status_code,
                    "error": info.error,
                    "duration_ms": info.duration_ms,
                },
            )
            self.session.commit()

        try:
            result = self.erp.create_requisition(
                payload, request.erp_idempotency_key, on_attempt=on_attempt
            )
        except Exception as exc:  # noqa: BLE001 - ErpError or anything unexpected
            self._erp_failed(request_id, exc)
            return

        try:
            cost_center = self.session.get(
                CostCenter, request.cost_center_code, with_for_update=True
            )
            cost_center.spent = cost_center.spent + request.total_amount
            transition(
                self.session,
                request_id,
                Status.SUBMITTED,
                expected_from=Status.SUBMITTING,
                fields={"erp_requisition_number": result.requisition_number, "last_error": None},
                event_data={
                    "requisition_number": result.requisition_number,
                    "attempts": result.attempts,
                    "replayed": result.replayed,
                },
                commit=False,
            )
            self.session.commit()
        except Exception as exc:  # noqa: BLE001
            # The ERP has the requisition but we could not record it. A retry replays the
            # same Idempotency-Key and gets the same number, so nothing is duplicated.
            self._erp_failed(request_id, exc)

    def _erp_failed(self, request_id: uuid.UUID, exc: Exception) -> None:
        self.session.rollback()
        message = str(exc) if isinstance(exc, ErpError) else f"{type(exc).__name__}: {exc}"
        log.warning("ERP submission failed for request %s: %s", request_id, message)
        transition(
            self.session,
            request_id,
            Status.ERP_FAILED,
            expected_from=Status.SUBMITTING,
            fields={"last_error": message},
        )

    # --- helpers ---------------------------------------------------------------------------

    def _get(self, request_id: uuid.UUID) -> PurchaseRequest:
        request = self.session.get(PurchaseRequest, request_id)
        if request is None:
            raise RequestNotFound(request_id)
        return request

    def _reload(self, request_id: uuid.UUID) -> PurchaseRequest:
        request = self._get(request_id)
        self.session.refresh(request)
        return request

    def _event(self, request_id: uuid.UUID, event_type: str, data: dict[str, Any]) -> None:
        self.session.add(RequestEvent(request_id=request_id, type=event_type, data=data))
