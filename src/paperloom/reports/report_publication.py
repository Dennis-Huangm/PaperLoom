"""Assemble a reading report from independently owned content.

Outline edits receive prose and placement slots, never experimental matrices.
Metadata has one writer. Tables are assembled from their frozen catalogue only
after prose editing. Optional PDF links are bound against available source text.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re

import fitz

from ..papers.models import FigureCandidate, Paper, ParsedPaper, VerifiedMetadata
from ..papers.paper_data import versioned
from ..runtime.jobs.task_runtime import task_checkpoint, task_warning
from ..sources.source_spans import source_table_inventory
from ..utils import atomic_write_text, read_json, write_json
from .render import render_report
from .report_checkpoint import CheckpointWriteError
from .report_citations import attach_citations, strip_tokens, unavailable_citations
from .report_figures import figure_number, figure_reading, render_experiment_figures
from .report_metadata import protect_metadata
from .report_store import catalog_lock
from .synthesis import REPORT_SECTION_ORDER
from .tables import ReportTables
from .tables.placement import destination
from .tables.table_markdown import normalize_table_separators, normalize_table_titles


def figure_record(figure):
    row = {"filename": figure.path.name, "page": figure.page, "caption": figure.caption,
           "source": figure.kind, "explanation": figure.explanation,
           "explanation_basis": figure.explanation_basis or "unavailable"}
    if figure.role == "experiment":
        row.update(section=figure.section, image_available=figure.image_available,
                   filename=figure.path.name if figure.image_available else None)
        if figure.review_signature:
            row["review_signature"] = figure.review_signature
    return row


def saved_figures(folder, role):
    rows = read_json(folder / f"{role}-figures.json", [])
    figures = []
    for row in rows:
        filename = row.get("filename")
        if filename and Path(filename).name != filename:
            raise ValueError("图像清单中的文件名无效")
        path = folder / (filename or "missing.png")
        figures.append(FigureCandidate(path, row["page"], row.get("caption", ""), role=role,
                        section=row.get("section", ""), kind=row.get("source", "embedded"),
                        image_available=bool(filename and path.is_file() and row.get("image_available", True)),
                        explanation=row.get("explanation", ""), explanation_basis=row.get("explanation_basis", ""),
                        review_signature=row.get("review_signature", "")))
    return rows, figures


def save_report_files(folder, report, paper, payload, report_id, *, catalog_root=None, write_markdown=True):
    """Write the readable files first. Metadata makes a full attempt visible to the catalog."""
    if write_markdown:
        atomic_write_text(folder / "report.md", report)
    render_report(report, folder / "report.html", paper.title, paper.arxiv_id,
                  profile_id=payload.get("profile_id") or "", report_id=report_id)
    if catalog_root is None:
        write_json(folder / "metadata.json", payload)  # revision is still in its staging directory
    else:
        with catalog_lock(catalog_root):
            task_checkpoint()
            write_json(folder / "metadata.json", payload)


def normalize_report_title(report: str, paper_title: str) -> str:
    """Replace a literal prompt placeholder with the verified paper title."""
    lines = report.splitlines()
    for index, line in enumerate(lines):
        if line.strip() == "# 原始英文标题":
            lines[index] = f"# {paper_title}"
            break
    return "\n".join(lines)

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
    markdown_text = normalize_table_separators(markdown_text)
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


@dataclass(frozen=True)
class GeneratedReport:
    """Composed Markdown and its recoverable inputs before publication."""
    text: str
    tables: ReportTables | None = None
    draft: str = ""
    fact_draft: str = ""
    used_fallback: bool = False


@dataclass(frozen=True)
class ReportPublisher:
    """Finalize fresh and restored prose with the same figures, metadata and frozen cells."""
    paper: Paper
    metadata: VerifiedMetadata
    figures: list[FigureCandidate]
    tables: ReportTables | None

    def prepare(self, report: str) -> str:
        try:
            prose = self.tables.prose(report) if self.tables is not None else report
            prose = finalize_report_structure(prose, self.figures)
            prose = protect_metadata(prose, self.paper, self.metadata)
            result = self.tables.render(prose) if self.tables is not None else prose
            if self.tables is None or self.tables.data_intact(result):
                return result
            task_warning("报告排版", "表格展示未能保留全部数据，已采用原表。")
        except (CheckpointWriteError, OSError):
            raise
        except Exception as exc:
            task_warning("报告排版", f"已回退到草稿排版（{type(exc).__name__}）。")
        # A table/layout fallback still needs to resolve the experiment slots.
        fallback = self.tables.fallback_report(report) if self.tables is not None else report
        fallback = render_experiment_figures(fallback, self.figures)
        return protect_metadata(fallback, self.paper, self.metadata)

    def assemble(self, report: str, parsed: ParsedPaper | None, paper_dir: Path, report_quality: str) -> tuple[str, dict]:
        report = self.prepare(report)
        unlinked_report = report
        try:
            report, evidence = attach_citations(
                report, parsed, pdf_available=(paper_dir / "paper.pdf").is_file(), full_report=report_quality == "full",
            )
            if self.tables is not None and not self.tables.data_intact(report):
                report = strip_tokens(unlinked_report)
                evidence = unavailable_citations()
        except (CheckpointWriteError, OSError):
            raise
        except Exception as exc:
            report = strip_tokens(unlinked_report)
            evidence = unavailable_citations()
            task_warning("出处绑定", f"已保留正文，引用定位不可用（{type(exc).__name__}）。")
        pdf_url = figure_source_pdf(paper_dir, self.paper)
        report = restore_figure_source_links(report, self.figures, pdf_url)
        try:
            visual = [item for item in source_table_inventory(parsed) if item.get('kind') == 'visual']
            report, _ = present_source_pages(report, {'visual': visual}, paper_dir / 'paper.pdf')
        except (CheckpointWriteError, OSError):
            raise
        except Exception as exc:
            task_warning("原表页面", f"原表页面展示不可用（{type(exc).__name__}）。")
        return report, evidence


def figure_source_pdf(folder, paper):
    if (folder / "paper.pdf").is_file():
        return "paper.pdf"
    return versioned(paper).pdf_url or f"https://arxiv.org/pdf/{paper.arxiv_id}"


def restore_figure_source_links(report, figures, pdf_url):
    # The citation binder strips untrusted model-written page fragments.
    # Restore only the source destinations of our own numbered figure blocks.
    pages = {figure_number(f): f.page for f in figures if f.role == "experiment"}
    def restore_source(match):
        page = pages.get(int(match[1]))
        if not page:
            return match[0].replace("[查看论文原文](paper.pdf)", f"[查看论文原文]({pdf_url})")
        return re.sub(rf"\[查看原文第 {page} 页\]\(paper\.pdf(?:#page={page})?\)",
                      lambda _: f"[查看原文第 {page} 页]({pdf_url}#page={page})", match[0])
    return re.sub(r"<!-- experiment-figure:(\d+) -->.*?<!-- /experiment-figure -->", restore_source, report, flags=re.S)


def present_source_pages(report: str, coverage: dict, pdf_path: Path) -> tuple[str, list[dict]]:
    """Show visual examples / unavailable matrices beside their discussion.

    Full physical pages deliberately preserve image/text relationships without
    inferring table boundaries from PDF reading order. Tables sharing a page use
    one expandable image. This never claims that a source image is a verified
    numeric transcription.
    """
    items = coverage.get('visual', []) + coverage.get('missing', [])
    if not items or not pdf_path.is_file():
        return report, []
    grouped: dict[int, list[dict]] = {}
    for item in items:
        grouped.setdefault(item['page'], []).append(item)
    displays = []
    with fitz.open(pdf_path) as pdf:
        for page, entries in grouped.items():
            if not 1 <= page <= len(pdf):
                continue
            marker = f'<!-- paperloom-source-page:{page} -->'
            if marker in report:
                continue
            filename = f'source-table-page-{page:03d}.png'
            pdf[page - 1].get_pixmap(matrix=fitz.Matrix(1.7, 1.7), alpha=False).save(pdf_path.with_name(filename))
            names = '、'.join(f'Table {item["number"]}' for item in entries)
            kind = '定性示例' if all(item.get('kind') == 'visual' for item in entries) else '原文表格'
            anchors = '\n'.join(f'<a id="paper-table-{item["number"]}-source"></a>' for item in entries)
            block = (f'{marker}\n{anchors}\n\n<details class="report-table-details">\n'
                     f'<summary>{kind}（{names}）</summary>\n\n'
                     f'![{names} 原文第 {page} 页]({filename})\n\n'
                     f'[打开原文第 {page} 页](paper.pdf#page={page})\n\n</details>\n')
            first = entries[0]
            report, position, _ = destination(report, first['number'], first['title'])
            report = report[:position].rstrip() + '\n\n' + block + '\n' + report[position:]
            displays.append({'page': page, 'numbers': [item['number'] for item in entries],
                             'kind': 'source_page', 'image': filename})
    return report, displays
