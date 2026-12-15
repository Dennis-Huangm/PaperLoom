import gzip
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
import yaml

from paperloom.papers import cloud_backup
from paperloom.papers.backup import BackupService, superseded_reports
from paperloom.papers.cloud_backup import (CloudBackup, CloudBackupError, Repository, apply_pending_import,
                                           settings_update)
from paperloom.papers.library import PaperLibraryStore
from paperloom.runtime.jobs.cloud_backup_runner import CloudBackupRunner
from paperloom.runtime.jobs.scheduler import ProfileScheduler
from paperloom.runtime.webdav import WebDav
from paperloom.utils import read_json, write_json
from tests.webdav_fakes import URL, FakeDav

PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 8


class Clock:
    def __init__(self):
        self.value = datetime(2026, 12, 15, 4, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.value

    def advance(self, **delta):
        self.value += timedelta(**delta)


@pytest.fixture
def account(monkeypatch):
    monkeypatch.setenv("WEBDAV_USERNAME", "reader@example.com")
    monkeypatch.setenv("WEBDAV_PASSWORD", "app-password")
    return FakeDav()


def _settings(root: Path, device: str, **extra) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    config = root / "config.yaml"
    config.write_text(yaml.safe_dump({
        "output_dir": "run", "discovery": {"interest_description": f"{device} interests"},
        "network": {"proxy_enabled": False, "proxy_url": f"http://127.0.0.1:{7890 if device == 'hk' else 1080}"},
        "cloud_backup": {"url": URL, "folder": "论文/PaperLoom", "device": device, **extra},
    }, allow_unicode=True), encoding="utf-8")
    return config


def _report(output: Path, date: str, folder: str, arxiv_id: str, *, version=1, generated_at: str,
            quality="full", profile="alpha", figure: bytes = PNG) -> Path:
    path = output / date / "reports" / folder
    (path / "figures").mkdir(parents=True)
    write_json(path / "metadata.json", {"paper": {"arxiv_id": arxiv_id, "version": version}, "profile_id": profile,
                                        "generated_at": generated_at, "report_quality": quality})
    (path / "report.md").write_text(f"# {folder}", encoding="utf-8")
    (path / "report.html").write_text(f"<h1>{folder}</h1>", encoding="utf-8")
    (path / "paper.pdf").write_bytes(b"%PDF-1.7 " + folder.encode())
    (path / "figures" / "page-01-image-01.png").write_bytes(figure)
    return path


def _installation(root: Path, device="hk", **extra) -> Path:
    config = _settings(root, device, **extra)
    (root / "profiles").mkdir()
    (root / "profiles" / "active.txt").write_text("alpha")
    (root / "profiles" / "alpha.yaml").write_text("id: alpha\nname: Alpha\n", encoding="utf-8")
    store = PaperLibraryStore(root / "run", "alpha")
    store.add({"paper": {"arxiv_id": "2407.05600", "version": 2, "title": "Fixture"}}, "Alpha")
    store.state.update_reading("2407.05600", status="read", notes="个人结论", tags=["标签"],
                              read_version=1, expected_updated_at="")
    _report(root / "run", "2026-12-01", "2407.05600-v2-alpha-fixture-aaa", "2407.05600", version=2,
            generated_at="2026-12-01T10:00:00+08:00")
    # Another paper's figure with the same bytes is stored once.
    _report(root / "run", "2026-12-02", "2501.00001-v1-alpha-other-bbb", "2501.00001",
            generated_at="2026-12-02T10:00:00+08:00")
    write_json(root / "run/.jobs/abcdef012345.json", {"version": 1, "job": {"id": "abcdef012345"},
               "request": {"project_root": str(root), "config": {"output_dir": str(root / "run")}}})
    write_json(root / "run/.search/private.json", {"text": "search cache"})
    write_json(root / "run/.reading/settings/config.json", {"independent": True, "model": "reader", "max_tools": 30})
    return config


def _service(config: Path, fake: FakeDav, clock: Clock | None = None) -> CloudBackup:
    return CloudBackup(config, transport=fake.transport, sleep=lambda seconds: None, now=clock or Clock())


def _selected(config: Path) -> dict[str, Path]:
    service = BackupService(config)
    return {key: path for key, path in service.selection(reports=True, pdfs=True, secrets=False,
                                                          reading_sessions=True).items()
            if not key.endswith(".progress")}


def _catalogue(fake: FakeDav, folder="论文/PaperLoom") -> dict:
    slots = [json.loads(gzip.decompress(fake.files[f"{folder}/index-{slot}.json.gz"]))
             for slot in (0, 1) if f"{folder}/index-{slot}.json.gz" in fake.files]
    return max(slots, key=lambda item: item["generation"])


def test_a_backup_imports_into_another_installation_that_keeps_its_own_connection(tmp_path, account):
    source = _installation(tmp_path / "hk")
    source.write_text(source.read_text(encoding="utf-8") + "low_memory: true\n", encoding="utf-8")
    result = _service(source, account).backup()
    assert result["snapshot"] and result["missing"] == 0 and result["packs"] == 1
    assert account.files["论文/PaperLoom/repository.json"]
    assert "论文/PaperLoom/lock.json" not in account.files

    target = _settings(tmp_path / "laptop", "laptop")
    write_json(tmp_path / "laptop/run/old-state.json", {"kept": True})
    service = _service(target, account)
    [snapshot] = service.snapshots()
    assert snapshot["device"] == "hk" and snapshot["complete"]
    marker = service.prepare_import(snapshot["id"])
    assert marker["status"] == "staged" and marker["files"] == len(_selected(source))
    assert "data/.reading/settings/config.json" in _selected(source)
    assert yaml.safe_load(target.read_text())["discovery"]["interest_description"] == "laptop interests"

    assert "已导入" in apply_pending_import(target)
    for key, path in _selected(source).items():
        restored = tmp_path / "laptop" / ("run/" + key.removeprefix("data/") if key.startswith("data/")
                                          else key.removeprefix("project/"))
        if key not in {"project/config.yaml", "data/.jobs/abcdef012345.json"}:
            assert restored.read_bytes() == path.read_bytes(), key
    config = yaml.safe_load(target.read_text())
    assert config["discovery"]["interest_description"] == "hk interests"
    assert config["network"]["proxy_url"] == "http://127.0.0.1:1080"
    assert "low_memory" not in config  # The server's low-memory switch stays on the server.
    assert config["cloud_backup"]["device"] == "laptop" and config["output_dir"] == "run"
    job = read_json(tmp_path / "laptop/run/.jobs/abcdef012345.json")
    assert job["request"]["project_root"] == str(tmp_path / "laptop")
    assert job["request"]["config"]["output_dir"] == str(tmp_path / "laptop" / "run")
    assert not (tmp_path / "laptop/run/.search").exists()
    [before] = (tmp_path / "laptop/backups").glob("before-import-*")
    assert read_json(before / "run/old-state.json") == {"kept": True}
    assert yaml.safe_load((before / "config.yaml").read_text())["cloud_backup"]["device"] == "laptop"
    assert not (tmp_path / "laptop/.cloud-backup/import.json").exists()
    assert ProfileScheduler(target, tmp_path / "laptop/run", None).restore_paused()
    assert apply_pending_import(target) is None


def test_backups_upload_only_new_content_and_identical_files_once(tmp_path, account):
    config = _installation(tmp_path / "hk")
    clock = Clock()
    first = _service(config, account, clock).backup()
    [pack] = account.puts("论文/PaperLoom/packs/")
    figures = [key for key in _selected(config) if key.endswith(".png")]
    assert len(figures) == 2 and first["uploaded"] < sum(path.stat().st_size for path in _selected(config).values())

    clock.advance(days=1)
    unchanged = _service(config, account, clock).backup()
    assert unchanged["snapshot"] is None and unchanged["uploaded"] == 0
    assert account.puts("论文/PaperLoom/packs/") == [pack]
    assert len(_catalogue(account)["snapshots"]) == 1

    notes = tmp_path / "hk/run/2026-12-02/reports/2501.00001-v1-alpha-other-bbb/report.md"
    notes.write_text("# revised notes", encoding="utf-8")
    clock.advance(days=1)
    changed = _service(config, account, clock).backup()
    assert changed["snapshot"] and changed["uploaded"] == len("# revised notes".encode())
    assert len(account.puts("论文/PaperLoom/packs/")) == 2
    assert len(_catalogue(account)["snapshots"]) == 2


def test_only_the_newest_generation_of_each_report_is_selected(tmp_path):
    config = _settings(tmp_path, "hk")
    output = tmp_path / "run"
    older = _report(output, "2026-12-01", "2610.1-v1-alpha-a", "2610.1", generated_at="2026-12-01T10:00:00+08:00")
    best = _report(output, "2026-12-02", "2610.1-v1-alpha-b", "2610.1", generated_at="2026-12-02T10:00:00+08:00")
    fallback = _report(output, "2026-12-03", "2610.1-v1-alpha-c", "2610.1", generated_at="2026-12-03T10:00:00+08:00",
                       quality="abstract")
    other_direction = _report(output, "2026-12-01", "2610.1-v1-beta-a", "2610.1", profile="beta",
                              generated_at="2026-11-01T10:00:00+08:00")
    first_version = _report(output, "2026-12-04", "2610.2-v1-alpha-a", "2610.2", generated_at="2026-12-09T10:00:00+08:00")
    second_version = _report(output, "2026-12-05", "2610.2-v2-alpha-a", "2610.2", version=2,
                             generated_at="2026-12-05T10:00:00+08:00")
    source = _report(output, "2026-12-06", "2610.3-v1-alpha-a", "2610.3", generated_at="2026-12-06T10:00:00+08:00")
    revision = _report(output, "2026-12-07", "revision-0123456789ab", "2610.3", generated_at="2026-12-07T10:00:00+08:00")
    only_full = _report(output, "2026-12-08", "2610.5-v1-alpha-a", "2610.5", generated_at="2026-12-08T10:00:00+08:00")
    newer_fallback = _report(output, "2026-12-09", "2610.5-v2-alpha-a", "2610.5", version=2, quality="abstract",
                             generated_at="2026-12-09T10:00:00+08:00")
    asked = _report(output, "2026-12-10", "2610.6-v1-alpha-a", "2610.6", generated_at="2026-12-10T10:00:00+08:00")
    _report(output, "2026-12-11", "2610.6-v1-alpha-b", "2610.6", generated_at="2026-12-11T10:00:00+08:00")
    write_json(output / f".reading/{'c' * 32}.json",
               {"messages": [{"report": {"report_id": "2026-12-10/reports/2610.6-v1-alpha-a/report.html"}}]})
    unpublished = output / "2026-12-08/reports/2610.4-v1-alpha-a"
    unpublished.mkdir(parents=True)
    (unpublished / "report-draft.md").write_text("draft", encoding="utf-8")
    overview = output / "direction-overviews/alpha"
    for attempt in ("a" * 32, "b" * 32):
        (overview / attempt).mkdir(parents=True)
        (overview / attempt / "report.md").write_text(attempt, encoding="utf-8")
    write_json(overview / "state.json", {"attempts": {"f": {"id": "b" * 32}}, "articles": {"f": {"id": "b" * 32}}})

    relative = {path.relative_to(output).as_posix() for path in (older, first_version, source)} | {
        f"direction-overviews/alpha/{'a' * 32}"}
    assert superseded_reports(output) == relative
    names = set(BackupService(config).selection(reports=True, pdfs=True, secrets=False, reading_sessions=False))
    # The only full report outlives a newer version's abstract fallback; a conversation's report stays.
    for path in (best, fallback, other_direction, second_version, revision, only_full, newer_fallback, asked):
        assert f"data/{path.relative_to(output).as_posix()}/report.md" in names
    for path in (older, first_version, source):
        assert not any(name.startswith(f"data/{path.relative_to(output).as_posix()}/") for name in names)
    assert "data/2026-12-08/reports/2610.4-v1-alpha-a/report-draft.md" in names
    assert f"data/direction-overviews/alpha/{'b' * 32}/report.md" in names
    assert f"data/direction-overviews/alpha/{'a' * 32}/report.md" not in names
    pdf_only = set(BackupService(config).selection(reports=False, pdfs=True, secrets=False, reading_sessions=False))
    assert f"data/{older.relative_to(output).as_posix()}/paper.pdf" not in pdf_only
    assert f"data/{best.relative_to(output).as_posix()}/paper.pdf" in pdf_only


def test_a_failed_upload_keeps_finished_packs_and_the_next_backup_continues(tmp_path, account, monkeypatch):
    config = _installation(tmp_path / "hk")
    monkeypatch.setattr(cloud_backup, "PACK_TARGET", 1)

    def quota(method, path):
        if method == "PUT" and path.startswith("论文/PaperLoom/packs/") and len(account.puts("论文/PaperLoom/packs/")) > 3:
            return httpx.Response(507)
        return None

    account.intercept = quota
    with pytest.raises(CloudBackupError, match="存储空间不足.*部分备份.*继续"):
        _service(config, account).backup()
    catalogue = _catalogue(account)
    assert len(catalogue["packs"]) == 3
    [partial] = catalogue["snapshots"].values()
    assert not partial["complete"] and partial["missing"] > 0
    assert not (tmp_path / "hk/.cloud-backup/upload").exists()

    account.intercept = None
    contents = {hashlib.sha256(path.read_bytes()).hexdigest() for path in _selected(config).values()}
    result = _service(config, account).backup()
    assert result["missing"] == 0 and result["packs"] == len(contents) - 3
    complete = [summary for summary in _catalogue(account)["snapshots"].values() if summary["complete"]]
    assert len(complete) == 1


def test_old_snapshots_expire_and_unused_packs_go_after_a_grace_period(tmp_path, account):
    config = _installation(tmp_path / "hk", keep=1)
    clock = Clock()
    report = tmp_path / "hk/run/2026-12-02/reports/2501.00001-v1-alpha-other-bbb/report.md"

    def back_up(version, days):
        report.write_text(f"# version {version}", encoding="utf-8")
        clock.advance(days=days)
        return _service(config, account, clock).backup()

    _service(config, account, clock).backup()
    assert back_up(1, 1)["removed_snapshots"] == 1
    second = back_up(2, 1)
    # The first version's pack is unused but may still belong to an upload being resumed.
    assert second["removed_snapshots"] == 1 and second["removed_packs"] == 0
    assert len(_catalogue(account)["packs"]) == 3
    third = back_up(3, 3)
    assert third["removed_packs"] == 2
    catalogue = _catalogue(account)
    [latest] = catalogue["snapshots"]
    assert sorted(path for path in account.files if path.startswith("论文/PaperLoom/snapshots/")) == [
        f"论文/PaperLoom/snapshots/{latest}.json.gz"]
    assert len(catalogue["packs"]) == 2
    assert {f"论文/PaperLoom/packs/{name}.zip" for name in catalogue["packs"]} == {
        path for path in account.files if path.startswith("论文/PaperLoom/packs/")}

    target = _settings(tmp_path / "copy", "copy")
    service = _service(target, account, clock)
    service.prepare_import(latest)
    apply_pending_import(target)
    assert (tmp_path / "copy/run/2026-12-02/reports/2501.00001-v1-alpha-other-bbb/report.md").read_text() == "# version 3"


def test_another_installations_lease_blocks_writing_until_it_expires(tmp_path, account):
    config = _installation(tmp_path / "hk")
    clock = Clock()
    _service(config, account, clock).backup()
    account.files["论文/PaperLoom/lock.json"] = json.dumps({
        "token": "x", "instance": "f" * 32, "device": "laptop",
        "expires_at": (clock() + timedelta(minutes=20)).isoformat()}).encode()
    with pytest.raises(CloudBackupError, match="laptop") as refused:
        _service(config, account, clock).backup()
    # 04:20 UTC is shown in the configured zone (Asia/Shanghai), whatever the server's zone is.
    assert "12:20 后重试" in str(refused.value)
    clock.advance(minutes=21)
    (tmp_path / "hk/run/new.json").write_text("{}", encoding="utf-8")
    assert _service(config, account, clock).backup()["snapshot"]
    assert "论文/PaperLoom/lock.json" not in account.files


def test_a_damaged_pack_is_refused_and_the_installation_stays_as_it_was(tmp_path, account):
    source = _installation(tmp_path / "hk")
    _service(source, account).backup()
    [pack] = account.puts("论文/PaperLoom/packs/")
    account.files[pack] = account.files[pack][:-10] + b"0123456789"
    target = _settings(tmp_path / "laptop", "laptop")
    service = _service(target, account)
    [snapshot] = service.snapshots()
    with pytest.raises(CloudBackupError, match="校验失败"):
        service.prepare_import(snapshot["id"])
    assert service.pending_import() is None
    assert not (tmp_path / "laptop/.cloud-backup/import").exists()
    assert apply_pending_import(target) is None


def test_a_failed_swap_puts_the_current_installation_back(tmp_path, account, monkeypatch):
    source = _installation(tmp_path / "hk")
    _service(source, account).backup()
    target = _settings(tmp_path / "laptop", "laptop")
    write_json(tmp_path / "laptop/run/old-state.json", {"kept": True})
    service = _service(target, account)
    service.prepare_import(service.snapshots()[0]["id"])
    original = target.read_bytes()
    rename = cloud_backup.rename_directory

    def fail_on_data(source_path, target_path):
        if source_path.name == "data":
            raise PermissionError("in use")
        rename(source_path, target_path)

    monkeypatch.setattr(cloud_backup, "rename_directory", fail_on_data)
    assert "未能完成" in apply_pending_import(target)
    assert target.read_bytes() == original
    assert read_json(tmp_path / "laptop/run/old-state.json") == {"kept": True}
    assert service.pending_import()["status"] == "failed"
    assert apply_pending_import(target) is None
    service.discard_import()
    assert service.pending_import() is None and not (tmp_path / "laptop/.cloud-backup/import").exists()


def test_secrets_are_uploaded_only_when_chosen_and_never_replace_the_local_account(tmp_path, account, monkeypatch):
    for name in ("LLM_API_KEY", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    source = _installation(tmp_path / "hk", include_secrets=True)
    (tmp_path / "hk/.env").write_text("LLM_API_KEY=from-hk\nWEBDAV_PASSWORD=hk-password\n"
                                      "HTTPS_PROXY=http://user:pw@127.0.0.1:7890\nhttps_proxy=http://127.0.0.1:7890\n",
                                      encoding="utf-8")
    _service(source, account).backup()
    target = _settings(tmp_path / "laptop", "laptop")
    (tmp_path / "laptop/.env").write_text("WEBDAV_PASSWORD=laptop-password\nLOCAL_ONLY=1\n"
                                          "HTTPS_PROXY=http://127.0.0.1:1080\n", encoding="utf-8")
    service = _service(target, account)
    [snapshot] = service.snapshots()
    assert snapshot["secrets"]
    assert service.prepare_import(snapshot["id"])["secrets"]
    apply_pending_import(target)
    env = (tmp_path / "laptop/.env").read_text()
    assert "LLM_API_KEY=from-hk" in env and "WEBDAV_PASSWORD=laptop-password" in env and "LOCAL_ONLY=1" in env
    # The other machine's proxy variables would send this machine's requests nowhere.
    assert "HTTPS_PROXY=http://127.0.0.1:1080" in env and "7890" not in env
    assert "https_proxy" not in os.environ and os.environ.get("LLM_API_KEY") == "from-hk"
    [before] = (tmp_path / "laptop/backups").glob("before-import-*")
    assert "LLM_API_KEY" not in (before / ".env").read_text()

    plain = _installation(tmp_path / "other")
    (tmp_path / "other/.env").write_text("LLM_API_KEY=private\n", encoding="utf-8")
    other = FakeDav()
    _service(plain, other).backup()
    [snapshot] = _service(plain, other).snapshots()
    assert not snapshot["secrets"]
    files = json.loads(gzip.decompress(other.files[f"论文/PaperLoom/snapshots/{snapshot['id']}.json.gz"]))["files"]
    assert "project/.env" not in {entry[0] for entry in files}


def test_settings_are_validated():
    values = settings_update(url="https://dav.jianguoyun.com/dav", folder=" 论文 / PaperLoom ", device=" hk  server ",
                             auto=True, time_of_day="04:30", include_pdfs=False, include_secrets=False, keep="7")
    assert values == {"url": "https://dav.jianguoyun.com/dav/", "folder": "论文/PaperLoom", "device": "hk server",
                      "auto": True, "time": "04:30", "include_pdfs": False, "include_secrets": False, "keep": 7}
    for bad in ({"folder": "../x"}, {"device": ""}, {"time_of_day": "25:00"}, {"keep": "0"},
                {"url": "http://dav.example.com/"}, {"url": "ftp://x"}, {"url": "https://user:pw@dav.example.com/"}):
        arguments = {"url": URL, "folder": "PaperLoom", "device": "hk", "auto": False, "time_of_day": "04:00",
                     "include_pdfs": True, "include_secrets": False, "keep": 14, **bad}
        with pytest.raises(ValueError):
            settings_update(**arguments)
    assert settings_update(url="http://192.168.1.5:5005/dav", folder="P", device="nas", auto=False,
                           time_of_day="04:00", include_pdfs=True, include_secrets=False, keep=1)["url"] == (
        "http://192.168.1.5:5005/dav/")


class _Recorder:
    def __init__(self, configured=True, failures=0):
        self.calls = 0
        self.ready = configured
        self.failures = failures

    def configured(self):
        return self.ready

    def backup(self):
        self.calls += 1
        if self.failures:
            self.failures -= 1
            raise CloudBackupError("「laptop」正在使用这个云端备份")
        return {"snapshot": "x", "files": 1, "bytes": 1, "uploaded": 1, "packs": 1, "missing": 0,
                "removed_snapshots": 0, "removed_packs": 0}

    def pending_import(self):
        return None

    def device(self):
        return "hk"


def test_the_daily_backup_starts_once_after_its_time(tmp_path):
    config = _settings(tmp_path, "hk", auto=True, time="04:00")
    recorder = _Recorder()
    runner = CloudBackupRunner(config, service=lambda: recorder)
    shanghai = timezone(timedelta(hours=8))
    assert not runner.tick(datetime(2026, 12, 15, 3, 59, tzinfo=shanghai))
    assert runner.tick(datetime(2026, 12, 15, 9, 30, tzinfo=shanghai))
    runner.worker.join(5)
    assert recorder.calls == 1
    assert not runner.tick(datetime(2026, 12, 15, 23, 0, tzinfo=shanghai))
    assert runner.status()["backup"]["ok"] and runner.status()["backup"]["trigger"] == "auto"
    assert runner.tick(datetime(2026, 12, 16, 4, 1, tzinfo=shanghai))
    runner.worker.join(5)
    assert recorder.calls == 2

    busy = _Recorder(failures=5)
    retrying = CloudBackupRunner(_settings(tmp_path / "busy", "hk", auto=True, time="04:00"), service=lambda: busy)
    for minute, started in ((1, True), (20, False), (32, True), (50, False), (63, True), (95, False)):
        assert retrying.tick(datetime(2026, 12, 15, 4, 0, tzinfo=shanghai) + timedelta(minutes=minute)) is started
        retrying.worker.join(5)
    assert busy.calls == 3 and "正在使用" in retrying.status()["backup"]["message"]
    recovered = _Recorder(failures=1)
    retrying.service = lambda: recovered
    assert retrying.tick(datetime(2026, 12, 16, 4, 1, tzinfo=shanghai))
    retrying.worker.join(5)
    assert retrying.tick(datetime(2026, 12, 16, 4, 32, tzinfo=shanghai))
    retrying.worker.join(5)
    assert not retrying.tick(datetime(2026, 12, 16, 5, 10, tzinfo=shanghai)) and recovered.calls == 2

    off = CloudBackupRunner(_settings(tmp_path / "off", "hk", auto=False), service=lambda: _Recorder())
    assert not off.tick(datetime(2026, 12, 15, 9, 0, tzinfo=shanghai))
    unconfigured = CloudBackupRunner(_settings(tmp_path / "none", "hk", auto=True), service=lambda: _Recorder(False))
    assert not unconfigured.tick(datetime(2026, 12, 15, 9, 0, tzinfo=shanghai))


def test_the_runner_reports_failures_and_refuses_a_second_operation(tmp_path, account):
    config = _installation(tmp_path / "hk")
    account.intercept = lambda method, path: httpx.Response(401)
    runner = CloudBackupRunner(config, service=lambda: _service(config, account))
    runner.start("backup")
    runner.worker.join(5)
    status = runner.status()
    assert status["running"] is None and not status["backup"]["ok"]
    assert "应用密码" in status["backup"]["message"]

    account.intercept = None
    gate = __import__("threading").Event()
    original = account.handle

    def slow(request):
        gate.wait(5)
        return original(request)

    account.transport = httpx.MockTransport(slow)
    runner.start("backup")
    with pytest.raises(CloudBackupError, match="正在进行"):
        runner.start("import", snapshot="20261215T040000Z-00000000")
    runner.stop()
    gate.set()
    runner.worker.join(5)
    assert runner.status()["backup"]["message"].startswith("已停止")


def _staged_import(tmp_path, account, **extra):
    source = _installation(tmp_path / "hk", **extra)
    _service(source, account).backup()
    target = _settings(tmp_path / "laptop", "laptop")
    write_json(tmp_path / "laptop/run/old-state.json", {"kept": True})
    service = _service(target, account)
    service.prepare_import(service.snapshots()[0]["id"])
    return target, service


def test_a_swap_that_fails_late_puts_everything_back_and_can_be_retried(tmp_path, account, monkeypatch):
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    (tmp_path / "hk").mkdir()
    (tmp_path / "hk/.env").write_text("LLM_API_KEY=from-hk\n", encoding="utf-8")
    target, service = _staged_import(tmp_path, account, include_secrets=True)
    (tmp_path / "laptop/.env").write_text("LOCAL_ONLY=1\n", encoding="utf-8")
    original = target.read_bytes()
    write = cloud_backup.write_json

    def refuse_the_restore_marker(path, value):
        if path.name == ".paperloom-restore.json":
            raise OSError("disk full")
        write(path, value)

    monkeypatch.setattr(cloud_backup, "write_json", refuse_the_restore_marker)
    assert "数据保持原样" in apply_pending_import(target)
    assert target.read_bytes() == original
    assert read_json(tmp_path / "laptop/run/old-state.json") == {"kept": True}
    assert (tmp_path / "laptop/.env").read_text() == "LOCAL_ONLY=1\n" and "LLM_API_KEY" not in os.environ
    assert not (tmp_path / "laptop/.paperloom-restore.json").exists()
    assert not list((tmp_path / "laptop/backups").glob("before-import-*"))
    assert service.pending_import()["status"] == "failed"

    monkeypatch.setattr(cloud_backup, "write_json", write)
    service.retry_import()
    assert "已导入" in apply_pending_import(target)
    assert "LLM_API_KEY=from-hk" in (tmp_path / "laptop/.env").read_text()
    assert yaml.safe_load(target.read_text())["discovery"]["interest_description"] == "hk interests"


@pytest.mark.skipif(os.name == "nt", reason="symbolic links need privileges on Windows")
def test_the_swap_moves_a_linked_run_folder_and_leaves_an_outside_output_where_it_is(tmp_path, account):
    target, service = _staged_import(tmp_path, account)
    outside = tmp_path / "other-disk/output"
    write_json(outside / "old.json", {"outside": True})
    config = yaml.safe_load(target.read_text())
    target.write_text(yaml.safe_dump({**config, "output_dir": str(outside)}, allow_unicode=True), encoding="utf-8")
    linked = tmp_path / "other-disk/run"
    (tmp_path / "laptop/run").rename(linked)
    (tmp_path / "laptop/run").symlink_to(linked, target_is_directory=True)

    assert "保持原位" in apply_pending_import(target)
    assert read_json(outside / "old.json") == {"outside": True}
    [before] = (tmp_path / "laptop/backups").glob("before-import-*")
    assert (before / "run").is_symlink() and read_json(before / "run/old-state.json") == {"kept": True}
    assert (tmp_path / "laptop/run").is_dir() and not (tmp_path / "laptop/run").is_symlink()
    assert yaml.safe_load(target.read_text())["output_dir"] == "run"


def test_an_import_from_a_newer_version_is_refused_before_anything_changes(tmp_path, account):
    target, service = _staged_import(tmp_path, account)
    staged = tmp_path / "laptop/.cloud-backup/import/project/config.yaml"
    config = yaml.safe_load(staged.read_text())
    config["discovery"]["future_option"] = True
    staged.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
    original = target.read_bytes()
    assert "更新版本" in apply_pending_import(target)
    assert target.read_bytes() == original and not (tmp_path / "laptop/backups").exists()
    assert service.pending_import()["status"] == "failed"


def test_a_lease_is_held_by_one_installation_only(tmp_path, account):
    clock = Clock()
    rival = json.dumps({"token": "rival", "instance": "b" * 32, "device": "laptop",
                        "expires_at": (clock() + timedelta(minutes=30)).isoformat()}).encode()

    def repository(sleep=lambda seconds: None):
        dav = WebDav(URL, "reader@example.com", "app-password", transport=account.transport, sleep=lambda s: None)
        return Repository(dav, "PaperLoom", now=clock, sleep=sleep)

    repository().initialize()
    # A rival whose write lands while this one settles holds the lease, and keeps it.
    racing = repository(sleep=lambda seconds: account.files.__setitem__("PaperLoom/lock.json", rival))
    with pytest.raises(CloudBackupError, match="同时开始"):
        with racing.lease("a" * 32, "hk"):
            pass
    assert account.files["PaperLoom/lock.json"] == rival

    del account.files["PaperLoom/lock.json"]
    with pytest.raises(CloudBackupError, match="接管"):
        with repository().lease("a" * 32, "hk") as renew:
            account.files["PaperLoom/lock.json"] = rival
            clock.advance(minutes=11)
            renew()
    assert account.files["PaperLoom/lock.json"] == rival
