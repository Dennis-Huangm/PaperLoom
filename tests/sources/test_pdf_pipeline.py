import base64
import random
from pathlib import Path
from types import SimpleNamespace

import pytest

import pymupdf as fitz

from paperloom.config import PDFConfig
from paperloom.papers.models import FigureCandidate
from paperloom.sources import pdf_pipeline
from paperloom.sources.pdf_pipeline import PDFParser, extract_report_figures, score_figure


def test_framework_figure_beats_late_result_plot() -> None:
    framework = FigureCandidate(Path("a.png"), 2, "Figure 1: Overview of our framework")
    result = FigureCandidate(Path("b.png"), 9, "Figure 8: Accuracy results")
    assert score_figure(framework) > score_figure(result)


def _indexed_jpx_pdf(path: Path) -> None:
    # A single-channel JPEG 2000 image with a PDF RGB palette, as found in
    # SketchVLM v3. Channel count alone cannot establish PNG compatibility.
    jpx = base64.b64decode(
        'AAAADGpQICANCocKAAAAFGZ0eXBqcDIgAAAAAGpwMiAAAAAtanAyaAAAABZpaGRy'
        'AAAAoAAAAPAAAQcHAAAAAAAPY29scgEAAAAAABEAAACcanAyY/9P/1EAKQAAAAAA'
        '8AAAAKAAAAAAAAAAAAAAAPAAAACgAAAAAAAAAAAAAQcBAf9SAAwAAAABAAUEBAAB'
        '/1wAE0BASEhQSEhQSEhQSEhQSEhQ/2QAJQABQ3JlYXRlZCBieSBPcGVuSlBF'
        'RyB2ZXJzaW9uIDIuNS40/5AACgAAAAAAGwAB/5PfgCgRUFStv4CAgICA/9k='
    )
    with fitz.open() as document:
        page = document.new_page()
        page.insert_text((40, 40), 'Readable source text before the indexed image.')
        xref = document.get_new_xref()
        document.update_object(xref, (
            '<< /Type /XObject /Subtype /Image /Width 240 /Height 160 '
            '/ColorSpace [/Indexed /DeviceRGB 1 <ff000000ff00>] /BitsPerComponent 8 >>'
        ))
        document.update_stream(xref, jpx, compress=False)
        document.xref_set_key(xref, 'Filter', '/JPXDecode')
        page.insert_image(fitz.Rect(40, 80, 280, 240), xref=xref)
        document.new_page().insert_text((40, 40), 'Readable source text on the next page.')
        document.save(path)


def test_embedded_images_are_not_exported_and_text_is_kept(tmp_path):
    pdf = tmp_path / 'indexed.pdf'
    _indexed_jpx_pdf(pdf)

    parsed = PDFParser(PDFConfig(use_docling_if_available=False)).parse(pdf, tmp_path / 'out')

    assert 'before the indexed image' in parsed.text
    assert 'on the next page' in parsed.text
    assert len(parsed.page_texts) == parsed.total_pages == 2
    assert parsed.figures == []
    assert not list((tmp_path / 'out').rglob('*.png'))


def _render_test_image(path: Path, width: int, height: int) -> None:
    document = fitz.open()
    page = document.new_page(width=width, height=height)
    page.draw_rect(page.rect, color=(0, 0, 0), fill=(1, 1, 1))
    page.get_pixmap().save(path)
    document.close()


def _captioned_figure_pdf(path: Path, strokes: int = 0) -> None:
    document = fitz.open()
    page = document.new_page(width=612, height=792)
    page.draw_rect(fitz.Rect(108, 72, 504, 185), color=(0, 0, 0), fill=(0.9, 0.9, 0.9))
    for index in range(strokes):
        x = 110 + index % 390
        page.draw_line((x, 80), (x, 180), color=(0, 0, 0))
    page.insert_text((108, 210), "Figure 1: Overview of the method.", fontsize=10)
    document.save(path)
    document.close()


def test_text_only_parse_writes_no_figure_images(tmp_path):
    pdf = tmp_path / 'paper.pdf'
    _captioned_figure_pdf(pdf)
    parser = PDFParser(PDFConfig(use_docling_if_available=False))

    text_only = parser.parse(pdf, tmp_path / 'text', figures=False)
    assert 'Overview of the method' in text_only.text and text_only.figures == []
    assert not list((tmp_path / 'text').rglob('*.png'))
    full = parser.parse(pdf, tmp_path / 'full')
    assert [figure.kind for figure in full.figures] == ['page_figure'] and full.figures[0].path.is_file()


def _placed_plot_pdf(path: Path, strokes: int) -> None:
    plot = fitz.open()
    page = plot.new_page(width=400, height=120)
    for index in range(strokes):
        page.draw_line((5 + index % 390, 10), (5 + index % 390, 110), color=(0, 0, 1))
    document = fitz.open()
    paper = document.new_page(width=612, height=792)
    paper.show_pdf_page(fitz.Rect(108, 72, 504, 185), plot, 0)  # How LaTeX places a PDF plot.
    paper.insert_text((108, 210), "Figure 1: Overview of the method.", fontsize=10)
    document.save(path)


@pytest.mark.parametrize('placed', [False, True])
def test_dense_vector_page_skips_drawing_extraction(tmp_path, monkeypatch, placed):
    pdf = tmp_path / 'dense.pdf'
    (_placed_plot_pdf if placed else _captioned_figure_pdf)(pdf, strokes=400)
    calls = []
    original = fitz.Page.get_drawings
    monkeypatch.setattr(fitz.Page, 'get_drawings', lambda page, *a, **k: calls.append(1) or original(page, *a, **k))
    monkeypatch.setattr(pdf_pipeline, '_DRAWING_CONTENT_LIMIT', 1000)

    figures = extract_report_figures(pdf, tmp_path / 'out')

    assert not calls
    assert [figure.page for figure in figures] == [1]


def test_extracts_complete_figures_before_experiments_only(tmp_path: Path) -> None:
    pdf_path = tmp_path / "paper.pdf"
    document = fitz.open()
    for number in (1, 2):
        page = document.new_page(width=612, height=792)
        page.draw_rect(fitz.Rect(108, 72, 504, 185), color=(0, 0, 0), fill=(0.9, 0.9, 0.9))
        page.insert_text((108, 210), f"Figure {number}: Overview of method stage {number}.", fontsize=10)
    experiment_page = document.new_page(width=612, height=792)
    experiment_page.insert_text((108, 90), "4 Experiments", fontsize=14)
    experiment_page.draw_rect(fitz.Rect(108, 120, 504, 230), color=(0, 0, 0))
    experiment_page.insert_text((108, 250), "Figure 3: Experimental results.", fontsize=10)
    document.save(pdf_path)
    document.close()

    figures = [figure for figure in extract_report_figures(pdf_path, tmp_path / "output")
               if figure.role == "method" and figure.image_available]

    assert [figure.page for figure in figures] == [1, 2]
    assert all(figure.kind == "page_figure" for figure in figures)
    assert all(figure.path.exists() for figure in figures)


def test_unpunctuated_bold_figure_label_is_a_caption_but_prose_reference_is_not(tmp_path):
    pdf = tmp_path / "bold-label.pdf"
    with fitz.open() as document:
        page = document.new_page()
        page.insert_text((70, 85), "3 Experiments", fontsize=14)
        page.draw_rect(fitz.Rect(70, 110, 230, 220), fill=(1, 0, 0))
        page.insert_text((70, 245), "Figure 2", fontname="hebo", fontsize=10)
        page.insert_text((110, 245), "Accuracy across runs.", fontsize=10)
        page.insert_text((70, 320), "Figure 3 shows the next experiment.", fontsize=11)
        document.save(pdf)
    figure, = extract_report_figures(pdf, tmp_path / "out")
    assert figure.caption == "Figure 2 Accuracy across runs."
    assert figure.role == "experiment" and figure.path.is_file()


def test_bold_figure_label_and_bold_title_separated_by_a_gap(tmp_path):
    pdf = tmp_path / "bold-title.pdf"
    with fitz.open() as document:
        page = document.new_page()
        page.draw_rect(fitz.Rect(70, 110, 230, 220), fill=(1, 0, 0))
        page.insert_text((70, 245), "Figure 11", fontname="hebo", fontsize=10)
        title_x = 70 + fitz.get_text_length("Figure 11", fontname="hebo", fontsize=10) + 4
        page.insert_text((title_x, 245), "The task pipeline.", fontname="hebo", fontsize=10)
        page.insert_text((70, 320), "Figure 12 shows another task.", fontname="hebo", fontsize=10)
        document.save(pdf)

    figure, = extract_report_figures(pdf, tmp_path / "out")
    assert figure.caption == "Figure 11 The task pipeline."
    assert figure.role == "method" and figure.path.is_file()


def test_figure_clip_excludes_nearby_shaded_abstract_but_keeps_top_labels(tmp_path):
    pdf = tmp_path / "cover.pdf"
    with fitz.open() as panel, fitz.open() as doc:
        chart = panel.new_page(width=400, height=150)
        chart.insert_text((20, 14), "Diagram labels")
        chart.draw_rect((5, 25, 395, 148), fill=(0, 0, 1))
        page = doc.new_page()
        page.draw_rect((70, 60, 470, 345), fill=(1, 0, 0))
        page.insert_text((90, 80), "Title and abstract")
        page.show_pdf_page(fitz.Rect(70, 355, 470, 505), panel, 0)
        page.insert_text((70, 520), "Figure 1: " + "Overview " * 7, fontsize=11)
        doc.save(pdf)

    figure, = extract_report_figures(pdf, tmp_path / 'out')
    image = fitz.Pixmap(figure.path)
    assert 0.36 < image.height / image.width < 0.44
    assert bytes((255, 0, 0)) not in image.color_count(colors=True)


def test_aligned_clips_keep_stacked_panels_together(tmp_path):
    pdf = tmp_path / "stacked.pdf"
    with fitz.open() as panels, fitz.open() as doc:
        page = doc.new_page()
        for color in ((1, 0, 0), (0, 0, 1)):
            panel = panels.new_page(width=400, height=100)
            panel.draw_rect((0, 0, 400, 100), fill=color)
        for i in range(2):
            y = 80 + 110 * i
            page.show_pdf_page(fitz.Rect(70, y, 470, y + 100), panels, i)
        page.insert_text((70, 305), "Figure 1: " + "Overview " * 7, fontsize=11)
        doc.save(pdf)

    figure, = extract_report_figures(pdf, tmp_path / 'out')
    image = fitz.Pixmap(figure.path)
    assert image.pixel(100, 100) == (255, 0, 0)
    assert image.pixel(100, image.height - 100) == (0, 0, 255)


def test_small_page_top_and_low_wide_plot_are_not_discarded(tmp_path):
    pdf = tmp_path / 'wide.pdf'
    with fitz.open() as doc:
        page = doc.new_page(width=414, height=615)
        page.draw_rect((34, 34, 380, 88), fill=(1, 0, 0))
        page.insert_text((34, 109), 'Figure 1: Thin plot.', fontsize=10)
        page.draw_line((34, 170), (380, 170))
        page.insert_text((34, 191), 'Figure 2: A rule alone is not an image.', fontsize=10)
        doc.save(pdf)
    first, second = extract_report_figures(pdf, tmp_path / 'out')
    assert first.image_available and not second.image_available
    assert fitz.Pixmap(first.path).pixel(100, 60) == (255, 0, 0)


def test_blank_and_padded_artwork_checked_against_rendered_ink(tmp_path):
    pdf = tmp_path / 'margins.pdf'
    with fitz.open() as doc:
        for number in (1, 2):
            page = doc.new_page()
            page.draw_rect((60, 60, 460, 260), color=None, fill=(1, 1, 1))
            if number == 2:
                page.draw_rect((150, 100, 350, 230), fill=(0, 0, 1))
            page.insert_text((60, 280), f'Figure {number}: Image.')
        doc.save(pdf)
    blank, padded = extract_report_figures(pdf, tmp_path / 'out')
    assert not blank.image_available
    assert padded.path.read_bytes().startswith(b'\x89PNG')
    pix = fitz.Pixmap(padded.path)
    assert 1000 <= pix.width < 1100
    assert pix.pixel(50, 50) == (0, 0, 255)


def test_short_caption_keeps_adjacent_bitmap_panels(tmp_path):
    pdf = tmp_path / "tiles.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        for start, color in [(60, (255, 0, 0)), (220, (0, 0, 255))]:
            pix = fitz.Pixmap(fitz.csRGB, 150, 100, bytes(color) * 15000, False)
            page.insert_image((start, 80, start + 150, 180), pixmap=pix)
        page.insert_text((60, 200), "Figure 1: Results.")
        doc.save(pdf)
    figure, = extract_report_figures(pdf, tmp_path / "out")
    image = fitz.Pixmap(figure.path)
    assert image.pixel(70, 70) == (255, 0, 0)
    assert image.pixel(image.width - 70, 70) == (0, 0, 255)


def test_dense_panel_compression_preserves_dimensions_and_file_extension(tmp_path):
    pdf = tmp_path / 'dense.pdf'
    with fitz.open() as doc:
        page = doc.new_page()
        pixels = random.Random(42).randbytes(1500 * 1000 * 3)
        page.insert_image((60, 60, 360, 260), pixmap=fitz.Pixmap(fitz.csRGB, 1500, 1000, pixels, False))
        page.insert_text((60, 280), 'Figure 1: Photo.')
        doc.save(pdf)
    figure, = extract_report_figures(pdf, tmp_path / 'out')
    assert figure.path.suffix == '.jpg'
    assert figure.path.read_bytes().startswith(b'\xff\xd8')
    pix = fitz.Pixmap(figure.path)
    assert pix.width >= 1500 and pix.height >= 1000


def test_centered_figure_narrower_than_caption_keeps_its_header(tmp_path):
    pdf = tmp_path / 'narrow.pdf'
    with fitz.open() as panel, fitz.open() as doc:
        chart = panel.new_page(width=300, height=180)
        chart.insert_text((20, 12), 'Plot title')
        chart.draw_rect((10, 48, 290, 135), fill=(0, 0, 1))
        page = doc.new_page()
        page.show_pdf_page(fitz.Rect(120, 120, 420, 300), panel, 0)
        page.insert_text((70, 332), 'Figure 1: ' + 'Overview ' * 7, fontsize=11)
        doc.save(pdf)
    figure, = extract_report_figures(pdf, tmp_path / 'out')
    assert figure.image_available
    image = fitz.Pixmap(figure.path)
    # The title is inside the first 12 points. Extra white space below
    # the chart may be trimmed, so check the text ink, not the aspect ratio.
    assert any(image.pixel(x, y)[0] < 100 for y in range(10, 90) for x in range(90, 400))


def test_long_text_inside_diagram_is_not_a_prose_boundary(tmp_path):
    pdf = tmp_path / 'prompt.pdf'
    with fitz.open() as doc:
        page = doc.new_page()
        page.draw_rect((70, 100, 470, 440), fill=(0.95, 0.95, 1))
        page.insert_text((80, 130), 'System prompt')
        page.insert_text((80, 300), '\n'.join(['These are the complete instructions to the system for this task.'] * 4))
        page.insert_text((70, 465), 'Figure 1: ' + 'Overview ' * 7)
        doc.save(pdf)
    figure, = extract_report_figures(pdf, tmp_path / 'out')
    assert figure.image_available
    assert fitz.Pixmap(figure.path).height > 1300


def test_subfigure_labels_below_a_vector_clip_are_preserved(tmp_path):
    pdf = tmp_path / 'subplots.pdf'
    with fitz.open() as panel, fitz.open() as doc:
        chart = panel.new_page(width=400, height=150)
        chart.draw_rect(chart.rect, fill=(0, 0, 1))
        page = doc.new_page()
        page.show_pdf_page(fitz.Rect(70, 90, 470, 240), panel, 0)
        page.insert_text((110, 257), '(a) Input      (b) Output', color=(1, 0, 0))
        page.insert_text((70, 280), 'Figure 1: ' + 'Overview ' * 7)
        doc.save(pdf)
    figure, = extract_report_figures(pdf, tmp_path / 'out')
    assert bytes((255, 0, 0)) in fitz.Pixmap(figure.path).color_count(colors=True)


def test_contents_and_inline_mention_do_not_hide_actual_caption(tmp_path):
    pdf = tmp_path / 'contents.pdf'
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((70, 95), 'Conclusion', fontname='hebo')
        page.insert_text((460, 95), '34', fontname='hebo')
        page = doc.new_page()
        page.insert_text((70, 100), 'We give details in\nFigure 2. We consider two variants.')
        page = doc.new_page()
        page.draw_rect((70, 100, 420, 240), fill=(0, 0, 1))
        page.insert_text((70, 260), 'Figure 2: Actual pipeline.')
        doc.save(pdf)
    for only in (None, 2):
        figure, = extract_report_figures(pdf, tmp_path / 'out', only_number=only)
        assert figure.page == 3 and figure.image_available
        assert figure.caption == 'Figure 2: Actual pipeline.'


def test_fallback_keeps_plot_labels_but_excludes_table_rules_and_heading_icons(tmp_path):
    pdf = tmp_path / 'neighbors.pdf'
    with fitz.open() as doc:
        for table in (True, False):
            page = doc.new_page()
            if table:
                page.insert_text((70, 82), 'Table 1: Evaluation')
                for y in (95, 112, 135):
                    page.draw_line((70, y), (420, y), color=(1, 0, 0))
                page.insert_text((70, 108), 'Method       Result')
            else:
                page.insert_text((70, 130), '5.6  Results on our benchmark', fontname='hebo')
                page.draw_rect((260, 121, 272, 133), fill=(1, 0, 0))
            page.insert_text((80, 153), '(a) Input                     (b) Output', fontsize=8)
            page.draw_rect((70, 159, 420, 275), fill=(0, 0, 1))
            page.insert_text((70, 298), f'Figure {page.number + 1}: Results.')
        doc.save(pdf)
    figures = extract_report_figures(pdf, tmp_path / 'out')
    assert len(figures) == 2
    for figure in figures:
        image = fitz.Pixmap(figure.path)
        assert bytes((255, 0, 0)) not in image.color_count(colors=True)
        assert 0.39 < image.height / image.width < 0.43


def test_pipe_caption_recovers_both_panels_in_empirical_analysis(tmp_path):
    pdf = tmp_path / "cases.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((70, 80), "5. Empirical Analysis", fontsize=14)
        page.draw_rect(fitz.Rect(70, 110, 200, 180), fill=(1, 0, 0))
        page.draw_rect(fitz.Rect(70, 185, 200, 255), fill=(0, 0, 1))
        page.insert_text((70, 275), "Figure 4 |Four case studies of research trajectories.")
        doc.save(pdf)
    figure, = extract_report_figures(pdf, tmp_path / "out")
    assert (figure.page, figure.role, figure.image_available) == (1, "experiment", True)
    image = fitz.Pixmap(figure.path)
    assert image.pixel(100, 50) == (255, 0, 0)
    assert image.pixel(100, image.height - 50) == (0, 0, 255)


def test_adjacent_figure_label_is_not_an_inline_caption_continuation(tmp_path):
    pdf = tmp_path / "adjacent.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        page.draw_line((70, 225), (360, 225))  # A rule spanning both columns.
        for x, number, color in [(70, 2, (1, 0, 0)), (222, 3, (0, 0, 1))]:
            page.draw_rect(fitz.Rect(x, 110, x + 138, 220), fill=color)
            page.insert_text((x, 245), f"Figure {number}: Accuracy across several runs.", fontsize=8)
        doc.save(pdf)
    left, right = extract_report_figures(pdf, tmp_path / "out")
    assert left.caption == "Figure 2: Accuracy across several runs."
    assert right.caption == "Figure 3: Accuracy across several runs."
    for figure, color in [(left, (255, 0, 0)), (right, (0, 0, 255))]:
        image = fitz.Pixmap(figure.path)
        assert image.pixel(100, 50) == color
        assert image.width < 800


def test_report_figures_include_experiment_on_boundary_page_but_not_appendix(tmp_path: Path) -> None:
    pdf = tmp_path / "mixed.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        page.draw_rect(fitz.Rect(70, 65, 400, 160))
        page.insert_text((70, 180), "Figure 1: Method overview.")
        page.insert_text((70, 260), "3 Experiments")
        page.draw_rect(fitz.Rect(70, 300, 400, 420))
        page.insert_text((70, 440), "Figure 5: Revision budget results.")
        page = doc.new_page()
        page.insert_text((70, 65), "A Additional Results", fontsize=14)
        page.draw_rect(fitz.Rect(70, 100, 400, 200))
        page.insert_text((70, 230), "Figure 6: Supplementary results.")
        doc.save(pdf)
    figures = extract_report_figures(pdf, tmp_path / "out")
    assert [(f.caption, f.role) for f in figures] == [
        ("Figure 1: Method overview.", "method"),
        ("Figure 5: Revision budget results.", "experiment"),
    ]
    assert all(f.path.is_file() for f in figures)


@pytest.mark.parametrize("reference", ["See appendix A for visualisations.", "See Figure 3 for visualisations."])
def test_figure_scan_skips_prose_appendix_reference_and_keeps_linked_appendix(tmp_path: Path, reference: str) -> None:
    pdf = tmp_path / "linked-appendix.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((70, 90), "The derivation appears in", fontsize=10)
        page.insert_text((70, 102), "appendix B), such that this line continues the paragraph.", fontsize=10)
        page.insert_text((70, 160), "4 Experiments", fontsize=14)
        page.draw_rect(fitz.Rect(70, 180, 400, 290))
        page.insert_text((70, 315), "Figure 2: Results.", fontsize=10)
        page.insert_text((70, 360), reference, fontsize=10)
        page.insert_text((70, 400), "5 Conclusion", fontsize=14)
        page = doc.new_page()
        page.insert_text((70, 70), "References", fontsize=14)
        page.insert_text((70, 690), "A", fontsize=14)
        page.insert_text((94, 690), "Visualisations", fontsize=14)
        page = doc.new_page()
        page.draw_rect(fitz.Rect(70, 110, 230, 220))
        page.draw_rect(fitz.Rect(240, 110, 400, 220))
        page.insert_text((70, 245), "Figure 3: Visualisations for both datasets.", fontsize=10)
        page.insert_text((70, 315), "B Unreferenced results", fontsize=14)
        page.draw_rect(fitz.Rect(70, 340, 400, 450))
        page.insert_text((70, 475), "Figure 4: Extra results.", fontsize=10)
        doc.save(pdf)

    figures = extract_report_figures(pdf, tmp_path / "out")

    assert [(f.page, f.role, f.section, f.image_available) for f in figures] == [
        (1, "experiment", "4 Experiments", True),
        (3, "experiment", "A Visualisations", True),
    ]


def test_plot_labels_do_not_start_experiments_and_columns_keep_complete_figures(tmp_path: Path) -> None:
    pdf = tmp_path / "columns.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((70, 100), "Result")
        page.draw_rect(fitz.Rect(70, 120, 260, 220))
        page.insert_text((70, 245), "Figure 1: Overview.")
        page.draw_rect(fitz.Rect(320, 120, 520, 280))
        page.insert_text((320, 305), "Figure 2: Method details.")
        doc.save(pdf)
    figures = extract_report_figures(pdf, tmp_path / "out")
    assert [f.role for f in figures] == ["method", "method"]
    assert all(f.image_available for f in figures)


@pytest.mark.parametrize(('heading', 'fontsize', 'expected'), [
    ('4 Experiments on ImageNet', 14, 'experiment'),
    ('4 Results and Analysis', 14, 'experiment'),
    ('Experiments on ImageNet', 14, 'experiment'),
    ('Experiments on ImageNet', 10, 'method'),
])
def test_descriptive_experiment_headings_require_structure(tmp_path, heading, fontsize, expected):
    pdf = tmp_path / 'descriptive-heading.pdf'
    with fitz.open() as document:
        page = document.new_page()
        page.insert_text((70, 80), heading, fontsize=fontsize)
        page.draw_rect(fitz.Rect(70, 120, 400, 260))
        page.insert_text((70, 285), 'Figure 9: Benchmark results and comparison.', fontsize=10)
        document.save(pdf)
    assert [figure.role for figure in extract_report_figures(pdf, tmp_path / 'out')] == [expected]


def test_pdf_experiment_boundary_follows_columns_before_vertical_position(tmp_path: Path) -> None:
    pdf = tmp_path / "column-transition.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((70, 400), "4 Experiments")
        page.draw_rect(fitz.Rect(320, 80, 520, 210))
        page.insert_text((320, 235), "Figure 5: Experiment results.")
        doc.save(pdf)
    figures = extract_report_figures(pdf, tmp_path / "out")
    assert [(f.role, f.image_available) for f in figures] == [("experiment", True)]


def test_pdf_title_and_plot_label_are_not_lettered_appendix_headings(tmp_path: Path) -> None:
    pdf = tmp_path / "title-label.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((70, 65), "A Unified Framework for Editing", fontsize=18)
        page.insert_text((70, 100), "3 Experiments", fontsize=14)
        page.draw_rect(fitz.Rect(70, 130, 400, 270))
        page.insert_text((90, 180), "A Strong Baseline")
        page.insert_text((70, 295), "Figure 5: Results on benchmark A.")
        doc.save(pdf)
    assert [f.role for f in extract_report_figures(pdf, tmp_path / "out")] == ["experiment"]


def _text_pdf(path):
    with fitz.open() as document:
        page = document.new_page()
        page.insert_text((40, 60), 'A readable method with input, intermediate states and output. ' * 2, fontsize=8)
        document.save(path)


def _install_docling_adapter(monkeypatch, convert):
    """Replace the optional third-party converter, not the parser under test."""
    import sys

    pipeline_options = []

    class Converter:
        def __init__(self, **options):
            pipeline_options.append(options['format_options']['pdf']['pipeline_options'])

        def convert(self, path, **options):
            return convert(path, **options)

    monkeypatch.setitem(sys.modules, 'docling.datamodel.base_models', SimpleNamespace(
        InputFormat=SimpleNamespace(PDF='pdf')))
    monkeypatch.setitem(sys.modules, 'docling.datamodel.pipeline_options', SimpleNamespace(
        PdfPipelineOptions=SimpleNamespace))
    monkeypatch.setitem(sys.modules, 'docling.document_converter', SimpleNamespace(
        DocumentConverter=Converter, PdfFormatOption=lambda **kwargs: kwargs))
    monkeypatch.setitem(sys.modules, 'docling_core.types.doc', SimpleNamespace(PictureItem=type('PictureItem', (), {})))
    return pipeline_options


def test_text_pdf_uses_selected_fast_parser_without_starting_docling(tmp_path, monkeypatch):
    calls = []

    def convert(path, **options):
        calls.append(path)
        return SimpleNamespace(document=SimpleNamespace(
            export_to_markdown=lambda: 'Unnecessary heavy conversion', iterate_items=lambda: []))

    _install_docling_adapter(monkeypatch, convert)
    pdf = tmp_path / 'text.pdf'
    _text_pdf(pdf)
    parsed = PDFParser(PDFConfig(parser='pymupdf', use_docling_if_available=True)).parse(pdf, tmp_path / 'out')
    assert parsed.parser == 'pymupdf'
    assert 'A readable method' in parsed.text
    assert parsed.total_pages == len(parsed.page_texts) == 1
    assert calls == []


def test_mixed_scanned_pdf_can_use_docling_but_blank_pages_do_not_trigger_it(tmp_path, monkeypatch):
    calls = []

    def convert(path, **options):
        calls.append(path)
        return SimpleNamespace(document=SimpleNamespace(
            export_to_markdown=lambda: 'Recognized scanned method and its text page.', iterate_items=lambda: []))

    options = _install_docling_adapter(monkeypatch, convert)
    scan = fitz.open()
    page = scan.new_page()
    page.insert_text((40, 60), 'Scanned method content')
    image = page.get_pixmap().tobytes('png')
    scan.close()
    pdf = tmp_path / 'mixed.pdf'
    with fitz.open() as document:
        first = document.new_page()
        first.insert_text((40, 60), 'A readable method explains the entire sequence of operations.' * 2, fontsize=8)
        first.insert_text((40, 80), 'Table 3: Editing results.\nModel A    1656.5010.20')
        page = document.new_page()
        page.insert_image(page.rect, stream=image)
        page.insert_text((40, 780), '2')
        document.save(pdf)
    parsed = PDFParser(PDFConfig()).parse(pdf, tmp_path / 'mixed-out')
    assert parsed.parser == 'docling'
    assert 'Recognized scanned method' in parsed.text
    assert parsed.total_pages == len(parsed.page_texts) == 2
    assert calls == [pdf]
    assert options[0].do_ocr is True

    calls.clear()
    blank = tmp_path / 'blank.pdf'
    with fitz.open() as document:
        document.new_page()
        document.save(blank)
    parsed = PDFParser(PDFConfig()).parse(blank, tmp_path / 'blank-out')
    assert parsed.parser == 'pymupdf'
    assert calls == []


def test_tightly_packed_table_keeps_structured_parser_fallback(tmp_path, monkeypatch):
    calls = []

    def convert(path, **options):
        calls.append(path)
        return SimpleNamespace(document=SimpleNamespace(
            export_to_markdown=lambda: '| Method | rMSE | MSE |\n|---|---|---|\n| Model A | 1656.50 | 10.20 |',
            iterate_items=lambda: []))

    options = _install_docling_adapter(monkeypatch, convert)
    pdf = tmp_path / 'packed-table.pdf'
    with fitz.open() as document:
        page = document.new_page()
        page.insert_text((40, 60), 'Table 3: Editing results.')
        page.insert_text((40, 90), 'Model A    1656.5010.20')
        document.save(pdf)
    parsed = PDFParser(PDFConfig()).parse(pdf, tmp_path / 'out')
    assert calls == [pdf]
    assert parsed.parser == 'docling'
    assert '| 1656.50 | 10.20 |' in parsed.text
    assert options[0].do_ocr is False


def test_empty_structured_result_keeps_readable_pdf_text(tmp_path, monkeypatch):
    _install_docling_adapter(monkeypatch, lambda *a, **k: SimpleNamespace(document=SimpleNamespace(
        export_to_markdown=lambda: '', iterate_items=lambda: [])))
    pdf = tmp_path / 'text.pdf'
    _text_pdf(pdf)
    parsed = PDFParser(PDFConfig(parser='docling', use_docling_if_available=False)).parse(pdf, tmp_path / 'out')
    assert parsed.parser == 'pymupdf'
    assert 'A readable method' in parsed.text


def test_image_only_pdf_without_ocr_is_not_reported_as_readable_text(tmp_path):
    image = tmp_path / 'scan.png'
    _render_test_image(image, 400, 600)
    pdf = tmp_path / 'scan.pdf'
    with fitz.open() as document:
        page = document.new_page()
        page.insert_image(page.rect, filename=str(image))
        document.save(pdf)
    parsed = PDFParser(PDFConfig(use_docling_if_available=False)).parse(pdf, tmp_path / 'out')
    assert not parsed.text.strip()
    assert parsed.page_texts == ['']
    assert parsed.total_pages == 1


def test_unknown_parser_is_rejected_instead_of_silently_using_another(tmp_path):
    pdf = tmp_path / 'text.pdf'
    _text_pdf(pdf)
    with pytest.raises(ValueError, match='解析器'):
        PDFParser(PDFConfig(parser='unknown')).parse(pdf, tmp_path / 'out')


def test_cancellation_during_docling_propagates_without_text_fallback(tmp_path, monkeypatch):
    from paperloom.runtime.jobs.task_runtime import TaskCancelled

    def cancel(*args, **kwargs):
        raise TaskCancelled()

    _install_docling_adapter(monkeypatch, cancel)
    pdf = tmp_path / 'text.pdf'
    _text_pdf(pdf)
    with pytest.raises(TaskCancelled):
        PDFParser(PDFConfig(parser='docling')).parse(pdf, tmp_path / 'out')


def test_cancellation_stops_a_blocked_docling_process(tmp_path, monkeypatch):
    import subprocess
    from threading import Event

    from paperloom.runtime.jobs.task_runtime import TaskCancelled, TaskHooks, bind_task_hooks

    pdf = tmp_path / 'text.pdf'
    _text_pdf(pdf)
    started = tmp_path / 'child-started'
    processes = []
    popen = subprocess.Popen
    child_code = 'import pathlib, sys, time; pathlib.Path(sys.argv[1]).touch(); time.sleep(5)'

    def block_converter(command, **options):
        process = popen([command[0], '-c', child_code, str(started)], **options)
        processes.append(process)
        return process

    def block_in_process(*args, **kwargs):
        assert Event().wait(0.1), 'Docling conversion blocked the calling thread'

    _install_docling_adapter(monkeypatch, block_in_process)
    monkeypatch.setattr(subprocess, 'Popen', block_converter)
    hooks = TaskHooks(progress=lambda *args: None, warning=lambda *args: None, is_cancelled=started.exists)
    with bind_task_hooks(hooks), pytest.raises(TaskCancelled):
        PDFParser(PDFConfig(parser='docling')).parse(pdf, tmp_path / 'out')
    assert len(processes) == 1
    assert processes[0].returncode not in (None, 0)
    assert not (tmp_path / 'out' / 'docling-error.txt').exists()


def test_docling_failure_keeps_text_and_reports_its_limitations(tmp_path, monkeypatch):
    from paperloom.runtime.jobs.task_runtime import TaskHooks, bind_task_hooks

    def fail(*args, **kwargs):
        raise RuntimeError('Offline converter failure')

    _install_docling_adapter(monkeypatch, fail)
    monkeypatch.setattr(PDFParser, '_parse_docling_isolated', PDFParser._parse_docling)
    pdf = tmp_path / 'text.pdf'
    _text_pdf(pdf)
    warnings = []
    hooks = TaskHooks(progress=lambda *a: None, warning=lambda *args: warnings.append(args), is_cancelled=lambda: False)
    with bind_task_hooks(hooks):
        parsed = PDFParser(PDFConfig(parser='docling')).parse(pdf, tmp_path / 'out')
    assert parsed.parser == 'pymupdf' and 'A readable method' in parsed.text
    assert warnings and 'Docling' in warnings[0][1]
    assert 'Offline converter failure' in (tmp_path / 'out/docling-error.txt').read_text(encoding='utf-8')


@pytest.mark.parametrize('split_wrapped_line', [False, True])
def test_split_caption_prefix_keeps_all_panels_and_full_caption(tmp_path, split_wrapped_line):
    pdf = tmp_path / 'split-caption.pdf'
    with fitz.open() as document:
        page = document.new_page(width=612, height=792)
        for x in (70, 210, 350):
            page.draw_rect(fitz.Rect(x, 80, x + 110, 270), fill=(0.8, 0.8, 0.8))
        # An inline icon/font change can split a full-width caption into blocks.
        page.insert_text((70, 295), 'Figure 2: Our', fontsize=10)
        page.insert_text((70, 350), 'Body text must not become part of the figure caption.', fontsize=10)
        page.insert_text((143, 295), 'method compares all three tasks against the baselines.', fontsize=10)
        if split_wrapped_line:
            page.insert_text((70, 370), 'Another body paragraph outside the caption.', fontsize=10)
        page.insert_text((70, 307), 'The overview includes ball drop, connect-the-dots and maze navigation across all models.', fontsize=10)
        document.save(pdf)

    figure, = extract_report_figures(pdf, tmp_path / 'out')

    assert figure.caption == (
        'Figure 2: Our method compares all three tasks against the baselines. '
        'The overview includes ball drop, connect-the-dots and maze navigation across all models.'
    )
    assert figure.image_available
    image = fitz.Pixmap(str(figure.path))
    assert image.width > 880
    assert image.pixel(850, 50) == (204, 204, 204)  # Rightmost panel is retained.
    assert image.height > 400


def test_experiment_float_uses_its_discussion_across_pages(tmp_path):
    pdf = tmp_path / 'floated.pdf'
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((70, 80), '4 Experiments', fontsize=14)
        page.insert_text((70, 120), '4.2 Comparison at Fixed Rounds', fontsize=13)
        page.insert_text((70, 150), 'Figure 6 shows all four methods after five rounds.')
        page = doc.new_page()
        page.insert_text((70, 80), '4.3 Experimental Setup', fontsize=14)
        page.draw_rect(fitz.Rect(70, 150, 400, 280))
        page.insert_text((70, 300), 'Figure 6: Every round of every method.')
        doc.save(pdf)
    figure, = extract_report_figures(pdf, tmp_path / 'out')
    assert figure.page == 2 and figure.role == 'experiment'
    assert figure.section == '4.2 Comparison at Fixed Rounds'


def test_text_only_docling_parse_renders_no_pictures(tmp_path, monkeypatch):
    def convert(path, **options):
        def no_items():
            raise AssertionError('a text-only parse must not walk pictures')
        return SimpleNamespace(document=SimpleNamespace(
            export_to_markdown=lambda: 'Structured method text from the converter.', iterate_items=no_items))

    pipeline_options = _install_docling_adapter(monkeypatch, convert)
    monkeypatch.setattr(PDFParser, '_parse_docling_isolated', PDFParser._parse_docling)
    pdf = tmp_path / 'text.pdf'
    _text_pdf(pdf)
    parsed = PDFParser(PDFConfig(parser='docling')).parse(pdf, tmp_path / 'out', figures=False)
    assert parsed.parser == 'docling' and parsed.figures == []
    assert pipeline_options[-1].generate_picture_images is False
    assert not list((tmp_path / 'out').rglob('*.png'))
