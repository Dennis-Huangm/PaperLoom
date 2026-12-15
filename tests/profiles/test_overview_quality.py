"""Regression cases for numerical comparisons and autonomous gap recovery."""
import json
from types import SimpleNamespace

import pymupdf
import pytest

from paperloom.profiles.overview_evidence import _text_limits, writing_evidence
from paperloom.profiles.overview_followup import polish_openings, writing_probe
from paperloom.profiles.overview_layout import aligned_text
from paperloom.profiles.overview_review import apply_review, review_overview
from paperloom.runtime.jobs.task_runtime import TaskCancelled
from tests.profiles.test_direction_overview import LiteratureAPI
from tests.profiles.test_overview_evidence import Editor, generate


def test_grouped_pdf_columns_preserve_overall_vs_subset_and_unrelated_tasks(tmp_path):
    path = tmp_path / "experiment.pdf"
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        for y in (40, 90, 147):
            page.draw_line((40, y), (540, y))
        for x in (140, 300, 460):
            page.draw_line((x, 40), (x, 147))

        def put(x, y, text):
            page.insert_text((x, y), text, fontsize=9)

        put(50, 64, "Method")
        put(195, 58, "STI-Bench")
        put(350, 58, "SPAR-Bench")
        put(482, 63, "Video")
        for x, header in zip((154, 234, 314, 394), ("Overall", "SR_sub", "Overall", "Multi-view")):
            put(x, 81, header)
        for y, row in [(108, ["72B", "40.8", "36.9", "36.4", "33.6", "57.1"]),
                       (132, ["SpaceR", "37.0", "38.7", "37.6", "37.1", "54.6"])]:
            for i, value in enumerate(row):
                put(50 if i == 0 else i * 80 + 74, y, value)
        put(50, 165, "Table 1: Evaluation of spatial and video tasks.")
        pdf.save(path)
        raw = page.get_text()
    parsed = SimpleNamespace(text="[第 1 页]\n" + raw, parser="pymupdf", page_texts=[raw])
    document = aligned_text(path, parsed)
    assert "|STI-Bench / Overall|STI-Bench / SR_sub|SPAR-Bench / Overall|" in document
    assert "|SpaceR|37.0|38.7|37.6|37.1|54.6|" in document
    assert document.count("37.0") == 1
    item = writing_evidence([{"text": document + "Other text. " * 500}], [], {}, text_budget=1400)[0]
    assert "Table 1:" in item["text"] and "SPAR-Bench / Overall" in item["text"]
    assert "|72B|40.8|36.9|36.4|33.6|57.1|" in item["text"]


def test_budget_rebalances_by_importance_and_original_coverage():
    items = [{"arxiv_id": str(i), "text": "x" * 30000, "question": "common"} for i in range(10)]
    items[3]["text"] = "brief"
    items[4]["text"] = ""
    items[6]["passages"] = ["ablation"]
    items[7]["question"] = "sole evidence"
    limits = _text_limits(items, 30000, {"8"})
    assert sum(limits) == 30000 and limits[3:5] == [5, 0]
    assert min(limits[i] for i in [0, 6, 7, 8]) > limits[9] > 0


def test_docling_repeated_group_and_metric_are_one_column_path():
    source = ("Table 2: Comparison.\n|Model|Counting|Counting|Grounding|\n|---|---|---|---|\n"
              "||MAE|ACC (%)|ACC (%)|\n|Base|0.8|30.1|20.6|\n|Ours|0.4|38.1|24.6|\n")
    ev = writing_evidence([{"text": source + "\nIntroduction. " * 400}], [], {}, text_budget=1000)
    assert "|Counting / MAE|Counting / ACC (%)|Grounding / ACC (%)|" in ev[0]["text"]


def test_merged_row_labels_do_not_move_to_the_next_setting(tmp_path):
    path = tmp_path / "merged.pdf"
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        for y in (40, 70, 110, 150):
            page.draw_line((40, y), (420, y))
        for x, name in zip((40, 140, 240, 340), ("Model", "Training", "Synthetic", "Real")):
            page.insert_text((x, 61), name, fontsize=10)
        for y, model in [(94, "Base"), (134, "Other")]:
            page.insert_text((40, y), model, fontsize=10)
            for offset, kind in [(-8, "SFT"), (8, "RL")]:
                for x, value in zip((140, 240, 340), (kind, "35.6", "31.2")):
                    page.insert_text((x, y + offset), value, fontsize=10)
        page.insert_text((40, 171), "Table 2: Transfer.", fontsize=10)
        pdf.save(path)
        raw = page.get_text()
    parsed = SimpleNamespace(text="[第 1 页]\n" + raw, parser="pymupdf", page_texts=[raw])
    text = aligned_text(path, parsed)
    for model in ("Base", "Other"):
        for kind in ("SFT", "RL"):
            assert f"|{model}|{kind}|35.6|31.2|" in text


def test_prose_keeps_uncertainty_and_citations():
    text = "**实验结果。** 当前可支持的回答是：两个模型均有提升[1]。材料不足以判断是否源于数据规模。"
    result = polish_openings(text)
    assert "当前可支持" not in result and "材料不足" not in result
    assert "均有提升[1]" in result and "是否源于数据规模" in result and "还不能确定" in result


def test_missing_model_setting_routes_to_unseen_appendix_of_the_cited_paper():
    table = ("[第 15 页]\nTable 3: More settings.\n|Model|Size|VSI|STI|SPAR|\n|---|---|---|---|---|\n"
             "|Tiny|3B|-|-|-|\n|+ think|-|41.2|37.8|30.9|\n|+ direct|-|40.5|36.6|30.1|\n")
    item = {"arxiv_id": "2001.00001", "version": 2, "material": "fulltext", "text": "Table 1: Main"}
    query = "摘录没有给出3B数值[1]。"
    search = SimpleNamespace(remaining=1)
    request = writing_probe(query, search, [item], [item], {("2001.00001", 2): table})
    assert request["actions"][0]["passage"] == "Table 3:"
    assert request["actions"][0]["query"] == item["arxiv_id"]
    item.update(text=table + "Discussion. " * 200, passages=["table 3:"])
    excerpt = writing_evidence([item], [], {}, text_budget=1000)[0]["text"]
    assert "|Tiny|3B|-|-|-|\n|+ think|-|41.2|37.8|30.9|" in excerpt


def test_independent_review_retrieves_table_outside_writer_excerpt():
    draft = "## 路线\n| Model [2] | 37.1 vs 33.6 |\n"
    table = "[第 7 页]\nTable 1: Bench.\n|Model|Overall|Subset|\n|---|---|---|\n|A|37.0|37.1|\n|B|40.8|33.6|"
    evidence = [{"number": 2, "material": "fulltext", "arxiv_id": "paper", "version": 1, "text": "Intro"}]

    def complete(request):
        assert request.role == "review" and not request.retry_on_error
        proof = json.loads(request.user)["原文"]
        assert "Overall" in proof["2.1"] and "Other revision" not in request.user
        edit = {"line": 2, "source": "2.1", "old": "37.1 vs 33.6", "new": "37.0 vs 40.8"}
        return SimpleNamespace(text=json.dumps({"edits": [edit]}), finish_reason="stop")

    result, record = review_overview(SimpleNamespace(complete=complete), draft, evidence,
                                     {("paper", 1): table, ("paper", 2): "Other revision"})
    assert result == "## 路线\n| Model [2] | 37.0 vs 40.8 |\n"
    assert record["applied"] == [2]
    assert "Overall" in record["changes"][0]["evidence"]


@pytest.mark.parametrize("scores", ["37.0/33.6", "37.1/37.0"])
def test_refuse_scores_from_different_rows_or_reversed_columns(scores):
    draft = "| Model [2] | 34.5/25.6 |"
    table = "|Model|Overall|Subset|\n|---|---|---|\n|A|37.0|37.1|\n|B|40.8|33.6|"
    edit = {"line": 1, "source": "2.1", "old": "34.5/25.6", "new": scores}
    fixed, record = apply_review(draft, {1: draft}, {"2.1": table}, {"edits": [edit]})
    assert fixed == draft and record["pending"] == [1]


@pytest.mark.parametrize("bad", [
    {"old": "35"}, {"new": "99.7"}, {"new": "37.0|extra"}, {"new": "37.0[3]"},
    {"source": "2.1"}, {"line": -1}, {"old": "35.1", "new": "37.0\n## title"},
])
def test_review_rejects_unbound_numbers_wrong_sources_and_markup(bad):
    draft = "原结果 35.1[1]。"
    edit = {"line": 1, "source": "1.1", "old": "35.1", "new": "37.0", **bad}
    fixed, report = apply_review(draft, {1: draft}, {"1.1": "Result 37.0", "2.1": "Other 37.0"},
                                 {"edits": [edit]})
    assert draft == fixed and report["pending"]


@pytest.mark.parametrize("error", [RuntimeError, TaskCancelled])
def test_review_is_optional_but_cancellable(error):
    def fail(request):
        raise error("private")
    draft = "结果 35.1[1]。"
    evidence = [{"number": 1, "material": "fulltext", "arxiv_id": "p", "version": 3}]
    args = (SimpleNamespace(complete=fail), draft, evidence, {("p", 3): "Score 35.1 here."})
    if error is TaskCancelled:
        with pytest.raises(TaskCancelled):
            review_overview(*args)
    else:
        result, record = review_overview(*args)
        assert result == draft and record["status"] == "failed"
        assert record["batches"][0]["errors"] == ["RuntimeError", "RuntimeError"]
        assert "private" not in str(record)


def test_writer_can_reopen_search_after_editor_budget_and_resolve_compound_passage(tmp_path):
    class Writer(Editor):
        followups = [{"question": "具体实验", "tool": "topic", "query": f"missing {i}"} for i in range(10)]
        drafts = 0

        def chat(self, system, prompt, **kw):
            if "检查初稿" in prompt:
                assert "read 用" in system
                return json.dumps({"actions": [{"tool": "read", "query": self.ids[0],
                                                "passage": "method / training objective", "reason": "核对目标"}]})
            if kw.get("json_mode"):
                if "围绕研究主题规划" in prompt:
                    return '{"actions":[{"tool":"id","query":"2401.00001v2","reason":"参考论文"}]}'
                return super().chat(system, prompt, **kw)
            self.drafts += 1
            assert "直接说明" in system
            if self.drafts == 1:
                return "## 技术路线\n\n材料不足以判断损失的作用[1]。"
            assert "rare supervision" in prompt
            return "## 技术路线\n\n当前可支持的回答是：该方法使用稀疏监督[1]。"

    class Archive(LiteratureAPI):
        def search_literature(self, *args, **kwargs):
            if kwargs["max_results"] == 12:
                return []
            return super().search_literature(*args, **kwargs)

    doc = " ".join(f"Training ablation on SVG sample {i}." for i in range(3000))
    doc += " Training objective: rare supervision."
    writer = Writer()
    article, saved = generate(tmp_path, Archive(), writer, SimpleNamespace(parse=lambda *_, **_options: SimpleNamespace(text=doc)))
    assert writer.drafts == 2
    assert [r["tool"] for r in article["article"]["search_log"] if "query" in r] == ["topic"] * 6 + ["read"]
    assert saved["papers"][0]["passages"] == ["training objective"]
    assert "该方法使用稀疏监督" in article["markdown"] and "当前可支持" not in article["markdown"]


def test_sample_counts_do_not_split_mixed_source_ablation():
    table = ("[第 14 页]\nTable 2: Ablation on data sources.\nData Source\n# Infinigen # ScanNet++ MMSI-Bench\n"
             "Base Model\n-\n-\n29.20\nSynthetic Only\n99.3k\n-\n36.70\nReal-world Only\n-\n99.5k\n37.50\n"
             "Hybrid\n49.7k\n49.8k\n38.00\nUnified\n99.3k\n99.5k\n39.40\n")
    source = {"arxiv_id": "2609.07258", "version": 1, "text": table + "Discussion. " * 300,
              "material": "fulltext", "terms": ["Infinigen"]}
    excerpt = writing_evidence([source], [], {}, text_budget=850)[0]["text"]
    block = next(part for part in excerpt.split("\n[…]\n") if "Table 2:" in part)
    assert "Real-world Only\n-\n99.5k\n37.50" in block
    assert "Hybrid\n49.7k\n49.8k\n38.00" in block and block.endswith("39.40")
    source["text"] = table.partition("Real-world")[0]
    request = writing_probe("基座为 29.20[1]。同表 ScanNet++ 没有给出数值。",
                            SimpleNamespace(remaining=0), [source], [source], {("2609.07258", 1): table})
    assert request["local"] and request["actions"][0]["passage"] == "Table 2:"


def test_overlong_delta_table_preserves_same_backbone_control():
    from paperloom.profiles.overview_tables import Comparison
    rows = [row for i in range(6) for row in [f"|Model-{i}|{i}.1|–|", f"|Other|{i}.2|+0.1|",
                                               f"|Vantage|{i}.5|+0.4|"]]
    part = Comparison("Table 1: Results.\n|Model|Score|∆|", rows).excerpt(128, {"model-4"})
    assert "仅摘录部分完整行" in part and "|Model-4|4.1|–|" in part and "|Vantage|4.5|+0.4|" in part
    assert len(part) <= 128
    for i in range(6):
        if f"|Vantage|{i}.5|" in part:
            assert f"|Model-{i}|{i}.1|" in part


def test_review_retries_one_paper_and_replays_successful_batches_only(tmp_path):
    from paperloom.runtime.model_access.llm import AnswerTruncated
    evidence = [{"number": i, "material": "fulltext", "arxiv_id": str(i), "version": 1} for i in (1, 2)]
    documents = {("1", 1): "Base 11.1 improved to 12.1.", ("2", 1): "Base 22.2 improved to 24.2."}
    calls = []

    def complete(request):
        payload = json.loads(request.user)
        key, = payload["原文"]
        calls.append(key)
        n = int(key[0])
        assert list(payload["正文"]) == [str(n)]
        if n == 2 and calls.count(key) <= 2:
            raise AnswerTruncated("private: 达到输出上限")
        edit = {"line": n, "source": key, "old": ("11.1", "22.2")[n-1], "new": ("12.1", "24.2")[n-1]}
        return SimpleNamespace(text=json.dumps({"edits": [edit]}), finish_reason="stop")

    args = (SimpleNamespace(complete=complete), "结果 11.1[1]。\n结果 22.2[2]。", evidence, documents)
    text, record = review_overview(*args, checkpoint_dir=tmp_path)
    assert text == "结果 12.1[1]。\n结果 22.2[2]。" and record["status"] == "partial"
    assert record["pending"] == [2] and calls == ["1.1", "2.1", "2.1"]
    assert "private" not in str(record) and record["batches"][1]["errors"] == ["AnswerTruncated/length"] * 2
    text, record = review_overview(*args, checkpoint_dir=tmp_path)
    assert record["status"] == "completed" and record["applied"] == [1, 2]
    assert text == "结果 12.1[1]。\n结果 24.2[2]。" and calls == ["1.1", "2.1", "2.1", "2.1"]
    documents["1", 1] = "Corrected data: Base 11.1 improved to 12.1."
    review_overview(*args, checkpoint_dir=tmp_path)
    assert calls[-1] == "1.1" and len(calls) == 5


def test_three_draft_probes_rewrite_only_when_evidence_changes(tmp_path):
    class Writer(Editor):
        probes = drafts = 0

        def chat(self, system, prompt, **kw):
            if "检查初稿" in prompt:
                self.probes += 1
                return json.dumps({"actions": [{"tool": "read", "query": self.ids[0],
                                                "passage": f"test method {self.probes}", "reason": "核对"}]})
            if kw.get("json_mode"):
                return super().chat(system, prompt, **kw)
            self.drafts += 1
            return "## 技术路线\n\n缺少实验对照[1]。"

    writer = Writer()
    doc = "Introduction. " * 120 + "Test method 1. Test method 2. Test method 3. Test method 4."
    _, saved = generate(tmp_path, LiteratureAPI(), writer, SimpleNamespace(parse=lambda *_, **_options: SimpleNamespace(text=doc)))
    assert writer.probes == 3 and writer.drafts == 4
    assert saved["followup_usage"]["复查轮数"] == 3 and saved["followup_usage"]["初稿复查"] == 3
    assert saved["papers"][0]["passages"] == [f"test method {i}" for i in (1, 2, 3)]


def test_interrupted_job_resumes_review_without_new_search_or_draft(tmp_path):
    from paperloom.config import AppConfig
    from paperloom.profiles.direction_overview import OverviewGenerator
    from paperloom.runtime.jobs.task_runtime import TaskHooks, bind_task_hooks
    from tests.profiles.test_direction_overview import direction

    class Author(Editor):
        ids = ["2001.00001", "2501.00001"]
        calls = []
        drafts = 0

        def chat(self, system, prompt, **kw):
            if kw.get("json_mode"):
                return super().chat(system, prompt, **kw)
            self.drafts += 1
            return "## 主要技术路线\n\n结果 35.1[1]。\n结果 35.1[2]。"

        def complete(self, request, **options):
            if request.role != "review":
                return super().complete(request, **options)
            key = next(iter(json.loads(request.user)["原文"]))
            self.calls.append(key)
            if len(self.calls) == 2:
                raise TaskCancelled()
            return SimpleNamespace(text='{"edits":[]}', finish_reason="stop")

    from tests.profiles.test_direction_overview import literature

    class Archive(LiteratureAPI):
        def search_literature(self, *args, **kw):
            return [literature(aid, 2025) for aid in Author.ids]

    model = Author()
    clients = SimpleNamespace(arxiv=Archive(), llm=model, conferences=SimpleNamespace(discover=lambda *_: ([], {})),
                              parser=SimpleNamespace(parse=lambda *_, **_options: SimpleNamespace(text="Score 35.1. " * 50)))
    saved = {}
    hooks = TaskHooks(lambda *_: None, lambda *_: None, lambda: False, lambda k, v: saved.update({k: v}))
    generator = OverviewGenerator(AppConfig(), tmp_path, clients=clients)
    with bind_task_hooks(hooks):
        with pytest.raises(TaskCancelled):
            generator.generate(direction())
        assert model.calls == ["1.1", "2.1"]
        checkpoint = saved["overview_review"]
        assert generator._resume_review(direction(), {"id": "../", "digest": "bad"}) is None
        assert generator._resume_review(direction(), {**checkpoint, "digest": "bad"}) is None
        result = generator.generate(direction(), resume=checkpoint)
    assert model.drafts == 1 and model.calls == ["1.1", "2.1", "2.1"]
    assert result.parent.name == checkpoint["id"] and result.exists()
    assert not (result.parent / "review/input.json").exists()
    assert len(list((result.parent / "review").glob("paper-*.json"))) == 2


def test_all_four_phases_share_a_hard_limit_of_thirty_actions(tmp_path):
    class Writer(Editor):
        calls = 0
        probes = 0

        def chat(self, system, prompt, **kw):
            def action(i):
                return {"tool": "read", "query": self.ids[0], "reason": "核实条件",
                        "passage": f"criterion-{i:02d}"}

            if "围绕研究主题规划" in prompt:
                return json.dumps({"actions": [{"tool": "topic", "query": f"initial {i}", "reason": "初查"}
                                               for i in range(8)]})
            if "文献编辑" in system:
                return json.dumps({"selected": self.ids, "followups": [
                    {**action(i), "tool": "id", "question": f"条件 {i}", "requires_original": True}
                    for i in range(14)]})
            if "检查初稿" in prompt:
                self.probes += 1
                n = 40 + 3*self.probes
                return json.dumps({"actions": [action(i) for i in range(n, n+3)]})
            if "可查阅的其他论文" in prompt:
                self.calls += 1
                n = 20 + 3*self.calls
                return json.dumps({"actions": [action(i) for i in range(n, n+3)]})
            return "## 技术路线\n\n尚未验证对照条件[1]。"

    writer = Writer()
    doc = " ".join(f"criterion-{i:02d} results." for i in range(60))
    article, saved = generate(tmp_path, LiteratureAPI(), writer,
                              SimpleNamespace(parse=lambda *_, **_options: SimpleNamespace(text=doc)))
    usage = saved["followup_usage"]
    assert usage == {"选材": 16, "写作": 8, "初稿复查": 6, "本地回查": 0, "复查轮数": 2}
    actions = [row for row in article["article"]["search_log"] if "query" in row]
    assert len(actions) == 30 and sum(row["tool"] == "topic" for row in actions) == 6
    assert writer.probes == 2 and writer.calls == 3


def test_review_checks_rows_under_single_source_caption_without_changing_citations():
    from paperloom.profiles.overview_review import _targets
    draft = ("**论文表1 [1]**\n\n|模型|ACC|\n|---|---|\n|基座|11.2|\n|方法|12.2|\n"
             "|其他 [2]|55.2|\n\n|新表|数值|\n|---|---|\n|另一模型|42.1|")
    targets = _targets(draft, 1)
    assert 5 in targets and 6 in targets and 7 not in targets and 11 not in targets
    assert "|模型|ACC|" in targets[6]
    assert 6 not in _targets(draft.replace("[1]", "[1][2]"), 1)
    edits = [{"line": 6, "source": "1.1", "old": "12.2", "new": "12.9"}]
    result, record = apply_review(draft, targets, {"1.1": "模型 ACC 12.9"}, {"edits": edits})
    assert record["applied"] == [6] and result == draft.replace("12.2", "12.9")


def test_priority_for_target_scale_in_appendix_compared_to_off_target_scores():
    main = "Table 2. Results.\n|Model|Score|\n|---|---|\n|Base|36.82|\n|Fine-tuned|68.06|\n"
    extra = "Family-VL-8B similarly improves from 40.4% to 71.1% (+30.7pp)."
    text = (main + "We train with LoRA for evaluation using accuracy. " * 100 +
            "\n[第 22 页]\n" + extra)
    result = writing_evidence([{"text": text, "terms": ["lora"]}], [],
                              {"description": "小模型3B/8B视觉语言模型"}, text_budget=740)[0]["text"]
    assert "68.06" in result and extra in result and len(result) <= 740


def test_sentence_end_reference_belongs_only_to_its_own_claim():
    line = "甲的结果是 22.1。[1] 乙的结果是 23.1。[2]"
    edits = [{"line": 1, "source": "1.1", "old": "22.1", "new": "22.5"}]
    proof = {"1.1": "Score 22.5"}
    updated, _ = apply_review(line, {1: line}, proof, {"edits": edits})
    assert updated == line.replace("22.1", "22.5")
    edits[0]["old"] = "23.1"
    updated, result = apply_review(line, {1: line}, proof, {"edits": edits})
    assert updated == line and result["pending"] == [1]


def test_smooth_draft_triggers_goal_audit_and_original_read(tmp_path):
    from tests.profiles.test_direction_overview import direction

    class Author(Editor):
        checked = drafts = 0

        def chat(self, system, prompt, **kwargs):
            if "独立审查研究目标" in prompt:
                self.checked += 1
                assert all(name in prompt for name in ["3B", "8B", "LoRA", "ScanNet++"])
                actions = [{"tool": "read", "query": self.ids[0], "passage": "injection rank",
                            "reason": "核对低秩适配"}] if self.checked == 1 else []
                return json.dumps({"actions": actions, "checks": [
                    {"target": "LoRA", "status": "待查" if actions else "直接", "papers": [1, 50]},
                    {"target": "unrequested", "status": "直接", "papers": [1]}]})
            if kwargs.get("json_mode"):
                return super().chat(system, prompt, **kwargs)
            self.drafts += 1
            if self.drafts == 2:
                assert "injection rank" in prompt and "rank 16" in prompt
                return "## 技术路线\n\n该模型使用 LoRA，秩为 16[1]。"
            return "## 技术路线\n\n研究使用三维场景进行训练[1]。"

    author = Author()
    doc = "Introduction. " * 4000 + "Injection rank 16 with LoRA."
    article, saved = generate(tmp_path, LiteratureAPI(), author, SimpleNamespace(parse=lambda *_, **_options: SimpleNamespace(text=doc)),
                              dict(direction(), description="对ScanNet++评测3B/8B模型LoRA微调"))
    assert author.drafts == author.checked == 2
    assert saved["followup_usage"]["初稿复查"] == 1
    assert saved["goal_checks"][-1]["assessment"] == [{"target": "LoRA", "status": "直接", "papers": [1]}]
    assert "秩为 16" in article["markdown"]


def test_goal_scales_scan_appendix_without_explicit_gap_or_remaining_budget():
    from paperloom.profiles.overview_followup import research_targets, _goal_context

    goals = research_targets({"description": "在 ScanNet++ 验证 Qwen3 级3B/8B的LoRA效果"},
                             {"targets": ["ScanNet++", "8B", "LoRA", "NotRequested"]})
    assert {"3B", "8B", "LoRA", "ScanNet++"} <= set(goals) and "NotRequested" not in goals
    item = {"arxiv_id": "2101.00001", "version": 1, "number": 1, "material": "fulltext",
            "text": "Family-18B improved from 11.0% to 15.0%."}
    doc = item["text"] + "\n[第 22 页]\nFamily-8B similarly improves from 40.4% to 71.1%."
    assert not _goal_context(["8B"], "", [item])[0]["原文摘录命中编号"]
    actions = writing_probe("## 主要技术路线\n2B模型的结果明显提高[1]。", SimpleNamespace(remaining=0),
                            [item], [item], {(item["arxiv_id"], 1): doc}, targets=goals, checks=[])
    assert actions["local"] and "71.1" in actions["actions"][0]["passage"]
    assert not writing_probe("8B模型从40.4%提高到71.1%[1]。", SimpleNamespace(remaining=0),
                             [item], [item], {(item["arxiv_id"], 1): doc}, targets=goals, checks=[])


def test_goal_audit_fulltext_before_rewrite_and_prior_work_only_as_a_lead(tmp_path):
    from paperloom.profiles.direction_overview import OverviewStore
    from tests.profiles.test_direction_overview import direction, literature
    profile = dict(direction(), description="对比 LoRA 训练和 8B 模型")
    store = OverviewStore(tmp_path / "run")
    sid = "2502.10000"
    store.publish(store.start(profile), "# 旧文章", [{"arxiv_id": sid, "title": "Old Lead",
                                                     "material": "fulltext", "text": "unverified result"}], [])
    calls = []

    class Archive(LiteratureAPI):
        def get(self, aid):
            if aid == sid:
                calls.append("lookup")
                return literature(sid, 2025)
            return super().get(aid)

        def download_version(self, aid, version, destination):
            if aid == sid:
                calls.append("original")
            return super().download_version(aid, version, destination)

        def search_literature(self, *args, **kwargs):
            return [literature(aid, 2025) for aid in Writer.ids]

    class Writer(Editor):
        ids = [f"2001.1000{i}" for i in range(5)]
        audits = 0

        def chat(self, system, prompt, **kwargs):
            assert "unverified result" not in prompt
            if "独立审查研究目标" in prompt:
                self.audits += 1
                if self.audits == 1:
                    assert "Old Lead" in prompt
                    return json.dumps({"checks": [{"target": "8B", "status": "待查"}],
                                       "actions": [{"tool": "id", "query": sid, "reason": "核对8B"}]})
                return '{"checks":[{"target":"8B","status":"直接","papers":[1]}],"actions":[]}'
            if "文献编辑" in system:
                return json.dumps({"selected": self.ids + ([sid] if sid in prompt else []), "followups": []})
            if kwargs.get("json_mode"):
                return '{"actions":[]}'
            calls.append("draft")
            return "## 主要技术路线\n\n实验说明训练策略会影响表现[1]。"

    _, saved = generate(tmp_path, Archive(), Writer(),
                        SimpleNamespace(parse=lambda *_, **_options: SimpleNamespace(text="Training setup. " * 20)), profile)
    assert calls == ["draft", "lookup", "original", "draft"]
    assert saved["followup_usage"]["初稿复查"] == 2
    assert next(s for s in saved["papers"] if s["arxiv_id"] == sid)["material"] == "fulltext"
