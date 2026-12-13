from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from paperloom.config import AppConfig
from paperloom.papers.feedback import FeedbackStore
from paperloom.papers.library import PaperLibraryStore
from paperloom.papers.models import Paper
from paperloom.discovery.pipeline import DailyPipeline
from paperloom.profiles.profiles import ProfileManager
from paperloom.discovery.ranker import rank_papers, finish_explanation
from paperloom.papers.reading_state import ReadingConflict
from paperloom.utils import read_json, write_json
from paperloom.web import create_app


def paper(aid="2407.05600", title="Medical Image Segmentation"):
    now = datetime.now(timezone.utc)
    return Paper(aid, title, [], "A medical segmentation benchmark.", ["cs.AI"], "cs.AI",
                 now, now, f"https://arxiv.org/abs/{aid}", f"https://arxiv.org/pdf/{aid}")


def test_paper_only_does_not_teach_or_block_related_papers(tmp_path):
    store = FeedbackStore(tmp_path, "a")
    store.set(paper().to_dict(), "not_relevant")
    other = paper("2407.05601")
    other.feedback_score = -2
    store.apply([other])
    assert store.blocks(paper()) and not store.blocks(other)
    assert other.feedback_score == 0 and store.learned_terms() == {}


def test_scoring_and_blocking_can_share_one_preference_snapshot(tmp_path):
    store = FeedbackStore(tmp_path, "a")
    snapshot = store.state.snapshot()
    store.set(paper().to_dict(), "not_relevant", scope="topic", terms=["medical"])
    candidate = paper("2407.05601")
    store.apply([candidate], snapshot["library"], feedback_entries=snapshot["feedback"])
    assert candidate.feedback_score == 0
    assert store.block_reasons(candidate, snapshot["feedback"]) == []
    assert store.blocks(candidate)


def test_explicit_topics_have_word_boundaries_and_legacy_rules_remain(tmp_path):
    store = FeedbackStore(tmp_path, "a")
    store.set(paper().to_dict(), "not_relevant", scope="topic", terms=["medical segmentation"])
    blocked = paper("2407.05601")
    assert store.block_reasons(blocked)[0]["terms"] == ["medical segmentation"]
    blocked.abstract = "A biomedical segmentation benchmark"
    blocked.title = "Benchmark"
    assert not store.blocks(blocked)
    write_json(tmp_path / "feedback-old.json", {"2407.05600": {"arxiv_id": "2407.05600", "verdict": "not_relevant", "terms": ["medical image"]}})
    assert FeedbackStore(tmp_path, "old").blocks(paper("2407.05601"))


@pytest.mark.parametrize("terms", [[], ["x"], ["a" * 81], [str(n) + "term" for n in range(11)]])
def test_invalid_topic_rules_are_not_saved(tmp_path, terms):
    store = FeedbackStore(tmp_path, "a")
    with pytest.raises(ValueError):
        store.set(paper().to_dict(), "not_relevant", scope="topic", terms=terms)
    assert store.all() == {}


def test_undo_restores_collection_notes_and_rejects_stale_token(tmp_path):
    library = PaperLibraryStore(tmp_path, "a")
    library.add({"paper": paper().to_dict()}, "A")
    store = FeedbackStore(tmp_path, "a")
    store.state.update_reading(paper().arxiv_id, status="read", notes="My notes", tags=["method"],
                               read_version=1, expected_updated_at="")
    first = store.set(paper().to_dict(), "not_relevant")
    second = store.set(paper().to_dict(), "not_relevant", scope="topic", terms=["medical"])
    with pytest.raises(ReadingConflict):
        store.state.undo_feedback(paper().arxiv_id, first["updated_at"])
    assert not library.all()
    assert store.state.undo_feedback(paper().arxiv_id, second["updated_at"])
    assert library.all()[paper().arxiv_id]["paper"]["version"] == 1
    assert store.state.snapshot()["reading"][paper().arxiv_id]["notes"] == "My notes"
    third = store.set(paper().to_dict(), "not_relevant")
    newer = paper(); newer.version = 3
    library.add({"paper": newer.to_dict()}, "A")
    with pytest.raises(ReadingConflict):
        store.state.undo_feedback(paper().arxiv_id, third["updated_at"])
    assert library.all()[paper().arxiv_id]["paper"]["version"] == 3


def test_ranking_explanation_matches_actual_score_and_roundtrips():
    config = AppConfig()
    config.discovery.positive_keywords = ["medical"]
    config.discovery.negative_keywords = ["benchmark"]
    value = paper()
    rank_papers([value], config.discovery, config.ranking)
    value.llm_score = 8
    finish_explanation(value)
    explanation = value.ranking_explanation
    assert round(sum(explanation["components"].values()), 4) == value.lexical_score
    assert explanation["final_score"] == value.final_score
    assert explanation["positive_keywords"] == ["medical"]
    assert Paper.from_dict(value.to_dict()).ranking_explanation == explanation


def test_pipeline_audit_preserves_filtered_papers_and_independent_runs(tmp_path, monkeypatch):
    config = AppConfig(output_dir=str(tmp_path), profile_id="a")
    config.discovery.minimum_concept_groups = 0
    config.discovery.min_score = -100
    config.discovery.prefilter_count = 1
    config.ranking.llm_rerank = False
    pipeline = DailyPipeline(config, tmp_path, clients=SimpleNamespace(llm=SimpleNamespace(enabled=False)))
    excluded = paper()
    FeedbackStore(tmp_path, "a").set(excluded.to_dict(), "not_relevant")
    values = [excluded, paper("2407.05601"), paper("2407.05602")]
    monkeypatch.setattr(pipeline, "_discover_papers", lambda *a, **kw: values)
    directory = tmp_path / "2026-09-24"; directory.mkdir()
    candidates = pipeline._rank_candidates(directory, False)
    selected, _, _ = pipeline._select_candidates(candidates, False)
    pipeline._save_selection_audit(directory, candidates, selected)
    pipeline._save_selection_audit(directory, candidates, selected)
    files = list(directory.glob("selection-a-*.json"))
    assert len(files) == 2
    audit = read_json(files[0])
    assert len(audit["items"]) == 3
    assert sum(bool(i.get("selected")) for i in audit["items"]) == 1
    assert {r["reason"] for i in audit["items"] for r in i["reasons"]} == {"已排除此论文", "超出预筛数量"}


@pytest.mark.parametrize("outage", [True, False])
def test_arxiv_audit_keeps_failed_queries_and_counts_only_unblocked_matches(tmp_path, outage):
    from paperloom.discovery.discovery import DiscoveryError

    config = AppConfig(output_dir=str(tmp_path), profile_id="a")
    config.discovery.provider = "arxiv"
    config.discovery.prefilter_count = 1
    config.discovery.search_plan = {"version": 2, "conditions": [
        {"kind": "topic", "aliases": ["medical segmentation"], "confirmed": True}],
        "branches": [{"id": "core", "groups": [["medical segmentation"], ["clinical trials"]]}]}
    original = paper()
    FeedbackStore(tmp_path, "a").set(original.to_dict(), "not_relevant", scope="paper")
    def search(*args, query_groups):
        if outage:
            raise TimeoutError("private-provider-detail")
        return [original] if len(query_groups) == 2 else [paper("2407.05601")]
    clients = SimpleNamespace(arxiv=SimpleNamespace(search=search), alphaxiv=None, llm=SimpleNamespace(enabled=False))
    pipeline = DailyPipeline(config, tmp_path, clients=clients)
    if outage:
        with pytest.raises(DiscoveryError):
            pipeline._rank_candidates(tmp_path, False)
    else:
        candidates = pipeline._rank_candidates(tmp_path, False)
        assert [p.arxiv_id for p in candidates] == ["2407.05601"]
        pipeline._save_selection_audit(tmp_path, candidates, candidates)
    audit = read_json(next(tmp_path.glob("selection-a-*.json")))
    queries = audit["arxiv_queries"]
    if outage:
        assert list(queries) == ["arxiv:core"] and queries["arxiv:core"]["status"] == "failed"
        assert "private-provider-detail" not in str(queries)
    else:
        assert queries["arxiv:core"]["added"] == 0 and queries["arxiv:relax"]["added"] == 1
        assert any(i["paper"]["arxiv_id"] == original.arxiv_id and i["reasons"] for i in audit["items"])


def test_feedback_explains_base_queries_even_without_llm(tmp_path):
    from paperloom.config import load_config
    from paperloom.discovery.discovery import DiscoveryResult

    config = tmp_path / "config.yaml"
    config.write_text("output_dir: run\ndiscovery:\n  interest_description: alpha\n", encoding="utf-8")
    app = create_app(config)
    pipeline = DailyPipeline(load_config(config), tmp_path, clients=SimpleNamespace())
    pipeline._discovery_result = DiscoveryResult(sources={
        "arxiv:core": {"status": "ok", "count": 0, "added": 0, "groups": [["3D synthetic data"]]},
        "arxiv:relax": {"status": "failed", "error": "HTTP 429", "groups": [["spatial reasoning"]]},
        "arxiv:expand": {"status": "ok", "count": 3, "added": 2,
                         "groups": [["3D", "synthetic"], ["spatial reasoning"]]},
        "arxiv": {"status": "ok", "count": 3},
    })
    directory = tmp_path / "run/2026-09-24"
    directory.mkdir(parents=True, exist_ok=True)
    pipeline._save_selection_audit(directory, [], [])
    with TestClient(app) as client:
        page = client.get("/feedback").text
        assert "查看 arXiv 基础检索" in page and "扩展主题短语" in page
        assert "取回 3 篇，新增 2 篇" in page
        assert "请求失败（HTTP 429）" in page
        assert "(3D OR synthetic) AND (spatial reasoning)" in page


def test_feedback_ui_api_scope_undo_and_readonly_history(tmp_path, monkeypatch):
    config = tmp_path / "config.yaml"
    config.write_text("output_dir: run\ndiscovery:\n  interest_description: alpha\n", encoding="utf-8")
    app = create_app(config)
    output = tmp_path / "run"
    write_json(output / "2026-09-24/recommendations-alpha.json", [{"paper": paper().to_dict(), "verified": {}}])
    monkeypatch.setattr("paperloom.discovery.abstracts.localize_abstracts", lambda *a, **kw: None)
    with TestClient(app) as client:
        data = {"arxiv_id": paper().arxiv_id, "profile_id": "alpha", "verdict": "not_relevant"}
        assert client.post("/api/feedback", data={**data, "scope": "topic"}).status_code == 400
        for scope in (None, "paper"):
            response = client.post("/api/feedback", data=data if scope is None else {**data, "scope": scope})
            assert response.status_code == 400
        assert FeedbackStore(output, "alpha").all() == {}
        # Previously saved paper exclusions remain visible and reversible.
        legacy = FeedbackStore(output, "alpha").set(paper().to_dict(), "not_relevant")
        assert "历史单篇排除" in client.get("/feedback").text
        assert client.post("/api/feedback/undo", data={"arxiv_id": paper().arxiv_id,
            "expected_updated_at": legacy["updated_at"]}).status_code == 200
        feedback = client.post("/api/feedback", data={**data, "scope": "topic", "terms": "medical"}).json()["feedback"]
        assert feedback["scope"] == "topic"
        dashboard = client.get("/").text
        assert "反馈与筛选记录" in dashboard
        assert "仅排除此论文" not in dashboard
        assert 'id="inspector-negative-button"' not in dashboard
        assert "加入文献库" in dashboard
        undo = {"arxiv_id": paper().arxiv_id, "profile_id": "alpha", "expected_updated_at": feedback["updated_at"]}
        assert client.post("/api/feedback/undo", data={**undo, "expected_updated_at": "stale"}).status_code == 409
        assert client.post("/api/feedback/undo", data=undo).status_code == 200
        assert client.post("/api/feedback/undo", data=undo).status_code == 409
        assert client.get("/feedback?audit=../../config.yaml").status_code == 404
        ProfileManager(tmp_path).save({"id": "beta", "name": "Beta"})
        ProfileManager(tmp_path).activate("beta")
        assert client.post("/api/feedback/undo", data=undo).status_code == 409


def test_dashboard_shows_only_published_agent_contributions_and_scoring(tmp_path, monkeypatch):
    from paperloom.config import load_config
    from paperloom.papers.storage import published_selection

    config = tmp_path / "config.yaml"
    config.write_text("output_dir: run\ndiscovery:\n  interest_description: alpha\n", encoding="utf-8")
    app = create_app(config)
    pipeline = DailyPipeline(load_config(config), tmp_path, clients=SimpleNamespace())
    day = tmp_path / "run/2026-09-24"
    day.mkdir(parents=True, exist_ok=True)
    active, overlap = paper(), paper("2407.05601")
    active.discovery_routes = ["active"]
    overlap.discovery_routes = ["base"]
    chosen = [active, overlap]
    pipeline._search_log = [
        {"tool": "topic", "query": "medical", "reason": "<script>gap</script>",
         "found": [active.arxiv_id, overlap.arxiv_id, "1801.00001"]},
        {"tool": "citations", "query": "2407.05602", "found": [active.arxiv_id]},
        {"tool": "references", "query": "2407.05603", "error": "HTTP 429"},
    ]
    pipeline._scoring = dict(batches=16, workers=3, retries=1, seconds=35.2, throttled=True)
    selection_id = pipeline._save_selection_audit(day, chosen, chosen)
    rows = [{"paper": p.to_dict(), "profile_id": "alpha", "verified": {}} for p in chosen]
    assert published_selection(day, "alpha", rows)["search_log"] == pipeline._search_log
    pipeline._search_log = [{"tool": "topic", "query": "unpublished"}]
    pipeline._save_selection_audit(day, chosen, chosen)
    assert not published_selection(day, "alpha", rows)
    for r in rows:
        r["selection_id"] = selection_id
    write_json(day / "recommendations-alpha.json", rows)
    monkeypatch.setattr("paperloom.discovery.abstracts.localize_abstracts", lambda *a, **kw: None)
    with TestClient(app) as client:
        body = client.get("/").text
        assert "Agent 主动补查" in body and "独立入选 1 篇" in body
        assert "新增 1 篇候选" in body and "命中最终推荐 2 篇" in body
        assert "HTTP 429" in body and "unpublished" not in body
        assert "16 批" in body and "35.2 秒" in body and "补评 1 批" in body
        assert "&lt;script&gt;gap" in body and "<script>gap" not in body
        write_json(day / "recommendations-alpha.json", rows[1:])
        cleared = client.get("/").text
        assert "已清除部分论文" in cleared and "独立入选 0 篇" in cleared
        assert "新增 1 篇候选" in cleared and "命中最终推荐 1 篇" in cleared
        assert "独立入选 1 篇" in client.get(f"/feedback?audit={day.name}/selection-alpha-{selection_id}.json").text


def test_legacy_selection_requires_unique_final_score_match_across_all_runs(tmp_path):
    from paperloom.papers.storage import published_selection, write_selection_audit
    chosen = paper().to_dict()
    rows = [{"paper": chosen}]
    for i in range(12):
        selected = {**chosen, "final_score": chosen["final_score"] + i}
        write_selection_audit(tmp_path, "alpha", datetime.now(timezone.utc),
                              [{"paper": selected, "selected": True}], [{"query": str(i)}], {}, {})
    assert published_selection(tmp_path, "alpha", rows)["search_log"] == [{"query": "0"}]
