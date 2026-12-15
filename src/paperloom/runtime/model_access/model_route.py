"""The model connection a task keeps from submission until it runs.

A task records its connection when it is submitted. When the live connection is a
saved preset, the task keeps that preset's own credential references, so switching
presets while it waits never sends its model name to another service. The recorded
secret-free identities let a model client refuse to open if the connection itself
changed meanwhile; a retry rebinds the task to the current connection.
"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from ...config import LLMConfig
from .model_connection import connection_address, connection_ids
from .model_presets import ModelPresets, resolve_figure_endpoint

# The connection and its limits: what a retry takes from the current settings.
ROUTE_FIELDS = (
    "model", "base_url_env", "api_key_env", "report_output_limit", "context_window_tokens",
    "analysis_workers", "request_timeout_seconds", "short_request_timeout_seconds",
    "figure_model_preset_id",
)


def pin_route(llm: LLMConfig, project_root: Path | None) -> LLMConfig:
    """The connection settings a task keeps: the active preset's own credentials if any."""
    config_path = Path(project_root) / "config.yaml" if project_root is not None else None
    if config_path is None or not config_path.is_file():
        return llm
    presets = ModelPresets(config_path)
    try:
        active = next((item for item in presets.list(llm) if item["active"]), None)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return llm
    if active is None:
        return llm
    api_key_env, base_url_env = presets.env_names(active["id"])
    return replace(llm, api_key_env=api_key_env, base_url_env=base_url_env)


def route_ids(llm: LLMConfig, project_root: Path | None) -> tuple[str, str]:
    """Secret-free identities of the main and figure connections."""
    return connection_ids(llm.model, connection_address(llm), resolve_figure_endpoint(llm, project_root))


def capture_route(llm: LLMConfig, project_root: Path | None) -> tuple[LLMConfig, dict[str, str]]:
    """Pin the connection and return it with the identities recorded on the task request."""
    pinned = pin_route(llm, project_root)
    main, figure = route_ids(pinned, project_root)
    return pinned, {"connection": main, "figure_connection": figure}
