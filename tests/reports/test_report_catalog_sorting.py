"""Report ordering uses latest generation and publication dates, never repair mtimes."""
import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
import pytest

from paperloom.utils import write_json
from paperloom.web import create_app


def seed(root: Path, name: str, aid: str, day: int, published: str, *,
         version: int = 1, generated: str = "", profile: str = "alpha") -> Path:
    folder = root / "run" / f"2026-10-{day:02}" / "reports" / name
    write_json(folder / "metadata.json", {
        "profile_id": profile, "profile_name": profile, "generated_at": generated,
        "paper": {"arxiv_id": aid, "title": f"Paper {aid}", "version": version,
                  "published": published, "authors": []},
    })
    (folder / "report.html").write_text("report", encoding="utf-8")
    return folder


@pytest.fixture
def catalog(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("output_dir: run\ndiscovery:\n  interest_description: alpha\n", encoding="utf-8")
    # The newest generation can belong to an older paper version than the displayed report.
    oldest = seed(tmp_path, "a-old", "2407.00001", 1, "2024-07-03T00:30:00+08:00")
    seed(tmp_path, "a-new", "2407.00001", 3, "", version=2, profile="beta")
    seed(tmp_path, "a-regenerated", "2407.00001", 19, "", generated="2026-10-20T08:00:00+08:00")
    second = seed(tmp_path, "b", "2407.00002", 2, "2024-07-02T23:30:00Z",
                  generated="2026-10-02T22:00:00+08:00")
    seed(tmp_path, "c", "2407.00003", 2, "2024-07-01",
         generated="2026-10-02T15:00:00Z")
    seed(tmp_path, "d", "2407.00004", 4, "invalid-date", generated="invalid-date")
    # Simulate later repairs or copying old files; generation dates still come from metadata.
    for path in (oldest, second):
        os.utime(path / "report.html", (1900000000, 1900000000))
    with TestClient(create_app(config)) as client:
        yield client


def test_history_opens_each_saved_copy_in_generation_order(catalog):
    page = BeautifulSoup(catalog.get("/reports").text, "html.parser")
    history, = page.select(".report-history")
    assert "共 3 份" in history.summary.get_text()
    links = history.select("li a")
    assert [link["href"].split("/")[-2] for link in links] == ["a-regenerated", "a-new", "a-old"]
    assert "2026-10-20 08:00:00" in links[0].get_text()
    assert "默认" in links[1].get_text() and "beta" in links[1].get_text()
    assert links[1]["href"] == history.find_parent("article").select_one("h2 a")["href"]
    assert all(catalog.get(link["href"]).status_code == 200 for link in links)


@pytest.mark.parametrize(("order", "expected"), [
    ("added_asc", [2, 3, 4, 1]),
    ("added_desc", [1, 4, 3, 2]),
    ("published_asc", [3, 1, 2, 4]),
    ("published_desc", [2, 1, 3, 4]),
    ("opened_desc", [1, 4, 3, 2]),
    ("invalid", [1, 4, 3, 2]),
])
def test_ordering_keeps_directory_and_cards_in_sync(catalog, order, expected):
    response = catalog.get("/reports", params={"sort": order})
    assert response.status_code == 200
    page = BeautifulSoup(response.text, "html.parser")
    cards = page.select(".report-row")
    actual = [int(card.select_one(".report-id").get_text().split("·")[0].strip().split(".")[1])
              for card in cards]
    assert actual == expected
    links = page.select(".report-directory-link")
    assert [link.select_one("strong").get_text() for link in links] == [
        card.select_one("h2").get_text() for card in cards]
    for link, card in zip(links, cards):
        assert link["href"] == f"#{card['id']}"
    regenerated = next(card for card in cards if "2407.00001" in card.select_one(".report-id").get_text())
    assert "a-new" in regenerated.select_one("h2 a")["href"]
    assert regenerated.select_one("time").get_text() == "2026-10-20"
    assert "发表：2024-07-03" in regenerated.get_text()


def test_sort_is_retained_in_search_clear_filters_and_delete_forms(catalog):
    page = BeautifulSoup(catalog.get("/reports?q=Paper&direction=alpha&sort=published_asc").text, "html.parser")
    assert page.select_one("#report-sort option[selected]")["value"] == "published_asc"
    clear = page.select_one('[aria-label="清除搜索"]')["href"]
    assert parse_qs(urlsplit(clear).query) == {"direction": ["alpha"], "sort": ["published_asc"]}
    cleared = BeautifulSoup(catalog.get(clear).text, "html.parser")
    assert [card.select_one(".report-id").get_text().strip().split(" ·")[0]
            for card in cleared.select(".report-row")] == ["2407.00003", "2407.00001", "2407.00002", "2407.00004"]
    for form in page.select(".report-delete-form, #report-bulk-delete-form"):
        assert form.select_one('[name="sort"]')["value"] == "published_asc"


@pytest.mark.parametrize("batch", [False, True])
def test_deletion_redirect_keeps_sort_and_filters(catalog, batch):
    page = BeautifulSoup(catalog.get("/reports?sort=published_asc").text, "html.parser")
    form = page.select_one(".report-delete-form")
    data = {"q": "Paper", "direction": "alpha", "sort": "published_asc"}
    data["delete_tokens"] = form.select_one('[name="delete_tokens"]')["value"]
    if batch:
        data["report_ids"] = [form.select_one('[name="report_id"]')["value"]]
    else:
        data.update({key: form.select_one(f'[name="{key}"]')["value"] for key in ("arxiv_id", "report_id")})
    response = catalog.post("/reports/delete-batch" if batch else "/reports/delete", data=data, follow_redirects=False)
    assert response.status_code == 303
    assert parse_qs(urlsplit(response.headers["location"]).query) == {
        "q": ["Paper"], "direction": ["alpha"], "sort": ["published_asc"]}


def paper_order(client, query="sort=opened_desc"):
    page = BeautifulSoup(client.get(f"/reports?{query}").text, "html.parser")
    cards = page.select(".report-row")
    assert [link.select_one("strong").get_text() for link in page.select(".report-directory-link")] == [
        card.select_one("h2").get_text() for card in cards]
    return [int(card.select_one(".report-id").get_text().split("·")[0].strip().split(".")[1])
            for card in cards]


def test_recent_opens_reorder_papers_and_survive_new_versions(catalog, tmp_path):
    # Opening an old, non-representative version still updates the shared paper.
    old = "/artifacts/2026-10-01/reports/a-old/report.html"
    second = "/artifacts/2026-10-02/reports/b/report.html"
    assert catalog.get(old).status_code == 200
    assert paper_order(catalog) == [1, 4, 3, 2]
    assert catalog.get(second).status_code == 200
    assert paper_order(catalog) == [2, 1, 4, 3]
    # Refreshing the same report makes it most recently opened again.
    assert catalog.get(old).status_code == 200
    assert paper_order(catalog) == [1, 2, 4, 3]
    # Missing/invalid sorting defaults to recent opens; explicit choices still work.
    assert paper_order(catalog, "") == [1, 2, 4, 3]
    assert paper_order(catalog, "sort=invalid") == [1, 2, 4, 3]
    assert paper_order(catalog, "sort=") == [1, 2, 4, 3]
    assert paper_order(catalog, "sort=added_desc") == [1, 4, 3, 2]
    assert paper_order(catalog, "sort=opened_desc&direction=beta") == [1]
    seed(tmp_path, "a-newest", "2407.00001v3", 21, "", version=3, profile="gamma")
    assert paper_order(catalog) == [1, 2, 4, 3]
    page = BeautifulSoup(catalog.get("/reports?sort=opened_desc").text, "html.parser")
    assert "a-newest" in page.select_one(".report-row h2 a")["href"]
    page = BeautifulSoup(catalog.get("/reports?q=Paper").text, "html.parser")
    assert page.select_one("#report-sort option[selected]")["value"] == "opened_desc"
    assert all(form.select_one('[name="sort"]')["value"] == "opened_desc"
               for form in page.select(".report-delete-form, #report-bulk-delete-form"))


def test_report_open_history_survives_application_restart(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("output_dir: run\ndiscovery:\n  interest_description: alpha\n", encoding="utf-8")
    seed(tmp_path, "first", "2407.00001", 1, "")
    seed(tmp_path, "second", "2407.00002", 2, "")
    with TestClient(create_app(config)) as first:
        assert paper_order(first) == [2, 1]
        assert first.get("/artifacts/2026-10-01/reports/first/report.html").status_code == 200
        assert paper_order(first) == [1, 2]
    with TestClient(create_app(config)) as restarted:
        assert paper_order(restarted) == [1, 2]


def test_only_successful_report_body_gets_are_recorded(catalog, tmp_path, monkeypatch):
    from paperloom.reports.markdown_rendering import ReportRenderError
    from paperloom.reports.report_visits import ReportVisitStore
    from paperloom.web.web_artifacts import ReportStaticFiles

    url = "/artifacts/2026-10-02/reports/b/report.html"
    store = ReportVisitStore(tmp_path / "run")
    assert catalog.head(url).status_code == 200
    assert catalog.get("/artifacts/2026-10-02/reports/missing/report.html").status_code == 404
    folder = tmp_path / "run" / "2026-10-02" / "reports" / "b"
    (folder / "figure.png").write_bytes(b"image")
    assert catalog.get(url.replace("report.html", "figure.png")).status_code == 200
    assert catalog.get(url.replace("report.html", "metadata.json")).status_code == 200
    assert catalog.get("/api/reports").status_code == 200
    assert paper_order(catalog) == [1, 4, 3, 2]
    assert store.snapshot() == {}

    def fail_render(self, path):
        raise ReportRenderError("invalid report")

    with monkeypatch.context() as patch:
        patch.setattr(ReportStaticFiles, "_report", fail_render)
        assert catalog.get(url).status_code == 422
    assert store.snapshot() == {}
    first = catalog.get(url)
    assert first.status_code == 200
    assert first.headers["cache-control"] == "no-cache"
    assert set(store.snapshot()) == {"paper:2407.00002"}
    # A cached HTML-only report is still a genuine repeat open.
    previous = store.snapshot()["paper:2407.00002"]
    assert catalog.get(url, headers={"If-None-Match": first.headers["etag"]}).status_code == 304
    assert store.snapshot()["paper:2407.00002"] > previous
    assert catalog.get("/artifacts/.report-visits/history.json").status_code == 404


def test_rendered_markdown_body_opens_are_recorded(catalog, tmp_path):
    folder = tmp_path / "run" / "2026-10-02" / "reports" / "b"
    (folder / "report.md").write_text("# Paper\n\nA report.", encoding="utf-8")
    url = "/artifacts/2026-10-02/reports/b/report.html"
    response = catalog.get(url)
    assert response.status_code == 200
    assert "A report." in response.text
    assert paper_order(catalog) == [2, 1, 4, 3]


def test_recent_sort_uses_generation_order_for_equal_or_missing_open_times():
    from paperloom.web.web_catalog import sort_report_library

    reports = [
        {"report_id": "a", "latest_generated_at": "2026-10-01", "last_opened_at": "2026-11-14T08:00:00+08:00"},
        {"report_id": "b", "latest_generated_at": "2026-10-02", "last_opened_at": "2026-11-14T00:00:00Z"},
        {"report_id": "c", "latest_generated_at": "2026-10-03", "last_opened_at": "invalid"},
        {"report_id": "d", "latest_generated_at": "2026-10-04"},
        {"report_id": "e", "latest_generated_at": "invalid"},
    ]
    assert [item["report_id"] for item in sort_report_library(reports, "opened_desc")] == ["b", "a", "d", "c", "e"]


def test_manual_reading_record_survives_versions_and_direction_filters(catalog, tmp_path):
    endpoint = "/api/reports/reading-record"
    old = "2026-10-01/reports/a-old/report.html"
    second = "2026-10-02/reports/b/report.html"
    query = "sort=importance_desc&mark=unread"
    assert catalog.post(endpoint, data={"report_id": second, "rating": 5}).json() == {"mark": "unread", "rating": 5}
    assert catalog.get("/artifacts/" + second).status_code == 200
    assert paper_order(catalog, query) == [2, 1, 4, 3]
    assert catalog.post(endpoint, data={"report_id": old, "mark": "skimmed"}).json()["rating"] == 0
    seed(tmp_path, "a-v3", "2407.00001v3", 22, "", version=3, profile="gamma")
    assert paper_order(catalog, "direction=gamma&mark=skimmed") == [1]
    assert paper_order(catalog, query) == [2, 4, 3]
    assert catalog.post(endpoint, data={"report_id": second, "mark": "read"}).json()["rating"] == 5
    assert catalog.post(endpoint, data={"report_id": second, "rating": 7}).status_code == 422
    assert catalog.post(endpoint, data={"report_id": second, "rating": 0}).json() == {"mark": "read", "rating": 0}
    assert catalog.get("/artifacts/report-marks.json").status_code == 404


@pytest.mark.parametrize("content", ["{", "null", '{"paper:2407.00001":{"mark":"read","rating":"five"}}'])
def test_corrupt_reading_record_keeps_catalog_accessible_and_original_file_intact(catalog, tmp_path, content):
    path = tmp_path / "run" / "report-marks.json"
    path.write_text(content, encoding="utf-8")
    assert len(paper_order(catalog, "sort=importance_desc&mark=unread")) == 4
    response = catalog.post("/api/reports/reading-record", data={
        "report_id": "2026-10-02/reports/b/report.html", "rating": 2})
    assert response.is_error
    assert path.read_text(encoding="utf-8") == content
