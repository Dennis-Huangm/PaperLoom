"""Regressions for retained user data and exact report/revision selection."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from paperloom.discovery.abstracts import localize_abstracts
from paperloom.config import AppConfig
from paperloom.papers.models import Author, Paper, VerifiedMetadata
from paperloom.discovery.pipeline import DailyPipeline
from paperloom.papers.storage import read_recommendations
from paperloom.utils import read_json, write_json
from paperloom.reports.weekly import WeeklySynthesizer


def paper(version=2, aid="2609.00001"):
    now = datetime(2026, 9, 23, tzinfo=timezone.utc)
    return Paper(aid, "Shared Paper", [Author("Author")], "Source abstract",
                 ["cs.AI"], "cs.AI", now, now,
                 f"https://arxiv.org/abs/{aid}v{version}",
                 f"https://arxiv.org/pdf/{aid}v{version}", version=version)


def config(tmp_path, profile="a"):
    return AppConfig(output_dir=str(tmp_path / "run"), profile_id=profile, profile_name=profile)


def report(tmp_path, profile="a", version=2, text="RIGHT", day="2026-09-23"):
    folder = tmp_path / "run" / day / "reports" / f"2609.00001-v{version}-{profile}-shared"
    write_json(folder / "metadata.json", {"profile_id": profile,
               "profile_name": profile, "paper": paper(version).to_dict(), "verified": {}})
    (folder / "report.md").write_text(
        f"# Shared Paper\n\n## 一句话总结\n\n{text}\n\n## 为什么值得阅读\n\n{text}\n", encoding="utf-8")
    (folder / "report.html").write_text(text, encoding="utf-8")
    (folder / "paper.pdf").write_bytes(f"PDF-{text}".encode())
    return folder / "report.md"


def test_abstract_and_weekly_evidence_matches_profile_and_revision(tmp_path):
    report(tmp_path, "a", 2, "RIGHT")
    report(tmp_path, "a", 9, "WRONG_REVISION")
    report(tmp_path, "z", 2, "WRONG_PROFILE")
    cfg = config(tmp_path)
    item = {"paper": paper(2).to_dict()}
    localize_abstracts(cfg, tmp_path / "run", [item], generate=False)
    assert item["paper"]["abstract_zh"] == "RIGHT"
    llm = SimpleNamespace(enabled=True, chat=Mock(return_value="report"))
    weekly = WeeklySynthesizer(cfg, tmp_path, clients=SimpleNamespace(llm=llm))
    weekly._generate_markdown("2026-W39", [item], {}, {})
    prompt = llm.chat.call_args.args[1]
    assert "RIGHT" in prompt
    assert "WRONG_REVISION" not in prompt and "WRONG_PROFILE" not in prompt


def test_abstract_cache_does_not_reuse_another_revision(tmp_path, monkeypatch):
    class LLM:
        enabled = True
        def __init__(self, _config):
            self.client = SimpleNamespace(close=lambda: None)
        def library_identity(self):
            return "test-library/users/0"
        def chat(self, *args, **kwargs):
            return '{"papers":[{"id":"2609.00001","abstract_zh":"V1_SUMMARY","recommendation_detail":"V1_REASON"}]}'
    monkeypatch.setattr("paperloom.discovery.abstracts.LLMClient", LLM)
    cfg = config(tmp_path)
    localize_abstracts(cfg, tmp_path / "run", [{"paper": paper(1).to_dict()}])
    report(tmp_path, version=2, text="V2 REPORT")
    newer = {"paper": paper(2).to_dict()}
    localize_abstracts(cfg, tmp_path / "run", [newer], generate=False)
    assert newer["paper"]["abstract_zh"] == "V2 REPORT"


def test_daily_publication_replaces_list_and_retains_batch_backups(tmp_path):
    cfg = config(tmp_path)
    pipeline = DailyPipeline(cfg, tmp_path, clients=SimpleNamespace())
    now = datetime(2026, 9, 23, tzinfo=timezone.utc)
    day = tmp_path / "run/2026-09-23"
    day.mkdir(parents=True)
    for p in (paper(1), paper(2, "2609.00002"), paper(2)):
        pipeline._publish_digest(day, day.name, [p], {p.arxiv_id: VerifiedMetadata()},
            [{"profile_id": "a", "paper": p.to_dict(), "verified": {}}],
            {p.arxiv_id}, tmp_path / "run/state-a.json", now, demo=False, deliver=False)
    items = read_recommendations(tmp_path / "run", day.name, "a")
    assert {(item["paper"]["arxiv_id"], item["paper"]["version"]) for item in items} == {
        ("2609.00001", 2)}
    assert set(read_json(tmp_path / "run/state-a.json")["processed"]) == {"2609.00001", "2609.00002"}
    assert "2609.00002" not in (day / "index-a.html").read_text(encoding="utf-8")
    assert len(list(day.glob("batches/a/*/recommendations.json"))) == 3
    weekly = WeeklySynthesizer(cfg, tmp_path, clients=SimpleNamespace())
    collected = weekly._collect(now)
    assert next(item for item in collected if item["paper"]["arxiv_id"] == "2609.00001")["paper"]["version"] == 2


def test_report_evidence_does_not_substitute_when_exact_version_missing(tmp_path):
    from paperloom.reports.report_store import matching_report
    report(tmp_path, "a", 3, "OTHER VERSION")
    report(tmp_path, "b", 2, "OTHER PROFILE")
    assert matching_report(tmp_path / "run", "a", paper(2).to_dict()) is None
    assert matching_report(tmp_path / "run", "a", {"arxiv_id": paper().arxiv_id}) is None


def test_version_tracking_does_not_import_another_profiles_reports(tmp_path):
    from paperloom.versions.version_tracker import VersionTracker
    report(tmp_path, "b")
    cfg = config(tmp_path)
    cfg.version_tracking.include_feedback = False
    tracker = VersionTracker(cfg, tmp_path, clients=SimpleNamespace())
    assert tracker.tracked_sources() == {}
    report(tmp_path, "a")
    assert set(tracker.tracked_sources()) == {paper().arxiv_id}


def test_daily_publication_keeps_immutable_batches_on_delivery_failure(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    pipeline = DailyPipeline(cfg, tmp_path, clients=SimpleNamespace())
    now = datetime(2026, 9, 23, tzinfo=timezone.utc)
    day = tmp_path / "run/2026-09-23"
    day.mkdir(parents=True)
    state = tmp_path / "run/state-a.json"
    def publish(p, deliver):
        return pipeline._publish_digest(day, day.name, [p], {p.arxiv_id: VerifiedMetadata()},
            [{"profile_id": "a", "paper": p.to_dict(), "verified": {}}],
            {p.arxiv_id}, state, now, demo=False, deliver=deliver)
    publish(paper(1), False)
    batch = next(day.glob("batches/a/*/recommendations.json"))
    original = batch.read_bytes()
    monkeypatch.setattr("paperloom.discovery.pipeline.send_digest", Mock(side_effect=ConnectionError("offline")))
    with pytest.raises(ConnectionError):
        publish(paper(2, "2609.00002"), True)
    assert batch.read_bytes() == original
    assert len(read_recommendations(tmp_path / "run", day.name, "a")) == 1
    assert read_json(state)["processed"] == ["2609.00001"]
    publish(paper(2, "2609.00002"), False)
    assert len(read_recommendations(tmp_path / "run", day.name, "a")) == 1
