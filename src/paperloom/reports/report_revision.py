"""Publish an independent revision of a selected local report from saved material."""
from __future__ import annotations

import re
import shutil
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

import httpx
import pymupdf as fitz

from ..papers.models import Paper, ParsedPaper
from ..papers.paper_data import base_id, requested_version
from ..runtime.jobs.task_runtime import supports_task_checkpoints, task_commit, task_checkpoint_data, task_progress, task_warning
from ..runtime.model_access.llm import ProviderError
from ..sources.arxiv_html import complete_raster
from ..sources.pdf_documents import open_document
from ..sources.pdf_pipeline import extract_report_figures
from .synthesis import rewrite_problems
from .reviewed_material import apply_figure_review, apply_publication_review, figure_review_signature, reviewed_material
from .report_attempt import ReportAttempt, figure_record, verified_metadata
from .report_figures import experiment_block, figure_cues, figure_number
from .report_metadata import protect_metadata
from .report_citations import strip_tokens
from .report_checkpoint import ReportCheckpoint, bind_report_checkpoint
from .report_publication import figure_source_pdf, normalize_report_title, prose_from_draft
from .report_store import catalog_lock, explicit_report


def _source_text(folder, page_limit=None):
    """Page texts read from the saved PDF now, by the installed PyMuPDF."""
    pdf = folder / "paper.pdf"
    if not pdf.is_file():
        return None
    try:
        with open_document(pdf) as doc:
            total = len(doc)
            count = min(total, page_limit) if page_limit else total
            pages = [doc[i].get_text() for i in range(count)]
    except (fitz.FileDataError, ValueError) as exc:
        task_warning("本地 PDF", f"无法恢复原文页文本（{type(exc).__name__}）。")
        return None
    return ParsedPaper("\n\n".join(pages), pages, total_pages=total)


def _bound_source(attempt, page_limit):
    """The page texts this copy's citations are located in.

    Attempts saved before page texts were kept read their PDF again; when the
    installed PyMuPDF reads it differently, the copy's citations move to that text.
    """
    parsed = attempt.page_texts()
    if parsed is None and (parsed := _source_text(attempt.folder, page_limit)) is not None:
        if left := attempt.rebind(parsed):
            task_warning("原文出处", f"PDF 文本与生成报告时的读取结果不同，{left} 条出处无法重新定位，修订版中已省略。")
    return parsed


def _republish(attempt, paper, payload, parsed):
    draft, catalogue = attempt.draft(), attempt.tables()
    if draft is None or catalogue is None:
        raise ValueError("这份历史报告没有完整的草稿和表格快照，可选择仅更新排版。")
    figures = attempt.figures()
    prose = prose_from_draft(draft, figures, paper.title)
    corrections = payload.get("finding_revisions", {})
    if corrections:
        prose = "\n\n".join(corrections.get(_finding_key(p), p) for p in prose.split("\n\n"))
    report = attempt.assemble(prose, paper=paper, verified=verified_metadata(payload), figures=figures,
                              tables=catalogue, parsed=parsed, quality=payload.get("report_quality"),
                              errors=payload.get("errors"), payload=payload)
    return _mark_old_fields(report, payload.get("superseded_publication_fields", []))


def _rewrite_from_draft(attempt, paper, payload, clients):
    # Locate the sources first: it may rename the IDs the fact draft and tables name.
    parsed = _bound_source(attempt, payload.get("parsed_pages"))
    fact_draft, catalogue = attempt.fact_draft(), attempt.tables()
    if fact_draft is None or catalogue is None:
        raise ValueError("这份历史报告没有完整的底稿和表格快照，无法执行精读改写。")
    figures = attempt.figures()
    task_progress("正在基于已保存底稿进行精读改写…", 45)
    rewritten = clients.reporter.rewrite_for_readability(
        fact_draft, paper, tables=catalogue, figures=figures, metadata=verified_metadata(payload), parsed=parsed)
    problems = rewrite_problems(fact_draft, rewritten, tables=catalogue, figure_cues=figure_cues(figures))
    if problems:
        raise ValueError(f"精读改写结果不完整（{'；'.join(problems)}），未发布修订副本；原报告保持不变。")
    attempt.save_rewrite(fact_draft, normalize_report_title(rewritten, paper.title))
    payload["report_delivery"] = "readable"
    return _republish(attempt, paper, payload, parsed)


def refresh_metadata(report, paper, previous, verified):
    """Keep unrelated science and mark body paragraphs that quote superseded fields."""
    report = protect_metadata(report, paper, verified)
    obsolete = _changed_fields(previous, verified)
    return _mark_old_fields(report, obsolete)


def _changed_fields(previous, verified):
    return [previous[field] for field in ("doi", "venue", "publication_date")
            if previous.get(field) and previous[field] != getattr(verified, field)]


def _mark_old_fields(report, obsolete):
    body = re.search(r"(?m)^##\s+", report)
    if not body or not obsolete:
        return report
    paragraphs = report[body.start():].split("\n\n")
    notice = "> 出版信息已更新。下段沿用旧记录，引用出版信息时请以文首基本信息为准。"
    for i, paragraph in enumerate(paragraphs):
        plain = re.sub(r"\\([^\w\s])", r"\1", paragraph).casefold()
        if (any(term.casefold() in plain for term in obsolete)
                and not paragraph.startswith(("|", "#", "<!--", "![", "> 出版信息已更新"))
                and not (i and paragraphs[i - 1] == notice)):
            paragraphs[i] = notice + "\n\n" + paragraph
    return report[:body.start()] + "\n\n".join(paragraphs)


def _finding_key(paragraph):
    return re.sub(r"\s+", "", re.sub(r"\[\d+\]\(paper\.pdf#page=\d+\)", "", strip_tokens(paragraph)))


def _retain_used_citations(attempt, report, payload):
    evidence = attempt.evidence()
    citations = evidence.get("citations") or []
    references = {(int(n), int(page)) for n, page in re.findall(r"\[(\d+)\]\(paper\.pdf#page=(\d+)\)", report)}
    kept = [c for c in citations if (c["id"], c["page"]) in references]
    if len(kept) == len(citations) or evidence.get("scope") != "source_location_only":
        return
    evidence.update(citations=kept, validated_citations=len(kept), cited_pages=sorted({c["page"] for c in kept}),
                    status="located" if kept else "unavailable")
    if "source_spans" in evidence:
        evidence["source_spans"]["cited"] = sum("source_id" in c for c in kept)
    attempt.save_evidence(evidence, payload)


def _review_findings(report, draft, number, figures, llm, corrections):
    """Review only shared findings depending on this figure, including legacy draft groups."""
    legacy = {}
    for group in re.finditer(r"(?ms)^:::实验图组[ \t]+([\d ,，、]+)\s*\n(.*?)^:::", draft):
        members = set(map(int, re.findall(r"\d+", group[1])))
        finding = re.search(r"(?m)^共同结论[：:]\s*(.+)$", group[2])
        if finding and len(members) > 1:
            key = re.split(r"\[\[", finding[1])[0].strip()
            if key:
                legacy[key] = members

    visible = {figure_number(f): f.explanation for f in figures}
    def review(paragraph, members):
        if number not in members:
            return paragraph
        readings = "\n".join(f"图 {n}：{visible.get(n) or '解读不可用'}" for n in sorted(members))
        if all(visible.get(n) for n in members):
            try:
                answer = llm.chat("核对跨图结论是否仍受所有相关图解支持。仅回复 KEEP 或 REVIEW。",
                                  f"图解：\n{readings}\n已有结论：\n{paragraph}")
            except (ValueError, RuntimeError, httpx.HTTPError, ProviderError) as exc:
                task_warning("跨图结论", f"核对未完成（{type(exc).__name__}）。")
            else:
                if answer.strip() == "KEEP":
                    return paragraph
        revised = "跨图结论待复核，请结合" + "、".join(f"图 {n}" for n in sorted(members)) + "下方更新后的解读阅读。"
        corrections[_finding_key(paragraph)] = revised
        return revised

    # Preserve every figure block byte for byte while locating body paragraphs.
    parts = re.split(r"(<!-- experiment-figure:\d+ -->.*?<!-- /experiment-figure -->|"
                     r"<!-- experiment-finding:[\d,]+ -->.*?<!-- /experiment-finding -->)", report, flags=re.S)
    for index, part in enumerate(parts):
        if part.startswith("<!-- experiment-figure:"):
            continue
        group = re.fullmatch(r"(<!-- experiment-finding:([\d,]+) -->\s*)(.*?)(\s*<!-- /experiment-finding -->)", part, re.S)
        if group:
            parts[index] = group[1] + review(group[3], set(map(int, group[2].split(",")))) + group[4]
            continue
        paragraphs = part.split("\n\n")
        for i, p in enumerate(paragraphs):
            if not p.strip() or p.lstrip().startswith(("#", "|", "![", "<", ">")):
                continue
            members = set()
            for refs in re.finditer(r"(?:Figures?|Figs?\.?|图)\s*(\d+(?:\s*(?:[,，、和与及&–—-]|and)\s*\d+)*)", p, re.I):
                members.update(map(int, re.findall(r"\d+", refs[1])))
            members.update(next((ns for key, ns in legacy.items() if key in p), set()))
            if len(members) > 1:
                paragraphs[i] = review(p, members)
        parts[index] = "\n\n".join(paragraphs)
    return "".join(parts)


def _revise_figure(attempt, report, paper, number, clients, corrections, readings):
    folder = attempt.folder
    rows, figures = attempt.figure_rows("experiment")
    matches = [i for i, f in enumerate(figures) if figure_number(f) == number]
    pattern = re.compile(rf"<!-- experiment-figure:{number} -->.*?<!-- /experiment-figure -->", re.S)
    if len(matches) != 1 or len(pattern.findall(report)) != 1:
        raise ValueError(f"此报告没有可独立更新的实验图 {number}。")
    index = matches[0]
    figure = figures[index]
    pdf = folder / "paper.pdf"
    if pdf.is_file():
        with TemporaryDirectory(dir=folder) as tmp:
            try:
                crops = extract_report_figures(pdf, Path(tmp), max_pages=max(60, figure.page), only_number=number)
            except (fitz.FileDataError, ValueError) as exc:
                task_warning("实验图裁取", f"无法从保存的 PDF 重新裁图（{type(exc).__name__}）。")
                crops = []
            crop = next((f for f in crops if figure_number(f) == number and f.image_available), None)
            if crop:
                figure.path = folder / f"experiment-figure-{number:02d}-pdf{crop.path.suffix}"
                shutil.copyfile(crop.path, figure.path)
                figure.kind, figure.page, figure.image_available = crop.kind, crop.page, True
    # Without a new crop the saved image stays, as long as it can still be shown in full.
    if figure.image_available and (figure.path.suffix.lower() == ".svg"
                                   or not complete_raster(figure.path.read_bytes())):
        figure.image_available = False
    old_explanation = figure.explanation
    apply_figure_review(figure, readings)
    checked = figure.review_signature or rows[index].get("review_signature")
    reuse = checked and figure.image_available and checked == figure_review_signature(figure)
    if not reuse:
        figure.review_signature = ""
        rows[index].pop("review_signature", None)
        clients.reporter.explain_figure(number, paper, figure, _source_text(folder))
    rows[index].update(figure_record(figure))
    attempt.save_figure_rows("experiment", rows)
    pdf_url = figure_source_pdf(folder, paper)
    report = pattern.sub(lambda _: experiment_block(figure, number, pdf_url=pdf_url), report, count=1)
    if reuse and figure.explanation == old_explanation:
        return report
    return _review_findings(report, attempt.draft() or "", number, figures, clients.llm, corrections)


def revise_report(output_root, config, clients, arxiv_id, report_id, stage, revision_id, revision_date, figure=0,
                  *, resume=None):
    """Build outside the catalog and expose a completed directory in a single rename."""
    root = Path(output_root).resolve()
    record = explicit_report(root, base_id(arxiv_id), report_id)
    if not record or (requested_version(arxiv_id) and requested_version(arxiv_id) != record.paper.get("version")):
        raise ValueError("找不到指定版本的本地报告")
    if not re.fullmatch(r"[a-f0-9]{12}", revision_id) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", revision_date):
        raise ValueError("无效的报告修订标识")
    published = ReportAttempt(root / revision_date / "reports" / f"revision-{revision_id}")
    dest = published.folder
    if (saved := published.metadata()) is not None:
        if saved.get("revision_of") != report_id:
            raise ValueError("本地报告修订标识已被使用")
        return published.report_path
    payload = record.metadata
    paper = Paper.from_dict(record.paper)
    task_checkpoint_data("paper", record.paper)
    task_progress("正在读取选定报告的本地材料…", 15)
    staging = root / ".jobs"
    staging.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=staging, prefix="revision-") as tmp:
        folder = Path(tmp) / "report"
        shutil.copytree(record.metadata_path.parent, folder)
        attempt = ReportAttempt(folder)
        report = attempt.markdown()
        if stage == "metadata":
            verified = clients.verifier.verify(paper)
            if not {"OpenAlex", "Semantic Scholar", "Crossref"}.intersection(verified.sources):
                raise ValueError("未取得可核对的外部记录，请稍后重试。")
            previous = payload.get("verified", {})
            review = reviewed_material(root, paper).get("publication")
            if apply_publication_review(verified, review):
                payload["publication_review"] = review
            else:
                payload.pop("publication_review", None)
            report = refresh_metadata(report, paper, previous, verified)
            obsolete = [*payload.get("superseded_publication_fields", []), *_changed_fields(previous, verified)]
            payload["superseded_publication_fields"] = list(dict.fromkeys(obsolete))
            payload["verified"] = verified.to_dict()
        elif stage == "figure":
            task_progress(f"正在重新裁取并解读实验图 {figure}…", 35)
            report = _revise_figure(attempt, report, paper, figure, clients, payload.setdefault("finding_revisions", {}),
                                    reviewed_material(root, paper).get("figures", {}))
            _retain_used_citations(attempt, report, payload)
        elif stage == "publish":
            report = _republish(attempt, paper, payload, _bound_source(attempt, payload.get("parsed_pages")))
        elif stage == "rewrite":
            checkpoint = (ReportCheckpoint(root, config, paper, resume, revision=True)
                          if supports_task_checkpoints() else None)
            with bind_report_checkpoint(checkpoint):
                report = _rewrite_from_draft(attempt, paper, payload, clients)
            payload.pop("review_model", None)
            payload["model"] = config.llm.model
        elif stage != "render":
            raise ValueError("未知的局部更新范围")
        now = datetime.now(ZoneInfo(config.timezone))
        payload.update(generated_at=now.isoformat(), revision_of=report_id, revision_stage=stage)
        rid = (dest / "report.html").relative_to(root).as_posix()
        task_progress("正在保存修订后的本地报告…", 88)
        attempt.save(report, paper, payload, rid, write_markdown=stage != "render")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with task_commit(), catalog_lock(root):
            if not record.metadata_path.is_file():
                raise ValueError("原报告已删除，请刷新报告库")
            folder.rename(dest)
    return published.report_path
