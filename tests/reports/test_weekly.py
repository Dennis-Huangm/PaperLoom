from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

from paperloom.config import AppConfig, WeeklyConfig
from paperloom.papers.library import PaperLibraryStore
from paperloom.papers.models import Paper, VerifiedMetadata
from paperloom.reports.report_excerpts import weekly_excerpt
from paperloom.reports.report_publication import ReportPublisher
from paperloom.reports.synthesis import FactDossier
from paperloom.reports.tables import ReportTables
from paperloom.utils import read_json, write_json
from paperloom.reports.weekly import WeeklySynthesizer


def test_weekly_prompt_and_sources_include_late_results_and_limits(tmp_path):
    paper = {"arxiv_id": "2608.00001", "title": "Example", "version": 2}
    day = tmp_path / "2026-08-17"
    write_json(day / "recommendations-alpha.json", [{"paper": paper}])
    report = day / "reports" / "example"
    write_json(report / "metadata.json", {"paper": paper, "profile_id": "alpha"})
    body = ("## 核心方法\n<!-- method-figures -->\n" + "方法图。" * 500 + "\n<!-- /method-figures -->\n"
            + "方法使用双盲抽样。" + "长方法段。" * 1000
            + "\n~~~text\n## 关键结果\n示例输出\n~~~\n## 关键结果\n提升 19%\n## 局限性\n仅测试英语")
    (report / "report.md").write_text(body, encoding="utf-8")
    config = AppConfig(output_dir=str(tmp_path), profile_id="alpha")
    config.weekly.include_deep_reports = True
    model = SimpleNamespace(enabled=True, chat=Mock(return_value="# 周报"))
    service = WeeklySynthesizer(config, tmp_path, clients=SimpleNamespace(llm=model))
    html = service.generate(datetime(2026, 8, 17, 12, tzinfo=ZoneInfo(config.timezone)))
    source, = read_json(html.parent / "sources.json")["report_excerpts"]
    excerpt = source["prompt_excerpt"]
    assert 0 < len(excerpt) <= 1800
    assert "提升 19%" in excerpt and "仅测试英语" in excerpt and "双盲抽样" in excerpt
    assert excerpt in model.chat.call_args.args[1]
    assert source["excerpt"] == body[:3500]


def test_weekly_excerpt_covers_published_fact_dossier():
    paper = Paper.from_dict({"arxiv_id": "2608.00001", "title": "Example", "version": 2})
    metadata = VerifiedMetadata(title=paper.title)
    tables = ReportTables(())
    shard = ("## 核心方法、算法步骤与附录发现\n" + "较长的方法。" * 800
             + "\n## 实验设置与原始表格\n英语测试集\n## 关键结果与审稿疑点信号\n准确率 91%"
             + "\n## 作者明确陈述的局限性与可复现性\n未测试跨领域迁移")
    dossier = FactDossier((shard,), tables, shard)
    published = ReportPublisher(paper, metadata, [], tables).prepare(dossier.as_fallback_report(paper, metadata))
    excerpt = weekly_excerpt(published, 1125)
    assert len(excerpt) <= 1125
    assert all(term in excerpt for term in ("较长的方法", "英语测试集", "准确率 91%", "未测试跨领域迁移"))


def test_weekly_fallback_collects_recommendations_and_feedback(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    output = tmp_path / "run"
    date_dir = output / "2026-08-17"
    write_json(
        date_dir / "recommendations.json",
        [
            {
                "profile_id": "agentict2i",
                "paper": {
                    "arxiv_id": "2407.05600",
                    "title": "GenArtist",
                    "abstract": "Agentic image generation.",
                    "primary_category": "cs.CV",
                    "abs_url": "https://arxiv.org/abs/2407.05600",
                    "final_score": 9.5,
                    "recommendation_reason": "Relevant",
                },
                "verified": {"venue": "NeurIPS"},
            },
            {
                "profile_id": "another-profile",
                "paper": {
                    "arxiv_id": "2501.00001",
                    "title": "Other Profile Paper",
                    "primary_category": "cs.RO",
                    "abs_url": "https://arxiv.org/abs/2501.00001",
                    "final_score": 10,
                },
                "verified": {},
            },
        ],
    )
    PaperLibraryStore(output, "agentict2i").add(
        {
            "paper": {
                "arxiv_id": "2407.05600",
                "title": "GenArtist",
                "abstract": "",
                "primary_category": "cs.CV",
                "abs_url": "https://arxiv.org/abs/2407.05600",
            }
        },
        "AgenticT2I",
    )
    config = AppConfig(
        output_dir=str(output),
        profile_id="agentict2i",
        profile_name="AgenticT2I",
        weekly=WeeklyConfig(days=7),
    )
    now = datetime(2026, 8, 19, 12, tzinfo=ZoneInfo("Asia/Shanghai"))

    report = WeeklySynthesizer(config, tmp_path).generate(now)

    markdown = report.with_suffix(".md").read_text(encoding="utf-8")
    metadata = read_json(report.parent / "metadata.json", {})
    assert report.exists()
    assert "GenArtist" in markdown
    assert "Other Profile Paper" not in markdown
    assert "本周必读" in markdown
    assert metadata["paper_count"] == 1
    assert metadata["papers"][0]["preference"] == "relevant"


def test_weekly_prefers_profile_specific_daily_file(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    output = tmp_path / "run"
    date_dir = output / "2026-08-17"
    own = {
        "profile_id": "vision-agents",
        "paper": {
            "arxiv_id": "2608.00001",
            "title": "Own Direction Paper",
            "abstract": "Visual agent.",
            "primary_category": "cs.CV",
            "abs_url": "https://arxiv.org/abs/2608.00001",
            "final_score": 9.0,
        },
        "verified": {},
    }
    other = {
        "profile_id": "robotics",
        "paper": {
            "arxiv_id": "2608.00002",
            "title": "Other Direction Paper",
            "primary_category": "cs.RO",
            "abs_url": "https://arxiv.org/abs/2608.00002",
            "final_score": 10.0,
        },
        "verified": {},
    }
    write_json(date_dir / "recommendations-vision-agents.json", [own])
    write_json(date_dir / "recommendations.json", [other])
    config = AppConfig(
        output_dir=str(output),
        profile_id="vision-agents",
        profile_name="Vision Agents",
        weekly=WeeklyConfig(days=7),
    )

    report = WeeklySynthesizer(config, tmp_path).generate(
        datetime(2026, 8, 19, 12, tzinfo=ZoneInfo("Asia/Shanghai"))
    )

    markdown = report.with_suffix(".md").read_text(encoding="utf-8")
    assert "Own Direction Paper" in markdown
    assert "Other Direction Paper" not in markdown
