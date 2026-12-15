import json
from pathlib import Path
import runpy

from fastapi.testclient import TestClient
import pytest

from paperloom.config import load_config
from paperloom.runtime.process_settings import runtime_pdf
from paperloom.papers.models import Author, Paper
from paperloom.profiles.overview_downloads import OverviewDownloads
from paperloom.reports.report import ReportGenerator
from paperloom.reports.report_checkpoint import ReportCheckpoint
from paperloom.runtime.jobs.job_requests import capture_request, restore_config
from paperloom.runtime.jobs.manager import LOW_MEMORY_PARALLEL
from paperloom.runtime.research_clients import ResearchClients
from paperloom.sources.pdf_pipeline import PDFParser
from paperloom.versions.version_batch import VersionSyncBatch
from paperloom import web as web_module
from paperloom.web import create_app
from paperloom.web.browser_access import BrowserAccess, public_host, resolve_browser_access


def _migrate_module():
    script = Path(__file__).resolve().parents[2] / "scripts/linux/migrate.py"
    return runpy.run_path(str(script))


def test_low_memory_limits_pdf_work_not_model_requests(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    original = (
        "output_dir: run\n"
        "llm: {analysis_workers: 4, scoring_workers: 5, shard_mode: chapter}\n"
        "pdf: {parser: docling, use_docling_if_available: true}\n"
    )
    path.write_text(original, encoding="utf-8")
    monkeypatch.setenv("PAPERLOOM_LOW_MEMORY", "1")

    cfg = load_config(path)
    # Saved preferences remain intact so settings and persisted snapshots are not polluted.
    assert cfg.llm.analysis_workers == 4
    assert cfg.llm.scoring_workers == 5
    assert cfg.llm.shard_mode == "chapter"
    assert cfg.pdf.parser == "docling" and cfg.pdf.use_docling_if_available

    # PDFs are read with PyMuPDF only: Docling's models would not fit.
    eff_pdf = runtime_pdf(cfg.pdf)
    assert eff_pdf.parser == "pymupdf" and not eff_pdf.use_docling_if_available

    parser = PDFParser(cfg.pdf)
    assert parser.config.parser == "pymupdf" and not parser.config.use_docling_if_available
    # Model requests wait on the network, so they keep the saved parallelism.
    reporter = ReportGenerator(object(), cfg.llm)
    assert reporter.config.analysis_workers == 4 and reporter.config.shard_mode == "chapter"
    paper = Paper(
        arxiv_id="2401.00001",
        title="Test",
        authors=[Author("Alice")],
        abstract="Abstract",
        categories=["cs.AI"],
        primary_category="cs.AI",
        published=None,
        updated=None,
        abs_url="https://arxiv.org/abs/2401.00001",
        pdf_url="https://arxiv.org/pdf/2401.00001.pdf",
    )
    checkpoint = ReportCheckpoint(tmp_path / "run", cfg, paper)
    assert checkpoint.pdf_config["parser"] == "pymupdf" and not checkpoint.pdf_config["use_docling_if_available"]

    downloads = OverviewDownloads(tmp_path / "run" / "overviews" / "a", archive=object())
    try:
        assert downloads.pool._max_workers == 2
    finally:
        downloads.close()

    # Persisted job requests and version batches keep user preferences, while execution limits PDF parsing.
    request = capture_request("report", cfg, tmp_path, arxiv_id="2401.00001")
    assert request["config"]["llm"]["analysis_workers"] == 4
    assert request["config"]["llm"]["shard_mode"] == "chapter"
    assert request["config"]["pdf"]["parser"] == "docling"

    batch_service = VersionSyncBatch(cfg, tmp_path)
    batch_config = batch_service._snapshot_config({"config": request["config"]})
    with ResearchClients(batch_config, project_root=tmp_path) as clients:
        assert clients.parser.config.parser == "pymupdf"
        assert not clients.parser.config.use_docling_if_available
        assert clients.reporter.config.analysis_workers == 4

    with TestClient(create_app(path)) as client:
        assert client.app.state.jobs.limit == LOW_MEMORY_PARALLEL
        client.app.state.jobs.set_max_parallel(8)
        assert client.app.state.jobs.limit == LOW_MEMORY_PARALLEL
        page = client.get("/settings")
        assert "由服务器配置开启" in page.text
        assert page.context["config"].llm.analysis_workers == 4
        assert page.context["config"].pdf.parser == "docling"

    # Disabling low-memory mode restores full preferences for both new runs and previously saved retries.
    monkeypatch.delenv("PAPERLOOM_LOW_MEMORY")
    restored = restore_config(request, tmp_path / "run")
    assert restored.llm.analysis_workers == 4
    assert restored.llm.scoring_workers == 5
    assert restored.llm.shard_mode == "chapter"
    assert restored.pdf.parser == "docling" and restored.pdf.use_docling_if_available
    assert PDFParser(restored.pdf).config.parser == "docling"
    assert ReportGenerator(object(), restored.llm).config.analysis_workers == 4


@pytest.mark.parametrize("host", ["https://papers.example", "a.example:443", "localhost",
                                  "127.0.0.1", "*.example", "abc.example/a", ".example"])
def test_invalid_public_host_fails_closed(monkeypatch, host):
    monkeypatch.setenv("PAPERLOOM_PUBLIC_HOST", host)
    with pytest.raises(ValueError):
        public_host()


@pytest.mark.parametrize("value", ["true", "yes", "1 ", "2", "on"])
def test_invalid_private_socket_flag_fails_closed(monkeypatch, value):
    monkeypatch.delenv("PAPERLOOM_PUBLIC_HOST", raising=False)
    monkeypatch.setenv("PAPERLOOM_PRIVATE_SOCKET", value)
    with pytest.raises(ValueError):
        resolve_browser_access()


def test_browser_access_resolves_once_and_rejects_conflicting_modes(tmp_path, monkeypatch):
    import os

    path = tmp_path / "config.yaml"
    path.write_text("output_dir: run\n", encoding="utf-8")

    monkeypatch.delenv("PAPERLOOM_PUBLIC_HOST", raising=False)
    monkeypatch.setenv("PAPERLOOM_PRIVATE_SOCKET", "1")
    with monkeypatch.context() as m:
        m.setattr(os, "name", "nt")
        assert not resolve_browser_access().private_socket
    if os.name != "posix":
        with TestClient(create_app(path)) as client:
            page = client.get("/settings")
            assert "仅限本机访问" in page.text
            assert "私有套接字" not in page.text

    with monkeypatch.context() as m:
        m.setattr(os, "name", "posix")
        assert resolve_browser_access().private_socket
        m.setenv("PAPERLOOM_PUBLIC_HOST", "papers.example.org")
        with pytest.raises(ValueError):
            resolve_browser_access()

    monkeypatch.delenv("PAPERLOOM_PUBLIC_HOST", raising=False)
    if os.name != "posix":
        monkeypatch.setattr(web_module, "resolve_browser_access", lambda: BrowserAccess(private_socket=True))
    with TestClient(create_app(path)) as client:
        assert client.app.state.browser_access.private_socket
        assert "私有套接字" in client.get("/settings").text


def test_authenticated_https_proxy_protects_assets_and_writes(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    path.write_text("output_dir: run\n", encoding="utf-8")
    monkeypatch.delenv("PAPERLOOM_PRIVATE_SOCKET", raising=False)
    monkeypatch.setenv("PAPERLOOM_PUBLIC_HOST", "papers.example.org")
    origin = "https://papers.example.org"
    with TestClient(create_app(path), base_url=origin) as client:
        for url in ("/settings", "/static/app.js", "/artifacts/other"):
            assert client.get(url).status_code == 403
        client.headers.update({"X-PaperLoom-User": "reader"})
        assert client.get("/static/app.js").status_code == 200
        assert "HTTPS 认证代理" in client.get("/settings").text
        assert client.get("http://papers.example.org/static/app.js").status_code == 403
        for host in ("evil.example", "127.0.0.1", "papers.example.org:8000"):
            assert client.get("/", headers={"host": host}).status_code == 400
        assert client.post("/nonexistent").status_code == 403
        for value in ("null", origin + ".evil", "http://papers.example.org", "http://localhost"):
            assert client.post("/nonexistent", headers={"Origin": value}).status_code == 403
        assert client.post("/nonexistent", headers={"Origin": origin}).status_code == 404
        assert client.post("/nonexistent", headers={
            "Origin": origin, "Sec-Fetch-Site": "cross-site"}).status_code == 403


def test_a_proxy_secret_keeps_other_local_programs_out(tmp_path, monkeypatch, caplog):
    path = tmp_path / "config.yaml"
    path.write_text("output_dir: run\n", encoding="utf-8")
    monkeypatch.delenv("PAPERLOOM_PRIVATE_SOCKET", raising=False)
    monkeypatch.setenv("PAPERLOOM_PUBLIC_HOST", "papers.example.org")
    monkeypatch.delenv("PAPERLOOM_PROXY_SECRET", raising=False)
    with caplog.at_level("WARNING"), TestClient(create_app(path)):
        pass
    assert "PAPERLOOM_PROXY_SECRET" in caplog.text
    secret = "s3cret-from-nginx_0123456789"
    monkeypatch.setenv("PAPERLOOM_PROXY_SECRET", secret)
    assert secret not in repr(resolve_browser_access())
    origin = "https://papers.example.org"
    with TestClient(create_app(path), base_url=origin) as client:
        # Anything that forges nginx's headers without the secret is refused.
        client.headers.update({"X-PaperLoom-User": "reader"})
        assert client.get("/settings").status_code == 403
        assert client.get("/settings", headers={"X-PaperLoom-Proxy-Secret": secret[:-1] + "x"}).status_code == 403
        client.headers.update({"X-PaperLoom-Proxy-Secret": secret})
        assert client.get("/settings").status_code == 200
        assert client.post("/nonexistent", headers={"Origin": origin}).status_code == 404
    for invalid in ("short", "has space in the middle!!", "quote\"inside-the-secret"):
        monkeypatch.setenv("PAPERLOOM_PROXY_SECRET", invalid)
        with pytest.raises(ValueError, match="PAPERLOOM_PROXY_SECRET"):
            resolve_browser_access()


def test_migrate_windows_paths_preserves_archives_and_preview_is_readonly(tmp_path, monkeypatch):
    mod = _migrate_module()
    migrate, main = mod["migrate"], mod["main"]
    (tmp_path / "config.yaml").write_text("output_dir: run\n", encoding="utf-8")
    root = tmp_path / "run"
    report = root / "versions" / "x" / "report.html"
    report.parent.mkdir(parents=True)
    report.write_text("saved", encoding="utf-8")
    private = tmp_path / "outside"
    private.write_text("private", encoding="utf-8")
    old = r"D:\Papers\run\versions\x\report.html"
    bad = [r"D:\Papers\run\versions\..\..\outside", r"C:\Other\report.html",
           r"D:\Papers\run\versions\missing", r"\\share\papers\run\versions\x\report.html"]
    path = root / "version-state-test.json"
    original = json.dumps({"items": {"paper": {"events": [{"report_path": p} for p in [old, *bad]]}}})
    path.write_text(original, encoding="utf-8")

    # CLI preview must stay read-only and never create .jobs/owner.lock.
    monkeypatch.chdir(tmp_path)
    assert main([]) == 0
    assert not (root / ".jobs").exists()
    assert path.read_text(encoding="utf-8") == original

    jobs = root / ".jobs"
    jobs.mkdir()
    job = jobs / "test.json"
    job.write_text(json.dumps({"request": {"project_root": r"D:\Papers"}}), encoding="utf-8")

    preview = migrate(tmp_path, root)
    assert preview.changed == 2 and preview.backup is None
    assert not (jobs / "owner.lock").exists()
    assert path.read_text(encoding="utf-8") == original

    applied = migrate(tmp_path, root, apply=True)
    assert applied.changed == 2 and applied.backup is not None
    assert not applied.skipped and not applied.ambiguous_outputs and not applied.ambiguous_projects
    assert (applied.backup / path.name).read_text(encoding="utf-8") == original
    events = json.loads(path.read_text(encoding="utf-8"))["items"]["paper"]["events"]
    assert [e["report_path"] for e in events] == [str(report), *bad]
    assert json.loads(job.read_text(encoding="utf-8"))["request"]["project_root"] == str(tmp_path.resolve())

    again = migrate(tmp_path, root, apply=True)
    assert again.changed == 0 and again.backup is None
    assert not again.ambiguous_outputs and not again.ambiguous_projects


def test_migrate_skips_corrupt_records_and_leaves_ambiguous_roots_intact(tmp_path):
    migrate = _migrate_module()["migrate"]
    root = tmp_path / "run"
    report = root / "versions" / "x" / "report.html"
    report.parent.mkdir(parents=True)
    report.write_text("saved", encoding="utf-8")

    lib_a = r"D:\LibA\run\versions\x\report.html"
    lib_b = r"E:\LibB\run\versions\x\report.html"
    state_path = root / "version-state-test.json"
    state_path.write_text(
        json.dumps({"items": {"p": {"events": [{"report_path": lib_a}, {"report_path": lib_b}]}}}),
        encoding="utf-8",
    )
    jobs = root / ".jobs"
    jobs.mkdir()
    broken = jobs / "broken.json"
    broken.write_text("{corrupt", encoding="utf-8")
    job_a = jobs / "a.json"
    job_a.write_text(json.dumps({"request": {"project_root": r"D:\LibA"}}), encoding="utf-8")
    job_b = jobs / "b.json"
    job_b.write_text(json.dumps({"request": {"project_root": r"E:\LibB"}}), encoding="utf-8")

    # Ambiguous Windows roots are left intact unless explicitly disambiguated; corrupt files do not abort.
    ambiguous = migrate(tmp_path, root, apply=True)
    assert ambiguous.changed == 0
    assert str(broken) in ambiguous.skipped
    assert len(ambiguous.ambiguous_outputs) == 2
    assert len(ambiguous.ambiguous_projects) == 2
    assert broken.read_text(encoding="utf-8") == "{corrupt"

    targeted = migrate(
        tmp_path,
        root,
        apply=True,
        source_project=r"D:\LibA",
        source_output=r"D:\LibA\run",
    )
    assert targeted.changed == 2
    assert str(broken) in targeted.skipped
    events = json.loads(state_path.read_text(encoding="utf-8"))["items"]["p"]["events"]
    assert [e["report_path"] for e in events] == [str(report.resolve()), lib_b]
    assert json.loads(job_a.read_text(encoding="utf-8"))["request"]["project_root"] == str(tmp_path.resolve())
    assert json.loads(job_b.read_text(encoding="utf-8"))["request"]["project_root"] == r"E:\LibB"
    assert broken.read_text(encoding="utf-8") == "{corrupt"


def test_migrate_supports_renamed_external_output_directory(tmp_path, monkeypatch):
    mod = _migrate_module()
    migrate, main = mod["migrate"], mod["main"]
    project = tmp_path / "app"
    project.mkdir()
    external = tmp_path / "renamed-data"
    report = external / "versions" / "default" / "2401.00001" / "v1-to-v2" / "report.html"
    report.parent.mkdir(parents=True)
    report.write_text("diff", encoding="utf-8")
    state = external / "version-state-default.json"
    old_report = r"D:\OldWin\old-run\versions\default\2401.00001\v1-to-v2\report.html"
    state.write_text(json.dumps({"items": {"p": {"events": [{"report_path": old_report}]}}}), encoding="utf-8")

    # --auto on a custom output_dir stays strictly read-only even if an unrelated run/ directory exists.
    (project / "run").mkdir()
    (project / "config.yaml").write_text(f"output_dir: {external}\n", encoding="utf-8")
    monkeypatch.chdir(project)
    assert main(["--auto"]) == 0
    assert not (external / ".jobs").exists()
    assert json.loads(state.read_text(encoding="utf-8"))["items"]["p"]["events"][0]["report_path"] == old_report

    result = migrate(
        project,
        external,
        apply=True,
        source_project=r"D:\OldWin",
        source_output=r"D:\OldWin\old-run",
    )
    assert result.changed == 1 and result.backup is not None
    assert result.backup.is_relative_to(project / "backups")
    events = json.loads(state.read_text(encoding="utf-8"))["items"]["p"]["events"]
    assert events[0]["report_path"] == str(report.resolve())


def test_migrate_handles_external_windows_output_copied_into_default_run(tmp_path):
    migrate = _migrate_module()["migrate"]
    project = tmp_path / "app"
    root = project / "run"
    report = root / "versions" / "x" / "report.html"
    report.parent.mkdir(parents=True)
    report.write_text("diff", encoding="utf-8")
    state = root / "version-state-default.json"
    state.write_text(
        json.dumps({"items": {"p": {"events": [{"report_path": r"E:\Data\run\versions\x\report.html"}]}}}),
        encoding="utf-8",
    )
    jobs = root / ".jobs"
    jobs.mkdir()
    job = jobs / "j1.json"
    job.write_text(
        json.dumps({"request": {"project_root": r"D:\OldWin", "config": {"output_dir": r"E:\Data\run"}}}),
        encoding="utf-8",
    )

    result = migrate(project, root, apply=True)
    assert result.changed == 2
    assert not result.ambiguous_projects and not result.ambiguous_outputs
    assert json.loads(state.read_text(encoding="utf-8"))["items"]["p"]["events"][0]["report_path"] == str(report.resolve())
    assert json.loads(job.read_text(encoding="utf-8"))["request"]["project_root"] == str(project.resolve())


def test_migrate_explicit_source_project_preserves_observed_renamed_output(tmp_path):
    migrate = _migrate_module()["migrate"]
    project = tmp_path / "app"
    root = project / "run"
    report = root / "versions" / "x" / "report.html"
    report.parent.mkdir(parents=True)
    report.write_text("diff", encoding="utf-8")
    state = root / "version-state-default.json"
    state.write_text(
        json.dumps({"items": {"p": {"events": [{"report_path": r"D:\OldWin\old-run\versions\x\report.html"}]}}}),
        encoding="utf-8",
    )

    result = migrate(project, root, apply=True, source_project=r"D:\OldWin")
    assert result.changed == 1
    assert json.loads(state.read_text(encoding="utf-8"))["items"]["p"]["events"][0]["report_path"] == str(report.resolve())


def test_migrate_rejects_symlinked_store_and_records(tmp_path):
    migrate = _migrate_module()["migrate"]
    root = tmp_path / "run"
    root.mkdir()
    outside = tmp_path / "outside-jobs"
    outside.mkdir()
    (outside / "job.json").write_text(json.dumps({"request": {"project_root": r"D:\Papers"}}), encoding="utf-8")
    try:
        (root / ".jobs").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Platform does not permit creating symlinks in this environment")

    with pytest.raises(ValueError, match="符号链接"):
        migrate(tmp_path, root, apply=True)
