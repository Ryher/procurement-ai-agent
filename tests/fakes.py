"""FakeLLM and message builders for offline tests (SPEC §7.3).

The FakeLLM validates every request like the real Messages API would, so a conversation that
the real API would reject with a 400 also fails here, not only in the live demo.
"""

import copy
import itertools
from typing import Any

from anthropic.types import Message

_ids = itertools.count(1)


class ConversationError(AssertionError):
    """The request would be rejected by the real API."""


def _blocks(message: dict[str, Any]) -> list[dict[str, Any]]:
    content = message["content"]
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return list(content)


def validate_messages(messages: list[dict[str, Any]]) -> None:
    if not messages:
        raise ConversationError("messages must not be empty")
    if messages[0]["role"] != "user":
        raise ConversationError("the first message must be from the user")
    if messages[-1]["role"] != "user":
        raise ConversationError("the conversation must not end with an assistant message")

    for index, message in enumerate(messages):
        if message["role"] not in ("user", "assistant"):
            raise ConversationError(f"message {index}: unexpected role {message['role']!r}")
        if index and message["role"] == messages[index - 1]["role"]:
            raise ConversationError(f"message {index}: roles must alternate")
        blocks = _blocks(message)
        if not blocks:
            raise ConversationError(f"message {index}: content must not be empty")

        if message["role"] == "user":
            previous = messages[index - 1] if index else None
            expected = (
                {b["id"] for b in _blocks(previous) if b["type"] == "tool_use"}
                if previous
                else set()
            )
            results = [b for b in blocks if b["type"] == "tool_result"]
            got = {b["tool_use_id"] for b in results}
            if got != expected:
                raise ConversationError(
                    f"message {index}: tool_result ids {sorted(got)} do not match the "
                    f"tool_use ids {sorted(expected)} of the previous assistant message"
                )
            first_other = next(
                (i for i, b in enumerate(blocks) if b["type"] != "tool_result"), len(blocks)
            )
            if any(b["type"] == "tool_result" for b in blocks[first_other:]):
                raise ConversationError(
                    f"message {index}: tool_result blocks must come before other content"
                )


class FakeLLM:
    """Returns scripted responses in order and records every request."""

    def __init__(self, *responses: Message | Exception) -> None:
        self.responses = list(responses)
        self.requests: list[dict[str, Any]] = []

    def create(
        self, *, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> Message:
        request = copy.deepcopy({"system": system, "messages": messages, "tools": tools})
        self.requests.append(request)
        validate_messages(request["messages"])
        if not self.responses:
            raise AssertionError("FakeLLM ran out of scripted responses")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    @property
    def last_messages(self) -> list[dict[str, Any]]:
        return self.requests[-1]["messages"]


# --- builders ------------------------------------------------------------------------------


def tool_use(name: str, tool_input: dict[str, Any]) -> dict[str, Any]:
    return {"type": "tool_use", "id": f"toolu_{next(_ids):04d}", "name": name, "input": tool_input}


def text(value: str) -> dict[str, Any]:
    return {"type": "text", "text": value}


def assistant(*blocks: dict[str, Any], stop_reason: str | None = None) -> Message:
    """An assistant response. Like the real model, it starts with a (signed, empty) thinking
    block, which the orchestrator must send back unchanged."""
    has_tool_use = any(b["type"] == "tool_use" for b in blocks)
    thinking = {"type": "thinking", "thinking": "", "signature": f"sig-{next(_ids)}"}
    return Message.model_validate(
        {
            "id": f"msg_{next(_ids):04d}",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-5-5",
            "content": [thinking, *blocks],
            "stop_reason": stop_reason or ("tool_use" if has_tool_use else "end_turn"),
            "stop_sequence": None,
            "usage": {"input_tokens": 100, "output_tokens": 20},
        }
    )


def refusal(category: str = "cyber") -> Message:
    return Message.model_validate(
        {
            "id": f"msg_{next(_ids):04d}",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-5-5",
            "content": [],
            "stop_reason": "refusal",
            "stop_sequence": None,
            "stop_details": {"type": "refusal", "category": category, "explanation": "declined"},
            "usage": {"input_tokens": 100, "output_tokens": 0},
        }
    )


def truncated() -> Message:
    return assistant(text("I was about to"), stop_reason="max_tokens")
