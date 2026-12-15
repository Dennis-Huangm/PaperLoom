from copy import deepcopy
from datetime import datetime, timezone
import json
from types import SimpleNamespace

import pymupdf
import pytest
import httpx

from paperloom.profiles.direction_overview import OverviewStore, OverviewGenerator
from paperloom.config import AppConfig
from paperloom.papers.models import Paper
from paperloom.runtime.research_clients import ResearchClients
from paperloom.discovery.arxiv_client import ArxivClient, ArxivUnavailable
from paperloom.runtime.jobs.task_runtime import bind_task_hooks, TaskHooks, TaskCancelled
from tests.model_fakes import ChatModel


def direction():
    return {"id": "svg", "name": "SVG 生成", "description": "研究 SVG 生成与编辑",
            "discovery": {"positive_keywords": ["SVG"], "recommendation_count": 5},
            "references": [{"arxiv_id": "2401.00001v2"}]}


def test_overview_survives_topic_edit_and_failed_regeneration(tmp_path):
    store = OverviewStore(tmp_path)
    profile = direction()
    run = store.start(profile)
    store.publish(run, "# SVG 方向小综述\n\n旧文章", [], [])
    renamed = deepcopy(profile)
    renamed["name"] = "新的名称"
    renamed["discovery"]["recommendation_count"] = 9
    assert store.read(renamed)["stale"] is False

    changed = deepcopy(profile)
    changed["description"] = "仅研究 SVG 编辑"
    assert store.read(changed)["stale"] is True
    replacement = store.start(changed)
    store.fail(replacement, "模型暂时不可用")
    result = store.read(changed)
    assert result["status"] == "failed"
    assert "旧文章" in result["markdown"]
    assert result["stale"] is True
    assert "模型暂时不可用" in result["error"]


def literature(aid, year):
    return Paper(aid, "SVG editing " + aid, [], "A vector graphics editing method.", ["cs.CV"],
                 "cs.CV", datetime(year, 1, 1, tzinfo=timezone.utc), None,
                 f"https://arxiv.org/abs/{aid}v2", f"https://arxiv.org/pdf/{aid}v2", version=2)


class LiteratureAPI:
    def search_literature(self, *args, **kwargs):
        return [literature("2001.00001", 2020), literature("2501.00001", 2025), literature("2501.00002", 2025)]

    def get(self, aid):
        return literature(aid.removesuffix("v2"), 2024)

    def download_version(self, aid, version, destination):
        destination.parent.mkdir(parents=True, exist_ok=True)
        with pymupdf.open() as document:
            page = document.new_page()
            page.insert_text((40, 40), "SVG editing method: optimize paths and control points. " * 8)
            document.save(destination)


class OverviewModel(ChatModel):

    def chat(self, system, prompt, **kwargs):
        if kwargs.get("json_mode"):
            return json.dumps({"selected": ["2401.00001", "2001.00001", "2501.00001"],
                               "excluded_references": [], "gaps": []})
        return "## 研究对象与问题边界\n\nSVG 编辑涉及控制点优化 [1]。\n\n## 主要技术路线\n\n方法对比 [2]。"


def test_twelve_overview_references_use_one_arxiv_request(tmp_path, monkeypatch):
    ids = [f"2601.{i:05d}v{1 + i % 2}" for i in range(12)]
    requests = []
    arxiv = ArxivClient(min_interval=0)
    def feed(url):
        request = httpx.Request("GET", url)
        requested = request.url.params["id_list"].split(",")
        requests.append(requested)
        entries = "".join(f"<entry><id>https://arxiv.org/abs/{aid}</id><title>{aid}</title>"
                          "<summary>Abstract</summary><published>2026-01-01</published>"
                          "<updated>2026-01-02</updated></entry>" for aid in reversed(requested))
        return httpx.Response(200, request=request, text=f'<feed xmlns="http://www.w3.org/2005/Atom">{entries}</feed>')
    monkeypatch.setattr(arxiv.client, "get", feed)
    profile = {"references": [{"arxiv_id": aid} for aid in ids]}
    try:
        service = OverviewGenerator(AppConfig(), tmp_path, clients=SimpleNamespace(arxiv=arxiv))
        papers, _ = service._collect(profile, [])
    finally:
        arxiv.client.close()
    assert requests == [ids]
    assert [f"{p.arxiv_id}v{p.version}" for p in papers] == ids


def test_partial_reference_batch_verifies_latest_and_isolates_missing_versions(tmp_path):
    latest, pinned, missing = "2401.00001", "2401.00001v2", "2401.00002v1"
    calls = []
    def batch(ids):
        calls.append(ids)
        return [literature(latest, 2024), literature("2401.00002", 2024)]
    def single(aid):
        calls.append(aid)
        paper = literature(aid.split("v")[0], 2024)
        paper.version = 3
        return paper
    service = OverviewGenerator(AppConfig(), tmp_path, clients=SimpleNamespace(arxiv=SimpleNamespace(get_many=batch, get=single)))
    warnings = []
    papers = list(service._reference_papers([latest, pinned, missing], warnings))
    assert calls == [[pinned, missing], latest, missing]
    assert [p.version for p in papers] == [3, 2]
    assert len(warnings) == 1 and missing in warnings[0]


def test_reference_batch_outage_does_not_fan_out_into_retries(tmp_path):
    ids = ["2401.00001v2", "2401.00002v2"]
    def unavailable(requested):
        assert requested == ids
        raise ArxivUnavailable("rate limited")
    arxiv = SimpleNamespace(get_many=unavailable, get=lambda _: pytest.fail("unexpected retry"))
    service = OverviewGenerator(AppConfig(), tmp_path, clients=SimpleNamespace(arxiv=arxiv))
    warnings = []
    assert list(service._reference_papers(ids, warnings)) == []
    assert all(aid in warning for aid, warning in zip(ids, warnings, strict=True))


def test_reference_batch_http_522_stops_after_one_request(tmp_path, monkeypatch):
    ids = ["2401.00001v2", "2401.00002v2"]
    calls = []
    arxiv = ArxivClient(min_interval=0)
    def unavailable(url):
        calls.append(url)
        return httpx.Response(522, request=httpx.Request("GET", url))
    monkeypatch.setattr(arxiv.client, "get", unavailable)
    service = OverviewGenerator(AppConfig(), tmp_path, clients=SimpleNamespace(arxiv=arxiv))
    warnings = []
    try:
        assert list(service._reference_papers(ids, warnings)) == []
    finally:
        arxiv.client.close()
    assert len(calls) == 1
    assert len(warnings) == 2 and all("522" in warning for warning in warnings)


def test_writer_can_retrieve_and_cite_a_missing_foundational_paper(tmp_path):
    classic = literature("1912.01603", 2019)
    classic.title = "Dream to Control"

    class Archive(LiteratureAPI):
        def find_by_title(self, title):
            return [classic] if title == classic.title else []

    class Author(OverviewModel):
        def chat(self, system, prompt, **kwargs):
            if "文献编辑" in system:
                selected = ["1912.01603"] if classic.arxiv_id in prompt else ["2001.00001"]
                return json.dumps({"selected": selected, "gaps": []})
            if kwargs.get("json_mode"):
                return '{"actions":[]}'
            if classic.arxiv_id not in prompt:
                return json.dumps({"actions": [{"tool": "title", "query": classic.title,
                                                "reason": "查明想象训练的原始方法"}]})
            return "## 主要技术路线\n\n想象训练的原始方法见 [1]。"

    config = AppConfig()
    clients = ResearchClients(config, arxiv=Archive(), llm=Author(),
                              conferences=SimpleNamespace(discover=lambda *a: ([], {})))
    profile = direction()
    with OverviewGenerator(config, tmp_path, clients=clients) as generator:
        generator.generate(profile)
    result = OverviewStore(tmp_path / "run").read(profile)
    assert "[1](https://arxiv.org/abs/1912.01603v2)" in result["markdown"]
    assert any(row.get("query") == classic.title for row in result["article"]["search_log"])


def test_writer_reads_a_later_method_section_without_admitting_an_excluded_paper(tmp_path):
    class Author(OverviewModel):
        def chat(self, system, prompt, **kwargs):
            if "文献编辑" in system:
                return '{"selected":["2001.00001"],"gaps":[]}'
            if kwargs.get("json_mode"):
                return '{"actions":[]}'
            if "distinct verified evidence" not in prompt:
                return json.dumps({"actions": [
                    {"tool": "read", "query": "2501.00002", "reason": "尝试读取未入选的论文"},
                    {"tool": "read", "query": "2001.00001", "passage": "Appendix method", "reason": "核对具体方法"}]})
            return "## 方法\n\n附录说明了方法 [1]。"

    config = AppConfig()
    clients = ResearchClients(config, arxiv=LiteratureAPI(), llm=Author(),
        conferences=SimpleNamespace(discover=lambda *a: ([], {})), parser=SimpleNamespace(
            parse=lambda *a, **_options: SimpleNamespace(text="opening text " * 1500 + "Appendix method: distinct verified evidence")))
    with OverviewGenerator(config, tmp_path, clients=clients) as generator:
        generator.generate(direction())
    result = OverviewStore(tmp_path / "run").read(direction())
    assert "附录说明了方法" in result["markdown"]
    assert [p["arxiv_id"] for p in result["article"]["sources"]] == ["2001.00001"]


def test_failed_supplemental_selection_finishes_from_verified_evidence(tmp_path):
    class Author(OverviewModel):
        def chat(self, system, prompt, **kwargs):
            if "文献编辑" in system:
                return json.dumps({"selected": ["invented" if "1912.01603" in prompt else "2001.00001"]})
            if kwargs.get("json_mode"):
                return '{"actions":[]}'
            if "仅返回 Markdown 正文" in prompt:
                return "## 已知方法\n\n现有材料见 [1]。"
            if "重新选材" in prompt:
                return '```json\n{"actions":'
            return '{"actions":[{"tool":"id","query":"1912.01603","reason":"补查奠基工作"}]}'

    config = AppConfig()
    clients = ResearchClients(config, arxiv=LiteratureAPI(), llm=Author(),
                              conferences=SimpleNamespace(discover=lambda *a: ([], {})))
    with OverviewGenerator(config, tmp_path, clients=clients) as generator:
        generator.generate(direction())
    result = OverviewStore(tmp_path / "run").read(direction())
    assert "现有材料见 [1](https://arxiv.org/abs/2001.00001v2)" in result["markdown"]
    assert any(row.get("tool") == "重新选材" for row in result["article"]["search_log"])


def test_active_search_recovers_the_requested_revision_after_a_failed_reference_lookup(tmp_path):
    aid = "2401.00001"
    class Archive(LiteratureAPI):
        def get(self, requested):
            if requested == aid + "v2" and not getattr(self, "failed_once", False):
                self.failed_once = True
                raise LookupError("temporarily unavailable")
            return super().get(requested)

        def find_by_title(self, title):
            latest = literature(aid, 2024)
            latest.version = 3
            return [latest]

    class Author(OverviewModel):
        def chat(self, system, prompt, **kwargs):
            if "下一步补查工具" in system:
                if "围绕研究主题规划" in prompt:
                    return '{"actions":[{"tool":"title","query":"SVG editing","reason":"核实版本"}]}'
                return '{"actions":[{"tool":"id","query":"2401.00001v2","reason":"取回指定版本"}]}'
            if "文献编辑" in system:
                candidates = prompt.split("候选文献：", 1)[1].split("\n", 1)[0]
                selected = aid if aid in [row["arxiv_id"] for row in json.loads(candidates)] else "2001.00001"
                return json.dumps({"selected": [selected]})
            return "## 方法\n\n见原文 [1]。"

    config = AppConfig()
    clients = ResearchClients(config, arxiv=Archive(), llm=Author(),
                              conferences=SimpleNamespace(discover=lambda *a: ([], {})))
    with OverviewGenerator(config, tmp_path, clients=clients) as generator:
        generator.generate(direction())
    article = OverviewStore(tmp_path / "run").read(direction())["article"]
    assert [(s["arxiv_id"], s["version"]) for s in article["sources"]] == [(aid, 2)]


def test_generate_grounded_overview_and_keep_search_preferences_independent(tmp_path):
    profile = direction()
    profile["discovery"].update(lookback_days=1, mode="conference", conferences=["cvpr"])
    original = deepcopy(profile)
    config = AppConfig(output_dir="run")
    conferences = SimpleNamespace(discover=lambda *a, **kw: ([], {"cvpr": {"status": "empty"}}))
    clients = ResearchClients(config, arxiv=LiteratureAPI(), conferences=conferences, llm=OverviewModel())
    with OverviewGenerator(config, tmp_path, clients=clients) as generator:
        generator.generate(profile)
    result = OverviewStore(tmp_path / "run").read(profile)
    assert result["status"] == "ready"
    assert "[1](https://arxiv.org/abs/2401.00001v2)" in result["markdown"]
    assert "2001.00001v2" in result["markdown"]
    assert "## 参考文献" in result["markdown"]
    assert len([s for s in result["article"]["sources"] if s["material"] == "fulltext"]) == 3
    assert result["article"]["snapshot"]["reference_ids"] == ["2401.00001v2"]
    assert profile == original


def test_empty_retrieval_fails_without_inventing_an_introduction(tmp_path):
    profile = direction()
    profile["references"] = []
    config = AppConfig()
    arxiv = SimpleNamespace(search_literature=lambda *a, **kw: [])
    conferences = SimpleNamespace(discover=lambda *a, **kw: ([], {}))
    clients = ResearchClients(config, arxiv=arxiv, conferences=conferences, llm=OverviewModel())
    with OverviewGenerator(config, tmp_path, clients=clients) as generator:
        with pytest.raises(ValueError, match="材料不足"):
            generator.generate(profile)
    result = OverviewStore(tmp_path / "run").read(profile)
    assert result["status"] == "failed"
    assert result["article"] is None


def test_late_completion_is_bound_to_original_topic_and_survives_restart(tmp_path):
    profile = direction()
    store = OverviewStore(tmp_path)
    old = store.start(profile)
    changed = deepcopy(profile)
    changed["description"] = "仅研究 SVG 编辑"
    fresh = store.start(changed)
    store.publish(fresh, "# 新主题介绍", [], [])
    store.publish(old, "# 原主题介绍", [], [])
    restarted = OverviewStore(tmp_path)
    assert restarted.read(changed)["markdown"] == "# 新主题介绍"
    assert restarted.read(changed)["stale"] is False
    assert restarted.read(profile)["markdown"] == "# 原主题介绍"


def test_real_retrieval_uses_early_and_recent_scopes_and_delivers_abstract_fallback(tmp_path):
    from tests.discovery.test_arxiv_client import ATOM
    queries = []

    def respond(request):
        if request.url.path == "/api/query":
            queries.append(dict(request.url.params))
            return httpx.Response(200, text=ATOM)
        return httpx.Response(503)

    class Model(OverviewModel):
        def chat(self, system, prompt, **kwargs):
            if kwargs.get("json_mode"):
                return '{"selected":["2608.01234"],"gaps":["仅有一篇相关论文"]}'
            return super().chat(system, prompt, **kwargs)

    arxiv = ArxivClient(min_interval=0, max_retries=0)
    arxiv.client.close()
    arxiv.client = httpx.Client(transport=httpx.MockTransport(respond))
    profile = direction()
    profile["references"] = []
    config = AppConfig()
    clients = ResearchClients(config, arxiv=arxiv, llm=Model(), conferences=SimpleNamespace(
        discover=lambda *a, **kw: ([], {})))
    try:
        with OverviewGenerator(config, tmp_path, clients=clients) as generator:
            generator.generate(profile)
        result = OverviewStore(tmp_path / "run").read(profile)
        assert len(queries) == 2
        assert all(q["sortBy"] == "relevance" for q in queries)
        assert "199101010000" in queries[1]["search_query"]
        assert str(datetime.now(timezone.utc).year - 3) in queries[0]["search_query"]
        assert result["status"] == "ready"
        assert result["article"]["sources"][0]["material"] == "abstract"
        assert "材料：摘要" in result["markdown"]
        assert any("原文未取得" in row.get("result", "") for row in result["article"]["search_log"])
    finally:
        arxiv.client.close()


def test_cancelling_during_generation_preserves_previous_article(tmp_path):
    profile = direction()
    config = AppConfig()
    store = OverviewStore(tmp_path / "run")
    store.publish(store.start(profile), "# 原有文章", [], [])
    cancelled = False

    class Model(OverviewModel):
        def chat(self, *args, **kwargs):
            nonlocal cancelled
            result = super().chat(*args, **kwargs)
            if not kwargs.get("json_mode"):
                cancelled = True
            return result

    clients = ResearchClients(config, arxiv=LiteratureAPI(), llm=Model(), conferences=SimpleNamespace(
        discover=lambda *a, **kw: ([], {})))
    hooks = TaskHooks(progress=lambda *a: None, warning=lambda *a: None, is_cancelled=lambda: cancelled)
    with OverviewGenerator(config, tmp_path, clients=clients) as generator, bind_task_hooks(hooks):
        with pytest.raises(TaskCancelled):
            generator.generate(profile)
    assert store.read(profile)["markdown"] == "# 原有文章"
    assert store.read(profile)["status"] == "cancelled"


def test_uppercase_version_suffix_does_not_allow_substitution(tmp_path):
    profile = direction()
    profile["references"] = [{"arxiv_id": "2401.00001V2"}]
    config = AppConfig()
    wrong = literature("2401.00001", 2024)
    wrong.version = 3
    class Model(OverviewModel):
        def chat(self, system, prompt, **kwargs):
            return '{"selected":["2401.00001"]}' if kwargs.get("json_mode") else super().chat(system, prompt, **kwargs)

    arxiv = SimpleNamespace(get=lambda aid: wrong, search_literature=lambda *a, **kw: [],
                            download_version=LiteratureAPI().download_version)
    clients = ResearchClients(config, arxiv=arxiv, llm=Model(), conferences=SimpleNamespace(
        discover=lambda *a, **kw: ([], {})))
    with OverviewGenerator(config, tmp_path, clients=clients) as generator:
        with pytest.raises(ValueError, match="材料不足"):
            generator.generate(profile)
    assert OverviewStore(tmp_path / "run").read(profile)["article"] is None


def test_bibliography_only_response_does_not_replace_readable_article(tmp_path):
    profile = direction()
    config = AppConfig()
    store = OverviewStore(tmp_path / "run")
    store.publish(store.start(profile), "# 原有文章", [], [])

    class Model(OverviewModel):
        def chat(self, *args, **kwargs):
            return super().chat(*args, **kwargs) if kwargs.get("json_mode") else "## 参考文献\n\n[1]"

    clients = ResearchClients(config, arxiv=LiteratureAPI(), llm=Model(), conferences=SimpleNamespace(
        discover=lambda *a, **kw: ([], {})))
    with OverviewGenerator(config, tmp_path, clients=clients) as generator:
        with pytest.raises(ValueError, match="正文生成失败"):
            generator.generate(profile)
    assert store.read(profile)["markdown"] == "# 原有文章"


@pytest.mark.parametrize("outcome", ["fulltext", "rediscovered", "abstract", "missing", "error", "broad", "budget"])
def test_overview_finishes_critical_lookup_before_accepting_prose(tmp_path, outcome):
    title = "PaperBench: Evaluating AI's Ability to Replicate AI Research"
    bench = literature("2504.01848", 2025)
    bench.title = title
    queries = []
    initial_ids = ["2001.00001", "2501.00001", "2501.00002", "2401.00001", "2402.00001"]
    gap = {"question": "PaperBench 如何给论文复现打分？", "available": "只有其他基准的描述",
           "tool": "title", "query": title, "requires_original": True}

    class Archive(LiteratureAPI):
        def search_literature(self, *args, **kwargs):
            if kwargs.get("max_results") == 12:
                queries.append(("topic", args[1][0][0]))
                return []
            papers = [literature(aid, 2020 if aid.startswith("20") else 2025) for aid in initial_ids]
            if outcome == "rediscovered":
                papers.append(bench)
            return papers

        def find_by_title(self, query):
            queries.append(query)
            if outcome == "error":
                raise TimeoutError()
            return [bench] if query == "PaperBench" and outcome not in {"missing", "budget"} else []

        def download_version(self, aid, version, destination):
            if aid == bench.arxiv_id and outcome == "abstract":
                raise LookupError("PDF unavailable")
            super().download_version(aid, version, destination)

    class Author(OverviewModel):
        def chat(self, system, prompt, **kwargs):
            if "文献编辑" in system:
                selected = initial_ids.copy()
                if bench.arxiv_id in prompt.split("已执行的学术检索：")[1].splitlines()[0]:
                    selected.append(bench.arxiv_id)
                followups = [gap]
                if outcome == "broad" or bench.arxiv_id in selected:
                    followups = []
                elif outcome == "budget":
                    followups.extend(dict(gap, query=f"Missing benchmark {i}") for i in range(12))
                return json.dumps({"selected": selected, "gaps": ["跨领域泛化证据有限"],
                                   "followups": followups})
            if kwargs.get("json_mode"):
                if "围绕研究主题规划" in prompt and outcome != "broad":
                    return json.dumps({"actions": [{"tool": "title", "query": title, "reason": "寻找原始评测"}]})
                return '{"actions":[]}'
            self.last_prompt = prompt
            evidence = json.loads(prompt.split("文献材料：")[1].splitlines()[0])
            for paper in evidence:
                if paper["arxiv_id"] == bench.arxiv_id and paper["material"] == "fulltext":
                    return f"## 评测比较\n\n原文评分细节 [{paper['number']}]。"
            return "## 评测比较\n\n现有证据有限 [1]。"

    config = AppConfig()
    model = Author()
    clients = ResearchClients(config, arxiv=Archive(), llm=model,
                              conferences=SimpleNamespace(discover=lambda *args: ([], {})),
                              parser=SimpleNamespace(parse=lambda *args, **_options: SimpleNamespace(text="grading rubric " * 30)))
    with OverviewGenerator(config, tmp_path, clients=clients) as generator:
        generator.generate(direction())
    result = OverviewStore(tmp_path / "run").read(direction())
    expected_queries = [] if outcome == "broad" else [title, "PaperBench"]
    if outcome == "budget":
        # Two unsuccessful batches of three, leaving the author free to investigate.
        expected_queries.extend(["Missing benchmark 0", "Missing benchmark 1",
                                 ("topic", "Missing benchmark 0"), ("topic", "Missing benchmark 1"),
                                 "Missing benchmark 2"])
        assert "连续两轮未补充新证据" in model.last_prompt
    assert queries == expected_queries
    if outcome in {"fulltext", "rediscovered"}:
        assert "原文评分细节" in result["markdown"]
        assert result["article"]["sources"][-1]["material"] == "fulltext"
    if outcome in {"abstract", "missing", "error"}:
        status = {"abstract": "仅取得摘要", "missing": "未命中", "error": "请求未完成"}[outcome]
        assert any("PaperBench" in w and status in w for w in result["article"]["warnings"])
        assert status in model.last_prompt


def test_reselecting_new_revision_uses_its_own_original_text(tmp_path):
    aid = "2001.00001"
    reads = []

    class Archive(LiteratureAPI):
        def find_by_title(self, title):
            upgraded = literature(aid, 2020)
            upgraded.version = 3
            return [upgraded]

        def download_version(self, paper_id, version, destination):
            reads.append((paper_id, version))
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(f"material-v{version} " * 30)

    class Author(OverviewModel):
        def chat(self, system, prompt, **kwargs):
            if "文献编辑" in system:
                return json.dumps({"selected": [aid], "followups": [], "gaps": []})
            if kwargs.get("json_mode"):
                return '{"actions":[]}'
            if not getattr(self, "requested_v2", False):
                self.requested_v2 = True
                return json.dumps({"actions": [{"tool": "read", "query": aid, "reason": "read current original"}]})
            if "material-v3" not in prompt:
                return json.dumps({"actions":[{"tool":"title","query":"new revision","reason":"check revision"}]})
            evidence = json.loads(prompt.split("文献材料：")[1].splitlines()[0])
            assert evidence[0]["version"] == 3 and "material-v2" not in evidence[0]["text"]
            return "## 主要技术路线\n\n采用修订版原文的材料 [1]。"

    cfg = AppConfig()
    clients = ResearchClients(cfg, arxiv=Archive(), llm=Author(),
        conferences=SimpleNamespace(discover=lambda *args: ([], {})),
        parser=SimpleNamespace(parse=lambda path, folder, **_options: SimpleNamespace(text=path.read_text())))
    profile = direction()
    with OverviewGenerator(cfg, tmp_path, clients=clients) as generator:
        generator.generate(profile)
    result = OverviewStore(tmp_path / "run").read(profile)
    inventory = next(tmp_path.rglob("sources.json"))
    source, = json.loads(inventory.read_text(encoding="utf8"))["papers"]
    assert source["version"] == 3 and source["material"] == "fulltext" and "material-v3" in source["text"]
    assert f"{aid}v3" in result["markdown"]
    assert reads == [(aid, 2), (aid, 3)]
