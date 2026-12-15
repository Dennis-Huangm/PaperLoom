from types import SimpleNamespace
import pytest

from paperloom.config import AppConfig
from paperloom.papers.library import PaperLibraryStore
from paperloom.utils import write_json
from paperloom.versions.version_tracker import VersionTracker
from paperloom.versions.version_batch import VersionSyncBatch
from paperloom.web.web_catalog import version_tracking_data
from tests.versions.test_version_sync import Arxiv, paper


def report(root, aid="2501.00001", version=1):
    folder = root / "2026-10-06" / "reports" / f"{aid}-v{version}"
    write_json(folder / "metadata.json", {"profile_id": "test", "paper": paper(version, aid).to_dict()})
    (folder / "report.html").write_text("<p>report</p>", encoding="utf-8")
    return folder


def test_check_tracks_existing_reports_not_favorites_or_downloads(tmp_path):
    config = AppConfig(output_dir=str(tmp_path), profile_id="test")
    config.version_tracking.analyze_pdf_diff = False
    report(tmp_path)
    PaperLibraryStore(tmp_path, "test").add({"paper": paper(1, "2501.00002").to_dict()}, "Test")
    pending = report(tmp_path, "2501.00003")
    (pending / "report.html").unlink()
    downloaded = tmp_path / "papers/test/2501.00004/v1"
    write_json(downloaded / "metadata.json", {"paper": paper(1, "2501.00004").to_dict()})
    (downloaded / "paper.pdf").write_bytes(b"pdf")
    with VersionTracker(config, tmp_path, clients=SimpleNamespace(arxiv=Arxiv())) as tracker:
        tracker.check()
    items = version_tracking_data(tmp_path, "test")["items"]
    assert [item["arxiv_id"] for item in items] == ["2501.00001"]
    assert items[0]["sources"] == ["本地报告"]


def test_preview_pins_report_target_per_paper(tmp_path):
    service = VersionSyncBatch(AppConfig(output_dir=str(tmp_path), profile_id="test"), tmp_path)
    candidates = [
        {"arxiv_id": "2501.00001", "sources": ["本地报告"], "report_version": 1, "local_version": 3, "latest_version": 3},
        {"arxiv_id": "2501.00002", "sources": ["本地报告"], "report_version": 3, "latest_version": 3},
    ]
    state = service.preview(["2501.00001"], candidates)
    assert [item["options"] for item in state["items"]] == [{"report": True}]
    assert service.summary(state)["reports"] == 1
    with pytest.raises(ValueError, match="更新清单"):
        service.preview(["2501.00002"], candidates)


def test_page_lists_report_sources_and_ignores_retired_zotero_records(tmp_path):
    from fastapi.testclient import TestClient
    from paperloom.profiles.profiles import ProfileManager
    from paperloom.web import create_app
    config = tmp_path / "config.yaml"
    config.write_text("output_dir: run\n", encoding="utf-8")
    profiles = ProfileManager(tmp_path)
    profiles.save({"id": "test", "name": "Test"})
    profiles.activate("test")
    root = tmp_path / "run"
    report(root)
    write_json(root / "version-state-test.json", {"coverage": {"ids": ["2501.00001"], "checked_ids": ["2501.00001"]}, "items": {
        "2501.00001": {"latest_version": 3},
        "2501.00002": {"arxiv_id": "2501.00002", "title": "Zotero only", "sources": ["Zotero"],
                       "latest_version": 3, "zotero_version": 3}}})
    with TestClient(create_app(config)) as client:
        page = client.get("/versions")
        assert page.status_code == 200
        assert "检查新版本" in page.text and "Zotero" not in page.text
        assert "上轮检查覆盖 1/1 篇" in page.text
        # Links saved before the source tabs were removed still open the page.
        assert client.get("/versions?scope=zotero").status_code == 200
        preview = client.post("/api/version-batches/preview", data={"arxiv_ids": "2501.00001", "zotero": "true"})
        assert preview.status_code == 200
        assert preview.json()["items"][0]["options"] == {"report": True}
        assert client.post("/api/version-batches/preview", data={"arxiv_ids": "2501.00002"}).status_code == 400
