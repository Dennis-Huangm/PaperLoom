"""backups page adapters."""
from __future__ import annotations

from ...runtime.jobs.manager import JobManager
from fastapi import FastAPI
from fastapi.templating import Jinja2Templates
from typing import Any, Callable
from datetime import datetime
import os
import re
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from fastapi import Form, HTTPException, Request
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool
from ...config import load_config
from ...papers.backup import BackupService
from ...papers.cloud_backup import CloudBackupError, default_device, save_settings, size_label
from ...runtime.jobs.cloud_backup_runner import CloudBackupRunner
from ...runtime.webdav import WebDavError

_CLOUD_NOTICES = {
    "started": "云端备份已开始，可以离开此页面，完成后这里会显示结果。",
    "importing": "已开始下载云端备份，完成后需要重启服务才会替换当前数据。",
    "stopping": "正在停止，已上传的内容下次会继续使用。",
    "discarded": "已放弃这次导入，当前数据保持不变。",
}


def register_routes(
    app: FastAPI,
    config_path: Path,
    context: Callable[..., dict[str, Any]],
    jobs: JobManager,
    templates: Jinja2Templates,
    cloud: CloudBackupRunner,
) -> None:
    def backup_service():
        return BackupService(config_path)

    def local_time(value: object) -> str:
        """An ISO timestamp in the configured time zone, to the minute."""
        try:
            moment = datetime.fromisoformat(str(value))
            zone = ZoneInfo(load_config(config_path).timezone)
        except (ValueError, ZoneInfoNotFoundError):
            return str(value or "")[:16].replace("T", " ")
        return (moment.astimezone(zone) if moment.tzinfo else moment).strftime("%Y-%m-%d %H:%M")

    templates.env.filters["local_time"] = local_time

    def backup_context(request, **values):
        service = backup_service()
        settings = load_config(config_path).cloud_backup
        return context(request, "settings", backups=service.list(), backup_folder=str(service.backups),
                       restore_folder=str(service.restores), pending_restores=service.pending(),
                       cloud=cloud.status(), cloud_device=settings.device or default_device(),
                       webdav_username=os.environ.get(settings.username_env, ""),
                       webdav_password_saved=bool(os.environ.get(settings.password_env)),
                       can_restart=hasattr(app.state, "request_restart"), **values)

    def cloud_check() -> dict:
        try:
            result = cloud.service().check()
        except (CloudBackupError, WebDavError, ValueError) as exc:
            return {"ok": False, "message": str(exc)}
        folder = load_config(config_path).cloud_backup.folder
        if not result["folder"]:
            return {"ok": True, "message": f"连接成功。云端还没有「{folder}」文件夹，第一次备份时会自动创建。"}
        return {"ok": True, "message": f"连接成功。「{folder}」中有 {result['snapshots']} 份备份，"
                                       f"占用 {size_label(result['stored'])}。"}

    @app.get("/backups", response_class=HTMLResponse)
    def backups_page(request: Request, cloud_notice: str = ""):
        return templates.TemplateResponse(request, "backups.html", backup_context(
            request, cloud_notice=_CLOUD_NOTICES.get(cloud_notice, "")))

    @app.get("/backups/cloud/status")
    def cloud_status():
        status = cloud.status()
        return JSONResponse({"running": status["running"]}, headers={"Cache-Control": "no-store"})

    @app.post("/backups/cloud/settings", response_class=HTMLResponse)
    async def save_cloud_settings(request: Request):
        form = await request.form()
        if form.get("profile_id") is None:
            raise HTTPException(400, "缺少研究方向，请刷新页面后重试")
        text = {key: str(form.get(key, "")) for key in ("url", "folder", "device", "time", "keep", "username", "password")}
        switches = {key: form.get(key) == "true" for key in ("auto", "include_pdfs", "include_secrets")}

        def save_and_check() -> dict:
            save_settings(config_path, url=text["url"], folder=text["folder"], device=text["device"],
                          time_of_day=text["time"], keep=text["keep"], username=text["username"],
                          password=text["password"], **switches)
            if not cloud.service().configured():
                return {"ok": False, "message": "设置已保存。填写账号和应用密码后才能连接云端。"}
            check = cloud_check()
            check["message"] = ("设置已保存。" if check["ok"] else "设置已保存，但连接失败：") + check["message"]
            return check

        try:
            # The connection check waits on the network; keep it off the event loop.
            check = await run_in_threadpool(save_and_check)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return templates.TemplateResponse(request, "backups.html", backup_context(request, cloud_check=check))

    @app.post("/backups/cloud/check", response_class=HTMLResponse)
    def check_cloud(request: Request, profile_id: str = Form(...)):
        return templates.TemplateResponse(request, "backups.html", backup_context(request, cloud_check=cloud_check()))

    @app.post("/backups/cloud/snapshots", response_class=HTMLResponse)
    def list_cloud_snapshots(request: Request, profile_id: str = Form(...)):
        try:
            snapshots, check = cloud.service().snapshots(), None
        except (CloudBackupError, WebDavError, ValueError) as exc:
            snapshots, check = None, {"ok": False, "message": str(exc)}
        return templates.TemplateResponse(request, "backups.html", backup_context(
            request, cloud_snapshots=snapshots, cloud_check=check))

    def start(kind: str, notice: str, **options) -> RedirectResponse:
        try:
            cloud.start(kind, **options)
        except CloudBackupError as exc:
            raise HTTPException(409, str(exc)) from exc
        return RedirectResponse(f"/backups?cloud_notice={notice}#cloud", status_code=303)

    @app.post("/backups/cloud/run")
    def run_cloud_backup(profile_id: str = Form(...)):
        return start("backup", "started")

    @app.post("/backups/cloud/import")
    def import_cloud_backup(profile_id: str = Form(...), snapshot: str = Form(...)):
        return start("import", "importing", snapshot=snapshot)

    @app.post("/backups/cloud/stop")
    def stop_cloud_backup(profile_id: str = Form(...)):
        cloud.stop()
        return RedirectResponse("/backups?cloud_notice=stopping#cloud", status_code=303)

    @app.post("/backups/cloud/discard")
    def discard_cloud_import(profile_id: str = Form(...)):
        if cloud.busy:
            raise HTTPException(409, "云端备份或导入正在进行，请等待完成后再操作")
        try:
            cloud.service().discard_import()
        except CloudBackupError as exc:
            raise HTTPException(409, str(exc)) from exc
        return RedirectResponse("/backups?cloud_notice=discarded#cloud", status_code=303)

    @app.post("/backups/cloud/apply", status_code=202)
    def apply_cloud_import(request: Request):
        """Restart so the start-up swap applies a staged import, or retries a failed one."""
        if request.headers.get("x-paperloom-profile") is None:
            raise HTTPException(400, "缺少研究方向，请刷新页面后重试")
        service = cloud.service()
        status = (service.pending_import() or {}).get("status")
        if status not in {"staged", "failed"}:
            raise HTTPException(409, "没有已下载完成的导入")
        if jobs.busy or cloud.busy:
            raise HTTPException(409, "还有任务正在运行，请等它们结束后再重启导入")
        restart = getattr(app.state, "request_restart", None)
        if restart is None:
            raise HTTPException(503, "当前启动方式由外部程序管理，请手动重启 PaperLoom，启动时会完成导入")
        if status == "failed":
            try:
                service.retry_import()
            except CloudBackupError as exc:
                raise HTTPException(409, str(exc)) from exc
        restart()
        return {"ok": True}

    @app.post("/backups/create", response_class=HTMLResponse)
    def create_backup(request: Request, profile_id: str = Form(...), reports: bool = Form(False),
                      pdfs: bool = Form(False), secrets: bool = Form(False), reading_sessions: bool = Form(False)):
        if jobs.busy:
            raise HTTPException(409, "请等待后台任务完成后再备份，以避免快照在生成期间变化")
        try:
            path = backup_service().create(reports=reports, pdfs=pdfs, secrets=secrets, reading_sessions=reading_sessions)
        except (OSError, ValueError, RuntimeError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return templates.TemplateResponse(request, "backups.html", backup_context(request,
            message=f"备份已完成并通过完整性校验：{path.name}"))

    @app.get("/backups/download/{name}")
    def download_backup(name: str):
        if not re.fullmatch(r"paperloom-[0-9]{8}-[0-9]{6}-[a-f0-9]{8}\.zip", name):
            raise HTTPException(404, "没有找到备份")
        path = backup_service().backups / name
        if not path.is_file() or path.is_symlink():
            raise HTTPException(404, "没有找到备份")
        return FileResponse(path, filename=name, media_type="application/zip", headers={"Cache-Control": "no-store"})

    @app.post("/backups/preview", response_class=HTMLResponse)
    def preview_backup(request: Request, profile_id: str = Form(...), archive_path: str = Form(...),
                       name: str = Form(...), mode: str = Form("keep")):
        try:
            plan = backup_service().preview(Path(archive_path), name, mode)
        except (OSError, ValueError, RuntimeError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return templates.TemplateResponse(request, "backups.html", backup_context(request, plan=plan))

    @app.post("/backups/restore", response_class=HTMLResponse)
    def restore_backup(request: Request, profile_id: str = Form(...), archive_path: str = Form(...),
                       name: str = Form(...), token: str = Form(...), mode: str = Form("keep")):
        try:
            result = backup_service().restore(Path(archive_path), name, token=token, mode=mode)
        except (OSError, ValueError, RuntimeError) as exc:
            raise HTTPException(409, str(exc)) from exc
        return templates.TemplateResponse(request, "backups.html", backup_context(request, restored=result))

    @app.post("/backups/reconcile", response_class=HTMLResponse)
    def reconcile_restore(request: Request, profile_id: str = Form(...)):
        try:
            count = backup_service().recover_interrupted()
        except (OSError, ValueError, RuntimeError) as exc:
            raise HTTPException(409, str(exc)) from exc
        return templates.TemplateResponse(request, "backups.html", backup_context(request,
            message=f"已整理 {count} 条中断恢复记录。请重新预览后再执行恢复。"))
