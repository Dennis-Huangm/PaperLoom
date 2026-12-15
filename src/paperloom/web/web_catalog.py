from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from collections.abc import Collection
from pathlib import Path, PurePosixPath
from typing import Any

from ..runtime.artifacts import artifact_url, result_artifact_url
from ..config import AppConfig
from ..papers.storage import read_recommendations
from ..utils import read_json
from ..papers.library import PaperLibraryStore
from ..papers.feedback import FeedbackStore
from ..papers.paper_data import base_id
from ..reports.report_store import (
    catalog_order,
    deletion_token,
    html_reports,
    iter_report_records,
    preferred_html_reports,
    preferred_report_index,
    quality_rank,
)
from ..reports.report_visits import ReportVisitStore, report_visit_key
from ..versions.version_sync import STEP_LABELS, STATUS_LABELS
from ..versions.version_catalog import tracking_snapshot


DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
REPORT_SORT_OPTIONS = (
    ("opened_desc", "最近打开"),
    ("importance_desc", "重要程度：从高到低"),
    ("added_desc", "报告生成时间：从新到旧"),
    ("added_asc", "报告生成时间：从旧到新"),
    ("published_desc", "论文发表时间：从新到旧"),
    ("published_asc", "论文发表时间：从旧到新"),
)


def _catalog_datetime(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


def sort_report_library(reports: list[dict[str, Any]], order: str) -> list[dict[str, Any]]:
    """Keep unknown dates last in both directions, with deterministic ties."""
    if order == "importance_desc":
        return sorted(sort_report_library(reports, "opened_desc"),
                      key=lambda item: item.get("rating", 0), reverse=True)
    if order == "opened_desc":
        # Use the latest report generation for unopened papers and tied visits.
        by_generation = sort_report_library(reports, "added_desc")
        dated = [(item, _catalog_datetime(item.get("last_opened_at"))) for item in by_generation]
        opened = [(item, date) for item, date in dated if date is not None]
        opened.sort(key=lambda pair: pair[1], reverse=True)
        return [item for item, _ in opened] + [item for item, date in dated if date is None]
    field = "published_at" if order.startswith("published_") else "latest_generated_at"
    dated = [(item, _catalog_datetime(item.get(field))) for item in reports]
    known = [(item, date) for item, date in dated if date is not None]
    known.sort(key=lambda pair: (pair[1], pair[0]["report_id"]), reverse=not order.endswith("_asc"))
    unknown = sorted((item for item, date in dated if date is None), key=lambda item: item["report_id"])
    return [item for item, _ in known] + unknown


def _safe_json(path: Path, default: Any) -> Any:
    """Treat one damaged artifact as missing instead of breaking the catalog."""
    try:
        return read_json(path, default)
    except (OSError, json.JSONDecodeError):
        return default


def output_root_for(config: AppConfig, project_root: Path) -> Path:
    output = Path(config.output_dir)
    return output if output.is_absolute() else project_root / output






def _dated_directories(output_root: Path, *, newest_first: bool = True) -> list[Path]:
    if not output_root.exists():
        return []
    return sorted(
        (
            path
            for path in output_root.iterdir()
            if path.is_dir() and DATE_DIR_RE.fullmatch(path.name)
        ),
        key=lambda path: path.name,
        reverse=newest_first,
    )


def recommendations_for_date(
    output_root: Path, date_label: str, profile_id: str = ""
) -> list[dict[str, Any]]:
    if not DATE_DIR_RE.fullmatch(date_label):
        return []
    return read_recommendations(output_root, date_label, profile_id)


def latest_recommendations(
    output_root: Path, profile_id: str = ""
) -> tuple[str | None, list[dict[str, Any]]]:
    for date_dir in _dated_directories(output_root):
        recommendations = recommendations_for_date(output_root, date_dir.name, profile_id)
        if recommendations:
            return date_dir.name, recommendations
    return None, []


def recommendation_history(
    output_root: Path, profile_id: str = ""
) -> list[dict[str, Any]]:
    history, _, _ = recommendation_snapshot(output_root, profile_id)
    return history


def recommendation_snapshot(
    output_root: Path, profile_id: str = "", requested_date: str = ""
) -> tuple[list[dict[str, Any]], str | None, list[dict[str, Any]]]:
    """Load recommendation history and selected day's items in a single pass."""
    history: list[dict[str, Any]] = []
    selected_date: str | None = requested_date or None
    selected_items: list[dict[str, Any]] = []
    for date_dir in _dated_directories(output_root):
        recommendations = recommendations_for_date(output_root, date_dir.name, profile_id)
        if recommendations:
            history.append({"date": date_dir.name, "count": len(recommendations)})
            if requested_date:
                if date_dir.name == requested_date:
                    selected_items = recommendations
            elif selected_date is None:
                selected_date = date_dir.name
                selected_items = recommendations
    return history, selected_date, selected_items


def preferred_report_urls(
    output_root: Path,
    profile_id: str,
    paper_keys: set[tuple[str, Any]],
    *,
    records=None,
) -> dict[tuple[str, Any], str]:
    """Resolve preferred HTML report URLs only for the requested (arxiv_id, version) keys."""
    if not paper_keys or not output_root.exists():
        return {}
    source = iter_report_records(output_root, catalog=True) if records is None else records
    chosen = preferred_html_reports(source, profile_id, paper_keys)
    resolved_root = output_root.resolve()
    urls: dict[tuple[str, Any], str] = {}
    for key, report in chosen.items():
        url = artifact_url(report["report_path"], output_root, _resolved_root=resolved_root)
        if url:
            urls[key] = url
    return urls


def report_library(output_root: Path, *, records=None) -> list[dict[str, Any]]:
    reports: list[dict[str, Any]] = []
    if not output_root.exists():
        return reports
    resolved_root = output_root.resolve()
    visits = ReportVisitStore(output_root).snapshot()
    for record in html_reports(output_root) if records is None else records:
        metadata_path = record.metadata_path
        payload = record.metadata
        paper = record.paper
        verified = payload.get("verified") or {}
        report_path = record.html_path
        published_at = _catalog_datetime(paper.get("published"))
        pdf_url = (
            artifact_url(record.pdf_path, output_root, _resolved_root=resolved_root)
            if record.pdf_path.is_file()
            else None
        )
        public_pdf_url = None
        if paper.get("arxiv_id"):
            arxiv_id = str(paper["arxiv_id"])
            revision = f"v{paper['version']}" if paper.get("version") else arxiv_id[len(base_id(arxiv_id)):]
            public_pdf_url = f"https://arxiv.org/pdf/{base_id(arxiv_id)}{revision}"
        try:
            report_stat = report_path.stat()
        except OSError:
            continue
        reports.append(
            {
                "date": record.date,
                "folder": metadata_path.parent.name,
                "arxiv_id": paper.get("arxiv_id", ""),
                "version": paper.get("version"),
                "profile_id": payload.get("profile_id", ""),
                "profile_name": payload.get("profile_name", ""),
                "report_quality": payload.get("report_quality", "unknown"),
                "report_delivery": payload.get("report_delivery"),
                "evidence": payload.get("evidence") or {},
                "model": payload.get("model", ""),
                "errors": payload.get("errors") or [],
                "parsed_pages": payload.get("parsed_pages"),
                "generated_at": payload.get("generated_at", ""),
                "published_at": published_at.isoformat() if published_at else "",
                "last_opened_at": visits.get(report_visit_key(
                    str(paper.get("arxiv_id") or ""), record.report_id), ""),
                "title": paper.get("title", metadata_path.parent.name),
                "authors": [
                    item.get("name", "") for item in (paper.get("authors") or [])
                ],
                "venue": verified.get("venue") or "会议/期刊未核实",
                "venue_status": verified.get("venue_status", "unverified"),
                "report_url": artifact_url(report_path, output_root, _resolved_root=resolved_root),
                "pdf_url": pdf_url or public_pdf_url,
                "public_pdf_url": public_pdf_url,
                "report_id": record.report_id,
                "report_mtime_ns": report_stat.st_mtime_ns,
                "updated_at": datetime.fromtimestamp(
                    report_stat.st_mtime
                ).isoformat(timespec="minutes"),
                "metadata_path": metadata_path,
                "report_path": report_path,
                "pdf_path": record.pdf_path,
            }
        )
    reports.sort(key=catalog_order, reverse=True)
    return reports


def grouped_report_library(reports: list[dict[str, Any]],
                           profile_names: dict[str, str] | None = None, *,
                           deleted_profiles: set[str] | None = None, incomplete_attempts=None,
                           in_use: Collection[str] = ()) -> list[dict[str, Any]]:
    """Show one best available report for each arXiv ID with all known directions.

    ``in_use`` holds the report folders a reading session or comparison names (see
    ``reports_in_use``); clearing a paper's history keeps them.
    """
    names = profile_names or {}
    hidden = deleted_profiles or set()
    by_id: dict[str, list[dict[str, Any]]] = {}
    for report in reports:
        if str(report.get("profile_id") or "") in hidden:
            continue
        arxiv_id = base_id(str(report.get("arxiv_id") or ""))
        by_id.setdefault(arxiv_id or report["report_id"], []).append(report)

    grouped = []
    for arxiv_id, attempts in by_id.items():
        def rank(item: dict[str, Any]) -> tuple[int, int, int]:
            try:
                version = int(item.get("version") or 0)
            except (TypeError, ValueError):
                version = 0
            mtime_ns = item.get("report_mtime_ns")
            if mtime_ns is None:
                try:
                    mtime_ns = item["report_path"].stat().st_mtime_ns
                except OSError:
                    mtime_ns = 0
            return (version, quality_rank(item), mtime_ns)

        chosen = max(attempts, key=rank).copy()
        directions: dict[str, str] = {}
        for attempt in attempts:
            profile_id = str(attempt.get("profile_id") or "")
            direction_id = profile_id or "__legacy__"
            directions.setdefault(direction_id,
                                  names.get(profile_id) or attempt.get("profile_name")
                                  or (profile_id if profile_id else "历史报告"))
        chosen["arxiv_id"] = base_id(str(chosen.get("arxiv_id") or ""))
        chosen["directions"] = [
            {"id": direction_id, "name": direction_name}
            for direction_id, direction_name in sorted(directions.items(), key=lambda item: item[1].casefold())
        ]
        chosen["attempt_ids"] = [item["report_id"] for item in attempts]
        if incomplete_attempts:
            chosen["attempt_ids"].extend(incomplete_attempts.get(arxiv_id, ()))
        chosen["delete_token"] = deletion_token(chosen["attempt_ids"])
        chosen["report_count"] = len(attempts)
        # Clearing the history keeps what backups keep: per research direction the report
        # the library shows and its most complete report of any version, so an abstract
        # fallback never displaces the only full report, plus every report a conversation
        # still names. Other attempts go, unfinished ones included.
        kept: dict[str, str] = {}
        for direction_id in dict.fromkeys(str(item.get("profile_id") or "") for item in attempts):
            own = [item for item in attempts if str(item.get("profile_id") or "") == direction_id]
            kept[max(own, key=rank)["report_id"]] = "direction"
            kept.setdefault(max(own, key=lambda item: (quality_rank(item), rank(item)))["report_id"], "complete")
        for rid in chosen["attempt_ids"]:
            if PurePosixPath(rid).parent.as_posix() in in_use:
                kept.setdefault(rid, "in_use")
        kept[chosen["report_id"]] = "default"
        chosen["history_ids"] = [rid for rid in chosen["attempt_ids"] if rid not in kept]
        chosen["history_token"] = deletion_token(chosen["history_ids"]) if chosen["history_ids"] else ""
        history = []
        for attempt in attempts:
            generated = _catalog_datetime(attempt.get("generated_at"))
            history.append({
                "generated": generated or _catalog_datetime(attempt["date"]),
                "label": generated.isoformat(" ", timespec="seconds") if generated else attempt["date"],
                "direction": directions[str(attempt.get("profile_id") or "__legacy__")],
                "version": attempt.get("version"),
                "model": attempt.get("model"),
                "url": attempt["report_url"],
                "is_default": attempt["report_id"] == chosen["report_id"],
                "kept": kept.get(attempt["report_id"], ""),
            })
        history.sort(key=lambda entry: entry["generated"] or datetime.min.replace(tzinfo=timezone.utc),
                     reverse=True)
        chosen["history"] = history
        latest = history[0]["generated"]
        chosen["latest_generated_at"] = latest.isoformat() if latest else ""
        if not chosen.get("published_at"):
            chosen["published_at"] = next((attempt["published_at"] for attempt in attempts
                                           if attempt.get("published_at")), "")
        grouped.append(chosen)
    grouped.sort(key=catalog_order, reverse=True)
    return grouped


def weekly_library(output_root: Path, profile_id: str = "") -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    resolved_root = output_root.resolve()
    for metadata_path in output_root.glob("weekly/*/metadata.json"):
        payload = _safe_json(metadata_path, {}) or {}
        if not isinstance(payload, dict):
            continue
        if profile_id and payload.get("profile_id") not in {"", profile_id}:
            continue
        report_path = metadata_path.parent / "report.html"
        try:
            report_mtime = report_path.stat().st_mtime
        except OSError:
            continue
        report_url = artifact_url(report_path, output_root, _resolved_root=resolved_root)
        if report_url:
            report_url = f"{report_url}?v={int(report_mtime)}"
        items.append(
            {
                "week_id": payload.get("week_id") or metadata_path.parent.name,
                "profile_name": payload.get("profile_name") or "默认方向",
                "paper_count": payload.get("paper_count", 0),
                "activity_counts": payload.get("activity_counts") or {},
                "includes_personal_notes": payload.get("includes_personal_notes", False),
                "generated_at": payload.get("generated_at", ""),
                "report_url": report_url,
            }
        )
    items.sort(key=lambda item: (item["week_id"], item["generated_at"]), reverse=True)
    return items


def version_tracking_data(output_root: Path, profile_id: str) -> dict[str, Any]:
    """Add browser links and labels to the shared material snapshot."""
    tracking = tracking_snapshot(output_root, profile_id)
    resolved_root = output_root.resolve()
    items = tracking["items"]
    for item in items:
        if "sync_report_path" in item:
            item["sync_url"] = artifact_url(item.pop("sync_report_path"), output_root, _resolved_root=resolved_root)
            item["sync_status"] = STATUS_LABELS.get(item["sync_status"], "尚未同步")
            item["sync_steps"] = [
                {"label": STEP_LABELS.get(step["name"], step["name"]),
                 "status": STATUS_LABELS.get(step["status"], "待处理"), "error": step["error"]}
                for step in item["sync_steps"]]
    events: list[dict[str, Any]] = []
    for item in items:
        for event in item.get("events") or []:
            raw_report_path = str(event.get("report_path") or "")
            report_path = Path(raw_report_path) if raw_report_path else None
            events.append(
                {
                    **event,
                    "arxiv_id": item.get("arxiv_id"),
                    "title": item.get("title"),
                    "report_url": (
                        artifact_url(report_path, output_root, _resolved_root=resolved_root)
                        if report_path and report_path.is_file()
                        else None
                    ),
                }
            )
    events.sort(key=lambda item: item.get("detected_at", ""), reverse=True)
    items.sort(key=lambda item: item.get("title", "").casefold())
    return {**tracking, "events": events}


def citation_library(output_root: Path, profile_id: str | None = None) -> list[dict[str, Any]]:
    from ..related_work.graph_store import active_graph_path, read_graph
    items = []
    resolved_root = output_root.resolve()
    for folder in (output_root / "citations").glob("*"):
        if not folder.is_dir():
            continue
        try:
            graph_path = active_graph_path(folder)
            graph = read_graph(graph_path)
        except (OSError, ValueError, TypeError):
            continue
        if profile_id is not None and graph.get('profile_id', '') != profile_id:
            # Old folders encoded their direction in their name.
            if graph.get('schema_version') == 2 or not folder.name.endswith('-' + (profile_id or 'default')):
                continue
        report_path = graph_path.with_name('index.html')
        try:
            report_mtime = report_path.stat().st_mtime
        except OSError:
            continue
        items.append({'arxiv_id': graph.get('arxiv_id') or folder.name,
                      'title': graph['seed'].get('title') or folder.name,
                      'profile_name': graph.get('profile_name') or '历史方向',
                      'reference_count': len(graph.get('references') or []),
                      'citation_count': len(graph.get('citations') or []),
                      'similar_count': len(graph.get('similar') or []),
                      'node_count': len(graph['nodes']), 'status': graph.get('status', 'legacy'),
                      'report_url': artifact_url(report_path, output_root, _resolved_root=resolved_root),
                      'updated_at': graph.get('generated_at') or datetime.fromtimestamp(report_mtime).isoformat(timespec='minutes')})
    items.sort(key=lambda item: item['updated_at'], reverse=True)
    return items
