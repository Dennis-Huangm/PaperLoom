from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
from types import SimpleNamespace

from paperloom.config import AppConfig
from paperloom.discovery.abstracts import (
    _LOCALIZE_BATCH_MAX_CHARS,
    _LOCALIZE_BATCH_MAX_PAPERS,
    localize_abstracts,
)
from paperloom.discovery.plan_selection import _EVALUATION_PROMPT_BUDGET, evaluate_plan
from paperloom.papers.models import Paper
from paperloom.runtime.jobs.task_runtime import TaskHooks, bind_task_hooks
from paperloom.utils import read_json


def _sample_recs(count: int, *, abstract_chars: int = 1600) -> list[dict]:
    return [
        {
            "paper": {
                "arxiv_id": f"2612.{i:05d}",
                "version": 1,
                "title": f"Autonomous Research Agent {i}",
                "abstract": f"Paper {i} studies recursive self-improvement. " + ("x" * abstract_chars),
                "recommendation_reason": f"高度契合核心研究方向 {i}",
            }
        }
        for i in range(count)
    ]


def _extract_ids(prompt: str) -> list[str]:
    return re.findall(r"(?m)^ID:\s*(\S+)", prompt)


def test_localize_abstracts_splits_large_recommendation_sets_into_bounded_batches(
    tmp_path: Path, monkeypatch
) -> None:
    calls: list[tuple[int, list[str]]] = []

    class FakeLLM:
        enabled = True
        client = None

        def __init__(self, _config) -> None:
            pass

        def chat(self, _system: str, user: str, json_mode: bool = False) -> str:
            assert json_mode is True
            ids = _extract_ids(user)
            calls.append((len(user), ids))
            assert len(ids) <= _LOCALIZE_BATCH_MAX_PAPERS
            assert len(user) <= _LOCALIZE_BATCH_MAX_CHARS
            return json.dumps(
                {
                    "papers": [
                        {
                            "id": aid,
                            "abstract_zh": f"论文 {aid} 的中文摘要精要。",
                            "recommendation_detail": f"论文 {aid} 与自主科研闭环直接相关。",
                        }
                        for aid in ids
                    ]
                },
                ensure_ascii=False,
            )

    monkeypatch.setattr("paperloom.discovery.abstracts.LLMClient", FakeLLM)
    warnings: list[tuple[str, str]] = []
    recs = _sample_recs(20, abstract_chars=1600)
    hooks = TaskHooks(
        progress=lambda *_: None,
        warning=lambda component, message: warnings.append((component, message)),
        is_cancelled=lambda: False,
    )
    with bind_task_hooks(hooks):
        localize_abstracts(AppConfig(profile_id="p1"), tmp_path, recs)

    assert len(calls) >= 3
    assert [aid for _, batch_ids in calls for aid in batch_ids] == [
        item["paper"]["arxiv_id"] for item in recs
    ]
    assert warnings == []
    assert all(
        item["paper"]["abstract_zh"].startswith("论文 ")
        for item in recs
    )
    cache = read_json(tmp_path / "abstract-translations.json", {})
    assert len(cache) == 20
    assert all(entry["source"] == "llm-localization" for entry in cache.values())


def test_localize_abstracts_retries_omitted_papers_once_without_warning_when_recovered(
    tmp_path: Path, monkeypatch
) -> None:
    calls: list[list[str]] = []

    class OmittingOnceLLM:
        enabled = True
        client = None

        def __init__(self, _config) -> None:
            pass

        def chat(self, _system: str, user: str, json_mode: bool = False) -> str:
            assert json_mode is True
            ids = _extract_ids(user)
            calls.append(ids)
            returned = ids[2:] if len(calls) == 1 else ids
            return json.dumps(
                {
                    "papers": [
                        {
                            "id": aid,
                            "abstract_zh": f"补齐后的中文摘要 {aid}。",
                            "recommendation_detail": f"补齐后的推荐依据 {aid}。",
                        }
                        for aid in returned
                    ]
                },
                ensure_ascii=False,
            )

    monkeypatch.setattr("paperloom.discovery.abstracts.LLMClient", OmittingOnceLLM)
    warnings: list[tuple[str, str]] = []
    recs = _sample_recs(5, abstract_chars=300)
    hooks = TaskHooks(
        progress=lambda *_: None,
        warning=lambda component, message: warnings.append((component, message)),
        is_cancelled=lambda: False,
    )
    with bind_task_hooks(hooks):
        localize_abstracts(AppConfig(profile_id="p1"), tmp_path, recs)

    assert calls == [
        ["2612.00000", "2612.00001", "2612.00002", "2612.00003", "2612.00004"],
        ["2612.00000", "2612.00001"],
    ]
    assert warnings == []
    assert all(item["paper"]["abstract_zh"].startswith("补齐后的中文摘要") for item in recs)


def test_localize_abstracts_normalizes_prefixed_and_versioned_paper_ids(
    tmp_path: Path, monkeypatch
) -> None:
    class VariantIdLLM:
        enabled = True
        client = None

        def __init__(self, _config) -> None:
            pass

        def chat(self, _system: str, _user: str, json_mode: bool = False) -> str:
            return json.dumps(
                {
                    "papers": [
                        {
                            "id": "arXiv:2612.00000",
                            "abstract_zh": "带前缀的中文摘要。",
                            "recommendation_detail": "带前缀的推荐依据。",
                        },
                        {
                            "id": "2612.00001v1",
                            "abstract_zh": "带版本号的中文摘要。",
                            "recommendation_detail": "带版本号的推荐依据。",
                        },
                    ]
                },
                ensure_ascii=False,
            )

    monkeypatch.setattr("paperloom.discovery.abstracts.LLMClient", VariantIdLLM)
    warnings: list[tuple[str, str]] = []
    recs = _sample_recs(2, abstract_chars=200)
    hooks = TaskHooks(
        progress=lambda *_: None,
        warning=lambda component, message: warnings.append((component, message)),
        is_cancelled=lambda: False,
    )
    with bind_task_hooks(hooks):
        localize_abstracts(AppConfig(profile_id="p1"), tmp_path, recs)

    assert warnings == []
    assert recs[0]["paper"]["abstract_zh"] == "带前缀的中文摘要。"
    assert recs[1]["paper"]["abstract_zh"] == "带版本号的中文摘要。"


def test_localize_abstracts_isolates_failed_batch_and_preserves_succeeded_batches(
    tmp_path: Path, monkeypatch
) -> None:
    calls: list[list[str]] = []

    class PartialFailureLLM:
        enabled = True
        client = None

        def __init__(self, _config) -> None:
            pass

        def chat(self, _system: str, user: str, json_mode: bool = False) -> str:
            ids = _extract_ids(user)
            calls.append(ids)
            if len(calls) == 2:
                raise TimeoutError("upstream timeout")
            return json.dumps(
                {
                    "papers": [
                        {
                            "id": aid,
                            "abstract_zh": f"成功批次摘要 {aid}。",
                            "recommendation_detail": f"成功批次依据 {aid}。",
                        }
                        for aid in ids
                    ]
                },
                ensure_ascii=False,
            )

    monkeypatch.setattr("paperloom.discovery.abstracts.LLMClient", PartialFailureLLM)
    warnings: list[tuple[str, str]] = []
    recs = _sample_recs(10, abstract_chars=200)
    hooks = TaskHooks(
        progress=lambda *_: None,
        warning=lambda component, message: warnings.append((component, message)),
        is_cancelled=lambda: False,
    )
    with bind_task_hooks(hooks):
        localize_abstracts(AppConfig(profile_id="p1"), tmp_path, recs)

    assert len(calls) == 2
    assert len(warnings) == 1
    assert warnings[0][0] == "LLM 摘要生成"
    assert "8/10" in warnings[0][1]
    assert "TimeoutError" in warnings[0][1]
    cache = read_json(tmp_path / "abstract-translations.json", {})
    assert sum(1 for entry in cache.values() if entry["source"] == "llm-localization") == 8
    assert sum(1 for entry in cache.values() if entry["source"] == "fallback") == 2


def test_plan_selection_normalizes_ids_and_backfills_omitted_papers() -> None:
    now = datetime.now(timezone.utc)
    candidates = [
        Paper(
            f"2612.{i:05d}",
            f"Self-improving agent {i}",
            [],
            "Autonomous agent improves research loop. " + ("a" * 800),
            ["cs.AI"],
            "cs.AI",
            now,
            now,
            f"https://arxiv.org/abs/2612.{i:05d}",
            f"https://arxiv.org/pdf/2612.{i:05d}",
        )
        for i in range(4)
    ]
    calls: list[list[str]] = []

    def chat(_system: str, prompt: str, **_kwargs) -> str:
        assert len(prompt) <= _EVALUATION_PROMPT_BUDGET
        batch = json.loads(prompt.split("数据：")[-1])["papers"]
        ids = [p["id"] for p in batch]
        calls.append(ids)
        if len(calls) == 1:
            return json.dumps(
                {
                    "papers": [
                        {"id": f"arXiv:{ids[0]}", "score": 9, "reason": "核心相关", "conditions": []},
                        {"id": f"{ids[1]}v1", "score": 8, "reason": "核心相关", "conditions": []},
                        {"id": ids[2], "score": 8, "reason": "核心相关", "conditions": []},
                    ]
                },
                ensure_ascii=False,
            )
        return json.dumps(
            {
                "papers": [
                    {"id": aid, "score": 9, "reason": "补跑命中", "conditions": []}
                    for aid in ids
                ]
            },
            ensure_ascii=False,
        )

    cfg = AppConfig()
    cfg.ranking.llm_rerank = True
    accepted, rejected = evaluate_plan(candidates, cfg, SimpleNamespace(enabled=True, chat=chat))

    assert rejected == []
    assert len(accepted) == 4
    assert all(p.llm_score is not None for p in accepted)
    assert calls == [
        ["2612.00000", "2612.00001", "2612.00002", "2612.00003"],
        ["2612.00003"],
    ]


def test_daily_pipeline_reports_granular_monotonic_progress_across_all_stages(
    tmp_path: Path, monkeypatch
) -> None:
    from paperloom.discovery.pipeline import DailyPipeline
    from paperloom.papers.models import VerifiedMetadata

    now = datetime.now(timezone.utc)
    p1 = Paper(
        "2612.00001",
        "Autonomous Research Loop",
        [],
        "Self-improving autonomous scientific agent with verified evaluation.",
        ["cs.AI"],
        "cs.AI",
        now,
        now,
        "https://arxiv.org/abs/2612.00001",
        "https://arxiv.org/pdf/2612.00001",
        version=1,
    )

    cfg = AppConfig(profile_id="p1", profile_name="自主科研")
    cfg.output_dir = str(tmp_path / "run")
    cfg.discovery.provider = "arxiv"
    cfg.discovery.arxiv_categories = ["cs.AI"]
    cfg.discovery.positive_keywords = ["autonomous", "agent"]
    cfg.discovery.search_plan = {
        "version": 2,
        "branches": [
            {"id": "core", "label": "核心主题", "groups": [["autonomous"]]},
            {"id": "context", "label": "应用场景", "groups": [["agent"]]},
        ],
        "conditions": [],
    }
    cfg.discovery.recent_library_enabled = False
    cfg.ranking.llm_rerank = True
    cfg.obsidian.enabled = cfg.weekly.enabled = cfg.version_tracking.enabled = False

    def fake_chat(system: str, prompt: str, json_mode: bool = False) -> str:
        if "补查工具" in system:
            return '{"actions":[]}'
        if "研究方向筛选助手" in system:
            return json.dumps({"papers": [{"id": "2612.00001", "score": 9, "reason": "核心相关", "conditions": []}]})
        return json.dumps(
            {
                "papers": [
                    {
                        "id": "2612.00001",
                        "abstract_zh": "中文摘要精要。",
                        "recommendation_detail": "中文推荐依据。",
                    }
                ]
            },
            ensure_ascii=False,
        )

    fake_llm = SimpleNamespace(enabled=True, client=None, chat=fake_chat)
    monkeypatch.setattr("paperloom.discovery.abstracts.LLMClient", lambda _cfg: fake_llm)
    clients = SimpleNamespace(
        arxiv=SimpleNamespace(search=lambda *a, **kw: [p1], get_many=lambda ids: [p1]),
        alphaxiv=SimpleNamespace(enabled=False),
        llm=fake_llm,
        verifier=SimpleNamespace(verify=lambda p: VerifiedMetadata(title=p.title, authors=[])),
        conferences=None,
        close=lambda: None,
    )

    events: list[tuple[str, int | None]] = []
    hooks = TaskHooks(
        progress=lambda detail, pct: events.append((detail, pct)),
        warning=lambda *_: None,
        is_cancelled=lambda: False,
    )
    with bind_task_hooks(hooks):
        with DailyPipeline(cfg, tmp_path, clients=clients) as pipeline:
            pipeline.run(deliver=False)

    percents = [pct for _, pct in events]
    details = [detail for detail, _ in events]
    assert all(isinstance(pct, int) for pct in percents)
    assert percents == sorted(percents)
    assert any("arXiv 候选（1/2：核心主题）" in d for d in details)
    assert any("主动补查" in d for d in details)
    assert any("已预筛" in d for d in details)
    assert any("模型评估候选论文（第 1/1 批" in d for d in details)
    assert any("核验元数据（1/1）" in d for d in details)
    assert any("中文摘要与推荐依据（第 1/1 批" in d for d in details)
    assert any("生成推荐页面" in d for d in details)

