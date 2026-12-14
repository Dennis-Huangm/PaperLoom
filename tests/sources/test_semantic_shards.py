import re

import pytest

from paperloom.config import LLMConfig
from paperloom.papers.models import ParsedPaper
from paperloom.sources.source_spans import SourceMaterial, exact_span, split_text_preserving_tables
from paperloom.sources.chapters import chapter_plan


def _paper(pages):
    return ParsedPaper("\n\n".join(pages), pages)


def test_midpage_chapters_have_disjoint_offsets_and_distinct_prompts():
    from paperloom.reports.synthesis import ReportSynthesis
    from paperloom.sources.source_spans import page_text_digest

    prose = "We discuss the prior approach. " * 310
    pages = ["Abstract\n1\nIntroduction\n" + prose + "\n2\nMethod\n" + prose,
             "See Appendix C.2 for details\n3\nExperiments\n" + prose + "\n4\nAblation study\n" + prose]
    parsed = _paper(pages)
    default = SourceMaterial.build(parsed)
    assert len(default.shards) == 1
    assert default.shards == SourceMaterial.build(parsed, mode="economy").shards
    material = SourceMaterial.build(parsed, mode="chapter")
    assert [s.topic for s in material.shards] == ["1 Introduction", "2 Method", "3 Experiments", "4 Ablation study"]
    spans = {1: [], 2: []}
    digest = page_text_digest(pages)
    for shard, focus in zip(material.shards, ("研究动机", "算法步骤", "指标分母", "控制变量"), strict=True):
        assert "分片目录" in shard.context
        req = ReportSynthesis.extraction_request("T", shard.index, shard.total, shard.extraction_text, "", shard.topic)
        assert focus in req.user
        for tag in re.findall(r"(?m)^\[(P\d+-S\d+)\]", shard.prompt_text):
            loc = exact_span(material.anchor_map[tag], parsed, digest=digest)
            spans[loc["page"]].append((loc["start"], loc["end"]))
    for n, offsets in spans.items():
        assert offsets[0][0] == 0 and offsets[-1][1] == len(pages[n - 1])
        assert all(x[1] == y[0] for x, y in zip(offsets, offsets[1:]))


def test_short_papers_and_unstructured_input_keep_capacity_fallback():
    for page in ("1 Introduction\n2 Methods\n3 Results\n", "Plain paragraph. " * 3000):
        shard, = SourceMaterial.build(_paper([page])).shards
        assert not shard.topic and not shard.context
    short = _paper(["1 Introduction\n" + "Short text. " * 90])
    for mode in ("chapter", "economy"):
        assert len(SourceMaterial.build(short, mode=mode, max_input_tokens=700,
                                        chapter_prompt_tokens=768).shards) == 1


def test_quotation_cannot_escape_a_shard_when_grounding_fails(monkeypatch):
    pages = ["This is a claim from the introduction. " * 80,
             "The final baseline was chosen on a validation set. " * 70]
    mat = SourceMaterial.build(_paper(pages), max_shard_chars=4000)

    def fail(*args):
        raise ValueError("bad quotation")

    monkeypatch.setattr("paperloom.sources.source_spans.ground_note_quotes", fail)
    assert mat.resolve_citations("正文[[证据:The final baseline was chosen on a validation set.]]",
                                 shard=mat.shards[0]) == "正文"


def test_short_related_chapters_merge_and_large_chapter_splits_at_child():
    text = ("1 University of Example\n1 Introduction\n" + "a" * 4500 + "\n2 Related Work\n" + "b" * 4500
            + "\n3 Method\n" + "x" * 20000 + "\n3.1 Decoder\n" + "y" * 26000
            + "\n4 Experiments\n" + "z" * 12000 + "\nReferences\nAppendix A: Proofs\n" + "z" * 5200)
    plan = chapter_plan(text)
    assert [topic for _, topic in plan] == ["1 Introduction / 2 Related Work", "3 Method",
                                           "3 Method / 3.1 Decoder", "4 Experiments", "附录 Appendix A: Proofs"]
    assert text[plan[2][0]:].startswith("3.1 Decoder")


def test_markdown_topics_keep_table_with_caption_and_body_contiguous():
    table = "### Table 2: Values\n\n| Test | Digits |\n|---|---|\n" + "| a | 38 |\n" * 450
    text = ("# Title\n## Introduction\n" + "Body.\n" * 2100 + "## Methods\n" + "Steps.\n" * 2100
            + "## Results\n" + table + "Details.\n" * 700)
    chunks = SourceMaterial.build(ParsedPaper(text, [], parser="docling"), mode="chapter").shards
    assert [s.topic for s in chunks] == ["Title / Introduction", "Methods", "Results"]
    assert "".join(s.prompt_text for s in chunks) == text and table in chunks[-1].prompt_text


def test_split_numbers_and_references_do_not_turn_chart_labels_into_chapters():
    text = ("1\nIntroduction\n" + "a" * 9000 + "\n2\nMethod\n3 Coding\nAppendix D. We also discuss\n"
            + "b" * 20000 + "\n3\nResults\n" + "c" * 10000 + "\nReferences\nA Survey of Text\nAppendix\nA\nDetails\n"
            + "c" * 8000)
    assert [topic for _, topic in chapter_plan(text)] == [
        "1 Introduction", "2 Method", "3 Results", "附录 Appendix / A Details"]


def test_appendix_cut_preserves_anchors_and_context_is_not_citable():
    pages = [
        "1 Introduction\nWe define the task score as the mean value across trials. See Section C and Figure 12.\n",
        "2 Method\nWe use x to denote the state. The last step is calibration.\n",
        "3 Experiments\nThe baseline wins on speed. See Table 7 in Appendix C.\n",
        "Appendix\nA\nAdditional proofs\nHere is the first proof.\n",
        "C\nCalibration details\nWe calibrate each score on held-out cases.\nFigure 12: Score distribution.\n",
        "Table 7: Scores by group\nA: 81.2\nB: 82.1\n",
    ]
    parsed = _paper([p + "Some further details on this problem. " * 37 for p in pages])
    material = SourceMaterial.build(parsed, max_shard_chars=7600, abstract="A calibration benchmark.")
    assert [s.page_range for s in material.shards] == [(1, 3), (4, 6)]
    first, last = material.shards
    assert "Calibration details" in first.context and "Figure 12" in first.context
    assert "Table 7" in first.context and "Section C" in last.context
    assert "上一片" in last.context and "下一片" in first.context
    for shard in material.shards:
        assert "A calibration benchmark." in shard.context
        assert "define the task score" in shard.context
        assert not re.search(r"P\d+-S\d+", shard.context)
        assert len(shard.prompt_text) + len(shard.context) <= 7600
    assert not material.resolve_citations("[[证据ID:P5-S1]]", shard=first).strip()
    foreign = material.anchor_map["P5-S1"]
    assert not material.resolve_citations(f"[[证据ID:{foreign}]]", shard=first).strip()
    assert not material.resolve_citations("[[证据:We calibrate each score on held-out cases.]]", shard=first).strip()
    assert "Q1-" in material.resolve_citations("[[证据:We calibrate each score on held-out cases.]]", shard=last)
    tags = re.findall(r"(?m)^\[(P\d+-S\d+)\] ", "\n".join(s.prompt_text for s in material.shards))
    assert tags == list(material.anchor_map)
    assert all(exact_span(material.anchor_map[tag], parsed) for tag in tags)


def test_chapter_cut_without_extra_calls_or_single_pass_overhead():
    pages = ["Plain text. " * 125 for _ in range(6)]
    pages[2] = "3\nExperiments\n" + pages[2]
    parsed = _paper(pages)
    chunks = SourceMaterial.build(parsed, max_shard_chars=6600).shards
    assert [c.page_range for c in chunks] == [(1, 2), (3, 6)]
    single, = SourceMaterial.build(parsed, max_shard_chars=10000, abstract="Do not duplicate.").shards
    assert not single.context and "Do not duplicate" not in single.prompt_text


def test_repeated_headers_do_not_hide_split_appendix_title():
    pages = ["Published at the Example Conference\n" + ("A\nADDITIONAL EXPERIMENTS\n" if i == 4 else "")
             + "Some text. " * 130 for i in range(6)]
    material = SourceMaterial.build(_paper(pages), max_shard_chars=6800)
    assert [s.page_range for s in material.shards] == [(1, 4), (5, 6)]


def test_docling_token_cap_applies_to_evidence_and_context_together():
    from paperloom.sources.shard_planning import estimate_tokens

    pages = ["Data and details from this experiment. " * 90 for _ in range(5)]
    parsed = ParsedPaper("\n\n".join(pages), pages, parser="docling")
    material = SourceMaterial.build(parsed, max_shard_chars=9000, max_input_tokens=4000)
    assert len(material.shards) > 1
    assert all(estimate_tokens(s.extraction_text) <= 4000 for s in material.shards)
    assert all("[P" in s.prompt_text and s.context for s in material.shards)


def test_markdown_chapter_boundary_and_table_survive_together():
    text = "Intro.\n" * 390 + "## 3 Experiments\n" + "Data.\n" * 300 + "\nTable 6: Details\n\n|A|B|\n|--|--|\n|1|2|"
    chunks = split_text_preserving_tables(text, 4000)
    assert "".join(chunks) == text
    assert chunks[1].startswith("## 3 Experiments") and "Table 6:" in chunks[1]


def test_table_can_borrow_context_reserve_but_never_exceed_token_budget():
    from paperloom.sources.shard_planning import estimate_tokens

    table = "Table 1: Values\n\n| V | T |\n|--|--|\n" + "| 4 | 123 |\n" * 200
    budget = estimate_tokens(table)
    assert split_text_preserving_tables(table, 4000, tokens=budget, reserve=500) == [table]
    with pytest.raises(ValueError, match="完整原表"):
        split_text_preserving_tables(table, 4000, tokens=budget - 20)


def test_references_to_tables_in_prose_do_not_become_caption_destinations():
    pages = ["Figure 22 gives the final results. See \u00a7B.\n", "2 Results\n",
             "Appendix\nB\nExtra trials\nFigure 22\nChart of converged scores.\n"]
    parsed = _paper([p + "Results on validation data. " * 82 for p in pages])
    first, second = SourceMaterial.build(parsed, max_shard_chars=6500).shards
    assert "Figure 22 (p3)" in first.context
    assert "Appendix B (p3)" in second.context


def test_token_window_reserves_output_and_adjusts_for_text_density():
    from paperloom.reports.synthesis import extraction_budget
    from paperloom.sources.shard_planning import estimate_tokens

    config = LLMConfig(context_window_tokens=16384, report_output_limit=4096)
    budget = extraction_budget(config, "Title", [])
    assert 0 < budget < 16384 - 4096
    assert extraction_budget(LLMConfig(), "Title", []) is None
    sizes = []
    for unit in ("lots of text. ", "原文测试。"):
        parsed = _paper([(unit * 500)[:2400] for _ in range(7)])
        shards = SourceMaterial.build(parsed, max_input_tokens=budget).shards
        assert all(estimate_tokens(s.prompt_text + s.context) <= budget for s in shards)
        sizes.append(len(shards))
    assert sizes[0] < sizes[1]
    with pytest.raises(ValueError, match="上下文"):
        extraction_budget(LLMConfig(context_window_tokens=8192, report_output_limit=8192), "Title", [])
