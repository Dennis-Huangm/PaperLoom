from pathlib import Path
import threading
import time

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from paperloom.utils import write_json
from paperloom.config import AppConfig
from paperloom.runtime.jobs.job_requests import capture_request
from paperloom.web import create_app
from paperloom.web.web_catalog import grouped_report_library, report_library


def deletion_rows(client):
    page = BeautifulSoup(client.get("/reports?direction=").text, "html.parser")
    return [{key: form.select_one(f'[name="{name}"]')["value"]
             for key, name in (("arxiv_id", "arxiv_id"), ("report_id", "report_id"), ("delete_token", "delete_tokens"))}
            for form in page.select(".report-delete-form")]


def add_report(root: Path, date: str, folder: str, *, arxiv_id: str = "2407.05600",
               version: int = 1, profile_id: str = "alpha", profile_name: str = "方向 A",
               quality: str = "abstract") -> Path:
    path = root / date / "reports" / folder
    write_json(path / "metadata.json", {
        "profile_id": profile_id,
        "profile_name": profile_name,
        "report_quality": quality,
        "paper": {"arxiv_id": arxiv_id, "version": version, "title": f"Paper {arxiv_id}", "authors": []},
        "verified": {},
    })
    (path / "report.html").write_text("report", encoding="utf-8")
    (path / "paper.pdf").write_bytes(b"pdf")
    return path


def test_report_catalog_has_one_row_per_id_and_all_directions(tmp_path):
    root = tmp_path / "run"
    add_report(root, "2026-09-01", "old", profile_id="alpha", quality="full")
    newer = add_report(root, "2026-09-02", "new", version=2, profile_id="beta", profile_name="方向 B")
    add_report(root, "2026-09-02", "other", arxiv_id="2407.05601")

    grouped = grouped_report_library(report_library(root), {"alpha": "方向 A", "beta": "方向 B"})
    assert len(grouped) == 2
    paper = next(item for item in grouped if item["arxiv_id"] == "2407.05600")
    assert paper["version"] == 2 and paper["report_path"] == newer / "report.html"
    assert paper["directions"] == [{"id": "alpha", "name": "方向 A"}, {"id": "beta", "name": "方向 B"}]


def test_report_direction_defaults_to_active_and_respects_all(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("output_dir: run\ndiscovery:\n  interest_description: alpha\n", encoding="utf-8")
    add_report(tmp_path / "run", "2026-09-01", "first", profile_id="alpha")
    app = create_app(config)
    with TestClient(app) as client:
        def page(url):
            return BeautifulSoup(client.get(url).text, "html.parser")

        opening = page("/reports")
        assert opening.select_one('select[name="direction"] option[selected]')["value"] == "alpha"
        assert len(opening.select(".report-row")) == 1
        app.state.profiles.save({"id": "beta", "name": "方向 B"})
        app.state.profiles.activate("beta")
        empty = page("/reports")
        assert empty.select_one('select[name="direction"] option[selected]').get_text() == "方向 B"
        assert not empty.select(".report-row")
        searched = page("/reports?q=Paper&sort=added_asc&direction=")
        cleared = page(searched.select_one('[aria-label="清除搜索"]')["href"])
        for result in (searched, cleared):
            assert result.select_one('select[name="direction"] option[selected]')["value"] == ""
            assert len(result.select(".report-row")) == 1


def test_reports_page_filters_by_direction_and_deletes_all_attempts(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("output_dir: run\ndiscovery:\n  interest_description: fixture\n", encoding="utf-8")
    root = tmp_path / "run"
    old = add_report(root, "2026-09-01", "old", profile_id="alpha")
    new = add_report(root, "2026-09-02", "new", version=2, profile_id="beta", profile_name="方向 B")
    other = add_report(root, "2026-09-02", "other", arxiv_id="2407.05601")
    app = create_app(config)

    with TestClient(app) as client:
        completed = app.state.jobs.submit("report", "saved report", lambda: new / "report.html")
        deadline = time.monotonic() + 2
        while app.state.jobs.get(completed.id).status in {"queued", "running"} and time.monotonic() < deadline:
            time.sleep(.01)
        assert app.state.jobs.get(completed.id).result_url
        page = BeautifulSoup(client.get("/reports?direction=").text, "html.parser")
        assert len(page.select(".report-row")) == 2
        assert {x.get_text(strip=True) for x in page.select(".report-direction")} >= {"方向 A", "方向 B"}
        filtered = BeautifulSoup(client.get("/reports?direction=beta").text, "html.parser")
        assert len(filtered.select(".report-row")) == 1
        assert filtered.select_one('.report-row .report-id').get_text().startswith("2407.05600")
        selected = next(item for item in grouped_report_library(report_library(root)) if item["arxiv_id"] == "2407.05600")
        stale = client.post("/reports/delete", data={"arxiv_id": "2407.05600", "report_id": "2026-09-01/reports/old/report.html"}, follow_redirects=False)
        assert stale.status_code == 409
        deleted = client.post("/reports/delete", data={"arxiv_id": "2407.05600", "report_id": selected["report_id"], "delete_tokens": selected["delete_token"]}, follow_redirects=False)
        assert deleted.status_code == 303
        assert not old.exists() and not new.exists() and other.exists()
        assert app.state.jobs.get(completed.id).result_url is None
        assert len(BeautifulSoup(client.get("/reports?direction=").text, "html.parser").select(".report-row")) == 1


def test_clearing_history_keeps_the_default_and_what_directions_or_conversations_need(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("output_dir: run\ndiscovery:\n  interest_description: fixture\n", encoding="utf-8")
    root = tmp_path / "run"
    oldest = add_report(root, "2026-09-01", "oldest")
    older = add_report(root, "2026-09-02", "older", quality="full")
    cited = add_report(root, "2026-09-02", "cited")
    default = add_report(root, "2026-09-03", "default", version=2, quality="full")
    beta = add_report(root, "2026-09-01", "beta", profile_id="beta", profile_name="方向 B")
    unfinished = root / "2026-09-04" / "reports" / "unfinished"
    write_json(unfinished / "metadata.json", {"profile_id": "alpha", "paper": {"arxiv_id": "2407.05600", "version": 2}})
    other = add_report(root, "2026-09-02", "other", arxiv_id="2407.05601")
    # A conversation that asks on needs the report it cites.
    write_json(root / ".reading" / f"{'a' * 32}.json", {
        "format": 2, "id": "a" * 32, "mode": "report", "title": "cited", "messages": [],
        "paper": {"arxiv_id": "2407.05600", "version": 1},
        "references": [{"report_id": "2026-09-02/reports/cited/report.html",
                        "paper": {"arxiv_id": "2407.05600", "version": 1}}]})
    with TestClient(create_app(config)) as client:
        page = BeautifulSoup(client.get("/reports?direction=").text, "html.parser")
        [form] = page.select(".report-history-delete-form")
        assert (form["data-count"], form["data-unfinished"], form["data-kept-others"]) == ("3", "1", "2")
        assert "删除其余 3 份历史报告" in form.get_text()
        labels = [item.select_one("strong").get_text() for item in form.find_parent("details").select("li[data-kept]")]
        assert sorted(labels) == sorted(["默认", "该方向保留", "对话在用"])
        data = {field["name"]: field["value"] for field in form.select("input[type=hidden]")}
        assert data["report_id"] == "2026-09-03/reports/default/report.html"
        # A default that changed meanwhile, or a stale confirmation, deletes nothing.
        older_default = {**data, "report_id": "2026-09-02/reports/older/report.html"}
        assert client.post("/reports/delete-history", data=older_default).status_code == 409
        assert client.post("/reports/delete-history", data={**data, "delete_tokens": "stale"}).status_code == 409
        # The whole paper's token confirms deleting every report, not only the history.
        [row] = [item for item in deletion_rows(client) if item["arxiv_id"] == "2407.05600"]
        whole = {**data, "delete_tokens": row["delete_token"]}
        assert client.post("/reports/delete-history", data=whole).status_code == 409
        assert oldest.exists() and older.exists()
        response = client.post("/reports/delete-history", data=data, headers={"Accept": "application/json"})
        assert response.status_code == 200, response.text
        assert response.json()["removed"] == 3
        assert not oldest.exists() and not older.exists() and not unfinished.exists()
        assert default.exists() and beta.exists() and cited.exists() and other.exists()
        page = BeautifulSoup(client.get("/reports?direction=").text, "html.parser")
        assert not page.select(".report-history-delete-form")
        # What remains is a new set of reports, confirmed by the token the response returned.
        token = response.json()["delete_token"]
        assert token and token != row["delete_token"]
        [row] = [item for item in deletion_rows(client) if item["arxiv_id"] == "2407.05600"]
        assert row["delete_token"] == token
        deleted = client.post("/reports/delete", follow_redirects=False, data={
            "arxiv_id": "2407.05600", "report_id": data["report_id"], "delete_tokens": token})
        assert deleted.status_code == 303 and not default.exists() and not beta.exists() and not cited.exists()


def test_history_keeps_the_only_full_report_behind_an_abstract_fallback(tmp_path):
    root = tmp_path / "run"
    add_report(root, "2026-09-01", "stale")
    add_report(root, "2026-09-02", "full", quality="full")
    add_report(root, "2026-09-03", "fallback", version=2)
    [paper] = grouped_report_library(report_library(root))
    assert paper["report_id"] == "2026-09-03/reports/fallback/report.html"
    assert paper["history_ids"] == ["2026-09-01/reports/stale/report.html"]
    assert {entry["url"].split("/")[-2]: entry["kept"] for entry in paper["history"]} == {
        "fallback": "default", "full": "complete", "stale": ""}


def test_report_delete_rejects_invalid_id(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("output_dir: run\ndiscovery:\n  interest_description: fixture\n", encoding="utf-8")
    app = create_app(config)
    with TestClient(app) as client:
        response = client.post("/reports/delete", data={"arxiv_id": "../outside", "report_id": "ignored"})
        assert response.status_code == 400


@pytest.mark.parametrize("batch", [False, True])
def test_report_delete_waits_for_active_generation(tmp_path, batch):
    config = tmp_path / "config.yaml"
    config.write_text("output_dir: run\ndiscovery:\n  interest_description: fixture\n", encoding="utf-8")
    root = tmp_path / "run"
    existing = add_report(root, "2026-09-02", "current")
    other = add_report(root, "2026-09-02", "other", arxiv_id="2407.05601")
    app = create_app(config)
    started, release = threading.Event(), threading.Event()
    def holding():
        started.set()
        release.wait(5)
        return existing / "report.html"
    request = capture_request("report", AppConfig(profile_id="fixture", output_dir="run"), tmp_path,
                              arxiv_id="2407.05600v1", snapshot=None)
    with TestClient(app) as client:
        job = app.state.jobs.submit("report", "fixture", holding, request=request, profile_id="fixture")
        try:
            assert started.wait(2)
            catalog = {item["arxiv_id"]: item for item in grouped_report_library(report_library(root))}
            current = catalog["2407.05600"]
            if batch:
                response = client.post("/reports/delete-batch", data={"report_ids": [
                    catalog["2407.05601"]["report_id"], current["report_id"]], "delete_tokens": [r["delete_token"] for r in catalog.values()]})
            else:
                response = client.post("/reports/delete", data={"arxiv_id": "2407.05600", "report_id": current["report_id"], "delete_tokens": current["delete_token"]})
            assert response.status_code == 409
            assert existing.exists() and other.exists()
        finally:
            release.set()


def test_batch_delete_selected_reports_and_keep_filters(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("output_dir: run\ndiscovery:\n  interest_description: fixture\n", encoding="utf-8")
    root = tmp_path / "run"
    old = add_report(root, "2026-09-01", "old")
    current = add_report(root, "2026-09-02", "current", version=2, profile_id="beta")
    second = add_report(root, "2026-09-02", "second", arxiv_id="2407.05601")
    unselected = add_report(root, "2026-09-02", "unselected", arxiv_id="2407.05602")
    (old / "method-figure.png").write_bytes(b"figure")
    app = create_app(config)
    with TestClient(app) as client:
        job = app.state.jobs.submit("report", "fixture", lambda: current / "report.html")
        deadline = time.monotonic() + 2
        while app.state.jobs.get(job.id).status in {"queued", "running"} and time.monotonic() < deadline:
            time.sleep(.01)
        assert app.state.jobs.get(job.id).result_url
        page = BeautifulSoup(client.get("/reports?direction=beta").text, "html.parser")
        choices = page.select('.report-selection')
        assert len(choices) == 1
        assert choices[0]["form"] == "report-bulk-delete-form"
        assert page.select_one('#report-bulk-delete-form button[type="submit"]').has_attr("disabled")
        catalog = {item["arxiv_id"]: item for item in grouped_report_library(report_library(root))}
        first_id = catalog["2407.05600"]["report_id"]
        response = client.post("/reports/delete-batch", data={
            "report_ids": [first_id, catalog["2407.05601"]["report_id"], first_id],
            "delete_tokens": [catalog[aid]["delete_token"] for aid in ("2407.05600", "2407.05601")],
            "q": "Paper", "direction": "beta",
        }, follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == "/reports?q=Paper&direction=beta"
        assert not old.exists() and not current.exists() and not second.exists()
        assert unselected.exists()
        assert app.state.jobs.get(job.id).result_url is None


@pytest.mark.parametrize("invalid", ["2026-09-01/reports/old/report.html", "../outside"])
def test_batch_delete_rejects_stale_or_unknown_selection_before_deleting(tmp_path, invalid):
    config = tmp_path / "config.yaml"
    config.write_text("output_dir: run\ndiscovery:\n  interest_description: fixture\n", encoding="utf-8")
    root = tmp_path / "run"
    old = add_report(root, "2026-09-01", "old")
    current = add_report(root, "2026-09-02", "current", version=2)
    app = create_app(config)
    with TestClient(app) as client:
        report_id = grouped_report_library(report_library(root))[0]["report_id"]
        response = client.post("/reports/delete-batch", data={"report_ids": [report_id, invalid]})
        assert response.status_code == 409
        assert old.exists() and current.exists()
        assert client.post("/reports/delete-batch", data={}).status_code == 422


@pytest.mark.parametrize("batch", [False, True])
def test_delete_report_without_paper_identity(tmp_path, batch):
    config = tmp_path / "config.yaml"
    config.write_text("output_dir: run\ndiscovery:\n  interest_description: fixture\n", encoding="utf-8")
    root = tmp_path / "run"
    orphan = add_report(root, "2026-10-01", "draft-orphan")
    write_json(orphan / "metadata.json", {"evidence": {}})
    other_orphan = add_report(root, "2026-10-01", "other-orphan")
    write_json(other_orphan / "metadata.json", {})
    valid = add_report(root, "2026-10-01", "valid")
    report_id = (orphan / "report.html").relative_to(root).as_posix()
    with TestClient(create_app(config)) as client:
        token = next(r["delete_token"] for r in deletion_rows(client) if r["report_id"] == report_id)
        if batch:
            response = client.post("/reports/delete-batch", data={"report_ids": [report_id], "delete_tokens": token}, follow_redirects=False)
        else:
            response = client.post("/reports/delete", data={"arxiv_id": "", "report_id": report_id, "delete_tokens": token}, follow_redirects=False)
        assert response.status_code == 303, response.text
        assert not orphan.exists()
        assert other_orphan.exists() and valid.exists()


def test_catalog_profile_names_and_direction_guard_update_without_restart(tmp_path):
    """Faster profile reads must not freeze names or accept an obsolete direction."""
    from paperloom.profiles.profiles import ProfileManager

    config = tmp_path / 'config.yaml'
    config.write_text('output_dir: run\n', encoding='utf-8')
    manager = ProfileManager(tmp_path)
    manager.save({'id': 'alpha', 'name': 'Alpha'})
    manager.active_path.write_text('alpha', encoding='utf-8')
    add_report(tmp_path / 'run', '2026-10-08', 'paper', profile_id='alpha')
    with TestClient(create_app(config)) as client:
        first = client.get('/api/reports').json()['reports'][0]
        assert first['directions'] == [{'id': 'alpha', 'name': 'Alpha'}]
        manager.save({'id': 'alpha', 'name': 'Renamed'})
        updated = client.get('/api/reports').json()['reports'][0]
        assert updated['directions'] == [{'id': 'alpha', 'name': 'Renamed'}]
        manager.save({'id': 'beta', 'name': 'Beta'})
        manager.active_path.write_text('beta', encoding='utf-8')
        assert client.get('/api/reports', headers={'X-Paperloom-Profile': 'alpha'}).status_code == 409
        assert client.get('/api/reports', headers={'X-Paperloom-Profile': 'beta'}).status_code == 200


def test_batch_rejects_changed_members_even_with_same_representative(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("output_dir: run\n", encoding="utf-8")
    root = tmp_path / "run"
    first = add_report(root, "2026-09-02", "first", arxiv_id="2407.05601")
    second = add_report(root, "2026-09-02", "current", version=3)
    with TestClient(create_app(config)) as client:
        rows = deletion_rows(client)
        extra = add_report(root, "2026-09-01", "older", version=1)
        response = client.post("/reports/delete-batch", data={
            "report_ids": [r["report_id"] for r in rows], "delete_tokens": [r["delete_token"] for r in rows]})
        assert response.status_code == 409
        assert all(folder.is_dir() for folder in (first, second, extra))


def test_publication_during_confirmed_deletion_keeps_new_report(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace
    from paperloom.reports import report_publication, report_store

    config = tmp_path / "config.yaml"
    config.write_text("output_dir: run\n", encoding="utf-8")
    root = tmp_path / "run"
    old = add_report(root, "2026-09-02", "old")
    new = old.with_name("new")
    new.mkdir()
    removing, publishing, release = threading.Event(), threading.Event(), threading.Event()
    remove = report_store._remove_attempt
    lock = report_publication.catalog_lock

    def hold_removal(folder):
        removing.set()
        assert release.wait(10)
        remove(folder)

    def entering_publication(output):
        publishing.set()
        return lock(output)

    monkeypatch.setattr(report_store, "_remove_attempt", hold_removal)
    monkeypatch.setattr(report_publication, "catalog_lock", entering_publication)
    with TestClient(create_app(config)) as client, ThreadPoolExecutor(2) as workers:
        selected, = deletion_rows(client)
        paper = SimpleNamespace(title="New attempt", arxiv_id=selected["arxiv_id"])
        deletion = workers.submit(client.post, "/reports/delete", follow_redirects=False, data={
            "arxiv_id": paper.arxiv_id, "report_id": selected["report_id"], "delete_tokens": selected["delete_token"]})
        try:
            assert removing.wait(10)
            publication = workers.submit(report_publication.save_report_files, new, "# New", paper,
                {"paper": vars(paper), "profile_id": "alpha"}, (new / "report.html").relative_to(root).as_posix(),
                catalog_root=root)
            assert publishing.wait(10)
            assert not (new / "metadata.json").exists()
        finally:
            release.set()
        assert deletion.result().status_code == 303
        publication.result()
        assert not old.exists()
        refreshed, = deletion_rows(client)
        assert refreshed["report_id"] == (new / "report.html").relative_to(root).as_posix()


def test_batch_disk_failure_identifies_remaining_papers(tmp_path, monkeypatch):
    import shutil
    config = tmp_path / "config.yaml"
    config.write_text("output_dir: run\n", encoding="utf-8")
    root = tmp_path / "run"
    ids = ["2407.05601", "2407.05602", "2407.05603"]
    folders = [add_report(root, "2026-09-02", aid, arxiv_id=aid) for aid in ids]
    remove = shutil.rmtree
    def fail_second(folder):
        if folder == folders[1]:
            (folder / "metadata.json").unlink()
            (folder / "report.html").unlink()
            raise PermissionError("occupied")
        remove(folder)
    with TestClient(create_app(config)) as client:
        rows = {r["arxiv_id"]: r for r in deletion_rows(client)}
        monkeypatch.setattr(shutil, "rmtree", fail_second)
        response = client.post("/reports/delete-batch", data={
            "report_ids": [rows[i]["report_id"] for i in ids], "delete_tokens": [rows[i]["delete_token"] for i in ids]})
        assert response.status_code == 500
        detail = response.json()["detail"]
        assert all(f"{label}：{aid}" in detail for label, aid in zip(["已删除", "未删完", "未处理"], ids))
        assert [folder.exists() for folder in folders] == [False, True, True]
        rows = deletion_rows(client)
        assert {r["arxiv_id"] for r in rows} == set(ids[1:])
        monkeypatch.setattr(shutil, "rmtree", remove)
        retry = client.post("/reports/delete-batch", data={
            "report_ids": [r["report_id"] for r in rows], "delete_tokens": [r["delete_token"] for r in rows]})
        assert retry.status_code == 200
        assert all(not folder.exists() for folder in folders)
