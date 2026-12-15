"""A report page acts in its report's research direction, whichever direction is active."""
import json

import pytest
import yaml
from fastapi.testclient import TestClient

from paperloom.papers.library import PaperLibraryStore
from paperloom.web import create_app

REPORT = "2026-10-05/reports/2401.12345v1/report.html"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "fixture")
    config = tmp_path / "config.yaml"
    config.write_text("output_dir: run\nllm: {model: test-reader}\n", encoding="utf-8")
    (tmp_path / "profiles").mkdir()
    for profile_id in ("alpha", "beta"):
        (tmp_path / "profiles" / f"{profile_id}.yaml").write_text(yaml.safe_dump({
            "id": profile_id, "name": profile_id.title(), "description": profile_id,
            "source": {"keywords": [profile_id], "reference_papers": []},
            "discovery": {"interest_description": profile_id, "arxiv_categories": ["cs.AI"]},
            "ranking": {}}), encoding="utf-8")
    (tmp_path / "profiles" / "active.txt").write_text("alpha", encoding="utf-8")
    folder = tmp_path / "run" / REPORT.rsplit("/", 1)[0]
    folder.mkdir(parents=True)
    (folder / "metadata.json").write_text(json.dumps({"profile_id": "beta", "profile_name": "Beta", "paper": {
        "arxiv_id": "2401.12345", "version": 1, "title": "Beta paper", "authors": [{"name": "A"}],
        "abstract": "x", "categories": ["cs.AI"], "primary_category": "cs.AI", "published": None,
        "updated": None, "abs_url": "", "pdf_url": ""}}), encoding="utf-8")
    (folder / "report.md").write_text("# Beta paper\n\nReport text.\n", encoding="utf-8")
    (folder / "report.html").write_text("<p>Beta paper</p>", encoding="utf-8")
    with TestClient(create_app(config)) as test_client:
        yield test_client


def test_report_page_reads_and_saves_in_its_reports_direction(client, tmp_path):
    report_page = {"X-PaperLoom-Report-Profile": "beta"}
    settings = client.get("/api/reading/settings", headers=report_page)
    assert settings.status_code == 200 and settings.json()["profile_id"] == "beta"
    session = client.post("/api/reading/sessions", headers=report_page,
                          json={"mode": "report", "report_id": REPORT})
    assert session.status_code == 200, session.text
    assert client.get("/api/library/status?arxiv_id=2401.12345", headers=report_page).json() == {"saved": False}
    added = client.post("/api/library/add", headers=report_page,
                        data={"arxiv_id": "2401.12345", "origin": "report", "report_id": REPORT})
    assert added.status_code == 200, added.text
    assert PaperLibraryStore(tmp_path / "run", "beta").contains("2401.12345")
    assert not PaperLibraryStore(tmp_path / "run", "alpha").contains("2401.12345")
    assert client.get("/api/library/status?arxiv_id=2401.12345", headers=report_page).json() == {"saved": True}


def test_an_app_page_rendered_in_another_direction_is_still_stale(client):
    response = client.get("/api/reading/settings", headers={"X-PaperLoom-Profile": "beta"})
    assert response.status_code == 409 and "研究方向已切换" in response.json()["detail"]


@pytest.mark.parametrize("profile_id", ["gone", "default"])
def test_a_report_without_a_current_direction_uses_the_active_one(client, profile_id):
    # Deleted directions and reports made before directions existed.
    response = client.get("/api/reading/settings", headers={"X-PaperLoom-Report-Profile": profile_id})
    assert response.status_code == 200 and response.json()["profile_id"] == "alpha"
