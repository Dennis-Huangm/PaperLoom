"""Replay completed overview operations in order, within one explicit retry chain."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import time

import httpx
from openai import APIConnectionError, APIStatusError

from ..discovery.active_search import ActiveSearch, LookupFailure, lookup_error
from ..papers.models import Paper
from ..reports.report_checkpoint import CheckpointWriteError
from ..runtime.jobs.task_runtime import (
    supports_task_checkpoints, task_checkpoint, task_checkpoint_data, task_progress,
)
from ..runtime.model_access.llm import ReportOutputError, _retry_delay, bind_model_call_context
from ..utils import write_json


def backoff(exc, stage, attempt, delays):
    """Return None for non-transient errors, False when automatic retries end."""
    interrupted = isinstance(exc, ReportOutputError) and (
        "传输中断" in str(exc) or "结束标记" in str(exc))
    if interrupted and isinstance(exc.__cause__, APIStatusError):
        exc = exc.__cause__
    if isinstance(exc, APIStatusError):
        if exc.status_code not in (408, 429, 500, 502, 503, 504, 524):
            return None
        minimum = _retry_delay(exc)
        if minimum is None:
            return False
    elif isinstance(exc, (APIConnectionError, httpx.TransportError, ConnectionError, TimeoutError)):
        minimum = 0
    elif interrupted:
        minimum = 0
    else:
        return None
    if attempt >= len(delays):
        return False
    delay = max(minimum, delays[attempt])
    task_progress(f"{stage}遇到模型服务中断，{delay:g} 秒后重试（{attempt+1}/{len(delays)}）…")
    while delay > 0:
        task_checkpoint()
        interval = min(delay, .25)
        time.sleep(interval)
        delay -= interval
    task_checkpoint()
    return True


def overview_chat(llm, stage, *args, **kwargs):
    writing = stage == "写作"
    delays = (3, 12, 30) if writing else (2, 6)
    with bind_model_call_context(stage="overview-draft" if writing else "overview-editor"):
        for attempt in range(len(delays) + 1):
            task_checkpoint()
            try:
                return llm.chat(*args, **kwargs)
            except Exception as exc:
                if not backoff(exc, stage, attempt, delays):
                    raise


class OverviewProgress:
    """Only validated data is persisted, never a client, credential or callable."""

    def __init__(self, destination, fingerprint, config, saved=None):
        self.destination = destination
        self.payload = {"format": 1, "fingerprint": fingerprint, "model": config.llm.model,
                        "overview_text_chars": config.llm.overview_text_chars, "steps": []}
        self.steps = self.payload["steps"]
        self.active = supports_task_checkpoints()
        self.history = (saved or {}).get("steps", [])
        self.slot = (saved or {}).get("slot", 0)

    @property
    def replaying(self):
        return len(self.steps) < len(self.history)

    def step(self, stage, inputs, run, *, reusable=None):
        if not self.active and not self.replaying:
            return run()
        task_checkpoint()
        key = hashlib.sha256(json.dumps(inputs, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        entry = self.history[len(self.steps)] if self.replaying else None
        matches = entry is not None and entry["stage"] == stage and entry["key"] == key
        if matches and (reusable is None or reusable(entry["result"])):
            self.steps.append(entry)
            return deepcopy(entry["result"])
        result = run()
        # Retry failed optional decisions. If the same fallback still
        # applies, later successful calls keep their original inputs.
        if matches and json.loads(json.dumps(result)) == entry["result"]:
            self.steps.append(entry)
            return result
        self.history = []
        if self.active:
            self.steps.append({"stage": stage, "key": key, "result": deepcopy(result)})
            # The job points at the old file until the new snapshot is durable.
            self.slot = 1 - self.slot
            path = self.destination / f"progress-{self.slot}.json"
            try:
                write_json(path, self.payload)
                task_checkpoint_data("overview_review", {"id": self.destination.name, "slot": self.slot,
                                     "digest": hashlib.sha256(path.read_bytes()).hexdigest(), "stage": stage})
            except Exception as exc:
                raise CheckpointWriteError("无法保存小综述进度") from exc
        return result

    def collect(self, collect, profile, warnings):
        def fetch():
            papers, states = collect(profile, warnings)
            return [p.to_dict() for p in papers], states, warnings

        papers, states, notes = self.step("检索", profile, fetch)
        warnings[:] = notes
        return [Paper.from_dict(p) for p in papers], states

    def material(self, source, original, downloads, load):
        def read():
            start = len(downloads.log)
            text = load()
            return text, source, downloads.log[start:]

        start = len(downloads.log)
        text, item, log = self.step("原文", [source["arxiv_id"], source["version"], original], read)
        source.update(item)
        downloads.log[start:] = log
        return text


class OverviewSearch(ActiveSearch):
    """Rebuild action budgets, deduplication and paper admission via normal execute()."""

    def __init__(self, *args, progress, **kwargs):
        super().__init__(*args, **kwargs)
        self.progress = progress

    def _plan_chat(self, *args, **kwargs):
        return overview_chat(self.clients.llm, "补查规划", *args, **kwargs)

    def plan(self, purpose, context, *, can_read=False):
        def plan():
            start = len(self.log)
            reply = super(OverviewSearch, self).plan(purpose, context, can_read=can_read)
            return reply, self.log[start:]

        start = len(self.log)
        # A valid empty plan has an explicit actions list. An empty object
        # instead records a planner failure and must be tried again on resume.
        reply, rows = self.progress.step("规划", [purpose, context, can_read, self.log[-6:]], plan,
                                         reusable=lambda saved: "actions" in saved[0])
        self.log[start:] = rows
        return reply

    def _lookup(self, action, fetch):
        def lookup():
            try:
                return fetch(), self.log[-1], self.graph_requests, ""
            except Exception as exc:
                # A failed call already consumed its slot. Never issue it
                # again just to reconstruct the next writer's prompt.
                return [], self.log[-1], self.graph_requests, lookup_error(exc)

        result, row, self.graph_requests, error = self.progress.step("补查", action, lookup)
        self.log[-1].update(row)
        if error:
            raise LookupFailure(error)
        return result

    def lookup_papers(self, tool, query, action):
        def fetch():
            papers = super(OverviewSearch, self).lookup_papers(tool, query, action)
            return [p.to_dict() for p in papers]

        papers = self._lookup(action, fetch)
        return [Paper.from_dict(p) for p in papers]

    def web_leads(self, query):
        return self._lookup(["web", query], lambda: ActiveSearch.web_leads(query))
