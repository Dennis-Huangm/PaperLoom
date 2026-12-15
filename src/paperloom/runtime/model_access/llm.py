"""OpenAI-compatible model gateway: one request in, one answer or a typed failure out.

Callers state their policy on the ``ModelRequest`` (whether a complete answer is
required, who retries transient failures, how to validate the text, what to call the
step). The gateway owns the transport: streaming, gateways that ignore ``stream``,
learned fallbacks for unsupported parameters, ``Retry-After`` and budgets. A
conversation that calls tools, as the reading chat does, streams each turn as a
``ChatTurn`` with the same waits and parameter fallbacks, outside budgets and attempt
observers.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
import hashlib
import json
import logging
import math
import mimetypes
from pathlib import Path
import re
from threading import Lock
import time
from typing import Any, Callable, Literal, Protocol

import httpx
from openai import APIConnectionError, APIError, APIStatusError, OpenAI
from openai.types.chat import ChatCompletion
from pydantic import ValidationError

from ...config import LLMConfig
from ...utils import env
from ..jobs.task_runtime import task_checkpoint
from .model_budget import current_model_budget
from .model_connection import connection_address, figure_address, verify_connection
from .request_progress import RequestProgress, connection_failure, retry_reason


logger = logging.getLogger(__name__)

ModelRole = Literal["general", "vision", "extraction", "table_org", "writing", "review"]
REPORT_ROLES = frozenset({"vision", "extraction", "table_org", "writing", "review"})
LOW_REASONING_ROLES = frozenset({"vision", "extraction", "table_org", "review"})
SHORT_TIMEOUT_ROLES = frozenset({"vision", "table_org"})
VISION_MAX_TOKENS = 4096
_ROLE_LABELS: dict[str, str] = {
    "general": "模型请求", "vision": "图示解读", "extraction": "正文抽取",
    "table_org": "表格整理", "writing": "精读改写", "review": "审读",
}

AttemptCallback = Callable[[dict[str, Any]], None]

# Some relays report a rate or concurrency limit as an error event inside an HTTP 200 stream.
_PROVIDER_BUSY = re.compile(r"rate.?limit|concurrency limit|too many (?:concurrent )?requests|retry later"
                            r"|overloaded", re.IGNORECASE)
# Seconds to wait before each repeat of a request the provider refused as busy.
BUSY_RETRY_DELAYS = (15.0, 30.0, 60.0)
# Relays may cut a long stream (one cuts at ten minutes): continue a cut answer this often.
MAX_CONTINUATIONS = 3
# A stream cut after this long most likely met a relay's duration cap: continue at once.
LONG_STREAM_SECONDS = 300.0
# An earlier cut means the service is struggling: wait this long before each continuation.
CUT_RETRY_DELAYS = (15.0, 45.0, 90.0)
# Token-like runs in a provider's error message, kept out of request logs.
_SECRET_LIKE = re.compile(r"[A-Za-z0-9_\-]{24,}")
CONTINUE_PROMPT = ("上一条回答在传输途中断开了，上面是已经收到的部分。请从断开处继续输出剩余内容："
                   "不要重复已有内容，不要添加任何说明，保持原来的格式，直接接着写到结束。")


# What complete() raises once the provider still fails after the retries it allows.
ProviderError = APIError


class IncompleteAnswer(RuntimeError):
    """A request that requires a complete answer did not receive one."""


class AnswerTruncated(IncompleteAnswer):
    """The answer reached the output limit."""


class AnswerInterrupted(IncompleteAnswer):
    """The answer stopped before its end marker; part of it may have arrived.

    ``partial`` is the text an attempt received before its stream broke off; the
    transport failure or provider error event is then its ``__cause__``.
    """

    def __init__(self, message: str, partial: str = "") -> None:
        super().__init__(message)
        self.partial = partial


class AnswerEmpty(IncompleteAnswer):
    """The model finished without returning text."""


@dataclass(frozen=True, slots=True)
class ModelEndpoint:
    model: str
    api_key: str
    base_url: str
    report_output_limit: int | None = None


@dataclass(frozen=True, slots=True)
class ModelRequest:
    """One model call and the caller's policy for it."""

    role: ModelRole
    system: str
    user: str
    image_path: Path | None = None
    json_mode: bool = False
    temperature: float | None = None
    # One more attempt after a transient, empty or unsupported-parameter failure.
    retry_on_error: bool = True
    # False when the caller backs off transient failures itself.
    transport_retry: bool = True
    stream: bool | None = None
    max_tokens: int | None = None
    reasoning_effort: str | None = "auto"
    short_timeout: bool = False
    # None: report roles require an answer that ends with its stop marker.
    require_complete: bool | None = None
    stage: str = ""
    # Shown in request progress and in failure messages.
    label: str = ""
    # Appended to an incomplete-answer message, e.g. how to continue.
    resume_hint: str = ""
    cache_key: str = ""
    cache_salt: tuple[Any, ...] = ()
    # Decides whether a cache may keep the answer.
    accept: Callable[[str], bool] | None = None
    # Raises for an unusable answer; the attempt records the failure first.
    validate: Callable[[str], object] | None = None

    @property
    def requires_stop(self) -> bool:
        return self.role in REPORT_ROLES if self.require_complete is None else self.require_complete

    @property
    def display_label(self) -> str:
        return self.label or _ROLE_LABELS.get(self.role, "模型请求")


@dataclass(frozen=True, slots=True)
class ModelResponse:
    text: str
    finish_reason: str | None
    completion_tokens: int | None = None
    streamed: bool = False
    elapsed_seconds: float = 0.0
    from_cache: bool = False


@dataclass(frozen=True, slots=True)
class ChatTurn:
    """One streamed request of a conversation that may call tools (the reading chat)."""

    messages: list[dict[str, Any]]
    max_tokens: int
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | None = None
    reasoning_effort: str = ""
    # A turn that runs away with tool calls is stopped before its stream ends.
    max_tool_calls: int = 30
    max_argument_chars: int = 16000


@dataclass(frozen=True, slots=True)
class TurnResult:
    text: str
    # The latest TURN_REASONING_KEPT characters of the turn's reasoning.
    reasoning: str
    # All reasoning characters streamed, to estimate cost when usage is not reported.
    reasoning_chars: int
    tool_calls: list[dict[str, Any]]
    finish_reason: str | None
    completion_tokens: int | None = None


class UnusableTurn(RuntimeError):
    """A turn the caller cannot use, such as one requesting too many tools; for users."""


# Waits for transient failures of one turn, after the first attempt.
TURN_TRANSIENT_RETRIES = 2
# A turn keeps only the end of a long reasoning passage; earlier thoughts are counted.
TURN_REASONING_KEPT = 24000


class ModelGateway(Protocol):
    @property
    def enabled(self) -> bool: ...

    def complete(
        self,
        request: ModelRequest,
        *,
        on_attempt: AttemptCallback | None = None,
    ) -> ModelResponse: ...

    def endpoint_identity(self, role: ModelRole = "general") -> str: ...


_OBSERVER: ContextVar[AttemptCallback | None] = ContextVar("model_attempt_observer", default=None)


def _chain(first: AttemptCallback, second: AttemptCallback) -> AttemptCallback:
    def observe(event: dict[str, Any]) -> None:
        for observer in (first, second):
            try:
                observer(event)
            except Exception:
                logger.debug("model attempt observer failed", exc_info=True)
    return observe


@contextmanager
def observe_model_attempts(observer: AttemptCallback | None):
    """Report every model attempt below this point, in addition to outer observers.

    A gateway caller that passes ``on_attempt`` explicitly replaces these observers.
    """
    previous = _OBSERVER.get()
    current = previous if observer is None else observer if previous is None else _chain(previous, observer)
    token = _OBSERVER.set(current)
    try:
        yield
    finally:
        _OBSERVER.reset(token)


def provider_busy(exc: BaseException) -> bool:
    """A rate or concurrency limit that the provider reported without an HTTP error status."""
    if not isinstance(exc, APIError) or isinstance(exc, (APIStatusError, APIConnectionError)):
        return False
    body = exc.body if isinstance(exc.body, dict) else {}
    code = str(body.get("code") or body.get("type") or "")
    return "rate_limit" in code or code == "429" or bool(_PROVIDER_BUSY.search(exc.message or ""))


def provider_error_fields(exc: BaseException) -> dict[str, Any]:
    """What a provider said in an error event that ended or refused a stream, for request logs.

    Only the event's type and code and a short message with token-like runs removed are
    kept; a transport failure has no such event and returns nothing.
    """
    cause = exc.__cause__ if isinstance(exc, AnswerInterrupted) else exc
    if not isinstance(cause, APIError) or isinstance(cause, (APIStatusError, APIConnectionError)):
        return {}
    body = cause.body if isinstance(cause.body, dict) else {}
    fields = {
        "provider_error_type": str(body.get("type") or "")[:60],
        "provider_error_code": str(body.get("code") or "")[:60],
        "provider_error": _SECRET_LIKE.sub("<redacted>", str(cause.message or ""))[:120],
    }
    return {name: value for name, value in fields.items() if value} | {"provider_busy": provider_busy(cause)}


def _continue_delay(exc: AnswerInterrupted, elapsed: float, continuation: int) -> float:
    """Seconds to wait before continuing an answer cut off after ``elapsed`` seconds."""
    if provider_busy(exc.__cause__):
        return BUSY_RETRY_DELAYS[min(continuation, len(BUSY_RETRY_DELAYS)) - 1]
    if elapsed >= LONG_STREAM_SECONDS:
        return 0.0
    return CUT_RETRY_DELAYS[min(continuation, len(CUT_RETRY_DELAYS)) - 1]


def is_transient(exc: BaseException) -> bool:
    """Whether repeating the failed request shortly may succeed."""
    if provider_busy(exc):
        return True
    if isinstance(exc, AnswerInterrupted):
        cause = exc.__cause__
        return is_transient(cause) if isinstance(cause, APIStatusError) else True
    if isinstance(exc, APIStatusError):
        return exc.status_code in {408, 409, 429} or exc.status_code >= 500
    return isinstance(exc, (APIConnectionError, httpx.TransportError, ConnectionError, TimeoutError))


def retry_delay(exc: BaseException) -> float | None:
    """Seconds to wait before repeating a transient failure.

    None when the provider asks not to retry soon: an exhausted quota, an explicit
    no-retry header or a cooldown longer than ten seconds.
    """
    if provider_busy(exc):
        return BUSY_RETRY_DELAYS[0]
    if isinstance(exc, AnswerInterrupted):
        cause = exc.__cause__
        return retry_delay(cause) if isinstance(cause, APIStatusError) else 0.0
    if not isinstance(exc, APIStatusError):
        return 1.0
    if exc.response.headers.get("x-should-retry") == "false":
        return None
    body = exc.body if isinstance(exc.body, dict) else {}
    body = body.get("error", body)
    if isinstance(body, dict) and body.get("code") in {"insufficient_quota", "billing_hard_limit_reached"}:
        return None
    headers = exc.response.headers
    delay = 1.0
    try:
        if "retry-after-ms" in headers:
            delay = float(headers["retry-after-ms"]) / 1000
        elif "retry-after" in headers:
            try:
                delay = float(headers["retry-after"])
            except ValueError:
                delay = parsedate_to_datetime(headers["retry-after"]).timestamp() - time.time()
    except (ValueError, TypeError, OverflowError):
        pass
    # Leave long server cooldowns to an explicit task resume, never retry early.
    return max(0.0, delay) if math.isfinite(delay) and delay <= 10 else None


def _request_timeout(read_seconds: float) -> httpx.Timeout:
    return httpx.Timeout(read_seconds, connect=10.0, write=60.0, pool=5.0)


def _completion_fields(response: ChatCompletion):
    choice = response.choices[0] if response.choices else None
    if choice is None:
        return "", None, response.usage
    return choice.message.content or "", choice.finish_reason, response.usage


def _read_completion(
    client, kwargs, *, stream: bool, include_usage: bool, requires_stop: bool, cut_message: str,
    progress: RequestProgress,
    mark_stream_time: Callable[[str], None] | None = None,
):
    if not stream:
        return _completion_fields(client.chat.completions.create(**kwargs))
    stream_kwargs = dict(kwargs)
    stream_kwargs["stream"] = True
    if include_usage:
        stream_kwargs["stream_options"] = {"include_usage": True}
    parts: list[str] = []
    reason = usage = None
    raw_stream = client.chat.completions.create(**stream_kwargs)
    if not hasattr(raw_stream, "__enter__"):
        return _completion_fields(raw_stream)
    with raw_stream as events:
        try:
            if mark_stream_time is not None:
                mark_stream_time("response_headers_seconds")
            progress.update("已连接，等待正文")
            # Some compatible gateways ignore stream=true and send a complete JSON response.
            media_type = events.response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if media_type == "application/json":
                events.response.read()
                try:
                    return _completion_fields(ChatCompletion(**events.response.json()))
                except (ValueError, ValidationError) as exc:
                    raise APIError("模型服务返回了无效的 JSON 响应", events.response.request, body=None) from exc
            for index, event in enumerate(events):
                if index == 0 and mark_stream_time is not None:
                    mark_stream_time("first_event_seconds")
                task_checkpoint()
                usage = getattr(event, "usage", None) or usage
                for choice in getattr(event, "choices", ()) or ():
                    if choice.index == 0:
                        text = choice.delta.content if choice.delta else None
                        if text:
                            if not parts and mark_stream_time is not None:
                                mark_stream_time("first_content_seconds")
                            parts.append(text)
                            progress.received(len(text))
                        reason = choice.finish_reason or reason
        except (httpx.TransportError, APIError) as exc:
            # The answer already finished; a dropped connection or an error event a relay
            # appends afterwards takes nothing from it.
            if reason:
                return "".join(parts), reason, usage
            if parts and requires_stop:
                raise AnswerInterrupted(cut_message, "".join(parts)) from exc
            if isinstance(exc, httpx.TransportError) and requires_stop:
                raise APIConnectionError(request=events.response.request) from exc
            raise
    return "".join(parts), reason, usage


def _read_turn(raw_client, kwargs: dict[str, Any], turn: ChatTurn,
               on_delta: Callable[[str, str], None], checkpoint: Callable[[], None]) -> TurnResult:
    stream = raw_client.chat.completions.create(**kwargs)
    text = reasoning = ""
    reasoning_chars = 0
    calls: dict[int, dict[str, Any]] = {}
    reason = tokens = None
    try:
        for chunk in stream:
            checkpoint()
            # Some compatible services send usage in a final chunk with no choices.
            used = getattr(getattr(chunk, "usage", None), "completion_tokens", None)
            if isinstance(used, int) and used > 0:
                tokens = used
            if not getattr(chunk, "choices", None):
                continue
            choice = chunk.choices[0]
            reason = choice.finish_reason or reason
            delta = choice.delta
            if delta is None:
                continue
            thought = getattr(delta, "reasoning_content", None) or getattr(delta, "reasoning", None)
            thought = thought if isinstance(thought, str) else ""
            if thought:
                reasoning_chars += len(thought)
                reasoning = (reasoning + thought)[-TURN_REASONING_KEPT:]
            text += delta.content or ""
            if thought or delta.content:
                on_delta(text, reasoning)
            for part in delta.tool_calls or []:
                if len(calls) >= turn.max_tool_calls and part.index not in calls:
                    raise UnusableTurn("模型一次请求的工具过多")
                entry = calls.setdefault(part.index, {"id": "", "type": "function",
                                                      "function": {"name": "", "arguments": ""}})
                if part.id:
                    entry["id"] = part.id
                if part.function:
                    entry["function"]["name"] += part.function.name or ""
                    entry["function"]["arguments"] += part.function.arguments or ""
                    if len(entry["function"]["arguments"]) > turn.max_argument_chars:
                        raise UnusableTurn("工具参数过长")
    except (httpx.TransportError, APIError) as exc:
        # A turn that already finished keeps its answer; any other break is transient.
        if not reason:
            if isinstance(exc, httpx.TransportError):
                request = getattr(getattr(stream, "response", None), "request", None)
                raise APIConnectionError(request=request or httpx.Request("POST", str(raw_client.base_url))) from exc
            raise
    finally:
        close = getattr(stream, "close", None)
        if close is not None:
            close()
    return TurnResult(text, reasoning, reasoning_chars, list(calls.values()), reason, tokens)


def _incomplete(request: ModelRequest, content: str, reason: str | None,
                limit: int | None) -> IncompleteAnswer | None:
    """The typed failure for an answer that lacks its stop marker or text, if any."""
    label, hint = request.display_label, request.resume_hint
    if reason == "length":
        bound = f"（{limit} tokens）" if limit else ""
        return AnswerTruncated(f"{label}达到输出上限{bound}。{hint}")
    if reason == "stop":
        return None if content.strip() else AnswerEmpty(f"{label}未收到完整内容（结束原因 stop，返回空内容）。{hint}")
    if reason is None:
        if content.strip():
            # A clean end without a reason is not continued: some relays omit the reason.
            return AnswerInterrupted(f"{label}未收到结束标记，已收到部分正文。{hint}")
        return AnswerInterrupted(f"{label}未收到正文或结束标记。{hint}")
    detail = "，返回空内容" if not content.strip() else ""
    return IncompleteAnswer(f"{label}未收到完整内容（结束原因 {reason}{detail}）。{hint}")


def _complete_lines(text: str) -> str:
    """Text up to its last line break; a continuation then starts on a fresh line."""
    return text[:text.rfind("\n") + 1] if "\n" in text else text


def _unsupported_parameter(exc: APIError, kwargs: dict[str, Any]) -> str | None:
    if isinstance(exc, APIStatusError) and exc.status_code not in {400, 422}:
        return None
    if not isinstance(exc.body, dict):
        return None
    body = exc.body.get("error", exc.body)
    if not isinstance(body, dict):
        return None
    message = str(body.get("message", "")).lower()
    unsupported = body.get("code") in {
        "unsupported_parameter",
        "unsupported_value",
        "unknown_parameter",
    } or re.search(
        r"unsupported|not supported|does not support|not support|not allowed|unknown parameter|unrecognized request argument",
        message,
    )
    if unsupported:
        messages = kwargs.get("messages") or []
        if (message.strip().rstrip(".") == "system messages are not allowed"
                and len(messages) == 2 and messages[0].get("role") == "system"
                and isinstance(messages[1].get("content"), str)):
            return "system_role"
        # Match stream_options before stream so stripping stream_options keeps streaming enabled.
        candidates = (
            ("stream_options", r"\bstream_options\b|include_usage"),
            ("reasoning_effort", r"\breasoning[_-]?effort\b"),
            ("temperature", r"\btemperature\b"),
            ("response_format", r"\bresponse_format\b"),
            ("max_tokens", r"\bmax_tokens\b"),
            ("stream", r"\bstream(?:ing)?\b"),
        )
        param = body.get("param")
        for parameter, pattern in candidates:
            if parameter not in kwargs:
                continue
            matches = (param == parameter) if param else bool(re.search(pattern, message))
            if matches:
                return parameter
    return None


def _hash_identity(model: str, base_url: str) -> str:
    return hashlib.sha256(f"{model}\n{base_url}".encode("utf-8")).hexdigest()[:24]


class LLMClient:
    """The OpenAI-compatible adapter at the ModelGateway seam."""

    def __init__(
        self,
        config: LLMConfig,
        *,
        vision_endpoint: ModelEndpoint | None = None,
    ) -> None:
        self.config = config
        api_key = env(config.api_key_env)
        base_url = env(config.base_url_env)
        self.enabled = bool(api_key or base_url)
        address = base_url or connection_address(config)
        verify_connection(config.model, address, vision_endpoint)
        timeout = _request_timeout(config.request_timeout_seconds)
        self.client = (
            OpenAI(
                api_key=api_key or "ollama",
                base_url=address,
                max_retries=0,
                timeout=timeout,
            )
            if self.enabled
            else None
        )
        self._vision_endpoint = vision_endpoint
        self._vision_client = (
            OpenAI(
                api_key=vision_endpoint.api_key or "ollama",
                base_url=figure_address(vision_endpoint),
                max_retries=0,
                timeout=timeout,
            )
            if self.enabled and vision_endpoint is not None
            else None
        )
        self._unsupported_params: dict[str, set[str]] = {}
        self._param_lock = Lock()

    def close(self) -> None:
        if self.client is not None:
            self.client.close()
        if self._vision_client is not None and self._vision_client is not self.client:
            self._vision_client.close()

    def _endpoint_for_role(self, role: ModelRole) -> tuple[Any, str, int | None, str]:
        if role == "vision" and self._vision_client is not None and self._vision_endpoint is not None:
            base_url = str(getattr(self._vision_client, "base_url", "") or self._vision_endpoint.base_url)
            ep_id = _hash_identity(self._vision_endpoint.model, base_url)
            return self._vision_client, self._vision_endpoint.model, self._vision_endpoint.report_output_limit, ep_id
        base_url = str(getattr(self.client, "base_url", "")) if self.client is not None else ""
        ep_id = _hash_identity(self.config.model, base_url)
        return self.client, self.config.model, self.config.report_output_limit, ep_id

    def endpoint_identity(self, role: ModelRole = "general") -> str:
        _, _, _, ep_id = self._endpoint_for_role(role)
        return ep_id

    def _build_messages(self, request: ModelRequest, *, single_user=False) -> list[dict[str, Any]]:
        if request.image_path is None and single_user:
            # Some text gateways accept only a single user message. Preserve the
            # full task and delimit the untrusted payload rather than dropping it.
            return [{"role": "user", "content": request.system + "\n\n---\n以下是本次任务的输入数据：\n" + request.user}]
        if request.image_path is None:
            return [
                {"role": "system", "content": request.system},
                {"role": "user", "content": request.user},
            ]
        mime_type = mimetypes.guess_type(request.image_path.name)[0] or "image/png"
        encoded = base64.b64encode(request.image_path.read_bytes()).decode("ascii")
        return [
            {"role": "system", "content": request.system},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": request.user},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime_type};base64,{encoded}"},
                    },
                ],
            },
        ]

    def complete(
        self,
        request: ModelRequest,
        *,
        on_attempt: AttemptCallback | None = None,
    ) -> ModelResponse:
        """Return the answer, or raise.

        Raises ``AnswerTruncated``, ``AnswerInterrupted`` or ``IncompleteAnswer`` when a
        complete answer is required and missing, the ``validate`` error for an unusable
        answer, and the provider's ``APIError`` once retries are exhausted (see
        ``is_transient`` and ``retry_delay``). An answer cut off after part of it arrived
        is continued from its last complete line, up to ``MAX_CONTINUATIONS`` times.
        """
        client, model_name, endpoint_limit, ep_id = self._endpoint_for_role(request.role)
        if client is None:
            raise RuntimeError(
                f"LLM 未配置：请设置 {self.config.api_key_env}，或同时配置本地 OpenAI-compatible base URL。"
            )
        observer = on_attempt if on_attempt is not None else _OBSERVER.get()
        stage = request.stage or request.cache_key or request.role
        requires_stop = request.requires_stop
        label = request.display_label
        kind = "figure" if request.role == "vision" else "text"

        with self._param_lock:
            known_unsupported = set(self._unsupported_params.get(ep_id, ()))

        single_user = "system_role" in known_unsupported
        prefix = ""  # The received start of an answer the provider cut off.

        def messages() -> list[dict[str, Any]]:
            built = self._build_messages(request, single_user=single_user)
            if prefix:
                built += [{"role": "assistant", "content": prefix}, {"role": "user", "content": CONTINUE_PROMPT}]
            return built

        kwargs: dict[str, Any] = {"model": model_name, "messages": messages()}
        temperature = self.config.temperature if request.temperature is None else request.temperature
        if "temperature" not in known_unsupported:
            kwargs["temperature"] = temperature
        if request.json_mode and "response_format" not in known_unsupported:
            kwargs["response_format"] = {"type": "json_object"}

        if request.max_tokens is not None:
            effective_limit: int | None = (
                min(endpoint_limit, request.max_tokens) if endpoint_limit is not None else request.max_tokens
            )
        elif request.role == "vision":
            effective_limit = (
                min(endpoint_limit, VISION_MAX_TOKENS) if endpoint_limit is not None else VISION_MAX_TOKENS
            )
        elif request.role in REPORT_ROLES:
            # The report output limit caps report steps only, not e.g. an overview draft.
            effective_limit = endpoint_limit
        else:
            effective_limit = None

        if effective_limit is not None:
            limit_key = "max_completion_tokens" if "max_tokens" in known_unsupported else "max_tokens"
            kwargs[limit_key] = effective_limit

        effort = (
            ("low" if request.role in LOW_REASONING_ROLES else None)
            if request.reasoning_effort == "auto"
            else request.reasoning_effort
        )
        if effort and "reasoning_effort" not in known_unsupported:
            kwargs["reasoning_effort"] = effort

        default_stream = request.role in REPORT_ROLES
        stream = default_stream if request.stream is None else request.stream
        if "stream" in known_unsupported:
            stream = False
        include_usage = stream and ("stream_options" not in known_unsupported)

        budget = current_model_budget()
        read_timeout = (
            min(self.config.short_request_timeout_seconds, self.config.request_timeout_seconds)
            if request.short_timeout or request.role in SHORT_TIMEOUT_ROLES
            else self.config.request_timeout_seconds
        )
        raw_client = client.with_options(max_retries=0, timeout=_request_timeout(read_timeout))

        attempt = 0
        transient_retries = 0
        compat_retries = 0
        busy_retries = 0
        continuations = 0
        opt_param_probes = 0
        max_retries = 1 if request.retry_on_error else 0
        previous = ""

        while True:
            attempt += 1
            task_checkpoint()
            if budget is not None:
                budget.reserve()
            task_checkpoint()
            started = time.monotonic()
            if observer is not None:
                try:
                    observer({"event": "started", "kind": kind, "role": request.role, "stage": stage, "attempt": attempt})
                except Exception:
                    pass
            outcome = "interrupted"
            status = None
            delay = 0.0
            diagnostics: dict[str, Any] = {
                "stream": stream,
                "role": request.role,
                "output_limit": effective_limit,
                "read_timeout_seconds": read_timeout,
            }
            if prefix:
                diagnostics["continued_chars"] = len(prefix)

            def mark_stream_time(name: str) -> None:
                # Elapsed since this attempt started. An event can precede visible JSON.
                diagnostics[name] = round(time.monotonic() - started, 3)

            failure = None
            progress = RequestProgress(label, attempt, previous, read_timeout)
            try:
                content, reason, usage = _read_completion(
                    raw_client,
                    kwargs,
                    stream=stream,
                    include_usage=include_usage,
                    requires_stop=requires_stop,
                    cut_message=f"{label}传输中断，已收到部分正文。{request.resume_hint}",
                    progress=progress,
                    mark_stream_time=mark_stream_time,
                )
                completion_tokens = getattr(usage, "completion_tokens", None) if usage is not None else None
                diagnostics.update(finish_reason=reason, completion_tokens=completion_tokens)
                details = getattr(usage, "completion_tokens_details", None)
                for name, source in (("prompt_tokens", usage), ("reasoning_tokens", details)):
                    count = getattr(source, name, None)
                    if type(count) is int and count >= 0:
                        diagnostics[name] = count
                if (
                    not content.strip()
                    and not prefix
                    and reason in {"stop", None}
                    and (transient_retries + compat_retries) < max_retries
                ):
                    # Compatible relays occasionally return HTTP 200 with a 0-token empty body;
                    # spend the single retry before failing the step.
                    outcome = "EmptyCompletion"
                    transient_retries += 1
                    delay = 1.0
                else:
                    # A continuation that finds nothing left to write completes the answer.
                    if requires_stop and not (prefix and reason == "stop" and not content.strip()):
                        incomplete = _incomplete(request, content, reason, effective_limit)
                        if incomplete is not None:
                            raise incomplete
                    content = prefix + content
                    if not requires_stop and not content.strip():
                        raise AnswerEmpty(f"{label}返回空内容。{request.resume_hint}")
                    if request.validate is not None:
                        try:
                            request.validate(content)
                        except Exception as exc:
                            diagnostics.update(
                                validation_error=type(exc).__name__,
                                content_chars=len(content),
                                content_tail=content[-160:],
                            )
                            if isinstance(exc, json.JSONDecodeError):
                                diagnostics["json_error"] = exc.msg
                            raise
                    outcome = "success"
                    elapsed = time.monotonic() - started
                    return ModelResponse(
                        text=content,
                        finish_reason=reason,
                        completion_tokens=completion_tokens,
                        streamed=stream,
                        elapsed_seconds=elapsed,
                    )
            except (APIError, IncompleteAnswer) as exc:
                outcome = type(exc).__name__
                failure = connection_failure(exc, progress.chars, "response_headers_seconds" in diagnostics)
                diagnostics.update(provider_error_fields(exc))
                if isinstance(exc, IncompleteAnswer):
                    # JSON mode would make the continuation a separate object.
                    if (not isinstance(exc, AnswerInterrupted) or not exc.partial.strip() or request.json_mode
                            or not (request.retry_on_error and request.transport_retry)
                            or continuations >= MAX_CONTINUATIONS):
                        raise
                    continuations += 1
                    prefix += _complete_lines(exc.partial)
                    kwargs["messages"] = messages()
                    delay = _continue_delay(exc, time.monotonic() - started, continuations)
                    if not delay:
                        continue
                else:
                    busy = provider_busy(exc)
                    status = exc.status_code if isinstance(exc, APIStatusError) else 429 if busy else None
                    sent = dict(kwargs)
                    if stream:
                        sent["stream"] = True
                        if include_usage:
                            sent["stream_options"] = {"include_usage": True}
                    parameter = _unsupported_parameter(exc, sent)
                    is_optional_hint = parameter in {"stream_options", "reasoning_effort", "stream", "system_role"}
                    if parameter and (is_optional_hint or request.retry_on_error):
                        if is_optional_hint and opt_param_probes < 3:
                            opt_param_probes += 1
                        elif request.retry_on_error and (transient_retries + compat_retries) < max_retries:
                            compat_retries += 1
                        else:
                            raise
                        with self._param_lock:
                            self._unsupported_params.setdefault(ep_id, set()).add(parameter)
                        if parameter == "system_role":
                            single_user = True
                            kwargs["messages"] = messages()
                        elif parameter == "stream_options":
                            include_usage = False
                        elif parameter == "stream":
                            stream = False
                            include_usage = False
                        elif parameter == "max_tokens":
                            kwargs["max_completion_tokens"] = kwargs.pop("max_tokens")
                        else:
                            kwargs.pop(parameter, None)
                        continue
                    if busy:
                        # Slots free up as other long answers finish, so wait longer each time.
                        if (not (request.retry_on_error and request.transport_retry)
                                or busy_retries >= len(BUSY_RETRY_DELAYS)):
                            raise
                        delay = BUSY_RETRY_DELAYS[busy_retries]
                        busy_retries += 1
                    else:
                        if (not request.transport_retry or not is_transient(exc)
                                or (transient_retries + compat_retries) >= max_retries
                                or not isinstance(exc, (APIConnectionError, APIStatusError))):
                            raise
                        delay_value = retry_delay(exc)
                        if delay_value is None:
                            raise
                        transient_retries += 1
                        delay = delay_value
                    if requires_stop and status == 524 and not stream:
                        with self._param_lock:
                            unsupported = self._unsupported_params.get(ep_id, ())
                            stream = "stream" not in unsupported
                            include_usage = stream and "stream_options" not in unsupported
            except BaseException as exc:
                outcome = type(exc).__name__
                raise
            finally:
                elapsed = time.monotonic() - started
                if failure:
                    diagnostics.update(failure.fields)
                previous = failure.detail if failure else retry_reason(outcome, status)
                if not delay:
                    progress.close()
                logger.info(
                    "model_request kind=%s role=%s attempt=%d outcome=%s status=%s elapsed_seconds=%.3f",
                    kind,
                    request.role,
                    attempt,
                    outcome,
                    status,
                    elapsed,
                )
                if observer is not None:
                    try:
                        observer(
                            {
                                "event": "finished",
                                "kind": kind,
                                "role": request.role,
                                "stage": stage,
                                "attempt": attempt,
                                "outcome": outcome,
                                "status": status,
                                "elapsed_seconds": round(elapsed, 3),
                                **diagnostics,
                            }
                        )
                    except Exception:
                        pass
            if delay:
                try:
                    progress.update(f"本次请求{previous}，等待重试")
                    while delay > 0:
                        task_checkpoint()
                        interval = min(delay, 0.25)
                        time.sleep(interval)
                        delay -= interval
                finally:
                    progress.close()

    def stream_turn(
        self,
        turn: ChatTurn,
        on_delta: Callable[[str, str], None],
        *,
        on_wait: Callable[[str], None] | None = None,
        checkpoint: Callable[[], None] = task_checkpoint,
    ) -> TurnResult:
        """Stream one conversation turn and return its text, reasoning and tool calls.

        ``on_delta(text, reasoning)`` receives what the turn has produced so far. Until it is
        first called, a busy provider waits ``BUSY_RETRY_DELAYS``, other transient failures
        follow ``retry_delay`` (at most ``TURN_TRANSIENT_RETRIES`` times), and parameters the
        provider rejects are learned and dropped as in ``complete``. Once something was
        shown, reasoning included, a failure is raised instead, so the caller keeps what its
        reader saw. ``on_wait`` describes each wait; ``checkpoint`` runs between stream
        events and during waits and may raise to stop. Raises the provider's error once
        retries are exhausted and ``UnusableTurn`` for a turn that cannot be used.

        Unlike ``complete``, a turn reserves no model budget, reports to no attempt
        observer and needs a provider that streams: interactive reading runs outside
        report tasks.
        """
        client, model_name, _, ep_id = self._endpoint_for_role("general")
        if client is None:
            raise RuntimeError(
                f"LLM 未配置：请设置 {self.config.api_key_env}，或同时配置本地 OpenAI-compatible base URL。"
            )
        raw_client = client.with_options(max_retries=0, timeout=_request_timeout(self.config.request_timeout_seconds))
        attempt = busy_retries = transient_retries = probes = 0
        while True:
            attempt += 1
            checkpoint()
            with self._param_lock:
                unsupported = set(self._unsupported_params.get(ep_id, ()))
            kwargs: dict[str, Any] = {"model": model_name, "messages": turn.messages, "stream": True}
            if "stream_options" not in unsupported:
                kwargs["stream_options"] = {"include_usage": True}
            kwargs["max_completion_tokens" if "max_tokens" in unsupported else "max_tokens"] = turn.max_tokens
            if turn.reasoning_effort and "reasoning_effort" not in unsupported:
                kwargs["reasoning_effort"] = turn.reasoning_effort
            if turn.tools:
                kwargs["tools"] = turn.tools
                if turn.tool_choice:
                    kwargs["tool_choice"] = turn.tool_choice
            started = time.monotonic()
            outcome, status, delay, busy = "interrupted", None, 0.0, False
            shown = False

            def show(text: str, reasoning: str) -> None:
                nonlocal shown
                shown = True
                on_delta(text, reasoning)

            try:
                result = _read_turn(raw_client, kwargs, turn, show, checkpoint)
                outcome = "success"
                return result
            except APIError as exc:
                outcome = type(exc).__name__
                if shown:
                    raise
                parameter = _unsupported_parameter(exc, kwargs)
                if parameter in {"stream_options", "reasoning_effort", "max_tokens"} and probes < 3:
                    probes += 1
                    with self._param_lock:
                        self._unsupported_params.setdefault(ep_id, set()).add(parameter)
                    continue
                busy = provider_busy(exc)
                status = exc.status_code if isinstance(exc, APIStatusError) else 429 if busy else None
                if busy:
                    if busy_retries >= len(BUSY_RETRY_DELAYS):
                        raise
                    delay = BUSY_RETRY_DELAYS[busy_retries]
                    busy_retries += 1
                else:
                    wait = retry_delay(exc) if is_transient(exc) else None
                    if wait is None or transient_retries >= TURN_TRANSIENT_RETRIES:
                        raise
                    delay = max(wait, 0.5 * (transient_retries + 1))
                    transient_retries += 1
            except BaseException as exc:
                outcome = type(exc).__name__
                raise
            finally:
                logger.info("model_request kind=turn attempt=%d outcome=%s status=%s elapsed_seconds=%.3f",
                            attempt, outcome, status, time.monotonic() - started)
            if on_wait is not None:
                count, limit = ((busy_retries, len(BUSY_RETRY_DELAYS)) if busy
                                else (transient_retries, TURN_TRANSIENT_RETRIES))
                on_wait(f"模型服务{'繁忙' if busy else '暂时不可用'}，{math.ceil(delay)} 秒后重试（{count}/{limit}）")
            while delay > 0:
                checkpoint()
                interval = min(delay, 0.25)
                time.sleep(interval)
                delay -= interval

    def chat(
        self,
        system: str,
        user: str,
        json_mode: bool = False,
        *,
        retry_on_error: bool = True,
        temperature: float | None = None,
    ) -> str:
        """The text of a general request; build a ``ModelRequest`` for any other policy."""
        return self.complete(
            ModelRequest(
                role="general",
                system=system,
                user=user,
                json_mode=json_mode,
                temperature=temperature,
                retry_on_error=retry_on_error,
            )
        ).text
