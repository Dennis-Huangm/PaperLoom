"""settings page adapters."""
from __future__ import annotations

from ...config import AppConfig, load_config, low_memory_mode
from ...profiles.profiles import ProfileManager
from fastapi import FastAPI
from fastapi.templating import Jinja2Templates
from typing import Any, Callable
import os
import uuid
from pathlib import Path
from urllib.parse import quote
from fastapi import Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool
from ...runtime.model_access.model_connection import connection_values, context_window_tokens, probe_connection, report_output_limit
from ...runtime.model_access.model_presets import ModelPresets
from ...integrations.obsidian import ObsidianExporter, discover_obsidian_vaults
from ...discovery.conference_scope import scope_from_form
from ...discovery import network_diagnostics
from ...runtime.network_proxy import apply_proxy, inherited_proxy
from ...runtime.model_access.settings import (
    build_config_update,
    credential_specs,
    save_config_settings,
    update_dotenv,
)

from ..http import wants_json
from ..status import service_status


def register_routes(
    app: FastAPI,
    config_path: Path,
    context: Callable[..., dict[str, Any]],
    current_config: Callable[[], AppConfig],
    output_root: Path,
    profiles: ProfileManager,
    project_root: Path,
    templates: Jinja2Templates,
) -> None:
    instance = uuid.uuid4().hex

    @app.get("/api/service/instance")
    async def service_instance():
        return JSONResponse({"instance": instance}, headers={"Cache-Control": "no-store"})

    @app.post("/api/service/restart", status_code=202)
    async def restart_service(request: Request):
        if request.headers.get("x-paperloom-instance") != instance:
            raise HTTPException(409, "服务实例已变化，请刷新设置页")
        restart = getattr(app.state, "request_restart", None)
        if restart is None:
            raise HTTPException(503, "当前启动方式由外部程序管理，请通过该程序重启")
        restart()
        return {"instance": instance}

    def _obsidian_open_url(current: AppConfig, obsidian_connection: dict[str, Any]) -> str:
        if not obsidian_connection.get("ready"):
            return ""
        vault_name = Path(str(obsidian_connection.get("vault") or "")).name
        root = current.obsidian.root_folder.strip("./\\")
        home = current.obsidian.home_folder.strip("./\\")
        file_path = "/".join(part for part in (root, home, "Research Hub") if part)
        return f"obsidian://open?vault={quote(vault_name)}&file={quote(file_path)}"

    @app.get("/settings", response_class=HTMLResponse)
    def settings(request: Request, saved: str = "") -> HTMLResponse:
        current = current_config()
        access = app.state.browser_access
        obsidian_connection = ObsidianExporter(current, project_root).status()
        obsidian_open_url = _obsidian_open_url(current, obsidian_connection)
        return templates.TemplateResponse(
            request,
            "settings.html",
            context(
                request,
                "settings",
                low_memory=low_memory_mode(),
                private_socket=access.private_socket,
                public_proxy=access.public_proxy,
                inherited_proxy=inherited_proxy(),
                saved=saved,
                service_instance=instance,
                can_restart=hasattr(app.state, "request_restart"),
                credentials=credential_specs(current),
                network_services=[{"key": key, "label": label, **network_diagnostics.timing(key)}
                                  for key, label in network_diagnostics.SERVICES.items()],
                model_presets=ModelPresets(config_path).list(current.llm),
                obsidian_connection=obsidian_connection,
                obsidian_vaults=discover_obsidian_vaults(),
                obsidian_open_url=obsidian_open_url,
            ),
        )

    @app.post("/settings/network-check/{service}")
    def network_check(service: str):
        if service not in network_diagnostics.SERVICES:
            raise HTTPException(404, "未知检索服务")
        return JSONResponse(network_diagnostics.probe(service, current_config()),
                            headers={"Cache-Control": "no-store"})

    @app.post("/settings/config")
    async def update_settings(request: Request):
        form = dict(await request.form())
        current = current_config()
        form.setdefault("llm_model", current.llm.model)
        try:
            scope = scope_from_form(form)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        protected = ("interest_description", "arxiv_categories", "arxiv_query_terms", "positive_keywords",
                     "negative_keywords", "seed_papers", "concept_groups", "minimum_concept_groups")
        if current.discovery.search_plan.get("version") == 2:
            form = dict(form)
            for key in protected:
                value = getattr(current.discovery, key)
                form[key] = "\n".join(value) if isinstance(value, list) else str(value)
        try:
            values = build_config_update(form)
            discovery = values.pop("discovery")
            discovery.update(scope)
            ranking = values.pop("ranking")
            save_config_settings(config_path, values)
            apply_proxy(load_config(config_path).network)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if current.discovery.search_plan.get("version") == 2:
            discovery["search_plan"] = current.discovery.search_plan
            for key in protected:
                discovery[key] = getattr(current.discovery, key)
        if current.profile_id:
            profile = profiles.get(current.profile_id)
            profile.update(discovery=discovery, ranking=ranking)
            profiles.save(profile)
        else:
            save_config_settings(config_path, {"discovery": discovery, "ranking": ranking})
        if wants_json(request):
            updated = load_config(config_path)
            obsidian_connection = ObsidianExporter(updated, project_root).status()
            return JSONResponse({
                "ok": True,
                "saved": "config",
                "message": "全局设置已写入 config.yaml，检索与排序参数已写入当前研究方向档案。",
                "obsidian": {
                    "ready": bool(obsidian_connection.get("ready")),
                    "detail": str(obsidian_connection.get("detail") or ""),
                    "open_url": _obsidian_open_url(updated, obsidian_connection),
                },
            })
        return RedirectResponse("/settings?saved=config", status_code=status.HTTP_303_SEE_OTHER)

    @app.post("/settings/credentials/reveal", response_class=JSONResponse)
    def reveal_credential(field: str = Form(...)) -> JSONResponse:
        item = next((item for item in credential_specs(current_config()) if item["field"] == field), None)
        if item is None:
            raise HTTPException(status_code=400, detail="未知的凭据字段")
        return JSONResponse({"value": os.getenv(item["env_name"], "")})

    @app.post("/settings/credentials")
    async def update_credentials(request: Request):
        form = await request.form()
        current = current_config()
        updates: dict[str, str] = {}
        clear: set[str] = set()
        for item in credential_specs(current):
            field = item["field"]
            env_name = item["env_name"]
            value = str(form.get(field, ""))
            if f"clear_{field}" in form:
                clear.add(env_name)
            elif value:
                updates[env_name] = value.strip() if not item["secret"] else value
        clear.difference_update(updates)
        try:
            connection_fields = {"llm_model", "llm_api_key", "llm_base_url", "clear_llm_api_key",
                                 "clear_llm_base_url", "report_output_limit", "context_window_tokens"}
            if connection_fields.intersection(form):
                ModelPresets(config_path).save_connection(
                    current.llm, connection_values(form, current.llm), report_output_limit(form, current.llm),
                    updates, clear, str(form["model_preset_id"]) if "model_preset_id" in form else None,
                    context_window_tokens(form, current.llm),
                )
            else:
                update_dotenv(project_root / ".env", updates, clear)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if wants_json(request):
            updated = load_config(config_path)
            return JSONResponse({
                "ok": True,
                "saved": "credentials",
                "message": "模型与凭据已保存，新创建的任务立即生效。",
                "model": updated.llm.model,
                "credentials": [
                    {"field": item["field"], "configured": bool(item["configured"])}
                    for item in credential_specs(updated)
                ],
            })
        return RedirectResponse("/settings?saved=credentials", status_code=status.HTTP_303_SEE_OTHER)

    @app.post("/settings/model-presets")
    async def save_model_preset(request: Request) -> RedirectResponse:
        form = await request.form()
        current = current_config()
        presets = ModelPresets(config_path)
        try:
            values = connection_values(form, current.llm)
            preset_id = presets.save(str(form.get("model_preset_name", "")), values, report_output_limit(form, current.llm),
                                     context_window_tokens(form, current.llm))
            presets.activate(preset_id, current.llm)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return RedirectResponse("/settings?saved=model-preset", status_code=303)

    @app.post("/settings/model-presets/activate")
    async def activate_model_preset(model_preset_id: str = Form(...)) -> RedirectResponse:
        try:
            ModelPresets(config_path).activate(model_preset_id, current_config().llm)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return RedirectResponse("/settings?saved=model-switched", status_code=303)

    @app.post("/settings/model-presets/rename")
    async def rename_model_preset(model_preset_id: str = Form(...), model_preset_name: str = Form(...)) -> dict:
        try:
            name = ModelPresets(config_path).rename(model_preset_id, model_preset_name)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"name": name}

    @app.post("/settings/model-presets/delete")
    async def delete_model_preset(model_preset_id: str = Form(...)) -> RedirectResponse:
        try:
            ModelPresets(config_path).delete(model_preset_id)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return RedirectResponse("/settings?saved=model-deleted", status_code=303)

    @app.post("/settings/connection-test")
    async def test_model_connection(request: Request) -> JSONResponse:
        try:
            values = connection_values(await request.form(), current_config().llm)
        except ValueError as exc:
            return JSONResponse({"ok": False, "message": str(exc)}, status_code=400)
        return JSONResponse(await run_in_threadpool(probe_connection, *values))

    @app.get("/status", response_class=HTMLResponse)
    def status_page(request: Request) -> HTMLResponse:
        current = current_config()
        return templates.TemplateResponse(
            request,
            "status.html",
            context(
                request,
                "status",
                services=service_status(current, config_path),
                output_root=str(output_root),
            ),
        )
