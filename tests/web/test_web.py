from pathlib import Path
import json
import threading
import time

import yaml
import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from paperloom.discovery.abstracts import localize_abstracts
from paperloom.config import AppConfig
from paperloom.papers.library import PaperLibraryStore
from paperloom.runtime.jobs.task_runtime import task_progress, task_warning
from paperloom.utils import read_json, write_json
from paperloom.web import JobManager, create_app, latest_recommendations, recommendation_history, recommendations_for_date, result_artifact_url, save_discovery_settings, update_dotenv


def _write_config(path: Path) -> None:
    path.write_text(
        yaml.safe_dump(
            {
                "timezone": "Asia/Shanghai",
                "output_dir": "run",
                "discovery": {
                    "interest_description": "AgenticT2I",
                    "recommendation_count": 10,
                    "lookback_days": 45,
                    "arxiv_categories": ["cs.CV"],
                    "positive_keywords": ["agent", "image generation"],
                    "negative_keywords": [],
                },
                "delivery": {
                    "email_enabled": True,
                    "email_address_env": "QQ_EMAIL",
                    "password_env": "SMTP_PASSWORD",
                },
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )


def _full_settings_form() -> dict[str, str]:
    return {
        "timezone": "Asia/Shanghai",
        "output_dir": "run",
        "jobs_max_parallel": "3",
        "interest_description": "Visual agents",
        "discovery_provider": "auto",
        "alphaxiv_fallback_enabled": "true",
        "alphaxiv_endpoint": "https://api.alphaxiv.org/mcp/v1",
        "alphaxiv_api_key_env": "ALPHAXIV_API_KEY",
        "alphaxiv_difficulty": "5",
        "arxiv_categories": "cs.CV\ncs.AI",
        "arxiv_query_terms": "image generation\nimage editing",
        "positive_keywords": "agent\nimage editing",
        "negative_keywords": "survey",
        "seed_papers": "2407.05600",
        "concept_groups": "agent, llm\nimage generation, image editing",
        "lookback_days": "30",
        "max_candidates": "500",
        "prefilter_count": "50",
        "recommendation_count": "8",
        "min_score": "0.5",
        "minimum_concept_groups": "2",
        "category_weight": "1.0",
        "keyword_weight": "3.0",
        "negative_weight": "4.0",
        "recency_weight": "1.0",
        "llm_min_score": "6.5",
        "llm_rerank": "true",
        "llm_model": "test-model",
        "llm_api_key_env": "LLM_API_KEY",
        "llm_base_url_env": "LLM_BASE_URL",
        "llm_temperature": "0.1",
        "max_chunk_chars": "18000",
        "openalex_email": "researcher@example.com",
        "openalex_api_key_env": "OPENALEX_API_KEY",
        "semantic_scholar_api_key_env": "SEMANTIC_SCHOLAR_API_KEY",
        "semantic_scholar_min_interval": "1.1",
        "semantic_scholar_max_retries": "3",
        "verify_venue": "true",
        "pdf_parser": "pymupdf",
        "use_docling_if_available": "true",
        "max_pages": "60",
        "figure_dpi": "160",
        "email_enabled": "true",
        "smtp_host": "smtp.qq.com",
        "smtp_port": "465",
        "smtp_ssl": "true",
        "email_address_env": "QQ_EMAIL",
        "smtp_password_env": "SMTP_PASSWORD",
        "smtp_username": "",
        "from_address": "",
        "to_addresses": "",
        "zotero_enabled": "true",
        "zotero_mode": "local",
        "zotero_base_url": "http://127.0.0.1:23119/api",
        "zotero_api_key_env": "ZOTERO_LOCAL_API_KEY",
        "zotero_collection_name": "PaperLoom",
        "zotero_attach_pdf": "true",
        "zotero_pdf_attachment_mode": "imported_file",
        "zotero_attach_report": "true",
        "zotero_add_profile_tag": "true",
        "obsidian_vault_path": "",
        "obsidian_root_folder": "PaperLoom",
        "obsidian_home_folder": "Home",
        "obsidian_daily_folder": "Daily",
        "obsidian_papers_folder": "Papers",
        "obsidian_concepts_folder": "Topics",
        "obsidian_weekly_folder": "Reviews/Weekly",
        "obsidian_attachments_folder": "Attachments",
        "obsidian_profiles_folder": "System/Profiles",
        "obsidian_indexes_folder": "System/Indexes",
        "obsidian_auto_sync": "true",
        "obsidian_sync_daily": "true",
        "obsidian_sync_reports": "true",
        "obsidian_sync_weekly": "true",
        "obsidian_sync_feedback": "true",
        "obsidian_copy_figures": "true",
        "obsidian_generate_concepts": "true",
        "weekly_enabled": "true",
        "weekly_days": "7",
        "weekly_max_papers": "50",
        "weekly_include_deep_reports": "true",
        "weekly_auto_generate": "true",
        "weekly_weekday": "6",
        "version_tracking_enabled": "true",
        "version_tracking_auto_check": "true",
        "version_tracking_max_tracked": "50",
        "version_tracking_include_reports": "true",
        "version_tracking_include_library": "true",
        "version_tracking_include_zotero": "true",
        "version_tracking_analyze_pdf_diff": "true",
        "citations_enabled": "true",
        "citations_max_references": "15",
        "citations_max_citations": "15",
        "citations_max_similar": "15",
        "citations_min_interval": "1.1",
        "citations_max_retries": "3",
    }


def test_latest_recommendations_uses_newest_date(tmp_path: Path) -> None:
    older = tmp_path / "2026-08-16"
    newer = tmp_path / "2026-08-17"
    older.mkdir()
    newer.mkdir()
    (older / "recommendations.json").write_text("[]", encoding="utf-8")
    (newer / "recommendations.json").write_text('[{"paper":{"title":"Newest"}}]', encoding="utf-8")

    date_label, items = latest_recommendations(tmp_path)

    assert date_label == "2026-08-17"
    assert items[0]["paper"]["title"] == "Newest"


def test_latest_recommendations_skips_damaged_newer_artifact(tmp_path: Path) -> None:
    older = tmp_path / "2026-08-16"
    newer = tmp_path / "2026-08-17"
    older.mkdir()
    newer.mkdir()
    (older / "recommendations.json").write_text(
        '[{"paper":{"title":"Recoverable result"}}]', encoding="utf-8"
    )
    (newer / "recommendations.json").write_text("{incomplete", encoding="utf-8")

    date_label, items = latest_recommendations(tmp_path)

    assert date_label == "2026-08-16"
    assert items[0]["paper"]["title"] == "Recoverable result"


def test_latest_recommendations_are_scoped_to_active_profile(tmp_path: Path) -> None:
    older = tmp_path / "2026-08-21"
    newer = tmp_path / "2026-08-22"
    older.mkdir()
    newer.mkdir()
    (older / "recommendations.json").write_text(
        '[{"profile_id":"agentict2i","paper":{"title":"Agentic paper"}}]',
        encoding="utf-8",
    )
    (newer / "recommendations.json").write_text(
        '[{"profile_id":"robotics","paper":{"title":"Robotics paper"}}]',
        encoding="utf-8",
    )

    date_label, items = latest_recommendations(tmp_path, "agentict2i")

    assert date_label == "2026-08-21"
    assert items[0]["paper"]["title"] == "Agentic paper"


def test_recommendation_history_only_lists_dates_with_results_for_profile(
    tmp_path: Path,
) -> None:
    for date in ("2026-08-20", "2026-08-21", "2026-08-22"):
        (tmp_path / date).mkdir()
    (tmp_path / "2026-08-20" / "recommendations.json").write_text(
        '[{"profile_id":"agentict2i","paper":{"title":"Older"}}]',
        encoding="utf-8",
    )
    (tmp_path / "2026-08-21" / "recommendations.json").write_text(
        '[{"profile_id":"robotics","paper":{"title":"Other profile"}}]',
        encoding="utf-8",
    )
    (tmp_path / "2026-08-22" / "recommendations.json").write_text(
        "[]", encoding="utf-8"
    )

    history = recommendation_history(tmp_path, "agentict2i")
    selected = recommendations_for_date(tmp_path, "2026-08-20", "agentict2i")

    assert history == [{"date": "2026-08-20", "count": 1}]
    assert selected[0]["paper"]["title"] == "Older"


def test_same_day_recommendations_are_preserved_per_profile(tmp_path: Path) -> None:
    date_dir = tmp_path / "2026-08-22"
    date_dir.mkdir()
    (date_dir / "recommendations-agentict2i.json").write_text(
        '[{"profile_id":"agentict2i","paper":{"title":"Agentic paper"}}]',
        encoding="utf-8",
    )
    (date_dir / "recommendations-robotics.json").write_text(
        '[{"profile_id":"robotics","paper":{"title":"Robotics paper"}}]',
        encoding="utf-8",
    )
    # The compatibility alias may point at whichever profile ran most recently.
    (date_dir / "recommendations.json").write_text(
        '[{"profile_id":"robotics","paper":{"title":"Robotics paper"}}]',
        encoding="utf-8",
    )

    agentic = recommendations_for_date(tmp_path, "2026-08-22", "agentict2i")
    robotics = recommendations_for_date(tmp_path, "2026-08-22", "robotics")

    assert agentic[0]["paper"]["title"] == "Agentic paper"
    assert robotics[0]["paper"]["title"] == "Robotics paper"


def test_dashboard_can_switch_to_historical_recommendation_date(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)

    def item(arxiv_id: str, title: str) -> dict:
        return {
            "profile_id": "agentict2i",
            "paper": {
                "arxiv_id": arxiv_id,
                "title": title,
                "authors": [{"name": "Researcher"}],
                "abstract": "English abstract.",
                "abstract_zh": f"{title} 的中文摘要。",
                "recommendation_detail": f"{title} 的推荐依据。",
                "primary_category": "cs.CV",
                "categories": ["cs.CV"],
                "published": "2026-08-01T00:00:00+00:00",
                "updated": "2026-08-01T00:00:00+00:00",
                "abs_url": f"https://arxiv.org/abs/{arxiv_id}",
                "pdf_url": f"https://arxiv.org/pdf/{arxiv_id}",
                "final_score": 9.0,
            },
            "verified": {},
        }

    for date, payload in (
        ("2026-08-20", [item("2608.00001", "Historical Paper")]),
        ("2026-08-22", [item("2608.00002", "Latest Paper")]),
    ):
        date_dir = tmp_path / "run" / date
        date_dir.mkdir(parents=True)
        (date_dir / "recommendations.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
    app = create_app(config_path)

    with TestClient(app) as client:
        historical = client.get("/?date=2026-08-20")
        invalid = client.get("/?date=not-a-date")

    assert historical.status_code == 200
    assert "Historical Paper" in historical.text
    assert "Latest Paper" not in historical.text
    assert "2026-08-20" in historical.text
    assert "1 篇" in historical.text
    assert 'id="recommendation-calendar-trigger"' in historical.text
    assert 'id="recommendation-calendar-dialog"' in historical.text
    assert 'data-selected-date="2026-08-20"' in historical.text
    assert '"date": "2026-08-20"' in historical.text
    assert "当日推荐 1 篇" in historical.text
    assert invalid.status_code == 400


def test_dashboard_shows_discovery_source_only_once_in_recommendation_evidence(
    tmp_path: Path, monkeypatch,
) -> None:
    monkeypatch.setattr("paperloom.discovery.abstracts.localize_abstracts", lambda *_args, **_kwargs: None)
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    date_dir = tmp_path / "run" / "2026-09-28"
    date_dir.mkdir(parents=True)
    papers = [
        {
            "arxiv_id": "2609.00001",
            "title": "First Paper",
            "recommendation_detail": "通过 arXiv 发现的方法值得比较。原文 2 · PDF 第 1 页；原文 4 · PDF 第 2 页。 ---",
            "source_label": "arXiv发现",
        },
        {
            "arxiv_id": "2609.00002",
            "title": "Second Paper",
            "recommendation_reason": "提出结构化 SVG 生成框架；arXiv发现。原文 3 · PDF 第 1 页。 ---",
            "source_label": "arXiv发现",
        },
    ]
    write_json(
        date_dir / "recommendations.json",
        [
            {
                "paper": {
                    **paper,
                    "authors": [],
                    "abstract": "Abstract.",
                    "abstract_zh": "中文摘要。原文 2 · PDF 第 1 页、原文 3 · PDF 第 1 页。 ---",
                    "primary_category": "cs.CV",
                    "categories": ["cs.CV"],
                    "published": "2026-09-28T00:00:00+00:00",
                    "updated": "2026-09-28T00:00:00+00:00",
                    "abs_url": f"https://arxiv.org/abs/{paper['arxiv_id']}",
                    "pdf_url": f"https://arxiv.org/pdf/{paper['arxiv_id']}",
                    "final_score": 9.0,
                },
                "verified": {},
            }
            for paper in papers
        ],
    )

    with TestClient(create_app(config_path)) as client:
        response = client.get("/")

    assert response.status_code == 200
    page = BeautifulSoup(response.text, "html.parser")
    assert page.select_one("#inspector-source").get_text(strip=True) == "arXiv发现"
    assert page.select_one("#inspector-reason").get_text(strip=True) == "通过 arXiv 发现的方法值得比较。"
    assert page.select_one("#inspector-abstract").get_text(strip=True) == "中文摘要。"
    assert all(node.get_text(strip=True) == "2026-09-28" for node in page.select(".row-date"))
    second = BeautifulSoup(page.select_one("#paper-summary-1").decode_contents(), "html.parser")
    assert second.select_one('[data-summary="reason"]').get_text(strip=True) == "提出结构化 SVG 生成框架。"
    assert second.select_one('[data-summary="abstract"]').get_text(strip=True) == "中文摘要。"


def test_historical_recommendation_actions_find_paper_and_keep_source_date(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)

    def item(arxiv_id: str, title: str) -> dict:
        return {
            "profile_id": "agentict2i",
            "paper": {
                "arxiv_id": arxiv_id,
                "title": title,
                "authors": [],
                "abstract": "Saved abstract.",
                "recommendation_reason": "Saved reason.",
                "primary_category": "cs.CV",
                "categories": ["cs.CV"],
                "published": "2026-08-01T00:00:00+00:00",
                "updated": "2026-08-01T00:00:00+00:00",
                "abs_url": f"https://arxiv.org/abs/{arxiv_id}",
                "pdf_url": f"https://arxiv.org/pdf/{arxiv_id}",
            },
            "verified": {},
        }

    write_json(
        tmp_path / "run" / "2026-08-20" / "recommendations-agentict2i.json",
        [item("2608.00001", "Historical Paper")],
    )
    write_json(
        tmp_path / "run" / "2026-08-22" / "recommendations-agentict2i.json",
        [item("2608.00002", "Latest Paper")],
    )
    app = create_app(config_path)

    with TestClient(app) as client:
        response = client.post("/api/library/add", data={"arxiv_id": "2608.00001"})

    assert response.status_code == 200
    saved = PaperLibraryStore(tmp_path / "run", "agentict2i").all()["2608.00001"]
    assert saved["source_date"] == "2026-08-20"


def test_job_result_prefers_rendered_html_over_markdown(tmp_path: Path) -> None:
    report_dir = tmp_path / "2026-08-22" / "reports" / "paper"
    report_dir.mkdir(parents=True)
    markdown = report_dir / "report.md"
    html = report_dir / "report.html"
    markdown.write_text("# Report", encoding="utf-8")
    html.write_text("<h1>Report</h1>", encoding="utf-8")

    assert result_artifact_url(markdown, tmp_path) == (
        "/artifacts/2026-08-22/reports/paper/report.html"
    )


def test_localized_abstracts_are_generated_once_and_cached(tmp_path: Path, monkeypatch) -> None:
    calls: list[str] = []

    class FakeLLM:
        enabled = True

        def __init__(self, _config) -> None:
            pass

        def chat(self, _system: str, user: str, json_mode: bool = False) -> str:
            calls.append(user)
            assert json_mode is True
            return '{"papers":[{"id":"2407.05600","abstract_zh":"该论文研究智能体图像生成，并通过统一策略协调推理、工具调用与图像输出。原文 2 · PDF 第 1 页。 ---","recommendation_detail":"它将推理、工具调用与图像输出置于同一策略中，可直接用于分析 AgenticT2I 的统一决策机制。原文 3 · PDF 第 2 页。"}]}'

    monkeypatch.setattr("paperloom.discovery.abstracts.LLMClient", FakeLLM)
    output_root = tmp_path / "run"
    output_root.mkdir()
    recommendations = [
        {
            "paper": {
                "arxiv_id": "2407.05600",
                "title": "GenArtist",
                "abstract": "This paper studies agentic image generation.",
            }
        }
    ]

    localize_abstracts(AppConfig(), output_root, recommendations)
    recommendations[0]["paper"].pop("abstract_zh")
    localize_abstracts(AppConfig(), output_root, recommendations)

    assert recommendations[0]["paper"]["abstract_zh"].startswith("该论文研究")
    assert "AgenticT2I" in recommendations[0]["paper"]["recommendation_detail"]
    assert "PDF 第" not in recommendations[0]["paper"]["abstract_zh"]
    assert "---" not in recommendations[0]["paper"]["abstract_zh"]
    assert "PDF 第" not in recommendations[0]["paper"]["recommendation_detail"]
    assert len(calls) == 1


def test_background_job_surfaces_llm_localization_failure_as_component_warning(
    tmp_path: Path, monkeypatch
) -> None:
    class BrokenLLM:
        enabled = True
        client = None

        def __init__(self, _config) -> None:
            pass

        def chat(self, *_args, **_kwargs) -> str:
            raise ConnectionError("invalid LLM base URL")

    monkeypatch.setattr("paperloom.discovery.abstracts.LLMClient", BrokenLLM)
    manager = JobManager(tmp_path, max_parallel=1)
    result = tmp_path / "digest.html"
    warning_published = threading.Event()
    finish = threading.Event()
    recommendations = [
        {
            "paper": {
                "arxiv_id": "2609.00099",
                "title": "Silent fallback",
                "abstract": "An abstract that should be localized by the LLM.",
                "recommendation_reason": "keyword fallback",
            }
        }
    ]

    def task() -> Path:
        localize_abstracts(AppConfig(), tmp_path, recommendations)
        warning_published.set()
        finish.wait(2)
        result.write_text("done", encoding="utf-8")
        return result

    job = manager.submit("digest", "test", task)
    assert warning_published.wait(1)
    running = manager.get(job.id)
    assert running.status == "running"
    assert running.warnings[0]["component"] == "LLM 摘要生成"
    assert "Base URL" in running.warnings[0]["message"]

    finish.set()
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and manager.get(job.id).status in {"queued", "running"}:
        time.sleep(0.01)

    completed = manager.get(job.id)
    assert completed.status == "succeeded_with_warnings"
    assert "1 个组件异常" in completed.detail
    manager.executor.shutdown(wait=True)


def test_non_generating_localization_is_fast_and_does_not_write_cache(
    tmp_path: Path, monkeypatch
) -> None:
    class ForbiddenLLM:
        def __init__(self, _config) -> None:
            raise AssertionError("page rendering must not initialize the LLM")

    monkeypatch.setattr("paperloom.discovery.abstracts.LLMClient", ForbiddenLLM)
    output_root = tmp_path / "run"
    output_root.mkdir()
    recommendations = [
        {
            "paper": {
                "arxiv_id": "2609.00001",
                "title": "Fast Dashboard",
                "abstract": "A source abstract.",
                "recommendation_reason": "与当前方向的方法设计直接相关。",
            }
        }
    ]

    localize_abstracts(
        AppConfig(), output_root, recommendations, generate=False
    )

    assert recommendations[0]["paper"]["abstract_zh"]
    assert recommendations[0]["paper"]["recommendation_detail"]
    assert not (output_root / "abstract-translations.json").exists()


def test_non_generating_localization_scans_reports_once_for_batch(
    tmp_path: Path, monkeypatch
) -> None:
    from paperloom.reports.report_store import iter_report_records as real_iter

    output_root = tmp_path / "run"
    report_dir = output_root / "2026-09-23" / "reports" / "2609.00001"
    report_dir.mkdir(parents=True)
    write_json(
        report_dir / "metadata.json",
        {"profile_id": "default", "paper": {"arxiv_id": "2609.00001", "version": 1}},
    )
    (report_dir / "report.md").write_text(
        "## 一句话总结\n来自报告的摘要。\n\n## 为什么值得阅读\n来自报告的理由。\n",
        encoding="utf-8",
    )

    calls = 0

    def counting_iter(root: Path, *, catalog: bool = False):
        nonlocal calls
        calls += 1
        return real_iter(root, catalog=catalog)

    monkeypatch.setattr("paperloom.discovery.abstracts.iter_report_records", counting_iter)
    recommendations = [
        {"paper": {"arxiv_id": f"2609.0000{i}", "version": 1, "title": f"Paper {i}", "abstract": f"Abstract {i}"}}
        for i in range(1, 6)
    ]

    localize_abstracts(AppConfig(), output_root, recommendations, generate=False)

    assert calls == 1
    assert recommendations[0]["paper"]["abstract_zh"] == "来自报告的摘要。"
    assert recommendations[0]["paper"]["recommendation_detail"] == "来自报告的理由。"


def test_non_generating_localization_preserves_saved_summary_and_keeps_fallback_distinct(
    tmp_path: Path,
) -> None:
    output_root = tmp_path / "run"
    output_root.mkdir()
    saved_item = {
        "paper": {
            "arxiv_id": "2611.05108",
            "version": 1,
            "title": "Continual AutoResearch",
            "abstract": "English source abstract about continual autoresearch.",
            "recommendation_reason": "短推荐理由。",
            "abstract_zh": "已保存的完整中文摘要精要。",
            "recommendation_detail": "已保存的详细推荐依据。",
        }
    }
    fallback_item = {
        "paper": {
            "arxiv_id": "2611.05109",
            "version": 1,
            "title": "Fallback Paper",
            "abstract": "English source abstract describing method and results.",
            "recommendation_reason": "命中核心关键词。",
        }
    }

    localize_abstracts(AppConfig(), output_root, [saved_item, fallback_item], generate=False)

    assert saved_item["paper"]["abstract_zh"] == "已保存的完整中文摘要精要。"
    assert saved_item["paper"]["recommendation_detail"] == "已保存的详细推荐依据。"
    assert fallback_item["paper"]["abstract_zh"] == "English source abstract describing method and results."
    assert fallback_item["paper"]["recommendation_detail"] == "命中核心关键词。"
    assert fallback_item["paper"]["abstract_zh"] != fallback_item["paper"]["recommendation_detail"]


def test_localization_network_call_does_not_hold_cache_lock(
    tmp_path: Path, monkeypatch
) -> None:
    entered = threading.Event()
    release = threading.Event()
    reader_done = threading.Event()

    class BlockingLLM:
        enabled = True

        def __init__(self, _config) -> None:
            pass

        def chat(self, _system: str, _user: str, json_mode: bool = False) -> str:
            assert json_mode is True
            entered.set()
            release.wait(timeout=3)
            return '{"papers":[{"id":"2609.00002","abstract_zh":"阻塞任务的中文摘要。","recommendation_detail":"阻塞任务的推荐依据。"}]}'

    monkeypatch.setattr("paperloom.discovery.abstracts.LLMClient", BlockingLLM)
    output_root = tmp_path / "run"
    output_root.mkdir()
    writer_payload = [
        {"paper": {"arxiv_id": "2609.00002", "title": "Writer", "abstract": "Abstract"}}
    ]
    reader_payload = [
        {
            "paper": {
                "arxiv_id": "2609.00003",
                "title": "Reader",
                "abstract": "Abstract",
                "recommendation_reason": "快速回退内容。",
            }
        }
    ]

    writer = threading.Thread(
        target=localize_abstracts,
        args=(AppConfig(), output_root, writer_payload),
    )
    reader = threading.Thread(
        target=lambda: (
            localize_abstracts(
                AppConfig(), output_root, reader_payload, generate=False
            ),
            reader_done.set(),
        )
    )
    writer.start()
    assert entered.wait(timeout=1)
    reader.start()
    try:
        assert reader_done.wait(timeout=1)
    finally:
        release.set()
        writer.join(timeout=3)
        reader.join(timeout=3)

    assert not writer.is_alive()
    assert not reader.is_alive()


def test_dashboard_marks_existing_report_and_uses_chinese_summary(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    date_dir = tmp_path / "run" / "2026-08-22"
    report_dir = date_dir / "reports" / "2407.05600-genartist"
    report_dir.mkdir(parents=True)
    (date_dir / "recommendations.json").write_text(
        '[{"paper":{"arxiv_id":"2407.05600","version":1,"title":"GenArtist","authors":[],"abstract":"English abstract.",'
        '"primary_category":"cs.CV","categories":["cs.CV"],"published":"2024-07-08T00:00:00+00:00",'
        '"updated":"2024-07-08T00:00:00+00:00","abs_url":"https://arxiv.org/abs/2407.05600",'
        '"pdf_url":"https://arxiv.org/pdf/2407.05600","final_score":9.0},"verified":{}}]',
        encoding="utf-8",
    )
    (report_dir / "metadata.json").write_text(
        '{"paper":{"arxiv_id":"2407.05600","version":1,"title":"GenArtist","authors":[]},"verified":{}}',
        encoding="utf-8",
    )
    (report_dir / "report.html").write_text("<html></html>", encoding="utf-8")
    (report_dir / "report.md").write_text(
        "# GenArtist\n\n## 一句话总结\n\n该论文统一协调推理、工具调用与图像生成。原文 2 · PDF 第 1 页。\n\n---\n\n## 核心方法\n\n方法。\n",
        encoding="utf-8",
    )
    app = create_app(config_path)

    with TestClient(app) as client:
        response = client.get("/")
        reports_before = client.get("/reports?direction=")
        added = client.post("/api/library/add", data={"arxiv_id": "2407.05600"})
        reports_after = client.get("/reports?direction=")
        library = client.get("/library")

    assert response.status_code == 200
    assert "摘要精要" in response.text
    assert "该论文统一协调推理、工具调用与图像生成" in response.text
    summary = BeautifulSoup(response.text, "html.parser").select_one("#inspector-abstract").get_text(strip=True)
    assert summary == "该论文统一协调推理、工具调用与图像生成。"
    dashboard = BeautifulSoup(response.text, "html.parser")
    assert "重新生成报告" not in response.text
    assert dashboard.select_one("#inspector-report-form").has_attr("hidden")
    assert not dashboard.select_one("#inspector-report-open").has_attr("hidden")
    assert BeautifulSoup(reports_before.text, "html.parser").select_one(".report-action-regenerate")
    for page in (response, reports_before, library):
        assert not BeautifulSoup(page.text, "html.parser").select(
            'form[action="/api/zotero/save-paper"], form[action="/api/zotero/save-report"]'
        )
    assert dashboard.select_one('form[action="/api/zotero/save-today"]')
    assert "打开报告" in response.text
    assert "加入文献库" in reports_before.text
    assert added.status_code == 200 and added.json()["saved"] is True
    assert "已加入文献库（相关）" in reports_after.text
    assert "打开论文报告" in library.text


def test_dashboard_can_save_and_remove_paper_from_profile_library(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    date_dir = tmp_path / "run" / "2026-08-22"
    date_dir.mkdir(parents=True)
    (date_dir / "recommendations.json").write_text(
        '[{"profile_id":"agentict2i","paper":{"arxiv_id":"2407.05600","title":"GenArtist",'
        '"authors":[{"name":"Zhenyu Wang"}],"abstract":"","abstract_zh":"智能体图像生成摘要。",'
        '"recommendation_detail":"统一协调推理、工具调用和图像生成。","primary_category":"cs.CV",'
        '"categories":["cs.CV"],"published":"2024-07-08T00:00:00+00:00",'
        '"updated":"2024-07-08T00:00:00+00:00","abs_url":"https://arxiv.org/abs/2407.05600",'
        '"pdf_url":"https://arxiv.org/pdf/2407.05600","final_score":9.0},"verified":{}}]',
        encoding="utf-8",
    )
    app = create_app(config_path)

    with TestClient(app) as client:
        home = client.get("/")
        negative = client.post(
            "/api/feedback",
            data={"arxiv_id": "2407.05600", "verdict": "not_relevant"},
        )
        invalid_legacy = client.post(
            "/api/feedback",
            data={"arxiv_id": "2407.05600", "verdict": "must_read"},
        )
        saved = client.post("/api/library/toggle", data={"arxiv_id": "2407.05600"})
        library = client.get("/library")
        removed = client.post("/api/library/toggle", data={"arxiv_id": "2407.05600"})

    assert "加入文献库" in home.text
    dashboard = BeautifulSoup(home.text, "html.parser")
    assert not dashboard.select_one("#inspector-report-form").has_attr("hidden")
    assert dashboard.select_one("#inspector-report-open").has_attr("hidden")
    assert "必读" not in home.text
    assert "稍后读" not in home.text
    assert negative.status_code == 400
    assert "仅排除此论文" not in home.text
    assert invalid_legacy.status_code == 400
    assert saved.status_code == 200 and saved.json()["saved"] is True
    assert saved.json()["feedback"] is None
    assert "GenArtist" in library.text
    assert "智能体图像生成摘要" in library.text
    assert "生成论文报告" in library.text
    assert removed.status_code == 200 and removed.json()["saved"] is False


def test_report_only_save_localizes_library_card_from_report_sections(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    report_dir = tmp_path / "run" / "2026-08-24" / "reports" / "2607.19056-vector-bench"
    report_dir.mkdir(parents=True)
    (report_dir / "metadata.json").write_text(
        '{"paper":{"arxiv_id":"2607.19056","title":"Vector-Bench",'
        '"authors":[{"name":"Researcher"}],"abstract":"Long English abstract that should not be shown.",'
        '"primary_category":"cs.AI","categories":["cs.AI"],'
        '"published":"2026-07-01T00:00:00+00:00","updated":"2026-07-01T00:00:00+00:00",'
        '"abs_url":"https://arxiv.org/abs/2607.19056","pdf_url":"https://arxiv.org/pdf/2607.19056"},'
        '"verified":{}}',
        encoding="utf-8",
    )
    (report_dir / "report.html").write_text("<html></html>", encoding="utf-8")
    (report_dir / "report.md").write_text(
        "# Vector-Bench\n\n## 一句话总结\n\n该论文构建 SVG 精细编辑基准并评估局部修改能力。"
        "\n\n## 为什么值得阅读\n\n它能帮助分析智能体绘图系统是否只修改目标元素，同时保持其他内容不变。\n",
        encoding="utf-8",
    )
    app = create_app(config_path)

    with TestClient(app) as client:
        added = client.post("/api/library/add", data={"arxiv_id": "2607.19056"})
        library = client.get("/library")

    assert added.status_code == 200
    saved = PaperLibraryStore(tmp_path / "run", "agentict2i").all()["2607.19056"]
    assert "该论文构建 SVG 精细编辑基准" in library.text
    assert "它能帮助分析智能体绘图系统" in library.text
    assert "Long English abstract" not in library.text
    assert saved["paper"]["abstract_zh"].startswith("该论文构建")
    assert saved["paper"]["recommendation_detail"].startswith("它能帮助")


def test_library_page_repairs_existing_incomplete_report_entry(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    output_root = tmp_path / "run"
    report_dir = output_root / "2026-08-24" / "reports" / "2607.19056-vector-bench"
    report_dir.mkdir(parents=True)
    paper = {
        "arxiv_id": "2607.19056",
        "title": "Vector-Bench",
        "authors": [],
        "abstract": "English source abstract.",
        "primary_category": "cs.AI",
    }
    (report_dir / "metadata.json").write_text(
        json.dumps({"paper": paper, "verified": {}}, ensure_ascii=False),
        encoding="utf-8",
    )
    (report_dir / "report.html").write_text("<html></html>", encoding="utf-8")
    (report_dir / "report.md").write_text(
        "# Vector-Bench\n\n## 一句话总结\n\n中文精炼总结。"
        "\n\n## 为什么值得阅读\n\n中文保存价值。\n",
        encoding="utf-8",
    )
    PaperLibraryStore(output_root, "agentict2i").add(
        {"paper": paper, "verified": {}}, "AgenticT2I"
    )
    app = create_app(config_path)

    with TestClient(app) as client:
        library = client.get("/library")

    repaired = PaperLibraryStore(output_root, "agentict2i").all()["2607.19056"]["paper"]
    assert "中文精炼总结" in library.text
    assert "中文保存价值" in library.text
    assert repaired["abstract_zh"] == "中文精炼总结。"
    assert repaired["recommendation_detail"] == "中文保存价值。"


def test_save_discovery_settings_preserves_delivery_secrets_mapping(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)

    save_discovery_settings(config_path, {"recommendation_count": 7})

    payload = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert payload["discovery"]["recommendation_count"] == 7
    assert payload["delivery"]["password_env"] == "SMTP_PASSWORD"
    assert "password" not in payload["delivery"]


def test_invalid_graph_budget_returns_validation_error_without_saving(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text("output_dir: run\n", encoding="utf-8")
    app = create_app(config_path)
    form = _full_settings_form()
    form.update(citations_max_candidates="10", citations_max_nodes="50", citations_max_requests="20")
    original = config_path.read_bytes()
    with TestClient(app) as client:
        response = client.post("/settings/config", data=form)
    assert response.status_code == 400
    assert "候选额度" in response.json()["detail"]
    assert config_path.read_bytes() == original


def test_hybrid_settings_save_and_roundtrip_through_active_profile(tmp_path: Path) -> None:
    from paperloom.config import load_config
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    app = create_app(config_path)
    form = _full_settings_form()
    form.update(discovery_provider="hybrid", alphaxiv_max_candidates="12", alphaxiv_minimum_concept_groups="0",
                scoring_workers="2")
    with TestClient(app) as client:
        response = client.post("/settings/config", data=form, follow_redirects=False)
        assert response.status_code == 303
        config = load_config(config_path)
        assert config.discovery.provider == "hybrid"
        assert config.discovery.alphaxiv_max_candidates == 12
        assert config.discovery.alphaxiv_minimum_concept_groups == 0
        assert config.llm.scoring_workers == 2
        settings = client.get("/settings").text
        assert 'name="scoring_workers" min="1" max="8" value="2"' in settings
        assert 'value="hybrid" selected' in settings


def test_gui_pages_render_and_secrets_are_not_exposed(tmp_path: Path, monkeypatch) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    monkeypatch.setenv("SMTP_PASSWORD", "never-render-this-secret")
    app = create_app(config_path)

    with TestClient(app) as client:
        for path in ["/", "/reports", "/weekly", "/versions", "/citations", "/generate", "/profiles", "/settings", "/status"]:
            response = client.get(path)
            assert response.status_code == 200
            assert "never-render-this-secret" not in response.text
        assert client.get("/settings").headers["cache-control"] == "no-store"

        invalid = client.post("/api/jobs/report", data={"arxiv_id": "not-an-id"})
        assert invalid.status_code == 400


def test_redesigned_ui_uses_research_workspace_and_local_icon_library(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    app = create_app(config_path)

    with TestClient(app) as client:
        home = client.get("/")
        reports = client.get("/reports")
        settings = client.get("/settings")
        icon_css = client.get("/static/vendor/fontawesome/css/all.min.css")
        tokens_css = client.get("/static/tokens.css")
        app_css = client.get("/static/app.css")
        scale_css = client.get("/static/ui-scale.css")
        app_icon = client.get("/static/app-icon.ico")

    assert "primary-nav" in home.text
    assert "vendor/fontawesome/css/all.min.css" in home.text
    assert "app-icon.ico" in home.text
    assert "tokens.css?v=" in home.text and "app.css?v=" in home.text and "app.js?v=" in home.text
    assert "literature-workspace" not in home.text  # empty test data uses the intentional empty state
    assert "paper-grid" not in home.text
    assert "report-table" not in reports.text  # empty report library uses the intentional empty state
    assert "settings-shell" in settings.text
    assert "settings-jump" not in settings.text
    assert icon_css.status_code == 200
    assert tokens_css.status_code == 200
    assert "@layer tokens, legacy, shell, primitives;" in tokens_css.text
    assert "--interface-font-size" in tokens_css.text
    assert app_css.status_code == 200
    assert app_css.text.lstrip().startswith("@layer legacy")
    assert ":root{" not in app_css.text
    assert "@media(min-width:2000px)" in app_css.text
    assert scale_css.status_code == 200
    assert "Font Awesome 5 Free" in icon_css.text
    assert app_icon.status_code == 200
    assert app_icon.headers["content-type"] in {"image/vnd.microsoft.icon", "image/x-icon"}


def test_gui_updates_all_config_sections(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    app = create_app(config_path)
    form = _full_settings_form()
    form["jobs_max_parallel"] = "4"

    with TestClient(app) as client:
        response = client.post(
            "/settings/config",
            data=form,
            follow_redirects=False,
        )

    assert response.status_code == 303
    payload = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    profile = yaml.safe_load((tmp_path / "profiles" / "agentict2i.yaml").read_text(encoding="utf-8"))
    assert profile["discovery"]["positive_keywords"] == ["agent", "image editing"]
    assert profile["discovery"]["recommendation_count"] == 8
    assert profile["discovery"]["concept_groups"] == [["agent", "llm"], ["image generation", "image editing"]]
    assert profile["ranking"]["llm_rerank"] is True
    assert payload["llm"]["model"] == "test-model"
    assert payload["metadata"]["verify_venue"] is True
    assert payload["metadata"]["semantic_scholar_min_interval"] == 1.1
    assert payload["metadata"]["semantic_scholar_max_retries"] == 3
    assert payload["pdf"]["max_pages"] == 60
    assert payload["delivery"]["smtp_host"] == "smtp.qq.com"
    assert payload["delivery"]["password_env"] == "SMTP_PASSWORD"
    assert payload["zotero"]["enabled"] is True
    assert payload["zotero"]["pdf_attachment_mode"] == "imported_file"
    assert payload["obsidian"]["enabled"] is False
    assert payload["obsidian"]["root_folder"] == "PaperLoom"
    assert "jobs" not in payload
    assert app.state.jobs.max_parallel is None
    assert payload["weekly"]["enabled"] is True
    assert payload["weekly"]["weekday"] == 6
    assert payload["version_tracking"]["max_tracked"] == 50
    assert payload["citations"]["max_similar"] == 15


def test_job_manager_runs_in_parallel_and_merges_duplicate_targets(tmp_path: Path) -> None:
    manager = JobManager(tmp_path, max_parallel=2)
    started = [threading.Event() for _ in range(3)]
    release = threading.Event()

    def task(index: int):
        def run() -> Path:
            started[index].set()
            release.wait(timeout=3)
            return tmp_path / f"result-{index}.html"

        return run

    first = manager.submit("report", "arXiv:1", task(0))
    duplicate = manager.submit("report", "arXiv:1", task(0))
    second = manager.submit("report", "arXiv:2", task(1))
    third = manager.submit("report", "arXiv:3", task(2))

    assert duplicate.id == first.id
    assert started[0].wait(1) and started[1].wait(1)
    assert started[2].wait(0.1) is False
    assert manager.get(third.id).status == "queued"

    manager.set_max_parallel(3)
    assert started[2].wait(1)
    release.set()
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if all(manager.get(job.id).status == "succeeded" for job in (first, second, third)):
            break
        time.sleep(0.02)
    assert all(manager.get(job.id).status == "succeeded" for job in (first, second, third))
    manager.executor.shutdown(wait=True)


def test_job_manager_reports_progress_and_cooperatively_cancels_running_job(tmp_path: Path) -> None:
    manager = JobManager(tmp_path, max_parallel=1)
    progress_sent = threading.Event()
    continue_work = threading.Event()

    def task() -> Path:
        task_progress("正在处理第一阶段…", 25)
        progress_sent.set()
        continue_work.wait(2)
        task_progress("不应执行的第二阶段", 75)
        return tmp_path / "result.html"

    job = manager.submit("report", "arXiv:1", task)
    assert progress_sent.wait(1)
    assert manager.get(job.id).progress == 25
    assert manager.get(job.id).detail == "正在处理第一阶段…"
    assert manager.cancel(job.id).status == "cancelling"
    continue_work.set()

    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and manager.get(job.id).status != "cancelled":
        time.sleep(0.01)
    assert manager.get(job.id).status == "cancelled"
    assert manager.get(job.id).result_url is None
    manager.executor.shutdown(wait=True)


def test_job_manager_cancels_queued_job_without_running_it(tmp_path: Path) -> None:
    manager = JobManager(tmp_path, max_parallel=1)
    release = threading.Event()
    started = threading.Event()
    manager.submit("report", "running", lambda: (release.wait(2), tmp_path / "done.html")[1])
    pending = manager.submit(
        "report",
        "pending",
        lambda: (started.set(), tmp_path / "unexpected.html")[1],
    )

    cancelled = manager.cancel(pending.id)
    assert cancelled.status == "cancelled"
    assert started.wait(0.1) is False
    release.set()
    manager.executor.shutdown(wait=True)


def test_background_jobs_ignore_legacy_limit_and_start_more_than_eight_tasks(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    original = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    original["jobs"] = {"max_parallel": 1}
    config_path.write_text(yaml.safe_dump(original), encoding="utf-8")
    app = create_app(config_path)
    release = threading.Event()
    started = [threading.Event() for _ in range(12)]

    def task(index):
        def run():
            started[index].set()
            assert release.wait(10)
            return None
        return run

    with TestClient(app) as client:
        try:
            page = BeautifulSoup(client.get("/generate").text, "html.parser")
            assert page.select_one("#jobs-max-parallel") is None
            settings = BeautifulSoup(client.get("/settings").text, "html.parser")
            assert settings.select_one('[name="jobs_max_parallel"]') is None
            assert client.post("/api/jobs/parallelism", data={"max_parallel": 1}).status_code == 405
            submitted = [app.state.jobs.submit("report", f"task-{i}", task(i)) for i in range(12)]
            assert all(event.wait(2) for event in started)
            assert all(app.state.jobs.get(job.id).status == "running" for job in submitted)
            assert app.state.jobs.max_parallel is None
        finally:
            release.set()
            app.state.jobs.executor.shutdown(wait=True)
    restarted = create_app(config_path)
    with TestClient(restarted):
        assert restarted.state.jobs.max_parallel is None


def test_job_cancel_api_and_generate_page_expose_cancel_state(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    app = create_app(config_path)
    app.state.jobs.set_max_parallel(1)
    release = threading.Event()
    started = threading.Event()

    def task() -> Path:
        task_progress("正在等待外部服务…", 35)
        task_warning("测试组件", "组件已降级，任务继续运行")
        started.set()
        release.wait(2)
        task_progress("继续处理", 60)
        return tmp_path / "result.html"

    with TestClient(app) as client:
        job = app.state.jobs.submit("report", "arXiv:1", task)
        assert started.wait(1)
        page = client.get("/generate")
        assert 'data-cancel-job="' + job.id + '"' in page.text
        assert "35% · 正在等待外部服务…" in page.text
        assert "测试组件" in page.text
        assert "组件已降级，任务继续运行" in page.text

        response = client.post(f"/api/jobs/{job.id}/cancel")
        assert response.status_code == 200
        assert response.json()["status"] == "cancelling"
        assert "当前步骤结束后将停止" in response.json()["detail"]
        release.set()

        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            payload = client.get(f"/api/jobs/{job.id}").json()
            if payload["status"] == "cancelled":
                break
            time.sleep(0.01)
        assert payload["status"] == "cancelled"


def test_all_queued_jobs_keep_submission_profile_and_distinct_identity(tmp_path, monkeypatch):
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    app = create_app(config_path)
    app.state.jobs.set_max_parallel(1)
    release = threading.Event()
    started = threading.Event()
    received = []

    class Runner:
        def __init__(self, config, root):
            self.config = config

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def finish(self, *args, **kwargs):
            received.append(self.config.profile_id)
            return tmp_path / "run" / "result.html"

        build_arxiv_id = run = generate = check = sync_all = finish

    for module, name in (("discovery.pipeline", "DailyPipeline"), ("reports.report_builder", "PaperReportBuilder"), ("reports.weekly", "WeeklySynthesizer"),
                         ("web.routes.versions", "VersionTracker"), ("web.routes.related_work", "CitationExplorer"), ("web.routes.jobs", "ObsidianExporter")):
        monkeypatch.setattr(f"paperloom.{module}.{name}", Runner)

    def block():
        started.set()
        assert release.wait(10)
        return tmp_path / "run" / "block.html"

    (tmp_path / "profiles" / "beta.yaml").write_text(
        yaml.safe_dump({"id": "beta", "name": "Beta", "discovery": {}, "ranking": {}}), encoding="utf-8")
    with TestClient(app) as client:
        app.state.jobs.submit("report", "block", block)
        assert started.wait(2)
        try:
            original = []
            other = []
            for kind in ("report", "digest", "weekly", "versions", "citation", "obsidian"):
                response = client.post(f"/api/jobs/{kind}", data={"arxiv_id": "2609.00001"})
                assert response.status_code == 202
                original.append(response.json()["id"])
            client.post("/profiles/beta/activate", follow_redirects=False)
            for kind in ("report", "digest", "weekly", "versions", "citation", "obsidian"):
                response = client.post(f"/api/jobs/{kind}", data={"arxiv_id": "2609.00001"})
                other.append(response.json()["id"])
            assert not set(original) & set(other)
        finally:
            release.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and len(received) < 12:
            time.sleep(0.01)
        assert received == ["agentict2i"] * 6 + ["beta"] * 6


def test_history_report_captures_selected_day_before_queue_execution(tmp_path, monkeypatch):
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    app = create_app(config_path)
    app.state.jobs.set_max_parallel(1)
    release, completed = threading.Event(), threading.Event()
    received = []

    class Pipeline:
        def __init__(self, *args):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def build_arxiv_id(self, aid, *, snapshot):
            received.append((aid, snapshot.version if snapshot else None))
            completed.set()
            return tmp_path / "run" / "report.md"

    monkeypatch.setattr("paperloom.reports.report_builder.PaperReportBuilder", Pipeline)
    raw = {"arxiv_id": "2609.00001", "title": "Historical paper", "metadata_status": "complete", "version": 2,
           "authors": [{"name": "A"}], "abstract": "Full abstract", "abstract_zh": "摘要", "recommendation_detail": "推荐",
           "primary_category": "cs.AI", "categories": ["cs.AI"], "final_score": 5,
           "published": "2026-09-01T00:00:00+00:00", "updated": "2026-09-02T00:00:00+00:00",
           "abs_url": "https://arxiv.org/abs/2609.00001v2", "pdf_url": "https://arxiv.org/pdf/2609.00001v2"}
    old_path = tmp_path / "run" / "2026-09-14" / "recommendations-agentict2i.json"
    write_json(old_path, [{"profile_id": "agentict2i", "paper": raw, "verified": {}}])
    write_json(tmp_path / "run" / "2026-09-15" / "recommendations-agentict2i.json",
               [{"profile_id": "agentict2i", "paper": {**raw, "version": 4}, "verified": {}}])
    with TestClient(app) as client:
        app.state.jobs.submit("report", "hold", lambda: (release.wait(5), tmp_path / "run" / "hold.html")[1])
        try:
            page = client.get("/?date=2026-09-14")
            assert 'name="source_date" value="2026-09-14"' in page.text
            assert 'name="arxiv_id" value="2609.00001v2"' in page.text
            response = client.post("/api/jobs/report", data={"arxiv_id": "2609.00001v2",
                                   "origin": "recommendation", "source_date": "2026-09-14"})
            assert response.status_code == 202
            write_json(old_path, [])
        finally:
            release.set()
        assert completed.wait(3)
        assert received == [("2609.00001v2", 2)]


def test_queue_close_cancels_pending_jobs_without_dispatching_after_shutdown(tmp_path):
    manager = JobManager(tmp_path, max_parallel=1)
    started, release, completed = threading.Event(), threading.Event(), threading.Event()
    def running():
        started.set()
        release.wait(5)
        completed.set()
        return tmp_path / "done.html"
    manager.submit("report", "running", running)
    # A submitted worker can still be waiting at the pre-start cancellation check.
    assert started.wait(2)
    pending = manager.submit("report", "pending", lambda: (_ for _ in ()).throw(AssertionError("cancelled")))
    manager.close()
    release.set()
    assert completed.wait(2)
    assert manager.get(pending.id).status == "failed"
    manager.executor.shutdown(wait=True)


def test_gui_can_switch_research_profiles(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    app = create_app(config_path)
    second = {
        "id": "world-models",
        "name": "World Models",
        "description": "Embodied world models",
        "source": {"keywords": ["world model"], "reference_papers": []},
        "discovery": {
            "interest_description": "Embodied world models",
            "arxiv_categories": ["cs.RO"],
            "positive_keywords": ["world model"],
            "recommendation_count": 6,
        },
        "ranking": {},
    }
    (tmp_path / "profiles" / "world-models.yaml").write_text(
        yaml.safe_dump(second, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )

    with TestClient(app) as client:
        response = client.post("/profiles/world-models/activate", follow_redirects=False)
        page = client.get("/profiles")

    assert response.status_code == 303
    assert (tmp_path / "profiles" / "active.txt").read_text(encoding="utf-8").strip() == "world-models"
    assert "World Models · 当前方向" in page.text
    assert "cs.RO" in yaml.safe_dump(yaml.safe_load((tmp_path / "profiles" / "world-models.yaml").read_text(encoding="utf-8")))


def test_gui_creates_profile_from_keywords_and_references(tmp_path: Path, monkeypatch) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)

    from types import SimpleNamespace
    from paperloom.runtime.research_clients import ResearchClients
    from paperloom.papers.models import Paper
    reference = Paper("2407.05600", "Reference", [], "Robot world models", ["cs.RO"], "cs.RO", None, None, "", "")
    monkeypatch.setattr(ResearchClients, "llm", property(lambda self: SimpleNamespace(enabled=False)))
    monkeypatch.setattr(ResearchClients, "arxiv", property(lambda self: SimpleNamespace(get=lambda aid: reference)))
    monkeypatch.setattr(ResearchClients, "alphaxiv", property(lambda self: SimpleNamespace(enabled=False)))
    app = create_app(config_path)

    with TestClient(app) as client:
        response = client.post(
            "/profiles/create",
            data={
                "name": "Robot Agents",
                "description": "Robotic agent learning",
                "keywords": "robot agent\nworld model",
                "reference_ids": "2407.05600",
                "negative_keywords": "survey",
                "recommendation_count": "7",
                "activate": "true",
            },
            follow_redirects=False,
        )

    assert response.status_code == 303
    saved = yaml.safe_load((tmp_path / "profiles" / "drafts" / "robot-agents.yaml").read_text(encoding="utf-8"))
    assert saved["source"]["keywords"] == ["robot agent", "world model"]
    assert saved["source"]["reference_papers"][0]["arxiv_id"] == "2407.05600"
    assert (tmp_path / "profiles" / "active.txt").read_text(encoding="utf-8").strip() != "robot-agents"
    assert saved["status"] == "ready"


def test_gui_updates_credentials_without_rendering_existing_values(tmp_path: Path, monkeypatch) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    env_path = tmp_path / ".env"
    env_path.write_text("LLM_API_KEY=old-secret\nUNRELATED=keep\nSEMANTIC_SCHOLAR_API_KEY=remove-me\n", encoding="utf-8")
    monkeypatch.setenv("LLM_API_KEY", "old-secret")
    monkeypatch.setenv("SEMANTIC_SCHOLAR_API_KEY", "remove-me")
    app = create_app(config_path)

    with TestClient(app) as client:
        page = client.get("/settings")
        assert "old-secret" not in page.text
        assert "remove-me" not in page.text
        response = client.post(
            "/settings/credentials",
            data={
                "llm_api_key": "new-secret",
                "clear_semantic_scholar_api_key": "true",
            },
            follow_redirects=False,
        )

    assert response.status_code == 303
    env_text = env_path.read_text(encoding="utf-8")
    assert "LLM_API_KEY=new-secret" in env_text
    assert "UNRELATED=keep" in env_text
    assert "remove-me" not in env_text
    assert "SEMANTIC_SCHOLAR_API_KEY=" not in env_text


def test_credentials_reveal_is_explicit_scoped_and_not_cached(tmp_path: Path, monkeypatch) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["llm"] = {"api_key_env": "CUSTOM_LLM_KEY"}
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    monkeypatch.setenv("CUSTOM_LLM_KEY", 'fixture-secret-<>&"')
    monkeypatch.setenv("LLM_API_KEY", "other-key")
    monkeypatch.setenv("UNRELATED_SECRET", "must-not-be-readable")
    monkeypatch.setenv("QQ_EMAIL", "fixture@example.com")
    monkeypatch.setenv("LLM_BASE_URL", "https://fixture.example/v1")
    app = create_app(config_path)
    with TestClient(app) as client:
        page = client.get("/settings")
        assert "fixture-secret" not in page.text
        assert "fixture@example.com" not in page.text
        soup = BeautifulSoup(page.text, "html.parser")
        field = soup.select_one('#credential-llm_api_key')
        assert field["type"] == "password" and field["value"] == ""
        assert field["placeholder"] == "********"
        assert not field.has_attr("name")
        stored = soup.select_one('input[name="llm_api_key"]')
        assert stored["type"] == "hidden" and stored["value"] == ""
        assert soup.select_one('[aria-controls="credential-llm_api_key"]')["type"] == "button"
        for name, expected in [
            ("llm_api_key", 'fixture-secret-<>&"'),
            ("email_address", "fixture@example.com"),
            ("llm_base_url", "https://fixture.example/v1"),
        ]:
            response = client.post("/settings/credentials/reveal", data={"field": name})
            assert response.status_code == 200
            assert response.json() == {"value": expected}
            assert response.headers["cache-control"] == "no-store"
        assert client.get("/settings/credentials/reveal").status_code == 405
        assert client.post("/settings/credentials/reveal", data={"field": "UNRELATED_SECRET"}).status_code == 400
        assert client.post("/settings/credentials/reveal", data={"field": "llm_api_key"},
                           headers={"Origin": "https://external.example"}).status_code == 403
        assert client.post("/settings/credentials/reveal", data={"field": "llm_api_key"},
                           headers={"Host": "external.example"}).status_code == 400
        assert client.post("/settings/credentials/reveal", data={"field": "llm_api_key"},
                           headers={"X-Paperloom-Profile": "stale-profile"}).status_code == 409


def test_credentials_reveal_edit_save_and_clear_roundtrip(tmp_path: Path, monkeypatch) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    monkeypatch.setenv("LLM_API_KEY", "old-fixture")
    monkeypatch.setenv("LLM_BASE_URL", "https://old.example/v1")
    env_path = tmp_path / ".env"
    env_path.write_text("LLM_API_KEY=old-fixture\nLLM_BASE_URL=https://old.example/v1\nUNRELATED=keep\n", encoding="utf-8")
    app = create_app(config_path)
    with TestClient(app) as client:
        assert client.post("/settings/credentials/reveal", data={"field": "llm_api_key"}).json()["value"] == "old-fixture"
        response = client.post("/settings/credentials", data={"llm_api_key": "new-fixture", "llm_base_url": ""},
                               follow_redirects=False)
        assert response.status_code == 303
        assert client.post("/settings/credentials/reveal", data={"field": "llm_api_key"}).json()["value"] == "new-fixture"
        assert client.post("/settings/credentials/reveal", data={"field": "llm_base_url"}).json()["value"] == "https://old.example/v1"
        assert "LLM_API_KEY=new-fixture" in env_path.read_text(encoding="utf-8")
        # Clear takes precedence even when a revealed value is submitted.
        client.post("/settings/credentials", data={"llm_api_key": "new-fixture", "clear_llm_api_key": "true"})
        assert client.post("/settings/credentials/reveal", data={"field": "llm_api_key"}).json() == {"value": ""}
        env_text = env_path.read_text(encoding="utf-8")
        assert "LLM_API_KEY=" not in env_text and "UNRELATED=keep" in env_text
        assert "new-fixture" not in client.get("/settings").text


def test_gui_rejects_cross_site_mutations(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    app = create_app(config_path)

    with TestClient(app) as client:
        response = client.post(
            "/settings/config",
            headers={"Origin": "https://malicious.example", "Sec-Fetch-Site": "cross-site"},
            data={
                "interest_description": "Changed",
                "recommendation_count": "1",
                "lookback_days": "1",
            },
        )

    assert response.status_code == 403
    payload = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert payload["discovery"]["interest_description"] == "AgenticT2I"


def test_zotero_save_reports_unavailable_before_downloading_pdf(tmp_path: Path, monkeypatch) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    date_dir = tmp_path / "run" / "2026-08-19"
    date_dir.mkdir(parents=True)
    (date_dir / "recommendations.json").write_text(
        '[{"paper":{"arxiv_id":"2407.05600","title":"Paper","authors":[],"abstract":"",'
        '"primary_category":"cs.CV","published":"2024-07-08T00:00:00+00:00",'
        '"abs_url":"https://arxiv.org/abs/2407.05600","pdf_url":"https://arxiv.org/pdf/2407.05600"},'
        '"verified":{}}]',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "paperloom.integrations.zotero.ZoteroClient.status",
        lambda self: {"ready": False, "authorized": False},
    )
    app = create_app(config_path)

    with TestClient(app) as client:
        response = client.post("/api/zotero/save-paper", data={"arxiv_id": "2407.05600"})

    assert response.status_code == 503
    assert "Zotero 未运行" in response.json()["detail"]
    assert not (tmp_path / "run" / "zotero-cache").exists()


def test_settings_only_probes_zotero_on_demand(tmp_path: Path, monkeypatch) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    calls = []

    def offline(client):
        calls.append(client)
        return {"ready": False, "authorized": False, "detail": "ConnectTimeout"}

    monkeypatch.setattr("paperloom.integrations.zotero.ZoteroClient.status", offline)
    with TestClient(create_app(config_path)) as client:
        assert client.get("/settings").status_code == 200
        assert not calls
        response = client.get("/api/zotero/status")
        assert response.json() == {"ready": False, "authorized": False}
        assert len(calls) == 1


def test_zotero_collections_endpoint_returns_picker_tree(tmp_path: Path, monkeypatch) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    monkeypatch.setattr(
        "paperloom.integrations.zotero.ZoteroClient.status",
        lambda self: {"ready": True, "authorized": True},
    )
    monkeypatch.setattr(
        "paperloom.integrations.zotero.ZoteroClient.list_collections",
        lambda self: [
            {"key": "AIROOT01", "name": "AI", "parent_key": "", "label": "AI"},
            {"key": "AGENTS01", "name": "Agents", "parent_key": "AIROOT01", "label": "AI / Agents"},
        ],
    )
    app = create_app(config_path)

    with TestClient(app) as client:
        response = client.get("/api/zotero/collections")

    assert response.status_code == 200
    assert response.json()["default_name"] == "PaperLoom"
    assert response.json()["collections"][1]["label"] == "AI / Agents"


def test_update_dotenv_preserves_unrelated_entries_and_clear_is_explicit(tmp_path: Path, monkeypatch) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text("# comment\nKEEP=value\nSECRET=old\n", encoding="utf-8")
    monkeypatch.setenv("SECRET", "old")

    update_dotenv(env_path, {"NEW_KEY": "new-value"}, {"SECRET"})

    text = env_path.read_text(encoding="utf-8")
    assert "# comment" in text
    assert "KEEP=value" in text
    assert "NEW_KEY=new-value" in text
    assert "SECRET=" not in text


def test_artifacts_allowlist_blocks_internal_state_and_protects_html_with_csp(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    output_root = tmp_path / "run"
    (output_root / ".desktop-gui").mkdir(parents=True, exist_ok=True)
    (output_root / ".desktop-gui" / "gui-8765.json").write_text('{"nonce": "secret"}', encoding="utf-8")
    (output_root / "collaboration.json").write_text('{"secret": true}', encoding="utf-8")
    (output_root / "reading-state-default.json").write_text('{"version": 1}', encoding="utf-8")
    (output_root / "2026-12-07" / "reports" / "sample").mkdir(parents=True, exist_ok=True)
    (output_root / "2026-12-07" / "reports" / "sample" / "report.md").write_text("# Sample", encoding="utf-8")
    (output_root / "2026-12-07" / "reports" / "sample" / "report.html").write_text("<h1>Sample</h1>", encoding="utf-8")
    (output_root / "versions").mkdir(parents=True, exist_ok=True)
    (output_root / "versions" / "index-demo.html").write_text("<h1>Demo</h1>", encoding="utf-8")

    app = create_app(config_path)
    with TestClient(app) as client:
        assert client.get("/artifacts/.desktop-gui/gui-8765.json").status_code == 404
        assert client.get("/artifacts/collaboration.json").status_code == 404
        assert client.get("/artifacts/reading-state-default.json").status_code == 404
        report_res = client.get("/artifacts/2026-12-07/reports/sample/report.html")
        assert report_res.status_code == 200
        assert "script-src 'self'" in report_res.headers["content-security-policy"]
        version_res = client.get("/artifacts/versions/index-demo.html")
        assert version_res.status_code == 200
        assert "script-src 'self'" in version_res.headers["content-security-policy"]


def test_activate_profile_rejects_backslash_open_redirect(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    _write_config(config_path)
    app = create_app(config_path)
    active_id = app.state.profiles.list()[0]["id"]
    with TestClient(app) as client:
        response = client.post(
            f"/profiles/{active_id}/activate",
            data={"next": r"/\evil.example"},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert response.headers["location"].startswith("/profiles?switched=")


def test_reading_state_lock_is_reentrant_within_same_thread_and_marks_reject_bool(tmp_path: Path) -> None:
    from paperloom.papers.reading_state import _locked
    from paperloom.reports.report_marks import ReportMarkStore

    lock_file = tmp_path / "state.lock"
    with _locked(lock_file):
        with _locked(lock_file):
            entered = True
    assert entered is True

    marks = ReportMarkStore(tmp_path)
    with pytest.raises(ValueError):
        marks.update("arxiv:2407.05600", None, True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        marks.update("arxiv:2407.05600", None, 2.5)  # type: ignore[arg-type]
    assert marks.update("arxiv:2407.05600", "focus", 4) == {"mark": "focus", "rating": 4}
