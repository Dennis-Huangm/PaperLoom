"""One saved report attempt: the files in its folder and how a written draft is published into it.

An attempt folder holds report.md/html and metadata.json, the generated drafts and frozen
tables, the figure inventories and the located evidence. This module owns their names and
formats; the builder, revisions and comparisons read and write them through it. The
catalog in report_store finds attempts by their metadata.
"""
from __future__ import annotations

from pathlib import Path

from ..papers.models import Author, FigureCandidate, Paper, ParsedPaper, VerifiedMetadata
from ..utils import atomic_write_text, read_json, write_json
from .report_publication import GeneratedReport, ReportPublisher, save_report_files
from .tables import ReportTables

_REPORT = "report.md"
_METADATA = "metadata.json"
_TABLES = "tables.json"
_DRAFT = "report-draft.md"
_FACT_DRAFT = "report-fact-draft.md"
_EVIDENCE = "evidence.json"


def figure_record(figure):
    row = {"filename": figure.path.name, "page": figure.page, "caption": figure.caption,
           "source": figure.kind, "explanation": figure.explanation,
           "explanation_basis": figure.explanation_basis or "unavailable"}
    if figure.role == "experiment":
        row.update(section=figure.section, image_available=figure.image_available,
                   filename=figure.path.name if figure.image_available else None)
        if figure.review_signature:
            row["review_signature"] = figure.review_signature
    return row


def saved_figures(folder: Path, role: str) -> tuple[list[dict], list[FigureCandidate]]:
    rows = read_json(folder / f"{role}-figures.json", [])
    figures = []
    for row in rows:
        filename = row.get("filename")
        if filename and Path(filename).name != filename:
            raise ValueError("图像清单中的文件名无效")
        path = folder / (filename or "missing.png")
        figures.append(FigureCandidate(path, row["page"], row.get("caption", ""), role=role,
                        section=row.get("section", ""), kind=row.get("source", "embedded"),
                        image_available=bool(filename and path.is_file() and row.get("image_available", True)),
                        explanation=row.get("explanation", ""), explanation_basis=row.get("explanation_basis", ""),
                        review_signature=row.get("review_signature", "")))
    return rows, figures


def with_warnings(prose: str, errors) -> str:
    """Every published report ends with the warnings of the run that produced it."""
    if not errors:
        return prose
    return prose + "\n\n## 运行警告\n\n" + "\n".join(f"- {error}" for error in errors)


def verified_metadata(payload: dict) -> VerifiedMetadata | None:
    """The verified metadata saved with an attempt, if any."""
    data = dict(payload.get("verified") or {})
    if not data:
        return None
    data["authors"] = [Author(**author) for author in data.get("authors", [])]
    return VerifiedMetadata(**data)


class ReportAttempt:
    def __init__(self, folder: Path) -> None:
        self.folder = Path(folder)

    # Saved materials

    @property
    def report_path(self) -> Path:
        return self.folder / _REPORT

    def markdown(self) -> str:
        return self.report_path.read_text(encoding="utf-8")

    def metadata(self) -> dict | None:
        """The published metadata; None until the attempt is complete."""
        path = self.folder / _METADATA
        return read_json(path, {}) if path.is_file() else None

    def tables(self) -> ReportTables | None:
        path = self.folder / _TABLES
        return ReportTables.from_dict(read_json(path, {})) if path.is_file() else None

    def draft(self) -> str | None:
        """The layout draft the writer produced (figure groups and table slots in place)."""
        path = self.folder / _DRAFT
        return path.read_text(encoding="utf-8") if path.is_file() else None

    def fact_draft(self) -> str | None:
        """The fact dossier the writer read; older attempts kept only the draft."""
        path = self.folder / _FACT_DRAFT
        return path.read_text(encoding="utf-8") if path.is_file() else self.draft()

    def figure_rows(self, role: str) -> tuple[list[dict], list[FigureCandidate]]:
        return saved_figures(self.folder, role)

    def figures(self) -> list[FigureCandidate]:
        return self.figure_rows("method")[1] + self.figure_rows("experiment")[1]

    def evidence(self) -> dict:
        """The located evidence; empty when missing or unreadable."""
        try:
            data = read_json(self.folder / _EVIDENCE, {})
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    # Writing

    def save_drafts(self, generated: GeneratedReport) -> None:
        if generated.tables is not None:
            write_json(self.folder / _TABLES, generated.tables.to_dict())
            atomic_write_text(self.folder / _DRAFT, generated.draft)
        if generated.fact_draft:
            atomic_write_text(self.folder / _FACT_DRAFT, generated.fact_draft)

    def save_rewrite(self, fact_draft: str, draft: str) -> None:
        atomic_write_text(self.folder / _FACT_DRAFT, fact_draft)
        atomic_write_text(self.folder / _DRAFT, draft)

    def save_figures(self, role: str, figures: list[FigureCandidate]) -> None:
        self.save_figure_rows(role, [figure_record(figure) for figure in figures])

    def save_figure_rows(self, role: str, rows: list[dict]) -> None:
        write_json(self.folder / f"{role}-figures.json", rows)

    def save_evidence(self, evidence: dict, payload: dict) -> None:
        write_json(self.folder / _EVIDENCE, evidence)
        payload["evidence"] = {key: value for key, value in evidence.items() if key != "citations"}

    def assemble(self, prose: str, *, paper: Paper, verified: VerifiedMetadata | None,
                 figures: list[FigureCandidate], tables: ReportTables | None, parsed: ParsedPaper | None,
                 quality: str | None, errors, payload: dict) -> str:
        """Lay out a written report, place its tables and bind its citations to the PDF.

        Records the located evidence and its summary in ``payload``.
        """
        publisher = ReportPublisher(paper, verified or VerifiedMetadata(), figures, tables)
        report, evidence = publisher.assemble(with_warnings(prose, errors), parsed, self.folder, quality)
        self.save_evidence(evidence, payload)
        return report

    def save(self, report: str, paper: Paper, payload: dict, report_id: str, *,
             catalog_root: Path | None = None, write_markdown: bool = True) -> None:
        """Write report.md/html, then metadata.json, which makes the attempt visible."""
        save_report_files(self.folder, report, paper, payload, report_id,
                          catalog_root=catalog_root, write_markdown=write_markdown)
