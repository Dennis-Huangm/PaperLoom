from __future__ import annotations

import copy
from dataclasses import InitVar, asdict, dataclass, field, fields, is_dataclass
from pathlib import Path
import math
import os
import re
from typing import Any

from .yaml_io import read_yaml


@dataclass(slots=True)
class DiscoveryConfig:
    mode: str = "latest"
    conferences: list[str] = field(default_factory=list)
    conference_year_from: int | None = None
    conference_year_to: int | None = None
    openreview_username_env: str = "OPENREVIEW_USERNAME"
    openreview_password_env: str = "OPENREVIEW_PASSWORD"
    # auto preserves legacy fallback behavior; hybrid actively queries both sources.
    provider: str = "hybrid"
    # Historical field name retained for config compatibility; enables alphaXiv in both modes.
    alphaxiv_fallback_enabled: bool = True
    alphaxiv_endpoint: str = "https://api.alphaxiv.org/mcp/v1"
    alphaxiv_api_key_env: str = "ALPHAXIV_API_KEY"
    alphaxiv_difficulty: int = 5
    alphaxiv_max_candidates: int = 15
    alphaxiv_minimum_concept_groups: int = 1
    interest_description: str = ""
    lookback_days: int = 365
    max_candidates: int = 300
    prefilter_count: int = 48
    recommendation_count: int = 5
    min_score: float = 0.5
    arxiv_categories: list[str] = field(default_factory=lambda: ["cs.AI", "cs.LG"])
    arxiv_query_terms: list[str] = field(default_factory=list)
    positive_keywords: list[str] = field(default_factory=list)
    negative_keywords: list[str] = field(default_factory=list)
    seed_papers: list[str] = field(default_factory=list)
    concept_groups: list[list[str]] = field(default_factory=list)
    minimum_concept_groups: int = 0
    recent_library_enabled: bool = True
    search_plan: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        from .discovery.conference_scope import validate_scope
        self.conferences = validate_scope(self.mode, self.conferences,
                                         self.conference_year_from, self.conference_year_to)
        if not isinstance(self.search_plan, dict) or (self.search_plan and self.search_plan.get("version") != 2):
            raise ValueError("不支持的研究方向检索计划版本")
        if self.provider not in {"auto", "arxiv", "hybrid"}:
            raise ValueError("无效的检索来源模式")
        if not 1 <= self.alphaxiv_max_candidates <= 15:
            raise ValueError("alphaXiv 候选上限必须在 1 到 15 之间")
        if not 0 <= self.alphaxiv_minimum_concept_groups <= 100:
            raise ValueError("alphaXiv 最低概念组数必须在 0 到 100 之间")


@dataclass(slots=True)
class RankingConfig:
    category_weight: float = 1.0
    keyword_weight: float = 3.0
    negative_weight: float = 4.0
    recency_weight: float = 1.0
    llm_rerank: bool = True
    llm_min_score: float = 6.5


# What a model setting means to saved work. "route": the connection and its limits, which a
# retried task takes from the current settings. "work": what completed model work depends on,
# so a resumed report reuses that work only while these are unchanged. A setting with neither
# role keeps the value its task was submitted with and never discards work.
LLM_ROLES = ("route", "work")


def _model_setting(default: Any, *roles: str) -> Any:
    return field(default=default, metadata={"roles": frozenset(roles)})


@dataclass(slots=True)
class LLMConfig:
    """Model settings; each names its roles (``LLM_ROLES``), even none, where it is declared."""
    model: str = _model_setting("gpt-5-mini", "route", "work")
    api_key_env: str = _model_setting("LLM_API_KEY", "route")
    base_url_env: str = _model_setting("LLM_BASE_URL", "route")
    temperature: float = _model_setting(0.1, "work")
    max_chunk_chars: int = _model_setting(100000, "work")
    request_timeout_seconds: float = _model_setting(300.0, "route")
    short_request_timeout_seconds: float = _model_setting(180.0, "route")
    analysis_workers: int = _model_setting(4, "route")
    scoring_workers: int = _model_setting(5)
    report_output_limit: int | None = _model_setting(None, "route")
    figure_model_preset_id: str = _model_setting("", "route")
    overview_text_chars: int = _model_setting(30000)  # Only direction overviews read it.
    context_window_tokens: int | None = _model_setting(None, "route")
    shard_mode: str = _model_setting("economy")
    # Accept old settings and job snapshots without persisting the retired options.
    compact_writing: InitVar[bool | None] = None
    report_review: InitVar[bool | None] = None

    def __post_init__(self, compact_writing=None, report_review=None) -> None:
        if self.shard_mode not in ("chapter", "economy"):
            raise ValueError("正文分片模式必须为 chapter 或 economy")
        if self.context_window_tokens is not None and (
            type(self.context_window_tokens) is not int or self.context_window_tokens < 1
        ):
            raise ValueError("模型上下文窗口必须是正整数")
        if type(self.overview_text_chars) is not int or not 4000 <= self.overview_text_chars <= 100000:
            raise ValueError("方向小综述原文摘录总字符数必须在 4000 到 100000 之间")
        if self.report_output_limit is not None and (
            type(self.report_output_limit) is not int or self.report_output_limit < 1
        ):
            raise ValueError("报告输出上限必须是正整数")
        for seconds in (self.request_timeout_seconds, self.short_request_timeout_seconds):
            if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds <= 0:
                raise ValueError("模型请求读取超时必须是正的有限秒数")
        if type(self.scoring_workers) is not int or not 1 <= self.scoring_workers <= 8:
            raise ValueError("推荐评分并发数必须是 1 到 8 之间的整数")
        if type(self.analysis_workers) is not int or self.analysis_workers < 1:
            raise ValueError("报告分析并发数必须是正整数")
        self.figure_model_preset_id = str(self.figure_model_preset_id or "").strip()


def llm_settings(role: str) -> tuple[str, ...]:
    """Names of the model settings with this role, in declaration order."""
    if role not in LLM_ROLES:
        raise ValueError(f"unknown model setting role: {role}")
    return tuple(item.name for item in fields(LLMConfig) if role in item.metadata.get("roles", ()))


@dataclass(slots=True)
class MetadataConfig:
    openalex_email: str = ""
    openalex_api_key_env: str = "OPENALEX_API_KEY"
    semantic_scholar_api_key_env: str = "SEMANTIC_SCHOLAR_API_KEY"
    semantic_scholar_min_interval: float = 1.1
    semantic_scholar_max_retries: int = 3
    verify_venue: bool = True


@dataclass(slots=True)
class PDFConfig:
    parser: str = "pymupdf"
    # With PyMuPDF, use Docling only for suspected scans / packed table cells.
    use_docling_if_available: bool = True
    max_pages: int = 60


@dataclass(slots=True)
class DeliveryConfig:
    email_enabled: bool = False
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_ssl: bool = True
    email_address_env: str = "QQ_EMAIL"
    username: str = ""
    password_env: str = "SMTP_PASSWORD"
    from_address: str = ""
    to_addresses: list[str] = field(default_factory=list)


@dataclass(slots=True)
class WeeklyConfig:
    enabled: bool = True
    days: int = 7
    max_papers: int = 50
    include_deep_reports: bool = True
    auto_generate: bool = True
    weekday: int = 6


@dataclass(slots=True)
class VersionTrackingConfig:
    enabled: bool = True
    auto_check: bool = True
    max_tracked: int = 50
    include_reports: bool = True
    include_feedback: bool = False  # Legacy setting; negative feedback is never a watch source.
    include_library: bool = True
    analyze_pdf_diff: bool = True


@dataclass(slots=True)
class VersionSyncConfig:
    enabled: bool = False
    max_papers: int = 10
    max_model_papers: int = 2
    max_model_calls: int = 20
    report: bool = False

    def validate(self) -> None:
        for name, maximum in (("max_papers", 200), ("max_model_papers", 200), ("max_model_calls", 1000)):
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError(f"{name} 必须在 1 到 {maximum} 之间")
        for name in ("enabled", "report"):
            if type(getattr(self, name)) is not bool:
                raise ValueError(f"{name} 必须是布尔值")


@dataclass(slots=True)
class CitationConfig:
    enabled: bool = True
    max_references: int = 50
    max_citations: int = 50
    max_similar: int = 50
    max_candidates: int = 150
    max_nodes: int = 50
    max_requests: int = 20
    min_interval: float = 1.1
    max_retries: int = 3


    def __post_init__(self) -> None:
        for name, low, high in (("max_references", 1, 500), ("max_citations", 1, 500),
                                ("max_similar", 1, 500), ("max_candidates", 1, 500),
                                ("max_nodes", 1, 150), ("max_requests", 5, 100), ("max_retries", 0, 10)):
            value = getattr(self, name)
            if type(value) is not int or not low <= value <= high:
                raise ValueError(f"图谱 {name} 必须在 {low} 到 {high} 之间")
        if self.max_nodes > self.max_candidates + 1:
            raise ValueError("图谱展示数量不能超过候选额度加起点")
        if self.max_requests < 4 + (self.max_nodes + 49) // 50:
            raise ValueError("图谱请求额度不足以查询各来源并补全展示节点的引用")
        if type(self.enabled) is not bool or not 0 <= self.min_interval <= 60:
            raise ValueError("无效的图谱启用状态或请求间隔")


@dataclass(slots=True)
class NetworkConfig:
    """Optional outbound proxy shared by every research direction."""
    proxy_enabled: bool = False
    proxy_url: str = ""


@dataclass(slots=True)
class CloudBackupConfig:
    """Backups of this installation to a WebDAV folder, such as Jianguoyun (坚果云).

    The account and app password live in .env under the names given here.
    """
    url: str = "https://dav.jianguoyun.com/dav/"
    folder: str = "PaperLoom"
    device: str = ""
    username_env: str = "WEBDAV_USERNAME"
    password_env: str = "WEBDAV_PASSWORD"
    auto: bool = False
    time: str = "04:00"
    include_pdfs: bool = True
    include_secrets: bool = False
    keep: int = 14


# Settings of this computer rather than of research work: the running process follows them
# (runtime/process_settings.py), tasks do not record them, and an import from another
# computer keeps this computer's own.
_INSTALLATION = {"installation": True}


@dataclass(slots=True)
class AppConfig:
    timezone: str = "Asia/Shanghai"
    output_dir: str = "run"
    low_memory: bool = field(default=False, metadata=_INSTALLATION)
    profile_id: str = ""
    profile_name: str = "默认方向"
    discovery: DiscoveryConfig = field(default_factory=DiscoveryConfig)
    ranking: RankingConfig = field(default_factory=RankingConfig)
    llm: LLMConfig = field(default_factory=LLMConfig)
    metadata: MetadataConfig = field(default_factory=MetadataConfig)
    pdf: PDFConfig = field(default_factory=PDFConfig)
    delivery: DeliveryConfig = field(default_factory=DeliveryConfig)
    weekly: WeeklyConfig = field(default_factory=WeeklyConfig)
    version_tracking: VersionTrackingConfig = field(default_factory=VersionTrackingConfig)
    version_sync: VersionSyncConfig = field(default_factory=VersionSyncConfig)
    citations: CitationConfig = field(default_factory=CitationConfig)
    network: NetworkConfig = field(default_factory=NetworkConfig, metadata=_INSTALLATION)
    cloud_backup: CloudBackupConfig = field(default_factory=CloudBackupConfig, metadata=_INSTALLATION)


INSTALLATION_SETTINGS = tuple(item.name for item in fields(AppConfig) if item.metadata.get("installation"))


def task_settings(config: AppConfig) -> dict[str, Any]:
    """The configuration a task records and is identified by: all but the installation settings."""
    snapshot = asdict(config)
    for name in INSTALLATION_SETTINGS:
        del snapshot[name]
    return snapshot


# Retired settings that older config files, research-direction profiles and saved
# task snapshots may still contain: removed features (Zotero, Obsidian, mobile report
# publishing), the former job-queue limit and the figure DPI that crops no longer use.
_RETIRED_KEYS = ("zotero", "obsidian", "mobile_reports_host", "jobs")
_RETIRED_FIELDS: dict[str, frozenset[str]] = {
    "pdf": frozenset({"figure_dpi"}),
    "version_tracking": frozenset({"include_zotero"}),
    "version_sync": frozenset({"zotero", "obsidian"}),
}


def _section(cls: type, data: dict[str, Any], name: str):
    retired = _RETIRED_FIELDS.get(name, frozenset())
    return cls(**{key: value for key, value in (data.get(name) or {}).items() if key not in retired})


def without_retired_settings(payload: dict[str, Any]) -> dict[str, Any]:
    """Drop settings of removed features before a config file is rewritten."""
    for key in _RETIRED_KEYS:
        payload.pop(key, None)
    for name, retired in _RETIRED_FIELDS.items():
        if isinstance(payload.get(name), dict):
            for key in retired:
                payload[name].pop(key, None)
    return payload


def config_from_snapshot(snapshot: dict[str, Any]) -> AppConfig:
    """Rebuild a configuration saved with a task, ignoring settings of removed features.

    Installation settings an older snapshot recorded are ignored too: tasks always followed
    the running process's own.
    """
    config = AppConfig()
    for item in fields(config):
        if item.name in snapshot and item.name not in INSTALLATION_SETTINGS:
            value = copy.deepcopy(snapshot[item.name])
            previous = getattr(config, item.name)
            setattr(config, item.name, _section(type(previous), {item.name: value}, item.name)
                    if is_dataclass(previous) else value)
    return config


_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_PROXY_SECRET = re.compile(r"[A-Za-z0-9_-]{16,128}")


@dataclass(frozen=True, slots=True)
class BrowserAccess:
    public_host: str = ""
    private_socket: bool = False
    # Sent by the authenticating proxy with every request, so other local programs
    # cannot reach the loopback listener past it.
    proxy_secret: str = field(default="", repr=False)

    @property
    def public_proxy(self) -> bool:
        return bool(self.public_host)


def public_host() -> str:
    host = os.environ.get("PAPERLOOM_PUBLIC_HOST", "").lower()
    if host and (len(host) > 253 or "." not in host or host.rsplit(".", 1)[1].isdigit()
                 or not all(_HOST_LABEL.fullmatch(label) for label in host.split("."))):
        raise ValueError("PAPERLOOM_PUBLIC_HOST 仅接受单个 HTTPS 域名，不含协议、端口和路径")
    return host


def resolve_browser_access() -> BrowserAccess:
    domain = public_host()
    raw_socket = os.environ.get("PAPERLOOM_PRIVATE_SOCKET")
    if raw_socket in (None, "", "0"):
        requested_socket = False
    elif raw_socket == "1":
        requested_socket = True
    else:
        raise ValueError("PAPERLOOM_PRIVATE_SOCKET 仅支持 0 或 1")
    private_socket = os.name == "posix" and requested_socket
    if private_socket and domain:
        raise ValueError("Choose either a private SSH socket or a public HTTPS host")
    secret = os.environ.get("PAPERLOOM_PROXY_SECRET", "").strip() if domain else ""
    if secret and not _PROXY_SECRET.fullmatch(secret):
        raise ValueError("PAPERLOOM_PROXY_SECRET 需为 16–128 位字母、数字、- 或 _，"
                         "可用 python -c \"import secrets; print(secrets.token_urlsafe(32))\" 生成")
    return BrowserAccess(public_host=domain, private_socket=private_socket, proxy_secret=secret)


def load_config(path: Path, *, profile_id: str | None = None) -> AppConfig:
    data = read_yaml(path) or {}
    explicit_profile = profile_id is not None
    if explicit_profile and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", profile_id):
        raise ValueError("无效的研究方向 ID")
    profile_id = profile_id or ""
    profile_name = "默认方向"
    active_path = path.parent / "profiles" / "active.txt"
    if explicit_profile or active_path.exists():
        if not explicit_profile:
            profile_id = active_path.read_text(encoding="utf-8").strip()
        profile_path = path.parent / "profiles" / f"{profile_id}.yaml"
        if re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", profile_id) and profile_path.exists():
            profile = read_yaml(profile_path) or {}
            profile_name = str(profile.get("name") or profile_id)
            # Enabling automation in one direction must never enable another.
            data["version_sync"] = profile.get("version_sync") or {}
            if profile.get("discovery"):
                data["discovery"] = profile["discovery"]
            if profile.get("ranking"):
                data["ranking"] = profile["ranking"]
        else:
            if explicit_profile:
                raise ValueError("调度指定的研究方向不存在")
            profile_id = ""
    return AppConfig(
        timezone=data.get("timezone", "Asia/Shanghai"),
        output_dir=data.get("output_dir", "run"),
        low_memory=data.get("low_memory") is True,
        profile_id=profile_id,
        profile_name=profile_name,
        discovery=_section(DiscoveryConfig, data, "discovery"),
        ranking=_section(RankingConfig, data, "ranking"),
        llm=_section(LLMConfig, data, "llm"),
        metadata=_section(MetadataConfig, data, "metadata"),
        pdf=_section(PDFConfig, data, "pdf"),
        delivery=_section(DeliveryConfig, data, "delivery"),
        weekly=_section(WeeklyConfig, data, "weekly"),
        version_tracking=_section(VersionTrackingConfig, data, "version_tracking"),
        version_sync=_section(VersionSyncConfig, data, "version_sync"),
        citations=_section(CitationConfig, data, "citations"),
        network=_section(NetworkConfig, data, "network"),
        cloud_backup=_section(CloudBackupConfig, data, "cloud_backup"),
    )
