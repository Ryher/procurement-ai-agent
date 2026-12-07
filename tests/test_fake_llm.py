"""The FakeLLM validator must reject what the real API rejects, or the scenario tests prove
nothing about the live demo."""

import pytest

from tests.fakes import ConversationError, FakeLLM, assistant, text, tool_use, validate_messages


def user(*content: dict) -> dict:
    return {"role": "user", "content": list(content)}


def asst(*content: dict) -> dict:
    return {"role": "assistant", "content": list(content)}


def result(tool_use_id: str, content: str = "ok") -> dict:
    return {"type": "tool_result", "tool_use_id": tool_use_id, "content": content}


CALL = {"type": "tool_use", "id": "t1", "name": "search_articles", "input": {}}


def test_valid_tool_round_trip() -> None:
    validate_messages([user(text("hi")), asst(CALL), user(result("t1"), text("User reply: x"))])


def test_plain_string_content_is_allowed() -> None:
    validate_messages([{"role": "user", "content": "hi"}])


@pytest.mark.parametrize(
    ("messages", "message"),
    [
        ([], "empty"),
        ([asst(text("hi"))], "first message"),
        ([user(text("hi")), asst(text("question?"))], "end with an assistant"),
        ([user(text("hi")), asst(CALL), user(text("no result"))], "do not match"),
        ([user(text("hi")), asst(CALL), user(result("other"))], "do not match"),
        ([user(text("a")), user(text("b"))], "alternate"),
        ([user(text("hi")), asst(CALL), user(text("x"), result("t1"))], "must come before"),
        ([user(result("t1"))], "do not match"),
        ([user()], "must not be empty"),
    ],
)
def test_rejects_invalid_conversations(messages: list, message: str) -> None:
    with pytest.raises(ConversationError, match=message):
        validate_messages(messages)


def test_fake_llm_returns_scripted_responses_and_records_requests() -> None:
    first = assistant(tool_use("search_articles", {"query": "chair"}))
    llm = FakeLLM(first)

    response = llm.create(system="s", messages=[user(text("hi"))], tools=[])

    assert response is first
    assert llm.requests[0]["messages"] == [user(text("hi"))]
    with pytest.raises(AssertionError, match="ran out"):
        llm.create(system="s", messages=[user(text("hi"))], tools=[])


def test_fake_llm_records_a_copy() -> None:
    messages = [user(text("hi"))]
    llm = FakeLLM(assistant(text("ok?")))
    llm.create(system="s", messages=messages, tools=[])
    messages.append(asst(text("mutated later")))
    assert len(llm.requests[0]["messages"]) == 1


def test_fake_llm_can_raise() -> None:
    llm = FakeLLM(RuntimeError("boom"))
    with pytest.raises(RuntimeError, match="boom"):
        llm.create(system="s", messages=[user(text("hi"))], tools=[])
