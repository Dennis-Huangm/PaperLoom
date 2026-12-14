"""Single-paper local report build & publication orchestration.

Separated from DailyPipeline so version sync, CLI, and web routes can build
individual 本地报告 artifacts without constructing a daily digest pipeline or
mutating configuration.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from datetime import datetime
from pathlib import Path
import shutil
import uuid
from zoneinfo import ZoneInfo

from ..config import AppConfig, runtime_workers
from ..integrations.obsidian import ObsidianExporter
from ..papers.models import FigureCandidate, Paper, ReportArtifact, VerifiedMetadata
from ..papers.paper_data import PaperResolver, local_paper_item
from ..runtime.jobs.task_runtime import (
    supports_task_checkpoints,
    task_checkpoint,
    task_checkpoint_data,
    task_progress,
    task_progress_span,
    task_warning,
)
from ..runtime.model_access.llm import ReportOutputError
from ..runtime.research_clients import ResearchClients
from ..utils import atomic_write_text, slugify, write_json
from .report_figures import merge_report_figures
from .report_checkpoint import (
    CheckpointWriteError,
    ReportCheckpoint,
    bind_report_checkpoint,
    current_report_checkpoint,
)
from .report_publication import GeneratedReport, ReportPublisher, figure_record, save_report_files
from .reviewed_material import apply_figure_review, apply_publication_review, reviewed_material


class PaperReportBuilder:
    """Build, assemble, and publish one single-paper 本地报告 artifact."""

    def __init__(
        self,
        config: AppConfig,
        project_root: Path,
        *,
        clients: ResearchClients | None = None,
        output_root: Path | None = None,
    ) -> None:
        self.config = config
        self.project_root = project_root
        if output_root is not None:
            self.output_root = output_root
        else:
            output = Path(config.output_dir)
            self.output_root = output if output.is_absolute() else project_root / output
        self._owns_clients = clients is None
        self.clients = clients if clients is not None else ResearchClients(config, project_root=project_root)

    def close(self) -> None:
        if self._owns_clients:
            self.clients.close()

    def __enter__(self) -> PaperReportBuilder:
        return self

    def __exit__(self, *args) -> None:
        self.close()

    def _paper_snapshot(self, arxiv_id: str) -> Paper | None:
        """Find a locally saved paper before requiring another arXiv API call."""
        profile_id = getattr(self.config, "profile_id", "")
        item = local_paper_item(self.output_root, profile_id, arxiv_id, latest=True)
        return Paper.from_dict(item["paper"]) if item else None

    def build_arxiv_id(
        self,
        arxiv_id: str,
        *,
        snapshot: Paper | None = None,
        local_pdf: Path | None = None,
        resume: dict | None = None,
        auto_sync_obsidian: bool | None = None,
    ) -> Path:
        task_progress(f"正在获取 arXiv:{arxiv_id} 的论文信息…", 5)
        now = datetime.now(ZoneInfo(self.config.timezone))
        run_dir = self.output_root / now.date().isoformat()
        run_dir.mkdir(parents=True, exist_ok=True)
        historical = snapshot is not None
        paper = snapshot or self._paper_snapshot(arxiv_id)
        paper = PaperResolver(
            getattr(self.config, "discovery", None),
            self.clients.arxiv,
            self.clients.alphaxiv,
            self.output_root,
        ).resolve(arxiv_id, paper, intent="snapshot" if historical else "latest")
        task_checkpoint_data("paper", paper.to_dict())
        task_progress("论文信息已获取，准备下载和解析全文…", 14)
        paper.lexical_score = 0
        checkpoint = (
            ReportCheckpoint(self.output_root, self.config, paper, resume)
            if supports_task_checkpoints()
            else None
        )
        with bind_report_checkpoint(checkpoint):
            artifact = self.process_paper(
                paper,
                run_dir,
                demo=False,
                local_pdf=local_pdf,
                auto_sync_obsidian=auto_sync_obsidian,
            )
        return artifact.report_path

    def process_paper(
        self,
        paper: Paper,
        run_dir: Path,
        demo: bool,
        *,
        local_pdf: Path | None = None,
        auto_sync_obsidian: bool | None = None,
    ) -> ReportArtifact:
        revision = f"v{paper.version}" if paper.version else ""
        profile = getattr(self.config, "profile_id", "") or "default"
        # Every attempt is a separate artifact: a failed regeneration must not
        # replace a previously usable report or its figures/PDF.
        paper_dir = (
            run_dir
            / "reports"
            / f"{paper.arxiv_id.replace('/', '-')}-{revision or 'unknown'}-{profile}-{slugify(paper.title, 42)}-{uuid.uuid4().hex[:10]}"
        )
        paper_dir.mkdir(parents=True, exist_ok=True)
        metadata = VerifiedMetadata(title=paper.title, authors=paper.authors, sources=[paper.metadata_label])
        parsed = None
        main_figure = None
        method_figures: list[FigureCandidate] = []
        report_figures: list[FigureCandidate] = []
        checkpoint = current_report_checkpoint()
        errors: list[str] = [paper.resolution_note] if paper.resolution_note else []
        reviews = reviewed_material(self.output_root, paper) if not demo else {}
        publication = None
        if not demo:
            task_progress("正在核验元数据、解析 PDF 与提取论文图示…", 22)
            pdf_path = paper_dir / "paper.pdf"
            html_stage = paper_dir / "_html_stage"
            # Restore reusable checkpoints synchronously before launching network/parse tasks.
            parsed = checkpoint.restore_parsed(paper_dir, local_pdf) if checkpoint else None
            selected_figures = checkpoint.restore_selection(paper_dir) if (checkpoint and parsed is not None) else None

            def _verify_meta() -> VerifiedMetadata:
                return self.clients.verifier.verify(paper)

            def _download_and_parse():
                if local_pdf:
                    shutil.copy2(local_pdf, pdf_path)
                else:
                    self.clients.arxiv.download_pdf(paper, pdf_path)
                return self.clients.parser.parse(pdf_path, paper_dir)

            def _fetch_html() -> list[FigureCandidate]:
                html_stage.mkdir(parents=True, exist_ok=True)
                return self.clients.arxiv_html.fetch(f"{paper.arxiv_id}{revision}", html_stage)

            try:
                with ThreadPoolExecutor(max_workers=runtime_workers(3),
                                        thread_name_prefix="report-prefetch") as prefetch_pool:
                    meta_future = prefetch_pool.submit(copy_context().run, _verify_meta)
                    parse_future = (
                        prefetch_pool.submit(copy_context().run, _download_and_parse)
                        if parsed is None
                        else None
                    )
                    html_future = (
                        prefetch_pool.submit(copy_context().run, _fetch_html)
                        if selected_figures is None
                        else None
                    )

                    try:
                        metadata = meta_future.result()
                    except Exception as exc:
                        errors.append(f"元数据核验失败：{exc}")
                        task_warning(
                            "出版元数据核验",
                            f"核验失败，已使用 arXiv 元数据：{type(exc).__name__}: {exc}",
                        )
                    if apply_publication_review(metadata, reviews.get("publication")):
                        publication = reviews["publication"]

                    try:
                        if parse_future is not None:
                            parsed = parse_future.result()
                            if checkpoint and parsed.text.strip():
                                checkpoint.save_parsed(parsed, pdf_path)
                        else:
                            task_progress("已复用校验通过的 PDF 正文与图片解析结果…", 40)
                        if not parsed or not parsed.text.strip():
                            raise ValueError("PDF 未提取到有效正文，将生成摘要级报告")
                        pdf_figures = [figure for figure in parsed.figures if figure.kind == "page_figure"]
                        if selected_figures is None:
                            try:
                                html_figures = html_future.result() if html_future is not None else []
                            except CheckpointWriteError:
                                raise
                            except Exception as exc:
                                task_warning(
                                    "arXiv HTML",
                                    f"HTML 图片提取失败，已仅使用 PDF 图片：{type(exc).__name__}: {exc}",
                                )
                                html_figures = []
                            selected_figures = merge_report_figures(pdf_figures, html_figures)
                            if checkpoint and html_figures:
                                checkpoint.save_selection(selected_figures)
                        for index, figure in enumerate(selected_figures, start=1):
                            if figure.role == "method" and (not figure.image_available or len(method_figures) >= 8):
                                continue
                            suffix = figure.path.suffix or ".png"
                            prefix = "experiment" if figure.role == "experiment" else "method"
                            figure_copy = paper_dir / f"{prefix}-figure-{index:02d}{suffix}"
                            if figure.image_available and figure_copy.resolve() != figure.path.resolve():
                                shutil.copy2(figure.path, figure_copy)
                            figure.path = figure_copy
                            if figure.role == "experiment":
                                apply_figure_review(figure, reviews.get("figures", {}))
                            report_figures.append(figure)
                            if figure.role == "method":
                                method_figures.append(figure)
                        main_figure = method_figures[0] if method_figures else None
                    except (CheckpointWriteError, OSError):
                        raise
                    except Exception as exc:
                        errors.append(f"PDF下载或解析失败：{exc}")
                        task_warning(
                            "PDF 下载与解析",
                            f"全文处理失败，将生成摘要级报告：{type(exc).__name__}: {exc}",
                        )
            finally:
                if html_stage.exists():
                    shutil.rmtree(html_stage, ignore_errors=True)
        task_progress("正在调用模型阅读全文并撰写报告…", 65)
        report_quality = "full" if parsed and parsed.text.strip() and self.clients.llm.enabled else "abstract"
        try:
            reporter = self.clients.reporter
            compose = getattr(reporter, "compose", None) or reporter.generate
            generated = compose(paper, metadata, parsed, report_figures)
        except CheckpointWriteError:
            raise
        except Exception as exc:
            if isinstance(exc, OSError) and not isinstance(exc, (TimeoutError, ConnectionError)):
                raise
            report_quality = "abstract"
            errors.append(f"LLM 深度报告失败，已生成摘要级回退报告：{type(exc).__name__}: {exc}")
            task_warning(
                "LLM 深度报告",
                f"{exc} 已生成摘要级回退报告。"
                if isinstance(exc, ReportOutputError)
                else f"模型调用失败，已生成摘要级回退报告。请检查 LLM Base URL、模型名和服务状态（{type(exc).__name__}: {exc}）。",
            )
            generated = self.clients.reporter._extractive_report(paper, metadata, report_figures)
        if isinstance(generated, str):
            generated = GeneratedReport(generated)
        if generated.tables is not None:
            write_json(paper_dir / "tables.json", generated.tables.to_dict())
            atomic_write_text(paper_dir / "report-draft.md", generated.draft)
        if generated.fact_draft:
            atomic_write_text(paper_dir / "report-fact-draft.md", generated.fact_draft)
        report = generated.text
        if errors:
            report += "\n\n## 运行警告\n\n" + "\n".join(f"- {error}" for error in errors)
        publisher = ReportPublisher(paper, metadata, report_figures, generated.tables)
        report, evidence = publisher.assemble(report, parsed, paper_dir, report_quality)
        write_json(paper_dir / "evidence.json", evidence)
        task_progress("报告内容已生成，正在保存和渲染…", 88)
        report_path = paper_dir / "report.md"
        write_json(paper_dir / "method-figures.json", [figure_record(f) for f in method_figures])
        write_json(
            paper_dir / "experiment-figures.json",
            [figure_record(f) for f in report_figures if f.role == "experiment"],
        )
        payload = {
            "profile_id": profile,
            "profile_name": self.config.profile_name,
            "paper": paper.to_dict(),
            "verified": metadata.to_dict(),
            "parser": parsed.parser if parsed else None,
            **({"publication_review": publication} if publication else {}),
            "report_quality": report_quality,
            "report_delivery": ("abstract" if report_quality == "abstract" else
                                "fact_draft" if generated.used_fallback else "readable"),
            "errors": errors,
            "evidence": {k: v for k, v in evidence.items() if k != "citations"},
            "generated_at": datetime.now(ZoneInfo(self.config.timezone)).isoformat(),
            "model": self.config.llm.model if self.clients.llm.enabled else "",
            "parsed_pages": len(parsed.page_texts) if parsed else 0,
            "parsed_characters": len(parsed.text.strip()) if parsed else 0,
        }
        rid = report_path.with_suffix(".html").relative_to(self.output_root).as_posix()
        save_report_files(paper_dir, report, paper, payload, rid, catalog_root=self.output_root)
        if checkpoint:
            if generated.used_fallback:
                checkpoint.publish(resumable=False, fact_draft=True)
            else:
                checkpoint.publish(resumable=report_quality != "full")
        should_sync_obsidian = (
            self.config.obsidian.auto_sync if auto_sync_obsidian is None else auto_sync_obsidian
        )
        if self.config.obsidian.enabled and should_sync_obsidian and self.config.obsidian.sync_reports:
            task_checkpoint_data("report_saved", {"path": str(report_path)})
            task_progress("本地阅读报告已保存", 90)
            try:
                task_progress("正在准备 Obsidian 笔记…", 92)
                with task_progress_span(92, 99):
                    ObsidianExporter(self.config, self.project_root, clients=self.clients).sync_report(
                        paper.to_dict(), metadata.to_dict(), report_path
                    )
            except Exception as exc:
                task_warning(
                    "Obsidian 同步",
                    f"阅读报告同步失败：{type(exc).__name__}: {exc}",
                )
                (paper_dir / "obsidian-sync-error.txt").write_text(
                    f"Obsidian 阅读报告同步失败：{type(exc).__name__}: {exc}",
                    encoding="utf-8",
                )
            else:
                if checkpoint:
                    checkpoint.publish(obsidian_synced=True)
        task_checkpoint()
        return ReportArtifact(paper, report_path, main_figure, metadata, report)
