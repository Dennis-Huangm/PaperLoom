"""Named model connections; only non-secret metadata belongs in config.yaml."""
from __future__ import annotations

import os
import uuid
from pathlib import Path

import yaml

from ...config import LLMConfig
from .model_connection import connection_values
from .settings import save_config_settings, settings_transaction, update_dotenv


def resolve_figure_endpoint(config: LLMConfig, project_root: Path | None):
    """Use the main connection when the optional figure preset is unavailable."""
    if project_root is None or not config.figure_model_preset_id:
        return None
    return ModelPresets(project_root / "config.yaml").resolve_endpoint(config.figure_model_preset_id)


class ModelPresets:
    def __init__(self, config_path: Path):
        self.config_path = config_path
        self.env_path = config_path.parent / ".env"

    def _settings(self) -> dict:
        return yaml.safe_load(self.config_path.read_text(encoding="utf-8")) or {}

    def _entries(self) -> list[dict]:
        return self._settings().get("model_presets", [])

    @staticmethod
    def env_names(preset_id: str) -> tuple[str, str]:
        """The .env names that hold a preset's own API key and address."""
        prefix = f"PAPERLOOM_MODEL_{preset_id.upper()}"
        return f"{prefix}_API_KEY", f"{prefix}_BASE_URL"

    def _values(self, entry: dict[str, str]) -> tuple[str, str, str]:
        key_env, url_env = self.env_names(entry["id"])
        if key_env not in os.environ or url_env not in os.environ:
            raise ValueError("此配置的凭据缺失，请重新填写后另存，或恢复包含 .env 的备份。")
        return entry["model"], os.environ[key_env], os.environ[url_env]

    def list(self, config: LLMConfig) -> list[dict]:
        settings = self._settings()
        current = (config.model, os.getenv(config.api_key_env, ""), os.getenv(config.base_url_env, ""))
        result = []
        matches = []
        for entry in settings.get("model_presets", []):
            available = all(name in os.environ for name in self.env_names(entry["id"]))
            item = {**entry, "available": available, "active": False}
            result.append(item)
            if available and self._values(entry) == current:
                matches.append(item)
        # Older configs only recorded connection values. Infer the selected
        # preset only when those values identify a single saved connection.
        if "active_model_preset_id" not in settings and len(matches) == 1:
            matches[0]["active"] = True
        else:
            for item in matches:
                item["active"] = item["id"] == settings.get("active_model_preset_id")
        return result

    @staticmethod
    def _validated_name(name: str, model: str, entries: list[dict], preset_id: str | None = None) -> str:
        name = name.strip()
        if not name or len(name) > 80 or any(ord(c) < 32 for c in name):
            raise ValueError("请填写 1–80 个字符的配置名称，不包含控制字符。")
        if any(
            entry["id"] != preset_id and entry["model"] == model and entry["name"].casefold() == name.casefold()
            for entry in entries
        ):
            raise ValueError("此模型已有同名配置，请使用其他名称。")
        return name

    def save_connection(self, config: LLMConfig, values: tuple[str, str, str], limit: int | None,
                        updates: dict[str, str], clear: set[str], expected_id: str | None,
                        context_window_tokens: int | None = None) -> None:
        with settings_transaction(self.config_path.parent):
            model, key, url = values
            active_id = next((item["id"] for item in self.list(config) if item["active"]), "")
            if expected_id is not None and expected_id != active_id:
                raise ValueError("当前配置已切换或删除，请刷新页面后再保存。")
            changes = {"llm": {"model": model, "report_output_limit": limit,
                               "context_window_tokens": context_window_tokens}}
            if active_id:
                entries = self._entries()
                entry = self._find(entries, active_id)
                self._validated_name(entry["name"], model, entries, active_id)
                entry.update(changes["llm"])
                changes.update(model_presets=entries, active_model_preset_id=active_id)
                key_env, url_env = self.env_names(active_id)
                updates.update({key_env: key, url_env: url})
            for env_name, value in ((config.api_key_env, key), (config.base_url_env, url)):
                if env_name in updates:
                    updates[env_name] = value
            update_dotenv(self.env_path, updates, clear)
            save_config_settings(self.config_path, changes)

    def save(self, name: str, values: tuple[str, str, str], report_output_limit: int | None = None,
             context_window_tokens: int | None = None) -> str:
        with settings_transaction(self.config_path.parent):
            entries = self._settings().get("model_presets", [])
            model, key, url = values
            name = self._validated_name(name, model, entries)
            preset_id = uuid.uuid4().hex
            key_env, url_env = self.env_names(preset_id)
            # Persist empty values too: an official endpoint or keyless local model
            # must never inherit the credentials of the previously active service.
            update_dotenv(self.env_path, {key_env: key, url_env: url})
            save_config_settings(self.config_path, {"model_presets": [*entries, {
                "id": preset_id, "name": name, "model": model, "report_output_limit": report_output_limit,
                "context_window_tokens": context_window_tokens,
            }]})
            return preset_id

    def activate(self, preset_id: str, config: LLMConfig) -> None:
        with settings_transaction(self.config_path.parent):
            entry = self._find(self._settings().get("model_presets", []), preset_id)
            model, key, url = self._values(entry)
            # Reuse the connection form's validation before changing any live values.
            connection_values({"llm_model": model, "llm_api_key": key, "llm_base_url": url,
                               **({"clear_llm_api_key": "true"} if not key else {}),
                               **({"clear_llm_base_url": "true"} if not url else {})}, config)
            # Keep empty snapshot values as availability markers, but remove empty
            # live credentials so the model client can use its default endpoint.
            live_values = {config.api_key_env: key, config.base_url_env: url}
            update_dotenv(self.env_path, {name: value for name, value in live_values.items() if value},
                          {name for name, value in live_values.items() if not value})
            save_config_settings(self.config_path, {"llm": {"model": model, "report_output_limit": entry.get("report_output_limit"),
                                                            "context_window_tokens": entry.get("context_window_tokens")},
                                                    "active_model_preset_id": preset_id})

    @staticmethod
    def _find(entries: list[dict], preset_id: str) -> dict[str, str]:
        entry = next((entry for entry in entries if entry["id"] == preset_id), None)
        if entry is None:
            raise ValueError("模型配置不存在，请刷新页面后重试。")
        return entry

    def rename(self, preset_id: str, name: str) -> str:
        with settings_transaction(self.config_path.parent):
            entries = self._settings().get("model_presets", [])
            entry = self._find(entries, preset_id)
            entry["name"] = self._validated_name(name, entry["model"], entries, preset_id)
            save_config_settings(self.config_path, {"model_presets": entries})
            return entry["name"]

    def resolve_endpoint(self, preset_id: str):
        """Resolve a saved model preset into a ModelEndpoint, or None if unavailable."""
        preset_id = str(preset_id or "").strip()
        if not preset_id or not self.config_path.is_file():
            return None
        from .llm import ModelEndpoint

        try:
            entry = self._find(self._entries(), preset_id)
            model, key, url = self._values(entry)
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if not key and not url:
            return None
        raw_limit = entry.get("report_output_limit")
        output_limit = raw_limit if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) else None
        return ModelEndpoint(
            model=model,
            api_key=key,
            base_url=url,
            report_output_limit=output_limit,
        )

    def delete(self, preset_id: str) -> None:
        with settings_transaction(self.config_path.parent):
            settings = self._settings()
            entries = settings.get("model_presets", [])
            entries.remove(self._find(entries, preset_id))
            changes: dict = {"model_presets": entries}
            if settings.get("active_model_preset_id") == preset_id:
                changes["active_model_preset_id"] = None
            llm_settings = settings.get("llm")
            if isinstance(llm_settings, dict) and llm_settings.get("figure_model_preset_id") == preset_id:
                changes["llm"] = {"figure_model_preset_id": ""}
            save_config_settings(self.config_path, changes)
            update_dotenv(self.env_path, {}, set(self.env_names(preset_id)))
