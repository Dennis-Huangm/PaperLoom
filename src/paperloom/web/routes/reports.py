"""reports page adapters."""
from __future__ import annotations

from ...config import AppConfig
from ...profiles.profiles import ProfileManager
from ...runtime.jobs.manager import JobManager
from fastapi import FastAPI
from fastapi.templating import Jinja2Templates
from pathlib import Path
from typing import Any, Callable
from datetime import datetime
from zoneinfo import ZoneInfo
from urllib.parse import urlencode
from fastapi import Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from ...papers.library import PaperLibraryStore
from ...papers.paper_data import base_id
from ...papers.reading_state import _locked
from ...reports.report_marks import READING_MARKS, ReportMarkStore
from ...reports.report_visits import report_visit_key
from ...reports.report_store import delete_selected_reports, find_report_by_id, iter_report_records, reports_in_use
from ...papers.activity import collect_activity
from ..web_catalog import artifact_url, report_library, grouped_report_library, weekly_library
from ..web_catalog import REPORT_SORT_OPTIONS, sort_report_library

from ..http import wants_json
from ..validation import ARXIV_ID_RE


def register_routes(
    app: FastAPI,
    context: Callable[..., dict[str, Any]],
    current_config: Callable[[], AppConfig],
    jobs: JobManager,
    output_root: Path,
    profiles: ProfileManager,
    templates: Jinja2Templates,
) -> None:
    def visible_catalog(deleted_profiles: set[str], *, for_deletion=False) -> list[dict[str, Any]]:
        profile_names = {profile["id"]: profile["name"] for profile in profiles.list()}
        visible = []
        incomplete: dict[str, list[str]] = {}
        for record in iter_report_records(output_root, catalog=True):
            if str(record.metadata.get("profile_id") or "") in deleted_profiles:
                continue
            if record.html_path.exists():
                visible.append(record)
            elif for_deletion and isinstance(record.paper, dict) and record.paper.get("arxiv_id"):
                aid = base_id(str(record.paper["arxiv_id"]))
                incomplete.setdefault(aid, []).append(record.report_id)
        reports = report_library(output_root, records=visible)
        return grouped_report_library(reports, profile_names, incomplete_attempts=incomplete,
                                      in_use=reports_in_use(output_root) if for_deletion else ())

    marks = ReportMarkStore(output_root)

    @app.post("/api/reports/reading-record")
    def update_reading_record(report_id: str = Form(...), mark: str | None = Form(None),
                              rating: int | None = Form(None)) -> dict:
        hidden = profiles.deleted_ids()
        record = find_report_by_id(output_root, report_id, catalog=True)
        if record is not None and record.metadata.get("profile_id") not in hidden:
            key = report_visit_key(str(record.paper.get("arxiv_id") or ""), record.report_id)
            try:
                return marks.update(key, mark, rating)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
        raise HTTPException(404, "该报告已移出报告库，请刷新列表")

    @app.get("/api/reports", response_class=JSONResponse)
    def report_catalog() -> JSONResponse:
        items = visible_catalog(profiles.deleted_ids())
        items.sort(key=lambda item: item.get("report_mtime_ns", 0), reverse=True)
        fields = ("title", "authors", "arxiv_id", "version", "directions", "date",
                  "updated_at", "report_url", "report_id")
        return JSONResponse(
            {"reports": [{field: item[field] for field in fields} for item in items]},
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/reports", response_class=HTMLResponse)
    def reports(request: Request, q: str = "", direction: str | None = None, sort: str = "opened_desc",
                mark: str = "") -> HTMLResponse:
        sort = sort if sort in dict(REPORT_SORT_OPTIONS) else "opened_desc"
        mark = mark if mark in READING_MARKS else ""
        current = current_config()
        all_items = visible_catalog(profiles.deleted_ids(), for_deletion=True)
        if direction is None:
            direction = current.profile_id
        names = {item["id"]: item["name"] for report in all_items for item in report["directions"]}
        if current.profile_id:
            names[current.profile_id] = current.profile_name
        directions = sorted(names.items(), key=lambda item: item[1].casefold())
        items = all_items
        if direction:
            items = [item for item in items if any(part["id"] == direction for part in item["directions"])]
        saved_papers = PaperLibraryStore(output_root, current.profile_id).all()
        records = marks.snapshot()
        for item in items:
            item["in_library"] = str(item.get("arxiv_id") or "") in saved_papers
            record = records.get(report_visit_key(item["arxiv_id"], item["report_id"]), {})
            item["mark"] = record.get("mark", "unread")
            item["rating"] = record.get("rating", 0)
        if mark:
            items = [item for item in items if item["mark"] == mark]
        if q.strip():
            needle = q.casefold().strip()
            items = [
                item for item in items
                if needle in f"{item['title']} {item['arxiv_id']} {' '.join(item['authors'])}".casefold()
            ]
        items = sort_report_library(items, sort)
        return templates.TemplateResponse(
            request,
            "reports.html",
            context(request, "reports", reports=items, query=q, direction=direction,
                    mark=mark, reading_marks=READING_MARKS,
                    directions=directions, catalog_ready=True, sort=sort, sort_options=REPORT_SORT_OPTIONS),
        )

    def delete_selection(report_ids, tokens, q, direction, sort, mark, *, expected_paper=None,
                         history_only=False) -> tuple[str, int, dict[str, str]]:
        # Same lock order as direction deletion. Publishers serialize the final catalog change.
        with jobs.exclusive(), _locked(profiles.root / "profiles.lock"):
            hidden = profiles.deleted_ids()
            try:
                removed, remaining = delete_selected_reports(output_root, report_ids, tokens, expected_paper=expected_paper,
                    hidden=hidden, load_catalog=lambda: visible_catalog(hidden, for_deletion=True),
                    active_report=jobs.active_report_for, history_only=history_only,
                    on_removed=lambda path: jobs.forget_result_urls({artifact_url(path, output_root)}))
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
            except OSError as exc:
                raise HTTPException(500, str(exc)) from exc
        query = urlencode({key: value for key, value in {"q": q, "direction": direction, "mark": mark if mark in READING_MARKS else "",
                           "sort": sort if sort in dict(REPORT_SORT_OPTIONS) else ""}.items() if value or key == "direction"})
        return (f"/reports?{query}" if query else "/reports"), removed, remaining

    @app.post("/reports/delete")
    def delete_report(request: Request, arxiv_id: str = Form(""), report_id: str = Form(...),
                      delete_tokens: list[str] = Form(default=[]), q: str = Form(""),
                      direction: str = Form(""), sort: str = Form(""), mark: str = Form("")):
        if arxiv_id and (not ARXIV_ID_RE.fullmatch(arxiv_id) or base_id(arxiv_id) != arxiv_id):
            raise HTTPException(400, "无效的 arXiv ID")
        destination, _, _ = delete_selection([report_id], set(delete_tokens), q, direction, sort, mark,
                                             expected_paper=arxiv_id)
        if wants_json(request):
            return JSONResponse({"deleted": True, "report_id": report_id, "message": "已删除该论文的本地报告"})
        return RedirectResponse(destination, status_code=303)

    @app.post("/reports/delete-history")
    def delete_report_history(request: Request, arxiv_id: str = Form(""), report_id: str = Form(...),
                              delete_tokens: list[str] = Form(default=[]), q: str = Form(""),
                              direction: str = Form(""), sort: str = Form(""), mark: str = Form("")):
        """Remove a paper's ``history_ids``; ``report_id`` must still be its default report."""
        if arxiv_id and (not ARXIV_ID_RE.fullmatch(arxiv_id) or base_id(arxiv_id) != arxiv_id):
            raise HTTPException(400, "无效的 arXiv ID")
        destination, removed, remaining = delete_selection([report_id], set(delete_tokens), q, direction, sort,
                                                           mark, expected_paper=arxiv_id, history_only=True)
        if wants_json(request):
            # The paper's remaining reports form a new set, which a later deletion confirms.
            return JSONResponse({"deleted": True, "removed": removed, "report_id": report_id,
                                 "delete_token": remaining[report_id],
                                 "message": f"已删除 {removed} 份历史报告，默认报告已保留"})
        return RedirectResponse(destination, status_code=303)

    @app.post("/reports/delete-batch")
    def delete_reports(report_ids: list[str] = Form(...), delete_tokens: list[str] = Form(default=[]),
                       q: str = Form(""), direction: str = Form(""), sort: str = Form(""),
                       mark: str = Form("")) -> RedirectResponse:
        destination, _, _ = delete_selection(report_ids, set(delete_tokens), q, direction, sort, mark)
        return RedirectResponse(destination, status_code=303)

    @app.get("/generate", response_class=HTMLResponse)
    def generate(request: Request, history_page: int = 1) -> HTMLResponse:
        history = jobs.history(history_page)
        return templates.TemplateResponse(request, "generate.html", context(request, "generate",
            jobs=history["items"], job_history=history))

    @app.get("/weekly", response_class=HTMLResponse)
    def weekly_page(request: Request) -> HTMLResponse:
        current = current_config()
        return templates.TemplateResponse(
            request,
            "weekly.html",
            context(
                request,
                "weekly",
                weekly_reports=weekly_library(output_root, current.profile_id),
                activity=collect_activity(output_root, current.profile_id, datetime.now(ZoneInfo(current.timezone)), current.weekly.days),
            ),
        )
