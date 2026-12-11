"""Batch paper prompts and associate model replies with the papers in one request."""
from collections.abc import Callable, Iterable
import re
from typing import TypeVar

from ...papers.paper_data import base_id


T = TypeVar("T")


def paper_prompt_batches(
    papers: Iterable[T],
    render_block: Callable[[T], str],
    *,
    overhead_chars: int,
    max_papers: int,
    max_chars: int,
) -> list[list[tuple[T, str]]]:
    budget = max(4000, max_chars - overhead_chars)
    batches: list[list[tuple[T, str]]] = []
    batch: list[tuple[T, str]] = []
    size = 0
    for paper in papers:
        block = render_block(paper)
        # The prompt joins adjacent blocks with two newlines.
        if batch and (len(batch) >= max_papers or size + 2 + len(block) > budget):
            batches.append(batch)
            batch = []
            size = 0
        if batch:
            size += 2
        batch.append((paper, block))
        size += len(block)
    if batch:
        batches.append(batch)
    return batches


class BatchPaperIds:
    """Match exact IDs first, then use a base ID that identifies one batch entry."""

    def __init__(self, expected: Iterable[str]) -> None:
        self._expected = set(expected)
        self._by_base: dict[str, str] = {}
        for paper_id in self._expected:
            base = base_id(paper_id)
            self._by_base[base] = "" if base in self._by_base else paper_id

    def match(self, raw_id: str) -> str:
        candidate = raw_id.strip()
        if not candidate or candidate in self._expected:
            return candidate
        stripped = re.sub(r"(?i)^arxiv:\s*", "", candidate).strip()
        if stripped in self._expected:
            return stripped
        base = base_id(stripped)
        if base in self._expected:
            return base
        return self._by_base.get(base, "")
