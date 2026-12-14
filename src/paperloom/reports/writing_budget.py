"""Extractive, section-balanced fallback when the writing request would overflow."""
from __future__ import annotations

from collections import deque
import re

from ..sources.shard_planning import estimate_tokens
from ..sources.source_spans import ID_TOKEN, normalize_grouped_source_ids
from .markdown_rendering import atomic_markdown_ranges


class WritingBudgetError(ValueError):
    """The frozen dossier is usable, but it cannot fit the writing request."""


def compact_ids(prompt: str) -> tuple[str, dict[str, str]]:
    """Give supplied full IDs short names for this one writing request."""
    names = {}

    def shorten(match):
        if not match[1].startswith(("S1-", "Q1-")):
            return match[0]
        alias = names.setdefault(match[1], f"R{len(names) + 1}")
        return f"[[证据ID:{alias}]]"

    compact = ID_TOKEN.sub(shorten, prompt)
    return compact, {alias: f"[[证据ID:{key}]]" for key, alias in names.items()}


def restore_ids(text: str, aliases: dict[str, str]) -> str:
    """Leave unknown identifiers for the standard writer evidence filter."""
    def expand(match):
        if not re.fullmatch(r"\s*R\d+(?:\s*[,，、]\s*R\d+)*\s*", match[1]):
            return match[0]
        return "".join(aliases.get(key, f"[[证据ID:{key}]]") for key in re.findall(r"R\d+", match[1]))

    return ID_TOKEN.sub(expand, normalize_grouped_source_ids(text))


def writer_allowance(config=None) -> int:
    # An application ceiling for unconfigured endpoints, not an inferred model size.
    if config is None or not config.context_window_tokens:
        return 140_000
    window = config.context_window_tokens
    output = config.report_output_limit or min(16_384, window // 4)
    return int((window - output) * 0.90) - 128


def _section_facts(sections: list[list[str]]) -> deque:
    """Rank intact paragraphs inside each subheading, then interleave headings."""
    groups = []
    for paragraphs in sections:
        ranked = sorted(enumerate(paragraphs), key=lambda item: (
            not ID_TOKEN.search(item[1]), not re.search(r"[\d%公式]|\\frac", ID_TOKEN.sub("", item[1])),
            item[0],
        ))
        if ranked:
            groups.append(deque((len(groups), i, p, estimate_tokens(p) + 2) for i, p in ranked))
    choices = deque()
    while any(groups):
        choices.extend(group.popleft() for group in groups if group)
    return choices


def _chapters(body: str):
    lines = body.split("\n")
    protected = dict(atomic_markdown_ranges(body))
    sections = [[]]
    paragraph = []

    def finish():
        if paragraph:
            sections[-1].append("\n".join(paragraph).rstrip())
            paragraph.clear()

    i = 0
    while i < len(lines):
        if i in protected:
            end = protected[i]
            paragraph.extend(lines[i:end])
            i = end
            continue
        line = lines[i]
        i += 1
        if line.startswith(("## ", "- ", "* ")) or not line.strip() or re.fullmatch(r"### 片段 \d+\s*", line):
            finish()
        if line == "## 冻结原文表格清单":
            break
        if re.fullmatch(r"### 片段 \d+\s*", line):
            if any(sections):
                yield _section_facts(sections)
            sections = [[]]
        elif line.startswith("## "):
            sections.append([])
        elif line.strip():
            paragraph.append(line)
    finish()
    if any(sections):
        yield _section_facts(sections)


def chapter_digest(facts: str, allowance: int) -> str:
    """Allocate space across shards without ever slicing a citation, formula or row."""
    _, marker, body = facts.partition("## 紧凑事实档案\n")
    if not marker:
        raise WritingBudgetError("精读写作材料超出上下文，无法按章节汇总旧版底稿，请扩大模型窗口。")
    sections = list(_chapters(body))
    selected = [[] for _ in sections]
    remaining = allowance - sum(estimate_tokens(f"### 片段 {n}\n") + 2 for n in range(1, len(sections) + 1))
    # Give every later chapter room for at least its smallest intact excerpt.
    minima = [min(item[-1] for item in queue) for queue in sections]
    reserved = sum(minima)
    if not sections or reserved > remaining:
        raise WritingBudgetError("精读写作窗口无法覆盖全部章节，请扩大上下文窗口或调低报告输出上限。")
    while any(sections):
        for queue, keep, minimum in zip(sections, selected, minima, strict=True):
            if not keep:
                reserved -= minimum
            while queue:
                group, index, paragraph, cost = queue.popleft()
                if cost <= remaining - reserved:
                    keep.append((group, index, paragraph))
                    remaining -= cost
                    break
    return "\n\n".join(f"### 片段 {n}\n" + "\n\n".join(p for _, _, p in sorted(items))
                       for n, items in enumerate(selected, 1))
