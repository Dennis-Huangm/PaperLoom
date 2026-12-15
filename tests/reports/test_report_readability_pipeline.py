from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from paperloom.config import AppConfig, LLMConfig
from paperloom.papers.models import FigureCandidate, Paper, ParsedPaper, VerifiedMetadata
from paperloom.reports.report_citations import strip_tokens
from paperloom.reports.report import (
    CHUNK_SYSTEM,
    REPORT_SECTION_ORDER,
    ReportGenerator,
)
from paperloom.reports.report_builder import PaperReportBuilder
from paperloom.reports.report_checkpoint import (
    REWRITE_STAGE,
    ReportCheckpoint,
    bind_report_checkpoint,
    report_text_stage,
)
from paperloom.reports.report_publication import GeneratedReport
from paperloom.reports.tables import ReportTables
from paperloom.runtime.jobs.task_runtime import TaskHooks, bind_task_hooks
from paperloom.reports.report_figures import build_figure_prompt
from paperloom.runtime.model_access.llm import AnswerTruncated, ModelRequest
from paperloom.utils import read_json
from tests.model_fakes import ScriptedGateway, offline_client


def _sample_paper() -> Paper:
    return Paper.from_dict(
        {
            "arxiv_id": "2610.09218",
            "title": "RLDiscover: LLM-driven co-evolution of RL algorithms",
            "version": 1,
            "abstract": "Self-evolving RL algorithms via PCE and PPE.",
            "metadata_status": "complete",
            "authors": [{"name": "Haoran Li"}],
        }
    )


def _sample_fact_draft() -> str:
    return """# RLDiscover: LLM-driven co-evolution of RL algorithms

| 字段 | 内容 |
| --- | --- |
| 中文标题 | RLDiscover：大语言模型驱动的强化学习算法协同演化 |

## 一句话总结

本文提出 RLDiscover，通过 PCE 与 PPE 在 26 个任务上提升 RL 性能 [[证据ID:S1-a]]。

## 为什么值得阅读

- 解决耦合搜索与昂贵评估问题 [[证据ID:S1-a]]。

## 研究问题与背景

组件耦合且随机种子方差大 [[证据ID:S1-b]]。

## 核心方法

### 方法总览

系统通过五组件分解、PCE 与 PPE 协同搜索 [[证据ID:S1-c]]。

### 关键模块与流程

采用 UCB1 选择单组件变异并在 Phase 2 联合演化 [[证据ID:S1-d]]。

### 流程走读

从标准 SAC 出发筛选出自适应 Huber 损失与渐进式 Q 混合 [[证据ID:S1-e]]。

## 实验设置

覆盖 DMControl、Gymnasium、Meta-World 和 MetaDrive 共 26 项任务。

## 关键结果

在 26 个任务上全部超过自有基线；在 CleanRL 强基线上仅提升 0.6%。

[[表格:table-1|折叠]]

:::实验图组 2
:::

## 与已有工作的区别

区别于 FunSearch 等数学程序演化方法。

## 局限性

### 作者明确陈述

1. L0 50K 步可能过早淘汰慢热策略。

### 基于报告材料的分析者推断

1. 推断：部分观测编码承担了特定任务特征工程。

## 可复现性

代码与具体 LLM 模型将在录用后公开。
"""


def _sample_rewritten_draft() -> str:
    return _sample_fact_draft().replace(
        "本文提出 RLDiscover，通过 PCE 与 PPE 在 26 个任务上提升 RL 性能 [[证据ID:S1-a]]。",
        "传统做法是人写算法、让智能体学策略；RLDiscover 把“改算法本身”也交给了大语言模型，并用三级漏斗把评估成本压到约 1/15 [[证据ID:S1-a]]。",
    ) + "\n## 论文速记卡\n\n- **核心问题**：如何低成本自动发现更好的 RL 算法。\n"


def test_compose_runs_two_stages_and_uses_higher_temperature_for_rewrite() -> None:
    calls: list[dict] = []
    rewritten_draft = _sample_rewritten_draft()

    def chat(system: str, user: str, json_mode: bool = False, *, retry_on_error: bool = True, temperature: float | None = None) -> str:
        calls.append({"system": system, "user": user, "temperature": temperature})
        if len(calls) == 1:
            return "- 核心机制：发现自适应 Huber、渐进式 Q 混合与 Symlog；强基线仅增 0.6%。"
        return rewritten_draft

    llm = ScriptedGateway.from_chat(chat)
    generator = ReportGenerator(llm, LLMConfig(temperature=0.1))
    parsed = ParsedPaper("RLDiscover full paper text about PCE and PPE.", ["RLDiscover full paper text about PCE and PPE."])
    result = generator.compose(_sample_paper(), VerifiedMetadata(title=_sample_paper().title), parsed, [])

    assert isinstance(result, GeneratedReport)
    # ADR 0016: 1 single-pass compact FactDossier extraction + 1 sole prose writing stage (2 calls total).
    assert len(calls) == 2
    assert "发现" in CHUNK_SYSTEM or "机制" in CHUNK_SYSTEM
    assert "基线" in calls[0]["user"] or "疑点" in calls[0]["user"] or "方差" in calls[0]["user"]
    # Stage 2 omits direction-specific recommendation scores and enforces universal reviewer perspective.
    assert "## 推荐信息" not in calls[1]["user"]
    assert "通用研究者与审稿人视角" in calls[1]["user"]
    # Stage 1 runs at default low temperature; Stage 2 runs at elevated readability temperature.
    assert calls[0]["temperature"] is None
    assert calls[1]["temperature"] is not None and calls[1]["temperature"] >= 0.3
    # Stage 2 receives the compact FactDossier (tagged with DOSSIER_MARKER).
    assert "<!-- paperloom-fact-dossier:v1 -->" in calls[1]["user"]
    assert "自适应 Huber" in calls[1]["user"]
    # GeneratedReport preserves both final prose draft and compact fact dossier.
    assert "<!-- paperloom-fact-dossier:v1 -->" in result.fact_draft
    assert result.draft == strip_tokens(rewritten_draft)  # Synthetic IDs were never supplied.
    assert "论文速记卡" in result.text
    assert REPORT_SECTION_ORDER[-1] == "论文速记卡"


def test_stage2_runtime_error_propagates_and_preserves_stage1_checkpoint(tmp_path: Path) -> None:
    def chat(system: str, user: str, **kwargs) -> str:
        if user.startswith("这是论文第"):
            return "- 核心机制：PCE 与 PPE 协同演化。"
        raise RuntimeError("temporary rewrite failure")

    config = AppConfig(output_dir=str(tmp_path / "run"), profile_id="alpha")
    paper = _sample_paper()
    parsed = ParsedPaper("Paper text", ["Paper text"])
    checkpoint = ReportCheckpoint(config.output_dir, config, paper)
    llm = ScriptedGateway.from_chat(chat)
    with bind_report_checkpoint(checkpoint), pytest.raises(RuntimeError, match="temporary rewrite failure"):
        ReportGenerator(llm, config.llm).compose(paper, VerifiedMetadata(title=paper.title), parsed, [])
    assert (checkpoint.root / "chunk-1.json").is_file()
    assert not (checkpoint.root / f"{REWRITE_STAGE}.json").exists()


@pytest.mark.parametrize("bad_rewrite", [
    "empty", "missing_sections", "missing_table_slot", "missing_figure_group", "fenced", "inline_slot", "open_group",
])
def test_rewrite_failure_or_severe_truncation_falls_back_to_fact_draft(tmp_path: Path, bad_rewrite: str) -> None:
    rewritten_valid = _sample_rewritten_draft()
    warnings: list[tuple[str, str]] = []

    def chat(system: str, user: str, **kwargs) -> str:
        if user.startswith("这是论文第"):
            return (
                "- 核心机制：PCE 与 PPE。\n\n"
                "### Table 1: 主结果\n| M | S |\n|---|---|\n| A | 91.2 |\n"
            )
        if bad_rewrite == "empty":
            return "   "
        if bad_rewrite == "fenced":
            return "~~~md\n" + rewritten_valid + "\n~~~"
        if bad_rewrite == "inline_slot":
            return rewritten_valid.replace("[[表格:table-1|折叠]]", "示例 [[表格:table-1|折叠]]")
        if bad_rewrite == "open_group":
            return rewritten_valid.replace(":::实验图组 2\n:::", ":::实验图组 2")
        if bad_rewrite == "missing_table_slot":
            return rewritten_valid.replace("[[表格:table-1|折叠]]", "")
        if bad_rewrite == "missing_figure_group":
            return rewritten_valid.replace(":::实验图组 2\n:::", "")
        return "# Title\n\n## 一句话总结\n只剩一句话，丢失了核心方法与关键结果。"

    config = AppConfig(output_dir=str(tmp_path / "run"), profile_id="alpha")
    paper = _sample_paper()
    parsed = ParsedPaper("Paper text", ["Paper text"])
    exp_fig = FigureCandidate(path=tmp_path / "exp2.png", page=1, caption="Figure 2: Results", role="experiment", section="Experiments")
    checkpoint = ReportCheckpoint(config.output_dir, config, paper)
    llm = ScriptedGateway.from_chat(chat)
    generator = ReportGenerator(llm, config.llm)
    hooks = TaskHooks(lambda *_: None, lambda stage, msg: warnings.append((stage, msg)), lambda: False)
    with bind_task_hooks(hooks), bind_report_checkpoint(checkpoint):
        result = generator.compose(
            paper,
            VerifiedMetadata(title=paper.title),
            parsed,
            [exp_fig],
        )

    assert isinstance(result, GeneratedReport)
    assert "## 核心方法" in result.draft
    assert result.used_fallback and not checkpoint.state["report_ready"]
    assert "紧凑事实底稿与冻结原表兜底展示" in result.draft
    assert "已核验" not in result.draft
    assert "<!-- paperloom-fact-dossier:v1 -->" in result.fact_draft
    assert any("精读改写" in stage for stage, _ in warnings)
    # Rejected rewrites must never be cached as completed checkpoint steps.
    assert not (checkpoint.root / f"{REWRITE_STAGE}.json").exists()


def _compose_with_rewrites(tmp_path: Path, rewrites: list[str]):
    """Compose a report whose writer answers with ``rewrites`` in turn."""
    asked: list[str] = []
    warnings: list[tuple[str, str]] = []

    def chat(system: str, user: str, **kwargs) -> str:
        if user.startswith("这是论文第"):
            return "- 核心机制：PCE 与 PPE。\n\n### Table 1: 主结果\n| M | S |\n|---|---|\n| A | 91.2 |\n"
        if "成文前的最后要求" not in user:
            return "图 2 展示主结果。"  # The figure reading.
        asked.append(user)
        return rewrites[len(asked) - 1]

    config = AppConfig(output_dir=str(tmp_path / "run"), profile_id="alpha")
    paper = _sample_paper()
    exp_fig = FigureCandidate(path=tmp_path / "exp2.png", page=1, caption="Figure 2: Results", role="experiment",
                              section="Experiments")
    hooks = TaskHooks(lambda *_: None, lambda stage, msg: warnings.append((stage, msg)), lambda: False)
    with bind_task_hooks(hooks), bind_report_checkpoint(ReportCheckpoint(config.output_dir, config, paper)):
        result = ReportGenerator(ScriptedGateway.from_chat(chat), config.llm).compose(
            paper, VerifiedMetadata(title=paper.title), ParsedPaper("Paper text", ["Paper text"]), [exp_fig])
    return result, asked, warnings


def test_an_incomplete_rewrite_is_written_once_more(tmp_path: Path) -> None:
    valid = _sample_rewritten_draft()
    result, asked, warnings = _compose_with_rewrites(tmp_path, [valid.replace("[[表格:table-1|折叠]]", ""), valid])
    assert len(asked) == 2 and asked[0] == asked[1]
    assert not result.used_fallback and "[[表格:table-1|折叠]]" in result.draft
    assert not [message for _, message in warnings if "回退到事实底稿" in message]


def test_a_rewrite_incomplete_twice_names_what_it_missed(tmp_path: Path) -> None:
    broken = _sample_rewritten_draft().replace("[[表格:table-1|折叠]]", "").replace(":::实验图组 2\n:::", "")
    result, asked, warnings = _compose_with_rewrites(tmp_path, [broken, broken])
    assert len(asked) == 2 and result.used_fallback
    message = next(message for _, message in warnings if "回退到事实底稿" in message)
    assert "缺少表格位置：table-1" in message and "缺少实验图组：2" in message


def test_rewrite_stage_is_checkpointed_and_resumes_after_rewrite_truncation(tmp_path: Path) -> None:
    assert report_text_stage(REWRITE_STAGE) is True
    config = AppConfig(output_dir=str(tmp_path / "run"), profile_id="alpha")
    config.llm.max_chunk_chars = 10000
    config.llm.analysis_workers = 1
    rewritten_draft = _sample_rewritten_draft()
    paper = _sample_paper()
    parsed = ParsedPaper("Short full text", ["Short full text"])

    checkpoint = ReportCheckpoint(config.output_dir, config, paper)
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"pdf")
    checkpoint.save_parsed(parsed, pdf)

    calls: list[str] = []

    def failing_chat(system: str, user: str, **kwargs) -> str:
        if user.startswith("这是论文第"):
            calls.append("chunk")
            return "- 紧凑事实档案：PCE 与 PPE。"
        calls.append("rewrite")
        raise AnswerTruncated("精读改写达到输出上限，请调整报告输出上限后继续全文分析。")

    llm = ScriptedGateway.from_chat(failing_chat)
    with bind_report_checkpoint(checkpoint), pytest.raises(AnswerTruncated, match="精读改写"):
        ReportGenerator(llm, config.llm).compose(paper, VerifiedMetadata(title=paper.title), parsed, [])

    assert calls == ["chunk", "rewrite"]
    assert checkpoint.state["report_ready"] is False
    assert (checkpoint.root / "chunk-1.json").is_file()
    assert not (checkpoint.root / f"{REWRITE_STAGE}.json").exists()

    # Resume with higher limit: Stage 1 extraction is reused; only Stage 2 prose writing runs.
    calls.clear()
    config.llm.report_output_limit = 65536
    restored = ReportCheckpoint(config.output_dir, config, paper, {"id": checkpoint.root.name})
    restored.restore_parsed(tmp_path / "restored")

    def succeeding_chat(system: str, user: str, **kwargs) -> str:
        calls.append("rewrite")
        return rewritten_draft

    llm2 = ScriptedGateway.from_chat(succeeding_chat)
    with bind_report_checkpoint(restored):
        result = ReportGenerator(llm2, config.llm).compose(paper, VerifiedMetadata(title=paper.title), parsed, [])

    assert calls == ["rewrite"]
    assert restored.state["report_ready"] is True
    assert read_json(restored.root / f"{REWRITE_STAGE}.json")["finish_reason"] == "stop"
    assert result.draft == strip_tokens(rewritten_draft)  # Synthetic IDs were never supplied.
    assert "<!-- paperloom-fact-dossier:v1 -->" in result.fact_draft


@pytest.mark.parametrize("fallback, delivery", [(False, "readable"), (True, "fact_draft")])
def test_paper_report_builder_persists_both_fact_draft_and_rewritten_draft(tmp_path: Path, fallback, delivery) -> None:
    config = AppConfig(output_dir=str(tmp_path / "run"), profile_id="alpha")
    fact_draft = _sample_fact_draft()
    rewritten_draft = _sample_rewritten_draft()
    catalogue = ReportTables(())
    generated = GeneratedReport(rewritten_draft, catalogue, rewritten_draft, fact_draft=fact_draft, used_fallback=fallback)

    clients = SimpleNamespace(
        llm=SimpleNamespace(enabled=True),
        reporter=SimpleNamespace(compose=Mock(return_value=generated)),
        verifier=SimpleNamespace(verify=Mock(return_value=VerifiedMetadata(title=_sample_paper().title))),
        arxiv=SimpleNamespace(download_pdf=lambda p, target: target.write_bytes(b"pdf")),
        parser=SimpleNamespace(parse=lambda *args, **_options: ParsedPaper("Paper text", ["Paper text"])),
        arxiv_html=SimpleNamespace(fetch=lambda *args: []),
    )
    builder = PaperReportBuilder(config, tmp_path, clients=clients)
    artifact = builder.process_paper(_sample_paper(), builder.output_root / "2026-12-09", False)
    folder = artifact.report_path.parent
    payload = read_json(folder / "metadata.json")
    assert payload["report_quality"] == "full" and payload["report_delivery"] == delivery
    assert (folder / "report-fact-draft.md").read_text(encoding="utf-8") == fact_draft
    assert (folder / "report-draft.md").read_text(encoding="utf-8") == rewritten_draft
    assert "## 论文速记卡" in artifact.report_path.read_text(encoding="utf-8")


def test_llm_client_chat_supports_per_call_temperature_and_streams_rewrite_stage() -> None:
    recorded_kwargs: list[dict] = []

    class FakeStream:
        def __init__(self, events):
            self._events = events
            self.response = SimpleNamespace(headers={"content-type": "text/event-stream"}, request=None)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def __iter__(self):
            return iter(self._events)

    def create(**kwargs):
        recorded_kwargs.append(dict(kwargs))
        if kwargs.get("stream"):
            events = [
                SimpleNamespace(
                    usage=None,
                    choices=[SimpleNamespace(index=0, delta=SimpleNamespace(content="部分改写"), finish_reason="length")],
                )
            ]
            return FakeStream(events)
        return SimpleNamespace(
            usage=None,
            choices=[SimpleNamespace(message=SimpleNamespace(content="ok"), finish_reason="stop")],
        )

    client = Mock()
    client.with_options.return_value = client
    client.chat.completions.create.side_effect = create

    llm = offline_client(client, LLMConfig(temperature=0.1, report_output_limit=16384))

    assert llm.chat("sys", "usr", temperature=0.35) == "ok"
    assert recorded_kwargs[0]["temperature"] == 0.35

    with pytest.raises(AnswerTruncated, match="精读改写达到输出上限"):
        llm.complete(ModelRequest(role="writing", system="sys", user="usr", temperature=0.35, stage=REWRITE_STAGE))

    assert recorded_kwargs[1]["stream"] is True
    assert recorded_kwargs[1]["max_tokens"] == 16384
    assert recorded_kwargs[1]["temperature"] == 0.35


def test_figure_reading_prompts_request_structured_short_bullets_for_method_and_experiment() -> None:
    prompts = [
        build_figure_prompt("RLDiscover", "Abstract", "Figure 1: Overview", figure_role="method")[1],
        build_figure_prompt("RLDiscover", "Abstract", "Figure 2: Results", figure_role="experiment", context="Page 8")[1],
    ]

    assert "一句话看懂" in prompts[0] and "核心流程" in prompts[0] and "重点抓住" in prompts[0]
    assert "在比什么" in prompts[1] and "图上能直接看到什么" in prompts[1] and "原文补充与边界" in prompts[1]


def test_large_frozen_tables_auto_fold_while_small_tables_stay_open() -> None:
    tall = (
        "### Table 1: Tall\n\n| Task | Score |\n|---|---|\n"
        + "\n".join(f"| T{i} | {i}.0 |" for i in range(10))
    )
    wide = (
        "### Table 2: Wide\n\n| A | B | C | D | E | F |\n|---|---|---|---|---|---|\n"
        "| 1 | 2 | 3 | 4 | 5 | 6 |\n| 7 | 8 | 9 | 10 | 11 | 12 |"
    )
    huge = (
        "### Table 3: Huge\n\n| Task | Score |\n|---|---|\n"
        + "\n".join(f"| H{i} | {i}.5 |" for i in range(16))
    )
    small = (
        "### Table 4: Small\n\n| Level | Steps | Seeds |\n|---|---|---|\n"
        "| L0 | 50K | 1 |\n| L1 | 200K | 2 |\n| L2 | 1M | 3 |"
    )
    ultra_wide = (
        "### Table 5: UltraWide\n\n| C1 | C2 | C3 | C4 | C5 | C6 | C7 | C8 |\n"
        "|---|---|---|---|---|---|---|---|\n| 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 |"
    )
    catalogue = ReportTables.from_notes(
        [tall, wide, huge, small, ultra_wide],
        [{"number": 1}, {"number": 2}, {"number": 3}, {"number": 4}, {"number": 5}],
    )
    draft = (
        "## 关键结果\n\n"
        "[[表格:table-1]]\n\n"
        "[[表格:table-2]]\n\n"
        "[[表格:table-3|展开]]\n\n"
        "[[表格:table-4|展开]]\n\n"
        "[[表格:table-5|展开]]"
    )
    rendered = catalogue.render(draft)

    def block_for(tid: str) -> str:
        start = rendered.index(f"<!-- paperloom-table:{tid}:start -->")
        end = rendered.index(f"<!-- paperloom-table:{tid}:end -->")
        return rendered[start:end]

    assert "<details" in block_for("table-1")
    assert "<details" in block_for("table-2")
    assert "<details" in block_for("table-3")
    assert "<details" not in block_for("table-4")
    assert "<details" in block_for("table-5")


def test_prose_comparison_mini_table_coexists_with_frozen_table_and_passes_preservation() -> None:
    note = (
        "### Table 1: Main Results\n\n| Task | Baseline | Evolved |\n|---|---|---|\n"
        + "\n".join(f"| Task-{i} | {i * 10} | {i * 20} |" for i in range(1, 13))
    )
    catalogue = ReportTables.from_notes([note], [{"number": 1}])
    draft = """## 关键结果

### 强基线与弱基线反差（摘自 Table 1）

以下核心代表项摘自 Table 1，完整数据见下方折叠原表：

| 起始基线 | 演化前 | 演化后 |
| --- | --- | --- |
| 自有 SAC | 5094 | 9054 |
| CleanRL SAC | 11002 | 11065 |

[[表格:table-1|折叠]]
"""
    rendered = catalogue.render(draft)
    assert "| 自有 SAC | 5094 | 9054 |" in rendered
    assert "| CleanRL SAC | 11002 | 11065 |" in rendered
    assert "<details" in rendered and "| Task-12 | 120 | 240 |" in rendered
    assert catalogue.data_intact(rendered)



def test_rewrite_receives_bounded_locatable_excerpts_without_extra_model_calls():
    from paperloom.sources.source_spans import ID_TOKEN, source_spans

    pages = ['Method: front matter already supplied once.'] + [
        f'Algorithm {i}: we compute a weighted update with coefficient {i}. ' + 'training details ' * 22
        for i in range(45)
    ] + ['Limitations: the encoder fails on rare dialects.',
         'References\nSmith. Ablation of a different model in another paper.',
         'Appendix A\nImplementation details: batch size was 37.']
    parsed = ParsedPaper('\n'.join(pages), pages)
    calls = []

    def chat(system, user, **kwargs):
        calls.append(user)
        return '- 模型训练。' if len(calls) == 1 else _sample_rewritten_draft()

    generator = ReportGenerator(ScriptedGateway.from_chat(chat), LLMConfig())
    result = generator.compose(_sample_paper(), VerifiedMetadata(title='Test'), parsed, [])
    assert len(calls) == 2 and 'rare dialects' not in result.fact_draft
    prompt = calls[1]
    assert prompt.count('front matter already supplied') == 1
    assert 'rare dialects' in prompt and 'batch size was 37' in prompt
    assert 'different model' not in prompt and 'weighted update' in prompt
    spans = source_spans(parsed)
    keys = [key for key in ID_TOKEN.findall(prompt) if key in spans]
    assert keys and len(keys) == len(set(keys))
    assert sum(len(spans[key]['quote']) for key in keys) <= 8000
    assert all(spans[key]['quote'].strip() in prompt for key in keys)


def test_rewrite_prioritizes_uncited_details_over_already_anchored_evidence():
    from paperloom.sources.rewrite_excerpts import rewrite_excerpts
    from paperloom.sources.source_spans import page_text_digest

    pages = ['Algorithm: we compute the encoded representation using the encoder.',
             'Algorithm: we compute the masked residual using a separate decoder.']
    parsed = ParsedPaper('\n'.join(pages), pages)
    key = f'Q1-{page_text_digest(pages)[:24]}-1-0-{len(pages[0])}'
    result = rewrite_excerpts(parsed, f'编码表示 [[证据ID:{key}]]', '', budget=150)
    assert 'masked residual' in result and 'encoded representation' not in result
    assert len(result) <= 150
    assert not rewrite_excerpts(None, '', '')
    assert not rewrite_excerpts(parsed, '', '', budget=40)
