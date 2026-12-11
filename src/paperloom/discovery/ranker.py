from __future__ import annotations

import math
import re
from datetime import datetime, timezone

from ..config import DiscoveryConfig, RankingConfig
from ..papers.models import Paper
from ..utils import normalize_space


def _phrase_count(text: str, phrase: str) -> int:
    return _count_normalized_phrase(text.casefold(), normalize_space(phrase).casefold())


def _count_normalized_phrase(text: str, phrase: str) -> int:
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
    return _normalize_folded_plan_text(value.casefold())


def _normalize_folded_plan_text(value: str) -> str:
    lowered = normalize_space(_PLAN_DASH_RE.sub(" ", value))
    return _PLAN_WORD_RE.sub(lambda m: _PLAN_PLURALS.get(m.group(), m.group()), lowered)


def _plan_phrase_count(text: str, phrase: str) -> int:
    # Only a finite, unambiguous vocabulary is singularized; no general stemming.
    return _phrase_count(normalize_plan_text(text), normalize_plan_text(phrase))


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


def count_matched_concept_groups(explanation: dict) -> int:
    return sum(bool(group) for group in explanation["concept_groups"])


def ranking_details(paper: Paper, discovery: DiscoveryConfig, ranking: RankingConfig) -> dict:
    literal_text = f"{paper.title} {paper.abstract}".casefold()
    positive_keywords = dedup_keywords(discovery.positive_keywords)
    negative_keywords = dedup_keywords(discovery.negative_keywords)
    keywords = dict.fromkeys(positive_keywords + negative_keywords)
    if discovery.search_plan.get("version") == 2:
        text, title = _normalize_folded_plan_text(literal_text), normalize_plan_text(paper.title)
        phrases = {key: normalize_plan_text(key) for key in keywords}
    else:
        text, title = literal_text, paper.title.casefold()
        phrases = {key: normalize_space(key).casefold() for key in keywords}
    counts = {phrase: _count_normalized_phrase(text, phrase) for phrase in set(phrases.values())}
    matches = {key: counts[phrase] for key, phrase in phrases.items()}
    title_phrases = {phrases[key] for key in positive_keywords}
    title_matches = {phrase for phrase in title_phrases if _count_normalized_phrase(title, phrase)}
    positive = 0.0
    title_bonus = 0.0
    for keyword in positive_keywords:
        weight, max_hits = keyword_specificity(keyword)
        hits = min(matches[keyword], max_hits)
        if hits:
            positive += hits * weight
        if phrases[keyword] in title_matches:
            title_bonus += 1.5 * weight
    negative = sum(min(matches[keyword], 3) for keyword in negative_keywords)
    category_hits = sum(1 for category in paper.categories if category in discovery.arxiv_categories)
    age_hours = max((datetime.now(timezone.utc) - paper.published).total_seconds() / 3600, 0) if paper.published else None
    recency = math.exp(-age_hours / 96) if age_hours is not None else 0.0
    # Concept groups use literal matching even for plan-v2 keywords.
    literal_counts = counts if text == literal_text else {}

    def matches_concept(key: str) -> bool:
        phrase = normalize_space(key).casefold()
        if phrase not in literal_counts:
            literal_counts[phrase] = _count_normalized_phrase(literal_text, phrase)
        return literal_counts[phrase] > 0

    explanation = {
        "positive_keywords": [key for key in positive_keywords if matches[key]],
        "negative_keywords": [key for key in negative_keywords if matches[key]],
        "categories": [category for category in paper.categories if category in discovery.arxiv_categories],
        "concept_groups": [[key for key in group if matches_concept(key)] for group in discovery.concept_groups],
    }
    group_hits = count_matched_concept_groups(explanation)
    group_bonus = group_hits * 4.0
    if discovery.concept_groups and group_hits == len(discovery.concept_groups):
        group_bonus += 8.0
    components = {"类别": ranking.category_weight * category_hits,
                  "关键词与标题": ranking.keyword_weight * (positive + title_bonus),
                  "负向关键词": -ranking.negative_weight * negative,
                  "时效": ranking.recency_weight * recency, "概念组": group_bonus}
    return {"components": components, "lexical_score": round(sum(components.values()), 4), **explanation}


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
