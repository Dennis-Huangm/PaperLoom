"""Transient model activity for the job card, independent of checkpoint logging."""
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import uuid4

import httpx
from openai import APIConnectionError, APITimeoutError

from ..jobs.task_runtime import model_progress_callback


def retry_reason(outcome: str, status: int | None) -> str:
    if status:
        return f"返回 HTTP {status}"
    return {
        "APITimeoutError": "超时",
        "APIConnectionError": "连接失败",
        "EmptyCompletion": "返回空内容",
        "AnswerInterrupted": "中途断开",
    }.get(outcome, "未完成")


class RequestProgress:
    """One outbound attempt. Only counters and safe labels reach the UI."""

    def __init__(self, label: str, attempt: int, previous: str, timeout: float):
        self.chars = 0
        self.publish = model_progress_callback()
        if not self.publish:
            return
        self.key = uuid4().hex
        self.started_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        self.last_content_at = ""
        self.label = label
        if attempt > 1:
            self.label += f" · 正在重试（第 {attempt} 次请求，上次请求{previous}）"
        self.timeout = f"{timeout / 60:g} 分钟" if timeout % 60 == 0 else f"{timeout:g} 秒"
        self.update("等待模型响应")

    def update(self, state: str) -> None:
        if self.publish:
            self.publish(self.key, {
                "detail": f"{self.label} · {state}",
                "started_at": self.started_at,
                "last_content_at": self.last_content_at,
                "chars": self.chars,
                "timeout": self.timeout,
            })

    def received(self, count: int) -> None:
        self.chars += count
        if self.publish:
            self.last_content_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            self.update("正在接收正文")

    def close(self) -> None:
        if self.publish:
            self.publish(self.key, None)


@dataclass(frozen=True)
class ConnectionFailure:
    detail: str
    fields: dict


def connection_failure(exc: Exception, chars: int, connected: bool) -> ConnectionFailure | None:
    """Keep only exception classes and counts. Messages can contain credentials or paper text."""
    chain = []
    cause = exc
    while cause is not None and cause not in chain:
        chain.append(cause)
        cause = cause.__cause__
    transport = next((e for e in chain if isinstance(e, httpx.TransportError)), None)
    if transport is None and not isinstance(exc, APIConnectionError):
        return None
    if chars:
        phase, label = "receiving_content", f"已收到 {chars} 个正文字符后"
    elif connected:
        phase, label = "waiting_for_content", "已连接，等待首段正文时"
    else:
        phase, label = "before_response", "收到响应前"
    error = transport or exc
    name = type(error).__name__
    reason = "连接中断"
    if isinstance(error, (httpx.TimeoutException, APITimeoutError)):
        reason = "超时"
    elif isinstance(error, httpx.RemoteProtocolError):
        reason = "远端协议异常"
    elif isinstance(error, httpx.ConnectError):
        reason = "连接失败"
    fields = dict(connection_phase=phase, received_chars=chars, transport_error=name,
                  root_error=type(chain[-1]).__name__)
    return ConnectionFailure(f"{label}{reason}（{name}）", fields)
