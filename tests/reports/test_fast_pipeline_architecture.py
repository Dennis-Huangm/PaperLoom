"""Seam-level tests for ADR 0016: ModelGateway, SourceMaterial, DAG pipeline, and compact FactDossier."""
from __future__ import annotations

import ast
import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
from openai import OpenAI
import pytest

from paperloom.config import AppConfig, LLMConfig
from paperloom.papers.models import FigureCandidate, Paper, ParsedPaper, VerifiedMetadata
from paperloom.reports.report import ReportGenerator
from paperloom.reports.report_publication import finalize_report_structure
from paperloom.reports.report_builder import PaperReportBuilder
from paperloom.reports.report_checkpoint import (
    CachedModelGateway,
    REWRITE_STAGE,
    ReportCheckpoint,
    bind_report_checkpoint,
)
from paperloom.reports.report_citations import attach_citations
from paperloom.reports.report_figures import FigureCue, read_figure
from paperloom.reports.synthesis import DOSSIER_MARKER, ReportSynthesis, accept_rewritten_draft
from paperloom.runtime.model_access.llm import (
    LLMClient,
    ModelEndpoint,
    ModelRequest,
    ModelResponse,
    ReportOutputError,
    VISION_MAX_TOKENS,
)
from paperloom.runtime.model_access.model_presets import ModelPresets
from paperloom.runtime.model_access.settings import build_config_update
from paperloom.sources.source_spans import SourceMaterial


def _sse_reply(text: str, *, finish: str = "stop", completion_tokens: int = 42,
               reasoning_tokens: int | None = None) -> httpx.Response:
    chunks = [
        {"id": "c1", "created": 0, "model": "test", "object": "chat.completion.chunk",
         "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]},
        {"id": "c1", "created": 0, "model": "test", "object": "chat.completion.chunk",
         "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
         "usage": {"prompt_tokens": 100, "completion_tokens": completion_tokens, "total_tokens": 100 + completion_tokens}},
    ]
    if reasoning_tokens is not None:
        chunks[-1]["usage"]["completion_tokens_details"] = {"reasoning_tokens": reasoning_tokens}
    body = b"".join(f"data: {json.dumps(item)}\n\n".encode("utf-8") for item in chunks) + b"data: [DONE]\n\n"
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)


def _valid_prose(paper_title: str = "Fast Paper", *, table_slot: str = "", fig_group: str = "") -> str:
    extra = "\n\n".join(x for x in (table_slot, fig_group) if x)
    return f"""# {paper_title}

| 字段 | 内容 |
|---|---|
| 中文标题 | 快速论文 |

## 一句话总结

本文把单篇论文报告耗时压到 3 分钟以内。

## 为什么值得阅读

- 消除了重复原文输入与看图阻塞。

## 研究问题与背景

传统流水线将 12 页论文强拆成 5 个重叠分片并写三遍正文。

## 核心方法

采用单遍直读紧凑事实档案与非阻塞后台看图 DAG。

## 主要贡献

- 单遍直读与行内短锚点。

## 实验设置

在 130 篇真实论文缓存上评测。

## 关键结果

单篇延迟由 20 分钟降至 3 分钟内。

{extra}

## 与已有工作的区别

不再把实验图放进正文分片屏障。

## 局限性

### 作者明确陈述

1. 超长 60 页论文仍需切为 2–3 个大块。

### 基于报告材料的分析者推断

1. 推断：极度复杂的多级表头仍需人工核对。

## 可复现性

代码与离线测试全部开放。

## 论文速记卡

- **核心问题**：如何大幅降低论文精读报告延迟。
"""


def test_llm_and_source_spans_have_no_upward_import_from_reports() -> None:
    for rel_path in (
        "src/paperloom/runtime/model_access/llm.py",
        "src/paperloom/sources/source_spans.py",
    ):
        tree = ast.parse(Path(rel_path).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and "reports" in node.module:
                raise AssertionError(f"Upward import from reports found in {rel_path}: {node.module}")
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert "reports" not in alias.name, f"Upward import in {rel_path}: {alias.name}"


def test_review_stream_records_first_event_and_first_content_without_logging_text(monkeypatch):
    from paperloom.runtime.model_access import llm as gateway

    now = [100.0]
    monkeypatch.setattr(gateway, 'time', SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setenv('LLM_API_KEY', 'test-key')
    monkeypatch.setenv('LLM_BASE_URL', 'https://offline.test/v1')

    class Stream:
        response = SimpleNamespace(headers={'content-type': 'text/event-stream'})

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def __iter__(self):
            for instant, text, reason in [(101.25, None, None), (105.5, 'private ', None),
                                          (106.0, 'response', 'stop')]:
                now[0] = instant
                choice = SimpleNamespace(index=0, delta=SimpleNamespace(content=text), finish_reason=reason)
                yield SimpleNamespace(choices=[choice])

    offline = Mock(base_url='https://offline.test/v1')
    offline.with_options.return_value.chat.completions.create.return_value = Stream()
    monkeypatch.setattr(gateway, 'OpenAI', lambda **kwargs: offline)
    client = LLMClient(LLMConfig())
    events = []
    try:
        response = client.complete(ModelRequest(role='review', system='sys', user='draft'), on_attempt=events.append)
    finally:
        client.close()
    assert response.text == 'private response'
    assert events[-1]['first_event_seconds'] == 1.25
    assert events[-1]['first_content_seconds'] == 5.5
    assert events[-1]['elapsed_seconds'] == 6.0
    assert 'private' not in str(events) and 'draft' not in str(events)


def test_model_gateway_streams_applies_role_policies_and_memoizes_unsupported_params(monkeypatch) -> None:
    seen_payloads: list[dict] = []
    clients: list[OpenAI] = []

    def transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen_payloads.append(body)
        if "stream_options" in body:
            return httpx.Response(
                400,
                json={"error": {"param": "stream_options", "code": "unsupported_parameter", "message": "Unsupported stream_options"}},
            )
        if "reasoning_effort" in body:
            return httpx.Response(
                400,
                json={"error": {"param": "reasoning_effort", "code": "unsupported_parameter", "message": "Unsupported reasoning_effort"}},
            )
        return _sse_reply("ok", completion_tokens=123, reasoning_tokens=78)

    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_BASE_URL", "https://offline.test/v1")
    monkeypatch.setattr(
        "paperloom.runtime.model_access.llm.OpenAI",
        lambda **kwargs: clients.append(
            OpenAI(**kwargs, http_client=httpx.Client(transport=httpx.MockTransport(transport)))
        )
        or clients[-1],
    )
    try:
        llm = LLMClient(LLMConfig(report_output_limit=32768))
        events: list[dict] = []
        r1 = llm.complete(ModelRequest(role="extraction", system="sys", user="u1", stage="chunk-1"), on_attempt=events.append)
        assert r1.text == "ok" and r1.streamed is True and r1.completion_tokens == 123
        finished = [e for e in events if e["event"] == "finished"][-1]
        assert finished["prompt_tokens"] == 100 and finished["reasoning_tokens"] == 78
        assert "first_event_seconds" not in finished and "first_content_seconds" not in finished
        # First request probed stream_options -> stripped, then reasoning_effort -> stripped, then succeeded with stream=True!
        assert [bool(p.get("stream")) for p in seen_payloads] == [True, True, True]
        assert "stream_options" in seen_payloads[0] and "stream_options" not in seen_payloads[1]
        assert seen_payloads[1].get("reasoning_effort") == "low"
        assert "reasoning_effort" not in seen_payloads[2]

        # Second call on same endpoint remembers both unsupported params and succeeds in 1 shot!
        seen_payloads.clear()
        r2 = llm.complete(ModelRequest(role="extraction", system="sys", user="u2", stage="chunk-2"))
        assert r2.text == "ok" and len(seen_payloads) == 1
        assert seen_payloads[0].get("stream") is True
        assert "stream_options" not in seen_payloads[0]
        assert "reasoning_effort" not in seen_payloads[0]
        assert seen_payloads[0].get("max_tokens") == 32768

        # Writing role does not force reasoning_effort="low".
        seen_payloads.clear()
        llm.complete(ModelRequest(role="writing", system="sys", user="u3", temperature=0.35, stage=REWRITE_STAGE))
        assert seen_payloads[0].get("temperature") == 0.35
        assert seen_payloads[0].get("max_tokens") == 32768
    finally:
        for c in clients:
            c.close()


def test_vision_role_routes_to_figure_model_preset_and_caps_max_tokens(monkeypatch, tmp_path: Path) -> None:
    calls: list[tuple[str, dict]] = []
    clients: list[OpenAI] = []
    finish = "stop"

    def make_client(**kwargs):
        base = str(kwargs.get("base_url", ""))

        def transport(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            calls.append((base, body))
            return _sse_reply("- **一句话看懂**：结构图。", finish=finish, completion_tokens=88)

        c = OpenAI(**kwargs, http_client=httpx.Client(transport=httpx.MockTransport(transport)))
        clients.append(c)
        return c

    monkeypatch.setenv("LLM_API_KEY", "main-key")
    monkeypatch.setenv("LLM_BASE_URL", "https://main.test/v1")
    monkeypatch.setattr("paperloom.runtime.model_access.llm.OpenAI", make_client)

    img = tmp_path / "fig1.png"
    img.write_bytes(b"fake-png-bytes")
    vision_ep = ModelEndpoint(model="gemini-vision", api_key="vis-key", base_url="https://vision.test/v1")
    try:
        llm = LLMClient(LLMConfig(model="deepseek-main", report_output_limit=65536), vision_endpoint=vision_ep)
        assert llm.endpoint_identity("vision") != llm.endpoint_identity("extraction")

        events: list[dict] = []
        resp = llm.complete(
            ModelRequest(role="vision", system="sys", user="describe", image_path=img, stage="figure-0"),
            on_attempt=events.append,
        )
        assert resp.completion_tokens == 88
        assert calls[0][0].startswith("https://vision.test/v1")
        assert calls[0][1]["model"] == "gemini-vision"
        assert calls[0][1]["reasoning_effort"] == "low"
        assert calls[0][1]["max_tokens"] == VISION_MAX_TOKENS
        assert calls[0][1]["stream"] is True
        finished = [e for e in events if e["event"] == "finished"][-1]
        assert finished["completion_tokens"] == 88 and finished["role"] == "vision"
        assert finished["prompt_tokens"] == 100 and "reasoning_tokens" not in finished
        finish = "length"
        with pytest.raises(ReportOutputError, match="达到输出上限"):
            llm.complete(ModelRequest(role="vision", system="sys", user="describe", image_path=img))
    finally:
        for c in clients:
            c.close()


def test_model_presets_resolve_endpoint_and_clear_figure_preset_on_delete(monkeypatch, tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text("llm:\n  model: main-model\n", encoding="utf-8")
    presets = ModelPresets(config_path)
    preset_id = presets.save("VisionFast", ("gemini-4-hydrogen", "vis-secret", "https://vis.example/v1"), 32768)
    # Emulate loaded .env variables
    key_env, url_env = presets._env_names(preset_id)
    monkeypatch.setenv(key_env, "vis-secret")
    monkeypatch.setenv(url_env, "https://vis.example/v1")

    ep = presets.resolve_endpoint(preset_id)
    assert ep is not None
    assert ep.model == "gemini-4-hydrogen" and ep.base_url == "https://vis.example/v1" and ep.report_output_limit == 32768

    # Point llm.figure_model_preset_id to preset_id, then delete preset -> automatically cleared.
    from paperloom.runtime.model_access.settings import save_config_settings
    save_config_settings(config_path, {"llm": {"figure_model_preset_id": preset_id}})
    presets.delete(preset_id)
    assert presets.resolve_endpoint(preset_id) is None
    assert "figure_model_preset_id: ''" in config_path.read_text(encoding="utf-8") or 'figure_model_preset_id: ""' in config_path.read_text(encoding="utf-8")


def test_source_material_single_pass_eliminates_duplication_and_binds_exact_citations() -> None:
    page1 = (
        "1. Introduction\n"
        "Recursive self-improvement of recommender systems suffers from severe evaluation latency because every proposed code edit requires a full retraining run.\n\n"
        "2. Method\n"
        "RecRSI evaluates K candidate edits using a short trial of 4000 training steps on probe users with full-ranking NDCG@10 before investing full retraining."
    )
    page2 = (
        "3. Experiments\n"
        "Table 1: Overall comparison across three datasets and two backbones.\n"
        "Method | NDCG@10\n"
        "SASRec | 0.0412\n"
        "RecRSI | 0.0835\n\n"
        "In all six settings RecRSI outperforms the strongest baseline by up to 102 percent on test users."
    )
    raw_text = f"[第 1 页]\n{page1}\n\n[第 2 页]\n{page2}"
    parsed = ParsedPaper(text=raw_text, page_texts=[page1, page2], parser="pymupdf", total_pages=2)

    material = SourceMaterial.build(parsed, max_shard_chars=100_000)
    assert len(material.shards) == 1
    # Prompt text carries the paper ONCE (tiny overhead from [P1-S1] tags, nowhere near 2.9x).
    assert len(material.shards[0].prompt_text) < len(raw_text) * 1.15
    assert "[P1-S1]" in material.shards[0].prompt_text
    assert "[P2-S1]" in material.shards[0].prompt_text

    # Deterministic expansion to canonical Q1 IDs (including single-bracket & grouped forms) binds natively!
    draft = (
        "短试跑仅需 4000 步 [[证据ID:P1-S1]]，测试集最高提升 102% [P2-S1]，"
        "单括号 [证据ID:P1-S1] 与分组 [[证据ID:P1-S1], [证据ID:P2-S1]] 同样生效。"
    )
    expanded = material.resolve_citations(draft)
    assert "[[证据ID:Q1-" in expanded
    assert "P1-S1" not in expanded and "P2-S1" not in expanded

    linked, evidence = attach_citations(expanded, parsed, pdf_available=True, full_report=True)
    assert evidence["status"] == "located"
    assert evidence["validated_citations"] == 2
    assert evidence["rejected_citations"] == 0
    assert "(paper.pdf#page=1)" in linked and "(paper.pdf#page=2)" in linked


def test_two_stage_compact_dossier_skips_table_org_when_unique_and_nonblocking_figures(tmp_path: Path) -> None:
    paper = Paper.from_dict({"arxiv_id": "2610.39352", "title": "Fast Paper", "abstract": "Fast abstract"})
    page1 = "Method section explaining RecRSI short trials on probe users with 4000 training steps and full ranking evaluation."
    parsed = ParsedPaper(text=f"[第 1 页]\n{page1}", page_texts=[page1], parser="pymupdf", total_pages=1)

    m_img = tmp_path / "method.png"
    e_img = tmp_path / "exp.png"
    m_img.write_bytes(b"img-m")
    e_img.write_bytes(b"img-e")
    figures = [
        FigureCandidate(path=m_img, page=1, caption="Figure 1: Overview", role="method"),
        FigureCandidate(path=e_img, page=1, caption="Figure 2: Results", role="experiment", section="Experiments"),
    ]

    writing_done = Event()
    roles_seen: list[str] = []

    class FakeGateway:
        enabled = True

        def endpoint_identity(self, role="general"):
            return f"fake-{role}"

        def complete(self, request: ModelRequest, *, on_attempt=None) -> ModelResponse:
            roles_seen.append(request.role)
            if request.role == "vision":
                # Proves BOTH method and experiment figures do NOT block Stage 1 or Stage 2!
                assert writing_done.wait(3.0), "Stage 2 blocked waiting for background figure!"
                return ModelResponse(text="- **一句话看懂**：后台解读完成。", finish_reason="stop")
            if request.role == "extraction":
                return ModelResponse(
                    text=(
                        "- 核心机制：4000 步短试跑 [[证据ID:P1-S1]]。\n\n"
                        "### Table 1: 主实验结果\n"
                        "| Method | NDCG@10 |\n"
                        "| --- | --- |\n"
                        "| RecRSI | 0.0835 |\n"
                    ),
                    finish_reason="stop",
                )
            if request.role == "writing":
                assert DOSSIER_MARKER in request.user
                writing_done.set()
                return ModelResponse(
                    text=_valid_prose("Fast Paper", table_slot="[[表格:table-1|折叠]]", fig_group=":::实验图组 2\n:::"),
                    finish_reason="stop",
                )
            raise AssertionError(f"Unexpected role: {request.role}")

    gen = ReportGenerator(FakeGateway(), LLMConfig(analysis_workers=4))
    result = gen.compose(paper, VerifiedMetadata(title="Fast Paper"), parsed, figures)

    # Zero table_org call because Table 1 appeared once; total text calls = 2 (extraction + writing)!
    assert "table_org" not in roles_seen
    assert roles_seen.count("extraction") == 1
    assert roles_seen.count("writing") == 1
    assert roles_seen.count("vision") == 2
    assert DOSSIER_MARKER in result.fact_draft
    assert figures[0].explanation == "- **一句话看懂**：后台解读完成。"
    assert figures[1].explanation == "- **一句话看懂**：后台解读完成。"


def test_stage2_q6_propagates_errors_and_falls_back_only_on_invalid_complete_output(tmp_path: Path) -> None:
    paper = Paper.from_dict({"arxiv_id": "2610.39352", "title": "Fast Paper"})
    page1 = "Full text describing the method, experiments, ablations, and limitations across datasets."
    parsed = ParsedPaper(text=f"[第 1 页]\n{page1}", page_texts=[page1], parser="pymupdf", total_pages=1)
    config = AppConfig(output_dir=str(tmp_path / "run"), llm=LLMConfig(analysis_workers=2))
    checkpoint = ReportCheckpoint(config.output_dir, config, paper)

    # 1. Network/truncation error on Stage 2 propagates while preserving Stage 1 checkpoint!
    class FailingStage2Gateway:
        enabled = True
        calls = 0

        def endpoint_identity(self, role="general"):
            return f"fake-{role}"

        def complete(self, request: ModelRequest, *, on_attempt=None) -> ModelResponse:
            self.calls += 1
            if request.role == "extraction":
                return ModelResponse(text="- 核心事实：完整方法与实验结果 [[证据ID:P1-S1]]。", finish_reason="stop")
            raise ReportOutputError("精读改写达到输出上限")

    with bind_report_checkpoint(checkpoint), pytest.raises(ReportOutputError, match="输出上限"):
        ReportGenerator(FailingStage2Gateway(), config.llm).compose(
            paper, VerifiedMetadata(title="Fast Paper"), parsed, []
        )
    assert (checkpoint.root / "chunk-1.json").is_file()
    assert not (checkpoint.root / f"{REWRITE_STAGE}.json").exists()

    # 2. Complete-but-invalid Stage 2 output falls back to FactDossier with warning and does NOT cache invalid rewrite.
    class InvalidStage2Gateway:
        enabled = True

        def endpoint_identity(self, role="general"):
            return f"fake-{role}"

        def complete(self, request: ModelRequest, *, on_attempt=None) -> ModelResponse:
            if request.role == "extraction":
                return ModelResponse(text="- 核心事实：完整方法与实验结果。", finish_reason="stop")
            return ModelResponse(text="# Fast Paper\n\n## 一句话总结\n丢失核心章节。", finish_reason="stop")

    with bind_report_checkpoint(checkpoint):
        res = ReportGenerator(InvalidStage2Gateway(), config.llm).compose(
            paper, VerifiedMetadata(title="Fast Paper"), parsed, []
        )
    assert DOSSIER_MARKER in res.fact_draft
    assert "## 核心方法" in res.text
    assert "已核验" not in res.text
    assert not (checkpoint.root / f"{REWRITE_STAGE}.json").exists()
    # Fallback still preserves method figures during finalize_report_structure.
    method_img = tmp_path / "method-fallback.png"
    method_img.write_bytes(b"png-bytes")
    method_fig = FigureCandidate(
        path=method_img,
        page=1,
        caption="Figure 1: Overview",
        role="method",
        explanation="- **一句话看懂**：兜底时保留方法图。",
    )
    finalized = finalize_report_structure(res.text, [method_fig])
    assert "兜底时保留方法图" in finalized


def test_changing_figure_model_preset_invalidates_only_vision_checkpoints(tmp_path: Path) -> None:
    paper = Paper.from_dict({"arxiv_id": "2610.39352", "title": "Fast Paper"})
    img = tmp_path / "fig.png"
    img.write_bytes(b"img-bytes")
    fig = FigureCandidate(path=img, page=1, caption="Figure 1: Architecture", role="method")
    config = AppConfig(output_dir=str(tmp_path / "run"))
    checkpoint = ReportCheckpoint(config.output_dir, config, paper)

    calls: list[tuple[str, str]] = []

    class RoutedFakeGateway:
        enabled = True

        def __init__(self, vision_id: str) -> None:
            self.vision_id = vision_id

        def endpoint_identity(self, role="general"):
            return self.vision_id if role == "vision" else "main-ep"

        def complete(self, request: ModelRequest, *, on_attempt=None) -> ModelResponse:
            calls.append((request.role, self.endpoint_identity(request.role)))
            if request.role == "vision":
                return ModelResponse(text=f"- **一句话看懂**：来自 {self.vision_id}。", finish_reason="stop")
            return ModelResponse(text="核心事实提取。", finish_reason="stop")

    gw1 = CachedModelGateway(RoutedFakeGateway("vis-a"), checkpoint)
    checkpoint.configure_model(config.llm, gw1)
    gw1.complete(ModelRequest(role="extraction", system="s", user="u", stage="chunk-1", cache_key="chunk-1"))
    read_figure(0, paper, fig, None, gw1)
    assert calls == [("extraction", "main-ep"), ("vision", "vis-a")]

    # Switch figure_model_preset_id -> vision endpoint identity changes, main extraction stays cached!
    calls.clear()
    fig.explanation = ""
    config.llm.figure_model_preset_id = "preset-b"
    gw2 = CachedModelGateway(RoutedFakeGateway("vis-b"), checkpoint)
    checkpoint.configure_model(config.llm, gw2)
    r_ext = gw2.complete(ModelRequest(role="extraction", system="s", user="u", stage="chunk-1", cache_key="chunk-1"))
    read_figure(0, paper, fig, None, gw2)
    assert r_ext.from_cache is True
    assert calls == [("vision", "vis-b")]
    assert "vis-b" in fig.explanation


@pytest.mark.parametrize("text_finish", ["stop", "length"])
def test_truncated_figure_reading_is_rejected_live_and_on_resume(tmp_path: Path, text_finish: str) -> None:
    paper = Paper.from_dict({"arxiv_id": "2610.39352", "title": "Fast Paper"})
    image = tmp_path / "figure.png"
    image.write_bytes(b"image")
    figure = FigureCandidate(path=image, page=1, caption="Figure 1: Results", role="experiment")
    config = AppConfig(output_dir=str(tmp_path / "run"))
    checkpoint = ReportCheckpoint(config.output_dir, config, paper)
    inner = Mock()
    inner.endpoint_identity.return_value = "same-endpoint"
    gateway = CachedModelGateway(inner, checkpoint)
    inner.complete.return_value = ModelResponse("视觉解读", "stop")
    read_figure(0, paper, figure, None, gateway)

    # Simulate a checkpoint produced by the older visual acceptance rule.
    cached = checkpoint.root / "figure-0.json"
    record = json.loads(cached.read_text(encoding="utf-8"))
    record["finish_reason"] = "length"
    cached.write_text(json.dumps(record), encoding="utf-8")
    inner.complete.reset_mock()
    inner.complete.side_effect = [ModelResponse("截断的解读", "length"), ModelResponse("文字解读", text_finish)]
    figure.explanation = ""
    read_figure(0, paper, figure, None, gateway)
    assert [call.args[0].role for call in inner.complete.call_args_list] == ["vision", "extraction"]
    assert figure.explanation == ("文字解读" if text_finish == "stop" else "")
    assert figure.caption == "Figure 1: Results"
    assert json.loads(cached.read_text(encoding="utf-8")) == record
    assert (checkpoint.root / "figure-0-text.json").exists() == (text_finish == "stop")


def test_parallel_prefetch_overlaps_verifier_pdf_and_html(tmp_path: Path) -> None:
    pdf_started = Event()
    meta_started = Event()
    overlap = []

    pdf_src = tmp_path / "src.pdf"
    pdf_src.write_bytes(b"%PDF-1.4")

    def verify(paper):
        meta_started.set()
        overlap.append(pdf_started.wait(1.5))
        return VerifiedMetadata(title=paper.title)

    def parse(pdf_path, paper_dir):
        pdf_started.set()
        overlap.append(meta_started.wait(1.5))
        return ParsedPaper(text="Full paper text", page_texts=["Full paper text"], figures=[])

    def fetch_html(vid, stage_dir):
        return []

    clients = SimpleNamespace(
        verifier=SimpleNamespace(verify=verify),
        arxiv=SimpleNamespace(download_pdf=Mock()),
        parser=SimpleNamespace(parse=parse),
        arxiv_html=SimpleNamespace(fetch=fetch_html),
        llm=SimpleNamespace(enabled=False),
        reporter=ReportGenerator(SimpleNamespace(enabled=False), LLMConfig()),
    )
    config = AppConfig(output_dir=str(tmp_path / "run"))
    builder = PaperReportBuilder(config, tmp_path, clients=clients)
    paper = Paper.from_dict({"arxiv_id": "2610.39352", "title": "Parallel Paper", "version": 1})
    artifact = builder.process_paper(paper, tmp_path / "run" / "2026-12-09", demo=False, local_pdf=pdf_src)
    assert artifact.report_path.is_file()
    assert overlap == [True, True]


def test_settings_form_validates_new_chunk_limit_workers_and_figure_preset() -> None:
    base_form = {
        "discovery_provider": "hybrid",
        "alphaxiv_endpoint": "https://api.alphaxiv.org/mcp/v1",
        "alphaxiv_api_key_env": "ALPHAXIV_API_KEY",
        "timezone": "Asia/Shanghai",
        "output_dir": "run",
        "llm_model": "deepseek-v4.1-flash",
        "llm_api_key_env": "LLM_API_KEY",
        "llm_base_url_env": "LLM_BASE_URL",
        "llm_temperature": "0.1",
        "max_chunk_chars": "150000",
        "analysis_workers": "6",
        "figure_model_preset_id": "preset_vis_1",
        "pdf_parser": "pymupdf",
        "arxiv_categories": "cs.AI",
        "seed_papers": "",
        "max_candidates": "100",
        "prefilter_count": "20",
        "recommendation_count": "5",
        "concept_groups": "",
        "minimum_concept_groups": "0",
        "zotero_mode": "local",
        "zotero_base_url": "http://127.0.0.1:23119/api",
        "zotero_api_key_env": "ZOTERO_LOCAL_API_KEY",
        "zotero_collection_name": "arXiv",
        "zotero_pdf_attachment_mode": "imported_file",
        "obsidian_vault_path": "",
        "obsidian_root_folder": ".",
        "obsidian_home_folder": "Home",
        "obsidian_daily_folder": "Daily",
        "obsidian_papers_folder": "Papers",
        "obsidian_concepts_folder": "Topics",
        "obsidian_weekly_folder": "Reviews/Weekly",
        "obsidian_attachments_folder": "Attachments",
        "obsidian_profiles_folder": "System/Profiles",
        "obsidian_indexes_folder": "System/Indexes",
        "openalex_email": "",
        "openalex_api_key_env": "OPENALEX_API_KEY",
        "semantic_scholar_api_key_env": "SEMANTIC_SCHOLAR_API_KEY",
        "semantic_scholar_min_interval": "1.1",
        "semantic_scholar_max_retries": "3",
        "max_pages": "60",
        "figure_dpi": "160",
        "smtp_host": "",
        "smtp_port": "465",
        "email_address_env": "QQ_EMAIL",
        "smtp_password_env": "SMTP_PASSWORD",
        "category_weight": "1",
        "keyword_weight": "3",
        "negative_weight": "4",
        "recency_weight": "1",
        "llm_min_score": "6.5",
        "lookback_days": "2",
        "min_score": "0.5",
        "alphaxiv_difficulty": "5",
        "alphaxiv_max_candidates": "15",
        "alphaxiv_minimum_concept_groups": "1",
        "jobs_max_parallel": "4",
        "weekly_days": "7",
        "weekly_max_papers": "50",
        "weekly_weekday": "6",
        "version_max_tracked": "50",
        "version_tracking_max_tracked": "50",
        "citations_max_references": "15",
        "citations_max_citations": "15",
        "citations_max_similar": "15",
        "citations_min_interval": "1.1",
        "citations_max_retries": "3",
    }
    updated = build_config_update(base_form)
    assert updated["llm"]["max_chunk_chars"] == 150000
    assert "shard_mode" not in updated["llm"]
    assert build_config_update({**base_form, "shard_mode": "chapter"})["llm"]["shard_mode"] == "chapter"
    assert build_config_update({**base_form, "shard_mode": "economy"})["llm"]["shard_mode"] == "economy"
    with pytest.raises(ValueError, match="分片|经济模式"):
        build_config_update({**base_form, "shard_mode": "invalid"})
    assert updated["llm"]["analysis_workers"] == 6
    assert updated["llm"]["figure_model_preset_id"] == "preset_vis_1"

    with pytest.raises(ValueError):
        build_config_update({**base_form, "analysis_workers": "32"})
    with pytest.raises(ValueError):
        build_config_update({**base_form, "figure_model_preset_id": "../bad"})


def test_table_org_strips_optional_gateway_hints_and_vision_respects_small_output_limit(monkeypatch, tmp_path: Path) -> None:
    seen: list[dict] = []
    clients: list[OpenAI] = []

    def transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        if "reasoning_effort" in body:
            return httpx.Response(
                400,
                json={"error": {"param": "reasoning_effort", "code": "unsupported_parameter", "message": "Unsupported reasoning_effort"}},
            )
        if "stream_options" in body:
            return httpx.Response(
                400,
                json={"error": {"param": "stream_options", "code": "unsupported_parameter", "message": "Unsupported stream_options"}},
            )
        return _sse_reply('{"tables": []}')

    monkeypatch.setenv("LLM_API_KEY", "k")
    monkeypatch.setenv("LLM_BASE_URL", "https://offline.test/v1")
    monkeypatch.setattr(
        "paperloom.runtime.model_access.llm.OpenAI",
        lambda **kwargs: clients.append(
            OpenAI(**kwargs, http_client=httpx.Client(transport=httpx.MockTransport(transport)))
        )
        or clients[-1],
    )
    img = tmp_path / "f.png"
    img.write_bytes(b"png")
    try:
        llm = LLMClient(LLMConfig(report_output_limit=2048))
        # table_org with retry_on_error=False must still strip gateway-injected optional hints!
        resp = llm.complete(
            ModelRequest(role="table_org", system="s", user="u", json_mode=True, retry_on_error=False, stage="table-organization-v2")
        )
        assert resp.text == '{"tables": []}'
        assert len(seen) == 3

        # Explicit request.max_tokens=VISION_MAX_TOKENS must still obey endpoint report_output_limit < 4096.
        seen.clear()
        llm.complete(
            ModelRequest(role="vision", system="s", user="u", image_path=img, max_tokens=VISION_MAX_TOKENS, stage="figure-0")
        )
        assert seen[0]["max_tokens"] == 2048
    finally:
        for c in clients:
            c.close()


def test_changing_figure_preset_invalidates_stale_text_fallback_cache(tmp_path: Path) -> None:
    paper = Paper.from_dict({"arxiv_id": "2610.39352", "title": "Fast Paper"})
    img = tmp_path / "fig.png"
    img.write_bytes(b"img-bytes")
    fig = FigureCandidate(path=img, page=1, caption="Figure 1: Overview", role="method")
    config = AppConfig(output_dir=str(tmp_path / "run"))
    checkpoint = ReportCheckpoint(config.output_dir, config, paper)

    class FallbackThenVisionGateway:
        enabled = True

        def __init__(self, vision_id: str, fail_vision: bool) -> None:
            self.vision_id = vision_id
            self.fail_vision = fail_vision
            self.calls: list[str] = []

        def endpoint_identity(self, role="general"):
            return self.vision_id if role == "vision" else "main-ep"

        def complete(self, request: ModelRequest, *, on_attempt=None) -> ModelResponse:
            self.calls.append(request.role)
            if request.role == "vision":
                if self.fail_vision:
                    raise RuntimeError("vision unsupported on old endpoint")
                return ModelResponse(text="- **一句话看懂**：新视觉预设看图成功。", finish_reason="stop")
            return ModelResponse(text="- **一句话看懂**：旧文本兜底解读。", finish_reason="stop")

    gw1_inner = FallbackThenVisionGateway("vis-old", fail_vision=True)
    gw1 = CachedModelGateway(gw1_inner, checkpoint)
    read_figure(0, paper, fig, None, gw1)
    assert fig.explanation_basis == "text" and gw1_inner.calls == ["vision", "extraction"]

    # Same endpoint -> hits text-fallback cache without re-invoking vision.
    fig.explanation = ""
    gw1_inner.calls.clear()
    read_figure(0, paper, fig, None, gw1)
    assert fig.explanation_basis == "text" and gw1_inner.calls == []

    # Switching figure_model_preset_id invalidates text-fallback cache so the new vision preset runs!
    fig.explanation = ""
    gw2_inner = FallbackThenVisionGateway("vis-new", fail_vision=False)
    gw2 = CachedModelGateway(gw2_inner, checkpoint)
    read_figure(0, paper, fig, None, gw2)
    assert fig.explanation_basis == "visual" and gw2_inner.calls == ["vision"]
    assert "新视觉预设" in fig.explanation


def test_dossier_h2_headings_separate_tables_from_results_and_limitations() -> None:
    from paperloom.reports.tables import ReportTables

    dossier_note = (
        "## 实验设置与原始表格\n\n"
        "### Table 1: 主实验结果\n\n"
        "| Method | Score |\n| --- | --- |\n| Ours | 91.2 |\n\n"
        "表注：得分越高越好。\n\n"
        "## 关键结果与审稿疑点信号\n\n"
        "- CleanRL 强基线仅提升 0.6%，跨种子方差较大。\n\n"
        "## 作者明确陈述的局限性与可复现性\n\n"
        "- L0 50K 步可能过早淘汰慢热策略。\n"
    )
    catalogue = ReportTables.from_notes([dossier_note], [{"number": 1, "page": 1, "title": "主实验结果"}])
    assert len(catalogue.tables) == 1
    rendered_table = catalogue.render("[[表格:table-1]]")
    assert "CleanRL" not in rendered_table
    assert "过早淘汰慢热策略" not in rendered_table
    stripped = "\n".join(catalogue.synthesis_notes([dossier_note]))
    assert "CleanRL 强基线仅提升 0.6%" in stripped
    assert "L0 50K 步可能过早淘汰慢热策略" in stripped


def test_html_prefetch_oserror_falls_back_to_pdf_figures_and_example_config_matches_defaults(tmp_path: Path) -> None:
    import yaml

    example_cfg = yaml.safe_load(Path("config.example.yaml").read_text(encoding="utf-8"))
    assert example_cfg["llm"]["max_chunk_chars"] == 100000
    assert example_cfg["llm"]["shard_mode"] == LLMConfig().shard_mode == "economy"
    assert example_cfg["llm"]["analysis_workers"] == 4
    assert example_cfg["llm"]["figure_model_preset_id"] == ""

    pdf_src = tmp_path / "src.pdf"
    pdf_src.write_bytes(b"%PDF-1.4")
    pdf_fig_path = tmp_path / "pdf-fig.png"
    pdf_fig_path.write_bytes(b"pdf-fig-bytes")
    pdf_fig = FigureCandidate(path=pdf_fig_path, page=1, caption="Figure 1: Overview", kind="page_figure", role="method")

    clients = SimpleNamespace(
        verifier=SimpleNamespace(verify=lambda paper: VerifiedMetadata(title=paper.title)),
        arxiv=SimpleNamespace(download_pdf=Mock()),
        parser=SimpleNamespace(parse=lambda p, d: ParsedPaper("Full text", ["Full text"], figures=[pdf_fig])),
        arxiv_html=SimpleNamespace(fetch=Mock(side_effect=TimeoutError("html timed out"))),
        llm=SimpleNamespace(enabled=False),
        reporter=ReportGenerator(SimpleNamespace(enabled=False), LLMConfig()),
    )
    builder = PaperReportBuilder(AppConfig(output_dir=str(tmp_path / "run")), tmp_path, clients=clients)
    paper = Paper.from_dict({"arxiv_id": "2610.39352", "title": "Timeout Safe Paper", "version": 1})
    artifact = builder.process_paper(paper, tmp_path / "run" / "2026-12-09", demo=False, local_pdf=pdf_src)
    assert artifact.report_path.is_file()
