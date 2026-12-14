from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import subprocess
import sys
import time

import pytest

from paperloom.config import AppConfig
from paperloom.runtime.jobs.job_requests import capture_request
from paperloom.papers.models import Paper, ParsedPaper, VerifiedMetadata, FigureCandidate
from paperloom.reports.report_builder import PaperReportBuilder
from paperloom.reports.report import ReportGenerator
from paperloom.reports.report_checkpoint import ReportCheckpoint, bind_report_checkpoint, CheckpointWriteError
from paperloom.runtime.jobs.task_runtime import TaskHooks, TaskCancelled, bind_task_hooks
from paperloom.utils import read_json, write_json
from paperloom.runtime.jobs.manager import JobManager
from fastapi.testclient import TestClient
from paperloom.web import create_app
from paperloom.runtime.jobs.task_runtime import task_checkpoint_data, task_warning


def paper():
    return Paper.from_dict({"arxiv_id": "2407.05600", "title": "Checkpoint Paper", "version": 2,
                            "abstract": "Original abstract", "metadata_status": "complete"})


def setup(tmp_path):
    config = AppConfig(output_dir=str(tmp_path / "run"), profile_id="alpha")
    config.llm.max_chunk_chars = 4000
    # These legacy crash/fallback scenarios deliberately finish one call at a time.
    config.llm.analysis_workers = 1
    config.obsidian.enabled = False
    valid_report = (
        "# Checkpoint Paper\n\n## 研究问题与背景\n背景。\n\n## 核心方法\nEvidence\n\n"
        "## 实验设置\n设置。\n\n## 关键结果\n结果。\n\n## 局限性\n局限。"
    )
    llm = SimpleNamespace(enabled=True, chat=Mock(return_value=valid_report),
                          client=SimpleNamespace(base_url="https://fixture.invalid/v1"))
    clients = SimpleNamespace(
        llm=llm, reporter=ReportGenerator(llm, config.llm), alphaxiv=None,
        verifier=SimpleNamespace(verify=Mock(return_value=VerifiedMetadata(title=paper().title))),
        arxiv=SimpleNamespace(download_pdf=Mock(side_effect=lambda p, target: target.write_bytes(b"fixture PDF v2"))),
        parser=SimpleNamespace(parse=Mock(return_value=ParsedPaper("A" * 9000, ["A" * 9000]))),
        arxiv_html=SimpleNamespace(fetch=Mock(return_value=[])))
    return config, clients


def wait_job(manager, identifier):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        job = manager.get(identifier)
        if job.status not in {"queued", "running", "cancelling"}:
            return job
        time.sleep(.01)
    pytest.fail("task did not finish")


def stop(manager):
    manager.close()
    manager.executor.shutdown(wait=True)


@pytest.mark.parametrize("stage", ["download", "parse", "empty_text"])
def test_pdf_failure_is_failed_even_when_abstract_report_is_saved(tmp_path, monkeypatch, stage):
    config, clients = setup(tmp_path)
    monkeypatch.setattr("paperloom.reports.report_builder.PaperResolver.resolve", lambda *a, **k: deepcopy(paper()))
    if stage == "download":
        clients.arxiv.download_pdf.side_effect = RuntimeError("PDF download failed")
    elif stage == "parse":
        clients.parser.parse.side_effect = ValueError("PDF parse failed")
    else:
        clients.parser.parse.return_value = ParsedPaper("", [])
    root = Path(config.output_dir)
    manager = JobManager(root)
    recipe = capture_request("report", config, tmp_path, arxiv_id=paper().arxiv_id)
    try:
        job = manager.submit("report", "fixture",
                             lambda: PaperReportBuilder(config, tmp_path, clients=clients).build_arxiv_id(paper().arxiv_id),
                             request=recipe, profile_id="alpha")
        failed = wait_job(manager, job.id)
        assert failed.status == "failed"
        assert failed.progress is None and "PDF" in failed.detail
        assert failed.result_url and failed.recoverable
        assert not failed.report_progress["parsed"]
        assert failed.report_progress["resumable"]
        assert next(root.glob("*/reports/*/report.md")).is_file()
        # Old warning-success records are corrected when loading the queue.
        record_path = root / ".jobs" / f"{job.id}.json"
        record = read_json(record_path)
        record["job"].update(status="succeeded_with_warnings", progress=100, detail="任务已完成")
    finally:
        stop(manager)
    write_json(record_path, record)
    manager = JobManager(root)
    try:
        restored = manager.get(job.id)
        assert restored.status == "failed" and restored.progress is None
        assert read_json(record_path)["job"]["status"] == "failed"
    finally:
        stop(manager)


@pytest.mark.parametrize("completed_chunks", [1, 3])
def test_fallback_after_restart_resumes_remaining_chunks_and_preserves_old_report(tmp_path, monkeypatch, completed_chunks):
    config, clients = setup(tmp_path)
    monkeypatch.setattr("paperloom.reports.report_builder.PaperResolver.resolve", lambda *a, **k: deepcopy(paper()))
    monkeypatch.setattr("paperloom.reports.report_builder.PaperReportBuilder", lambda cfg, root: PaperReportBuilder(cfg, root, clients=clients))
    clients.llm.chat.side_effect = [f"chunk {i} evidence" for i in range(completed_chunks)] + [TimeoutError("offline fixture")]
    root = Path(config.output_dir)
    manager = JobManager(root)
    request = capture_request("report", config, tmp_path, arxiv_id=paper().arxiv_id, snapshot=paper().to_dict())
    first = manager.submit_request("fixture", request, identity="checkpoint-report")
    first = wait_job(manager, first.id)
    assert first.status == "succeeded_with_warnings"
    assert first.report_progress["chunks_done"] == completed_chunks and first.report_progress["resumable"]
    old_report = next(root.glob("*/reports/*/report.md"))
    assert read_json(old_report.with_name("metadata.json"))["report_quality"] == "abstract"
    old_content = old_report.read_bytes()
    identifier = first.id
    stop(manager)

    clients.llm.chat.reset_mock(side_effect=True)
    manager = JobManager(root)
    try:
        child = manager.retry(identifier, "alpha")
        recovered = wait_job(manager, child.id)
        assert recovered.status == "succeeded"
        assert clients.llm.chat.call_count == (3 - completed_chunks) + 1
        assert clients.arxiv.download_pdf.call_count == clients.parser.parse.call_count == 1
        assert recovered.report_progress == {"parsed": True, "chunks_done": 3, "chunks_total": 3,
                                             "report_ready": True, "resumable": False}
        assert old_report.read_bytes() == old_content
        assert len(list(root.glob("*/reports/*/report.md"))) == 2
        assert manager.retry(identifier, "alpha").id == child.id
        with pytest.raises(ValueError):
            manager.retry(child.id, "alpha")
    finally:
        stop(manager)


def prepared(tmp_path):
    config, clients = setup(tmp_path)
    checkpoint = ReportCheckpoint(config.output_dir, config, paper())
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"source PDF")
    parsed = clients.parser.parse.return_value
    checkpoint.save_parsed(parsed, pdf)
    return config, clients, checkpoint, parsed


def generate(clients, checkpoint, parsed):
    with bind_report_checkpoint(checkpoint):
        return clients.reporter.generate(paper(), VerifiedMetadata(title=paper().title), parsed, [])


def test_shard_policy_keeps_unrelated_figure_checkpoints(tmp_path):
    config, clients, checkpoint, _ = prepared(tmp_path)
    checkpoint.configure_model(config.llm, clients.llm)
    checkpoint.put("figure-1", ["same image"], "reading", finish_reason="stop")
    config.llm.shard_mode = "chapter"
    config.llm.context_window_tokens = 131072
    checkpoint.configure_model(config.llm, clients.llm)
    assert checkpoint.get("figure-1", ["same image"]) == "reading"
    assert checkpoint.get("figure-1", ["changed image"]) is None


def test_final_integration_failure_reuses_all_chunks_and_completed_report(tmp_path):
    config, clients, checkpoint, parsed = prepared(tmp_path)
    clients.llm.chat.side_effect = ["chunk1", "chunk2", "chunk3", RuntimeError("synthesis failure")]
    with pytest.raises(RuntimeError):
        generate(clients, checkpoint, parsed)
    assert checkpoint.state["chunks_done"] == 3 and not checkpoint.state["report_ready"]
    clients.llm.chat.reset_mock(side_effect=True)
    restored = ReportCheckpoint(config.output_dir, config, paper(), {"id": checkpoint.root.name})
    target = tmp_path / "new"
    target.mkdir()
    parsed = restored.restore_parsed(target)
    first = generate(clients, restored, parsed)
    assert clients.llm.chat.call_count == 1
    assert generate(clients, restored, parsed) == first
    assert clients.llm.chat.call_count == 1


def test_request_timeout_change_reuses_completed_model_responses(tmp_path):
    config, clients, checkpoint, parsed = prepared(tmp_path)
    first = generate(clients, checkpoint, parsed)
    clients.llm.chat.reset_mock()
    config.llm.request_timeout_seconds = 720
    config.llm.short_request_timeout_seconds = 240
    assert generate(clients, checkpoint, parsed) == first
    clients.llm.chat.assert_not_called()


def test_higher_report_limit_keeps_confirmed_steps_and_rebuilds_legacy_notes(tmp_path):
    config, clients, checkpoint, parsed = prepared(tmp_path)
    generate(clients, checkpoint, parsed)
    clients.llm.chat.reset_mock()
    config.llm.report_output_limit = 32768
    for name in ("chunk-1", "report-rewrite"):
        path = checkpoint.root / f"{name}.json"
        record = read_json(path)
        del record["finish_reason"]  # Simulate the legacy on-disk format.
        write_json(path, record)
    write_json(checkpoint.root / "chunk-2.json", ["malformed checkpoint"])
    restored = ReportCheckpoint(config.output_dir, config, paper(), {"id": checkpoint.root.name})
    parsed = restored.restore_parsed(tmp_path / "restored")
    generate(clients, restored, parsed)
    assert clients.llm.chat.call_count == 3
    assert read_json(restored.root / "chunk-1.json")["finish_reason"] == "stop"


@pytest.mark.parametrize("change", ["model", "endpoint", "temperature", "chunks", "prompt", "source", "parser"])
def test_incompatible_processing_inputs_are_not_reused(tmp_path, monkeypatch, change):
    config, clients, checkpoint, parsed = prepared(tmp_path)
    generate(clients, checkpoint, parsed)
    clients.llm.chat.reset_mock()
    if change == "model":
        config.llm.model = "different-model"
    elif change == "endpoint":
        clients.llm.client.base_url = "https://other.invalid/v1"
    elif change == "temperature":
        config.llm.temperature = .8
    elif change == "chunks":
        config.llm.max_chunk_chars = 5000
    elif change == "prompt":
        monkeypatch.setattr("paperloom.reports.synthesis.EXTRACTION_SYSTEM", "Changed extraction instructions")
    elif change == "source":
        pdf = tmp_path / "paper.pdf"
        pdf.write_bytes(b"different source PDF")
        checkpoint.save_parsed(parsed, pdf)
    else:
        checkpoint.pdf_config["max_pages"] += 1
        checkpoint.save_parsed(parsed, tmp_path / "paper.pdf")
    generate(clients, checkpoint, parsed)
    # A changed extraction prompt regenerates chunks; identical resulting notes
    # may still permit synthesis reuse because its exact input has not changed.
    assert clients.llm.chat.call_count >= (2 if change == "chunks" else 3)


def test_source_integrity_missing_cache_and_revision_change(tmp_path):
    config, clients, checkpoint, parsed = prepared(tmp_path)
    target = tmp_path / "target"
    target.mkdir()
    checkpoint.root.joinpath("paper.pdf").write_bytes(b"tampered")
    assert checkpoint.restore_parsed(target) is None
    checkpoint.save_parsed(parsed, tmp_path / "paper.pdf")
    raw = read_json(checkpoint.root / "parsed.json")
    raw["parsed"]["text"] = "altered extracted text"
    write_json(checkpoint.root / "parsed.json", raw)
    assert checkpoint.restore_parsed(target) is None
    changed = paper()
    changed.version = 3
    replacement = ReportCheckpoint(config.output_dir, config, changed, {"id": checkpoint.root.name})
    assert replacement.root != checkpoint.root and checkpoint.root.exists()
    missing = ReportCheckpoint(config.output_dir, config, paper(), {"id": "a" * 32})
    assert missing.root.name != "a" * 32
    traversal = ReportCheckpoint(config.output_dir, config, paper(), {"id": "../outside"})
    assert traversal.root.parent == checkpoint.root.parent


def test_corrupt_chunk_regenerates_only_that_step_and_ignores_empty_response(tmp_path):
    config, clients, checkpoint, parsed = prepared(tmp_path)
    generate(clients, checkpoint, parsed)
    checkpoint.root.joinpath("chunk-2.json").write_text("{invalid", encoding="utf-8")
    clients.llm.chat.reset_mock()
    generate(clients, checkpoint, parsed)
    assert clients.llm.chat.call_count == 1
    checkpoint.root.joinpath("chunk-2.json").write_text("{}", encoding="utf-8")
    clients.llm.chat.return_value = ""
    with pytest.raises(ValueError, match="空内容"):
        generate(clients, checkpoint, parsed)
    assert read_json(checkpoint.root / "chunk-2.json") == {}


def test_cancel_inflight_keeps_completed_chunk_for_next_attempt(tmp_path):
    config, clients, checkpoint, parsed = prepared(tmp_path)
    cancelled = False
    def response(*args):
        nonlocal cancelled
        cancelled = True
        return "completed before cancellation boundary"
    clients.llm.chat.side_effect = response
    with bind_task_hooks(TaskHooks(lambda *a: None, lambda *a: None, lambda: cancelled)):
        with pytest.raises(TaskCancelled):
            generate(clients, checkpoint, parsed)
    assert read_json(checkpoint.root / "chunk-1.json")["text"] == "completed before cancellation boundary"
    clients.llm.chat.reset_mock(side_effect=True)
    generate(clients, checkpoint, parsed)
    assert clients.llm.chat.call_count == 3


def test_failed_checkpoint_write_stops_without_marking_chunk_complete(tmp_path, monkeypatch):
    config, clients, checkpoint, parsed = prepared(tmp_path)
    import paperloom.reports.report_checkpoint as module
    original = module.write_json
    def fail(path, value):
        if path.name == "chunk-1.json":
            raise OSError("disk full")
        original(path, value)
    monkeypatch.setattr(module, "write_json", fail)
    with pytest.raises(CheckpointWriteError):
        generate(clients, checkpoint, parsed)
    assert clients.llm.chat.call_count == 1
    assert checkpoint.state["chunks_done"] == 0


def test_retired_annotation_stage_never_writes_a_checkpoint(tmp_path, monkeypatch):
    config, clients, checkpoint, parsed = prepared(tmp_path)
    clients.llm.chat.return_value = '### Table 1: Scores\n\n|Model|Score|\n|---|---|\n|A|91.2|'
    import paperloom.reports.report_checkpoint as module
    original = module.write_json
    def fail(path, value):
        if path.name == 'table-annotations.json':
            raise OSError('disk full')
        original(path, value)
    monkeypatch.setattr(module, 'write_json', fail)
    generate(clients, checkpoint, parsed)
    assert not (checkpoint.root / "table-annotations.json").exists()


@pytest.mark.parametrize('filename', ['metadata.json', 'method-figures.json'])
def test_final_artifact_write_failure_remains_resumable(tmp_path, monkeypatch, filename):
    config, clients = setup(tmp_path)
    checkpoint = ReportCheckpoint(config.output_dir, config, paper())
    import paperloom.reports.report_publication as publication
    import paperloom.reports.report_builder as report_builder
    module = publication if filename == "metadata.json" else report_builder
    original = module.write_json
    def fail(path, value):
        if path.name == filename:
            raise OSError('disk full')
        original(path, value)
    monkeypatch.setattr(module, 'write_json', fail)
    with bind_report_checkpoint(checkpoint), pytest.raises(OSError):
        PaperReportBuilder(config, tmp_path, clients=clients).process_paper(paper(), Path(config.output_dir) / '2026-10-02', False)
    assert checkpoint.state['resumable'] is True


def test_checkpoint_survives_abrupt_process_exit(tmp_path):
    code = '''
import os, sys
from pathlib import Path
from types import SimpleNamespace
from paperloom.config import AppConfig
from paperloom.papers.models import Paper, ParsedPaper, VerifiedMetadata
from paperloom.reports.report import ReportGenerator
from paperloom.reports.report_checkpoint import ReportCheckpoint, bind_report_checkpoint
root = Path(sys.argv[1])
config = AppConfig(output_dir=str(root), profile_id="alpha")
config.llm.max_chunk_chars = 4000
config.llm.analysis_workers = 1
p = Paper.from_dict({"arxiv_id": "2407.05600", "title": "Checkpoint Paper", "version": 2, "abstract": "Original abstract", "metadata_status": "complete"})
cp = ReportCheckpoint(root, config, p)
(root / "identifier").write_text(cp.root.name)
calls = 0
def chat(*args):
 global calls
 calls += 1
 if calls == 2: os._exit(77)
 return "saved evidence"
llm = SimpleNamespace(enabled=True, chat=chat, client=None)
with bind_report_checkpoint(cp):
 ReportGenerator(llm, config.llm).generate(p, VerifiedMetadata(), ParsedPaper("A" * 9000, ["A" * 9000]), [])
'''
    result = subprocess.run([sys.executable, "-c", code, str(tmp_path)], capture_output=True, timeout=15)
    assert result.returncode == 77, result.stderr.decode(errors="replace")
    config, clients = setup(tmp_path)
    config.output_dir = str(tmp_path)
    clients.llm.client = None
    restored = ReportCheckpoint(tmp_path, config, paper(), {"id": (tmp_path / "identifier").read_text()})
    generate(clients, restored, clients.parser.parse.return_value)
    assert clients.llm.chat.call_count == 3


def test_figure_explanations_reused_with_verified_image(tmp_path):
    config, clients, checkpoint, parsed = prepared(tmp_path)
    figure_path = tmp_path / "figure.png"
    figure_path.write_bytes(b"fixture image")
    clients.llm.describe_figure = Mock(return_value="核对过图片的中文解读。")
    def run():
        with bind_report_checkpoint(checkpoint):
            clients.reporter.generate(paper(), VerifiedMetadata(), parsed, [FigureCandidate(figure_path, 1, "Figure 1")])
    run()
    run()
    assert clients.llm.describe_figure.call_count == 1
    figure_path.write_bytes(b"changed image")
    run()
    assert clients.llm.describe_figure.call_count == 2


def test_experiment_reading_follows_selected_asset_on_resume(tmp_path):
    from paperloom.reports.report_figures import experiment_material, render_experiment_figures

    _, clients, checkpoint, parsed = prepared(tmp_path)
    path = tmp_path / "figure.png"
    figure = FigureCandidate(path, 1, "Figure 3: Comparison.", role="experiment")
    clients.llm.describe_figure = Mock(side_effect=[RuntimeError("no vision"), "新裁图中实线与虚线分开。"])
    clients.llm.chat.return_value = "作者比较了训练集和测试集。"
    with bind_report_checkpoint(checkpoint):
        path.write_bytes(b"first asset")
        for _ in range(2):
            clients.reporter.explain_figure(0, paper(), figure, parsed)
            assert figure.explanation_basis == "text"
            assert "仅依据原文图注及正文" in render_experiment_figures("", [figure])
        assert clients.llm.chat.call_count == clients.llm.describe_figure.call_count == 1
        path.write_bytes(b"replacement crop")
        clients.reporter.explain_figure(0, paper(), figure, parsed)
        assert figure.explanation_basis == "visual"
        assert clients.llm.describe_figure.call_count == 2
        assert figure.explanation not in experiment_material([figure])
        report = render_experiment_figures("## 关键结果\n\n[[实验图:figure-3]]", [figure])
        assert report.count(figure.explanation) == 1
        assert "仅依据原文图注及正文" not in report


@pytest.mark.parametrize("vault_exists", [True, False])
def test_obsidian_auto_sync_skips_model_when_report_has_summary(tmp_path, vault_exists):
    config, clients = setup(tmp_path)
    vault = tmp_path / "vault"
    if vault_exists:
        vault.mkdir()
    config.obsidian.enabled = True
    config.obsidian.vault_path = str(vault)
    clients.reporter.compose = Mock(return_value="# Checkpoint Paper\n\n## 一句话总结\n\n已有摘要。")
    builder = PaperReportBuilder(config, tmp_path, clients=clients)
    checkpoint = ReportCheckpoint(builder.output_root, config, paper())
    stages, warnings = [], []
    hooks = TaskHooks(lambda detail, percent: stages.append(percent),
                      lambda component, message: warnings.append(component), lambda: False)
    with bind_task_hooks(hooks), bind_report_checkpoint(checkpoint):
        result = builder.process_paper(paper(), builder.output_root / "2026-12-14", False)
    clients.llm.chat.assert_not_called()
    assert result.report_path.is_file() and 94 not in stages
    assert bool(checkpoint.state.get("obsidian_synced")) == vault_exists
    assert ("Obsidian 同步" in warnings) == (not vault_exists)
    if vault_exists:
        assert stages[-4:] == [90, 92, 97, 99]


def test_obsidian_retry_shows_saved_report_and_current_attempt(tmp_path, monkeypatch):
    import json
    import threading

    import httpx
    from openai import OpenAI
    from paperloom.runtime.model_access.llm import LLMClient, ReportOutputError

    path = tmp_path / "config.yaml"
    path.write_text("output_dir: run\ndiscovery:\n  interest_description: alpha\n", encoding="utf-8")
    app = create_app(path)
    config, clients = setup(tmp_path)
    config.obsidian.enabled = True
    vault = tmp_path / "vault"
    vault.mkdir()
    config.obsidian.vault_path = str(vault)
    config.llm.request_timeout_seconds = 75
    clients.reporter.compose = Mock(side_effect=ReportOutputError("精读改写传输中断"))
    first, retry = threading.Event(), threading.Event()
    release_first, release_retry = threading.Event(), threading.Event()
    attempts = []

    def respond(request):
        attempts.append(request)
        if len(attempts) == 1:
            first.set()
            release_first.wait(10)
            return httpx.Response(502, json={"error": {"message": "private upstream error"}})
        retry.set()
        release_retry.wait(10)
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "精炼摘要。"},
                                                      "finish_reason": "stop", "index": 0}]})

    monkeypatch.setenv("LLM_API_KEY", "fixture")
    monkeypatch.setenv("LLM_BASE_URL", "https://fixture.invalid/v1")
    monkeypatch.setattr("paperloom.runtime.model_access.llm.OpenAI", lambda **kw: OpenAI(
        **kw, http_client=httpx.Client(transport=httpx.MockTransport(respond))))
    monkeypatch.setattr("paperloom.reports.report_builder.PaperResolver.resolve", lambda *a, **k: paper())
    stages = []
    progress = app.state.jobs._progress

    def record(job_id, detail, percent):
        stages.append(percent)
        progress(job_id, detail, percent)

    monkeypatch.setattr(app.state.jobs, "_progress", record)
    clients.llm = LLMClient(config.llm)
    builder = PaperReportBuilder(config, tmp_path, clients=clients)
    with TestClient(app) as client:
        try:
            job = app.state.jobs.submit("report", "fixture", lambda: builder.build_arxiv_id(paper().arxiv_id))
            assert first.wait(10)
            initial = client.get(f"/api/jobs/{job.id}").json()
            assert initial["progress"] == 94 and "精炼摘要" in initial["detail"]
            first_request, = initial["model_requests"].values()
            assert first_request["timeout"] == "75 秒" and "重试" not in first_request["detail"]
            assert initial["result_url"].endswith("/report.html")
            assert client.get(initial["result_url"]).status_code == 200
            release_first.set()
            assert retry.wait(10)
            current = client.get(f"/api/jobs/{job.id}").json()
            second_request, = current["model_requests"].values()
            assert second_request["started_at"] > first_request["started_at"]
            assert current["step_started_at"] == initial["step_started_at"]
            assert current["result_url"] == initial["result_url"] and current["status"] == "running"
            page = client.get("/generate").text
            for phrase in ("HTTP 502", "第 2 次请求", "正在重试", "75 秒", "查看本地报告", second_request["started_at"]):
                assert phrase in page
            assert "private upstream error" not in page
        finally:
            release_first.set()
            release_retry.set()
            done = wait_job(app.state.jobs, job.id)
            clients.llm.close()
        assert stages[-5:] == [90, 92, 94, 97, 99]
        assert done.progress == 100 and done.result_url == initial["result_url"]
        assert [warning["component"] for warning in done.warnings] == ["LLM 深度报告"]
        final_page = client.get("/generate").text
        assert len(attempts) == 2 and "正在重试" not in final_page
        assert "Obsidian 同步完成" in final_page and "data-step-started-at" not in final_page
        log = next((tmp_path / "run/.jobs/report-work").glob("*/model-requests.jsonl"))
        events = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        assert [(e["attempt"], e["status"]) for e in events if e["event"] == "finished"
                and e["stage"] == "obsidian-summary"] == [(1, 502), (2, None)]


def test_report_recovery_ui_api_progress_and_private_cache(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    path.write_text("output_dir: run\ndiscovery:\n  interest_description: alpha\n", encoding="utf-8")
    app = create_app(path)
    def fallback():
        task_checkpoint_data("paper", {**paper().to_dict(), "title": "SVG <Title> & Results"})
        task_checkpoint_data("report_work", {"id": "a" * 32})
        task_checkpoint_data("report_progress", {"parsed": True, "chunks_done": 2, "chunks_total": 3,
                                                  "report_ready": False, "resumable": True})
        task_warning("LLM", "fixture fallback")
        return tmp_path / "run/fallback.html"
    config = AppConfig(output_dir=str(tmp_path / "run"), profile_id="alpha")
    recipe = capture_request("report", config, tmp_path, arxiv_id=paper().arxiv_id)
    with TestClient(app) as client:
        job = app.state.jobs.submit("report", "fixture", fallback, request=recipe, profile_id="alpha")
        wait_job(app.state.jobs, job.id)
        page = client.get("/generate").text
        assert "继续全文分析" in page and "分片 2/3" in page
        assert '<p class="job-paper-title">SVG &lt;Title&gt; &amp; Results</p>' in page
        assert f'data-retry-job="{job.id}"' in page and "打开结果" in page
        private = tmp_path / "run/.jobs/report-work" / ("a" * 32) / "chunk-1.json"
        write_json(private, {"text": "private evidence"})
        assert client.get(f"/artifacts/.jobs/report-work/{'a' * 32}/chunk-1.json").status_code == 404
        payload = client.get(f"/api/jobs/{job.id}").json()
        assert payload["report_progress"]["chunks_done"] == 2
        assert payload["paper_title"] == "SVG <Title> & Results"
        assert "report_work" not in payload and "checkpoint" not in payload
        assert client.post(f"/api/jobs/{job.id}/retry", headers={"X-Paperloom-Profile": "beta"}).status_code == 409
        monkeypatch.setattr("paperloom.runtime.jobs.manager.recovery_runner", lambda *a: lambda: tmp_path / "run/full.html")
        response = client.post(f"/api/jobs/{job.id}/retry")
        assert response.status_code == 202
        wait_job(app.state.jobs, response.json()["id"])
        assert client.post(f"/api/jobs/{job.id}/retry").json()["id"] == response.json()["id"]


def test_local_pdf_change_and_checkpoint_path_cannot_escape_storage(tmp_path):
    config, clients, checkpoint, parsed = prepared(tmp_path)
    target = tmp_path / "target"
    target.mkdir()
    new_pdf = tmp_path / "new.pdf"
    new_pdf.write_bytes(b"new local revision")
    assert checkpoint.restore_parsed(target, new_pdf) is None
    record = read_json(checkpoint.root / "parsed.json")
    record["files"]["../outside.txt"] = "anything"
    write_json(checkpoint.root / "parsed.json", record)
    assert checkpoint.restore_parsed(target) is None
    assert not target.parent.joinpath("outside.txt").exists()


def test_changed_prompt_recomputes_without_component_warning(tmp_path):
    from paperloom.reports.report_checkpoint import ReportCheckpoint
    config, clients = setup(tmp_path)
    warnings, progress = [], []
    hooks=TaskHooks(lambda text,pct: progress.append(text), lambda *args: warnings.append(args), lambda:False)
    with bind_task_hooks(hooks):
        checkpoint=ReportCheckpoint(tmp_path,config,paper())
        checkpoint.put('report',['old prompt'],'# Saved report')
        assert checkpoint.get('report',['new prompt']) is None
    assert not warnings
    assert any('重新生成' in text for text in progress)


def test_previous_parser_policy_is_reparsed_without_deleting_saved_work(tmp_path):
    config, clients, checkpoint, parsed = prepared(tmp_path)
    record_path = checkpoint.root / 'parsed.json'
    record = read_json(record_path)
    record['version'] = 2  # previous policy always preferred installed Docling
    write_json(record_path, record)
    previous = record_path.read_bytes()
    resumed = ReportCheckpoint(config.output_dir, config, paper(), {'id': checkpoint.root.name})
    assert resumed.restore_parsed(tmp_path / 'new') is None
    assert record_path.read_bytes() == previous
    assert (checkpoint.root / 'paper.pdf').is_file()


def test_selected_figure_recovery_checks_asset_and_source(tmp_path):
    from paperloom.reports.report_checkpoint import ReportCheckpoint
    from paperloom.papers.models import FigureCandidate
    config, _ = setup(tmp_path)
    cp = ReportCheckpoint(tmp_path, config, paper())
    cp.source = 'pdf-signature'
    image = tmp_path/'image.png'
    image.write_bytes(b'figure contents')
    cp.save_selection([FigureCandidate(image, 2, 'Figure 3: example', role='experiment')])
    restored = cp.restore_selection(tmp_path/'retry')
    assert restored[0].path.read_bytes() == image.read_bytes() and restored[0].role == 'experiment'
    cp.source = 'another-pdf'
    assert cp.restore_selection(tmp_path/'retry') is None
    cp.source = 'pdf-signature'
    (cp.root/'selection/0.png').write_bytes(b'changed')
    assert cp.restore_selection(tmp_path/'retry') is None
    (cp.root/'selection.json').write_text('{truncated')
    assert cp.restore_selection(tmp_path/'retry') is None


def test_generated_report_republishes_saved_figure_and_exact_source(tmp_path):
    import fitz
    from paperloom.reports.report_revision import revise_report
    from paperloom.reports.report_publication import GeneratedReport
    from paperloom.reports.tables import ReportTables
    from paperloom.sources.source_spans import source_spans

    config, clients = setup(tmp_path)
    pdf = tmp_path / "fixture.pdf"
    image = tmp_path / "plot.png"
    with fitz.open() as document:
        page = document.new_page()
        page.insert_text((40, 60), "The comparison uses the same evaluation settings for both methods.")
        page.get_pixmap().save(image)
        document.save(pdf)
    with fitz.open(pdf) as document:
        physical_text = document[0].get_text("text")
    figure = FigureCandidate(image, 1, "Figure 2: Evaluation", role="experiment", kind="page_figure",
                             explanation="两组使用相同的评测设置。", explanation_basis="image")
    parsed = ParsedPaper(physical_text, [physical_text], figures=[figure])
    clients.parser.parse.return_value = parsed
    source_id = next(iter(source_spans(parsed)))
    draft = "# Paper\n\n## 关键结果\n\n共同设置 [[证据ID:" + source_id + "]]\n\n[[实验图:figure-2]]"
    clients.reporter.compose = Mock(return_value=GeneratedReport(draft, ReportTables(()), draft))
    root = Path(config.output_dir)
    with PaperReportBuilder(config, tmp_path, clients=clients) as pipeline:
        original = pipeline.build_arxiv_id("2407.05600v2", snapshot=paper(), local_pdf=pdf)
    original_bytes = original.read_bytes()
    rid = original.with_suffix(".html").relative_to(root).as_posix()
    revised = revise_report(root, config, None, "2407.05600v2", rid, "publish", "123456abcdef", "2026-11-26")
    assert original.read_bytes() == original_bytes and revised != original
    for output in (original, revised):
        content = output.read_text(encoding="utf-8")
        assert "[1](paper.pdf#page=1)" in content and figure.explanation in content
        citations = read_json(output.with_name("evidence.json"))["citations"]
        assert [c["source_id"] for c in citations] == [source_id]
        row, = read_json(output.with_name("experiment-figures.json"))
        assert row["explanation_basis"] == "image"
        assert output.with_name(row["filename"]).read_bytes() == image.read_bytes()


def test_invalid_complete_rewrite_delivers_fact_draft_not_full_or_abstract(tmp_path, monkeypatch):
    config, clients = setup(tmp_path)
    clients.llm.chat.side_effect = ['chunk evidence'] * 3 + ['# Incomplete structure']
    monkeypatch.setattr('paperloom.reports.report_builder.PaperResolver.resolve', lambda *a, **k: paper())
    root = Path(config.output_dir)
    manager = JobManager(root)
    request = capture_request('report', config, tmp_path, arxiv_id=paper().arxiv_id)
    try:
        builder = PaperReportBuilder(config, tmp_path, clients=clients)
        job = manager.submit('report', 'fixture', lambda: builder.build_arxiv_id(paper().arxiv_id),
                             request=request, profile_id='alpha')
        done = wait_job(manager, job.id)
        assert done.status == 'succeeded_with_warnings' and done.result_url
        assert done.report_progress['fact_draft'] and not done.report_progress['report_ready']
        assert not done.report_progress['resumable']
        meta = next(root.glob('*/reports/*/metadata.json'))
        assert read_json(meta)['report_delivery'] == 'fact_draft'
        assert '精读改写未通过' in meta.with_name('report.md').read_text(encoding='utf-8')
        assert meta.with_name('report-fact-draft.md').is_file()
    finally:
        stop(manager)
