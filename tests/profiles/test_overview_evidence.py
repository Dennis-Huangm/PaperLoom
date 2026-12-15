"""Replay overview failure modes without a model or a live literature search."""
import json
from types import SimpleNamespace

import pytest

from paperloom.config import AppConfig
from paperloom.discovery.active_search import ActiveSearch
from paperloom.profiles.direction_overview import OverviewGenerator, OverviewStore
from paperloom.profiles.overview_evidence import writing_evidence
from paperloom.profiles.overview_followup import OverviewFollowup, next_followup, question_lookups
from paperloom.runtime.jobs.task_runtime import TaskHooks, bind_task_hooks
from tests.profiles.test_direction_overview import LiteratureAPI, direction, literature
from tests.model_fakes import ChatModel


def generate(tmp_path, archive, model, parser, profile=None):
    clients = SimpleNamespace(arxiv=archive, parser=parser, llm=model,
                              conferences=SimpleNamespace(discover=lambda *args: ([], {})))
    generator = OverviewGenerator(AppConfig(), tmp_path, clients=clients)
    profile = profile or direction()
    path = generator.generate(profile)
    return (OverviewStore(tmp_path / "run").read(profile),
            json.loads(path.with_name("sources.json").read_text(encoding="utf8")))


class Editor(ChatModel):
    followups = []
    ids = ["2001.00001"]

    def chat(self, system, prompt, **kwargs):
        if "文献编辑" in system:
            return json.dumps({"selected": self.ids, "followups": self.followups,
                               "reading_goals": [{"arxiv_id": self.ids[0], "question": "训练方式？",
                                                  "terms": ["LoRA", "ablation"]}]})
        if kwargs.get("json_mode"):
            if "独立审查研究目标" in prompt:
                self.audit = system
                return '{"checks":[],"actions":[]}'
            self.planning = system
            return json.dumps({"questions": ["What is the multi-view consistency objective?"],
                               "actions": [{"tool": "read", "query": self.ids[0], "reason": "before selection"}]})
        self.writing = system
        self.evidence = json.loads(prompt.split("文献材料：")[1].splitlines()[0])
        return "## 主要技术路线\n\n训练方式及证据范围 [1]。"


def test_late_evidence_reaches_the_writer_within_existing_budgets(tmp_path):
    model = Editor()
    model.ids = [f"2001.{i:05d}" for i in range(1, 17)]
    late = "We enforce multi-view consistency with a reprojection objective."
    protocol = "We train all weights for 2B but use LoRA for 7B."
    class Archive(LiteratureAPI):
        def search_literature(self, *args, **kwargs):
            papers = [literature(aid, 2020) for aid in model.ids]
            for paper in papers:
                paper.abstract = ("Intro about related work. " * 48 + late + " Future work. " * 20)
            return papers

    document = ("[第 1 页]\n" + "Introduction. " * 1800 + "\n[第 6 页]\n" + protocol +
                "\n[第 7 页]\nTable 2. Ablation accuracy.\n2B 44.6 93.4\n7B 99.5 100.0\n" +
                "Discussion. " * 1500 + "\nReferences\nSmith 2024. LoRA ablation should not be cited.")
    article, saved = generate(tmp_path, Archive(), model, SimpleNamespace(
        parse=lambda *_, **_options: SimpleNamespace(text=document)))
    assert "read 用" not in model.planning and "read 用" in model.audit
    assert not any(r.get("error") for r in article["article"]["search_log"])
    first = model.evidence[0]
    assert protocol in first["text"] and "7B 99.5 100.0" in first["text"]
    assert "第 6 页" in first["text"] and "should not be cited" not in first["text"]
    assert late in model.evidence[8]["abstract"]
    assert sum(len(item["abstract"]) for item in model.evidence) <= 7000
    assert saved["overview_text_chars"] == 30000
    assert sum(len(item["text"]) for item in model.evidence) <= saved["overview_text_chars"]
    assert "4000–6000字（不含参考文献）" in model.writing
    assert saved["writing_evidence"] == model.evidence
    assert first["question"] == "训练方式？"
    assert "基线" in model.writing and "跨论文" in model.writing


def test_unavailable_actions_do_not_spend_overview_budget_and_read_versions_are_pinned(tmp_path):
    search = ActiveSearch(AppConfig(), SimpleNamespace(arxiv=LiteratureAPI()), tmp_path, overview=True)
    read = {"tool": "read", "query": "2001.00001v2", "reason": "read"}
    search.execute({"actions": [read, dict(read, tool="id")]}, limit=1)
    assert search.remaining == 29 and "2001.00001" in search.papers
    calls = []
    search.execute({"actions": [dict(read, query="2001.00001v3"), read]}, limit=2,
                   read=lambda aid, _: calls.append(aid), read_versions={"2001.00001": 2})
    assert calls == ["2001.00001"]
    assert search.outcomes[-1].read_version == 2


def test_topics_switch_search_route_and_cover_other_questions_before_retry(tmp_path):
    actions = []
    class Archive(LiteratureAPI):
        def find_by_title(self, title):
            actions.append(("title", title))
            return []

        def search_literature(self, *args, **kwargs):
            if kwargs["max_results"] == 12:
                actions.append(("topic", args[1]))
                return []
            return super().search_literature(*args, **kwargs)

    editor = Editor()
    editor.followups = [
        {"question": "小模型训练", "tool": "title", "query": "LoRA spatial reasoning Qwen",
         "alternate_query": "parameter-efficient spatial VLM fine-tuning"},
        {"question": "迁移", "tool": "topic", "query": "synthetic-to-real spatial reasoning ablation",
         "alternate_query": "sim-to-real 3D VQA domain gap"}]
    result, _ = generate(tmp_path, Archive(), editor, SimpleNamespace(
        parse=lambda *_, **_options: SimpleNamespace(text="Paper body. " * 30)))
    assert [a[0] for a in actions] == ["title", "topic", "topic", "topic"]
    assert all(len(groups) >= 2 for _, groups in actions[1:])
    assert "synthetic" in str(actions[1][1])
    assert len([r for r in result["article"]["search_log"] if "query" in r]) <= 10


def test_empty_windows_relax_concepts_without_changing_the_profile(tmp_path):
    groups = [["3D synthetic data"], ["spatial reasoning"]]
    profile = dict(direction(), plan={"branches": [{"id": "core", "groups": groups}]})
    class Archive(LiteratureAPI):
        def search_literature(self, categories, terms, **kw):
            return [] if terms == groups else [literature("2001.00001", 2020)]

    _, saved = generate(tmp_path, Archive(), Editor(), SimpleNamespace(
        parse=lambda *_, **_options: SimpleNamespace(text="Paper body. " * 30)), profile)
    assert saved["retrieval"]["recent"]["count"] == saved["retrieval"]["early"]["count"] == 0
    assert saved["retrieval"]["recent"]["groups"] == groups
    assert saved["retrieval"]["relaxed"]["count"] == 1
    assert groups == [["3D synthetic data"], ["spatial reasoning"]]


@pytest.mark.parametrize("failure,stage", [("curl", "下载"), ("parse", "解析"), ("short", "正文不足")])
def test_failed_original_is_diagnosed_and_safely_falls_back(tmp_path, failure, stage):
    class Archive(LiteratureAPI):
        def download_version(self, *args):
            if failure == "curl":
                raise RuntimeError("arXiv PDF 下载失败：id；curl 退出码 22（HTTP 503） secret-value")
            super().download_version(*args)

    def parse(*args, **_options):
        if failure == "parse":
            raise RuntimeError("secret-value")
        return SimpleNamespace(text="short")

    notices = []
    hooks = TaskHooks(lambda *_: None, lambda _, msg: notices.append(msg), lambda: False)
    with bind_task_hooks(hooks):
        result, saved = generate(tmp_path, Archive(), Editor(), SimpleNamespace(parse=parse))
    assert saved["papers"][0]["material"] == "abstract"
    assert stage in str(notices) and stage in str(result["article"]["warnings"])
    assert "secret-value" not in str(result) + str(notices)
    if failure == "curl":
        assert "HTTP 503" in str(notices)


def test_recovered_read_replaces_failure_and_never_reports_a_stale_warning(tmp_path):
    class Archive(LiteratureAPI):
        attempts = 0
        def download_version(self, *args):
            self.attempts += 1
            if self.attempts == 1:
                raise RuntimeError("temporary")
            super().download_version(*args)

    editor = Editor()
    editor.followups = [{"question": "核对训练设置", "tool": "id", "query": editor.ids[0],
                         "requires_original": True}]
    result, saved = generate(tmp_path, Archive(), editor, SimpleNamespace(
        parse=lambda *_, **_options: SimpleNamespace(text="Verified original text. " * 20)))
    assert saved["papers"][0]["material"] == "fulltext"
    assert "原文未取得" not in str(result["article"]["warnings"])


def test_distinct_requested_passages_survive_and_absent_section_is_disclosed(tmp_path):
    editor = Editor()
    editor.followups = [
        {"question": phrase, "tool": "id", "query": editor.ids[0], "requires_original": True,
         "passage": phrase} for phrase in ("training setup", "rare transfer", "missing section")]
    text = ("Introduction. " * 1500 + "Training\nsetup uses three seeds. " +
            "Other experiments. " * 1200 + "Rare transfer is evaluated on real images.")
    result, _ = generate(tmp_path, LiteratureAPI(), editor, SimpleNamespace(
        parse=lambda *_, **_options: SimpleNamespace(text=text)))
    excerpt = editor.evidence[0]["text"]
    assert "three seeds" in excerpt and "on real images" in excerpt
    warnings = str(result["article"]["warnings"])
    assert "missing section" in warnings and "尚未定位" in warnings
    assert "rare transfer" not in warnings and "training setup" not in warnings


def test_comparison_groups_follow_final_numbering_and_ignore_unknown_ids(tmp_path):
    class ComparingEditor(Editor):
        def chat(self, system, prompt, **kwargs):
            if "文献编辑" in system:
                return json.dumps({"selected": ["2501.00001", "2401.00001", "2001.00001"],
                                   "reading_goals": [{"arxiv_id": aid, "question_number": 1}
                                                     for aid in ("2001.00001", "2501.00001", "unknown")],
                                   "followups": []})
            if not kwargs.get("json_mode"):
                groups = json.loads(prompt.split("按问题比较：")[1].splitlines()[0])
                assert groups == [{"问题": "What is the multi-view consistency objective?", "候选文献编号": [1, 3]}]
                return "## 主要技术路线\n\n不同条件下比较 [1] 与 [3]。"
            return super().chat(system, prompt, **kwargs)

    result, _ = generate(tmp_path, LiteratureAPI(), ComparingEditor(), SimpleNamespace(
        parse=lambda *_, **_options: SimpleNamespace(text="Method and performance. " * 20)))
    assert "[1](https://arxiv.org/abs/2501.00001v2)" in result["markdown"]
    assert "[3](https://arxiv.org/abs/2001.00001v2)" in result["markdown"]


@pytest.mark.parametrize("budget", [11000, 22000, 30000])
def test_short_paper_releases_spare_space_to_longer_originals(tmp_path, budget):
    model = Editor()
    model.ids = ["2001.00001", "2501.00001", "2401.00001"]
    short = "Short paper. " * 15
    def parse(path, _folder, **_options):
        if path.parent.name.startswith("2001."):
            return SimpleNamespace(text=short)
        return SimpleNamespace(text=" ".join(f"Training prototype {i}." for i in range(1500)))

    config = AppConfig()
    config.llm.overview_text_chars = budget
    clients = SimpleNamespace(arxiv=LiteratureAPI(), parser=SimpleNamespace(parse=parse), llm=model,
                              conferences=SimpleNamespace(discover=lambda *args: ([], {})))
    path = OverviewGenerator(config, tmp_path, clients=clients).generate(direction())
    saved = json.loads(path.with_name("sources.json").read_text(encoding="utf8"))
    assert saved["overview_text_chars"] == budget
    assert model.evidence[0]["text"] == short
    assert budget - 100 < sum(len(item["text"]) for item in model.evidence) <= budget


def test_overview_text_budget_roundtrip(tmp_path):
    from fastapi.testclient import TestClient
    from paperloom.config import load_config
    from paperloom.web import create_app
    from tests.web.test_web import _full_settings_form

    config = tmp_path / "config.yaml"
    config.write_text("output_dir: run\n", encoding="utf8")
    assert load_config(config).llm.overview_text_chars == 30000
    with TestClient(create_app(config)) as client:
        form = _full_settings_form()
        form["overview_text_chars"] = "22000"
        assert client.post("/settings/config", data=form, follow_redirects=False).status_code == 303
        assert load_config(config).llm.overview_text_chars == 22000
        assert 'name="overview_text_chars"' in client.get("/settings").text
        form["overview_text_chars"] = "-1"
        assert client.post("/settings/config", data=form).status_code == 400
        assert load_config(config).llm.overview_text_chars == 22000


def excerpt(document, budget, terms=()):
    source = {"arxiv_id": "2001.00001", "text": document, "terms": terms}
    return writing_evidence([source], [], {}, text_budget=budget)[0]["text"]


@pytest.mark.parametrize("rows", [5, 120])
def test_markdown_table_keeps_metric_baseline_and_final_result_together(rows):
    body = ("Table 1: Comparison on VIEW2SPACE-v1.\n\n"
            "| Method | Multiple Choice Answering | Visual Counting |\n"
            "|--------|---------------------------|-----------------|\n"
            "|        | ACC (%)                   | MAE             |\n"
            "| Qwen3-VL-4B (baseline)            | 35.19 | 2.26 |\n"
            + "".join(f"| Other model {i:3} {' ' * 180} | 33.00 | 1.11 |\n" for i in range(rows))
            + "| Fine-tuned models (Qwen3VL-4B) | | |\n"
            "| Ours (Grounded CoT)            | 64.93 | 0.58 |\n")
    text = excerpt("Introduction. " * 500 + "\n" + body +
                   "\nWe use full-parameter optimization, without LoRA.", 1600)
    assert len(text) <= 1600 and "without LoRA" in text
    table = next(b for b in text.split("\n[…]\n") if "64.93" in b)
    assert "Table 1: Comparison on VIEW2SPACE-v1." in table
    assert "ACC (%)" in table and "baseline)|35.19|2.26|" in table
    assert "Fine-tuned models (Qwen3VL-4B)" in table and "Grounded CoT)|64.93|0.58|" in table
    assert ("仅摘录部分完整行" in table) == (rows == 120)


@pytest.mark.parametrize("caption_below", [True, False])
def test_flat_pdf_table_preserves_benchmark_page_and_training_variants(caption_below):
    caption = "Table B.2: Detailed performance of different models on CV-Bench.\n"
    table = ("Model\n2D Metrics\n3D Metrics\nAvg.\nCounting Spatial Relation Depth Distance\n"
             "GPT-4o [19]\n65.90\n85.70\n87.80\n78.20\n78.90\n"
             "Ours\nBase Model(Qwen3-VL-8B-Instruct)\n68.53\n90.92\n93.33\n88.83\n84.31\n"
             "MV-STRIDE-SFT(Full)\n73.86\n96.31\n93.17\n86.63\n86.73\n")
    document = ("[第 9 页]\nWe train using SFT on indoor scenes. " + "Background. " * 500 +
                "\n[第 20 页]\nTable B.1: MMSI-Bench.\n[第 21 页]\n" +
                (table + caption if caption_below else caption + table) +
                "Discussion of a different evaluation. " * 40)
    text = excerpt(document, 1200)
    assert "We train using SFT" in text
    block = next(b for b in text.split("\n[…]\n") if "73.86" in b)
    assert block.startswith("[第 21 页] Table B.2:") and "CV-Bench" in block and "MMSI" not in block
    assert "Counting Spatial Relation Depth Distance" in block and "Base Model" in block
    assert "SFT(Full)\n73.86\n96.31\n93.17\n86.63\n86.73" in block


def test_too_small_for_comparison_never_returns_partial_table():
    table = ("Table 3: Evaluation on held-out scenes.\n| Model | Accuracy |\n|---|---|\n"
             "| Baseline | 35.19 |\n| Ours | 64.93 |\n")
    assert not excerpt(table, 58)


def test_prioritize_uncovered_questions_only_until_the_editor_assigns_a_paper():
    questions = ["训练方式", "扫描数据", "遮挡"]
    hints = question_lookups([
        {"question_number": True, "query": "invalid"},
        {"question_number": 2, "query": "Scan data", "alternate_query": "ScanNet sources"},
        {"question_number": 3, "query": "occlusion"},
        {"question_number": 8, "query": "unknown"}], questions)
    assert set(hints) == set(questions[1:])
    pending = OverviewFollowup.from_selection([
        {"question_number": 1, "tool": "topic", "query": "training protocol"}], questions)
    search = SimpleNamespace(outcomes=[], remaining=3)
    actions = [g.assess(search, []) for g in pending]
    first = next_followup(pending, search, actions, uncovered=questions[1:], hints=hints)
    assert first["query"] == "Scan data"
    search.outcomes.append(SimpleNamespace(tool="topic", query="SCAN DATA"))
    assert next_followup(pending, search, actions, uncovered=questions[1:], hints=hints)["query"] == "occlusion"
    assert next_followup(pending, search, actions, uncovered=[], hints=hints)["query"] == "training protocol"


@pytest.mark.parametrize("initial_hints", [True, False])
def test_unassigned_question_retries_after_irrelevant_hit_and_stops_on_assignment(tmp_path, initial_hints):
    questions = ["模型怎么训练？", "不同扫描数据源的效果如何？"]
    new_id = "2512.00023"
    calls = []
    hints = [{"question_number": 1, "query": "already covered"},
             {"question_number": 2, "query": "scene source comparison",
              "alternate_query": "synthetic indoor ablation"}]

    class Archive(LiteratureAPI):
        def search_literature(self, *args, **kwargs):
            if kwargs.get("max_results") != 12:
                return super().search_literature(*args, **kwargs)
            calls.append(args[1][0][0])
            return [literature("2001.00001" if len(calls) == 1 else new_id, 2025)]

    class GapEditor(Editor):
        def chat(self, system, prompt, **kwargs):
            if "文献编辑" in system:
                selected = ["2001.00001"]
                if new_id in prompt:
                    selected.append(new_id)
                return json.dumps({"selected": selected, "followups": [],
                                   "reading_goals": [{"arxiv_id": aid, "question_number": i}
                                                     for i, aid in enumerate(selected, 1)]})
            if kwargs.get("json_mode"):
                if "围绕研究主题规划" in prompt:
                    return json.dumps({"questions": questions, "actions": [],
                                       "question_queries": hints if initial_hints else []})
                assert not initial_hints and questions[1] in prompt
                return json.dumps({"actions": hints})
            self.groups = json.loads(prompt.split("按问题比较：")[1].splitlines()[0])
            return super().chat(system, prompt, **kwargs)

    editor = GapEditor()
    result, saved = generate(tmp_path, Archive(), editor, SimpleNamespace(
        parse=lambda *_, **_options: SimpleNamespace(text="Methods and data sources. " * 20)))
    assert calls == ["scene source comparison", "synthetic indoor ablation"]
    assert editor.groups[1]["候选文献编号"] == [2]
    assert saved["writing_evidence"][1]["arxiv_id"] == new_id
    assert "尚无专门对应" not in str(result["article"]["warnings"])
    assert "表题和列名" in editor.writing
