import json
import os
from copy import deepcopy
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest
from fastapi.testclient import TestClient

from paperloom.config import AppConfig
from paperloom.runtime.jobs.job_requests import capture_request
from paperloom.papers.library import PaperLibraryStore
from paperloom.runtime.jobs.task_runtime import supports_task_checkpoints, task_checkpoint_data, task_progress, task_warning
from paperloom.utils import read_json, write_json
from paperloom.web import create_app
from paperloom.runtime.jobs.manager import LOW_MEMORY_PARALLEL, JobManager


def wait_job(manager, job):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if manager.get(job.id).status not in {"queued", "running", "cancelling"}:
            return manager.get(job.id)
        time.sleep(.01)
    pytest.fail("job did not finish")


def stop(manager):
    manager.close()
    manager.executor.shutdown(wait=True)


def request(root, kind="report", **parameters):
    return capture_request(kind, AppConfig(output_dir=str(root), profile_id="alpha"), root, **parameters)


def test_report_retry_previews_connection_and_applies_current_limit(tmp_path, monkeypatch):
    manager = JobManager(tmp_path)
    current = AppConfig(profile_id="alpha")
    monkeypatch.setenv(current.llm.base_url_env, "https://first.example/v1")
    recipe = capture_request("report", current, tmp_path, arxiv_id="2407.05600")
    def fail():
        raise RuntimeError("failed")
    try:
        first = wait_job(manager, manager.submit("report", "paper", fail, request=recipe, profile_id="alpha"))
        current.llm.report_output_limit = 32768
        preview = manager.report_retry_preview(first.id, current)
        assert "32,768" in preview["message"] and "first.example" in preview["message"]
        monkeypatch.setenv(current.llm.base_url_env, "https://second.example/v1")
        with pytest.raises(ValueError, match="先查看"):
            manager.retry(first.id, "alpha", llm=current.llm)
        with pytest.raises(ValueError, match="连接或输出上限已变化"):
            manager.retry(first.id, "alpha", llm=current.llm, preview_token=preview["token"])
        current.llm.model = "another-model"
        preview = manager.report_retry_preview(first.id, current)
        assert "重新生成" in preview["message"] and "another-model" in preview["message"]
        monkeypatch.setattr("paperloom.runtime.jobs.manager.recovery_runner", lambda *args: fail)
        child = manager.retry(first.id, "alpha", llm=current.llm, preview_token=preview["token"])
        snapshot = manager.requests[child.id]["config"]["llm"]
        assert snapshot["model"] == "another-model" and snapshot["report_output_limit"] == 32768
        assert "report_review" not in snapshot
        assert recipe["config"]["llm"]["model"] != snapshot["model"]
    finally:
        stop(manager)


def test_queued_report_uses_the_previewed_endpoint_even_after_normalization(tmp_path, monkeypatch):
    from paperloom.runtime.jobs.job_requests import request_runner
    config = AppConfig()
    monkeypatch.setenv(config.llm.base_url_env, "https://Relay.Example:443/v1")
    recipe = capture_request("report", config, tmp_path, arxiv_id="2407.05600")
    def report(pipeline, *args, **kwargs):
        return pipeline.clients.llm.enabled
    monkeypatch.setattr("paperloom.reports.report_builder.PaperReportBuilder.build_arxiv_id", report)
    run = request_runner(recipe, tmp_path)
    monkeypatch.setenv(config.llm.base_url_env, "https://relay.example/v1/")
    assert run() is True
    monkeypatch.setenv(config.llm.base_url_env, "https://different.example/v1")
    with pytest.raises(ValueError, match="提交后模型连接已变化"):
        run()
    monkeypatch.delenv(config.llm.api_key_env, raising=False)
    monkeypatch.delenv(config.llm.base_url_env)
    assert not request_runner(capture_request("report", config, tmp_path, arxiv_id="2407.05600"), tmp_path)()


def test_process_loss_preserves_running_and_queued_requests_without_auto_replay(tmp_path):
    # Exit without finally/shutdown, after real OS locks and atomic writes.
    code = '''
import os, sys, threading
from pathlib import Path
from paperloom.config import AppConfig
from paperloom.runtime.jobs.manager import JobManager
from paperloom.runtime.jobs.job_requests import capture_request
from paperloom.runtime.jobs.task_runtime import task_checkpoint_data, task_progress, task_warning
from paperloom.utils import write_json
root = Path(sys.argv[1])
manager = JobManager(root, 1)
gate = threading.Event()
def work():
    task_checkpoint_data("paper", {"arxiv_id": "2407.05600", "version": 2, "title": "Pinned"})
    task_progress("PDF parsed", 40)
    task_warning("parser", "partial extraction")
    gate.wait(10)
    os._exit(77)
recipe = capture_request("report", AppConfig(profile_id="alpha"), root, arxiv_id="2407.05600", snapshot=None)
first = manager.submit("report", "first", work, request=recipe, profile_id="alpha")
second = manager.submit("report", "second", lambda: root / "SHOULD_NOT_RUN", request=recipe, profile_id="alpha")
write_json(root / "ids.json", [first.id, second.id])
gate.set()
manager.executor.shutdown(wait=True)
'''
    result = subprocess.run([sys.executable, "-c", code, str(tmp_path)], timeout=20, capture_output=True)
    assert result.returncode == 77, result.stderr.decode(errors="replace")
    ids = read_json(tmp_path / "ids.json")
    record_path = tmp_path / ".jobs" / f"{ids[0]}.json"
    record = read_json(record_path)
    record["job"].pop("paper_title")
    write_json(record_path, record)
    manager = JobManager(tmp_path)
    try:
        assert all(manager.get(aid).status == "interrupted" for aid in ids)
        first = manager.get(ids[0])
        assert first.paper_title == "Pinned"
        assert "PDF parsed" in first.detail and first.warnings[0]["message"] == "partial extraction"
        assert manager.checkpoints[first.id]["paper"]["version"] == 2
        assert not manager.pending and manager.active_count == 0
        assert all(manager.get(aid).recoverable for aid in ids)
    finally:
        stop(manager)


def test_exclusive_owner_released_only_after_shutdown_workers_finish(tmp_path):
    manager = JobManager(tmp_path)
    release, started = threading.Event(), threading.Event()
    def work():
        started.set()
        release.wait(5)
        return tmp_path / "result.html"
    manager.submit("weekly", "holding", work)
    assert started.wait(2)
    manager.close()
    try:
        with pytest.raises(RuntimeError, match="已有 GUI"):
            JobManager(tmp_path)
    finally:
        release.set()
        manager.executor.shutdown(wait=True)
    another = JobManager(tmp_path)
    stop(another)


def test_failed_write_never_dispatches_task(tmp_path, monkeypatch):
    manager = JobManager(tmp_path)
    ran = []
    def fail(_):
        raise OSError("disk full")
    monkeypatch.setattr(manager.store, "save", fail)
    try:
        with pytest.raises(OSError):
            manager.submit("report", "test", lambda: ran.append(True))
        assert not ran and not manager.jobs and not manager.pending
    finally:
        stop(manager)


def test_restart_retains_completion_and_preserves_malformed_files(tmp_path):
    manager = JobManager(tmp_path)
    result = tmp_path / "report.html"
    result.write_text("report")
    def work():
        task_warning("test", "kept warning")
        return result
    job = manager.submit("report", "test", work)
    assert wait_job(manager, job).status == "succeeded_with_warnings"
    stop(manager)
    broken = tmp_path / ".jobs/broken.json"
    broken.write_text("{broken")
    manager = JobManager(tmp_path)
    try:
        saved = manager.get(job.id)
        assert saved.result_url == "/artifacts/report.html" and saved.warnings
        assert saved.status == "succeeded_with_warnings"
        assert manager.load_errors and broken.read_text() == "{broken"
    finally:
        stop(manager)


@pytest.mark.parametrize('other_warning', [False, True])
@pytest.mark.parametrize('diagnostic', [
    {'component': '精读审读', 'message': '1 条建议未自动应用，请按原文核对。'},
    {'component': '报告数值核对', 'message': '6 个条目需核对'},
    {'component': '报告恢复', 'message': '部分模型输入或提示词已变化，对应步骤将重新生成。'},
])
def test_legacy_numeric_review_warning_is_removed_on_restore(tmp_path, other_warning, diagnostic):
    manager = JobManager(tmp_path)
    job = manager.submit('report', 'test', lambda: tmp_path / 'report.html')
    wait_job(manager, job)
    stop(manager)
    path = tmp_path / '.jobs' / f'{job.id}.json'
    value = read_json(path)
    value['job']['status'] = 'succeeded_with_warnings'
    value['job']['warnings'] = [diagnostic]
    if other_warning:
        value['job']['warnings'].append({'component': 'LLM 深度报告', 'message': '服务调用失败'})
    write_json(path, value)
    manager = JobManager(tmp_path)
    try:
        restored = manager.get(job.id)
        assert restored.status == ('succeeded_with_warnings' if other_warning else 'succeeded')
        assert len(restored.warnings) == int(other_warning)
        assert restored.detail == ('任务已完成，但有 1 个组件异常' if other_warning else '任务已完成')
        assert read_json(path)['job']['warnings'] == restored.warnings
    finally:
        stop(manager)


def test_retired_report_review_is_readable_but_not_retryable(tmp_path):
    manager = JobManager(tmp_path)
    recipe = request(tmp_path, stage="review", arxiv_id="2407.05600")
    recipe["config"]["llm"]["report_review"] = True

    def fail():
        raise RuntimeError("failed")

    try:
        job = wait_job(manager, manager.submit("report", "legacy", fail, request=recipe, profile_id="alpha"))
    finally:
        stop(manager)
    manager = JobManager(tmp_path)
    try:
        assert not manager.load_errors and not manager.get(job.id).recoverable
        with pytest.raises(ValueError, match="不可重新执行"):
            manager.retry(job.id, "alpha")
    finally:
        stop(manager)


def test_clear_finished_records_keeps_active_jobs_and_result_files(tmp_path):
    manager = JobManager(tmp_path, max_parallel=1)
    result = tmp_path / "result.html"
    result.write_text("saved result", encoding="utf-8")
    release, started = threading.Event(), threading.Event()

    def holding():
        started.set()
        release.wait(5)
        return result

    try:
        finished = manager.submit("weekly", "finished", lambda: result)
        assert wait_job(manager, finished).status == "succeeded"
        failed = manager.submit("weekly", "failed", lambda: (_ for _ in ()).throw(ValueError("fixture")))
        assert wait_job(manager, failed).status == "failed"
        running = manager.submit("weekly", "running", holding)
        assert started.wait(2)
        queued = manager.submit("weekly", "queued", lambda: result)
        assert queued.status == "queued"

        assert manager.clear_finished() == 2
        assert manager.get(finished.id) is None and manager.get(failed.id) is None
        assert not (tmp_path / ".jobs" / f"{finished.id}.json").exists()
        assert not (tmp_path / ".jobs" / f"{failed.id}.json").exists()
        assert manager.get(running.id).status == "running"
        assert manager.get(queued.id).status == "queued"
        assert result.read_text(encoding="utf-8") == "saved result"
        assert manager.clear_finished() == 0
    finally:
        release.set()
        stop(manager)

    restored = JobManager(tmp_path)
    try:
        assert restored.get(finished.id) is None and restored.get(failed.id) is None
        assert restored.get(running.id) is not None and restored.get(queued.id) is not None
    finally:
        stop(restored)


def test_clear_finished_jobs_api_updates_page_without_deleting_results(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("output_dir: run\ndiscovery:\n  interest_description: fixture\n", encoding="utf-8")
    app = create_app(config)
    result = tmp_path / "run" / "result.html"
    result.parent.mkdir(exist_ok=True)
    result.write_text("saved result", encoding="utf-8")

    with TestClient(app) as client:
        job = app.state.jobs.submit("weekly", "fixture", lambda: result)
        assert wait_job(app.state.jobs, job).status == "succeeded"
        assert 'id="clear-job-history"' in client.get("/generate").text
        response = client.delete("/api/jobs/completed")
        assert response.status_code == 200 and response.json() == {"deleted": 1}
        assert client.get(f"/api/jobs/{job.id}").status_code == 404
        assert "当前没有后台任务" in client.get("/generate").text
        assert client.get("/artifacts/result.html").text == "saved result"


def test_retry_uses_pinned_paper_and_saved_config_without_duplicate_attempts(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "PRIVATE_RUNTIME_SECRET")
    manager = JobManager(tmp_path)
    recipe = request(tmp_path, arxiv_id="2407.05600", snapshot=None)
    def interrupted():
        task_checkpoint_data("paper", {"arxiv_id": "2407.05600", "version": 2, "title": "Pinned", "metadata_status": "complete"})
        raise RuntimeError("connection lost")
    old = manager.submit("report", "old", interrupted, request=recipe, profile_id="alpha")
    assert wait_job(manager, old).status == "failed"
    assert "PRIVATE_RUNTIME_SECRET" not in (tmp_path / f".jobs/{old.id}.json").read_text(encoding="utf-8")
    original = read_json(tmp_path / f".jobs/{old.id}.json")
    recipe["config"]["profile_id"] = "changed-after-submit"
    stop(manager)
    manager = JobManager(tmp_path)
    calls = []
    class Pipeline:
        def __init__(self, config, root):
            calls.append(config.profile_id)
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def build_arxiv_id(self, aid, snapshot):
            calls.append((aid, snapshot.version))
            return tmp_path / "report.html"
    monkeypatch.setattr("paperloom.reports.report_builder.PaperReportBuilder", Pipeline)
    try:
        with pytest.raises(ValueError, match="研究方向"):
            manager.retry(old.id, "beta")
        new = manager.retry(old.id, "alpha")
        assert wait_job(manager, new).status == "succeeded"
        assert new.retry_of == old.id and new.id != old.id
        assert manager.retry(old.id, "alpha").id == new.id
        assert calls == ["alpha", ("2407.05600", 2)]
        assert manager.get(old.id) is None
        assert not (tmp_path / f".jobs/{old.id}.json").exists()
        assert old.id not in {job.id for job in manager.recent()}
        assert old.id not in {item["id"] for item in manager.history(1)["items"]}
        with pytest.raises(ValueError, match="研究方向"):
            manager.retry(old.id, "beta")
    finally:
        stop(manager)
    # Simulate loss after child publication but before removing the parent record.
    original_path = tmp_path / f".jobs/{old.id}.json"
    original["job"]["retry_job_id"] = ""
    write_json(original_path, original)
    manager = JobManager(tmp_path)
    try:
        assert manager.get(old.id) is None
        assert not original_path.exists()
        assert manager.retry(old.id, "alpha").id == new.id
    finally:
        stop(manager)


def test_failed_recovery_creation_preserves_original_record(tmp_path, monkeypatch):
    manager = JobManager(tmp_path)
    def fail():
        raise RuntimeError("offline")
    old = manager.submit("report", "old", fail, profile_id="alpha",
                         request=request(tmp_path, arxiv_id="2407.05600", snapshot=None))
    wait_job(manager, old)
    def fail_save(value):
        raise OSError("disk full")
    monkeypatch.setattr(manager.store, "save", fail_save)
    try:
        with pytest.raises(OSError, match="disk full"):
            manager.retry(old.id, "alpha")
        assert manager.get(old.id).status == "failed"
        assert (tmp_path / f".jobs/{old.id}.json").exists()
        assert len(manager.jobs) == 1
    finally:
        stop(manager)


@pytest.mark.parametrize("kind", ["report", "digest", "weekly", "compare", "version-batch"])
def test_captured_request_executes_and_recovers_through_queue(tmp_path, monkeypatch, kind):
    calls, exits = [], []
    class Runner:
        def __init__(self, config, root):
            assert config.profile_id == "alpha"
            assert config.output_dir == str(tmp_path.resolve())
            assert root == tmp_path
        def __enter__(self): return self
        def __exit__(self, error_type, *_): exits.append(error_type)
        def run(self, *args, **kwargs):
            calls.append(deepcopy((args, kwargs)))
            if len(calls) == 1:
                if kind == "report":
                    task_checkpoint_data("paper", {"arxiv_id": "2407.05600", "version": 2,
                                                    "title": "Resolved revision", "metadata_status": "complete"})
                    task_checkpoint_data("report_work", {"id": "a" * 32})
                raise RuntimeError("fixture failure after capturing intent")
            return tmp_path / "result.html"
        generate = build_arxiv_id = run
    for module, name in [("discovery.pipeline", "DailyPipeline"), ("reports.report_builder", "PaperReportBuilder"), ("reports.weekly", "WeeklySynthesizer"),
                         ("reports.comparison", "ComparisonService"), ("versions.version_batch", "VersionSyncBatch")]:
        monkeypatch.setattr(f"paperloom.{module}.{name}", Runner)
    params = {"report": {"arxiv_id": "2407.05600", "snapshot": {
                            "arxiv_id": "2407.05600", "version": 1, "title": "Selected revision",
                            "metadata_status": "complete"}},
              "digest": {"force": True, "send_email": True},
              "weekly": {"now": "2026-09-24T10:00:00+08:00", "include_notes": True},
              "compare": {"snapshot": {"profile_id": "alpha", "sources": ["frozen"]}},
              "version-batch": {"batch_id": "batch"}}[kind]
    recipe = request(tmp_path, kind, **params)
    manager = JobManager(tmp_path)
    try:
        first = manager.submit_request("captured intent", recipe, identity=f"first:{kind}")
        recipe["config"]["profile_id"] = "changed-after-submit"
        recipe["parameters"].clear()
        assert wait_job(manager, first).status == "failed"
        assert manager.requests[first.id]["parameters"] == params
    finally:
        stop(manager)
    manager = JobManager(tmp_path)
    try:
        assert len(calls) == 1  # Restart never replays a task automatically.
        retry = manager.retry(first.id, "alpha")
        assert wait_job(manager, retry).status == "succeeded"
        assert manager.retry(first.id, "alpha").id == retry.id
        assert len(calls) == 2
        assert retry.profile_id == "alpha" and retry.retry_of == first.id
        if kind == "digest":
            assert manager.requests[retry.id]["parameters"]["send_email"] is False
    finally:
        stop(manager)
    first_args, first_options = calls[0]
    args, options = calls[1]
    if kind == "report":
        assert first_args == args == ("2407.05600",)
        assert first_options["snapshot"].version == 1 and "resume" not in first_options
        assert options["snapshot"].version == 2
        assert options["resume"] == {"id": "a" * 32}
    elif kind == "digest":
        assert first_options == {"force": True, "demo": False, "deliver": True}
        assert options == {"force": True, "demo": False, "deliver": False}
    elif kind == "weekly":
        assert first_options == options
        assert options["now"].isoformat() == params["now"] and options["include_notes"]
    elif kind == "compare":
        assert first_args == args == (params["snapshot"],)
    elif kind == "version-batch":
        assert first_args == args == ("batch",)
    if kind != "version-batch":
        assert exits == [RuntimeError, None]


def test_api_restart_recovery_profile_guard_and_private_ledger(tmp_path, monkeypatch):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("output_dir: run\ndiscovery:\n  interest_description: alpha\n", encoding="utf-8")
    app = create_app(cfg)
    def failed(self, snapshot):
        raise RuntimeError("fixture failure")
    monkeypatch.setattr("paperloom.reports.comparison.ComparisonService.generate", failed)
    for aid in ["2407.05600", "2407.05601"]:
        PaperLibraryStore(tmp_path / "run", "alpha").add({"paper": {
            "arxiv_id": aid, "version": 2, "title": "Frozen paper", "abstract": "Public source"}}, "Alpha")
    with TestClient(app) as client:
        payload = client.post("/api/jobs/compare", data={"papers": ["2407.05600v2", "2407.05601v2"]}).json()
        old = app.state.jobs.get(payload["id"])
        assert wait_job(app.state.jobs, old).status == "failed"
    app.state.jobs.executor.shutdown(wait=True)
    captured = []
    def succeeded(self, snapshot):
        captured.append(snapshot)
        return tmp_path / "run/result.html"
    monkeypatch.setattr("paperloom.reports.comparison.ComparisonService.generate", succeeded)
    app = create_app(cfg)
    with TestClient(app) as client:
        page = client.get("/generate").text
        assert f'data-retry-job="{old.id}"' in page
        assert client.get(f"/api/jobs/{old.id}").json()["status"] == "failed"
        assert client.get(f"/artifacts/.jobs/{old.id}.json").status_code == 404
        assert client.get(f"/artifacts/.JOBS/{old.id}.json").status_code == 404
        assert client.post(f"/api/jobs/{old.id}/retry", headers={"X-Paperloom-Profile": "beta"}).status_code == 409
        response = client.post(f"/api/jobs/{old.id}/retry")
        assert response.status_code == 202
        new = app.state.jobs.get(response.json()["id"])
        assert wait_job(app.state.jobs, new).status == "succeeded"
        assert captured[0]["sources"][0]["paper"]["version"] == 2
        assert "config" not in response.json() and "request" not in response.json()
        assert client.get(f"/api/jobs/{old.id}").status_code == 404
        assert f'data-job-id="{old.id}"' not in client.get("/generate").text
        assert client.post(f"/api/jobs/{old.id}/retry").json()["id"] == new.id


@pytest.mark.parametrize("status", ["queued", "running", "cancelling", "interrupted", "failed", "cancelled", "succeeded"])
def test_reading_turns_do_not_occupy_task_lists_or_pages(tmp_path, status):
    manager = JobManager(tmp_path)
    try:
        report = manager.submit("report", "report", lambda: None)
        wait_job(manager, report)
        reading = manager.submit("reading", "question", lambda: None)
        wait_job(manager, reading)
        manager._update(reading.id, status=status)
        assert [job.id for job in manager.recent(limit=1)] == [report.id]
        history = manager.history(1, size=1)
        assert history["pages"] == 1
        assert [item["id"] for item in history["items"]] == [report.id]
        assert manager.get(reading.id).status == status
    finally:
        stop(manager)

    restored = JobManager(tmp_path)
    try:
        assert restored.get(reading.id) is not None
        assert [job.id for job in restored.recent()] == [report.id]
        assert [item["id"] for item in restored.history(1)["items"]] == [report.id]
    finally:
        stop(restored)


def test_generate_page_excludes_reading_turns(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("output_dir: run\ndiscovery:\n  interest_description: fixture\n", encoding="utf-8")
    with TestClient(create_app(config)) as client:
        manager = client.app.state.jobs
        reading = manager.submit("reading", "question", lambda: None)
        wait_job(manager, reading)
        page = client.get("/generate").text
        assert "当前没有后台任务" in page
        assert f'data-job-id="{reading.id}"' not in page
        report = manager.submit("report", "report", lambda: None)
        wait_job(manager, report)
        page = client.get("/generate").text
        assert f'data-job-id="{report.id}"' in page
        assert f'data-job-id="{reading.id}"' not in page


def test_history_pages_retain_older_recoverable_failures_on_first_page(tmp_path):
    manager = JobManager(tmp_path)
    def fail(): raise RuntimeError("offline")
    old = manager.submit("report", "old failure", fail, profile_id="alpha",
                         request=request(tmp_path, arxiv_id="2407.05600", snapshot=None))
    wait_job(manager, old)
    try:
        for index in range(27):
            job = manager.submit("report", str(index), lambda: tmp_path / "result.html")
            wait_job(manager, job)
        first = manager.history(1)
        assert first["pages"] == 2 and old.id in {item["id"] for item in first["items"]}
        second = manager.history(2)
        assert len(second["items"]) == 3 and second["page"] == 2
        assert manager.history(-1)["page"] == 1
    finally:
        stop(manager)


def test_a_finished_task_returns_free_memory(tmp_path, monkeypatch):
    returned = []
    monkeypatch.setattr("paperloom.runtime.jobs.manager.return_free_memory", lambda: returned.append(1))
    manager = JobManager(tmp_path)
    try:
        assert wait_job(manager, manager.submit("report", "a", lambda: None)).status == "succeeded"
        deadline = time.monotonic() + 5
        while not returned and time.monotonic() < deadline:
            time.sleep(.01)
        assert returned == [1]
    finally:
        stop(manager)


def test_low_memory_limits_tasks_at_once_and_never_queues_reading_answers(tmp_path, monkeypatch):
    monkeypatch.setenv("PAPERLOOM_LOW_MEMORY", "1")
    manager = JobManager(tmp_path)
    release, started = threading.Event(), []

    def work(name):
        def run():
            started.append(name)
            release.wait(5)
        return run

    try:
        limited = [manager.submit("report" if i % 2 else "digest", str(i), work(str(i)))
                   for i in range(LOW_MEMORY_PARALLEL + 1)]
        answer = manager.submit("reading", "q", work("q"))
        deadline = time.monotonic() + 5
        while len(started) < LOW_MEMORY_PARALLEL + 1 and time.monotonic() < deadline:
            time.sleep(.01)
        assert sorted(started) == sorted([str(i) for i in range(LOW_MEMORY_PARALLEL)] + ["q"])
        assert manager.get(limited[-1].id).status == "queued"
        release.set()
        assert all(wait_job(manager, job).status == "succeeded" for job in [*limited, answer])
        assert started[-1] == str(LOW_MEMORY_PARALLEL)
    finally:
        release.set()
        stop(manager)


def test_pinned_recovery_does_not_coalesce_with_new_active_latest_request(tmp_path, monkeypatch):
    manager = JobManager(tmp_path, max_parallel=2)
    release, started = threading.Event(), threading.Event()
    recipe = request(tmp_path, arxiv_id="2407.05600", snapshot=None)
    def fail():
        task_checkpoint_data("paper", {"arxiv_id": "2407.05600", "version": 2, "metadata_status": "complete"})
        raise RuntimeError("lost")
    old = manager.submit("report", "latest", fail, request=recipe, profile_id="alpha", identity="latest-request")
    wait_job(manager, old)
    def query_latest():
        started.set()
        release.wait(5)
        return tmp_path / "newest.html"
    latest = manager.submit("report", "latest", query_latest, request=recipe, profile_id="alpha", identity="latest-request")
    assert started.wait(2)
    seen = []
    def fake_recovery(request, root, checkpoint):
        seen.append(checkpoint["paper"]["version"])
        return lambda: root / "v2.html"
    monkeypatch.setattr("paperloom.runtime.jobs.manager.recovery_runner", fake_recovery)
    try:
        retry = manager.retry(old.id, "alpha")
        assert retry.id != latest.id and wait_job(manager, retry).status == "succeeded"
        assert seen == [2]
        assert retry.result_url == "/artifacts/v2.html"
        assert manager.retry(old.id, "alpha").id == retry.id
    finally:
        release.set()
        stop(manager)


def test_shutdown_stops_active_work_at_checkpoint_and_preserves_recovery(tmp_path):
    from paperloom.runtime.jobs.task_runtime import task_checkpoint
    manager = JobManager(tmp_path, 1)
    started, proceed = threading.Event(), threading.Event()
    def work():
        task_checkpoint_data('paper', {'arxiv_id': '2407.05600', 'version': 2})
        started.set()
        proceed.wait(3)
        task_checkpoint()
        (tmp_path / 'should-not-publish').write_text('wrong')
    job = manager.submit('report', 'work', work,
        request=request(tmp_path, arxiv_id='2407.05600', snapshot=None), profile_id='alpha')
    assert started.wait(3)
    manager.close()
    proceed.set()
    manager.executor.shutdown(wait=True)
    assert not (tmp_path / 'should-not-publish').exists()
    assert manager.get(job.id).status == 'interrupted'
    restored = JobManager(tmp_path)
    try:
        assert restored.get(job.id).recoverable
    finally:
        stop(restored)


def test_report_retry_tracks_the_effective_figure_connection(tmp_path, monkeypatch):
    from paperloom.runtime.jobs.job_requests import request_runner

    config = AppConfig(profile_id='alpha')
    config.llm.figure_model_preset_id = 'one'
    monkeypatch.setenv(config.llm.base_url_env, 'https://main.example/v1')
    (tmp_path / 'config.yaml').write_text('model_presets:\n- {id: one, model: vision-a}\n- {id: alias, model: vision-a}\n')
    for prefix in ('ONE', 'ALIAS'):
        monkeypatch.setenv(f'PAPERLOOM_MODEL_{prefix}_API_KEY', 'private-key')
        monkeypatch.setenv(f'PAPERLOOM_MODEL_{prefix}_BASE_URL', 'https://images.example/secret-path')
    recipe = capture_request('report', config, tmp_path, arxiv_id='2407.05600')
    manager = JobManager(tmp_path)

    def fail():
        raise RuntimeError('failed')

    try:
        first = wait_job(manager, manager.submit('report', 'paper', fail, request=recipe, profile_id='alpha'))
        before = manager.report_retry_preview(first.id, config)
        config.llm.figure_model_preset_id = 'alias'
        alias = manager.report_retry_preview(first.id, config)
        assert before['token'] == alias['token'] and 'vision-a' in alias['message']
        monkeypatch.setenv('PAPERLOOM_MODEL_ALIAS_BASE_URL', 'https://new.example/secret-path')
        changed = manager.report_retry_preview(first.id, config)
        assert changed['token'] != before['token'] and 'new.example' in changed['message']
        assert '重新生成图示解读' in changed['message'] and '复用' in changed['message']
        for secret in ('private-key', 'secret-path'):
            assert secret not in json.dumps([recipe, before, changed])
        with pytest.raises(ValueError, match='先查看'):
            manager.retry(first.id, 'alpha', llm=config.llm)
        with pytest.raises(ValueError, match='已变化'):
            manager.retry(first.id, 'alpha', llm=config.llm, preview_token=before['token'])
        monkeypatch.setattr('paperloom.runtime.jobs.manager.recovery_runner', lambda *args: fail)
        child = manager.retry(first.id, 'alpha', llm=config.llm, preview_token=changed['token'])
        run = request_runner(manager.requests[child.id], tmp_path)
        monkeypatch.setattr('paperloom.reports.report_builder.PaperReportBuilder.build_arxiv_id',
                            lambda pipeline, *a, **kw: pipeline.clients.llm.enabled)
        assert run()
        monkeypatch.delenv('PAPERLOOM_MODEL_ALIAS_API_KEY')
        with pytest.raises(ValueError, match='提交后模型连接已变化'):
            run()
    finally:
        stop(manager)


def test_report_work_folders_live_only_while_a_task_can_resume_them(tmp_path, monkeypatch):
    work_root = tmp_path / ".jobs" / "report-work"

    def folder(name):
        path = work_root / (name * 32)
        path.mkdir(parents=True, exist_ok=True)
        (path / "paper.pdf").write_bytes(b"%PDF-1.7")
        return path

    attempts = []

    class Builder:
        def __init__(self, config, root): pass
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def build_arxiv_id(self, arxiv_id, **options):
            attempts.append(options.get("resume"))
            if arxiv_id == "2407.05600" and len(attempts) > 1:
                return tmp_path / "result.html"
            name = "a" if arxiv_id == "2407.05600" else "c"
            folder(name)
            task_checkpoint_data("report_work", {"id": name * 32})
            raise RuntimeError("model unavailable")

    monkeypatch.setattr("paperloom.reports.report_builder.PaperReportBuilder", Builder)
    orphan = folder("b")  # Left behind by an earlier nested workflow.
    manager = JobManager(tmp_path)
    try:
        assert not orphan.exists()
        first = manager.submit_request("report", request(tmp_path, arxiv_id="2407.05600"), identity="first")
        other = manager.submit_request("report", request(tmp_path, arxiv_id="2407.05601"), identity="other")
        assert wait_job(manager, first).status == wait_job(manager, other).status == "failed"
        assert (work_root / ("a" * 32)).is_dir() and (work_root / ("c" * 32)).is_dir()
        retry = manager.retry(first.id, "alpha")
        assert wait_job(manager, retry).status == "succeeded"
        assert attempts[-1] == {"id": "a" * 32}
        assert not (work_root / ("a" * 32)).exists()
        manager.delete_finished(other.id, "alpha")
        assert not (work_root / ("c" * 32)).exists()
    finally:
        stop(manager)


def test_only_resumable_task_kinds_offer_checkpoints(tmp_path):
    seen = {}
    manager = JobManager(tmp_path)
    try:
        for kind in ("report", "direction-overview", "version-batch", "digest"):
            job = manager.submit(kind, kind, lambda kind=kind: seen.__setitem__(kind, supports_task_checkpoints()))
            wait_job(manager, job)
    finally:
        stop(manager)
    assert seen == {"report": True, "direction-overview": True, "version-batch": False, "digest": False}


def test_a_task_kind_is_one_operation_the_queue_runs_recovers_and_classifies(tmp_path, monkeypatch):
    from paperloom.runtime.jobs import job_requests, manager as queue

    runs, attached = [], []

    def run(config, root, output_root, params, checkpoint):
        runs.append((dict(params), dict(checkpoint)))
        task_checkpoint_data("cursor", {"at": len(runs)})
        task_checkpoint_data("unrelated", {"kept": False})
        if len(runs) == 1:
            task_warning("Fixture source", "unreachable")
        return None

    operation = job_requests.Operation(
        run, lambda params: f"fixture note {sorted(params)}", checkpoint_keys=frozenset({"cursor"}),
        retry_parameters={"notify": False}, failure_component="Fixture source", recorded_connection=False,
        after_retry=lambda root, request, job_id: attached.append(job_id))
    monkeypatch.setitem(job_requests.OPERATIONS, "fixture", operation)
    monkeypatch.setitem(queue.JOB_LABELS, "fixture", "Fixture task")
    manager = JobManager(tmp_path)
    try:
        first = wait_job(manager, manager.submit_request("fixture", request(tmp_path, "fixture", notify=True),
                                                         identity="fixture"))
        assert first.status == "failed" and first.detail == "任务失败：unreachable"
        assert first.recoverable and first.recovery_note == "fixture note ['notify']"
        assert manager.checkpoints[first.id] == {"cursor": {"at": 1}}
        retry = wait_job(manager, manager.retry(first.id, "alpha"))
        assert retry.status == "succeeded" and attached == [retry.id]
        assert runs[1] == ({"notify": False}, {"cursor": {"at": 1}})
    finally:
        stop(manager)
