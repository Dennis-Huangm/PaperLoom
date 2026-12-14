"""Shared execution of serializable task intent; never deserialize executable code."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, fields, is_dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from ...config import AppConfig
from ..model_access.model_connection import bind_report_connection, connection_address, figure_address, report_connections
from ..model_access.model_presets import resolve_figure_endpoint


RECOVERABLE = {"report", "digest", "weekly", "compare", "version-batch", "direction-overview"}
REPORT_REVISION_STAGES = frozenset({"render", "metadata", "figure", "publish", "rewrite"})


def full_report(request):
    return request["kind"] == "report" and request["parameters"].get("stage", "full") == "full"


def _public_address(address, identity):
    endpoint = urlsplit(address)
    # Custom gateway paths may contain a credential. Distinguish routes without exposing it.
    route = endpoint.path if endpoint.path.rstrip("/") in {"", "/v1"} else f"/…（连接 {identity[:8]}）"
    return urlunsplit((endpoint.scheme, endpoint.netloc.rsplit("@", 1)[-1], route, "", ""))


def report_retry_plan(request, llm):
    address = connection_address(llm)
    endpoint_config = resolve_figure_endpoint(llm, Path(request["project_root"]))
    identity, figure = report_connections(llm.model, address, endpoint_config)
    figure_model = endpoint_config.model if endpoint_config else llm.model
    figure_limit = endpoint_config.report_output_limit if endpoint_config else llm.report_output_limit
    limit = llm.report_output_limit
    budget = f"{limit:,} tokens" if limit else "服务默认值"
    message = f"本次使用 {llm.model}（{_public_address(address, identity)}），报告输出上限为{budget}。"
    if llm.figure_model_preset_id and not endpoint_config:
        message += "图示预设不可用，回退到主模型。"
    figure_route = _public_address(figure_address(endpoint_config), figure) if endpoint_config else "沿用主连接"
    message += f"图示模型：{figure_model}（{figure_route}）。"
    original = request.get("report_connection")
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
    request = {"version": 1, "kind": kind, "config": asdict(config),
               "project_root": str(project_root.resolve()), "parameters": deepcopy(parameters)}
    if full_report(request):
        vision = resolve_figure_endpoint(config.llm, project_root)
        request["report_connection"], request["figure_connection"] = report_connections(
            config.llm.model, connection_address(config.llm), vision
        )
    return request


def restore_config(request, output_root):
    if request.get("version") != 1 or request.get("kind") not in RECOVERABLE:
        raise ValueError("此任务不支持恢复，请从原功能入口重新提交")
    config = AppConfig()
    for field in fields(config):
        if field.name in request["config"]:
            value = deepcopy(request["config"][field.name])
            previous = getattr(config, field.name)
            setattr(config, field.name, type(previous)(**value) if is_dataclass(previous) else value)
    config.output_dir = str(output_root.resolve())
    return config


def recovery_note(kind, request=None):
    stage = ((request or {}).get("parameters") or {}).get("stage")
    if kind == "report" and stage == "review":
        return "此修订功能已下线，已有报告仍可查看。"
    if kind == "report" and stage in REPORT_REVISION_STAGES:
        if stage == "figure":
            return "按原图号重试局部更新，重新解读实验图并检查关联的跨图结论。"
        if stage == "rewrite":
            return "复用已保存的事实底稿和冻结表格，重新执行精读改写并生成独立修订副本。"
        return "按提交时选择的范围重新处理这份本地报告，复用已保存的正文和图表。"
    if kind == "direction-overview":
        return "按提交时的配置继续，校验后复用检索、选材、原文、写作输入、初稿及实验核对进度。已有文章继续保留。"
    if kind == "version-batch":
        return "继续原批次，复用已成功的同步步骤。"
    note = "按保存的配置重新执行，可能再次调用模型及已配置的同步。"
    if kind == "digest":
        return note + "重新检索并应用当前阅读偏好；恢复不发送邮件。"
    if kind == "weekly":
        return note + "保留原统计截止时间，重新读取可确认的本地活动和资料。"
    if kind == "report":
        return "手动继续全文分析，校验后复用已保存的解析、分片和整合结果；不兼容步骤重新生成。论文版本固定，尚未解析的无版本 ID 会重新查询。已配置同步可能再次执行。"
    if kind == "compare":
        return note + "使用原比较材料快照。"
    return "此类任务请从原功能入口继续；已有任务记录和结果仍保留。"


def recovery_request(request):
    """Capture explicit recovery intent without replaying email delivery."""
    request = deepcopy(request)
    if request["kind"] == "digest":
        request["parameters"]["send_email"] = False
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
    kind = request["kind"]
    checkpoint = deepcopy(checkpoint or {})

    def run():
        if kind == "direction-overview":
            from ...profiles.direction_overview import OverviewGenerator
            with OverviewGenerator(config, root) as service:
                if checkpoint.get("overview_review"):
                    return service.generate(params["profile"], resume=checkpoint["overview_review"])
                return service.generate(params["profile"])
        if kind == "report":
            from ...papers.models import Paper
            from ...reports.report_builder import PaperReportBuilder
            snapshot = checkpoint.get("paper") or params.get("snapshot")
            connections = bind_report_connection(request.get("report_connection"), request.get("figure_connection"))
            with connections, PaperReportBuilder(config, root) as service:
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
        if kind == "digest":
            from ...discovery.pipeline import DailyPipeline
            with DailyPipeline(config, root) as service:
                return service.run(force=params["force"], demo=False, deliver=params.get("send_email", False))
        if kind == "weekly":
            from ...reports.weekly import WeeklySynthesizer
            with WeeklySynthesizer(config, root) as service:
                return service.generate(now=datetime.fromisoformat(params["now"]), include_notes=params["include_notes"])
        if kind == "compare":
            from ...reports.comparison import ComparisonService
            with ComparisonService(config, root) as service:
                return service.generate(deepcopy(params["snapshot"]))
        if kind == "version-batch":
            from ...versions.version_batch import VersionSyncBatch
            return VersionSyncBatch(config, root).run(params["batch_id"])
        raise ValueError("不支持的任务类型")

    return run
