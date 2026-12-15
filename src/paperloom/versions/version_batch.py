"""Durable version batches, with immutable targets and per-paper report updates."""
from __future__ import annotations

import copy
import re
import uuid
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock

from ..config import AppConfig, config_from_snapshot, task_settings
from ..runtime.model_access.model_budget import model_request_budget
from ..runtime.model_access.model_route import pin_route
from ..papers.reading_state import _locked
from ..runtime.task_result import render_task_result
from ..runtime.jobs.task_runtime import (
    TaskCancelled,
    task_checkpoint,
    task_progress,
    task_subtask,
    task_warning,
)
from ..utils import read_json, write_json
from .version_scope import active_steps, automatic_options, update_options
from .version_sync import BASE_ARXIV_ID_RE, PaperVersionSync, STATUS_LABELS, STEP_LABELS


BATCH_LABELS = {**STATUS_LABELS, "preview": "待执行", "pending": "待处理"}
MAX_BATCH_SIZE = 200


def update_candidates(items: list[dict]) -> list[dict]:
    """No network on page reads; unknown remote revisions require a check first."""
    return [item for item in items if any(update_options(item).values())]


class VersionSyncBatch:
    def __init__(self, config: AppConfig, project_root: Path):
        self.config = copy.deepcopy(config)
        self.project_root = project_root.resolve()
        output = Path(config.output_dir)
        self.output_root = (output if output.is_absolute() else self.project_root / output).resolve()
        self.root = self.output_root / "version-batches" / (config.profile_id or "default")

    def _path(self, batch_id: str) -> Path:
        if not re.fullmatch(r"[a-f0-9]{32}", batch_id):
            raise ValueError("无效的批次编号")
        return self.root / batch_id / "batch.json"

    def read(self, batch_id: str) -> dict:
        state = read_json(self._path(batch_id), None)
        if not state or state.get("profile_id") != self.config.profile_id:
            raise ValueError("当前方向不存在该批次")
        return state

    def preview(self, selected: list[str], candidates: list[dict], *, report=False, origin="manual") -> dict:
        """Plan an update of outdated reports; automatic runs only add targets the policy allows."""
        selected = list(dict.fromkeys(selected))
        if not selected or len(selected) > MAX_BATCH_SIZE:
            raise ValueError(f"请选择 1–{MAX_BATCH_SIZE} 篇论文")
        available = {item["arxiv_id"]: item for item in update_candidates(candidates)}
        if any(not BASE_ARXIV_ID_RE.fullmatch(aid) or aid not in available for aid in selected):
            raise ValueError("所选论文不在当前更新清单中，请刷新页面或先检查新版本")
        per_item = {}
        for aid in selected:
            options = update_options(available[aid])
            if origin == "automatic":
                options = automatic_options(options, report=report,
                                            attempted_targets=available[aid].get("attempted_targets", ()))
            if not any(options.values()):
                raise ValueError("所选论文没有可更新的材料")
            per_item[aid] = options
        now = self._now()
        # The plan runs later on its frozen configuration: keep the preset it was planned with.
        frozen = task_settings(self.config)
        frozen["llm"] = asdict(pin_route(self.config.llm, self.project_root))
        state = {"version": 1, "id": uuid.uuid4().hex, "profile_id": self.config.profile_id,
                 "profile_name": self.config.profile_name, "created_at": now, "updated_at": now,
                 "status": "preview", "origin": origin,
                 "options": {"report": any(value["report"] for value in per_item.values())},
                 "config": frozen, "items": []}
        for aid in selected:
            item = available[aid]
            state["items"].append({"arxiv_id": aid, "title": item.get("title") or aid,
                                   "local_version": item.get("local_version"), "saved_version": item.get("saved_version"),
                                   "target_version": int(item["latest_version"]), "checked_at": item.get("checked_at") or "",
                                   "status": "pending", "steps": {}, "options": per_item[aid],
                                   "report_version": item.get("report_version")})
        self._save(state)
        return state

    def recent(self, limit=20) -> list[dict]:
        result = []
        for path in self.root.glob("*/batch.json"):
            try:
                state = self.read(path.parent.name)
                result.append(state)
            except (ValueError, OSError):
                continue
        ordered = sorted(result, key=lambda state: state["created_at"], reverse=True)
        latest_automatic = next((state["id"] for state in ordered if state.get("origin") == "automatic"), None)
        return [state for index, state in enumerate(ordered)
                if limit is None or index < limit or state["status"] not in {"succeeded", "preview"}
                or state["id"] == latest_automatic
                or state.get("origin") == "automatic" and state["status"] == "preview"]

    @staticmethod
    def summary(state: dict) -> dict:
        items = state["items"]
        succeeded = sum(item["status"] == "succeeded" for item in items)
        return {"total": len(items), "succeeded": succeeded,
                "failed": sum(item["status"] in {"failed", "partial", "interrupted"} for item in items),
                "remaining": len(items) - succeeded,
                "downloads": len(items),
                "missing_pdf": sum(int(item.get("local_version") or 0) < item["target_version"] for item in items),
                "reports": sum(bool(item.get("options", state["options"]).get("report")) for item in items)}

    def _snapshot_config(self, state: dict) -> AppConfig:
        config = config_from_snapshot(state["config"])
        if config.profile_id != self.config.profile_id:
            raise ValueError("批次研究方向不匹配")
        # Paths remain within the output root even if the config file changes later.
        config.output_dir = str(self.output_root)
        return config

    def run(self, batch_id: str, *, clients=None) -> Path:
        path = self._path(batch_id)
        with _locked(path.with_suffix(".lock")):
            state = self.read(batch_id)
            if state["status"] == "succeeded":
                return self._render(state)
            state["status"] = "running"
            self._save(state)
            self._render(state)
            current = None
            try:
                config = self._snapshot_config(state)
                limit = config.version_sync.max_model_calls if state.get("origin") == "automatic" else None
                if limit is not None:
                    config.version_sync.validate()
                state["model_requests_this_run"] = 0
                request_state_lock = RLock()

                def record_request(used):
                    with request_state_lock:
                        state["model_requests_this_run"] = used
                        state["model_requests_total"] = state.get("model_requests_total", 0) + 1
                        self._save(state)

                with model_request_budget(limit, record_request), PaperVersionSync(config, self.project_root, clients=clients) as sync:
                    total = len(state["items"])
                    for index, item in enumerate(state["items"]):
                        current = item
                        if item["status"] == "succeeded":
                            continue
                        task_checkpoint()
                        item.update(status="running", error="", current_stage="准备同步")
                        self._save(state)

                        def progress(detail, percent):
                            with request_state_lock:
                                item.update(current_stage=detail, progress=percent)
                                self._save(state)

                        label = f"{index + 1}/{total} · {item['arxiv_id']} v{item['target_version']}"
                        try:
                            with task_subtask(label, index * 100 / total, (index + 1) * 100 / total, progress):
                                options = item.get("options", state["options"])
                                result = sync.sync(item["arxiv_id"], target_version=item["target_version"],
                                                   exact_options=True, report=bool(options.get("report")))
                            active = active_steps(item.get("options", state["options"]))
                            item.update(status=sync.operation["status"], result=result.relative_to(self.output_root).as_posix(),
                                        steps={name: copy.deepcopy(step) for name, step in sync.operation["steps"].items() if name in active},
                                        progress=100, current_stage="本篇处理结束")
                        except Exception as exc:
                            item.update(status="failed", error=f"{type(exc).__name__}: {exc}", current_stage="同步失败")
                            self._save(state)
                            task_warning(label, item["error"])
                        self._save(state)
                        self._render(state)
                        task_progress(f"已处理 {index + 1}/{total} 篇", round((index + 1) * 100 / total))
                state["status"] = "succeeded" if all(item["status"] == "succeeded" for item in state["items"]) else "partial"
            except TaskCancelled:
                if current and current["status"] == "running":
                    current.update(status="interrupted", current_stage="已中断，可继续")
                state["status"] = "interrupted"
                self._save(state)
                self._render(state)
                raise
            self._save(state)
            return self._render(state)

    @staticmethod
    def _now():
        return datetime.now(timezone.utc).isoformat()

    def _save(self, state):
        state["updated_at"] = self._now()
        write_json(self._path(state["id"]), state)

    def _render(self, state):
        summary = self.summary(state)
        lines = [f"# {state['profile_name']} · 批量版本同步", "",
                 f"{BATCH_LABELS[state['status']]} · 已完成 {summary['succeeded']}/{summary['total']} 篇", "",
                 "返回应用的追踪页可继续未完成论文；重试沿用原目标版本和所选步骤。", ""]
        for item in state["items"]:
            lines += [f"## {item['title']} · v{item['target_version']}", "",
                      f"arXiv:{item['arxiv_id']} · {BATCH_LABELS[item['status']]}", ""]
            if item.get("error"):
                lines += [item["error"], ""]
            for name, step in item["steps"].items():
                if name not in STEP_LABELS:  # Retired export steps in older batches.
                    continue
                lines.append(f"- {STEP_LABELS[name]}：{BATCH_LABELS.get(step['status'], step['status'])}" +
                             (f" — {step['error']}" if step.get("error") else ""))
            if item.get("result"):
                lines += ["", f"[查看论文同步记录](../../../{item['result']})", ""]
        destination = self._path(state["id"]).with_name("index.html")
        render_task_result("\n".join(lines), destination, "批量版本同步", 'batch')
        return destination
