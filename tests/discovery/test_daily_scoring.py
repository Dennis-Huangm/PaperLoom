from datetime import datetime, timezone
import json
import re
from threading import Barrier, Event, Lock, get_ident
from types import SimpleNamespace

import pytest

from paperloom.config import AppConfig, LLMConfig
from paperloom.discovery.pipeline import DailyPipeline
from paperloom.discovery.plan_selection import evaluate_plan
from paperloom.papers.models import Paper
from paperloom.runtime.jobs.task_runtime import TaskCancelled, TaskHooks, bind_task_hooks, task_progress_span
from paperloom.runtime.model_access.model_budget import current_model_budget, model_request_budget
from paperloom.runtime.model_access.scoring import daily_scoring, score_batches, scoring_rate_limited


def candidates(n):
    now = datetime.now(timezone.utc)
    return [Paper(f"2612.{i:05}", "Vision", [], "image " * 650, ["cs.AI"], "cs.AI", now, now, "", "")
            for i in range(n)]


@pytest.mark.parametrize("plan", [True, False])
def test_daily_scoring_parallel_matches_ids_preserves_progress_and_budget(tmp_path, monkeypatch, plan):
    cfg = AppConfig(output_dir=str(tmp_path))
    if plan:
        cfg.discovery.search_plan = {"version": 2}
    papers = candidates(48)
    gate = Barrier(5, timeout=5)
    lock = Lock()
    calls, progress = [], []
    main_thread = get_ident()

    def chat(system, prompt, **kwargs):
        ids = ([p["id"] for p in json.loads(prompt.split("数据：")[-1])["papers"]] if plan
               else re.findall(r"(?m)^ID: (\S+)", prompt))
        current_model_budget().reserve()
        with lock:
            calls.append(ids)
            idx = len(calls)
        if idx <= 5:
            gate.wait()
        rows = [{"id": aid, "score": 8, "reason": aid} for aid in reversed(ids)]
        return json.dumps({"papers": rows})

    llm = SimpleNamespace(chat=chat, enabled=True)
    pipeline = DailyPipeline(cfg, tmp_path, clients=SimpleNamespace(llm=llm))
    monkeypatch.setattr(pipeline, "_discover_papers", lambda *args, **kw: papers)
    hooks = TaskHooks(lambda _, pct: progress.append((get_ident(), pct)), lambda *a: None, lambda: False)
    with bind_task_hooks(hooks), model_request_budget(48) as budget:
        ranked = pipeline._rank_candidates(tmp_path, demo=False)
    assert len(ranked) == 48 and all(p.llm_score == 8 and p.recommendation_reason == p.arxiv_id for p in ranked)
    assert len(calls) == budget.used == pipeline._scoring["batches"] > 3
    assert pipeline._scoring["workers"] == 5 and not pipeline._scoring["throttled"]
    assert {tid for tid, _ in progress} == {main_thread}
    assert progress == sorted(progress)


def test_parallel_omission_retried_only_once_and_failure_isolated():
    cfg = AppConfig()
    papers = candidates(36)
    calls = []
    def chat(system, prompt, **kwargs):
        ids = [p["id"] for p in json.loads(prompt.split("数据：")[-1])["papers"]]
        calls.append(ids)
        if papers[0].arxiv_id in ids and len(ids) > 1:
            ids = ids[1:]
        if papers[-1].arxiv_id in ids:
            raise ValueError("bad batch")
        return json.dumps({"papers": [{"id": aid, "score": 8} for aid in ids]})

    with daily_scoring(3) as stats:
        evaluate_plan(papers, cfg, SimpleNamespace(enabled=True, chat=chat))
    assert calls[-1] == [papers[0].arxiv_id] and stats["retries"] == 1
    assert papers[0].llm_score == 8 and papers[-1].llm_score is None
    assert "bad batch" in papers[-1].ranking_explanation["condition_error"]
    assert sum(papers[-1].arxiv_id in ids for ids in calls) == 1


def test_throttled_scoring_drains_inflight_then_serializes_pending_and_retries():
    gate = Barrier(2, timeout=5)
    limited = Event()
    first_done = Event()
    order = []

    def score(i):
        order.append(i)
        if i < 2:
            gate.wait()
        if i == 0:
            scoring_rate_limited()
            limited.set()
            assert first_done.wait(5)
        elif i == 1:
            assert limited.wait(5)
            first_done.set()
        return i

    with daily_scoring(2) as stats:
        assert score_batches(list(range(6)), score, "评估", 6) == list(range(6))
        assert score_batches([6, 7], score, "补评", 2, retry=True) == [6, 7]
    assert stats["throttled"] and order[2:] == list(range(2, 8))


def test_cancel_prevents_launching_pending_batches():
    stopped = Event()
    calls = []
    def score(i):
        calls.append(i)
        stopped.set()
    hooks = TaskHooks(lambda *a: None, lambda *a: None, stopped.is_set)
    with bind_task_hooks(hooks), task_progress_span(0, 100), daily_scoring(2), pytest.raises(TaskCancelled):
        score_batches(list(range(16)), score, "评估", 48)
    assert 1 <= len(calls) <= 2


@pytest.mark.parametrize("workers", [0, -1, 9, True, 1.5])
def test_invalid_scoring_workers_rejected(workers):
    with pytest.raises(ValueError, match="推荐评分并发数"):
        LLMConfig(scoring_workers=workers)


@pytest.mark.parametrize("structured", [False, True])
@pytest.mark.parametrize("qualified, expected_extra", [(20, 0), (17, 12), (3, 16)])
def test_one_extra_round_only_when_short(tmp_path, monkeypatch, structured, qualified, expected_extra):
    cfg = AppConfig(output_dir=str(tmp_path))
    cfg.discovery.recommendation_count = 20
    if structured:
        cfg.discovery.search_plan = {"version": 2}
    papers = candidates(100)
    seen = []

    def score(aid):
        seen.append(aid)
        n = int(aid.split(".")[1])
        return 8 if n < qualified else 9 if n >= 48 else 6

    def chat(system, prompt, **kwargs):
        batch = json.loads(prompt.split("数据：")[-1])["papers"]
        return json.dumps({"papers": [{"id": x["id"], "score": score(x["id"])} for x in batch]})

    def rerank(batch, _interest):
        for p in batch:
            p.llm_score = score(p.arxiv_id)

    monkeypatch.setattr("paperloom.discovery.pipeline.rerank", lambda _llm, batch, interest: rerank(batch, interest))
    llm = SimpleNamespace(enabled=True, chat=chat)
    pipeline = DailyPipeline(cfg, tmp_path, clients=SimpleNamespace(llm=llm))
    monkeypatch.setattr(pipeline, "_discover_papers", lambda *args, **kw: papers)
    ranked = pipeline._rank_candidates(tmp_path, False)
    selected, _, _ = pipeline._select_candidates(ranked, False)
    pipeline._save_selection_audit(tmp_path, ranked, selected)
    assert len(set(seen)) == len(seen) == 48 + expected_extra == pipeline._prefiltered_count
    assert len(selected) == min(20, qualified + expected_extra)
    assert all(p.llm_score >= 6.5 for p in selected)
    assert [p.llm_score for p in selected[:expected_extra]] == [9] * expected_extra
    audit = json.loads(next(tmp_path.glob("selection-*.json")).read_text(encoding="utf-8"))
    assert len({r["paper"]["arxiv_id"] for r in audit["items"]}) == len(audit["items"]) == 100
    assert audit["scoring"].get("extra_selected", 0) == expected_extra
    if structured and expected_extra:
        assert audit["scoring"]["extra"] == expected_extra
        assert audit["scoring"]["batches"] > 12


def test_extra_round_enforces_conditions_and_requires_scores(tmp_path, monkeypatch):
    cfg = AppConfig(output_dir=str(tmp_path))
    cfg.discovery.search_plan = {"version": 2, "conditions": [
        {"id": "vision", "kind": "required", "confirmed": True, "text": "Vision"}]}
    cfg.discovery.recommendation_count = cfg.discovery.prefilter_count = 4
    papers = candidates(10)

    def chat(system, prompt, **kwargs):
        batch = json.loads(prompt.split("数据：")[-1])["papers"]
        rows = []
        for item in batch:
            i = int(item["id"].split(".")[1])
            rows.append({"id": item["id"], "score": None if i == 5 else 9,
                         "conditions": [{"id": "vision", "quote": "Vision",
                                         "verdict": "satisfied" if i in (0, 5, 6) else "not_satisfied"}]})
        return json.dumps({"papers": rows})

    llm = SimpleNamespace(enabled=True, chat=chat)
    pipeline = DailyPipeline(cfg, tmp_path, clients=SimpleNamespace(llm=llm))
    monkeypatch.setattr(pipeline, "_discover_papers", lambda *args, **kw: papers)
    ranked = pipeline._rank_candidates(tmp_path, False)
    assert [p.arxiv_id for p in ranked] == [papers[i].arxiv_id for i in (0, 6)]
    assert pipeline._scoring["extra"] == 4
    assert len(pipeline._selection_audit) == 8


def test_initial_failure_does_not_start_an_extra_round(tmp_path, monkeypatch):
    cfg = AppConfig(output_dir=str(tmp_path))
    cfg.discovery.prefilter_count = cfg.discovery.recommendation_count = 3
    papers = candidates(16)
    calls = []
    def rerank(batch, context):
        calls.append(len(batch))
        raise TimeoutError()
    monkeypatch.setattr("paperloom.discovery.pipeline.rerank", lambda _llm, batch, context: rerank(batch, context))
    pipeline = DailyPipeline(cfg, tmp_path, clients=SimpleNamespace(llm=SimpleNamespace(enabled=True)))
    monkeypatch.setattr(pipeline, "_discover_papers", lambda *args, **kw: papers)
    pipeline._rank_candidates(tmp_path, False)
    assert calls == [3]
