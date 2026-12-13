from __future__ import annotations

import threading
import time
import os
import json
import math
import errno
from pathlib import Path
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Callable, Iterator
from ...utils import write_json


_STATE_LOCK = threading.Lock()
_LOCKS: dict[str, threading.Lock] = {}
_LAST_REQUEST: dict[str, float] = {}
_COOLDOWN_UNTIL: dict[str, float] = {}
_FILE_LOCK_DEPTH = threading.local()
_INTERVALS = {"semantic-scholar": 1.2, "arxiv-api": 3.0, "arxiv-pdf": 3.0,
              "alphaxiv": 3.0, "openalex": 1.0}


class ServiceBusy(Exception):
    """A diagnostic should never queue behind an active job or a cooldown."""


def retry_after_seconds(value: str, now: datetime | None = None) -> float:
    try:
        seconds = float(value)
    except (ValueError, TypeError):
        try:
            deadline = parsedate_to_datetime(value)
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=timezone.utc)
            seconds = (deadline - (now or datetime.now(timezone.utc))).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return 0
    return max(0, seconds) if math.isfinite(seconds) else 0


def record_probe_cooldown(state: dict, retry_after: str) -> None:
    """A single, non-retrying probe still shares the service's backoff."""
    state["cooldown_until"] = time.time() + max(10, retry_after_seconds(retry_after))


def defer_rate_limit(key: str, seconds: float) -> None:
    """Make subsequent requests wait after an upstream rate-limit response."""
    until = time.monotonic() + max(0.0, float(seconds))
    with _STATE_LOCK:
        _COOLDOWN_UNTIL[key] = max(_COOLDOWN_UNTIL.get(key, 0.0), until)
    if key in _INTERVALS:
        with _service_file_lock(key) as state_path:
            state = _read_state(state_path)
            state['cooldown_until'] = max(state.get('cooldown_until', 0.0), time.time() + max(0, seconds))
            write_json(state_path, state)


@contextmanager
def _thread_rate_limit(key: str, minimum_interval: float, checkpoint: Callable[[], None] | None = None) -> Iterator[None]:
    """Serialize a rate-limited external API across all worker instances."""
    with _STATE_LOCK:
        lock = _LOCKS.setdefault(key, threading.Lock())
    if checkpoint is None:
        lock.acquire()
    else:
        while not lock.acquire(timeout=.1):
            checkpoint()
    try:
        last = _LAST_REQUEST.get(key, 0.0)
        elapsed = time.monotonic() - last
        cooldown = _COOLDOWN_UNTIL.get(key, 0.0)
        interval_wait = max(0.0, float(minimum_interval) - elapsed) if last else 0.0
        cooldown_wait = max(0.0, cooldown - time.monotonic())
        wait = max(interval_wait, cooldown_wait)
        if wait:
            if checkpoint is None:
                time.sleep(wait)
            else:
                deadline = time.monotonic() + wait
                while time.monotonic() < deadline:
                    checkpoint()
                    time.sleep(min(.1, max(0, deadline - time.monotonic())))
        yield
    finally:
        _LAST_REQUEST[key] = time.monotonic()
        lock.release()


def _state_path(key):
    if key not in _INTERVALS:
        raise ValueError("未知检索服务")
    default = Path(os.environ.get('LOCALAPPDATA', str(Path.home() / '.cache'))) / 'PaperLoom/rate-limits'
    root = Path(os.environ.get('PAPERLOOM_RATE_LIMIT_DIR', str(default)))
    return root / f"{key}.json"


@contextmanager
def _service_file_lock(key, checkpoint=None, *, wait=True):
    """OS lock shared by this user's GUI, CLI and other project checkouts (same-thread reentrant)."""
    state_path = _state_path(key)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = state_path.with_suffix(".lock").resolve()
    depths = getattr(_FILE_LOCK_DEPTH, 'counts', None)
    if depths is None:
        depths = {}
        _FILE_LOCK_DEPTH.counts = depths
    count = depths.get(lock_file, 0)
    if count > 0:
        depths[lock_file] = count + 1
        try:
            yield state_path
        finally:
            depths[lock_file] = count
        return
    with lock_file.open('a+b') as handle:
        if os.name == 'nt':
            import msvcrt
            def acquire():
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            def release():
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            def acquire():
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            def release():
                fcntl.flock(handle, fcntl.LOCK_UN)
        while True:
            if checkpoint:
                checkpoint()
            try:
                acquire()
                break
            except OSError as exc:
                if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    raise
                if not wait:
                    raise ServiceBusy from exc
                time.sleep(.1)
        depths[lock_file] = 1
        try:
            yield state_path
        finally:
            depths.pop(lock_file, None)
            release()


def _read_state(path):
    if not path.exists():
        return {}
    state = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(state, dict) or any(not isinstance(v, (int, float)) or not math.isfinite(v)
                                          for v in state.values()):
        raise ValueError('服务限速状态无效，已停止请求')
    return state


def service_timing(key: str) -> dict:
    state = _read_state(_state_path(key))
    return {"last_success": state.get("last_success"), "cooldown_until": state.get("cooldown_until", 0)}


@contextmanager
def diagnostic_slot(key: str, minimum_interval: float = 0):
    """Try one probe, keeping its timing and HTTP 429 deadline in the shared state."""
    with _service_file_lock(key, wait=False) as path:
        state = _read_state(path)
        deadline = max(state.get("last_completed", 0) + max(minimum_interval, _INTERVALS[key]),
                       state.get("cooldown_until", 0))
        if deadline > time.time():
            raise ServiceBusy
        try:
            yield state
        finally:
            state["last_completed"] = time.time()
            write_json(path, state)


@contextmanager
def shared_rate_limit(key: str, minimum_interval: float, checkpoint: Callable[[], None] | None = None) -> Iterator[dict | None]:
    """Serialize requests and retries across processes for providers with shared quotas."""
    with _thread_rate_limit(key, minimum_interval, checkpoint):
        if key not in _INTERVALS:
            yield
            return
        with _service_file_lock(key, checkpoint) as path:
            state = _read_state(path)
            interval = max(_INTERVALS[key], float(minimum_interval))
            # Completion-to-start spacing is conservative even for slow requests.
            deadline = max(state.get('last_completed', 0) + interval, state.get('cooldown_until', 0))
            while (remaining := deadline - time.time()) > 0:
                if checkpoint:
                    checkpoint()
                time.sleep(min(.1, remaining))
            if checkpoint:
                checkpoint()
            try:
                yield state
            finally:
                # Re-read state so a reentrant defer_rate_limit() inside the block is preserved.
                latest = _read_state(path)
                if "last_success" in state:
                    latest["last_success"] = state["last_success"]
                latest['last_completed'] = time.time()
                write_json(path, latest)
