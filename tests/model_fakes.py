"""In-memory adapters at the ModelGateway seam, for tests that do not exercise the transport."""
from __future__ import annotations

from dataclasses import replace
import inspect
from typing import Callable

from paperloom.config import LLMConfig
from paperloom.runtime.model_access.llm import ChatTurn, LLMClient, ModelRequest, ModelResponse, TurnResult

Reply = Callable[[ModelRequest], "str | ModelResponse"]


def _call_chat(chat: Callable[..., str], request: ModelRequest) -> str:
    """Call a ``chat(system, user, ...)`` test function with the options it accepts."""
    try:
        parameters = inspect.signature(chat).parameters
    except (TypeError, ValueError):
        parameters = {}
    keywords = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values())
    options = {}
    if request.json_mode and (keywords or "json_mode" in parameters):
        options["json_mode"] = True
    if request.temperature is not None and (keywords or "temperature" in parameters):
        options["temperature"] = request.temperature
    return chat(request.system, request.user, **options)


class ScriptedGateway:
    """Answer each request with ``reply(request)``: text, a ``ModelResponse``, or an exception.

    ``requests`` keeps every request in order. Attempt events go to an explicit
    ``on_attempt`` observer, as the production gateway reports them.
    """

    def __init__(self, reply: Reply, *, enabled: bool = True, identity: str = "scripted") -> None:
        self.reply = reply
        self.enabled = enabled
        self.identity = identity
        self.requests: list[ModelRequest] = []

    @classmethod
    def from_chat(cls, chat: Callable[..., str], **options) -> "ScriptedGateway":
        """Adapt a ``chat(system, user, ...)`` test function."""
        return cls(lambda request: _call_chat(chat, request), **options)

    def endpoint_identity(self, role: str = "general") -> str:
        return self.identity

    def complete(self, request: ModelRequest, *, on_attempt=None) -> ModelResponse:
        self.requests.append(request)
        event = {"kind": "figure" if request.role == "vision" else "text", "role": request.role,
                 "stage": request.stage or request.cache_key or request.role, "attempt": 1}
        if on_attempt is not None:
            on_attempt({"event": "started", **event})
        outcome = "error"
        try:
            result = self.reply(request)
            response = result if isinstance(result, ModelResponse) else ModelResponse(text=result, finish_reason="stop")
            if request.validate is not None:
                request.validate(response.text)
            outcome = "success"
            return response
        finally:
            if on_attempt is not None:
                on_attempt({"event": "finished", **event, "outcome": outcome, "status": None, "elapsed_seconds": 0.0})

    def chat(self, system: str, user: str, json_mode: bool = False, **_options) -> str:
        return self.complete(ModelRequest(role="general", system=system, user=user, json_mode=json_mode)).text


class ChatModel:
    """Mixin for class-based doubles: ``complete()`` answers through the class's ``chat(system, user, ...)``."""

    enabled = True
    identity = "chat-model"

    def endpoint_identity(self, role: str = "general") -> str:
        return self.identity

    def complete(self, request: ModelRequest, *, on_attempt=None) -> ModelResponse:
        return ModelResponse(text=_call_chat(self.chat, request), finish_reason="stop")


class MockModel(ScriptedGateway):
    """Text answers come from ``chat(system, user, ...)``; figure readings from ``describe_figure(request)``.

    Both are plain attributes, typically ``unittest.mock.Mock``, that tests may replace or inspect.
    Code that calls ``chat`` directly reaches the attribute itself.
    """

    def __init__(self, chat: Callable[..., str] | None = None,
                 describe_figure: Callable[[ModelRequest], str] | None = None, **options) -> None:
        super().__init__(self._answer, **options)
        self.chat = chat
        self.describe_figure = describe_figure

    def _answer(self, request: ModelRequest) -> str:
        if request.role == "vision" and self.describe_figure is not None:
            return self.describe_figure(request)
        return _call_chat(self.chat, request)


def offline_client(openai_client, config: LLMConfig | None = None) -> LLMClient:
    """The production gateway over ``openai_client`` (e.g. a Mock), without credentials or network."""
    llm = LLMClient(replace(config or LLMConfig(), api_key_env="", base_url_env=""))
    llm.client = openai_client
    llm.enabled = True
    return llm


class ScriptedTurns:
    """Answer each conversation turn with the next result: a ``TurnResult``, text, or an exception.

    ``turns`` keeps every ``ChatTurn`` in order; text arrives through ``on_delta`` as it would stream.
    """

    def __init__(self, *results: "TurnResult | str | BaseException") -> None:
        self.results = list(results)
        self.turns: list[ChatTurn] = []

    def stream_turn(self, turn: ChatTurn, on_delta, *, on_wait=None, checkpoint=None) -> TurnResult:
        self.turns.append(turn)
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        if isinstance(result, str):
            result = TurnResult(result, "", 0, [], "stop")
        if result.text or result.reasoning:
            on_delta(result.text, result.reasoning)
        return result
