"""The reading chat retries a model request on the gateway's transient-failure policy."""
from types import SimpleNamespace

import httpx
import pytest
from openai import APIStatusError

from paperloom.reading import reading_model


def status(code, retry_after=None, body=None):
    headers = {"retry-after": str(retry_after)} if retry_after is not None else {}
    request = httpx.Request("POST", "https://model.invalid/v1/chat/completions")
    return APIStatusError("model service error", response=httpx.Response(code, headers=headers, request=request),
                          body=body)


@pytest.fixture
def clock(monkeypatch):
    now = {"seconds": 0.0}
    monkeypatch.setattr(reading_model, "time", SimpleNamespace(
        monotonic=lambda: now["seconds"], sleep=lambda seconds: now.__setitem__("seconds", now["seconds"] + seconds)))
    return now


def client(clock, *results):
    calls = []

    def create(**_):
        calls.append(clock["seconds"])
        result = results[len(calls) - 1]
        if isinstance(result, Exception):
            raise result
        return result

    return SimpleNamespace(calls=calls, with_options=lambda **_: SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))))


def test_rate_limit_waits_for_retry_after_before_the_next_attempt(clock):
    updates = []
    model = client(clock, status(429, retry_after=3), "answer")
    assert reading_model.create_completion(model, lambda **fields: updates.append(fields), lambda: None) == "answer"
    assert model.calls[0] == 0 and model.calls[1] >= 3
    assert "正在重试" in updates[0]["detail"]


@pytest.mark.parametrize("failure", [
    status(429, retry_after=60),
    status(429, body={"error": {"code": "insufficient_quota"}}),
    status(400),
])
def test_long_cooldowns_exhausted_quota_and_rejections_are_not_retried(clock, failure):
    model = client(clock, failure, "answer")
    with pytest.raises(APIStatusError):
        reading_model.create_completion(model, lambda **_: None, lambda: None)
    assert len(model.calls) == 1
