from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
import httpx

from paperloom.config import DiscoveryConfig
from paperloom.discovery.discovery import DiscoveryService
from paperloom.papers.models import Paper


def paper(aid="2609.00001", title="World models for robots", abstract="Robot control with world models."):
    now = datetime.now(timezone.utc)
    return Paper(aid, title, [], abstract, ["cs.RO"], "cs.RO", now, now,
                 f"https://arxiv.org/abs/{aid}", f"https://arxiv.org/pdf/{aid}")


def test_structured_queries_reserve_core_budget_and_merge_sources(tmp_path):
    calls = []
    def search(categories, days, limit, terms=None, *, query_groups=None):
        calls.append((limit, query_groups))
        return [paper()]
    config = DiscoveryConfig(provider="arxiv", arxiv_categories=["cs.RO"], max_candidates=10, search_plan={"version": 2, "branches": [
        {"id": "core", "label": "核心主题", "groups": [["world model", "world models"]]},
        {"id": "context", "label": "应用场景", "groups": [["world model"], ["robot"]]},
        {"id": "adjacent", "label": "相邻方法", "groups": [["world model"], ["planning"]]},
    ]})
    service = DiscoveryService(config, SimpleNamespace(search=search), SimpleNamespace(enabled=False), tmp_path)
    result = service.discover()
    assert [c[0] for c in calls] == [5, 3, 2]
    assert calls[1][1] == [["world model"], ["robot"]]
    assert len(result.papers) == 1
    assert set(result.papers[0].discovery_routes) == {"base", "base:core", "base:context", "base:adjacent"}
    assert result.sources["arxiv:core"]["limit"] == 5


def sparse_plan():
    groups = [["3D synthetic data", "synthetic 3D spatial VQA"], ["spatial reasoning"]]
    topics = [*groups[0], *groups[1], "3D", "synthetic"]
    conditions = [{"kind": "topic", "confirmed": True, "aliases": [t]} for t in topics]
    conditions.extend([
        {"kind": "topic", "confirmed": False, "aliases": ["spatial VQA"]},
        {"kind": "exclude", "confirmed": True, "aliases": ["data"]},
    ])
    return DiscoveryConfig(provider="arxiv", arxiv_categories=["cs.RO"], lookback_days=365,
                           max_candidates=12, prefilter_count=2,
                           search_plan={"version": 2, "conditions": conditions, "branches": [
                               {"id": "core", "groups": groups},
                               {"id": "context", "groups": [["spatial reasoning"], ["ScanNet"]]},
                           ]})


def test_empty_branches_expand_confirmed_phrases_without_model_or_profile_edits(tmp_path):
    cfg = sparse_plan()
    before = deepcopy(cfg)
    search = Mock(side_effect=[[], [], [paper(), paper("2609.00002")]])
    result = DiscoveryService(cfg, SimpleNamespace(search=search), None, tmp_path).discover()
    assert len(result.papers) == 2 and cfg == before
    assert search.call_count == 3
    assert all(c.args[:2] == (["cs.RO"], 365) for c in search.call_args_list)
    first, second = search.call_args.kwargs["query_groups"]
    assert set(first) == {"3D synthetic data", "synthetic 3D spatial VQA", "3D", "synthetic"}
    assert second == ["spatial reasoning"]
    assert result.sources["arxiv:expand"]["added"] == 2
    assert result.sources["arxiv:core"]["count"] == 0
    assert result.papers[0].discovery_routes == ["base", "base:expand"]


def test_relax_after_duplicates_exclusions_and_invalid_dates_respects_remaining_budget(tmp_path):
    cfg = sparse_plan()
    cfg.max_candidates = 6
    stale = paper("2609.00003")
    stale.published -= timedelta(days=370)
    search = Mock(side_effect=[[paper(), stale], [paper()], [paper("2609.00002")], [paper("2609.00004")]])
    result = DiscoveryService(cfg, SimpleNamespace(search=search), None, tmp_path).discover({"2609.00001v2"})
    assert search.call_count == 4
    assert search.call_args.kwargs["query_groups"] == [["spatial reasoning"]]
    assert search.call_args.args[2] == 2
    assert result.sources["arxiv:relax"]["added"] == 1
    assert result.sources["arxiv"]["count"] <= cfg.max_candidates
    assert result.rejected_dates == 1


@pytest.mark.parametrize("reason", ["enough", "manual", "budget", "outage"])
def test_arxiv_does_not_widen_unnecessarily(tmp_path, reason):
    cfg = sparse_plan()
    responses = [[paper()], []]
    if reason == "manual":
        cfg.search_plan["branches_user_edited"] = True
    if reason == "budget":
        cfg.max_candidates = 2
        responses[1] = [paper()]
    if reason == "enough":
        responses[1] = [paper("2609.00002")]
    if reason == "outage":
        responses[1] = TimeoutError()
    search = Mock(side_effect=responses)
    result = DiscoveryService(cfg, SimpleNamespace(search=search), None, tmp_path).discover()
    assert search.call_count == 2 and result.papers


def test_failed_expansion_retains_base_results_and_stops_on_transport_failure(tmp_path):
    cfg = sparse_plan()
    search = Mock(side_effect=[[paper()], [], TimeoutError("unavailable")])
    result = DiscoveryService(cfg, SimpleNamespace(search=search), None, tmp_path).discover()
    assert search.call_count == 3
    assert result.sources["arxiv:expand"]["status"] == "failed"
    assert result.sources["arxiv"]["status"] == "partial"
    assert len(result.papers) == 1


@pytest.mark.parametrize("budget, expected", [(1, [1]), (2, [1, 1]), (3, [2, 1])])
def test_small_budgets_never_issue_zero_limit_requests(tmp_path, budget, expected):
    limits = []
    def search(*args, **kw):
        limits.append(args[2])
        return []
    branches = [{"id": name, "groups": [["world model"]]} for name in ("core", "context", "adjacent")]
    cfg = DiscoveryConfig(provider="arxiv", max_candidates=budget, search_plan={"version": 2, "branches": branches})
    DiscoveryService(cfg, SimpleNamespace(search=search), SimpleNamespace(enabled=False), tmp_path).discover()
    assert limits == expected


@pytest.mark.parametrize("body", [
    "<html>access denied</html>",
    "<feed",
    '<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Error</title></entry></feed>',
    '<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Missing dates</title></entry></feed>',
])
def test_arxiv_malformed_responses_are_not_confirmed_misses(tmp_path, monkeypatch, body):
    from paperloom.discovery.arxiv_client import ArxivClient
    from paperloom.discovery.discovery import DiscoveryError

    client = ArxivClient()
    query = Mock(return_value=httpx.Response(200, request=httpx.Request("GET", "https://export.arxiv.org"), text=body))
    monkeypatch.setattr(client, "_get", query)
    with client.client, pytest.raises(DiscoveryError) as failure:
        DiscoveryService(sparse_plan(), client, None, tmp_path).discover()
    assert query.call_count == 1
    assert failure.value.discovery_result.sources["arxiv:context"]["status"] == "skipped"


def test_recall_never_repeats_existing_branch_or_uses_raw_syntax():
    from paperloom.profiles.profile_plan import recall_branches
    plan = sparse_plan().search_plan
    plan["branches"][1]["groups"] = [["spatial reasoning"]]
    plan["conditions"].append({"kind": "topic", "confirmed": True, "aliases": ["cat:cs.AI"]})
    assert [branch["id"] for branch in recall_branches(plan)] == ["expand"]
    plan["branches"][0]["groups"] = [["spatial reasoning"]]
    assert recall_branches(plan) == []


def test_recall_uses_confirmed_aliases_without_weakening_the_anchor():
    from paperloom.profiles.profile_plan import recall_branches
    plan = sparse_plan().search_plan
    plan["branches"][0]["groups"][0].append("synthetic scene generation with robots")
    plan["conditions"].append({"kind": "topic", "confirmed": True, "aliases": ["scene generation with robots"]})
    plan["conditions"][0]["aliases"].extend(["simulated scenes", "reasoning", "cat:cs.AI"])
    first, anchor = recall_branches(plan)[0]["groups"]
    assert "simulated scenes" in first
    assert "reasoning" not in first and "cat:cs.AI" not in first and "scene generation with robots" not in first
    assert anchor == ["spatial reasoning"]


def test_single_core_uses_only_explicit_single_word_aliases():
    from paperloom.profiles.profile_plan import recall_branches
    plan = sparse_plan().search_plan
    plan["branches"] = [{"id": "core", "groups": [["3D synthetic data"]]}]
    assert recall_branches(plan) == []
    plan["conditions"][0]["aliases"].extend(["3D", "synthetic", "AI"])
    assert recall_branches(plan)[0]["groups"] == [["3D synthetic data", "3D", "synthetic"]]


def test_arxiv_compiles_grouped_literals_and_rejects_raw_query_syntax():
    from paperloom.discovery.arxiv_client import ArxivClient
    queries = []
    def respond(request):
        queries.append(request.url.params["search_query"])
        return httpx.Response(200, text='<feed xmlns="http://www.w3.org/2005/Atom"/>')
    client = ArxivClient(min_interval=0)
    client.client.close()
    client.client = httpx.Client(transport=httpx.MockTransport(respond))
    try:
        client.search(["cs.RO"], 2, 10, query_groups=[["world model", "world models"], ["robot"]])
        assert '((all:"world model" OR all:"world models") AND (all:"robot"))' in queries[0]
        with pytest.raises(ValueError):
            client.search(["cs.RO"], 2, 10, query_groups=[['robot" OR all:*']])
        assert len(queries) == 1
    finally:
        client.client.close()


@pytest.mark.parametrize("abstract_length", [40, 4000])
def test_model_batches_isolate_failures_and_preserve_global_order(abstract_length):
    import json
    from paperloom.config import AppConfig
    from paperloom.discovery.plan_selection import evaluate_plan

    cfg = AppConfig()
    cfg.discovery.search_plan = {"version": 2, "conditions": [
        {"id": "robot", "kind": "required", "text": "robot", "confirmed": True}]}
    candidates = [paper(f"2611.{i:05}", abstract="robot" + "a" * (abstract_length - 5)) for i in range(46)]
    calls = []

    def chat(system, prompt, **kwargs):
        batch = json.loads(prompt.split("数据：")[-1])["papers"]
        calls.append([p["id"] for p in batch])
        assert len(batch) <= 20 and len(prompt) <= 32000
        if len(calls) == 2:
            raise RuntimeError("batch failed")
        return json.dumps({"papers": [{"id": p["id"], "score": 9 if p is batch[-1] else 7,
                            "conditions": [{"id": "robot", "verdict": "satisfied", "quote": "robot"}]}
                            for p in batch]})

    accepted, rejected = evaluate_plan(candidates, cfg, SimpleNamespace(enabled=True, chat=chat))
    assert len(calls) >= 3
    assert [aid for batch in calls for aid in batch] == [p.arxiv_id for p in candidates]
    assert {r["paper"]["arxiv_id"] for r in rejected} == set(calls[1])
    assert all("batch failed" in r["paper"]["ranking_explanation"]["condition_error"] for r in rejected)
    assert len(accepted) + len(rejected) == len(candidates)
    assert [p.llm_score for p in accepted] == sorted([p.llm_score for p in accepted], reverse=True)
