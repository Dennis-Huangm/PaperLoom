from pathlib import Path

from paperloom.papers.models import FigureCandidate
from paperloom.reports.report import CORE_METHOD_GUIDANCE, ReportGenerator
from paperloom.reports.report_publication import finalize_report_structure, normalize_report_title


def test_overflow_keeps_evidence_from_each_chapter_and_preserves_full_dossier():
    import pytest
    from paperloom.config import LLMConfig
    from paperloom.papers.models import Paper
    from paperloom.reports.synthesis import ReportSynthesis, DOSSIER_MARKER, FactDossier
    from paperloom.reports.tables import ReportTables
    from paperloom.reports.writing_budget import chapter_digest, writer_allowance
    from paperloom.runtime.model_access.llm import ModelResponse
    from paperloom.sources.shard_planning import estimate_tokens

    notes = tuple("## 方法\n" + (f"- 公式与数据 {n} [[证据ID:Q1-{'b'*24}-{n}-0-300]]\n" * 800)
                  for n in range(1, 5))
    text = DOSSIER_MARKER + "\n## 紧凑事实档案\n" + "\n".join(
        f"### 片段 {n}\n{note}" for n, note in enumerate(notes, 1))
    dossier = FactDossier(notes, ReportTables(()), text)
    config = LLMConfig(context_window_tokens=32_768, report_output_limit=8192)
    requests = []

    class Gateway:
        def complete(self, req):
            requests.append(req)
            text = "\n".join("## " + title + "\n" + "详细内容。" * 10
                             for title in ("研究问题与背景", "核心方法", "实验设置", "关键结果", "局限性"))
            return ModelResponse(text=text + "[[证据ID:R1、R2]][[证据ID:R99]]", finish_reason="stop")

    paper = Paper.from_dict({"arxiv_id": "2610.39352", "title": "Paper", "abstract": ""})
    result = ReportSynthesis(Gateway(), config=config).write_report(dossier, paper, allow_fallback=True)
    request, = requests
    assert estimate_tokens(request.system + request.user) <= writer_allowance(config)
    assert all(f"[[证据ID:R{n}]]" in request.user for n in range(1, 5))
    assert len(request.cache_salt) == 4
    assert result.accepted and "R99" not in result.draft
    assert all(f"[[证据ID:Q1-{'b'*24}-{n}-0-300]]" in result.draft for n in (1, 2))
    assert result.fact_draft == text
    with pytest.raises(ValueError, match="全部章节"):
        chapter_digest(text, 80)
    tiny = ReportSynthesis(Gateway(), config=LLMConfig(context_window_tokens=1024))
    saved = tiny.write_report(dossier, paper)
    assert saved.used_fallback and saved.fact_draft == text and saved.tables is dossier.tables
    with pytest.raises(ValueError, match="旧版底稿"):
        tiny.write_report("旧版报告" * 1000, paper, allow_fallback=False)
    assert len(requests) == 1


def test_digest_reserves_room_for_later_shards_and_protects_structured_blocks():
    from paperloom.reports.writing_budget import chapter_digest

    prefix = "## 紧凑事实档案\n### 片段 1\n"
    long = "数据" * 100 + "[[证据ID:R1]]"
    text = prefix + long + "\n\n甲" + "\n### 片段 2\n" + "乙" * 50
    brief = chapter_digest(text, 370)
    assert "甲" in brief and "乙" in brief and long not in brief
    for block in ["```python\n### 片段 92\n\n- data\n```", "\\[\nx = 2\n\n- y\n\\]"]:
        digest = chapter_digest(prefix + block + "\n\n额外论据", 500)
        assert block in digest and "### 片段 2" not in digest


def test_method_figure_prefers_detailed_reference_over_summary():
    report = "# T\n\n## 一句话总结\n\n模型见图 2。\n\n## 核心方法\n\n用编码器提取特征（见图 2）。"
    figure = FigureCandidate(Path("method-figure-02.png"), 2, "Figure 2: Encoder")
    result = finalize_report_structure(report, [figure])
    assert result.index("用编码器") < result.index("#### Figure 2")


def test_legacy_inline_pdf_link_with_title_is_not_code():
    from paperloom.reports.report_presentation import compact_report

    link = '[7](paper.pdf#page=2 "原文第 2 页")'
    assert compact_report(f"出处 `{link}`") == f"出处 {link}"


def test_streamed_model_plan_before_known_heading_is_not_report_prose():
    from paperloom.reports.synthesis import _without_leading_plan

    for heading in ("# Actual title", "## 研究问题与核心动机"):
        text = heading + "\n\n原始事实。"
        assert _without_leading_plan("我会先核对表格。" + text, heading) == text
        assert _without_leading_plan("保留原文。" + text, heading) == "保留原文。" + text
        quoted = "我会引用此处。[[证据ID:P1-S1]]\n" + text
        assert _without_leading_plan(quoted, heading) == quoted


def test_experiment_figures_stay_with_discussion_and_survive_repeated_finalization() -> None:
    report = """# Paper
## 核心方法
方法。
## 实验设置
评测流程。
[[实验图:figure-4]]
## 关键结果
### 修订预算
#### Figure 5
[[实验图:figure-5]]
9B 前两轮改善明显，4B 改善有限。
再次参见 [[实验图:figure-5]]。
"""
    figures = [
        FigureCandidate(Path("method-figure-01.png"), 2, "Figure 1: Method."),
        FigureCandidate(Path("experiment-figure-04.png"), 5, "Figure 4: Evaluation setup.",
                        role="experiment", explanation="展示评测设置。"),
        FigureCandidate(Path("experiment-figure-05.png"), 6, "Figure 5: Revision results.",
                        role="experiment", explanation="修订预算增加后的趋势。"),
        FigureCandidate(Path("missing.png"), 7, "Figure 6: Ablation results.",
                        role="experiment", image_available=False),
    ]
    once = finalize_report_structure(report, figures)
    final = finalize_report_structure(once, figures)
    assert final == once
    assert final.count("![论文实验图 Figure 5]") == 1
    assert final.count("#### Figure 5") == 1
    assert final.index("## 实验设置") < final.index("experiment-figure-04.png") < final.index("## 关键结果")
    assert final.index("### 修订预算") < final.index("experiment-figure-05.png") < final.index("9B 前两轮")
    assert "原图未能提取" in final and "Figure 6" in final
    assert "[查看原文第 7 页](paper.pdf#page=7)" in final
    assert "missing.png" not in final
    assert "[[实验图:" not in final


def test_experiment_image_follows_its_discussion_when_model_omits_slot() -> None:
    report = "# Paper\n\n## 关键结果\n\n### 修订预算\n\nFigure 5 显示收益趋缓。\n\n### 消融\n\n其他实验。\n"
    figure = FigureCandidate(Path("experiment-figure-05.png"), 6, "Figure 5: Revision budget.", role="experiment")
    final = finalize_report_structure(report, [figure])
    assert final.index("收益趋缓") < final.index("experiment-figure-05.png") < final.index("### 消融")


def test_figure_groups_publish_only_placements_and_the_shared_finding() -> None:
    from paperloom.reports.report_figures import expand_experiment_groups

    figures = [FigureCandidate(Path(f"figure-{n}.png"), n, f"Figure {n}: result.", role="experiment",
                               explanation=f"解读{n}。") for n in (2, 3, 4)]
    draft = """## 关键结果
:::实验图组 2,3
图2又解读了一遍。
共同结论：两项测量共同表明收益仅出现在小数据集上。[[证据ID:S1-example]]
图3又解读了一遍。
:::

:::实验图组 4
共同结论：单图重复说明。
:::

### 独立测量
处理延迟为 30 毫秒。
"""
    expanded = expand_experiment_groups(draft, figures)
    windows = expand_experiment_groups(draft.replace("\n", "\r\n"), figures)
    assert windows.replace("\r\n", "\n") == expanded
    result = finalize_report_structure(expanded, figures)
    for f in figures:
        assert result.count(f.explanation) == result.count(f.path.name) == 1
    assert "又解读" not in result and "单图重复说明" not in result
    assert "收益仅出现在小数据集上。[[证据ID:S1-example]]" in result
    assert "处理延迟为 30 毫秒。" in result and ":::" not in result


def test_publication_layout_fallback_keeps_the_figure_and_its_reading(monkeypatch) -> None:
    from paperloom.papers.models import Paper, VerifiedMetadata
    from paperloom.reports.report_publication import ReportPublisher

    def fail_layout(*args):
        raise ValueError("layout failed")

    figure = FigureCandidate(Path("experiment-figure-01.png"), 3, "Figure 1: Results.",
                             role="experiment", explanation="实线表示训练集。")
    draft = "## 关键结果\n\n[[实验图:figure-1]]"
    monkeypatch.setattr("paperloom.reports.report_publication.finalize_report_structure", fail_layout)
    paper = Paper.from_dict({"arxiv_id": "2501.00001", "title": "Test"})
    report = ReportPublisher(paper, VerifiedMetadata(), [figure], None).prepare(draft)
    assert report.count(figure.explanation) == report.count(figure.path.name) == 1
    assert "[[实验图:" not in report


def test_generation_keeps_text_evidence_when_both_figure_interpretations_fail() -> None:
    from types import SimpleNamespace
    from paperloom.config import LLMConfig
    from paperloom.papers.models import Paper, ParsedPaper, VerifiedMetadata

    def chat(system, prompt):
        if "你是论文图示讲解助手" in system:
            raise RuntimeError("text service unavailable")
        return "# Paper\n\n## 关键结果\n\n[[实验图:figure-5]]\n\n9B 前两轮提升，4B 改善有限。"

    def vision(*args, **kwargs):
        raise RuntimeError("vision unavailable")

    figure = FigureCandidate(Path("figure.png"), 1, "Figure 5: Revision budget results.", role="experiment")
    generator = ReportGenerator(SimpleNamespace(enabled=True, chat=chat, describe_figure=vision), LLMConfig())
    paper = Paper.from_dict({"arxiv_id": "2501.00001", "title": "Paper"})
    report = generator.generate(paper, VerifiedMetadata(), ParsedPaper("Revision results", ["Revision results"]), [figure])
    final = finalize_report_structure(report, [figure])
    assert "9B 前两轮提升，4B 改善有限" in final
    from bs4 import BeautifulSoup
    from paperloom.reports.render import markdown_with_math
    html = BeautifulSoup(markdown_with_math(final)[0], "html.parser")
    details = html.find("details")
    assert details and not details.has_attr("open")
    assert "Revision budget results" in details.get_text()
    details.decompose()
    assert "中文解读暂不可用" in html.get_text() and "Revision budget results" not in html.get_text()
    assert html.find("a", href="paper.pdf#page=1")


def test_normalize_title_replaces_literal_prompt_placeholder() -> None:
    report = "# 原始英文标题\n\n## 一句话总结\n内容"

    normalized = normalize_report_title(report, "Verified Paper Title")

    assert normalized.startswith("# Verified Paper Title\n")
    assert "# 原始英文标题" not in normalized


def test_normalize_title_preserves_model_supplied_title() -> None:
    report = "# Existing Paper Title\n\n## 一句话总结\n内容"

    assert normalize_report_title(report, "Verified Paper Title") == report


def test_finalize_report_moves_figure_into_core_method_and_removes_unwanted_sections() -> None:
    report = """# Paper

## 核心方法

方法正文。

![论文候选主图](main-figure.png)

## 主图说明

该图展示规划、工具调用与视觉反馈之间的信息流。

## 阅读建议

先读方法。

## 核验备注

元数据说明。
"""
    figure = FigureCandidate(Path("main-figure.png"), 2, "Figure 1: Overview", score=9)

    final = finalize_report_structure(report, figure)

    assert "## 主图说明" not in final
    assert "## 阅读建议" not in final
    assert "## 核验备注" not in final
    assert "方法正文。\n\n<!-- method-figures -->" in final
    assert "![论文方法图 Figure 1](main-figure.png)" in final
    assert "该图展示规划、工具调用与视觉反馈之间的信息流。" in final


def test_finalize_report_silently_drops_figure_content_without_reliable_figure() -> None:
    report = """# Paper

## 核心方法

方法正文。

## 主图说明

未可靠提取到论文主图。

## 阅读建议

建议内容。
"""

    final = finalize_report_structure(report, None)

    assert "主图" not in final
    assert "阅读建议" not in final
    assert "方法正文" in final


def test_finalize_method_figure_group_is_idempotent() -> None:
    report = "# Paper\n\n## 核心方法\n\n方法正文。\n"
    figures = [
        FigureCandidate(Path("method-figure-01.png"), 2, "Figure 1: Overview", kind="page_figure"),
        FigureCandidate(Path("method-figure-02.png"), 4, "Figure 2: Pipeline", kind="page_figure"),
    ]

    once = finalize_report_structure(report, figures)
    twice = finalize_report_structure(once, figures)

    assert twice == once
    assert "### 方法图解析" not in twice
    assert twice.count("#### Figure 1") == 1
    assert twice.count("#### Figure 2") == 1
    assert twice.count("![论文方法图") == 2


def test_method_figures_follow_references_and_preserve_complete_blocks() -> None:
    report = """# Paper

## 核心方法

### 输入

输入图像进入编码器（见图 12）。

```mermaid
flowchart LR
    A["图 1"] --> B
```

### 排序

1. 计算分数，参见 Fig. 1。
2. 选择候选。

### 训练

优化损失（Figure 3），公式如下。

\\[
x = y
\\]

## 关键结果

图 12 也用于讨论结果。
"""
    figures = [FigureCandidate(Path(f"method-figure-{n}.png"), 0, f"Figure {n}: Demo",
                               explanation=f"第 {n} 张的说明。") for n in (1, 3, 12)]
    final = finalize_report_structure(report, figures)
    assert final.index("A[") < final.index("#### Figure 12") < final.index("### 排序")
    assert final.index("选择候选") < final.index("#### Figure 1\n") < final.index("### 训练")
    assert final.index("\\]") < final.index("#### Figure 3") < final.index("## 关键结果")
    assert final.count("<!-- method-figures -->") == 3
    assert finalize_report_structure(final, figures) == final


def test_method_figures_match_topics_without_explicit_references() -> None:
    report = """# Paper

## 一句话总结

本文提出一套检索框架。

## 研究问题与背景

已有基准的算力规模太小。

## 核心方法

### 文档检索

从文档库中取出相关段落。

### 重排序

根据查询相关度重排序。
"""
    figures = [FigureCandidate(Path(f"method-figure-{n}.png"), n, f"Figure {n}: {caption}",
                               explanation=explanation) for n, caption, explanation in (
        (1, "Overview of the framework", "整套框架总览。"),
        (2, "Comparison with existing benchmarks", "已有基准的算力规模对比。"),
        (3, "Reranking", "根据查询相关度重排序。"),
        (4, "Retrieval", "文档检索从文档库中取出相关段落。"),
    )]
    final = finalize_report_structure(report, figures)
    assert final.index("检索框架。") < final.index("#### Figure 1") < final.index("## 研究问题")
    assert final.index("太小。") < final.index("#### Figure 2") < final.index("## 核心方法")
    assert final.index("相关段落。") < final.index("#### Figure 4") < final.index("### 重排序")
    assert final.index("相关度重排序。") < final.index("#### Figure 3")


def test_method_figure_preview_does_not_override_a_specific_reference() -> None:
    report = """# Paper

## 核心方法

图 1 展示整体流程，图 2 展示路径拆分。

### 路径拆分

将长路径分为短路径（见图 2）。

[[表格:table-1|展开]]
"""
    figures = [FigureCandidate(Path(f"method-figure-{n}.png"), n, f"Figure {n}: Demo") for n in (1, 2)]
    final = finalize_report_structure(report, figures)
    assert final.index("#### Figure 1") < final.index("### 路径拆分")
    assert final.index("[[表格:table-1|展开]]") < final.index("#### Figure 2")
    assert final.count("![论文方法图") == 2


def test_legacy_gallery_reflows_without_leaking_into_short_summaries() -> None:
    from paperloom.discovery.abstracts import _extract_section
    from paperloom.integrations.obsidian import ObsidianExporter
    from paperloom.reports.report_excerpts import report_excerpt, weekly_excerpt

    report = """# Paper

## 一句话总结

论文提出新方法。

## 核心方法

<!-- method-figures -->

### 方法图解析

旧图块。

<!-- /method-figures -->

先做预处理（图 2）。

再聚合（图 3）。

最后输出。
"""
    figures = [FigureCandidate(Path(f"method-figure-{n}.png"), n, f"Figure {n}: Overview",
                               explanation="详细图解。" * 400) for n in (1, 2, 3)]
    final = finalize_report_structure(report, figures)
    assert "旧图块" not in final
    assert final.count("![论文方法图") == 3
    assert _extract_section(final, "一句话总结") == "论文提出新方法。"
    assert ObsidianExporter._report_summary(final) == "论文提出新方法。"
    for excerpt in (report_excerpt(final), weekly_excerpt(final, 500)):
        assert "最后输出。" in excerpt and "详细图解" not in excerpt


def test_figure_explanation_is_used_instead_of_original_caption() -> None:
    report = "# Paper\n\n## 核心方法\n\n方法正文。\n"
    figure = FigureCandidate(
        Path("method-figure-01.png"),
        0,
        "Figure 1: Original caption must not be copied.",
        kind="html_figure",
        explanation="这张图从输入图像开始，经过编码与渲染，最终得到可用于推理的视觉表示。",
    )

    final = finalize_report_structure(report, [figure])

    assert "Original caption must not be copied" not in final
    assert "这张图从输入图像开始" in final
    assert "Figure 1 · arXiv HTML" not in final


def test_finalize_removes_legacy_figure_source_metadata() -> None:
    report = """# Paper

## 核心方法

### 方法图解析

#### Figure 2

![论文方法图 Figure 2](method-figure-02.png)

**Figure 2 · arXiv HTML**

**通俗解读**

方法说明。
"""

    figure = FigureCandidate(
        Path("method-figure-02.png"),
        0,
        "Figure 2: Method",
        kind="html_figure",
        explanation="方法说明。",
    )
    final = finalize_report_structure(report, [figure])

    assert "Figure 2 · arXiv HTML" not in final
    assert "**通俗解读**" in final


def test_core_method_guidance_requires_detailed_formula_explanation() -> None:
    assert "定义所有主要符号" in CORE_METHOD_GUIDANCE
    assert "计算顺序与输入输出" in CORE_METHOD_GUIDANCE
    assert "训练信号、推理决策或最终结果" in CORE_METHOD_GUIDANCE
    assert "不得根据常识虚构" in CORE_METHOD_GUIDANCE


def test_finalize_removes_model_authored_duplicate_figure_sections() -> None:
    report = """# ToolArtist

## 核心方法

### 总体范式

模型统一完成检索、推理和绘图。

### Figure 1：能力展示

这是一段由报告模型重复生成的逐图讲解。

### Figure 2：流程对比

这也是重复讲解，最终报告不应保留。

### 训练方法

通过监督微调和强化学习训练。

## 主要贡献

贡献正文。
"""
    figures = [
        FigureCandidate(
            Path("method-figure-01.png"),
            0,
            "Figure 1: Demo",
            kind="html_figure",
            explanation="统一定稿器生成的 Figure 1 通俗解读。",
        ),
        FigureCandidate(
            Path("method-figure-02.png"),
            0,
            "Figure 2: Pipeline",
            kind="html_figure",
            explanation="统一定稿器生成的 Figure 2 通俗解读。",
        ),
    ]

    final = finalize_report_structure(report, figures)

    assert "### 方法图解析" not in final
    assert final.count("#### Figure 1") == 1
    assert final.count("#### Figure 2") == 1
    assert "重复生成的逐图讲解" not in final
    assert "这也是重复讲解" not in final
    assert "### 总体范式" in final
    assert "### 训练方法" in final
    assert "\n\n## 主要贡献\n\n" in final


def test_finalize_uses_one_canonical_top_level_sequence() -> None:
    report = """# Paper

## 关键结果

结果。

## 核心方法

方法。

## 一句话总结

总结。
"""

    final = finalize_report_structure(report, None)

    assert final.index("## 一句话总结") < final.index("## 核心方法")
    assert final.index("## 核心方法") < final.index("## 关键结果")
