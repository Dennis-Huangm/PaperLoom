"""Tracked local reports, their versions and sync steps, shared by checks, views and plans."""
from pathlib import Path
from collections.abc import Collection

from ..papers.feedback import FeedbackStore
from ..papers.paper_data import base_id
from ..reports.report_store import html_reports, profile_matches


REPORT_SOURCE = "本地报告"
STATUS_LABELS = {"outdated": "待更新", "unknown": "待核实", "current": "已是最新", "absent": "未收录"}


def is_tracked(item: dict) -> bool:
    return REPORT_SOURCE in item.get("sources", [])


def local_sources(root: Path, profile_id: str, *, dismissed: dict | None = None) -> dict[str, dict]:
    sources: dict[str, dict] = {}
    if dismissed is None:
        dismissed = FeedbackStore(root, profile_id).all()
    for record in html_reports(root):
        aid = base_id(str(record.paper.get("arxiv_id") or ""))
        if not aid or aid in dismissed or not profile_matches(record.metadata, profile_id):
            continue
        item = sources.setdefault(aid, {"arxiv_id": aid, "title": record.paper.get("title") or aid,
                                       "sources": [REPORT_SOURCE]})
        version = int(record.paper.get("version") or 0)
        item["report_version"] = max(item.get("report_version", 0), version)
        if record.pdf_path.is_file():
            item["local_version"] = max(item.get("local_version", 0), version)
    return sources


def report_status(item: dict) -> str:
    if not is_tracked(item):
        return "absent"
    latest, version = int(item.get("latest_version") or 0), int(item.get("report_version") or 0)
    if not latest or not version or item.get("check_error"):
        return "unknown"
    return "outdated" if version < latest else "current"


def active_steps(options: dict) -> set[str]:
    """Sync steps that decide an operation's outcome: download and library, plus a requested report.

    Records written before Zotero and Obsidian were removed may still list those export steps.
    """
    return {"download", "library"} | ({"report"} if options.get("report") else set())


def update_options(item: dict) -> dict[str, bool]:
    return {"report": report_status(item) == "outdated"}


def automatic_options(options: dict[str, bool], *, report: bool,
                      attempted_targets: Collection[str]) -> dict[str, bool]:
    return {"report": options["report"] and report and "report" not in attempted_targets}


def describe(item: dict) -> dict:
    status = report_status(item)
    return {**item, "report_status": status, "outdated": status == "outdated", "unknown": status == "unknown"}
