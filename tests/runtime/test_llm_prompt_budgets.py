from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
from types import SimpleNamespace

import httpx
from openai import APIStatusError

from paperloom.config import AppConfig
from paperloom.discovery.active_search import ActiveSearch
from paperloom.papers.models import Paper
from paperloom.profiles.direction_overview import OverviewGenerator
from paperloom.reading.reading_model import create_completion, run_reading
from paperloom.reports.comparison import ComparisonService, _bounded_comparison_input
from paperloom.reports.weekly import WeeklySynthesizer
from paperloom.runtime.model_access.llm import (
    LLMClient,
    _RERANK_BATCH_MAX_CHARS,
    _RERANK_BATCH_MAX_PAPERS,
)
from paperloom.versions.version_tracker import VersionTracker


def _paper(index: int, *, abstract_len: int = 1800) -> Paper:
    now = datetime.now(timezone.utc)
    aid = f"2612.{index:05d}"
    return Paper(
        arxiv_id=aid,
        title=f"Recursive Scientific Agent {index}",
        authors=[],
        abstract=f"Paper {index} introduces self-improving scientific agents. " + ("a" * abstract_len),
        categories=["cs.AI", "cs.LG"],
        primary_category="cs.AI",
        published=now,
        updated=now,
        abs_url=f"https://arxiv.org/abs/{aid}",
        pdf_url=f"https://arxiv.org/pdf/{aid}",
        version=1,
    )


def test_llm_rerank_splits_large_batches_normalizes_ids_and_backfills_omissions() -> None:
    papers = [_paper(i, abstract_len=1800) for i in range(30)]
    calls: list[tuple[int, list[str]]] = []

    def chat(_system: str, prompt: str, json_mode: bool = False) -> str:
        assert json_mode is True
        ids = re.findall(r"(?m)^ID:\s*(\S+)", prompt)
        calls.append((len(prompt), ids))
        assert len(ids) <= _RERANK_BATCH_MAX_PAPERS
        assert len(prompt) <= _RERANK_BATCH_MAX_CHARS
        rows = []
        for idx, aid in enumerate(ids):
            if len(calls) == 1 and idx == 0:
                continue  # Simulate an omitted paper on the first batch.
            emitted_id = f"arXiv:{aid}" if idx == 1 else (f"{aid}v1" if idx == 2 else aid)
            rows.append({"id": emitted_id, "score": 8.5, "reason": f"相关 {aid}"})
        return json.dumps({"papers": rows}, ensure_ascii=False)

    llm = SimpleNamespace(enabled=True, chat=chat)
    LLMClient.rerank(llm, papers, "LLM autonomous research agents")

    assert len(calls) >= 4  # At least 3 primary batches + 1 backfill batch.
    assert calls[-1][1] == ["2612.00000"]
    assert all(p.llm_score == 8.5 for p in papers)


def test_direction_overview_bounds_select_and_draft_prompts(tmp_path: Path) -> None:
    papers = [_paper(i, abstract_len=1200) for i in range(65)]
    prompts: list[str] = []

    def chat(_system: str, prompt: str, json_mode: bool = False) -> str:
        prompts.append(prompt)
        if json_mode:
            return json.dumps(
                {
                    "selected": ["arXiv:2612.00000", "2612.00001v1", "2612.00002"],
                    "excluded_references": [],
                    "gaps": [],
                    "followups": [],
                }
            )
        return "## 研究对象与问题边界\n内容 [1]。"

    clients = SimpleNamespace(llm=SimpleNamespace(enabled=True, chat=chat), close=lambda: None)
    gen = OverviewGenerator(AppConfig(), tmp_path, clients=clients)
    profile = {
        "id": "p1",
        "name": "自主科研智能体",
        "description": "关注自主科研闭环",
        "keywords": ["autonomous research"],
        "negative_keywords": [],
        "references": [{"arxiv_id": "2612.00000"}],
        "search_plan": {},
    }
    search = ActiveSearch(AppConfig(), clients, tmp_path, overview=True)
    materials = SimpleNamespace(available=lambda _s: {"material": "abstract"})
    selected, _ = gen._select(profile, papers, [], search, materials)

    assert [s["arxiv_id"] for s in selected] == ["2612.00000", "2612.00001", "2612.00002"]
    assert len(prompts[0]) <= 24_000

    heavy_sources = [
        {**gen._source(_paper(i, abstract_len=1800)), "material": "fulltext", "text": f"FULLTEXT-{i} " + ("z" * 16000)}
        for i in range(12)
    ]
    search.remaining = 0
    gen._draft(profile, heavy_sources, [], search)
    evidence = json.loads(prompts[1].split("文献材料：")[1].splitlines()[0])
    text_chars = sum(len(item["text"]) for item in evidence)
    assert 11_000 < text_chars <= 30_000
    assert len(prompts[1]) - text_chars <= 17_000


def test_version_tracker_diff_bounds_two_version_prompt(tmp_path: Path, monkeypatch) -> None:
    captured: list[str] = []

    def chat(_system: str, prompt: str) -> str:
        captured.append(prompt)
        return "# Diff"

    clients = SimpleNamespace(
        arxiv=SimpleNamespace(download_version=lambda *_a, **_kw: None),
        llm=SimpleNamespace(enabled=True, chat=chat),
        close=lambda: None,
    )
    tracker = VersionTracker(AppConfig(), tmp_path, clients=clients)
    monkeypatch.setattr(tracker, "_section_sample", lambda _path: "SECTION " + ("m" * 25000))
    tracker._analyze_diff("2612.00001", "Test Paper", 1, 2, tmp_path)

    assert len(captured) == 1
    assert len(captured[0]) <= 22_000


def test_weekly_digest_bounds_evidence_prompt_with_many_reports(tmp_path: Path) -> None:
    captured: list[str] = []

    def chat(_system: str, prompt: str) -> str:
        captured.append(prompt)
        return "# Weekly"

    clients = SimpleNamespace(llm=SimpleNamespace(enabled=True, chat=chat), close=lambda: None)
    service = WeeklySynthesizer(AppConfig(profile_id="p1", profile_name="Test"), tmp_path, clients=clients)
    papers = [
        {
            "paper": _paper(i, abstract_len=1500).to_dict() | {"recommendation_reason": "相关理由" * 40},
            "verified": {"venue": "ICLR 2026"},
            "recommendation_date": "2026-12-08",
        }
        for i in range(20)
    ]
    service.config.weekly.include_deep_reports = True
    for i, item in enumerate(papers[:8]):
        folder = service.output_root / "2026-12-08" / "reports" / str(i)
        folder.mkdir(parents=True)
        (folder / "metadata.json").write_text(json.dumps({"profile_id": "p1", "paper": item["paper"]}), encoding="utf-8")
        (folder / "report.md").write_text("EXCERPT " + "r" * 3500, encoding="utf-8")
    service._generate_markdown("2026-W50", papers, {}, {})

    assert len(captured) == 1
    assert len(captured[0]) <= 24_000
    assert "EXCERPT " in captured[0]


def test_comparison_service_bounds_five_paper_prompt_without_breaking_snapshot_verification(
    tmp_path: Path,
) -> None:
    sources = []
    for idx in range(1, 6):
        tag = f"P{idx}"
        abstract = f"Paper {idx} improves accuracy by {10 + idx}% on Benchmark-{idx}. " + ("b" * 3000)
        quotes = [
            {
                "id": f"{tag}:E{q}",
                "kind": "quote",
                "page": q,
                "text": f"Quote {q} for paper {idx} achieves score {80 + q}. " + ("q" * 700),
                "pdf_id": f"2026-12-08/reports/{idx}/paper.pdf",
                "text_sha256": "deadbeef",
                "start": 0,
                "end": 100,
                "source_id": f"s{q}",
            }
            for q in range(1, 15)
        ]
        sources.append(
            {
                "id": tag,
                "key": f"2612.0000{idx}v1",
                "paper": {
                    "arxiv_id": f"2612.0000{idx}",
                    "version": 1,
                    "title": f"Paper {idx}",
                    "abstract": abstract,
                    "primary_category": "cs.AI",
                },
                "quality": "full",
                "report_numeric_issues": 0,
                "evidence": [
                    {"id": f"{tag}:A", "kind": "abstract", "text": abstract},
                    {"id": f"{tag}:R", "kind": "report", "text": f"Report summary {idx} " + ("r" * 9000)},
                    *quotes,
                ],
            }
        )

    compact = _bounded_comparison_input(sources)
    assert len(json.dumps(compact, ensure_ascii=False)) <= 24_000
    assert all("abstract" not in item["paper"] for item in compact)

    # Verify a quote copied verbatim from the bounded view validates against the full snapshot.
    snapshot = {"profile_id": "p1", "question": "Compare methods", "sources": sources}
    p1_abstract = compact[0]["evidence"][0]["text"][:80]
    matrix, rejected = ComparisonService._matrix(
        snapshot,
        {
            "papers": [
                {
                    "id": "P1",
                    "dimensions": {
                        "研究问题": {
                            "text": "提升 Benchmark-1 准确率 11%。",
                            "kind": "source",
                            "evidence": ["P1:A"],
                            "support": [{"evidence": "P1:A", "quote": p1_abstract}],
                        }
                    },
                }
            ]
        },
    )
    assert rejected == 0
    assert matrix["P1"]["研究问题"]["evidence"] == ["P1:A"]


def test_reading_model_retries_524_and_initial_empty_completion(monkeypatch) -> None:
    monkeypatch.setattr("paperloom.reading.reading_model.time.sleep", lambda _s: None)
    attempts = 0

    def create(**_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            req = httpx.Request("POST", "https://relay.example/v1/chat/completions")
            resp = httpx.Response(524, request=req)
            raise APIStatusError("timeout", response=resp, body=None)
        return "ok"

    fake_client = SimpleNamespace(
        with_options=lambda **_kw: SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )
    )
    assert create_completion(fake_client, lambda **_kw: None, lambda: None, model="m") == "ok"
    assert attempts == 2

    # First-turn 0-token empty stop retries once and recovers.
    stream_calls = 0

    def create_stream(**_kwargs):
        nonlocal stream_calls
        stream_calls += 1
        if stream_calls == 1:
            return iter(
                [
                    SimpleNamespace(
                        choices=[
                            SimpleNamespace(
                                delta=SimpleNamespace(content="", reasoning_content=None, tool_calls=None),
                                finish_reason="stop",
                            )
                        ],
                        usage=None,
                    )
                ]
            )
        return iter(
            [
                SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            delta=SimpleNamespace(content="恢复后的回答。", reasoning_content=None, tool_calls=None),
                            finish_reason="stop",
                        )
                    ],
                    usage=None,
                )
            ]
        )

    stream_client = SimpleNamespace(
        with_options=lambda **_kw: SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create_stream))
        )
    )
    sources = SimpleNamespace(tools=[], images=False)
    text, limited = run_reading(
        stream_client,
        "m",
        [{"role": "user", "content": "解释核心思想"}],
        sources,
        lambda **_kw: None,
        lambda: None,
        max_tools=0,
        max_tokens=2000,
    )
    assert stream_calls == 2
    assert text == "恢复后的回答。"
    assert limited is False
