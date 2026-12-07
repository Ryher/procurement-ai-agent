"""LLM client (SPEC §7.3). The orchestrator depends only on the `LLMClient` protocol, so tests
plug in a FakeLLM that returns scripted `anthropic.types.Message` objects."""

import logging
from typing import Any, Protocol

import anthropic
from anthropic.types import Message
from anthropic.types.beta import BetaMessage

from procurement_agent.config import Settings

log = logging.getLogger(__name__)

LLMResponse = Message | BetaMessage

REFUSAL_FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_TOKENS = 16000


class LLMClient(Protocol):
    def create(
        self, *, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMResponse: ...


def supports_refusal_fallback(model: str) -> bool:
    # Server-side fallbacks exist for the Opus and Sonnet lines; Haiku has none.
    return model.startswith(("claude-opus-", "claude-sonnet-"))


class AnthropicLLMClient:
    def __init__(self, settings: Settings) -> None:
        api_key = (
            settings.anthropic_api_key.get_secret_value() if settings.anthropic_api_key else None
        )
        # api_key=None lets the SDK resolve credentials itself (ANTHROPIC_API_KEY, `ant auth`).
        self._client = anthropic.Anthropic(api_key=api_key or None, max_retries=2)
        self._model = settings.llm_model
        self._effort = settings.llm_effort
        self._use_fallback = settings.llm_refusal_fallback and supports_refusal_fallback(
            settings.llm_model
        )
        if settings.llm_refusal_fallback and not self._use_fallback:
            log.warning(
                "LLM_REFUSAL_FALLBACK is ignored: model %s has no server-side fallback",
                settings.llm_model,
            )

    def create(
        self, *, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> LLMResponse:
        params: dict[str, Any] = {
            "model": self._model,
            "max_tokens": MAX_TOKENS,
            "system": system,
            "messages": messages,
            "tools": tools,
            "tool_choice": {"type": "auto"},
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": self._effort},
            # Automatic prompt caching: tools, system prompt and the growing conversation are
            # re-sent on every step of the loop.
            "cache_control": {"type": "ephemeral"},
        }
        if self._use_fallback:
            return self._client.beta.messages.create(
                **params, betas=[REFUSAL_FALLBACK_BETA], fallbacks="default"
            )
        return self._client.messages.create(**params)
