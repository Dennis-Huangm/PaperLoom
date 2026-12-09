from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextvars import copy_context
import re
from threading import Condition

from ..config import LLMConfig
from ..papers.models import FigureCandidate, Paper, ParsedPaper, VerifiedMetadata
from ..runtime.jobs.task_runtime import TaskCancelled, task_checkpoint, task_progress, task_warning
from ..runtime.model_access.llm import (
    AttemptCallback,
    LLMClient,
    ModelGateway,
    ModelRequest,
    ModelResponse,
    ModelRole,
    ReportOutputError,
    as_model_gateway,
)
from ..runtime.model_access.model_budget import ModelBudgetExceeded
from ..sources.source_spans import (
    SourceMaterial,
    normalize_grouped_source_ids,
    source_spans,
    source_supplement,
    span_batches,
    split_text_preserving_tables,
    table_pages_for_text,
)
from ..utils import normalize_space
from .evidence import source_table_inventory
from .report_checkpoint import (
    CachedModelGateway,
    CheckpointWriteError,
    REWRITE_STAGE,
    TABLE_ORGANIZATION_STAGE,
    current_report_checkpoint,
    role_for_stage,
)
from .report_figures import (
    FigureCue,
    expand_experiment_groups,
    figure_cues,
    figure_number,
    figure_reading,
    read_figure,
    render_experiment_figures,
)
from .report_metadata import metadata_link
from .synthesis import (
    CORE_METHOD_GUIDANCE,
    DOSSIER_MARKER,
    EXTRACTION_SYSTEM,
    REPORT_SECTION_ORDER,
    REWRITE_GUIDANCE,
    REWRITE_SYSTEM,
    REWRITE_TEMPERATURE,
    ReportSynthesis,
    accept_rewritten_draft,
    metadata_text,
)
from .tables.report_tables import GeneratedReport, ReportTables
from .tables.table_extraction import normalize_table_titles


# Retained symbol aliases for existing imports and tests.
CHUNK_SYSTEM = EXTRACTION_SYSTEM


def normalize_report_title(report: str, paper_title: str) -> str:
    """Replace a literal prompt placeholder with the verified paper title."""
    return ReportGenerator._normalize_title(report, paper_title)


def _pop_section(markdown_text: str, heading: str) -> tuple[str, str]:
    pattern = re.compile(rf"(?ms)^##\s+{re.escape(heading)}\s*\n(.*?)(?=^##\s+|\Z)")
    match = pattern.search(markdown_text)
    if not match:
        return "", markdown_text
    content = match.group(1).strip()
    return content, markdown_text[: match.start()] + markdown_text[match.end() :]


def _pop_subsection(markdown_text: str, heading: str) -> tuple[str, str]:
    pattern = re.compile(rf"(?ms)^###\s+{re.escape(heading)}\s*\n(.*?)(?=^(?:##|###)\s+|\Z)")
    match = pattern.search(markdown_text)
    if not match:
        return "", markdown_text
    content = match.group(1).strip()
    return content, markdown_text[: match.start()] + markdown_text[match.end() :]


def _remove_all_subsections(markdown_text: str, heading: str) -> tuple[list[str], str]:
    """Remove every matching H3 block instead of leaving later duplicates behind."""
    removed: list[str] = []
    while True:
        content, updated = _pop_subsection(markdown_text, heading)
        if updated == markdown_text:
            return removed, markdown_text
        if content:
            removed.append(content)
        markdown_text = updated


def _normalize_top_level_sections(markdown_text: str) -> str:
    """Keep one canonical H2 sequence while retaining unknown appendices at the end."""
    title_match = re.match(r"(?s)\s*(#\s+[^\n]+)\n(.*)", markdown_text)
    if not title_match:
        return markdown_text
    title, remainder = title_match.groups()
    matches = list(re.finditer(r"(?m)^##\s+([^\n]+?)\s*$", remainder))
    if not matches:
        return markdown_text
    preamble = remainder[: matches[0].start()].strip()
    sections: list[tuple[str, str]] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(remainder)
        sections.append((match.group(1).strip(), remainder[match.end() : end].strip()))

    by_heading: dict[str, list[str]] = {}
    for heading, content in sections:
        by_heading.setdefault(heading, []).append(content)
    ordered: list[str] = [title]
    if preamble:
        ordered.append(preamble)
    for heading in REPORT_SECTION_ORDER:
        contents = [item for item in by_heading.pop(heading, []) if item]
        if contents:
            ordered.append(f"## {heading}\n\n" + "\n\n".join(contents))
    for heading, contents in by_heading.items():
        content = "\n\n".join(item for item in contents if item)
        ordered.append(f"## {heading}" + (f"\n\n{content}" if content else ""))
    return "\n\n".join(ordered)


def _strip_generated_figure_commentary(markdown_text: str) -> str:
    """Remove model-authored Figure H3 blocks; the deterministic figure block owns them."""
    core_match = re.search(r"(?ms)^##\s+核心方法\s*\n(.*?)(?=^##\s+|\Z)", markdown_text)
    if not core_match:
        return markdown_text
    core = core_match.group(1)
    core = re.sub(
        r"(?ms)^###\s+(?:Figure|Fig\.?)\s*\d+[^\n]*\n.*?(?=^###\s+|\Z)",
        "",
        core,
    )
    core = re.sub(r"\n{3,}", "\n\n", core).strip()
    suffix = markdown_text[core_match.end(1) :].lstrip()
    return markdown_text[: core_match.start(1)] + core + "\n\n" + suffix


def _repair_inline_canonical_headings(markdown_text: str) -> str:
    """Recover a canonical H2 accidentally joined to the preceding paragraph."""
    names = "|".join(re.escape(item) for item in REPORT_SECTION_ORDER)
    return re.sub(
        rf"(?<!\n)(##\s+(?:{names})\s*)",
        lambda match: "\n\n" + match.group(1),
        markdown_text,
    )


def finalize_report_structure(
    markdown_text: str,
    main_figure: FigureCandidate | list[FigureCandidate] | None,
) -> str:
    """Apply the stable outline and place pre-experiment method figures in 核心方法."""
    from .evidence import TOKEN
    from .tables.table_quality import normalize_table_separators

    markdown_text = normalize_table_separators(markdown_text, TOKEN)
    markdown_text = normalize_table_titles(markdown_text)
    markdown_text = _repair_inline_canonical_headings(markdown_text)
    figures = (
        main_figure
        if isinstance(main_figure, list)
        else ([main_figure] if main_figure is not None else [])
    )
    method_figures = [f for f in figures if f.role == "method" and f.image_available]
    markdown_text = re.sub(r"(?s)<!-- method-figures -->.*?<!-- /method-figures -->", "", markdown_text)
    figure_analysis = ""
    for heading in ("主图说明", "主图"):
        content, markdown_text = _pop_section(markdown_text, heading)
        if content and not figure_analysis:
            figure_analysis = content
    for heading in ("方法主图解析", "方法图解析"):
        contents, markdown_text = _remove_all_subsections(markdown_text, heading)
        for content in contents:
            if content and not figure_analysis:
                if heading == "方法主图解析":
                    figure_analysis = content
                else:
                    interpretation = re.search(r"(?ms)^####\s+图示解读\s*\n(.*)$", content)
                    if interpretation:
                        figure_analysis = interpretation.group(1).strip()
    for heading in ("阅读建议", "核验备注"):
        _unused, markdown_text = _pop_section(markdown_text, heading)

    markdown_text = re.sub(
        r"(?m)^\*\*(?:Figure|Fig\.?)\s*\d+\s*·\s*(?:arXiv HTML|PDF 第\s*\d+\s*页)\*\*\s*$",
        "",
        markdown_text,
    )
    markdown_text = re.sub(
        r"(?m)^!\[[^\]]*(?:主图|方法图|候选主图)[^\]]*\]\((?:main|method)-figure[^)]*\)\s*$",
        "",
        markdown_text,
    )
    if method_figures:
        markdown_text = _strip_generated_figure_commentary(markdown_text)
        markdown_text = markdown_text.replace("论文候选主图", "论文方法主图").replace(
            "候选主图", "方法主图"
        )
        figure_analysis = figure_analysis.replace("论文候选主图", "论文方法主图").replace(
            "候选主图", "方法主图"
        )
        clean_analysis = re.sub(
            r"(?m)^!\[[^\]]*\]\((?:main|method)-figure[^)]*\)\s*$", "", figure_analysis
        ).strip()
        blocks: list[str] = ["### 方法图解析"]
        for index, figure in enumerate(method_figures, start=1):
            number_match = re.match(r"(?:Figure|Fig\.?)\s*(\d+)", figure.caption, re.I)
            label = f"Figure {number_match.group(1)}" if number_match else f"Figure {index}"
            blocks.extend(
                [
                    f"#### {label}",
                    f"![论文方法图 {label}]({figure.path.name})",
                    "**通俗解读**",
                    *figure_reading(figure),
                    "[查看论文原文](paper.pdf)",
                ]
            )
        if clean_analysis and not all(figure.explanation for figure in method_figures):
            blocks.extend(["#### 图示解读", clean_analysis])
        figure_block = (
            "<!-- method-figures -->\n\n"
            + "\n\n".join(part for part in blocks if part).strip()
            + "\n\n<!-- /method-figures -->"
        )
        if re.search(r"(?m)^##\s+核心方法\s*$", markdown_text):
            markdown_text = re.sub(
                r"(?m)^(##\s+核心方法\s*)$",
                lambda match: f"{match.group(1)}\n\n{figure_block.rstrip()}\n\n",
                markdown_text,
                count=1,
            )
    markdown_text = render_experiment_figures(markdown_text, figures)
    markdown_text = _normalize_top_level_sections(markdown_text)
    markdown_text = re.sub(r"\n{3,}", "\n\n", markdown_text).strip() + "\n"
    return markdown_text


class _PriorityBoundedGateway:
    """Cap concurrent outbound LLM calls to analysis_workers with foreground critical-path priority."""

    def __init__(self, inner: ModelGateway, max_concurrent: int) -> None:
        self._inner = inner
        self._limit = max(1, int(max_concurrent))
        self._cond = Condition()
        self._active = 0
        self._waiting_fg = 0

    @property
    def enabled(self) -> bool:
        return self._inner.enabled

    def endpoint_identity(self, role: ModelRole = "general") -> str:
        return self._inner.endpoint_identity(role)

    def complete(
        self,
        request: ModelRequest,
        *,
        on_attempt: AttemptCallback | None = None,
    ) -> ModelResponse:
        is_background = request.role == "vision" or request.stage.startswith("figure-")
        with self._cond:
            if not is_background:
                self._waiting_fg += 1
            try:
                while self._active >= self._limit or (is_background and self._waiting_fg > 0):
                    self._cond.wait(timeout=0.1)
                    task_checkpoint()
                self._active += 1
            finally:
                if not is_background:
                    self._waiting_fg -= 1
                    self._cond.notify_all()
        try:
            return self._inner.complete(request, on_attempt=on_attempt)
        finally:
            with self._cond:
                self._active -= 1
                self._cond.notify_all()


class ReportGenerator:
    """Facade over SourceMaterial, ReportSynthesis, and non-blocking figure DAG execution."""

    def __init__(self, llm: LLMClient | ModelGateway, config: LLMConfig) -> None:
        self.llm = llm
        self.config = config

    def _gateway(self, *, bounded: bool = False) -> ModelGateway:
        base = as_model_gateway(self.llm, self.config)
        if bounded:
            base = _PriorityBoundedGateway(base, self.config.analysis_workers)
        checkpoint = current_report_checkpoint()
        if checkpoint is not None:
            return CachedModelGateway(base, checkpoint)
        return base

    def _chat(self, key, system, user, *, temperature: float | None = None, validate=None):
        """Compatibility helper routing direct stage calls through ModelGateway."""
        stage = str(key)
        gateway = self._gateway(bounded=False)
        response = gateway.complete(
            ModelRequest(
                role=role_for_stage(stage),
                system=system,
                user=user,
                json_mode=(stage == TABLE_ORGANIZATION_STAGE),
                temperature=temperature,
                retry_on_error=(stage != TABLE_ORGANIZATION_STAGE),
                stage=stage,
                cache_key="" if stage == TABLE_ORGANIZATION_STAGE else stage,
                accept=validate,
            )
        )
        return response.text

    def generate(
        self,
        paper: Paper,
        metadata: VerifiedMetadata,
        parsed: ParsedPaper | None,
        main_figure: FigureCandidate | list[FigureCandidate] | None,
    ) -> str:
        """Return ready-to-read Markdown for standalone callers."""
        from .report_publication import prepare_publication

        composed = self.compose(paper, metadata, parsed, main_figure)
        if not isinstance(composed, GeneratedReport):
            return composed
        text = prepare_publication(
            composed, paper, metadata, main_figure, composed.tables, finalize_report_structure
        )
        return GeneratedReport(text, composed.tables, composed.draft, fact_draft=composed.fact_draft)

    def rewrite_for_readability(
        self,
        fact_draft: str,
        paper: Paper,
        *,
        tables: ReportTables | None = None,
        figures: list[FigureCandidate] | None = None,
        metadata: VerifiedMetadata | None = None,
    ) -> str:
        """Run Stage 2 sole prose writer on a compact FactDossier or legacy draft."""
        cues = figure_cues(list(figures or ()))
        synthesis = ReportSynthesis(self._gateway(bounded=False), workers=self.config.analysis_workers)
        result = synthesis.write_report(
            fact_draft,
            paper,
            metadata=metadata,
            tables=tables,
            figure_cues=cues,
            allow_fallback=False,
        )
        return result.draft

    def explain_figure(
        self,
        index: int,
        paper: Paper,
        figure: FigureCandidate,
        parsed: ParsedPaper | None,
    ) -> None:
        """Read a single figure through the unified ModelGateway seam."""
        read_figure(index, paper, figure, parsed, self._gateway(bounded=False))

    def compose(
        self,
        paper: Paper,
        metadata: VerifiedMetadata,
        parsed: ParsedPaper | None,
        main_figure: FigureCandidate | list[FigureCandidate] | None,
    ) -> str:
        if not getattr(self.llm, "enabled", False):
            return self._extractive_report(paper, metadata, main_figure)
        if not parsed or not parsed.text.strip():
            return self._extractive_report(paper, metadata, main_figure)
        report_figures = (
            main_figure if isinstance(main_figure, list) else ([main_figure] if main_figure else [])
        )
        checkpoint = current_report_checkpoint()
        if checkpoint:
            checkpoint.configure_model(self.config, self.llm)

        material = SourceMaterial.build(parsed, max_shard_chars=self.config.max_chunk_chars)
        if checkpoint:
            checkpoint.publish(chunks_total=len(material.shards), chunks_done=0)

        workers = max(1, self.config.analysis_workers)
        gateway = self._gateway(bounded=True)
        cues = figure_cues(report_figures)
        synthesis = ReportSynthesis(gateway, workers=workers)

        figure_executor: ThreadPoolExecutor | None = None
        figure_futures: dict = {}

        def _on_shard_done(done_count: int, total_count: int) -> None:
            if checkpoint:
                checkpoint.publish(chunks_done=done_count)
            task_progress(
                f"正文抽取与后台看图：已完成正文分片 {done_count}/{total_count}…",
                65 + round(15 * done_count / max(1, total_count)),
            )

        try:
            # Non-blocking background figure branch (方法图解析 + 实验图解读):
            # runs concurrently across Stage 1 extraction & Stage 2 prose writing,
            # joining ONLY before final assembly.
            if report_figures and workers >= 2:
                figure_executor = ThreadPoolExecutor(
                    max_workers=max(1, workers - 1),
                    thread_name_prefix="report-figures",
                )
                for idx, fig in enumerate(report_figures):
                    fut = figure_executor.submit(
                        copy_context().run,
                        read_figure,
                        idx,
                        paper,
                        fig,
                        parsed,
                        gateway,
                    )
                    figure_futures[fut] = idx

            # Foreground critical path: Stage 1 compact dossier -> freeze tables -> Stage 2 sole prose writer.
            dossier = synthesis.extract_dossier(
                paper,
                metadata,
                material,
                parsed,
                figure_cues=cues,
                on_shard_done=_on_shard_done,
            )
            result = synthesis.write_report(
                dossier,
                paper,
                metadata=metadata,
                tables=dossier.tables,
                figure_cues=cues,
                allow_fallback=True,
            )

            # Join background figures ONLY after Stage 2 completes (or run serially when workers == 1).
            if figure_futures:
                task_progress("精读正文已完成，正在汇合后台图示解读…", 86)
                pending = set(figure_futures)
                while pending:
                    task_checkpoint()
                    done, pending = wait(pending, timeout=0.1, return_when=FIRST_COMPLETED)
                    for fut in done:
                        fut.result()
            elif report_figures and workers == 1:
                task_progress("精读正文已完成，正在完成图示解读…", 86)
                for idx, fig in enumerate(report_figures):
                    task_checkpoint()
                    read_figure(idx, paper, fig, parsed, gateway)
        finally:
            if figure_executor is not None:
                # Cancel queued unstarted figures; drain in-flight calls so completed checkpoints persist.
                figure_executor.shutdown(wait=True, cancel_futures=True)

        if checkpoint:
            checkpoint.publish(report_ready=True)
        report = expand_experiment_groups(result.draft, report_figures)
        report = normalize_grouped_source_ids(report)
        report = self._normalize_title(report, paper.title)
        return GeneratedReport(report, result.tables, result.draft, fact_draft=result.fact_draft)

    @staticmethod
    def _normalize_title(report: str, paper_title: str) -> str:
        """Replace a literal prompt placeholder with the verified paper title."""
        lines = report.splitlines()
        for index, line in enumerate(lines):
            if line.strip() == "# 原始英文标题":
                lines[index] = f"# {paper_title}"
                break
        return "\n".join(lines)

    def _chunks(self, text: str) -> list[str]:
        return split_text_preserving_tables(text, self.config.max_chunk_chars)

    def analysis_inputs(self, parsed: ParsedPaper) -> tuple[list[str], list[list[dict]], dict]:
        """Return the bounded shard plan; retained for budget calculators and compatibility."""
        material = SourceMaterial.build(parsed, max_shard_chars=self.config.max_chunk_chars)
        shards = [shard.prompt_text for shard in material.shards] or [""]
        try:
            spans = source_spans(parsed)
            banks = span_batches(spans, len(shards))
        except Exception:
            spans, banks = {}, [[] for _ in shards]
        limit = max(4000, min(self.config.max_chunk_chars, 16000))
        for shard_text, bank in zip(shards, banks):
            table_pages = set(self._table_pages(parsed, shard_text))
            present = {span["source_id"] for span in bank}
            bank.extend(
                span
                for key, span in spans.items()
                if span["page"] in table_pages and key not in present
            )
            retained: list[dict] = []
            size = 0
            for span in sorted(bank, key=lambda s: s["page"] not in table_pages):
                if size + len(span["quote"]) <= limit:
                    retained.append(span)
                    size += len(span["quote"])
            bank[:] = retained
        return shards, banks, spans

    @staticmethod
    def _table_pages(parsed: ParsedPaper, chunk: str) -> list[int]:
        try:
            inventory = source_table_inventory(parsed)
        except Exception:
            return []
        return table_pages_for_text(chunk, inventory)

    def _metadata_text(self, paper: Paper, metadata: VerifiedMetadata) -> str:
        return metadata_text(paper, metadata)

    def _extractive_report(
        self,
        paper: Paper,
        metadata: VerifiedMetadata,
        main_figure: FigureCandidate | list[FigureCandidate] | None,
    ) -> str:
        authors = "、".join(author.name for author in (paper.authors or metadata.authors))
        affiliations = sorted({aff for author in metadata.authors for aff in author.affiliations})
        return f"""# {paper.title}

> 当前未配置 LLM 或未取得全文；以下是可核验的元数据与摘要级报告，不代表完整深度阅读。

| 字段 | 内容 |
|---|---|
| 作者 | {authors} |
| 作者机构 | {'；'.join(affiliations) if affiliations else '未核实'} |
| arXiv 类别 | {', '.join(paper.categories)} |
| 发现来源 | {paper.source_label} |
| 摘要类型 | {'完整摘要' if paper.abstract_kind == 'full' else '摘要预览（待补全）'} |
| arXiv 首次公开 | {paper.published.date().isoformat() if paper.published else '未核实'} |
| arXiv 最近修订 | {paper.updated.date().isoformat() if paper.updated else '未核实'} |
| 会议或期刊 | {metadata.venue or '未核实'} |
| 状态 | {metadata.venue_status} |
| 正式发表日期 | {metadata.publication_date or '未核实'} |
| DOI | {metadata.doi or '未核实'} |
| 链接 | {metadata_link(paper.abs_url)} |
| 元数据来源 | {', '.join(metadata.sources)} |

## 摘要级主要内容

{normalize_space(paper.abstract)}

## 推荐理由

{paper.recommendation_reason or '依据类别、关键词与发布时间完成自动预筛。'}

## 核心方法

当前为摘要级报告，论文的完整方法机制需要取得全文后进一步核实。

## 局限性

- 作者明确陈述：需要配置 LLM 并完成全文分析后提取。
- 分析者推断：当前只有摘要信息，不适合据此判断完整方法和实验局限。
"""
