"""Place each method illustration after its discussion, including in older drafts."""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from math import sqrt

from markdown_it import MarkdownIt

from ..papers.models import FigureCandidate
from .report_figures import figure_number, figure_reading


_REFERENCE = re.compile(r"(?:图|(?<![a-z])fig(?:ure)?\.?)\s*(\d+)(?!\d)", re.I)
_OVERVIEW = re.compile(r"\b(?:overview|at a glance|overall (?:architecture|framework))\b|总览|概览|整体框架", re.I)
_BACKGROUND = re.compile(r"compar|existing|prior |previous|motivat|challenge|limitation|现有|已有|动机|局限|挑战", re.I)


@dataclass
class _Discussion:
    section: str
    heading: str
    text: str
    end: int


def _discussions(lines: list[str]) -> list[_Discussion]:
    """Use top-level Markdown boundaries so lists, tables and fences stay intact."""
    tokens = MarkdownIt("commonmark").enable("table").disable("inline").parse("\n".join(lines))
    result = []
    section = heading = ""
    previous = None
    for i, token in enumerate(tokens):
        if token.level or not token.map:
            continue
        start, end = token.map
        if token.type == "heading_open":
            title = tokens[i + 1].content.strip()
            if token.tag in ("h1", "h2"):
                section, heading = title, ""
            else:
                heading = title
            previous = None
            continue
        if section not in {"一句话总结", "研究问题与背景", "核心方法"}:
            continue
        body = "\n".join(lines[start:end]).strip()
        if token.type in ("fence", "table_open", "code_block") or body.startswith(
            ("[[表格:", "\\[", "$$", "|", "![")
        ):
            if previous:
                previous.end = end
                previous = None
            continue
        if token.type not in ("paragraph_open", "ordered_list_open", "bullet_list_open"):
            continue
        body = re.sub(r"\[\[证据ID:.*?\]\]", "", body)
        if token.type.endswith("list_open") and previous and previous.text.endswith(("：", ":")):
            previous.text += "\n" + body
            previous.end = end
        else:
            previous = _Discussion(section, heading, body, end)
            result.append(previous)
    return result


def _terms(text: str) -> set[str]:
    words = set(re.findall(r"[a-z][a-z0-9-]+", text.lower()))
    words.difference_update("of to and the for an in on with or by is as from this that are figure fig".split())
    words.update(re.findall(r"(?=([一-鿿]{2}))", text))
    return words


def _positions(discussions: list[_Discussion], figures: list[FigureCandidate]) -> list[int]:
    # Explicit references take precedence. Reserve these locations before
    # assigning figures whose authors provided no references in the prose.
    refs, grouped = defaultdict(list), {}
    for item in discussions:
        numbers = list(dict.fromkeys(map(int, _REFERENCE.findall(re.sub(r"`[^`\n]+`", "", item.text)))))
        if len(numbers) == 1:
            refs[numbers[0]].append(item)
        elif numbers:
            # A preview paragraph may list all the illustrations before the
            # detailed sections. Prefer a later, dedicated mention.
            grouped.setdefault(numbers[0], item.end)
    def explicit_location(figure):
        number = figure_number(figure)
        mentions = refs.get(number)
        if not mentions:
            return grouped.get(number, 0)
        topic = _terms(figure.caption + " " + figure.explanation[:150])
        overview = bool(_OVERVIEW.search(figure.caption[:120]))

        def rank(item):
            overlap = len(topic & _terms(item.heading + " " + item.text))
            dedicated = item.section != "一句话总结" or overview
            return dedicated, overlap

        return max(mentions, key=rank).end

    locations = [explicit_location(f) for f in figures]
    used = set(locations)
    core = [d for d in discussions if d.section == "核心方法"] or discussions
    summary = next((d for d in discussions if d.section == "一句话总结"), None)
    candidates = [d for d in discussions if d.section != "一句话总结"] or core
    terms = [_terms(d.text) for d in candidates]
    headings = [_terms(d.heading) for d in candidates]
    frequency = Counter(word for words, heading in zip(terms, headings) for word in words | heading)
    rankings = []
    for index, figure in enumerate(figures):
        if locations[index]:
            continue
        if index == 0 and summary and summary.end not in used and _OVERVIEW.search(figure.caption[:120]):
            locations[index] = summary.end
            used.add(summary.end)
            continue
        # Prefer specific shared terms to ubiquitous vocabulary. Chinese
        # readings bridge English captions and Chinese discussion in old drafts.
        focus = _terms(figure.caption[:150] + " " + figure.explanation.partition("\n")[0][:150])
        detail = _terms(figure.caption + " " + figure.explanation) - focus
        background = _BACKGROUND.search(figure.caption[:200] + " " + figure.explanation[:100])
        scores = []
        for item, words, heading in zip(candidates, terms, headings):
            overlap = sum((3 if w in focus else 0.5) * (2 if w in heading else 1)
                          * (2 if w.isascii() else 1) / frequency[w]
                          for w in (words | heading) & (focus | detail))
            score = overlap / sqrt(max(30, len(words)))
            if item.section == "研究问题与背景" and not background:
                score *= 0.25
            scores.append(score)
        best, second = sorted(scores + [0], reverse=True)[:2]
        rankings.append((best - second, index, scores))

    # A figure with only one good match gets priority over a figure that
    # fits equally well in two places. Never displace an explicit reference.
    for _, index, scores in sorted(rankings, key=lambda r: -r[0]):
        if max(scores) < 0.25:
            continue
        best = max(range(len(scores)), key=lambda i: scores[i] * (0.4 if candidates[i].end in used else 1))
        locations[index] = candidates[best].end
        used.add(locations[index])
    for index, end in enumerate(locations):
        if not end:
            # No topic signal. Use the remaining method paragraphs in source order.
            target = round(index * (len(core) - 1) / max(1, len(figures) - 1))
            chosen = min(range(len(core)), key=lambda i: (core[i].end in used, abs(i - target)))
            locations[index] = core[chosen].end
            used.add(locations[index])
    return locations


def place_method_figures(report: str, figures: list[FigureCandidate], analysis: str) -> str:
    lines = report.split("\n")
    discussions = _discussions(lines)
    if not discussions:
        # Even a legacy, figure-only core section can be republished.
        core = next((i for i, line in enumerate(lines) if line.strip() == "## 核心方法"), None)
        if core is None:
            return report
        discussions = [_Discussion("核心方法", "", "", core + 1)]
    inserts = defaultdict(list)
    for index, (figure, end) in enumerate(zip(figures, _positions(discussions, figures)), 1):
        number = figure_number(figure)
        label = f"Figure {number if number < 10_000 else index}"
        parts = ["<!-- method-figures -->", f"#### {label}",
                 f"![论文方法图 {label}]({figure.path.name})", "**通俗解读**",
                 *figure_reading(figure), "[查看论文原文](paper.pdf)"]
        if analysis and not figure.explanation:
            parts.extend(["#### 图示解读", analysis])
            analysis = ""
        parts.append("<!-- /method-figures -->")
        inserts[end].append("\n\n".join(parts))
    for end in sorted(inserts, reverse=True):
        lines[end:end] = ["", *inserts[end], ""]
    return "\n".join(lines)
