import json
from pathlib import Path

from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from paperloom.config import load_config
from paperloom.papers.cloud_backup import CloudBackup
from paperloom.web import create_app
from tests.webdav_fakes import URL, FakeDav
from tests.web.test_web import _write_config


def _app(tmp_path: Path, fake: FakeDav, monkeypatch):
    for name in ("WEBDAV_USERNAME", "WEBDAV_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    app = create_app(config_path)
    app.state.cloud_backup.service = lambda: CloudBackup(config_path, transport=fake.transport,
                                                         sleep=lambda seconds: None)
    return app, config_path


def _form(page: BeautifulSoup, action: str) -> dict:
    form = page.select_one(f'form[action="{action}"]')
    return {field["name"]: field.get("value", "") for field in form.select("input[name]")
            if field.get("type") not in {"checkbox"} or field.has_attr("checked")}


def _wait(app) -> None:
    worker = app.state.cloud_backup.worker
    if worker is not None:
        worker.join(10)


def test_the_backups_page_configures_backs_up_and_stages_an_import(tmp_path, monkeypatch):
    fake = FakeDav()
    app, config_path = _app(tmp_path, fake, monkeypatch)
    with TestClient(app) as client:
        page = BeautifulSoup(client.get("/backups").text, "html.parser")
        profile = page.body["data-profile-id"]
        assert page.select_one("#cloud details.cloud-settings").has_attr("open")
        assert page.select_one('form[action="/backups/cloud/run"] button').has_attr("disabled")

        form = {**_form(page, "/backups/cloud/settings"), "url": URL, "folder": "PaperLoom", "device": "hk",
                "username": "reader@example.com", "password": "app-password", "auto": "true", "time": "03:30"}
        saved = BeautifulSoup(client.post("/backups/cloud/settings", data=form).text, "html.parser")
        assert "设置已保存。连接成功" in saved.select_one("#cloud .notice.success").get_text()
        settings = load_config(config_path).cloud_backup
        assert (settings.url, settings.device, settings.auto, settings.time) == (URL, "hk", True, "03:30")
        assert "WEBDAV_PASSWORD=app-password" in (tmp_path / ".env").read_text()
        assert "app-password" not in config_path.read_text()
        assert saved.select_one("#cloud-password")["value"] == ""
        assert saved.select_one("#cloud-password")["placeholder"] == "已保存，留空不修改"

        response = client.post("/backups/cloud/run", data={"profile_id": profile}, follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"].endswith("#cloud")
        _wait(app)
        assert client.get("/backups/cloud/status").json() == {"running": None}
        page = BeautifulSoup(client.get("/backups").text, "html.parser")
        assert "成功" in page.select_one(".cloud-status .cloud-ok").get_text()

        listing = BeautifulSoup(client.post("/backups/cloud/snapshots", data={"profile_id": profile}).text, "html.parser")
        [entry] = listing.select(".cloud-snapshot")
        assert "hk" in entry.get_text()
        snapshot = entry.select_one('input[name="snapshot"]')["value"]
        client.post("/backups/cloud/import", data={"profile_id": profile, "snapshot": snapshot})
        _wait(app)
        page = BeautifulSoup(client.get("/backups").text, "html.parser")
        assert "导入已准备好" in page.select_one(".cloud-import-ready").get_text()

        scoped = {"X-Paperloom-Profile": profile}
        assert client.post("/backups/cloud/apply").status_code == 400
        refused = client.post("/backups/cloud/apply", headers=scoped)
        assert refused.status_code == 503 and "手动重启" in refused.json()["detail"]
        restarts = []
        app.state.request_restart = lambda: restarts.append(True)
        assert client.post("/backups/cloud/apply", headers=scoped).status_code == 202 and restarts == [True]

        # A swap that failed and put everything back can be tried again with the same download.
        service = app.state.cloud_backup.service()
        marker = {**service.pending_import(), "status": "failed", "error": "PermissionError: in use"}
        (tmp_path / ".cloud-backup/import.json").write_text(json.dumps(marker), encoding="utf-8")
        page = BeautifulSoup(client.get("/backups").text, "html.parser")
        assert "重启并重试导入" in page.select_one(".cloud-import-failed").get_text()
        assert client.post("/backups/cloud/apply", headers=scoped).status_code == 202 and len(restarts) == 2
        assert service.pending_import()["status"] == "staged" and "error" not in service.pending_import()

        client.post("/backups/cloud/discard", data={"profile_id": profile})
        assert app.state.cloud_backup.service().pending_import() is None


def test_invalid_cloud_settings_are_rejected_without_saving(tmp_path, monkeypatch):
    app, config_path = _app(tmp_path, FakeDav(), monkeypatch)
    with TestClient(app) as client:
        profile = BeautifulSoup(client.get("/backups").text, "html.parser").body["data-profile-id"]
        response = client.post("/backups/cloud/settings", data={
            "profile_id": profile, "url": "http://dav.example.com/", "folder": "PaperLoom", "device": "hk",
            "time": "04:00", "keep": "14", "password": "secret"})
        assert response.status_code == 400 and "https" in response.json()["detail"]
        assert "cloud_backup" not in config_path.read_text()
        assert not (tmp_path / ".env").exists()
        assert client.post("/backups/cloud/apply", headers={"X-Paperloom-Profile": profile}).status_code == 409
        unscoped = client.post("/backups/cloud/settings", data={"url": URL, "folder": "PaperLoom", "device": "hk",
                                                                 "time": "04:00", "keep": "14"})
        assert unscoped.status_code == 400 and "cloud_backup" not in config_path.read_text()


def test_the_page_follows_a_running_backup_and_explains_a_failed_import(tmp_path, monkeypatch):
    app, config_path = _app(tmp_path, FakeDav(), monkeypatch)
    runner = app.state.cloud_backup
    runner.current = {"kind": "backup", "trigger": "auto", "detail": "正在上传 1.0 MB / 2.0 MB", "percent": 48,
                      "started_at": "2026-12-15T04:00:00+00:00"}
    marker = tmp_path / ".cloud-backup/import.json"
    marker.parent.mkdir()
    marker.write_text('{"status": "failed", "error": "PermissionError: in use", "device": "hk", '
                      '"created_at": "2026-12-15T04:00:00+00:00"}', encoding="utf-8")
    with TestClient(app) as client:
        page = BeautifulSoup(client.get("/backups").text, "html.parser")
        section = page.select_one("#cloud")
        assert section["data-cloud-running"] == "backup"
        assert section.select_one("[data-cloud-progress]")["value"] == "48"
        assert "每日自动备份" in section.select_one(".cloud-progress").get_text()
        assert "PermissionError: in use" in section.select_one(".cloud-import-failed").get_text()
        assert client.get("/backups/cloud/status").json()["running"]["percent"] == 48
        runner.current = None
