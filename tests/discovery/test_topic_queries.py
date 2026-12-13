from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from paperloom.config import AppConfig
from paperloom.discovery.active_search import ActiveSearch, explore_daily
from paperloom.discovery.arxiv_client import ArxivClient, ArxivUnavailable
from paperloom.discovery.discovery import DiscoveryResult
from paperloom.discovery.topic_queries import relax_topic, topic_groups
from paperloom.papers.models import Paper


def test_topic_search_relaxes_once_preserves_scope_and_audits_both_queries(tmp_path):
    config = AppConfig()
    config.discovery.arxiv_categories = ["cs.CV"]
    config.discovery.lookback_days = 90
    now = datetime.now(timezone.utc)
    paper = Paper("2612.00001", "Vision", [], "Spatial reasoning", ["cs.CV"], "cs.CV", now, now, "", "")
    lookup = Mock(side_effect=[[], [paper]])
    search = ActiveSearch(config, SimpleNamespace(arxiv=SimpleNamespace(search_literature=lookup)),
                          tmp_path, overview=False)
    groups = [["spatial reasoning", "spatial understanding"], ["synthetic", "simulation"], ["multi-view"]]
    query = {"tool": "topic", "query": "synthetic multi-view spatial reasoning", "groups": groups, "reason": "gap"}
    search.plan = Mock(side_effect=[{"actions": [query]}, {}])
    result = DiscoveryResult()
    explore_daily(search, result, "", set())
    first, second = lookup.call_args_list
    assert first.args[1] == [*groups[:2], ["multi-view", "multi view"]]
    assert second.args[1] == [groups[0], ["synthetic", "multi-view", "simulation", "multi view"]]
    for call in (first, second):
        assert call.args[0] == ["cs.CV"] and call.kwargs["max_results"] == 12
        assert abs((now - call.kwargs["date_from"]).total_seconds() - 90 * 86400) < 10
    assert search.remaining == 8 and search.log[0]["found"] == []
    assert search.log[1]["relaxed"] and search.log[1]["groups"] == second.args[1]
    assert search.log[1]["found"] == [paper.arxiv_id]
    assert result.papers[0].discovery_routes == ["active"]


@pytest.mark.parametrize("budget,failure,expected", [(1, False, 1), (10, True, 1), (10, False, 2)])
def test_relaxation_counts_against_budget_and_does_not_repeat_failed_lookup(tmp_path, budget, failure, expected):
    lookup = Mock(side_effect=ArxivUnavailable("busy") if failure else None, return_value=[])
    search = ActiveSearch(AppConfig(), SimpleNamespace(arxiv=SimpleNamespace(search_literature=lookup)),
                          tmp_path, overview=False)
    search.remaining = budget
    action = {"tool": "topic", "query": "cross-view consistency VLM", "reason": "missing studies"}
    search.plan = Mock(return_value={"actions": [action, action]})
    explore_daily(search, DiscoveryResult(), "", set())
    assert lookup.call_count == expected and search.remaining == budget - expected
    assert len(search.log) == expected
    assert ("error" in search.log[0]) == failure


def test_topic_groups_only_use_valid_terms_and_confirmed_aliases():
    scope = AppConfig().discovery
    scope.search_plan = {"conditions": [
        {"kind": "topic", "confirmed": True, "aliases": ["depth", "range estimation"]},
        {"kind": "topic", "confirmed": False, "aliases": ["depth", "unconfirmed"]},
        {"kind": "exclude", "confirmed": True, "aliases": ["depth", "excluded"]},
    ]}
    assert topic_groups("depth reasoning", [["depth"], ["reasoning"]], scope) == [
        ["depth", "range estimation"], ["reasoning"]]
    assert topic_groups("depth reasoning", [['all:"bypass"']], scope) == [["depth reasoning"]]
    assert not topic_groups('cat:cs.CV', None, scope)
    for q in ("synthetic multi-view spatial reasoning", "geometry-grounded VLM depth occlusion reasoning",
              "cross-view consistency VLM", "spatial reasoning data synthesis", "visual perspective taking VLMs"):
        assert len(topic_groups(q, None, scope)) >= 2


@pytest.mark.parametrize("body", [
    '<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>https://arxiv.org/api/errors#bad</id>'
    '<title>Error</title></entry></feed>',
    '<feed xmlns="http://www.w3.org/2005/Atom"><entry/></feed>',
    '<html>busy</html>',
])
def test_invalid_success_response_never_relaxes_topic(tmp_path, monkeypatch, body):
    client = ArxivClient()
    response = httpx.Response(200, request=httpx.Request("GET", "https://example.org"), text=body)
    lookup = Mock(return_value=response)
    monkeypatch.setattr(client, "_get", lookup)
    search = ActiveSearch(AppConfig(), SimpleNamespace(arxiv=client), tmp_path, overview=False)
    action = {"tool": "topic", "query": "visual reasoning", "reason": "gap"}
    search.plan = Mock(side_effect=[{"actions": [action]}, {}])
    with client.client:
        explore_daily(search, DiscoveryResult(), "", set())
    assert lookup.call_count == 1 and search.remaining == 9
    assert search.log[0]["error"] == "ArxivUnavailable"


def test_relaxation_preserves_aliases_even_when_groups_are_full():
    synonyms = ["visual reasoning", "spatial inference", "geometry", "perspective"]
    for group in relax_topic([synonyms]):
        assert set(synonyms[1:]) <= set(group) and len(group) <= 4
    other = ["robot", "robotics", "navigation", "mapping"]
    _, alternatives = relax_topic([["VLM"], synonyms, other])
    assert len(alternatives) <= 4
    assert set(synonyms) <= set(alternatives) or set(other) <= set(alternatives)


def test_graph_queries_deduplicate_by_effective_id_without_merging_tools(tmp_path):
    search = ActiveSearch(AppConfig(), SimpleNamespace(), tmp_path, overview=False)
    search.lookup_papers = Mock(return_value=[])
    action = {"tool": "citations", "query": "2612.00001", "reason": "gap"}
    search.execute({"actions": [action, {**action, "query": "2612.00001v2", "year": 2026},
                                {**action, "tool": "references"}]}, limit=3)
    assert search.lookup_papers.call_count == 2 and search.remaining == 8
    assert [r["tool"] for r in search.log] == ["citations", "references"]
