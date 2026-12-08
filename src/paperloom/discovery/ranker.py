from __future__ import annotations

import math
import re
from datetime import datetime, timezone

from ..config import DiscoveryConfig, RankingConfig
from ..papers.models import Paper
from ..utils import normalize_space


def _phrase_count(text: str, phrase: str) -> int:
    text = text.casefold()
    phrase = normalize_space(phrase).casefold()
    if not phrase:
        return 0
    if re.fullmatch(r"[a-z0-9 -]+", phrase):
        return len(re.findall(rf"(?<!\w){re.escape(phrase)}(?!\w)", text))
    return text.count(phrase)


_PLAN_PLURALS = {
    word + "s": word
    for word in ("model", "robot", "agent", "image", "video", "network", "system", "method", "task")
}
_PLAN_WORD_RE = re.compile(r"\b[a-z]+\b")
_PLAN_DASH_RE = re.compile(r"[-‐‑‒–—]")


def normalize_plan_text(value: str) -> str:
    """Normalize punctuation and a finite unambiguous plural set for plan-v2 matching."""
    lowered = normalize_space(_PLAN_DASH_RE.sub(" ", value.casefold()))
    return _PLAN_WORD_RE.sub(lambda m: _PLAN_PLURALS.get(m.group(), m.group()), lowered)


def _plan_phrase_count(text: str, phrase: str) -> int:
    # Only a finite, unambiguous vocabulary is singularized; no general stemming.
    return _phrase_count(normalize_plan_text(text), normalize_plan_text(phrase))


def matched_concept_groups(paper: Paper, discovery: DiscoveryConfig) -> int:
    text = f"{paper.title} {paper.abstract}"
    return sum(
        1
        for group in discovery.concept_groups
        if any(_phrase_count(text, phrase) > 0 for phrase in group)
    )


_BROAD_SINGLE_TERMS = frozenset({
    "ai", "llm", "llms", "agent", "agents", "model", "models", "learning", "deep",
    "neural", "data", "system", "systems", "method", "methods", "task", "tasks",
    "network", "networks", "research", "science", "scientific", "scientist",
    "discovery", "framework", "benchmark", "evaluation", "optimization",
    "generation", "reasoning", "planning", "memory", "search", "training", "inference",
})


def keyword_specificity(keyword: str) -> tuple[float, int]:
    """Give multi-word domain phrases stronger weight than broad single words."""
    tokens = [token for token in re.split(r"[\s/_-]+", normalize_space(keyword).casefold()) if token]
    if len(tokens) >= 2:
        return 1.35, 2
    if len(tokens) == 1 and tokens[0] in _BROAD_SINGLE_TERMS:
        return 0.5, 1
    return 1.0, 2


def dedup_keywords(keywords: list[str]) -> list[str]:
    seen: set[str] = set()
    unique: list[str] = []
    for keyword in keywords:
        key = normalize_space(keyword).casefold()
        if key and key not in seen:
            seen.add(key)
            unique.append(keyword)
    return unique


_keyword_specificity = keyword_specificity
_dedup_keywords = dedup_keywords


def ranking_details(paper: Paper, discovery: DiscoveryConfig, ranking: RankingConfig) -> dict:
    text = f"{paper.title} {paper.abstract}"
    count = _plan_phrase_count if discovery.search_plan.get("version") == 2 else _phrase_count
    positive_keywords = _dedup_keywords(discovery.positive_keywords)
    negative_keywords = _dedup_keywords(discovery.negative_keywords)
    positive = 0.0
    title_bonus = 0.0
    for keyword in positive_keywords:
        weight, max_hits = _keyword_specificity(keyword)
        hits = min(count(text, keyword), max_hits)
        if hits:
            positive += hits * weight
        if count(paper.title, keyword):
            title_bonus += 1.5 * weight
    negative = sum(min(count(text, keyword), 3) for keyword in negative_keywords)
    category_hits = sum(1 for category in paper.categories if category in discovery.arxiv_categories)
    age_hours = max((datetime.now(timezone.utc) - paper.published).total_seconds() / 3600, 0) if paper.published else None
    recency = math.exp(-age_hours / 96) if age_hours is not None else 0.0
    group_hits = matched_concept_groups(paper, discovery)
    group_bonus = group_hits * 4.0
    if discovery.concept_groups and group_hits == len(discovery.concept_groups):
        group_bonus += 8.0
    components = {"类别": ranking.category_weight * category_hits,
                  "关键词与标题": ranking.keyword_weight * (positive + title_bonus),
                  "负向关键词": -ranking.negative_weight * negative,
                  "时效": ranking.recency_weight * recency, "概念组": group_bonus}
    return {"components": components, "lexical_score": round(sum(components.values()), 4),
            "positive_keywords": [k for k in positive_keywords if count(text, k)],
            "negative_keywords": [k for k in negative_keywords if count(text, k)],
            "categories": [c for c in paper.categories if c in discovery.arxiv_categories],
            "concept_groups": [[k for k in g if _phrase_count(text, k)] for g in discovery.concept_groups]}


def score_paper(paper: Paper, discovery: DiscoveryConfig, ranking: RankingConfig) -> float:
    return ranking_details(paper, discovery, ranking)["lexical_score"]


def finish_explanation(paper: Paper) -> None:
    paper.ranking_explanation.update(
        llm_score=paper.llm_score, feedback_score=paper.feedback_score, final_score=paper.final_score,
        formula="词法分 + 反馈分" if paper.llm_score is None else "35% × 词法分（限 0–10）+ 65% × 模型分 + 反馈分")


def rank_papers(
    papers: list[Paper], discovery: DiscoveryConfig, ranking: RankingConfig
) -> list[Paper]:
    for paper in papers:
        paper.ranking_explanation = ranking_details(paper, discovery, ranking)
        paper.lexical_score = paper.ranking_explanation["lexical_score"]
    return sorted(papers, key=lambda paper: (paper.final_score, paper.published_sort_key), reverse=True)
