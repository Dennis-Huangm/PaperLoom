from __future__ import annotations

from pathlib import Path

import pymupdf

from paperloom.papers.models import FigureCandidate
from paperloom.reports.report_figures import merge_report_figures, raster_size


def _image(path: Path, width: int, height: int) -> Path:
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, width, height), False)
    pix.clear_with(200)
    if path.suffix == ".jpg":
        path.write_bytes(pix.tobytes("jpeg"))
    else:
        pix.save(path)
    return path


def _pair(tmp_path: Path, html_size: tuple[int, int], crop_size: tuple[int, int], *,
          crop_suffix: str = ".jpg") -> tuple[FigureCandidate, FigureCandidate]:
    pdf = FigureCandidate(_image(tmp_path / f"page-figure-02-page-03{crop_suffix}", *crop_size), 3,
                          "Figure 2: Comparison", kind="page_figure")
    html = FigureCandidate(_image(tmp_path / "html-figure-02.png", *html_size), 0,
                           "Figure 2: Comparison", kind="html_figure")
    return pdf, html


def test_raster_size_reads_png_and_jpeg_headers(tmp_path: Path) -> None:
    assert raster_size(_image(tmp_path / "a.png", 430, 225)) == (430, 225)
    assert raster_size(_image(tmp_path / "b.jpg", 1356, 725)) == (1356, 725)
    (tmp_path / "c.gif").write_bytes(b"GIF89a")
    assert raster_size(tmp_path / "c.gif") is None
    assert raster_size(tmp_path / "missing.png") is None


def test_a_sharp_html_image_is_kept(tmp_path: Path) -> None:
    pdf, html = _pair(tmp_path, (1200, 640), (1921, 1024))
    [figure] = merge_report_figures([pdf], [html])
    assert figure.kind == "html_figure" and figure.page == 3


def test_a_low_resolution_html_image_gives_way_to_a_matching_pdf_crop(tmp_path: Path) -> None:
    pdf, html = _pair(tmp_path, (430, 225), (1356, 725))
    [figure] = merge_report_figures([pdf], [html])
    assert figure.kind == "page_figure" and figure.path == pdf.path


def test_a_low_resolution_html_image_is_kept_when_the_crop_looks_partial(tmp_path: Path) -> None:
    # A crop with a different shape probably missed part of the figure.
    pdf, html = _pair(tmp_path, (440, 401), (1049, 537))
    [figure] = merge_report_figures([pdf], [html])
    assert figure.kind == "html_figure"


def test_a_low_resolution_html_image_is_kept_without_a_crop(tmp_path: Path) -> None:
    pdf, html = _pair(tmp_path, (430, 225), (1356, 725))
    pdf.image_available = False
    [figure] = merge_report_figures([pdf], [html])
    assert figure.kind == "html_figure"
