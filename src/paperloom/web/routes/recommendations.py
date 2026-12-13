"""recommendations page adapters."""
from __future__ import annotations

from ...config import AppConfig
from ...profiles.profiles import ProfileManager
from ...runtime.jobs.manager import JobManager
from fastapi import FastAPI
from fastapi.templating import Jinja2Templates
from pathlib import Path
from typing import Any, Callable
from ...discovery import abstracts
from fastapi import Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from ...discovery.abstracts import localize_abstracts
from ...papers.feedback import FeedbackStore
from ...papers.library import PaperLibraryStore
from ...papers.paper_data import daily_search_summary
from ...papers.storage import clear_recommendations, published_selection
from ...reports.report_store import iter_report_records
from ..web_catalog import (
    DATE_DIR_RE,
    preferred_report_urls,
    recommendation_snapshot,
)


def register_routes(
    app: FastAPI,
    context: Callable[..., dict[str, Any]],
    current_config: Callable[[], AppConfig],
    jobs: JobManager,
    output_root: Path,
    profiles: ProfileManager,
    templates: Jinja2Templates,
) -> None:
    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request, date: str = "") -> HTMLResponse:
        current = current_config()
        requested_date = date.strip()
        if requested_date and not DATE_DIR_RE.fullmatch(requested_date):
            raise HTTPException(status_code=400, detail="日期格式必须为 YYYY-MM-DD")
        history, date_label, recommendations = recommendation_snapshot(
            output_root, current.profile_id, requested_date
        )
        is_latest = bool(date_label) and bool(history) and date_label == history[0]["date"]
        feedback = FeedbackStore(output_root, current.profile_id).all()
        audit = published_selection(output_root / date_label, current.profile_id, recommendations) if date_label else {}
        if recommendations:
            report_records = list(iter_report_records(output_root, catalog=True))
            abstracts.localize_abstracts(
                current,
                output_root,
                recommendations,
                generate=False,
                report_records=report_records,
            )
            saved_papers = PaperLibraryStore(output_root, current.profile_id).all()
            needed_keys = {
                (
                    str((item.get("paper") or {}).get("arxiv_id") or ""),
                    (item.get("paper") or {}).get("version"),
                )
                for item in recommendations
            }
            report_urls = preferred_report_urls(
                output_root, current.profile_id, needed_keys, records=report_records
            )
            for item in recommendations:
                paper = item.get("paper") or {}
                arxiv_id = str(paper.get("arxiv_id") or "")
                item["feedback"] = feedback.get(arxiv_id)
                item["in_library"] = arxiv_id in saved_papers
                report_url = report_urls.get((arxiv_id, paper.get("version")))
                item["report_url"] = report_url
                item["has_report"] = bool(report_url)
        return templates.TemplateResponse(
            request,
            "dashboard.html",
            context(
                request,
                "dashboard",
                date_label=date_label,
                recommendation_count=len(recommendations),
                recommendation_scope_label="今日推荐" if is_latest else "当日推荐",
                recommendations=recommendations,
                daily_search=daily_search_summary(audit),
                recommendation_history=history,
                selected_date=date_label or "",
                is_latest=is_latest,
                feedback=feedback,
            ),
        )

    @app.post("/recommendations/clear")
    def clear_daily_recommendations(date_label: str = Form(...),
                                    profile_id: str = Form(...)) -> RedirectResponse:
        if profile_id != current_config().profile_id:
            raise HTTPException(409, "研究方向已切换，请刷新页面后重试")
        if jobs.active_for("digest", profile_id):
            raise HTTPException(409, "当前研究方向正在刷新推荐，请等待任务结束后再清除")
        try:
            clear_recommendations(output_root, date_label, profile_id)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return RedirectResponse("/", status_code=303)

    @app.post("/api/recommendations/delete", response_class=JSONResponse)
    def delete_selected_recommendations(date_label: str = Form(...),
                                        profile_id: str = Form(...),
                                        arxiv_ids: list[str] = Form(...)) -> JSONResponse:
        if profile_id != current_config().profile_id:
            raise HTTPException(409, "研究方向已切换，请刷新页面后重试")
        if jobs.active_for("digest", profile_id):
            raise HTTPException(409, "当前研究方向正在刷新推荐，请等待任务结束后再删除")
        try:
            clear_recommendations(output_root, date_label, profile_id, set(arxiv_ids))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse({"message": f"已删除 {len(set(arxiv_ids))} 篇推荐"})
