from __future__ import annotations

from dataclasses import dataclass, field, replace
from contextlib import AbstractContextManager, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
import time

import httpx

from ..papers.models import Paper
from ..papers.paper_data import PaperResolver, alpha_enabled, base_id, is_base_arxiv_id, merge_candidate, with_sources
from ..runtime.jobs.task_runtime import task_subprogress
from ..utils import normalize_space
from .arxiv_client import ArxivUnavailable
from .recent_interest import RecentInterest


@dataclass
class DiscoveryResult:
    papers: list[Paper] = field(default_factory=list)
    sources: dict = field(default_factory=dict)
    hydration: dict = field(default_factory=dict)
    rejected_dates: int = 0
    merged_count: int = 0
    recent_interest: dict = field(default_factory=dict)
    leads: list[Paper] = field(default_factory=list, repr=False)
    rejected_categories: int = 0

    def to_dict(self) -> dict:
        return {
            "sources": self.sources, "hydration": self.hydration,
            "rejected_categories": self.rejected_categories, "eligible_dates": len(self.papers), "rejected_dates": self.rejected_dates,
            "merged_count": self.merged_count,
            "recent_interest": self.recent_interest,
            "papers": [{"arxiv_id": p.arxiv_id, "discovery_sources": p.discovery_sources,
                        "discovery_routes": p.discovery_routes,
                        "metadata_status": p.metadata_status} for p in self.papers],
        }


class DiscoveryError(RuntimeError):
    def __init__(self, message: str, result: DiscoveryResult):
        super().__init__(message)
        self.discovery_result = result


def _source_unavailable(exc):
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in {401, 403, 429} or exc.response.status_code >= 500
    return isinstance(exc, (ArxivUnavailable, httpx.TransportError, ConnectionError, TimeoutError))


def _branch_error(exc):
    """Keep URLs, headers and provider response bodies out of the audit."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, ArxivUnavailable):
        return str(exc)
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return "请求超时"
    return type(exc).__name__


def eligible_publications(config, paper):
    return [pub for pub in paper.conference_publications
            if pub.get("conference") in config.conferences and pub.get("paper_type") in {"long", "main"}
            and type(pub.get("year")) is int
            and config.conference_year_from <= pub["year"] <= config.conference_year_to
            and pub.get("evidence_url") and pub.get("association_evidence")]


def _date_and_category_match(paper, categories, cutoff, today):
    dated = bool(paper.published and cutoff <= paper.published.date() <= today)
    matches_category = not categories or bool(categories.intersection([paper.primary_category, *paper.categories]))
    return dated, matches_category


def admit_candidates(config, result, papers, today):
    """Keep exploration leads available while enforcing the final channel qualifications."""
    cutoff = today - timedelta(days=config.lookback_days)
    categories = set(config.arxiv_categories)
    result.papers, result.leads = [], []
    result.rejected_dates = result.rejected_categories = 0
    for paper in papers:
        dated, matches_category = _date_and_category_match(paper, categories, cutoff, today)
        recent = config.mode != "conference" and dated and matches_category
        publications = eligible_publications(config, paper) if config.mode != "latest" else []
        if not recent and not publications:
            result.leads.append(paper)
            if dated and not matches_category and config.mode != "conference":
                result.rejected_categories += 1
            else:
                result.rejected_dates += 1
            continue
        sources = [s for s in paper.discovery_sources if s != "conference"] if recent else []
        if recent and not sources and "active" in paper.discovery_routes:
            sources.extend(paper.discovery_sources)
        if publications and "conference" not in sources:
            sources.append("conference")
        result.papers.append(replace(paper, discovery_sources=sources,
                                     conference_publications=publications if config.mode != "latest"
                                     else paper.conference_publications))


class DiscoveryService:
    """Coordinate independent discovery sources and hydrate their merged candidates."""

    def __init__(self, config, arxiv, alphaxiv, output_root: Path | None = None, *,
                 conferences=None, refresh_conferences=False, conference_cache_root: Path | None = None, blocked=None):
        self.config, self.arxiv, self.alphaxiv = config, arxiv, alphaxiv
        self.blocked = blocked
        self.conferences = conferences
        # Drafts share the directory/association budget without publishing paper metadata.
        self.conference_cache_root = conference_cache_root or output_root
        self.refresh_conferences = refresh_conferences
        self.resolver = PaperResolver(config, arxiv, alphaxiv, output_root)

    def discover(self, excluded_ids: set[str] | None = None, *, recent_interest: RecentInterest | None = None) -> DiscoveryResult:
        if self.config.mode == "latest":
            return self._discover_recent(excluded_ids, recent_interest=recent_interest)
        result = DiscoveryResult()
        if self.config.mode == "mixed":
            try:
                result = self._discover_recent(excluded_ids, recent_interest=recent_interest)
            except DiscoveryError as exc:
                result = exc.discovery_result
        client_context: AbstractContextManager
        if self.conferences is None:
            from .conference_discovery import ConferenceClient
            client_context = ConferenceClient(self.config.openreview_username_env, self.config.openreview_password_env)
        else:
            client_context = nullcontext(self.conferences)
        with client_context as client:
            task_subprogress("正在检索会议论文候选…", 78)
            papers, states = client.discover(self.config, self.arxiv, self.conference_cache_root, excluded_ids or set(),
                **({'refresh': True} if self.refresh_conferences else {}))
        result.sources.update(states)
        merged = {base_id(p.arxiv_id): p for p in [*result.papers, *result.leads]}
        excluded = {base_id(a) for a in excluded_ids or set()}
        for paper in papers:
            publications = eligible_publications(self.config, paper)
            aid = base_id(paper.arxiv_id)
            if not publications or aid in excluded:
                continue
            previous = merged.get(aid)
            candidate = replace(paper, arxiv_id=aid, conference_publications=publications,
                                discovery_sources=["conference"], discovery_routes=["conference"])
            merged[aid] = merge_candidate(previous, candidate) if previous else candidate
            self.resolver.remember(merged[aid])
        admit_candidates(self.config, result, merged.values(), datetime.now(timezone.utc).date())
        result.merged_count = len(merged)
        if not result.papers and not any(s.get("status") in {"ok", "empty", "partial", "truncated", "unpublished"} for s in result.sources.values()):
            raise DiscoveryError("所选检索来源均不可用，请查看来源状态后重试", result)
        return result

    def _discover_alpha(self, *, keywords, question, cutoff, limit, excluded_ids, arxiv_unavailable):
        titles: list[str] = []
        papers = self.alphaxiv.discover(
            keywords=keywords, question=question, published_after=cutoff.isoformat(), limit=limit,
            difficulty=self.config.alphaxiv_difficulty, excluded_ids=excluded_ids, native_titles=titles,
        )
        state = {"status": "ok", "count": len(papers)}
        limit = max(1, min(15, limit))
        if not titles or len(papers) >= limit:
            return papers, state

        # A handle may refer to a paper published only on alphaXiv. Never invent an arXiv URL.
        titles = titles[:15]
        if arxiv_unavailable:
            state.update(status="partial", error="arXiv 暂时不可用，未能按标题核实 alphaXiv 候选")
            return papers, state
        try:
            candidates = self.arxiv.find_by_titles(titles)
        except Exception as exc:
            # Keep standard IDs usable even if the supplemental feed is malformed.
            detail = f"（{exc}）" if isinstance(exc, ArxivUnavailable) else ""
            state.update(status="partial", error=f"按标题查询 arXiv 失败{detail}，已保留有 arXiv 编号的候选")
            return papers, state

        seen = excluded_ids | {p.arxiv_id for p in papers}
        matched = 0
        for title in titles:
            matches = {p.arxiv_id: p for p in candidates if is_base_arxiv_id(p.arxiv_id)
                       and normalize_space(p.title).casefold() == title.casefold()}
            if len(matches) != 1:
                continue
            matched += 1
            paper = next(iter(matches.values()))
            if (paper.arxiv_id in seen or len(papers) >= limit
                    or (paper.published and paper.published.date() < cutoff)):
                continue
            papers.append(paper)
            seen.add(paper.arxiv_id)
        state.update(count=len(papers), title_matched=matched, title_unmatched=len(titles) - matched)
        return papers, state

    def _search_branches(self, result, papers, excluded_ids, cutoff, today):
        from ..profiles.profile_plan import branch_budgets, recall_branches

        config = self.config
        branches = branch_budgets(config.search_plan.get("branches", []), config.max_candidates)
        if not branches:
            raise ValueError("检索计划缺少主题查询分支")
        categories = set(config.arxiv_categories)
        usable = set()
        failures = []
        unavailable = False

        def fetch(branch, limit):
            nonlocal unavailable
            started = time.monotonic()
            state = {"limit": limit, "count": 0, "groups": branch["groups"]}
            result.sources[f"arxiv:{branch['id']}"] = state
            try:
                batch = self.arxiv.search(config.arxiv_categories, config.lookback_days, limit,
                                          query_groups=branch["groups"])
            except Exception as exc:
                unavailable = _source_unavailable(exc)
                error = _branch_error(exc)
                failures.append(error)
                state.update(status="failed", error=error)
            else:
                before = len(usable)
                for paper in batch[:limit]:
                    aid = base_id(paper.arxiv_id)
                    dated, matches_category = _date_and_category_match(paper, categories, cutoff, today)
                    if (dated and matches_category and aid not in excluded_ids and aid not in usable
                            and not (self.blocked and self.blocked(paper))):
                        usable.add(aid)
                    routes = dict.fromkeys([*paper.discovery_routes, "base", f"base:{branch['id']}"])
                    papers.append(replace(paper, discovery_routes=list(routes)))
                state.update(status="ok", count=len(batch), at_limit=len(batch) >= limit, added=len(usable) - before)
            state["seconds"] = round(time.monotonic() - started, 3)

        for index, (branch, limit) in enumerate(branches):
            if unavailable:
                result.sources[f"arxiv:{branch['id']}"] = {"status": "skipped", "count": 0, "limit": limit}
                continue
            label = branch.get("label") or branch["id"]
            task_subprogress(f"正在检索 arXiv 候选（{index + 1}/{len(branches)}：{label}）…",
                             round(5 + 35 * index / len(branches)))
            fetch(branch, limit)

        # Only recycle unfilled slots after successful base queries. Count
        # results against the raw budget, but measure recall by usable IDs.
        target = min(config.max_candidates, config.prefilter_count)
        if not failures and len(usable) < target and len(papers) < config.max_candidates:
            for branch in recall_branches(config.search_plan):
                remaining = config.max_candidates - len(papers)
                if failures or len(usable) >= target or remaining <= 0:
                    break
                task_subprogress(f"arXiv 可用候选 {len(usable)} 篇，正在{branch['label']}…", 42)
                fetch(branch, min(remaining, 2 * target))

        return unavailable, failures

    def _discover_recent(self, excluded_ids: set[str] | None = None, *, recent_interest: RecentInterest | None = None) -> DiscoveryResult:
        config = self.config
        if config.provider not in {"auto", "arxiv", "hybrid"}:
            raise ValueError("无效的检索来源模式")
        interest = recent_interest or RecentInterest()
        result = DiscoveryResult(recent_interest=interest.to_dict())
        now = datetime.now(timezone.utc)
        cutoff = (now - timedelta(days=config.lookback_days)).date()
        excluded_ids = {base_id(item) for item in excluded_ids or set()}
        arxiv_papers: list[Paper] = []
        alpha_papers: list[Paper] = []
        started = time.monotonic()
        arxiv_error = None
        arxiv_unavailable = False
        try:
            if config.search_plan.get("version") == 2:
                arxiv_unavailable, failures = self._search_branches(
                    result, arxiv_papers, excluded_ids, cutoff, now.date())
                if failures and not any(state["status"] == "ok" for state in result.sources.values()):
                    raise RuntimeError("；".join(failures))
                result.sources["arxiv"] = {"status": "partial" if failures else "ok", "count": len(arxiv_papers)}
            else:
                task_subprogress("正在检索 arXiv 候选论文…", 15)
                arxiv_papers = self.arxiv.search(config.arxiv_categories, config.lookback_days,
                                                config.max_candidates, config.arxiv_query_terms)
                result.sources["arxiv"] = {"status": "ok", "count": len(arxiv_papers)}
        except Exception as exc:
            arxiv_error = exc
            if config.search_plan.get("version") != 2:
                arxiv_unavailable = True
            result.sources["arxiv"] = {"status": "failed", "error": str(exc), "count": 0}
        result.sources["arxiv"]["seconds"] = round(time.monotonic() - started, 3)

        incomplete_empty = result.sources["arxiv"]["status"] == "partial" and not arxiv_papers
        use_alpha = alpha_enabled(config) and (config.provider == "hybrid" or arxiv_error is not None or incomplete_empty)
        result.sources["alphaxiv"] = {"status": "disabled" if not alpha_enabled(config) else "not_needed", "count": 0}
        if use_alpha:
            task_subprogress("正在检索 alphaXiv 候选论文…", 52)
            started = time.monotonic()
            try:
                alpha_papers, result.sources["alphaxiv"] = self._discover_alpha(
                    keywords=config.positive_keywords + config.arxiv_query_terms,
                    question=(f"研究主题：{config.interest_description}。关键词：{', '.join(config.positive_keywords)}。"
                              f"降低优先级：{', '.join(config.negative_keywords)}。种子论文：{', '.join(config.seed_papers)}。"),
                    cutoff=cutoff,
                    limit=config.alphaxiv_max_candidates,
                    arxiv_unavailable=arxiv_unavailable,
                    excluded_ids=excluded_ids,
                )
            except Exception as exc:
                result.sources["alphaxiv"] = {"status": "failed", "error": str(exc), "count": 0}
            result.sources["alphaxiv"]["seconds"] = round(time.monotonic() - started, 3)
        batches = [(arxiv_papers, "arxiv", "base"), (alpha_papers, "alphaxiv", "base")]
        # Independent supplemental calls preserve the full original retrieval pool.
        # Do not immediately retry a provider that has exhausted its base request.
        if interest.status == "ready":
            if not arxiv_unavailable:
                task_subprogress("正在按近期关注点定向检索 arXiv…", 65)
                started = time.monotonic()
                try:
                    extra = self.arxiv.search(config.arxiv_categories, config.lookback_days,
                                              min(100, config.max_candidates), interest.query_terms)
                    batches.append((extra, "arxiv", "recent"))
                    result.sources["arxiv_recent"] = {"status": "ok", "count": len(extra)}
                except Exception as exc:
                    result.sources["arxiv_recent"] = {"status": "failed", "error": str(exc), "count": 0}
                result.sources["arxiv_recent"]["seconds"] = round(time.monotonic() - started, 3)
            else:
                result.sources["arxiv_recent"] = {"status": "skipped", "count": 0}
            if use_alpha and result.sources["alphaxiv"]["status"] in {"ok", "partial"}:
                task_subprogress("正在按近期关注点定向检索 alphaXiv…", 73)
                started = time.monotonic()
                try:
                    extra, result.sources["alphaxiv_recent"] = self._discover_alpha(
                        keywords=interest.query_terms,
                        question=f"基础研究方向：{config.interest_description}。"
                                 f"重点关键词：{', '.join(config.positive_keywords)}。"
                                 f"降低优先级：{', '.join(config.negative_keywords)}。" + interest.prompt(),
                        cutoff=cutoff, limit=min(5, config.alphaxiv_max_candidates),
                        arxiv_unavailable=arxiv_unavailable, excluded_ids=excluded_ids,
                    )
                    batches.append((extra, "alphaxiv", "recent"))
                except Exception as exc:
                    result.sources["alphaxiv_recent"] = {"status": "failed", "error": str(exc), "count": 0}
                result.sources["alphaxiv_recent"]["seconds"] = round(time.monotonic() - started, 3)

        if arxiv_error and not any(batch for batch, _, _ in batches) and result.sources["alphaxiv"]["status"] != "ok":
            detail = result.sources["alphaxiv"].get("error", "未启用")
            raise DiscoveryError(f"arXiv API 不可用：{arxiv_error}；alphaXiv：{detail}", result) from arxiv_error

        merged: dict[str, Paper] = {}
        for batch, source, route in batches:
            for paper in batch:
                aid = base_id(paper.arxiv_id)
                previous = merged.get(aid)
                metadata = paper
                if previous is None and source == "alphaxiv" and paper.metadata_status != "complete":
                    metadata = self.resolver.cached(aid, fresh_only=not arxiv_unavailable) or paper
                candidate = replace(metadata, arxiv_id=aid, discovery_sources=[source],
                                    discovery_routes=list(dict.fromkeys([*paper.discovery_routes, route])))
                merged[aid] = merge_candidate(previous, candidate) if previous else candidate
                if paper.metadata_source == "arxiv" and paper.metadata_status == "complete":
                    self.resolver.remember(merged[aid])

        result.merged_count = len(merged)
        missing = [aid for aid, p in merged.items() if aid not in excluded_ids and (
            p.metadata_status != "complete" or (config.arxiv_categories and not (p.primary_category or p.categories)))]
        result.hydration = {"requested": len(missing), "completed": 0, "status": "not_needed"}
        # An exhausted arXiv request must not be retried once for every alphaXiv ID.
        if missing and arxiv_unavailable:
            result.hydration["status"] = "deferred"
        elif missing:
            task_subprogress(f"正在补全 {len(missing)} 篇候选的 arXiv 元数据…", 88)
            try:
                for paper in self.arxiv.get_many(missing):
                    if paper.arxiv_id in missing:
                        paper = replace(with_sources(paper, merged[paper.arxiv_id].discovery_sources),
                                        discovery_routes=merged[paper.arxiv_id].discovery_routes)
                        merged[paper.arxiv_id] = paper
                        self.resolver.remember(paper)
                        result.hydration["completed"] += 1
                result.hydration["status"] = "ok" if result.hydration["completed"] == len(missing) else "partial"
            except Exception as exc:
                result.hydration.update(status="failed", error=str(exc))
        recovered = 0
        for aid, paper in merged.items():
            if paper.metadata_status != "complete":
                best = self.resolver.best_available(aid, paper)
                if best and best.metadata_status == "complete":
                    merged[aid] = with_sources(replace(best, resolution_note="补全暂不可用，复用本地完整元数据",
                                                       discovery_routes=paper.discovery_routes), paper.discovery_sources)
                    recovered += 1
        result.hydration["cached_fallback"] = recovered
        admit_candidates(config, result, merged.values(), now.date())
        task_subprogress(f"基础检索完成，共取得 {len(result.papers)} 篇合格候选…", 100)
        return result
