"""Saved task requests and the operations that run them; never deserialize executable code.

Each recoverable task kind is one ``Operation``: how it runs from a saved request, which
checkpoints it keeps, how a retry rewrites the request, what a retry note says and which
warning fails it. The job queue knows none of this.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit, urlunsplit

from ...config import AppConfig, config_from_snapshot, task_settings
from ..model_access.model_connection import bind_connection, connection_address, connection_ids, figure_address
from ..model_access.model_presets import resolve_figure_endpoint
from ..model_access.model_route import capture_route, route_ids

REPORT_REVISION_STAGES = frozenset({"render", "metadata", "figure", "publish", "rewrite"})
_RERUN_NOTE = "按保存的配置重新执行，可能再次调用模型。"
_OTHER_NOTE = "此类任务请从原功能入口继续；已有任务记录和结果仍保留。"


@dataclass(frozen=True)
class Operation:
    """One recoverable task kind."""

    # (config, project root, queue output root, parameters, checkpoint) -> result path
    run: Callable[[AppConfig, Path, Path, dict, dict], Path | None]
    note: Callable[[dict], str]
    # Checkpoint data the queue keeps for a retry, by key.
    checkpoint_keys: frozenset[str] = frozenset()
    # Parameters a retry changes, e.g. never repeating an email.
    retry_parameters: dict = field(default_factory=dict)
    # A warning from this component means the task failed even though it returned.
    failure_component: str = ""
    # Model clients must still use the connection the task was submitted with.
    recorded_connection: bool = True
    # The figure connection is verified too (report figure readings may use another model).
    figure_connection: bool = False
    # A retry moves to the current connection instead of keeping the recorded one.
    rebind_on_retry: bool = False
    # Stages that open no model client.
    model_free_stages: frozenset[str] = frozenset()
    # Retired stages: their records stay readable but cannot run again.
    retired_stages: frozenset[str] = frozenset()
    # Called with (output root, request, retry job ID) once a retry is queued.
    after_retry: Callable[[Path, dict, str], None] | None = None

    def recoverable(self, request: dict) -> bool:
        return request["parameters"].get("stage") not in self.retired_stages

    def uses_model(self, request: dict) -> bool:
        return request["parameters"].get("stage", "full") not in self.model_free_stages


def _run_report(config, root, output_root, params, checkpoint):
    from ...papers.models import Paper
    from ...reports.report_builder import PaperReportBuilder
    snapshot = checkpoint.get("paper") or params.get("snapshot")
    with PaperReportBuilder(config, root) as service:
        if params.get("stage", "full") != "full":
            from ...reports.report_revision import revise_report
            return revise_report(output_root, config, service.clients, params["arxiv_id"],
                                 params["report_id"], params["stage"], params["revision_id"],
                                 params["revision_date"], params.get("figure", 0),
                                 resume=checkpoint.get("report_work"))
        options = {"snapshot": Paper.from_dict(snapshot) if snapshot else None}
        if checkpoint.get("report_work"):
            options["resume"] = checkpoint["report_work"]
        return service.build_arxiv_id(params["arxiv_id"], **options)


def _report_note(params):
    stage = params.get("stage")
    if stage == "review":
        return "此修订功能已下线，已有报告仍可查看。"
    if stage == "figure":
        return "按原图号重试局部更新，重新解读实验图并检查关联的跨图结论。"
    if stage == "rewrite":
        return "复用已保存的事实底稿和冻结表格，重新执行精读改写并生成独立修订副本。"
    if stage in REPORT_REVISION_STAGES:
        return "按提交时选择的范围重新处理这份本地报告，复用已保存的正文和图表。"
    return ("手动继续全文分析，校验后复用已保存的解析、分片和整合结果；不兼容步骤重新生成。"
            "论文版本固定，尚未解析的无版本 ID 会重新查询。")


def _run_digest(config, root, output_root, params, checkpoint):
    from ...discovery.pipeline import DailyPipeline
    with DailyPipeline(config, root) as service:
        return service.run(force=params["force"], demo=False, deliver=params.get("send_email", False))


def _run_weekly(config, root, output_root, params, checkpoint):
    from ...reports.weekly import WeeklySynthesizer
    with WeeklySynthesizer(config, root) as service:
        return service.generate(now=datetime.fromisoformat(params["now"]), include_notes=params["include_notes"])


def _run_compare(config, root, output_root, params, checkpoint):
    from ...reports.comparison import ComparisonService
    with ComparisonService(config, root) as service:
        return service.generate(deepcopy(params["snapshot"]))


def _run_version_batch(config, root, output_root, params, checkpoint):
    from ...versions.version_batch import VersionSyncBatch
    return VersionSyncBatch(config, root).run(params["batch_id"])


def _run_overview(config, root, output_root, params, checkpoint):
    from ...profiles.direction_overview import OverviewGenerator
    with OverviewGenerator(config, root) as service:
        if checkpoint.get("overview_review"):
            return service.generate(params["profile"], resume=checkpoint["overview_review"])
        return service.generate(params["profile"])


def _attach_overview(output_root, request, job_id):
    from ...profiles.direction_overview import OverviewStore
    OverviewStore(output_root).attach_job(request["parameters"]["profile"], job_id)


OPERATIONS: dict[str, Operation] = {
    "report": Operation(_run_report, _report_note,
                        checkpoint_keys=frozenset({"paper", "report_work", "report_progress"}),
                        failure_component="PDF 下载与解析", figure_connection=True, rebind_on_retry=True,
                        model_free_stages=frozenset({"render", "metadata", "publish"}),
                        retired_stages=frozenset({"review"})),
    "digest": Operation(_run_digest, lambda _: _RERUN_NOTE + "重新检索并应用当前阅读偏好；恢复不发送邮件。",
                        retry_parameters={"send_email": False}),
    "weekly": Operation(_run_weekly, lambda _: _RERUN_NOTE + "保留原统计截止时间，重新读取可确认的本地活动和资料。"),
    "compare": Operation(_run_compare, lambda _: _RERUN_NOTE + "使用原比较材料快照。"),
    # A version batch runs on the configuration frozen in its own plan.
    "version-batch": Operation(_run_version_batch, lambda _: "继续原批次，复用已成功的同步步骤。",
                               recorded_connection=False),
    "direction-overview": Operation(
        _run_overview,
        lambda _: "按提交时的配置继续，校验后复用检索、选材、原文、写作输入、初稿及实验核对进度。已有文章继续保留。",
        checkpoint_keys=frozenset({"overview_review"}), after_retry=_attach_overview),
}


def full_report(request):
    return request["kind"] == "report" and request["parameters"].get("stage", "full") == "full"


def uses_model(request):
    return OPERATIONS[request["kind"]].uses_model(request)


def recorded_connection(request):
    """The connection identity a request was submitted with; older reports used another key."""
    return request.get("connection") or request.get("report_connection")


def recorded_connection_opens(request):
    """Whether the connection a request recorded still has the same model and address."""
    recorded = recorded_connection(request)
    if not recorded:
        return False
    llm = config_from_snapshot(request["config"]).llm
    return route_ids(llm, Path(request["project_root"]))[0] == recorded


def _public_address(address, identity):
    endpoint = urlsplit(address)
    # Custom gateway paths may contain a credential. Distinguish routes without exposing it.
    route = endpoint.path if endpoint.path.rstrip("/") in {"", "/v1"} else f"/…（连接 {identity[:8]}）"
    return urlunsplit((endpoint.scheme, endpoint.netloc.rsplit("@", 1)[-1], route, "", ""))


def report_retry_plan(request, llm):
    address = connection_address(llm)
    endpoint_config = resolve_figure_endpoint(llm, Path(request["project_root"]))
    identity, figure = connection_ids(llm.model, address, endpoint_config)
    figure_model = endpoint_config.model if endpoint_config else llm.model
    figure_limit = endpoint_config.report_output_limit if endpoint_config else llm.report_output_limit
    limit = llm.report_output_limit
    budget = f"{limit:,} tokens" if limit else "服务默认值"
    message = f"本次使用 {llm.model}（{_public_address(address, identity)}），报告输出上限为{budget}。"
    if llm.figure_model_preset_id and not endpoint_config:
        message += "图示预设不可用，回退到主模型。"
    figure_route = _public_address(figure_address(endpoint_config), figure) if endpoint_config else "沿用主连接"
    message += f"图示模型：{figure_model}（{figure_route}）。"
    original = recorded_connection(request)
    previous_figure = request.get("figure_connection")
    if not previous_figure and not request["config"]["llm"].get("figure_model_preset_id"):
        previous_figure = original  # Legacy jobs without a preset always used the main model.
    if original == identity:
        message += "校验原文解析，复用已正常结束且输入兼容的正文分片和精读改写。"
        if previous_figure == figure:
            message += "图示解读按输入兼容性复用。"
        elif previous_figure:
            message += "图示连接已切换，有图片的步骤将重新生成图示解读。"
        else:
            message += "旧任务缺少图示连接记录，图示解读需逐项校验。"
    elif not original and request["config"]["llm"]["model"] == llm.model:
        message += "旧任务缺少连接记录，将校验已保存材料，重新生成不兼容的分片、改写和图示解读。"
    else:
        message += "主模型或服务已切换，将校验原文解析，重新生成图示解读、正文分片和精读改写。"
    return {"message": message, "connection": identity, "figure_connection": figure,
            "requires_preview": (original, previous_figure) != (identity, figure),
            "token": sha256(f"{identity}:{limit}:{llm.context_window_tokens}:{figure}:{figure_limit}".encode()).hexdigest()}


def capture_request(kind, config, project_root, **parameters):
    llm, connection = capture_route(config.llm, project_root)
    snapshot = task_settings(config)
    snapshot["llm"] = asdict(llm)
    return {"version": 1, "kind": kind, "config": snapshot,
            "project_root": str(project_root.resolve()), "parameters": deepcopy(parameters), **connection}


def restore_config(request, output_root):
    if request.get("version") != 1 or request.get("kind") not in OPERATIONS:
        raise ValueError("此任务不支持恢复，请从原功能入口重新提交")
    config = config_from_snapshot(request["config"])
    config.output_dir = str(output_root.resolve())
    return config


def recovery_note(kind, request=None):
    operation = OPERATIONS.get(kind)
    return operation.note((request or {}).get("parameters") or {}) if operation else _OTHER_NOTE


def recovery_request(request):
    """Capture explicit recovery intent, e.g. without replaying email delivery."""
    request = deepcopy(request)
    request["parameters"].update(OPERATIONS[request["kind"]].retry_parameters)
    return request


def recovery_runner(request, output_root, checkpoint):
    return request_runner(recovery_request(request), output_root, checkpoint)


def request_runner(request, output_root, checkpoint=None):
    """Execute a captured request identically on first submission and recovery.

    Callers supply intent, not a second callable description of that intent.
    Recovery supplies normalized delivery intent and any resolved checkpoints.
    """
    config = restore_config(request, output_root)
    root = Path(request["project_root"])
    params = deepcopy(request["parameters"])
    operation = OPERATIONS[request["kind"]]
    checkpoint = deepcopy(checkpoint or {})

    def run():
        if not operation.recorded_connection:
            return operation.run(config, root, output_root, params, checkpoint)
        figure = request.get("figure_connection") if operation.figure_connection else None
        with bind_connection(recorded_connection(request), figure):
            return operation.run(config, root, output_root, params, checkpoint)

    return run
