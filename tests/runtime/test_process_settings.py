import os
from dataclasses import fields

import pytest

from paperloom.config import (INSTALLATION_SETTINGS, LLM_ROLES, AppConfig, LLMConfig, NetworkConfig, PDFConfig,
                              config_from_snapshot, llm_settings, task_settings)
from paperloom.runtime import network_proxy, process_settings
from paperloom.runtime.jobs.job_requests import capture_request
from paperloom.runtime.jobs.manager import JobContext


def test_every_model_setting_names_what_saved_work_does_with_it():
    # A new model setting cannot be added without deciding this where it is declared.
    assert all("roles" in item.metadata and item.metadata["roles"] <= set(LLM_ROLES) for item in fields(LLMConfig))
    assert set(llm_settings("route")) == {
        "model", "api_key_env", "base_url_env", "request_timeout_seconds", "short_request_timeout_seconds",
        "analysis_workers", "report_output_limit", "figure_model_preset_id", "context_window_tokens"}
    assert set(llm_settings("work")) == {"model", "temperature", "max_chunk_chars"}
    with pytest.raises(ValueError):
        llm_settings("connection")


def test_this_computers_settings_never_reach_a_task(tmp_path):
    assert INSTALLATION_SETTINGS == ("low_memory", "network", "cloud_backup")
    plain = AppConfig()
    tuned = AppConfig(low_memory=True, network=NetworkConfig(proxy_enabled=True, proxy_url="http://127.0.0.1:7890"))
    tuned.cloud_backup.auto = True
    assert task_settings(tuned) == task_settings(plain)
    assert not set(INSTALLATION_SETTINGS) & set(task_settings(plain))
    request = capture_request("report", tuned, tmp_path, arxiv_id="2401.00001")
    assert not set(INSTALLATION_SETTINGS) & set(request["config"])
    # A report submitted again after the proxy changed is still the same task.
    same = [JobContext.capture(config, tmp_path).identity("report", arxiv_id="2401.00001") for config in (plain, tuned)]
    assert same[0] == same[1]
    plain.discovery.interest_description = "another direction"
    assert JobContext.capture(plain, tmp_path).identity("report", arxiv_id="2401.00001") != same[0]


def test_a_task_saved_with_this_computers_settings_ignores_them():
    snapshot = {**task_settings(AppConfig()), "low_memory": True,
                "network": {"proxy_enabled": True, "proxy_url": "http://127.0.0.1:7890"}}
    restored = config_from_snapshot(snapshot)
    assert restored.low_memory is False and restored.network == NetworkConfig()


def test_the_process_follows_the_applied_settings(monkeypatch):
    for name in (*network_proxy.PROXY_VARIABLES, "PAPERLOOM_LOW_MEMORY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(network_proxy, "_inherited", None)
    try:
        process_settings.apply(AppConfig(low_memory=True, network=NetworkConfig(True, "http://127.0.0.1:7890")))
        assert process_settings.low_memory_mode() and os.environ["HTTPS_PROXY"] == "http://127.0.0.1:7890"
        assert process_settings.runtime_pdf(PDFConfig(parser="docling")).parser == "pymupdf"
        with pytest.raises(ValueError):
            process_settings.apply(AppConfig(network=NetworkConfig(proxy_enabled=True, proxy_url="")))
        assert process_settings.low_memory_mode()  # An invalid proxy changes nothing.
    finally:
        process_settings.apply(AppConfig())
    assert not process_settings.low_memory_mode() and "HTTPS_PROXY" not in os.environ
    assert process_settings.runtime_pdf(PDFConfig(parser="docling")).parser == "docling"
    monkeypatch.setenv("PAPERLOOM_LOW_MEMORY", "1")
    assert process_settings.low_memory_forced() and process_settings.low_memory_mode()


def test_an_import_keeps_this_computers_settings_and_variables():
    imported = {"discovery": {"interest_description": "theirs"}, "low_memory": True,
                "network": {"proxy_enabled": True, "proxy_url": "http://127.0.0.1:7890"}}
    local = {"network": {"proxy_enabled": False, "proxy_url": ""}, "cloud_backup": {"device": "hk"}}
    assert process_settings.keep_local(imported, local) == {
        "discovery": {"interest_description": "theirs"},
        "network": {"proxy_enabled": False, "proxy_url": ""}, "cloud_backup": {"device": "hk"}}
    config = AppConfig()
    config.cloud_backup.username_env = "DAV_USER"
    names = set(process_settings.local_variables(config))
    assert {"DAV_USER", "WEBDAV_PASSWORD", "HTTPS_PROXY", "https_proxy", "PAPERLOOM_PUBLIC_HOST"} <= names
    assert "LLM_API_KEY" not in names
