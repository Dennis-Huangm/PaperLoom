"""A task keeps the model connection it was submitted with; a retry moves it to the current one."""
import os

import pytest
import yaml

from paperloom.config import AppConfig, load_config
from paperloom.runtime.jobs.job_requests import capture_request, restore_config
from paperloom.runtime.jobs.manager import JobContext, JobManager
from paperloom.runtime.model_access.llm import LLMClient
from paperloom.runtime.model_access.model_connection import bind_connection
from paperloom.runtime.model_access.model_presets import ModelPresets
from tests.runtime.test_durable_jobs import stop, wait_job

WEEKLY = {"now": "2026-12-15T10:00:00+08:00", "include_notes": False}


@pytest.fixture
def presets(tmp_path, monkeypatch):
    # Preset writes update the process environment as well as the isolated .env.
    monkeypatch.setattr(os, "environ", os.environ.copy())
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"llm": {"model": "model-a", "api_key_env": "ROUTE_TEST_KEY",
                                            "base_url_env": "ROUTE_TEST_URL"}}), encoding="utf-8")
    monkeypatch.setenv("ROUTE_TEST_KEY", "key-a")
    monkeypatch.setenv("ROUTE_TEST_URL", "https://a.example/v1")
    store = ModelPresets(path)
    a = store.save("A", ("model-a", "key-a", "https://a.example/v1"))
    b = store.save("B", ("model-b", "key-b", "https://b.example/v1"))
    store.activate(a, load_config(path).llm)
    return path, store, b


def opened(llm, connection=None):
    """Open a model client as a task does, optionally bound to a recorded connection."""
    if connection is None:
        client = LLMClient(llm)
    else:
        with bind_connection(connection):
            client = LLMClient(llm)
    try:
        return llm.model, str(client.client.base_url), client.client.api_key
    finally:
        client.close()


def test_waiting_tasks_keep_their_preset_after_a_switch(presets, tmp_path):
    path, store, b = presets
    request = capture_request("weekly", load_config(path), tmp_path, **WEEKLY)
    task = JobContext.capture(load_config(path), tmp_path)
    store.activate(b, load_config(path).llm)

    waiting = restore_config(request, tmp_path / "run").llm
    assert opened(waiting, request["connection"]) == ("model-a", "https://a.example/v1/", "key-a")
    assert opened(task.config.llm)[1] == "https://a.example/v1/"
    later = capture_request("weekly", load_config(path), tmp_path, **WEEKLY)
    assert opened(restore_config(later, tmp_path / "run").llm, later["connection"]) == (
        "model-b", "https://b.example/v1/", "key-b")
    assert "key-a" not in str(request) and "key-b" not in str(later)


def test_edited_preset_stops_a_waiting_task_before_any_request(presets, tmp_path):
    path, store, _ = presets
    request = capture_request("compare", load_config(path), tmp_path, snapshot={})
    pinned = restore_config(request, tmp_path / "run").llm
    os.environ[pinned.base_url_env] = "https://edited.example/v1"
    with pytest.raises(ValueError, match="提交后模型连接已变化"):
        opened(pinned, request["connection"])


def test_changed_connection_fails_clearly_and_a_retry_uses_the_current_one(tmp_path, monkeypatch):
    config = AppConfig(profile_id="alpha")
    monkeypatch.setenv(config.llm.api_key_env, "key")
    monkeypatch.setenv(config.llm.base_url_env, "https://first.example/v1")
    recipe = capture_request("weekly", config, tmp_path, **WEEKLY)
    seen = []

    class Weekly:
        def __init__(self, task_config, root):
            self.llm = task_config.llm
        def __enter__(self):
            return self
        def __exit__(self, *_):
            pass
        def generate(self, **_):
            seen.append(opened(self.llm)[:2])

    monkeypatch.setattr("paperloom.reports.weekly.WeeklySynthesizer", Weekly)
    monkeypatch.setenv(config.llm.base_url_env, "https://second.example/v1")
    config.llm.model = "second-model"
    manager = JobManager(tmp_path)
    try:
        first = wait_job(manager, manager.submit_request("weekly", recipe, identity="weekly"))
        assert first.status == "failed" and "提交后模型连接已变化" in first.detail and not seen
        retry = wait_job(manager, manager.retry(first.id, "alpha", llm=config.llm))
        assert retry.status == "succeeded"
        assert seen == [("second-model", "https://second.example/v1/")]
    finally:
        stop(manager)


def test_a_planned_version_batch_keeps_its_preset_after_a_switch(presets, tmp_path):
    from paperloom.versions.version_batch import VersionSyncBatch

    path, store, b = presets
    candidates = [{"arxiv_id": "2501.00001", "title": "Paper", "sources": ["本地报告"], "report_version": 1,
                   "local_version": 1, "saved_version": 1, "latest_version": 3,
                   "checked_at": "2026-12-15T10:00:00Z"}]
    service = VersionSyncBatch(load_config(path), tmp_path)
    state = service.preview(["2501.00001"], candidates)
    store.activate(b, load_config(path).llm)

    frozen = service._snapshot_config(service.read(state["id"])).llm
    assert opened(frozen) == ("model-a", "https://a.example/v1/", "key-a")


def test_a_retry_keeps_the_submitted_preset_until_it_no_longer_opens(presets, tmp_path, monkeypatch):
    path, store, b = presets
    seen = []

    class Weekly:
        def __init__(self, task_config, root):
            self.llm = task_config.llm
        def __enter__(self):
            return self
        def __exit__(self, *_):
            pass
        def generate(self, **_):
            seen.append(opened(self.llm)[:2])
            if len(seen) < 3:
                raise RuntimeError("temporary failure")

    monkeypatch.setattr("paperloom.reports.weekly.WeeklySynthesizer", Weekly)
    recipe = capture_request("weekly", load_config(path), tmp_path, **WEEKLY)
    manager = JobManager(tmp_path)
    try:
        first = wait_job(manager, manager.submit_request("weekly", recipe, identity="weekly"))
        store.activate(b, load_config(path).llm)
        second = wait_job(manager, manager.retry(first.id, "", llm=load_config(path).llm))
        pinned = restore_config(recipe, tmp_path).llm
        os.environ[pinned.base_url_env] = "https://edited.example/v1"
        third = wait_job(manager, manager.retry(second.id, "", llm=load_config(path).llm))
        assert [first.status, second.status, third.status] == ["failed", "failed", "succeeded"]
        assert seen == [("model-a", "https://a.example/v1/"), ("model-a", "https://a.example/v1/"),
                        ("model-b", "https://b.example/v1/")]
    finally:
        stop(manager)
