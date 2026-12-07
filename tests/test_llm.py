"""AnthropicLLMClient request parameters, checked without network access."""

import logging
from typing import Any

import pytest

from procurement_agent.agent.llm import (
    REFUSAL_FALLBACK_BETA,
    AnthropicLLMClient,
    supports_refusal_fallback,
)
from procurement_agent.agent.tools import TOOLS
from procurement_agent.config import Settings


class Capture:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def create(self, **params: Any) -> str:
        self.calls.append(params)
        return "response"


def client_with_capture(monkeypatch: pytest.MonkeyPatch, **settings: Any):
    client = AnthropicLLMClient(Settings(_env_file=None, anthropic_api_key="test-key", **settings))
    standard, beta = Capture(), Capture()
    monkeypatch.setattr(client._client, "messages", standard)
    monkeypatch.setattr(client._client.beta, "messages", beta)
    return client, standard, beta


MESSAGES = [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("claude-opus-5-5", True),
        ("claude-sonnet-5-5", True),
        ("claude-haiku-5-5", False),
        ("claude-fable-5-2", False),
    ],
)
def test_supports_refusal_fallback(model: str, expected: bool) -> None:
    assert supports_refusal_fallback(model) is expected


def test_opus_uses_beta_endpoint_with_default_fallbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    client, standard, beta = client_with_capture(
        monkeypatch, llm_model="claude-opus-5-5", llm_refusal_fallback=True, llm_effort="high"
    )

    client.create(system="sys", messages=MESSAGES, tools=TOOLS)

    assert standard.calls == []
    [params] = beta.calls
    assert params["model"] == "claude-opus-5-5"
    assert params["betas"] == [REFUSAL_FALLBACK_BETA]
    assert params["fallbacks"] == "default"
    assert params["thinking"] == {"type": "adaptive"}
    assert params["output_config"] == {"effort": "high"}
    assert params["tool_choice"] == {"type": "auto"}
    assert params["cache_control"] == {"type": "ephemeral"}
    assert params["max_tokens"] == 16000
    assert params["system"] == "sys"
    assert params["tools"] is TOOLS


def test_haiku_ignores_fallback_flag_with_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        client, standard, beta = client_with_capture(
            monkeypatch, llm_model="claude-haiku-5-5", llm_refusal_fallback=True
        )
    assert "LLM_REFUSAL_FALLBACK is ignored" in caplog.text

    client.create(system="sys", messages=MESSAGES, tools=TOOLS)

    assert beta.calls == []
    [params] = standard.calls
    assert "fallbacks" not in params and "betas" not in params


def test_fallback_can_be_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    client, standard, beta = client_with_capture(
        monkeypatch, llm_model="claude-opus-5-5", llm_refusal_fallback=False
    )
    client.create(system="sys", messages=MESSAGES, tools=TOOLS)
    assert beta.calls == [] and len(standard.calls) == 1


def test_defaults_are_haiku_without_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    defaults = Settings(_env_file=None)
    assert defaults.llm_model == "claude-haiku-5-5"
    assert defaults.llm_refusal_fallback is False
    client, standard, beta = client_with_capture(monkeypatch)
    client.create(system="sys", messages=MESSAGES, tools=TOOLS)
    assert beta.calls == [] and standard.calls[0]["model"] == "claude-haiku-5-5"


def test_tool_schemas_are_strict() -> None:
    for tool in TOOLS:
        assert tool["strict"] is True
        schema = tool["input_schema"]
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == set(schema["properties"])
