"""In-place form endpoints return JSON for AJAX requests while keeping 303 fallback."""
from __future__ import annotations

import hashlib

from fastapi.testclient import TestClient

from paperloom.papers.library import PaperLibraryStore
from paperloom.profiles.profiles import ProfileManager
from paperloom.utils import write_json
from paperloom.web import create_app
from tests.web.test_web import _full_settings_form


JSON_HEADERS = {"Accept": "application/json"}


def _make_app(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("output_dir: run\n", encoding="utf-8")
    return create_app(config)


def test_conference_save_json_and_redirect_fallback(tmp_path):
    app = _make_app(tmp_path)
    profile_id = ProfileManager(tmp_path).active_id()
    search_id = "a" * 32
    path = tmp_path / "run" / ".conference-search" / hashlib.sha256(profile_id.encode()).hexdigest() / f"{search_id}.json"
    write_json(path, {
        "profile_id": profile_id,
        "search_id": search_id,
        "created_at": "2026-12-08T00:00:00+00:00",
        "scope": {"conferences": ["iclr"], "conference_year_from": 2026, "conference_year_to": 2026},
        "topic_mode": "direction",
        "topic": "",
        "filtered_count": 0,
        "error": "",
        "sources": {"iclr:2026": {"status": "ok"}},
        "papers": [
            {"arxiv_id": "2510.21652", "title": "AstaBench", "abstract": "Benchmarking agents."},
            {"arxiv_id": "2510.21653", "title": "Second Paper", "abstract": "Another paper."},
        ],
    })
    with TestClient(app) as client:
        resp = client.post(
            "/conferences/save",
            data={"profile_id": profile_id, "search_id": search_id, "arxiv_id": "2510.21652"},
            headers=JSON_HEADERS,
        )
        assert resp.status_code == 200
        payload = resp.json()
        assert payload["saved"] is True
        assert payload["arxiv_id"] == "2510.21652"
        assert payload["library_url"] == "/library?q=2510.21652"
        assert PaperLibraryStore(tmp_path / "run", profile_id).contains("2510.21652")

        fallback = client.post(
            "/conferences/save",
            data={"profile_id": profile_id, "search_id": search_id, "arxiv_id": "2510.21653"},
            follow_redirects=False,
        )
        assert fallback.status_code == 303
        assert PaperLibraryStore(tmp_path / "run", profile_id).contains("2510.21653")


def test_settings_config_and_credentials_return_json(tmp_path):
    app = _make_app(tmp_path)
    profile_id = ProfileManager(tmp_path).active_id()
    form = _full_settings_form()
    form["profile_id"] = profile_id
    with TestClient(app) as client:
        resp = client.post(
            "/settings/config",
            data=form,
            headers=JSON_HEADERS,
        )
        assert resp.status_code == 200
        payload = resp.json()
        assert payload["ok"] is True
        assert payload["saved"] == "config"
        assert "obsidian" not in payload and payload["network"] == {"proxy_enabled": False, "proxy_url": ""}

        cred_resp = client.post(
            "/settings/credentials",
            data={"profile_id": profile_id, "llm_model": "gpt-5-mini"},
            headers=JSON_HEADERS,
        )
        assert cred_resp.status_code == 200
        cred_payload = cred_resp.json()
        assert cred_payload["ok"] is True
        assert cred_payload["saved"] == "credentials"
        assert cred_payload["model"] == "gpt-5-mini"
        assert isinstance(cred_payload["credentials"], list)


def test_library_remove_versions_policy_and_schedules_return_json(tmp_path):
    app = _make_app(tmp_path)
    profile_id = ProfileManager(tmp_path).active_id()
    store = PaperLibraryStore(tmp_path / "run", profile_id)
    store.add({"paper": {"arxiv_id": "2407.05600", "title": "Saved Paper"}}, "Default")
    with TestClient(app) as client:
        remove_resp = client.post(
            "/library/remove",
            data={"profile_id": profile_id, "arxiv_id": "2407.05600"},
            headers=JSON_HEADERS,
        )
        assert remove_resp.status_code == 200
        assert remove_resp.json()["removed"] is True
        assert not store.contains("2407.05600")

        policy_resp = client.post(
            "/versions/policy",
            data={
                "profile_id": profile_id,
                "max_papers": "10",
                "max_model_papers": "2",
                "max_model_calls": "20",
            },
            headers=JSON_HEADERS,
        )
        assert policy_resp.status_code == 200
        assert policy_resp.json()["saved"] is True

        sched_toggle = client.post(
            "/schedules/enabled",
            data={"profile_id": profile_id, "enabled": "false"},
            headers=JSON_HEADERS,
        )
        assert sched_toggle.status_code == 200
        assert sched_toggle.json()["saved"] is True
        assert sched_toggle.json()["enabled"] is False
        assert isinstance(sched_toggle.json()["next_runs"], dict)

        sched_profile = client.post(
            f"/schedules/profile/{profile_id}",
            data={
                "profile_id": profile_id,
                "enabled": "true",
                "time": "09:30",
                "timezone": "Asia/Shanghai",
                "weekdays": ["0", "2", "4"],
            },
            headers=JSON_HEADERS,
        )
        assert sched_profile.status_code == 200
        assert sched_profile.json()["saved"] is True
        assert sched_profile.json()["profile_id"] == profile_id
