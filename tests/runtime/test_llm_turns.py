"""Conversation turns stream through the model gateway, with its waits and parameter fallbacks."""
import json

import httpx
import pytest
from openai import APIError, APIStatusError

from paperloom.runtime.jobs.task_runtime import TaskCancelled
from paperloom.runtime.model_access.llm import BUSY_RETRY_DELAYS, TURN_REASONING_KEPT, ChatTurn, UnusableTurn
from tests.runtime.test_llm_requests import BUSY, UPSTREAM, offline_llm  # noqa: F401  (fixture)

TURN = ChatTurn(messages=[{"role": "user", "content": "解释核心思想"}], max_tokens=1000)
DONE = b"data: [DONE]\n\n"


def chunk(delta, finish=None):
    data = {"id": "reply", "created": 0, "model": "test", "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    return ("data: " + json.dumps(data) + "\n\n").encode()


def sse(*events):
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b"".join(events))


def status(code, retry_after=None, body=None):
    headers = {"retry-after": str(retry_after)} if retry_after is not None else {}
    return httpx.Response(code, headers=headers, json=body or {"error": {"message": "model service error"}})


def test_a_rate_limit_waits_for_retry_after_then_streams(offline_llm):
    replies = [status(429, retry_after=3), sse(chunk({"content": "回答"}), chunk({}, "stop"), DONE)]
    llm, requests, sleeps = offline_llm(lambda request: replies.pop(0))
    waits = []
    result = llm.stream_turn(TURN, lambda text, reasoning: None, on_wait=waits.append)
    assert result.text == "回答" and result.finish_reason == "stop"
    assert len(requests) == 2 and sum(sleeps) >= 3
    assert "暂时不可用" in waits[0]


@pytest.mark.parametrize("reply", [
    lambda: status(429, retry_after=60),
    lambda: status(429, body={"error": {"code": "insufficient_quota", "message": "quota"}}),
    lambda: status(400),
])
def test_long_cooldowns_exhausted_quota_and_rejections_are_not_retried(offline_llm, reply):
    llm, requests, _ = offline_llm(lambda request: reply())
    with pytest.raises(APIStatusError):
        llm.stream_turn(TURN, lambda text, reasoning: None)
    assert len(requests) == 1


def test_a_busy_provider_inside_the_stream_waits_and_asks_again(offline_llm):
    # Some relays report their concurrency limit as an error event in an HTTP 200 stream.
    replies = [sse(BUSY), sse(chunk({"content": "完整回答"}), chunk({}, "stop"), DONE)]
    llm, requests, sleeps = offline_llm(lambda request: replies.pop(0))
    seen, waits = [], []
    result = llm.stream_turn(TURN, lambda text, reasoning: seen.append(text), on_wait=waits.append)
    assert result.text == "完整回答" and seen == ["完整回答"] and len(requests) == 2
    assert sum(sleeps) == pytest.approx(BUSY_RETRY_DELAYS[0]) and "繁忙" in waits[0]


def test_a_failure_after_text_was_shown_is_not_retried(offline_llm):
    # The reader already saw the start of the answer; the caller keeps it rather than restart.
    llm, requests, _ = offline_llm(lambda request: sse(chunk({"content": "半句"}), BUSY))
    seen = []
    with pytest.raises(APIError):
        llm.stream_turn(TURN, lambda text, reasoning: seen.append(text))
    assert seen == ["半句"] and len(requests) == 1


def test_a_turn_keeps_the_end_of_long_reasoning_and_counts_all_of_it(offline_llm):
    thoughts = [chunk({"reasoning_content": letter * TURN_REASONING_KEPT}) for letter in "ab"]
    llm, _, _ = offline_llm(lambda request: sse(*thoughts, chunk({"content": "答"}), chunk({}, "stop"), DONE))
    shown = []
    result = llm.stream_turn(TURN, lambda text, reasoning: shown.append(len(reasoning)))
    assert result.reasoning == "b" * TURN_REASONING_KEPT and result.reasoning_chars == 2 * TURN_REASONING_KEPT
    assert max(shown) == TURN_REASONING_KEPT


def test_a_rejected_reasoning_effort_is_dropped_and_remembered(offline_llm):
    sent = []

    def respond(request):
        body = json.loads(request.content)
        sent.append(body)
        if "reasoning_effort" in body:
            return httpx.Response(400, json={"error": {"message": "Unsupported parameter: reasoning_effort",
                                                       "param": "reasoning_effort", "code": "unsupported_parameter"}})
        return sse(chunk({"content": "回答"}), chunk({}, "stop"), DONE)

    llm, _, _ = offline_llm(respond)
    turn = ChatTurn(messages=TURN.messages, max_tokens=1000, reasoning_effort="high")
    assert llm.stream_turn(turn, lambda text, reasoning: None).text == "回答"
    assert llm.stream_turn(turn, lambda text, reasoning: None).text == "回答"
    assert ["reasoning_effort" in body for body in sent] == [True, False, False]
    assert sent[-1]["stream"] is True and sent[-1]["max_tokens"] == 1000


def test_tool_calls_and_reasoning_are_collected_from_the_stream(offline_llm):
    def call(index, call_id=None, **function):
        return {"tool_calls": [{"index": index, "id": call_id, "type": "function", "function": function}]}

    events = [chunk({"reasoning_content": "先想"}), chunk(call(0, "call-0", name="search", arguments='{"q":')),
              chunk(call(0, arguments='"x"}')), chunk({}, "tool_calls"), DONE]
    llm, requests, _ = offline_llm(lambda request: sse(*events))
    tools = [{"type": "function", "function": {"name": "search", "parameters": {}}}]
    turn = ChatTurn(messages=TURN.messages, max_tokens=1000, tools=tools, tool_choice="auto")
    seen = []
    result = llm.stream_turn(turn, lambda text, reasoning: seen.append(reasoning))
    assert result.tool_calls == [{"id": "call-0", "type": "function",
                                  "function": {"name": "search", "arguments": '{"q":"x"}'}}]
    assert result.reasoning == "先想" and result.reasoning_chars == 2 and seen == ["先想"]
    assert result.finish_reason == "tool_calls"
    sent = json.loads(requests[0].content)
    assert sent["tools"] == tools and sent["tool_choice"] == "auto"
    with pytest.raises(UnusableTurn, match="工具过多"):
        llm.stream_turn(ChatTurn(messages=TURN.messages, max_tokens=1000, tools=tools, max_tool_calls=0),
                        lambda text, reasoning: None)


def test_an_error_event_after_the_turn_finished_keeps_it(offline_llm):
    llm, requests, _ = offline_llm(lambda request: sse(chunk({"content": "完整"}), chunk({}, "stop"), UPSTREAM))
    assert llm.stream_turn(TURN, lambda text, reasoning: None).text == "完整"
    assert len(requests) == 1


def test_stopping_during_a_wait_ends_the_turn(offline_llm):
    llm, requests, _ = offline_llm(lambda request: sse(BUSY))
    calls = []

    def checkpoint():
        calls.append(1)
        if len(calls) > 2:
            raise TaskCancelled()

    with pytest.raises(TaskCancelled):
        llm.stream_turn(TURN, lambda text, reasoning: None, checkpoint=checkpoint)
    assert len(requests) == 1
