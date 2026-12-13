"""Bounded concept groups for the daily agent's arXiv topic lookups."""
from __future__ import annotations

from .arxiv_client import valid_query_phrase
from .ranker import dedup_keywords

_MAX_GROUPS = 4
_MAX_TERMS = 4


def _short_phrase(value):
    return (valid_query_phrase(value) and len(value) <= 64 and len(value.split()) <= 4
            and value.casefold().strip() not in {"and", "or", "not", "andnot"}
            and value.isprintable())


def _split_topic(query):
    """Older planners return only a label. Preserve short phrases and split longer ones."""
    words = query.split()
    if len(words) <= 2:
        return [[query]]
    # Preserve compound terms when the planner supplied no concept boundaries.
    if len(words) == 3:
        return [[w] for w in words]
    if len(words) <= 5 and words[-1].rstrip("s").isupper():
        return [[" ".join(words[:-1])], [words[-1]]]
    if len(words) > 6:
        # Bound sentence-like legacy queries just as tightly as model-supplied groups.
        return [[" ".join(words[i:i + 2])] for i in range(0, min(8, len(words)), 2)]
    if "-" in words[1] or words[1].isupper():
        return [[words[0]], [words[1]], [" ".join(words[2:])]]
    return [[" ".join(words[:2])], [" ".join(words[2:])]]


def topic_groups(query, supplied, scope):
    if (isinstance(supplied, list) and 1 <= len(supplied) <= _MAX_GROUPS
            and all(isinstance(g, list) and 1 <= len(g) <= _MAX_TERMS
                    and all(_short_phrase(t) for t in g) for g in supplied)):
        groups = supplied
    elif valid_query_phrase(query) and query.isprintable():
        groups = _split_topic(query)
    else:
        return []

    aliases = list(scope.concept_groups)
    for condition in scope.search_plan.get("conditions", []):
        if condition.get("confirmed") and condition.get("kind") == "topic":
            aliases.append(condition.get("aliases", []))

    result = []
    for group in groups:
        terms = [t.strip() for t in group if _short_phrase(t)]
        if not terms:
            return []
        keys = {t.casefold() for t in terms}
        synonyms = [t for names in aliases if any(_short_phrase(n) and n.strip().casefold() in keys for n in names)
                    for t in names if _short_phrase(t)]
        variants = [t.replace("-", " ") for t in terms if "-" in t and _short_phrase(t.replace("-", " "))]
        result.append(dedup_keywords(terms + variants + synonyms)[:_MAX_TERMS])
    return result


def relax_topic(groups):
    """Keep the primary concept and allow any secondary concept, or split a phrase."""
    if len(groups) >= 3:
        # One term per group before aliases, so no secondary concept is crowded out.
        alternatives = [g[i] for i in range(_MAX_TERMS) for g in groups[1:] if i < len(g)]
        alternatives = dedup_keywords(alternatives)
        if len(alternatives) > _MAX_TERMS:
            # Retain a complete OR group so the relaxation covers every original match.
            alternatives = dedup_keywords(min(groups[1:], key=len) + alternatives)
        return [groups[0], alternatives[:_MAX_TERMS]]
    if len(groups) == 2:
        words = groups[1][0].replace("-", " ").split()
        if len(words) >= 2:
            return [groups[0], dedup_keywords(words[:1] + groups[1][1:] + words[1:])[:_MAX_TERMS]]
        if len(groups[0][0].replace("-", " ").split()) >= 2:
            return [groups[0]]
        # No subphrases to split. Allow either concept within the same search scope.
        return [dedup_keywords(groups[0] + groups[1])[:_MAX_TERMS]]
    if len(groups) == 1:
        words = groups[0][0].replace("-", " ").split()
        if len(words) >= 2:
            # (A AND B) OR C, where C stands for any remaining synonyms.
            return [dedup_keywords([word, *groups[0][1:]]) for word in (words[0], words[-1])]
    return []
