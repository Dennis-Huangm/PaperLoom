from __future__ import annotations

from contextlib import contextmanager

import threading
import uuid
import copy
import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from ..artifacts import result_artifact_url
from ...config import AppConfig, llm_settings, task_settings
from .. import process_settings
from ..memory import return_free_memory
from .task_runtime import TaskCancelled, TaskHooks, bind_task_hooks
from .job_store import JobStore
from .job_requests import (
    OPERATIONS,
    full_report,
    recorded_connection_opens,
    report_retry_plan,
    recovery_note,
    recovery_request,
    recovery_runner,
    request_runner,
    restore_config,
    uses_model,
)
from ..model_access.model_route import capture_route, pin_route
from ...papers.paper_data import base_id


@dataclass(frozen=True)
class JobContext:
    """Submission-time research intent, independent of the active GUI profile."""

    config: AppConfig = field(repr=False)
    project_root: Path

    @classmethod
    def capture(cls, config: AppConfig, project_root: Path) -> "JobContext":
        config = copy.deepcopy(config)
        # A task keeps its model connection while it waits, even across preset switches.
        config.llm = pin_route(config.llm, project_root)
        return cls(config, project_root.resolve())

    def identity(self, kind: str, **parameters: object) -> str:
        # This computer's proxy, memory and backup settings never make two requests different.
        payload = {"kind": kind, "parameters": parameters, "config": task_settings(self.config),
                   "project_root": str(self.project_root)}
        return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


JOB_LABELS = {
    "reading": "论文阅读对话",
    "conferences": "会议论文检索",
    "profile-preview": "研究方向试搜",
    "direction-overview": "生成方向小综述",
    "search-index": "更新本地搜索索引",
    "report": "生成完整阅读报告",
    "digest": "刷新每日推荐",
    "weekly": "生成研究周报",
    "compare": "生成跨论文比较",
    "versions": "检查 arXiv 版本更新",
    "version-sync": "同步论文修订版",
    "version-batch": "批量同步论文修订版",
    "citation": "生成相关工作地图",
    # Retired; kept so earlier job records still load in the task history.
    "obsidian": "同步 Obsidian 知识库",
}

FINISHED_STATUSES = {"succeeded", "succeeded_with_warnings", "failed", "cancelled", "interrupted"}

# Low-memory mode runs at most this many tasks at once. Only one PDF is read at a time
# there (sources.pdf_documents), and the rest of a task mostly waits for the model. On a
# 1 GB server four report tasks held the service at its 300 MiB soft limit with 100-140 MiB
# swapped out; six pushed swap past 200 MiB and slowed every page.
LOW_MEMORY_PARALLEL = 4
# A reading answer is short and waits for the model: it never queues behind other tasks.
UNLIMITED_KINDS = frozenset({"reading"})


def _checkpoint_keys(kind: str) -> frozenset[str]:
    operation = OPERATIONS.get(kind)
    return operation.checkpoint_keys if operation else frozenset()


def _recoverable(kind: str, request: dict | None) -> bool:
    return bool(request) and kind in OPERATIONS and OPERATIONS[kind].recoverable(request)


def _continuable(job: "BackgroundJob") -> bool:
    """A finished attempt that can run again: it stopped early, or kept resumable work."""
    return (job.status in {"interrupted", "failed", "cancelled"}
            or job.status == "succeeded_with_warnings" and bool(job.report_progress.get("resumable")))


@dataclass(slots=True)
class BackgroundJob:
    id: str
    kind: str
    label: str
    status: str
    created_at: str
    updated_at: str
    detail: str = ""
    progress: int | None = None
    warnings: list[dict[str, str]] = field(default_factory=list)
    result_url: str | None = None
    profile_id: str = ""
    recoverable: bool = False
    recovery_note: str = ""
    revision_stage: str = ""
    retry_of: str = ""
    retry_job_id: str = ""
    submitted_detail: str = ""
    report_progress: dict = field(default_factory=dict)
    paper_title: str = ""
    step_started_at: str = ""
    model_requests: dict[str, dict] = field(default_factory=dict)


class _JobThreads:
    """Run each admitted background job immediately, without a worker cap."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.threads: set[threading.Thread] = set()
        self.closed = False

    def submit(self, function, *args) -> None:
        def run():
            try:
                function(*args)
            finally:
                with self.lock:
                    self.threads.discard(threading.current_thread())

        with self.lock:
            if self.closed:
                raise RuntimeError("任务执行器已关闭")
            thread = threading.Thread(target=run, name="paperloom-gui")
            self.threads.add(thread)
            try:
                thread.start()
            except BaseException:
                self.threads.discard(thread)
                raise

    def shutdown(self, wait=True, *, cancel_futures=False) -> None:
        with self.lock:
            self.closed = True
            threads = list(self.threads)
        if wait:
            for thread in threads:
                if thread is not threading.current_thread():
                    thread.join()


class JobManager:
    """Durable background jobs with explicit recovery requests.

    Normal runs have no concurrency cap. In low-memory mode at most
    LOW_MEMORY_PARALLEL tasks run at once; reading answers never wait for that limit.
    The mode is read whenever a task is admitted, so switching it in settings needs
    no restart; tasks already running finish as they are.
    """

    def __init__(self, output_root: Path, max_parallel: int | None = None, *,
                 profile_is_deleted: Callable[[str], bool] | None = None) -> None:
        self.output_root = output_root.resolve()
        self.store = JobStore(self.output_root)
        # The limit applies when a job is admitted, so a reading answer can start beside limited tasks.
        self.executor = _JobThreads()
        self.jobs: dict[str, BackgroundJob] = {}
        self.pending: list[tuple[str, Callable[[], Path | None]]] = []
        self.active_count = 0
        self.limited: set[str] = set()  # Running jobs that count toward the limit.
        self.max_parallel = self._bounded_parallelism(max_parallel) if max_parallel is not None else None
        self.lock = threading.RLock()
        self.profile_is_deleted = profile_is_deleted
        self.identities: dict[str, str] = {}
        self.cancel_events: dict[str, threading.Event] = {}
        self.closed = False
        self.requests: dict[str, dict | None] = {}
        self.checkpoints: dict[str, dict] = {}
        self.load_errors: list[str] = []
        try:
            self._restore()
        except Exception:
            self.store.close()
            self.executor.shutdown(wait=False)
            raise

    def _record(self, job):
        record = asdict(job)
        record.pop("model_requests")  # Live connections cannot survive a restart.
        return {"version": 1, "job": record, "identity": self.identities[job.id],
                "request": self.requests.get(job.id), "checkpoint": self.checkpoints.get(job.id, {})}

    def _save(self, job):
        self.store.save(self._record(job))

    @staticmethod
    def _paper_title(checkpoint: dict) -> str:
        paper = checkpoint.get("paper")
        title = paper.get("title") if isinstance(paper, dict) else None
        return " ".join(title.split()) if isinstance(title, str) else ""

    @staticmethod
    def _dismiss_content_warning(job):
        """Drop warnings of retired report checks from records written by older versions."""
        warnings = [w for w in job.warnings if w.get("component") not in {"报告数值核对", "精读审读"}
                    and not (w.get('component') == '报告恢复' and
                             w.get('message') == '部分模型输入或提示词已变化，对应步骤将重新生成。')]
        if len(warnings) == len(job.warnings):
            return False
        job.warnings = warnings
        if job.status == "succeeded_with_warnings":
            job.status = "succeeded_with_warnings" if warnings else "succeeded"
            job.detail = f"任务已完成，但有 {len(warnings)} 个组件异常" if warnings else "任务已完成"
        return True

    @staticmethod
    def _failure(job: BackgroundJob) -> str | None:
        """A warning that means the task failed although it returned a result."""
        operation = OPERATIONS.get(job.kind)
        component = operation.failure_component if operation else ""
        return next((warning["message"] for warning in job.warnings
                     if component and warning.get("component") == component), None)

    def _restore(self):
        loaded = []
        for path, value, error in self.store.records():
            try:
                if error:
                    raise ValueError(str(error))
                job = BackgroundJob(**value["job"])
                if (job.kind not in JOB_LABELS or not re.fullmatch(r"[0-9a-f]{12}", job.id)
                        or job.status not in {"queued", "running", "cancelling", "cancelled", "failed", "interrupted", "succeeded", "succeeded_with_warnings"}
                        or not isinstance(value.get("identity"), str)
                        or not isinstance(value.get("checkpoint", {}), dict)
                        or not isinstance(job.report_progress, dict)):
                    raise ValueError("任务类型或标识无效")
                request = value.get("request")
                if request:
                    cfg = restore_config(request, self.output_root)
                    if cfg.profile_id != job.profile_id or request["kind"] != job.kind:
                        raise ValueError("任务配置与记录不匹配")
                loaded.append((job, value))
            except (TypeError, ValueError, KeyError, AttributeError):
                self.load_errors.append(f"任务记录 {path.name} 无法读取，原文件已保留。")
        for job, value in sorted(loaded, key=lambda item: (item[0].created_at, item[0].id)):
            self.jobs[job.id] = job
            self.identities[job.id] = value["identity"]
            self.requests[job.id] = value.get("request")
            self.checkpoints[job.id] = value.get("checkpoint") or {}
            job.paper_title = self._paper_title(self.checkpoints[job.id])
            self.cancel_events[job.id] = threading.Event()
            request = self.requests[job.id]
            job.recoverable = _recoverable(job.kind, request)
            job.recovery_note = recovery_note(job.kind, self.requests[job.id])
            if self._dismiss_content_warning(job):
                self._save(job)
            failure = self._failure(job)
            if job.status == "succeeded_with_warnings" and failure:
                job.status = "failed"
                job.detail = f"任务失败：{failure}"
                job.progress = None
                self._save(job)
            if job.status in {"queued", "running", "cancelling"}:
                previous = job.detail
                job.status = "interrupted"
                job.detail = "应用退出，任务已中断；上次进度：" + previous
                job.progress = None
                job.updated_at = datetime.now().isoformat(timespec="seconds")
                self._save(job)
        # A persisted recovery replaces its finished parent, including when
        # the application exited between creating the child and deleting it.
        for job in list(self.jobs.values()):
            parent = self.jobs.get(job.retry_of)
            if parent and parent.status in FINISHED_STATUSES and parent.profile_id == job.profile_id:
                self._forget(parent.id)
        from ...reports.report_checkpoint import discard_report_work
        # Nothing runs yet: remove work folders that no retained task can resume.
        discard_report_work(self.output_root, self._report_work_in_use())

    def _report_work(self, job_id: str) -> str:
        work = (self.checkpoints.get(job_id) or {}).get("report_work")
        return str(work.get("id") or "") if isinstance(work, dict) else ""

    def _report_work_in_use(self) -> set[str]:
        """Work folders of tasks that are active or can still be retried or continued."""
        return {self._report_work(job.id) for job in self.jobs.values()
                if self._report_work(job.id) and (job.status not in FINISHED_STATUSES or _continuable(job))}

    def _release_report_work(self, identifier: str) -> None:
        if identifier:
            from ...reports.report_checkpoint import discard_report_work
            discard_report_work(self.output_root, self._report_work_in_use(), only={identifier})

    def _checkpoint_data(self, job_id, key, value):
        with self.lock:
            job = self.jobs[job_id]
            # A nested workflow must not replace the checkpoints of its parent task.
            if key not in _checkpoint_keys(job.kind):
                return
            self.checkpoints[job_id][key] = copy.deepcopy(value)
            if key == "report_progress":
                job.report_progress = copy.deepcopy(value)
            elif key == "paper":
                job.paper_title = self._paper_title(self.checkpoints[job_id])
            self._save(job)

    @staticmethod
    def _bounded_parallelism(value: int) -> int:
        return max(1, min(8, int(value)))

    def submit(
        self, kind: str, detail: str, function: Callable[[], Path | None],
        *, identity: str | None = None, profile_id: str = "",
        request: dict | None = None, retry_of: str = "", checkpoint: dict | None = None,
    ) -> BackgroundJob:
        if kind not in JOB_LABELS:
            raise ValueError(f"未知任务类型：{kind}")
        now = datetime.now().isoformat(timespec="microseconds")
        identity = identity or json.dumps([kind, detail])
        with self.lock:
            if self.closed:
                raise RuntimeError("任务队列已关闭")
            if self.profile_is_deleted and self.profile_is_deleted(profile_id):
                raise ValueError("研究方向已删除，请先恢复再提交任务")
            if request:
                config = restore_config(request, self.output_root)
                if config.profile_id != profile_id or request["kind"] != kind:
                    raise ValueError("任务配置与记录不匹配")
            duplicate = next(
                (
                    job
                    for job in self.jobs.values()
                    if self.identities[job.id] == identity
                    and job.status in {"queued", "running", "cancelling"}
                ),
                None,
            )
            if duplicate:
                return duplicate
            revision_stage = (request or {}).get("parameters", {}).get("stage", "")
            job = BackgroundJob(
                id=uuid.uuid4().hex[:12],
                kind=kind,
                label=JOB_LABELS[kind],
                revision_stage=revision_stage,
                status="queued",
                created_at=now,
                updated_at=now,
                detail=f"排队中 · {detail}",
                profile_id=profile_id,
                recoverable=_recoverable(kind, request),
                recovery_note=recovery_note(kind, request), retry_of=retry_of,
                submitted_detail=detail,
                report_progress=copy.deepcopy((checkpoint or {}).get("report_progress", {})),
                paper_title=self._paper_title(checkpoint or {}),
            )
            # Persist before dispatch. A failed write must not start side effects.
            self.store.save({"version": 1, "job": asdict(job), "identity": identity,
                             "request": copy.deepcopy(request), "checkpoint": copy.deepcopy(checkpoint or {})})
            self.jobs[job.id] = job
            self.identities[job.id] = identity
            self.requests[job.id] = copy.deepcopy(request)
            self.checkpoints[job.id] = copy.deepcopy(checkpoint or {})
            self.cancel_events[job.id] = threading.Event()
            self.pending.append((job.id, function))
            self._dispatch_locked()
        return job

    def submit_request(self, detail: str, request: dict, *, identity: str) -> BackgroundJob:
        """Submit captured intent as both the durable record and execution source."""
        request = copy.deepcopy(request)
        config = restore_config(request, self.output_root)
        return self.submit(request["kind"], detail, request_runner(request, self.output_root),
                           identity=identity, profile_id=config.profile_id, request=request)

    def set_max_parallel(self, value: int) -> None:
        with self.lock:
            self.max_parallel = self._bounded_parallelism(value)
            self._dispatch_locked()

    @property
    def limit(self) -> int | None:
        """How many limited tasks may run at once now; None for no limit."""
        return LOW_MEMORY_PARALLEL if process_settings.low_memory_mode() else self.max_parallel

    def admit_waiting(self) -> None:
        """Start queued tasks a raised limit now allows, e.g. once low-memory mode is off."""
        with self.lock:
            self._dispatch_locked()

    def _dispatch_locked(self) -> None:
        index = 0
        limit = self.limit
        while not self.closed and index < len(self.pending):
            job_id, function = self.pending[index]
            cancel_event = self.cancel_events.get(job_id)
            job = self.jobs.get(job_id)
            if cancel_event is None or job is None or job.status != "queued" or cancel_event.is_set():
                del self.pending[index]
                continue
            limited = job.kind not in UNLIMITED_KINDS
            if limited and limit is not None and len(self.limited) >= limit:
                index += 1  # Keeps its place until a limited task finishes.
                continue
            del self.pending[index]
            previous_detail = job.detail
            previous_progress = job.progress
            job.status = "running"
            job.detail = "正在启动任务…"
            job.progress = 0
            job.updated_at = datetime.now().isoformat(timespec="seconds")
            self._save(job)
            self.active_count += 1
            if limited:
                self.limited.add(job_id)
            try:
                self.executor.submit(self._execute, job_id, function, cancel_event)
            except Exception:
                self.active_count = max(0, self.active_count - 1)
                self.limited.discard(job_id)
                job.status = "queued"
                job.detail = previous_detail
                job.progress = previous_progress
                job.updated_at = datetime.now().isoformat(timespec="seconds")
                self._save(job)
                self.pending.insert(index, (job_id, function))
                raise

    def _execute(
        self,
        job_id: str,
        function: Callable[[], Path | None],
        cancel_event: threading.Event | None = None,
    ) -> None:
        committed = False
        try:
            if cancel_event is None:
                with self.lock:
                    cancel_event = self.cancel_events.get(job_id)
            if cancel_event is None:
                return

            @contextmanager
            def commit():
                nonlocal committed
                with self.lock:
                    if cancel_event.is_set():
                        raise TaskCancelled()
                    yield
                    committed = True

            with self.lock:
                job = self.jobs.get(job_id)
                if job is None:
                    return
                records_checkpoints = bool(_checkpoint_keys(job.kind))
                if cancel_event.is_set():
                    self._update(
                        job_id, status="interrupted" if self.closed else "cancelled",
                        detail="应用关闭，任务尚未开始；可在重启后继续" if self.closed else "任务已取消", progress=None
                    )
                    return
                if job.status != "running":
                    self._update(job_id, status="running", detail="正在启动任务…", progress=0)
            hooks = TaskHooks(
                progress=lambda detail, percent: self._progress(job_id, detail, percent),
                warning=lambda component, message: self._warning(
                    job_id, component, message
                ),
                is_cancelled=cancel_event.is_set,
                checkpoint_data=((lambda key, value: self._checkpoint_data(job_id, key, value))
                                 if records_checkpoints else None),
                commit=commit,
                model_progress=lambda key, value: self._model_progress(job_id, key, value),
            )
            with bind_task_hooks(hooks):
                result = function()
            with self.lock:
                if cancel_event.is_set() and not committed:
                    raise TaskCancelled()
                failure = self._failure(self.jobs[job_id])
                self._update(
                    job_id,
                    status=(
                        "failed" if failure else "succeeded_with_warnings"
                        if self.jobs[job_id].warnings
                        else "succeeded"
                    ),
                    detail=(
                        f"任务失败：{failure}" if failure else
                        f"任务已完成，但有 {len(self.jobs[job_id].warnings)} 个组件异常"
                        if self.jobs[job_id].warnings
                        else "任务已完成"
                    ),
                    progress=None if failure else 100,
                    result_url=result_artifact_url(result, self.output_root) if result is not None else None,
                )
        except TaskCancelled:
            self._update(
                job_id, status="interrupted" if self.closed else "cancelled",
                detail="应用关闭，任务已在安全检查点停止；可在重启后继续" if self.closed else "任务已取消", progress=None,
                result_url=None,
            )
        except Exception as exc:
            if cancel_event.is_set():
                self._update(
                    job_id, status="interrupted" if self.closed else "cancelled",
                    detail="应用关闭，任务已停止；可在重启后继续" if self.closed else "任务已取消", progress=None,
                    result_url=None,
                )
            else:
                self._update(
                    job_id, status="failed", detail=f"{type(exc).__name__}: {exc}",
                    progress=None,
                )
        finally:
            with self.lock:
                self.active_count = max(0, self.active_count - 1)
                self.limited.discard(job_id)
                self._release_report_work(self._report_work(job_id))
                self._dispatch_locked()
                if self.closed and self.active_count == 0:
                    self.store.close()
            # A finished task freed its papers, prompts and answers; do not keep that peak.
            return_free_memory()

    def _model_progress(self, job_id: str, key: str, value: dict | None) -> None:
        # Parallel requests share one card. Never write a job file per streamed delta.
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None or job.status != "running":
                return
            requests = job.model_requests.copy()
            if value is None:
                requests.pop(key, None)
            else:
                requests[key] = value
            job.model_requests = requests

    def _progress(self, job_id: str, detail: str, percent: int | None) -> None:
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None or job.status != "running":
                return
            if job.kind == "report" and (detail != job.detail or not job.step_started_at):
                job.step_started_at = datetime.now().astimezone().isoformat(timespec="milliseconds")
            job.detail = detail
            if percent is None:
                job.progress = None
            else:
                bounded = max(0, min(100, int(percent)))
                job.progress = max(job.progress or 0, bounded)
            job.updated_at = datetime.now().isoformat(timespec="seconds")
            self._save(job)

    def _warning(self, job_id: str, component: str, message: str) -> None:
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None or job.status != "running":
                return
            warning = {
                "component": " ".join(str(component).split())[:80] or "未知组件",
                "message": " ".join(str(message).split())[:600] or "组件不可用",
                "created_at": datetime.now().isoformat(timespec="seconds"),
            }
            if not any(
                item["component"] == warning["component"]
                and item["message"] == warning["message"]
                for item in job.warnings
            ):
                job.warnings.append(warning)
                job.updated_at = warning["created_at"]
                self._save(job)

    def _update(self, job_id: str, **values: object) -> None:
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                return
            for key, value in values.items():
                setattr(job, key, value)
            if job.status != "running":
                job.model_requests = {}
            job.updated_at = datetime.now().isoformat(timespec="seconds")
            self._save(job)

    def get(self, job_id: str) -> BackgroundJob | None:
        with self.lock:
            job = self.jobs.get(job_id)
            return copy.deepcopy(job) if job is not None else None

    def clear_finished(self) -> int:
        """Forget finished queue entries while preserving active work and result files."""
        with self.lock:
            deleted = 0
            for job_id, job in list(self.jobs.items()):
                if job.status not in FINISHED_STATUSES:
                    continue
                self._forget(job_id)
                deleted += 1
            return deleted

    def delete_finished(self, job_id: str, profile_id: str) -> None:
        """Delete one owned, terminal queue record without deleting its result."""
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None or job.profile_id != profile_id:
                raise KeyError(job_id)
            if job.status not in FINISHED_STATUSES:
                raise ValueError('任务仍在运行，请先取消任务，结束后再删除记录')
            self._forget(job_id)

    def _forget(self, job_id: str) -> None:
        work = self._report_work(job_id)
        self.store.delete(job_id)
        del self.jobs[job_id]
        self.identities.pop(job_id, None)
        self.requests.pop(job_id, None)
        self.checkpoints.pop(job_id, None)
        self.cancel_events.pop(job_id, None)
        # A retry shares its parent's folder and is created before the parent is forgotten.
        self._release_report_work(work)

    def cancel(self, job_id: str) -> BackgroundJob | None:
        """Cancel queued work immediately or request cancellation at a safe boundary."""
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                return None
            if job.status == "queued":
                self.pending = [item for item in self.pending if item[0] != job_id]
                self.cancel_events[job_id].set()
                self._update(
                    job_id, status="cancelled", detail="任务已取消", progress=None,
                    result_url=None,
                )
            elif job.status == "running":
                self.cancel_events[job_id].set()
                self._update(
                    job_id, status="cancelling",
                    detail="正在取消；当前步骤结束后将停止…", progress=None,
                )
            return copy.deepcopy(job)

    def find_identity(self, identity: str) -> BackgroundJob | None:
        """Find any attempt, including completed/interrupted ones, for dispatch repair."""
        with self.lock:
            return next((copy.deepcopy(job) for job_id, job in self.jobs.items()
                         if self.identities.get(job_id) == identity), None)

    def active_for(self, kind: str, profile_id: str) -> bool:
        with self.lock:
            return any(job.kind == kind and job.profile_id == profile_id
                       and job.status in {"queued", "running", "cancelling"} for job in self.jobs.values())

    @contextmanager
    def idle_profile(self, profile_id: str):
        """Keep submissions out while an idle profile is removed."""
        with self.lock:
            if any(job.profile_id == profile_id and job.status in {"queued", "running", "cancelling"}
                   for job in self.jobs.values()):
                raise ValueError("该方向还有排队或运行中的任务，请等待任务结束或取消后再删除")
            yield

    def active_report_for(self, arxiv_id: str) -> bool:
        with self.lock:
            return any(
                job.kind == "report" and job.status in {"queued", "running", "cancelling"}
                and base_id(str(((self.requests.get(job.id) or {}).get("parameters") or {}).get("arxiv_id") or "")) == arxiv_id
                for job in self.jobs.values()
            )

    def forget_result_urls(self, urls: set[str]) -> None:
        """Remove task links to artifacts that were explicitly deleted."""
        with self.lock:
            for job in self.jobs.values():
                if job.result_url in urls:
                    job.result_url = None
                    self._save(job)

    def recent(self, limit: int | None = 8, *, kind: str | None = None,
               profile_id: str | None = None) -> list[BackgroundJob]:
        with self.lock:
            # Reading turns expose their progress and history in the conversation.
            ordered = [job for job in reversed(list(self.jobs.values())) if job.kind != "reading"
                       and (kind is None or job.kind == kind)
                       and (profile_id is None or job.profile_id == profile_id)]
            return [copy.deepcopy(job) for index, job in enumerate(ordered) if limit is None or index < limit
                    or job.status in {"queued", "running", "cancelling", "interrupted"} and not job.retry_job_id]

    def history(self, page: int, size: int = 25) -> dict:
        with self.lock:
            ordered = [job for job in reversed(list(self.jobs.values())) if job.kind != "reading"]
            pages = max(1, (len(ordered) + size - 1) // size)
            page = max(1, min(page, pages))
            selected = ordered[(page - 1) * size:page * size]
            if page == 1:
                shown = {job.id for job in selected}
                selected.extend(job for job in ordered if job.id not in shown and not job.retry_job_id
                                and (job.status in {"queued", "running", "cancelling", "interrupted"}
                                     or job.recoverable and _continuable(job)))
            return {"items": [asdict(job) for job in selected], "page": page, "pages": pages}

    def report_retry_preview(self, job_id: str, config: AppConfig) -> dict:
        with self.lock:
            job = self.jobs[job_id]
            if job.profile_id != config.profile_id:
                raise ValueError("请切换到该任务原来的研究方向后再恢复")
            request = self.requests.get(job_id)
            if not request or not full_report(request):
                return {}
            return report_retry_plan(request, config.llm)

    def retry(self, job_id: str, profile_id: str, *, llm=None, preview_token: str = "") -> BackgroundJob:
        with self.lock:
            previous = self.jobs.get(job_id)
            # Keep repeated recovery requests idempotent after removing the parent.
            child = next((job for job in self.jobs.values() if job.retry_of == job_id), None)
            if child:
                if child.profile_id != profile_id:
                    raise ValueError("请切换到该任务原来的研究方向后再恢复")
                if previous and previous.status in FINISHED_STATUSES:
                    self._forget(job_id)
                return child
            if previous is None:
                raise KeyError(job_id)
            if previous.profile_id != profile_id:
                raise ValueError("请切换到该任务原来的研究方向后再恢复")
            # Retried attempts form a chain; repeated POSTs never repeat a success.
            child = self.jobs.get(previous.retry_job_id) or next((job for job in self.jobs.values() if job.retry_of == job_id), None)
            if child:
                return child
            # A resumable abstract fallback continues from its saved analysis.
            if (not previous.recoverable or not _continuable(previous)
                    or previous.status == "succeeded_with_warnings" and not self.checkpoints[job_id].get("report_work")):
                raise ValueError("该任务当前不可重新执行")
            request = recovery_request(self.requests[job_id])
            operation = OPERATIONS[previous.kind]
            if llm is not None and uses_model(request) and (
                    operation.rebind_on_retry or not recorded_connection_opens(request)):
                # Reports move to the current connection (a full report previews it first);
                # other tasks keep the submitted connection while it still opens.
                if full_report(request):
                    plan = report_retry_plan(request, llm)
                    if not preview_token and plan["requires_preview"]:
                        raise ValueError("请先查看本次使用的模型连接和需要重新生成的步骤。")
                    if preview_token and preview_token != plan["token"]:
                        raise ValueError("模型连接或输出上限已变化，请刷新任务后继续。")
                current, connection = capture_route(llm, Path(request["project_root"]))
                request["config"]["llm"].update({name: getattr(current, name) for name in llm_settings("route")})
                request.pop("report_connection", None)
                request.update(connection)
            checkpoint = copy.deepcopy(self.checkpoints[job_id])
            runner = recovery_runner(request, self.output_root, checkpoint)
            job = self.submit(previous.kind, previous.submitted_detail or previous.label, runner,
                              # Resolved checkpoints/cutoffs may differ from a new
                              # active request with the original submission hash.
                              identity=f"recovery:{job_id}", profile_id=profile_id, request=request,
                              retry_of=job_id, checkpoint=checkpoint)
            if operation.after_retry is not None:
                operation.after_retry(self.output_root, request, job.id)
            self._forget(job_id)
            return job

    @property
    def busy(self) -> bool:
        """Whether any task is queued or running."""
        with self.lock:
            return bool(self.active_count or self.pending)

    def wait_until_idle(self, poll_seconds: float = .1) -> None:
        while self.busy:
            threading.Event().wait(poll_seconds)

    @contextmanager
    def exclusive(self):
        """Hold off submissions and task updates, e.g. while reports are deleted."""
        with self.lock:
            yield

    def wait_for_workers(self) -> None:
        """After close(), wait until running tasks have stopped at a safe point."""
        self.executor.shutdown(wait=True)

    def close(self) -> None:
        """Release executor threads when the FastAPI application shuts down."""
        with self.lock:
            self.closed = True
            for job_id, job in self.jobs.items():
                if job.status in {"queued", "running", "cancelling"}:
                    self.cancel_events[job_id].set()
                    self._update(job_id, status="cancelling",
                                 detail="应用关闭，等待当前步骤到达安全检查点…", progress=None)
            for job_id, _ in self.pending:
                self._update(job_id, status="interrupted" if self.requests[job_id] else "failed",
                             detail="应用关闭，任务尚未开始；可在重启后重新执行")
            self.pending.clear()
            if self.active_count == 0:
                self.store.close()
        self.executor.shutdown(wait=False, cancel_futures=False)
