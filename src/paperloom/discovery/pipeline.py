from __future__ import annotations

import shutil
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .abstracts import localize_abstracts
from .active_search import ActiveSearch, explore_daily
from .discovery import DiscoveryError, DiscoveryService
from .arxiv_client import offline_demo_papers
from ..config import AppConfig, runtime_llm
from ..integrations.emailer import send_digest
from ..papers.feedback import FeedbackStore
from ..papers.paper_data import daily_search_summary
from .recent_interest import (
    RecentInterest,
    build_recent_interest,
    direction_description,
    prefilter_candidates,
    RECENT_LIBRARY_LIMIT,
)
from ..papers.models import Paper, VerifiedMetadata
from ..papers.reading_state import _locked
from ..integrations.obsidian import ObsidianExporter
from .ranker import count_matched_concept_groups, rank_papers, finish_explanation
from .plan_selection import evaluate_plan, selectable
from ..reports.render import render_recommendations
from ..runtime.research_clients import ResearchClients
from ..runtime.model_access.scoring import daily_scoring
from ..utils import read_json, write_json
from ..reports.weekly import WeeklySynthesizer
from ..versions.version_tracker import VersionTracker
from ..papers.storage import recommendation_data_path, read_recommendations, write_selection_audit
from ..runtime.jobs.task_runtime import task_progress, task_progress_span, task_warning


class DailyPipeline:
    def __init__(self, config: AppConfig, project_root: Path, *, clients: ResearchClients | None = None) -> None:
        self.config = config
        self.project_root = project_root
        output = Path(config.output_dir)
        self.output_root = output if output.is_absolute() else project_root / output
        self.clients = clients if clients is not None else ResearchClients(config, project_root=project_root)
        self._owns_clients = clients is None
        self._search_log: list[dict] = []
        self._scoring = {}
        self._daily_search = {}
        self._prefiltered_count = 0
        self._discovery_paths: dict[str, str] = {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        if self._owns_clients:
            self.clients.close()

    def run(self, force: bool = False, demo: bool = False, deliver: bool = True) -> Path:
        task_progress("正在初始化每日推荐任务…", 3)
        now = datetime.now(ZoneInfo(self.config.timezone))
        date_label = now.date().isoformat()
        self._run_date = date_label
        self._search_log = []
        self._scoring = {}
        self._prefiltered_count = 0
        self._discovery_result = None
        self._discovery_paths = {}
        run_dir = self.output_root / date_label
        run_dir.mkdir(parents=True, exist_ok=True)

        candidates = self._rank_candidates(run_dir, demo, force=force)
        task_progress(f"候选评估完成，正在筛选最终推荐名单（{len(candidates)} 篇候选）…", 68)
        selected, processed, state_path = self._select_candidates(candidates, force)
        selection_id = self._save_selection_audit(run_dir, candidates, selected)
        discovery_result = getattr(self, "_discovery_result", None) if not demo else None
        if discovery_result:
            write_json(self._discovery_manifest, {
                "profile_id": self.config.profile_id, **discovery_result.to_dict(),
                "search_log": self._search_log,
                "prefiltered_count": self._prefiltered_count, "selected_count": len(selected),
                "scoring": self._scoring,
                "selection_status": "selected" if selected else "no_eligible_new_papers",
            })
        if not selected and discovery_result and self.config.discovery.mode == "latest" and discovery_result.sources.get("arxiv", {}).get("status") == "failed":
            raise RuntimeError(
                "arXiv 不可用，alphaXiv 无符合日期、评分与历史过滤条件的候选，已阻止发布重复的空日报并保留已有结果"
            )
        task_progress(f"已选出 {len(selected)} 篇论文，正在核验元数据…", 70)
        verified_metadata = self._verify_selected(selected, demo)
        recommendations = self._recommendation_payload(selected, verified_metadata)
        for item in recommendations:
            item["selection_id"] = selection_id
        if not demo:
            task_progress("正在准备中文摘要与推荐依据…", 80)
            with task_progress_span(80, 91):
                localize_abstracts(self.config, self.output_root, recommendations)
            for paper, item in zip(selected, recommendations, strict=True):
                snapshot = item["paper"]
                path = self._discovery_paths.get(snapshot["arxiv_id"])
                if path:
                    for key in ("recommendation_reason", "recommendation_detail"):
                        snapshot[key] = f"{snapshot.get(key, '')} {path}。".strip()
                    paper.recommendation_reason = snapshot["recommendation_reason"]

        task_progress("正在生成推荐页面并保存结果…", 92)
        digest_path = self._publish_digest(
            run_dir,
            date_label,
            selected,
            verified_metadata,
            recommendations,
            processed,
            state_path,
            now,
            demo=demo,
            deliver=deliver,
        )
        task_progress("正在执行知识库等收尾同步…", 96)
        self._run_optional_integrations(
            now, date_label, run_dir,
            read_recommendations(self.output_root, date_label, self.config.profile_id), demo)
        task_progress("推荐结果已生成，正在完成任务…", 99)
        return digest_path

    def _rank_candidates(self, run_dir: Path, demo: bool, force: bool = False):
        feedback_store = FeedbackStore(self.output_root, self.config.profile_id)
        preferences = feedback_store.state.snapshot()
        if not demo and self.config.discovery.recent_library_enabled and preferences["library"]:
            task_progress("正在归纳近期收藏关注点…", 5)
        self._recent_interest = RecentInterest() if demo else build_recent_interest(
            self.config, preferences["library"], self.clients.llm, self.output_root)
        if self._recent_interest.status in {"failed", "model_unavailable"}:
            task_warning("近期收藏引导", "无法归纳近期收藏关注点，本次继续使用基础检索和本地偏好排序。")
        processed_ids = set() if force or demo else self._processed_ids()
        feedback_entries = preferences["feedback"]
        papers = offline_demo_papers() if demo else self._discover_papers(
            run_dir, processed_ids, blocked=lambda p: bool(feedback_store.block_reasons(p, feedback_entries)))
        ranked = rank_papers(papers, self.config.discovery, self.config.ranking)
        feedback_store.apply(ranked, preferences["library"],
                             library_limit=RECENT_LIBRARY_LIMIT if self.config.discovery.recent_library_enabled else 0,
                             feedback_entries=feedback_entries)
        for paper in ranked:
            paper.ranking_explanation["recent_interest"] = self._recent_interest.to_dict()
        ranked.sort(key=lambda item: (item.final_score, item.published_sort_key), reverse=True)
        new_plan = self.config.discovery.search_plan.get("version") == 2
        minimum_groups = 0 if new_plan else self.config.discovery.minimum_concept_groups
        eligible = []
        self._selection_audit = []
        for paper in ranked:
            reasons = feedback_store.block_reasons(paper, feedback_entries)
            if paper.arxiv_id in processed_ids:
                reasons.append({"reason": "历史已推荐"})
            required = (min(minimum_groups, self.config.discovery.alphaxiv_minimum_concept_groups)
                        if "alphaxiv" in paper.discovery_sources else minimum_groups)
            if required and count_matched_concept_groups(paper.ranking_explanation) < required:
                reasons.append({"reason": f"概念组命中不足（需要 {required} 组）"})
            if reasons:
                finish_explanation(paper)
                self._selection_audit.append({"paper": paper.to_dict(), "reasons": reasons})
            else:
                eligible.append(paper)
        candidates = prefilter_candidates(eligible, self.config.discovery.prefilter_count)
        task_progress(
            f"候选池共 {len(eligible)} 篇，已预筛前 {len(candidates)} 篇准备模型评估…",
            46,
        )
        candidates = self._evaluate_shortlist(eligible, candidates, run_dir, new_plan, demo)
        self._annotate_feedback_reasons(candidates)
        for paper in candidates:
            finish_explanation(paper)
            if paper.resolution_note:
                note = paper.resolution_note.rstrip("。") + "。"
                paper.recommendation_reason = (
                    f"{paper.recommendation_reason}；{note}"
                    if paper.recommendation_reason else note
                )
        suffix = self.config.profile_id or "default"
        write_json(run_dir / f"candidates-{suffix}.json", [paper.to_dict() for paper in candidates])
        return candidates

    def _evaluate_shortlist(self, eligible, candidates, run_dir, new_plan, demo):
        """Keep one scoring session and one audit entry per paper across both rounds."""
        initial_ids = {paper.arxiv_id for paper in candidates}
        remaining = [p for p in eligible if p.arxiv_id not in initial_ids]
        workers = runtime_llm(self.config.llm).scoring_workers
        with daily_scoring(workers) as self._scoring:
            with task_progress_span(48, 61 if remaining else 66):
                accepted = self._score_round(candidates, run_dir, new_plan)
            shortfall = self.config.discovery.recommendation_count - sum(
                selectable(p, self.config) for p in accepted)
            # Only spend more when a complete first pass shows a genuine shortfall.
            if (shortfall > 0 and remaining and candidates and not demo
                    and self.config.ranking.llm_rerank and self.clients.llm.enabled
                    and all(p.llm_score is not None for p in candidates)):
                limit = min(len(candidates), 16, max(12, 4 * shortfall))
                extra = prefilter_candidates(remaining, limit)
                extra_ids = {p.arxiv_id for p in extra}
                remaining = [p for p in remaining if p.arxiv_id not in extra_ids]
                for p in extra:
                    p.ranking_explanation["supplemental"] = True
                self._scoring.update(initial=len(candidates), extra=len(extra))
                task_progress(f"首轮还差 {shortfall} 篇，正在追加评估 {len(extra)} 篇候选…", 61)
                with task_progress_span(61, 66):
                    additional = self._score_round(extra, run_dir, new_plan)
                for paper in additional:
                    if paper.llm_score is None:
                        finish_explanation(paper)
                        self._selection_audit.append({"paper": paper.to_dict(),
                            "reasons": [{"reason": "追加评估未取得有效模型评分"}]})
                    else:
                        accepted.append(paper)
        self._prefiltered_count = len(eligible) - len(remaining)
        for paper in remaining:
            finish_explanation(paper)
            self._selection_audit.append({"paper": paper.to_dict(), "reasons": [{"reason": "超出预筛数量"}]})
        return sorted(accepted, key=lambda p: (p.final_score, p.published_sort_key), reverse=True)

    def _score_round(self, papers, run_dir, new_plan):
        llm = self.clients.llm
        if new_plan:
            accepted, rejected = evaluate_plan(papers, self.config, llm, self._interest_description())
            self._selection_audit.extend(rejected)
            if rejected:
                task_warning("研究条件", f"{len(rejected)} 篇候选不满足或无法验证明确条件，已保留筛选依据。")
            return accepted
        if self.config.ranking.llm_rerank and llm.enabled:
            try:
                llm.rerank(papers, self._interest_description())
                scored = sum(p.llm_score is not None for p in papers)
                if scored < len(papers):
                    task_warning("LLM 精排", f"模型只返回了 {scored}/{len(papers)} 篇候选的有效评分；"
                                 "首轮未评分论文按关键词结果处理，追加候选需有有效评分。")
            except Exception as exc:
                task_warning(
                    "LLM 精排",
                    "候选论文的模型精排失败，首轮未评分论文按关键词排序，追加候选需有有效评分。"
                    f"请检查 LLM Base URL、模型名和服务状态（{type(exc).__name__}: {exc}）。",
                )
                (run_dir / "rerank-error.txt").write_text(
                    f"LLM 精排失败：{type(exc).__name__}: {exc}", encoding="utf-8",
                )
        return list(papers)

    def _save_selection_audit(self, run_dir: Path, candidates, selected) -> str:
        selected_ids = {p.arxiv_id for p in selected}
        rows = list(getattr(self, "_selection_audit", []))
        for paper in candidates:
            reasons = []
            if paper.arxiv_id not in selected_ids:
                if paper.final_score < self.config.discovery.min_score:
                    reasons.append({"reason": f"低于最低综合分 {self.config.discovery.min_score}"})
                if paper.llm_score is not None and paper.llm_score < self.config.ranking.llm_min_score:
                    reasons.append({"reason": f"低于模型相关性阈值 {self.config.ranking.llm_min_score}"})
                if not reasons:
                    reasons.append({"reason": "推荐名额或历史去重限制"})
            rows.append({"paper": paper.to_dict(), "reasons": reasons, "selected": paper.arxiv_id in selected_ids})
        discovery = getattr(self, "_discovery_result", None)
        if self._scoring.get("extra"):
            self._scoring["extra_selected"] = sum(bool(p.ranking_explanation.get("supplemental")) for p in selected)
        self._daily_search = daily_search_summary({
            "items": rows, "search_log": self._search_log, "scoring": self._scoring,
        })
        return write_selection_audit(run_dir, self.config.profile_id, datetime.now(ZoneInfo(self.config.timezone)),
                                     rows, self._search_log, discovery.sources if discovery else {}, self._scoring)

    def _discover_papers(self, run_dir: Path, excluded: set[str], *, blocked=None):
        manifest = run_dir / f"discovery-{self.config.profile_id or 'default'}-{uuid.uuid4().hex[:12]}.json"
        self._discovery_manifest = manifest
        self._discovery_result = None
        service = DiscoveryService(self.config.discovery, self.clients.arxiv, self.clients.alphaxiv, self.output_root,
            blocked=blocked,
            conferences=self.clients.conferences if self.config.discovery.mode != "latest" else None)
        failure = None
        try:
            task_progress("正在从文献来源检索候选论文…", 8)
            with task_progress_span(8, 28):
                self._discovery_result = service.discover(
                    excluded,
                    recent_interest=getattr(self, "_recent_interest", None),
                )
        except DiscoveryError as exc:
            self._discovery_result = exc.discovery_result
            failure = exc
        if self.clients.llm.enabled:
            task_progress("正在检查遗漏路线并执行主动补查…", 29)
            search = ActiveSearch(self.config, self.clients, self.output_root, overview=False)
            with task_progress_span(29, 44):
                explore_daily(search, self._discovery_result, self._interest_description(), excluded)
            self._search_log, self._discovery_paths = search.log, search.paths
        write_json(manifest, {"profile_id": self.config.profile_id, **self._discovery_result.to_dict(),
                              "search_log": getattr(self, "_search_log", [])})
        if failure and not self._discovery_result.papers:
            self._selection_audit = []
            self._save_selection_audit(run_dir, [], [])
            raise failure
        for source, source_state in self._discovery_result.sources.items():
            if source_state.get("status") in {"failed", "partial", "truncated", "unpublished"}:
                task_warning(
                    f"{source} 检索",
                    f"来源状态：{source_state.get('status')}；{source_state.get('error') or '部分范围尚未检查，请查看候选来源记录'}",
                )
        hydration = self._discovery_result.hydration
        if hydration.get("status") in {"failed", "partial", "deferred"}:
            task_warning(
                "arXiv 元数据补全",
                f"部分候选论文元数据未完整补全（{hydration.get('status')}），已使用缓存或现有信息。",
            )
        return self._discovery_result.papers

    @staticmethod
    def _annotate_feedback_reasons(candidates) -> None:
        for paper in candidates:
            if paper.feedback_score > 0.05:
                suffix = "它与近期加入文献库的论文较为接近，因此提高了优先级。"
            elif paper.feedback_score < -0.05:
                suffix = "它与曾标记为不相关的论文较为接近，因此降低了优先级。"
            else:
                continue
            paper.recommendation_reason = (
                f"{paper.recommendation_reason}；{suffix}"
                if paper.recommendation_reason
                else suffix
            )

    def _select_candidates(self, candidates, force: bool):
        state_path = self._state_path()
        state = read_json(state_path, {"processed": []}) or {"processed": []}
        processed = set(state.get("processed", []))
        excluded = set() if force else self._processed_ids()
        selected = [
            paper
            for paper in candidates
            if selectable(paper, self.config)
            and paper.arxiv_id not in excluded
        ][: self.config.discovery.recommendation_count]
        processed.update(paper.arxiv_id for paper in selected)
        return selected, processed, state_path

    def _state_path(self) -> Path:
        suffix = f"-{self.config.profile_id}" if self.config.profile_id else ""
        return self.output_root / f"state{suffix}.json"

    def _processed_ids(self) -> set[str]:
        state = read_json(self._state_path(), {"processed": []}) or {"processed": []}
        processed = {str(item) for item in state.get("processed", []) if item}
        date_label = getattr(self, "_run_date", None) or datetime.now(
            ZoneInfo(self.config.timezone)).date().isoformat()
        # Retry all papers from today's runs, including superseded batches.
        today = read_recommendations(self.output_root, date_label, self.config.profile_id)
        batch_root = self.output_root / date_label / "batches" / (self.config.profile_id or "default")
        today_ids = {item.get("paper", {}).get("arxiv_id") for item in today}
        for path in batch_root.glob("*/recommendations.json"):
            today_ids.update(item.get("paper", {}).get("arxiv_id") for item in read_json(path, []))
        today_ids.intersection_update(processed)
        if not today_ids:
            return processed
        # Force runs may have included an older recommendation: keep its history filter.
        for directory in self.output_root.glob("????-??-??"):
            if directory.name < date_label:
                today_ids.difference_update(
                    item.get("paper", {}).get("arxiv_id")
                    for item in read_recommendations(self.output_root, directory.name, self.config.profile_id))
                if not today_ids:
                    break
                older_batches = directory / "batches" / (self.config.profile_id or "default")
                for path in older_batches.glob("*/recommendations.json"):
                    today_ids.difference_update(
                        item.get("paper", {}).get("arxiv_id") for item in read_json(path, []))
                    if not today_ids:
                        return processed
        return processed - today_ids

    def _verify_selected(self, selected, demo: bool) -> dict[str, VerifiedMetadata]:
        verified: dict[str, VerifiedMetadata] = {}
        total = len(selected)
        for index, paper in enumerate(selected, start=1):
            task_progress(
                f"正在核验元数据（{index}/{total}）：{paper.title}",
                70 + round(9 * (index - 1) / max(total, 1)),
            )
            if demo:
                metadata = VerifiedMetadata(
                    title=paper.title,
                    authors=paper.authors,
                    sources=[paper.metadata_label],
                )
            else:
                try:
                    metadata = self.clients.verifier.verify(paper)
                except Exception as exc:
                    metadata = VerifiedMetadata(
                        title=paper.title,
                        authors=paper.authors,
                        sources=[paper.metadata_label],
                        conflicts=[f"元数据核验失败：{type(exc).__name__}"],
                    )
            verified[paper.arxiv_id] = metadata
        return verified

    def _recommendation_payload(
        self, selected, verified: dict[str, VerifiedMetadata]
    ) -> list[dict]:
        return [
            {
                "paper": paper.to_dict(),
                "verified": verified[paper.arxiv_id].to_dict(),
                "profile_id": self.config.profile_id,
                "profile_name": self.config.profile_name,
            }
            for paper in selected
        ]

    def _publish_digest(
        self,
        run_dir: Path,
        date_label: str,
        selected,
        verified: dict[str, VerifiedMetadata],
        recommendations: list[dict],
        processed: set[str],
        state_path: Path,
        now: datetime,
        *,
        demo: bool,
        deliver: bool,
    ) -> Path:
        profile_path = recommendation_data_path(
            self.output_root, date_label, self.config.profile_id
        )
        digest_path = run_dir / (f"index-{self.config.profile_id}.html" if self.config.profile_id else "index.html")
        # The lock spans read/backup/publication, including independent GUI/CLI runs.
        lock_path = self.output_root / f"publication-{self.config.profile_id or 'default'}.lock"
        batch_dir = run_dir / "batches" / (self.config.profile_id or "default") / uuid.uuid4().hex
        batch_dir.mkdir(parents=True, exist_ok=True)
        with _locked(lock_path):
            # Refuse to overwrite malformed authoritative history.
            if profile_path.exists() and not isinstance(read_json(profile_path), list):
                raise ValueError("推荐历史格式错误，已保留原文件")
            previous = read_recommendations(self.output_root, date_label, self.config.profile_id)
            write_json(batch_dir / "recommendations.json", recommendations)
            write_json(batch_dir / "previous.json", previous)
            daily = recommendations
            write_json(profile_path, daily)
            legacy_path = run_dir / "recommendations.json"
            if profile_path != legacy_path:
                write_json(legacy_path, daily)
            daily_papers = [Paper.from_dict(item["paper"]) for item in daily]
            daily_metadata = {
                (item["paper"]["arxiv_id"], item["paper"].get("version")):
                    VerifiedMetadata(venue=(item.get("verified") or {}).get("venue"))
                for item in daily
            }
            render_recommendations(daily_papers, daily_metadata, digest_path, date_label, daily_search=self._daily_search)
            if digest_path.name != "index.html":
                shutil.copyfile(digest_path, run_dir / "index.html")
        # Email and the daily page both contain the latest batch.
        html_body = render_recommendations(selected, verified, batch_dir / "index.html", date_label)
        if not demo and deliver:
            send_digest(
                self.config.delivery,
                f"PaperLoom 每日推荐｜{self.config.profile_name}｜{date_label}",
                html_body,
            )
        # Commit deduplication only after the requested delivery succeeds so a
        # transient SMTP failure can be retried without --force.
        with _locked(lock_path):
            latest = read_json(state_path, {}) or {}
            processed = processed | set(latest.get("processed", []))
            write_json(state_path, {"processed": sorted(processed), "updated_at": now.isoformat()})
        return digest_path

    def _run_optional_integrations(
        self,
        now: datetime,
        date_label: str,
        run_dir: Path,
        recommendations: list[dict],
        demo: bool,
    ) -> None:
        if demo:
            return
        if (
            self.config.obsidian.enabled
            and self.config.obsidian.auto_sync
            and self.config.obsidian.sync_daily
        ):
            try:
                ObsidianExporter(self.config, self.project_root, clients=self.clients).sync_daily(
                    date_label, recommendations
                )
            except Exception as exc:
                task_warning(
                    "Obsidian 同步",
                    f"每日推荐同步失败：{type(exc).__name__}: {exc}",
                )
                (run_dir / "obsidian-sync-error.txt").write_text(
                    f"Obsidian 每日推荐同步失败：{type(exc).__name__}: {exc}",
                    encoding="utf-8",
                )
        if (
            self.config.weekly.enabled
            and self.config.weekly.auto_generate
            and now.weekday() == self.config.weekly.weekday
        ):
            try:
                WeeklySynthesizer(self.config, self.project_root, clients=self.clients).generate(now)
            except Exception as exc:
                task_warning(
                    "自动周报", f"自动生成周报失败：{type(exc).__name__}: {exc}"
                )
                (run_dir / "weekly-error.txt").write_text(
                    f"周报生成失败：{type(exc).__name__}: {exc}", encoding="utf-8"
                )
        if self.config.version_tracking.enabled and self.config.version_tracking.auto_check:
            try:
                VersionTracker(self.config, self.project_root, clients=self.clients).check(now)
            except Exception as exc:
                task_warning(
                    "版本追踪", f"自动检查版本失败：{type(exc).__name__}: {exc}"
                )
                (run_dir / "version-tracking-error.txt").write_text(
                    f"版本追踪失败：{type(exc).__name__}: {exc}", encoding="utf-8"
                )

    def _interest_description(self) -> str:
        interest = getattr(self, "_recent_interest", RecentInterest())
        return direction_description(self.config) + "\n" + interest.prompt()
