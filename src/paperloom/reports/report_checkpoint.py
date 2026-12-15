"""Private, disposable checkpoints shared only by an explicit report retry chain."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict
import hashlib
import json
import logging
from pathlib import Path
import re
import shutil
import uuid
from datetime import datetime, timezone
from threading import Lock

from ..config import LLMConfig, runtime_pdf
from ..papers.models import FigureCandidate, ParsedPaper
from ..runtime.jobs.task_runtime import task_checkpoint, task_checkpoint_data, task_warning, task_progress
from ..runtime.model_access.llm import (
    AttemptCallback,
    ModelGateway,
    ModelRequest,
    ModelResponse,
    ModelRole,
    observe_model_attempts,
)
from ..utils import read_json, write_json

_PARSED_VERSION = 9
# 4: an arXiv HTML thumbnail gives way to the sharper PDF crop of the same figure.
_SELECTION_VERSION = 4
TABLE_ORGANIZATION_STAGE = "table-organization-v2"
REWRITE_STAGE = "report-rewrite"


class CheckpointWriteError(RuntimeError):
    """Do not hide a failed checkpoint write behind an abstract-only fallback."""


def report_work_root(output_root) -> Path:
    return Path(output_root).resolve() / ".jobs" / "report-work"


def discard_report_work(output_root, in_use: set[str], *, only: set[str] | None = None) -> None:
    """Delete disposable report work folders that no retained task can resume.

    Without ``only`` every unused folder goes; callers do that only while no task runs.
    """
    root = report_work_root(output_root)
    if not root.is_dir():
        return
    for folder in root.iterdir():
        name = folder.name
        if (name in in_use or (only is not None and name not in only)
                or not re.fullmatch(r"[a-f0-9]{32}", name) or not folder.is_dir()):
            continue
        shutil.rmtree(folder, ignore_errors=True)


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def file_digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


_CURRENT: ContextVar[ReportCheckpoint | None] = ContextVar("report_checkpoint", default=None)


def report_text_stage(key: str) -> bool:
    return key in {"report", REWRITE_STAGE, TABLE_ORGANIZATION_STAGE} or key.startswith("chunk-")



def current_report_checkpoint():
    return _CURRENT.get()


@contextmanager
def bind_report_checkpoint(checkpoint):
    token = _CURRENT.set(checkpoint)
    observer = checkpoint.record_request if checkpoint is not None else None
    try:
        with observe_model_attempts(observer):
            yield
    finally:
        _CURRENT.reset(token)


class ReportCheckpoint:
    def __init__(self, output_root, config, paper, resume=None, *, revision=False):
        base = report_work_root(output_root)
        identity = fingerprint({"version": 1, "profile": config.profile_id,
                                "paper": paper.to_dict()})
        self.root = None
        if resume:
            try:
                identifier = resume["id"]
                if not re.fullmatch(r"[a-f0-9]{32}", identifier):
                    raise ValueError("invalid checkpoint ID")
                candidate = base / identifier
                candidate.resolve().relative_to(base.resolve())
                if read_json(candidate / "identity.json") != {"identity": identity}:
                    raise ValueError("identity changed")
                self.root = candidate
            except (OSError, ValueError, TypeError, KeyError):
                task_warning("报告恢复", "原中间结果缺失、损坏或论文信息不兼容，已开始新的全文处理；旧文件保留。")
        if self.root is None:
            self.root = base / uuid.uuid4().hex
            self.root.mkdir(parents=True, exist_ok=True)
            self._write(self.root / "identity.json", {"identity": identity})
        self.pdf_config = asdict(runtime_pdf(config.pdf))
        self.source = ""
        self.model_identity = None
        self._request_lock = Lock()
        self.state = {"parsed": False, "chunks_done": 0, "chunks_total": 0,
                      "report_ready": False, "resumable": True}
        task_checkpoint_data("report_work", {"id": self.root.name})
        if not revision:
            self.publish()

    @staticmethod
    def _write(path, value):
        try:
            write_json(path, value)
        except OSError as exc:
            raise CheckpointWriteError("无法保存报告中间结果，请检查磁盘空间及目录权限") from exc

    def publish(self, **values):
        self.state.update(values)
        try:
            task_checkpoint_data("report_progress", self.state)
        except OSError as exc:
            raise CheckpointWriteError("无法保存报告恢复进度，请检查磁盘空间及目录权限") from exc

    def _file(self, name):
        # Checkpoint paths remain portable across moves and cannot escape storage.
        path = self.root / name
        path.resolve().relative_to(self.root.resolve())
        return path

    def restore_parsed(self, target, local_pdf=None):
        path = self.root / "parsed.json"
        if not path.exists():
            return None
        try:
            data = read_json(path)
            # Settings retired since the snapshot (e.g. figure_dpi) never changed a parse.
            saved = {key: value for key, value in data["config"].items() if key in self.pdf_config}
            if saved != self.pdf_config or data["version"] != _PARSED_VERSION:
                raise ValueError("parser settings changed")
            for name, digest in data["files"].items():
                if file_digest(self._file(name)) != digest:
                    raise ValueError("source changed")
            if local_pdf and file_digest(local_pdf) != data["files"]["paper.pdf"]:
                raise ValueError("local PDF changed")
            raw = data["parsed"]
            if not isinstance(raw["text"], str) or not raw["text"].strip():
                raise ValueError("invalid parsed text")
            if fingerprint(raw) != data["parsed_hash"]:
                raise ValueError("parsed text changed")
            figures = [FigureCandidate(path=target / item["path"], **{k: v for k, v in item.items() if k != "path"})
                       for item in raw["figures"]]
            for item in raw["figures"]:
                if item.get("image_available", True) and item["path"] not in data["files"]:
                    raise ValueError("unverified figure")
            parsed = ParsedPaper(text=raw["text"], page_texts=raw["page_texts"],
                                 parser=raw["parser"], total_pages=raw["total_pages"], figures=figures)
            for name in data["files"]:
                destination = target / name
                destination.resolve().relative_to(target.resolve())
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(self._file(name), destination)
            # Keep the snapshot's own settings so model work recorded against it stays valid.
            self.source = fingerprint([data["config"], data["files"]["paper.pdf"], data["parsed_hash"]])
            self.publish(parsed=True)
            return parsed
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            task_warning("报告恢复", "PDF、解析设置或中间文件已变化/损坏，将重新下载或解析并校验分片；旧报告保留。")
            return None

    def save_parsed(self, parsed, pdf_path):
        try:
            self._save_parsed(parsed, pdf_path)
        except OSError as exc:
            raise CheckpointWriteError("无法保存 PDF 解析中间结果，请检查磁盘空间及目录权限") from exc

    def _save_parsed(self, parsed, pdf_path):
        raw = asdict(parsed)
        files = {"paper.pdf": file_digest(pdf_path)}
        shutil.copy2(pdf_path, self.root / "paper.pdf")
        for index, figure in enumerate(parsed.figures):
            name = f"figures/{index}{figure.path.suffix}"
            destination = self.root / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            if figure.image_available:
                shutil.copy2(figure.path, destination)
                files[name] = file_digest(destination)
            raw["figures"][index]["path"] = name
        self._write(self.root / "parsed.json", {"version": _PARSED_VERSION, "config": self.pdf_config,
                    "files": files, "parsed": raw, "parsed_hash": fingerprint(raw)})
        self.source = fingerprint([self.pdf_config, files["paper.pdf"], fingerprint(raw)])
        self.publish(parsed=True)

    def save_selection(self, figures):
        items = []
        try:
            for i, figure in enumerate(figures):
                name = f"selection/{i}{figure.path.suffix}"
                item = dict(asdict(figure), path=name)
                target = self._file(name)
                if figure.image_available:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(figure.path, target)
                    item["sha256"] = file_digest(target)
                items.append(item)
            self._write(self.root / "selection.json", {"source": self.source, "version": _SELECTION_VERSION,
                        "figures": items, "digest": fingerprint(items)})
        except OSError as exc:
            raise CheckpointWriteError("无法保存报告选图中间结果") from exc

    def restore_selection(self, target):
        try:
            data = read_json(self.root / "selection.json", {})
            if not data:
                return None
            items = data["figures"]
            if data["version"] != _SELECTION_VERSION or data["source"] != self.source or data["digest"] != fingerprint(items):
                return None
            figures = []
            for item in items:
                values = dict(item)
                name = values.pop("path")
                path = self._file(name)
                destination = target / name
                destination.resolve().relative_to(target.resolve())
                if values["image_available"]:
                    if file_digest(path) != values.pop("sha256"):
                        return None
                figures.append(FigureCandidate(path=destination, **values))
        except (ValueError, KeyError, OSError, TypeError, AttributeError):
            return None
        for item, figure in zip(items, figures):
            if figure.image_available:
                figure.path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(self._file(item["path"]), figure.path)
        return figures

    def configure_model(self, config, llm):
        # Hash the effective endpoint; never store its credentials or runtime key.
        model_config = asdict(config)
        # Request waiting policy does not change already completed model inputs.
        # Omitting the new field also preserves identities from older versions.
        model_config.pop("request_timeout_seconds", None)
        model_config.pop("short_request_timeout_seconds", None)
        model_config.pop("analysis_workers", None)
        model_config.pop("scoring_workers", None)
        model_config.pop("report_output_limit", None)
        # Shard boundaries and reduced writing inputs already affect each
        # request's own signature. Do not invalidate independent figure reads.
        model_config.pop("shard_mode", None)
        model_config.pop("context_window_tokens", None)
        model_config.pop("figure_model_preset_id", None)
        # Only direction overviews read this budget.
        overview = {"overview_text_chars": model_config.pop("overview_text_chars", None)}
        base_url = str(getattr(getattr(llm, "client", None), "base_url", ""))
        # The model and its address identify the connection, not the variables holding
        # them: a task pinned to a preset reads the preset's own variables.
        names = {key: model_config.pop(key) for key in ("api_key_env", "base_url_env")}
        identity = fingerprint([model_config, base_url, self.source])
        try:
            previous = read_json(self.root / "model.json", {})
        except (OSError, ValueError):
            previous = {"invalid": True}
        # Older versions hashed the overview budget, and before that the variable names too
        # (usually the defaults); a report interrupted under them keeps its completed model work.
        default = LLMConfig()
        legacy = {fingerprint([{**model_config, **overview, **variables}, base_url, self.source]) for variables in
                  ({}, names, {"api_key_env": default.api_key_env, "base_url_env": default.base_url_env})}
        if isinstance(previous, dict) and previous.get("identity") in legacy:
            identity = previous["identity"]
        elif previous and previous != {"identity": identity}:
            task_warning("报告恢复", "模型、服务地址、分片设置或源材料已变化，旧模型分析不再复用。")
        self.model_identity = identity
        self._write(self.root / "model.json", {"identity": identity})

    def signature(self, inputs):
        return fingerprint([self.model_identity, inputs])

    def get(self, key, inputs, *, require_stop: bool | None = None):
        task_checkpoint()
        needs_stop = report_text_stage(key) if require_stop is None else require_stop
        try:
            data = read_json(self.root / f"{key}.json", {})
            if not data:
                return None
            if not isinstance(data, dict):
                raise ValueError("invalid checkpoint record")
            if needs_stop and data.get("finish_reason") != "stop":
                return None
            if data["signature"] != self.signature(inputs):
                task_progress("部分模型输入或提示词已变化，对应步骤将重新生成。")
                return None
            if (not isinstance(data["text"], str) or not data["text"].strip()
                    or fingerprint(data["text"]) != data["hash"]):
                raise ValueError("invalid result")
            return data["text"]
        except (OSError, ValueError, TypeError, KeyError):
            task_warning("报告恢复", "部分中间分析无法校验，对应步骤将重新生成。")
            return None

    def put(self, key, inputs, text, *, finish_reason: str | None = None):
        if not isinstance(text, str) or not text.strip():
            raise ValueError("模型返回空内容，未保存为已完成步骤")
        # Preserve a completed response even if cancellation arrived in flight.
        record = {"signature": self.signature(inputs), "text": text, "hash": fingerprint(text)}
        if finish_reason is not None:
            record["finish_reason"] = finish_reason
        elif report_text_stage(key):
            record["finish_reason"] = "stop"
        self._write(self.root / f"{key}.json", record)

    def record_request(self, event):
        # Diagnostics must not discard a completed model response or mask errors.
        try:
            stage = event.get("stage") or "model"
            with self._request_lock, (self.root / "model-requests.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({**event, "stage": stage,
                    "recorded_at": datetime.now(timezone.utc).isoformat()}) + "\n")
        except OSError:
            logging.getLogger(__name__).warning("Could not save model request timing")


class CachedModelGateway:
    """Adapter adding verified checkpoint caching and request diagnostics at the ModelGateway seam."""

    def __init__(self, inner: ModelGateway, checkpoint: ReportCheckpoint) -> None:
        self._inner = inner
        self._checkpoint = checkpoint

    @property
    def enabled(self) -> bool:
        return self._inner.enabled

    def endpoint_identity(self, role: ModelRole = "general") -> str:
        return self._inner.endpoint_identity(role)

    def _cache_inputs(self, request: ModelRequest) -> list[object]:
        inputs: list[object] = [
            request.role,
            self._inner.endpoint_identity(request.role),
            request.system,
            request.user,
        ]
        if request.temperature is not None:
            inputs.append(f"temperature={request.temperature}")
        if request.json_mode:
            inputs.append("json_mode=1")
        if request.cache_salt:
            inputs.append(list(request.cache_salt))
        elif request.image_path is not None and request.image_path.is_file():
            inputs.append(file_digest(request.image_path))
        return inputs

    def _lookup_cached(self, request: ModelRequest, inputs: list[object]) -> str | None:
        cached = self._checkpoint.get(request.cache_key, inputs, require_stop=request.requires_stop)
        if cached is not None and (request.accept is None or request.accept(cached)):
            return cached
        return None

    def cached_text(self, request: ModelRequest) -> str | None:
        if not request.cache_key:
            return None
        return self._lookup_cached(request, self._cache_inputs(request))

    def complete(
        self,
        request: ModelRequest,
        *,
        on_attempt: AttemptCallback | None = None,
    ) -> ModelResponse:
        inputs = self._cache_inputs(request) if request.cache_key else None
        if request.cache_key and inputs is not None:
            cached = self._lookup_cached(request, inputs)
            if cached is not None:
                return ModelResponse(text=cached, finish_reason="stop", from_cache=True)

        def record_and_forward(event: dict) -> None:
            self._checkpoint.record_request(event)
            if on_attempt is not None:
                on_attempt(event)

        task_checkpoint()
        response = self._inner.complete(request, on_attempt=record_and_forward)
        if (
            request.cache_key
            and inputs is not None
            and (not request.requires_stop or response.finish_reason == "stop")
            and (request.accept is None or request.accept(response.text))
        ):
            self._checkpoint.put(
                request.cache_key,
                inputs,
                response.text,
                finish_reason=response.finish_reason,
            )
        return response
