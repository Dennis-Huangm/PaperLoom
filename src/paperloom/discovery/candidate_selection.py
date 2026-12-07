"""Shared candidate ranking, prefiltering, and plan-evaluation seam.

Unifies the common ``rank_papers -> prefilter_candidates -> evaluate_plan ->
selectable`` pipeline across 试搜 (profile preview), 会议回溯检索, and other
discovery flows so selection thresholds do not drift across callers.
"""
from __future__ import annotations

from dataclasses import dataclass

from .plan_selection import evaluate_plan, selectable
from .ranker import rank_papers
from .recent_interest import prefilter_candidates


@dataclass
class SelectionResult:
    ranked: list
    candidates: list
    accepted: list
    selected: list
    rejected: list[dict]


def evaluate_candidates(
    papers: list,
    config,
    llm,
    *,
    prefilter_count: int | None = None,
    interest: str | None = None,
    evaluate: bool = True,
    apply_selectable: bool = True,
    record_prefilter_rejections: bool = False,
    record_score_rejections: bool = False,
) -> SelectionResult:
    ranked = rank_papers(papers, config.discovery, config.ranking)
    candidates = (
        prefilter_candidates(ranked, prefilter_count)
        if prefilter_count is not None
        else ranked
    )
    if not evaluate:
        return SelectionResult(
            ranked=ranked,
            candidates=candidates,
            accepted=list(candidates),
            selected=list(candidates),
            rejected=[],
        )
    accepted, rejected = (
        evaluate_plan(candidates, config, llm, interest)
        if interest is not None
        else evaluate_plan(candidates, config, llm)
    )
    if apply_selectable:
        selected = [paper for paper in accepted if selectable(paper, config)]
        if record_score_rejections:
            for paper in accepted:
                if not selectable(paper, config):
                    rejected.append({"paper": paper.to_dict(), "reasons": [{"reason": "低于相关性或综合分门槛"}]})
    else:
        selected = list(accepted)
    if record_prefilter_rejections and prefilter_count is not None:
        candidate_ids = {paper.arxiv_id for paper in candidates}
        rejected.extend(
            {"paper": paper.to_dict(), "reasons": [{"reason": "超出预筛数量"}]}
            for paper in ranked
            if paper.arxiv_id not in candidate_ids
        )
    return SelectionResult(
        ranked=ranked,
        candidates=candidates,
        accepted=accepted,
        selected=selected,
        rejected=rejected,
    )
