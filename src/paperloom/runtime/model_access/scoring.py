"""Bound concurrent daily scoring calls while retaining per-job hooks and model budgets."""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field
from threading import Event
from time import monotonic

from ..jobs.task_runtime import task_checkpoint, task_subprogress
from .llm import observe_model_attempts


@dataclass
class _ScoringSession:
    workers: int
    throttled: Event = field(default_factory=Event)
    batches: int = 0
    retries: int = 0


_SESSION: ContextVar[_ScoringSession | None] = ContextVar("daily_scoring", default=None)


@contextmanager
def daily_scoring(workers: int):
    session = _ScoringSession(workers)
    token = _SESSION.set(session)
    stats = {}
    start = monotonic()
    try:
        with observe_model_attempts(_observe_rate_limits):
            yield stats
    finally:
        _SESSION.reset(token)
        if session.batches:
            stats.update(batches=session.batches, retries=session.retries, workers=workers,
                         throttled=session.throttled.is_set(), seconds=round(monotonic() - start, 2))


def scoring_rate_limited() -> None:
    """Switch the current daily scoring session to serial batches."""
    session = _SESSION.get()
    if session:
        session.throttled.set()


def _observe_rate_limits(event: dict) -> None:
    # A 429 counts even when the gateway then recovers on its own retry.
    if event.get("event") == "finished" and event.get("status") == 429:
        scoring_rate_limited()


def score_batches(batches, request, label, count, *, retry=False):
    """Collect in input order. Only the coordinator reports progress and schedules more work."""
    session = _SESSION.get() or _ScoringSession(1)
    total = len(batches)
    if not total:
        return []
    if retry:
        session.retries += total
    else:
        session.batches += total

    def run(batch):
        task_checkpoint()
        try:
            return request(batch)
        except Exception as exc:
            if getattr(exc, "status_code", None) == 429:
                session.throttled.set()
            return exc

    def progress(done):
        if total == 1 and not done:
            detail = "第 1/1 批"
        else:
            detail = f"已完成 {done}/{total} 批"
        workers = 1 if session.throttled.is_set() else min(session.workers, total)
        mode = "限流后串行" if session.throttled.is_set() else f"并发上限 {workers}"
        pct = 90 + 9 * done / total if retry else 85 * done / total
        task_subprogress(f"{label}（{detail}，共 {count} 篇，{mode}）…", round(pct))

    progress(0)
    if total == 1 or session.workers == 1 or session.throttled.is_set():
        results = []
        for batch in batches:
            results.append(run(batch))
            progress(len(results))
        return results

    results = [None] * total
    pending = {}
    submitted = 0
    with ThreadPoolExecutor(max_workers=session.workers, thread_name_prefix="daily-scoring") as pool:
        while submitted < total or pending:
            task_checkpoint()
            while submitted < total and len(pending) < (1 if session.throttled.is_set() else session.workers):
                task_checkpoint()
                future = pool.submit(copy_context().run, run, batches[submitted])
                pending[future] = submitted
                submitted += 1
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                results[pending.pop(future)] = future.result()
            progress(submitted - len(pending))
    return results
