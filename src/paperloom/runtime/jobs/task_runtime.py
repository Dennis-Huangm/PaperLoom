from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Callable, Iterator


class TaskCancelled(BaseException):
    """Cooperative cancellation signal for long-running background work."""


@dataclass(frozen=True)
class TaskHooks:
    progress: Callable[[str, int | None], None]
    warning: Callable[[str, str], None]
    is_cancelled: Callable[[], bool]
    checkpoint_data: Callable[[str, dict], None] | None = None
    commit: Callable | None = None
    model_progress: Callable[[str, dict | None], None] | None = None


_CURRENT_HOOKS: ContextVar[TaskHooks | None] = ContextVar(
    "paperloom_task_hooks", default=None
)
_IN_PROGRESS_SPAN: ContextVar[bool] = ContextVar(
    "paperloom_in_progress_span", default=False
)


@contextmanager
def bind_task_hooks(hooks: TaskHooks) -> Iterator[None]:
    token = _CURRENT_HOOKS.set(hooks)
    try:
        yield
    finally:
        _CURRENT_HOOKS.reset(token)


def task_checkpoint() -> None:
    """Stop at a safe boundary when the current background job was cancelled."""
    hooks = _CURRENT_HOOKS.get()
    if hooks is not None and hooks.is_cancelled():
        raise TaskCancelled()


def task_supports_cancellation() -> bool:
    return _CURRENT_HOOKS.get() is not None


def model_progress_callback() -> Callable[[str, dict | None], None] | None:
    hooks = _CURRENT_HOOKS.get()
    return hooks.model_progress if hooks else None


def task_checkpoint_data(key: str, value: dict) -> None:
    """Persist resolved input before starting work that depends on it."""
    task_checkpoint()
    hooks = _CURRENT_HOOKS.get()
    if hooks is not None and hooks.checkpoint_data is not None:
        hooks.checkpoint_data(key, value)


def supports_task_checkpoints() -> bool:
    hooks = _CURRENT_HOOKS.get()
    return hooks is not None and hooks.checkpoint_data is not None


def task_progress(detail: str, percent: int | None = None) -> None:
    """Publish a human-readable stage and then continue if not cancelled."""
    task_checkpoint()
    hooks = _CURRENT_HOOKS.get()
    if hooks is not None:
        hooks.progress(detail, percent)


def task_warning(component: str, message: str) -> None:
    """Publish a recoverable component failure without aborting the whole task."""
    task_checkpoint()
    hooks = _CURRENT_HOOKS.get()
    if hooks is not None:
        hooks.warning(component, message)


@contextmanager
def task_subtask(label: str, start: float, end: float, on_progress=None) -> Iterator[None]:
    """Map a child's progress into its share of the parent task."""
    parent = _CURRENT_HOOKS.get()

    def progress(detail, percent):
        if on_progress:
            on_progress(detail, percent)
        if parent:
            parent.progress(f"{label} · {detail}", round(start + (end - start) * (percent or 0) / 100))

    hooks = TaskHooks(progress=progress,
                      warning=lambda component, message: parent.warning(f"{label} · {component}", message) if parent else None,
                      is_cancelled=parent.is_cancelled if parent else lambda: False,
                      model_progress=parent.model_progress if parent else None)
    with bind_task_hooks(hooks):
        yield


def task_subprogress(detail: str, percent: int | None = None) -> None:
    """Emit fine-grained progress only when inside a parent task_progress_span."""
    if _IN_PROGRESS_SPAN.get():
        task_progress(detail, percent)
    else:
        task_checkpoint()


@contextmanager
def task_progress_span(start: float, end: float) -> Iterator[None]:
    """Map child task_progress percentages into [start, end] without altering warnings or labels."""
    parent = _CURRENT_HOOKS.get()
    if parent is None:
        yield
        return
    span_start = float(start)
    span_end = float(end)
    last_percent = round(span_start)

    def progress(detail: str, percent: int | None) -> None:
        nonlocal last_percent
        if percent is not None:
            clamped = max(0.0, min(100.0, float(percent)))
            mapped = round(span_start + (span_end - span_start) * clamped / 100.0)
            last_percent = max(last_percent, mapped)
        parent.progress(detail, last_percent)

    hooks = TaskHooks(
        progress=progress,
        warning=parent.warning,
        is_cancelled=parent.is_cancelled,
        checkpoint_data=parent.checkpoint_data,
        commit=parent.commit,
        model_progress=parent.model_progress,
    )
    span_token = _IN_PROGRESS_SPAN.set(True)
    try:
        with bind_task_hooks(hooks):
            yield
    finally:
        _IN_PROGRESS_SPAN.reset(span_token)


@contextmanager
def task_commit():
    """Serialize the final publication against a GUI cancellation request."""
    hooks = _CURRENT_HOOKS.get()
    task_checkpoint()
    if hooks is not None and hooks.commit is not None:
        with hooks.commit():
            yield
    else:
        yield
