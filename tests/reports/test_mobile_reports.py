
from bs4 import BeautifulSoup

from paperloom.reports.mobile_export import export_catalog
from paperloom.web.web_catalog import grouped_report_library, report_library
from tests.reports.test_report_catalog import add_report


def test_phone_copy_contains_default_report_and_its_reading_material(tmp_path):
    root = tmp_path / "run"
    add_report(root, "2026-09-01", "old")
    report = add_report(root, "2026-09-02", "chosen", version=2)
    (report / "report.md").write_text(
        "# Mobile paper\n\n## Results\n\n![plot](plot.png)\n\n$x+1$ [原文](paper.pdf#page=4)", encoding="utf-8")
    (report / "plot.png").write_bytes(b"plot")
    (report / "unused.png").write_bytes(b"unused")
    output = tmp_path / "public"
    entries = export_catalog(grouped_report_library(report_library(root)), output, {})
    index = BeautifulSoup((output / "index.html").read_text(encoding="utf-8"), "html.parser")
    page = output / index.select_one("main a")["href"]
    body = BeautifulSoup(page.read_text(encoding="utf-8"), "html.parser")
    assert body.h1.get_text() == "Mobile paper"
    assert (page.parent / body.img["src"]).read_bytes() == b"plot"
    assert body.select_one(".math-inline")
    assert body.find("a", string="原文")["href"] == "https://arxiv.org/pdf/2407.05600v2#page=4"
    assert len(entries) == 1
    assert not list(output.rglob("*.pdf"))
    assert not list(output.rglob("unused.png"))
    assert not list(output.rglob("metadata.json"))
    export_catalog([], output, entries)
    assert page.relative_to(output).as_posix() in (output / "index.html").read_text(encoding="utf-8")


def test_update_button_is_available_only_for_configured_library(tmp_path):
    from fastapi.testclient import TestClient
    from paperloom.web import create_app

    config = tmp_path / "config.yaml"
    config.write_text("output_dir: run\n", encoding="utf-8")
    with TestClient(create_app(config)) as client:
        assert "更新手机报告库" not in client.get("/reports").text
        assert client.post("/reports/publish-mobile").status_code == 409
        config.write_text("output_dir: run\nmobile_reports_host: phone\n", encoding="utf-8")
        page = BeautifulSoup(client.get("/reports").text, "html.parser")
        assert page.select_one("#publish-mobile").get_text(strip=True) == "更新手机报告库"
