"""Select bounded, page-bound originals for the sole prose writing pass."""
from __future__ import annotations

from bisect import bisect_left
import re

from ..papers.models import ParsedPaper
from ..utils import normalize_space
from .experiment_context import ExperimentContext, experiment_context
from .source_spans import ID_TOKEN, exact_span, page_text_digest, sentence_ends, source_spans


# Keep late sections in contention even in papers with very long methods.
_TOPICS = tuple(re.compile(pattern, re.I) for pattern in (
    r'without early stopping|disallowed|未使用早停|禁止的',
    r'limitations?|failure cases?|fails? to|局限|失败案例|不足之处',
    r'ablation|sensitivity analysis|candidate sets differ|retrospective|held[- ]out|消融|敏感性分析|回顾性',
    r'implementation details|hyperparameters?|batch size|learning rate|reproducib|实现细节|超参数|学习率|复现',
    r'bootstrap|correlation|statistically|variance|experimental (?:setup|settings?|results?)|baselines?|datasets?|evaluation metrics?|实验设置|基线|数据集|评价指标',
    r'algorithm|objective function|loss function|we (?:compute|define|derive)|architecture|methodology|'
    r'where .{1,40} denotes|算法|目标函数|损失函数|计算过程|架构|其中.{1,24}表示',
))
_CONDITIONS = re.compile(
    r'does not use|not (?:a |an )?(?:held[- ]out|independent)|'
    r'candidate sets differ|rather than a held-out|fixed budget|equal (?:time|gpu)|confidence intervals?|'
    r'未使用|不早停|等预算|置信区间|仅限于', re.I)


def _overlap(span: dict, intervals: list[tuple[int, int]]) -> float:
    """Fraction of this window covered by the union of sorted physical ranges."""
    cursor = span['start']
    covered = 0
    for start, end in intervals:
        covered += max(0, min(span['end'], end) - max(cursor, start))
        cursor = max(cursor, end)
    return covered / (span['end'] - span['start'])


def _align_excerpt(span: dict, parsed: ParsedPaper, digest: str, ends: list[int]) -> dict:
    """Prefer complete sentences around a fixed S1 window without redefining S1."""
    page, start, end = span['page'], span['start'], span['end']
    i = bisect_left(ends, start)
    j = bisect_left(ends, end)
    # Only move the beginning forward: a bibliography may precede this range.
    if start and i < len(ends) and ends[i] - start <= 120:
        start = ends[i]
    if end < len(parsed.page_texts[page - 1]):
        if j < len(ends) and ends[j] - end <= 120:
            end = ends[j]
        elif j and end - ends[j - 1] <= 120:
            end = ends[j - 1]
    if (start, end) == (span['start'], span['end']):
        return span
    key = f'Q1-{digest[:24]}-{page}-{start}-{end}'
    return exact_span(key, parsed, digest=digest) or span


def rewrite_excerpts(parsed: ParsedPaper | None, fact_text: str, front: str, *, budget: int = 8000,
                     context: ExperimentContext | None = None) -> str:
    """Prefer uncovered details. Never truncate a span or synthesize a citation."""
    if not parsed or not parsed.page_texts:
        return ''
    context = context or experiment_context(parsed.page_texts)
    supplied = normalize_space(front + '\n' + fact_text)
    digest = page_text_digest(parsed.page_texts)
    spans = source_spans(parsed, digest=digest)
    cited = {}
    for token in set(ID_TOKEN.findall(fact_text)):
        source = spans.get(token) or exact_span(token, parsed, digest=digest)
        if source:
            cited.setdefault(source['page'], []).append((source['start'], source['end']))
    for ranges in cited.values():
        ranges.sort()
    mentions = {}
    for mention in context.figures.values():
        if not mention.direct:
            continue
        mentions.setdefault(mention.page, []).append(mention.offset)

    groups = [[] for _ in range(len(_TOPICS) + 2)]
    seen = set()
    ends = {}
    for key, span in spans.items():
        page = span['page']
        # A page can end its bibliography and begin an appendix inside the
        # same S1 window. Issue a separately validated exact range for the
        # suffix, never a cropped quote under the original window's ID.
        for start, end in context.bibliography.get(page, ()):
            if start < span['end'] and end > span['start']:
                key = f"Q1-{digest[:24]}-{page}-{end}-{span['end']}"
                span = exact_span(key, parsed, digest=digest)
                if not span:
                    break
        if not span:
            continue
        if page not in ends:
            ends[page] = sentence_ends(parsed.page_texts[page - 1])
        aligned = _align_excerpt(span, parsed, digest, ends[page])
        if not _overlap(aligned, context.bibliography.get(page, [])):
            span = aligned
        key = span['source_id']
        quote = span['quote'].strip()
        if re.search(r'(?m)^\s*\|.*\|', quote):
            continue
        normalized = normalize_space(quote)
        if key in fact_text or normalized in supplied or normalized in seen:
            continue
        coverage = _overlap(span, cited.get(page, []))
        discussion = any(span['start'] <= pos < span['end'] for pos in mentions.get(page, ()))
        if discussion:
            topic = 0
        elif _CONDITIONS.search(normalized):
            topic = 1
        else:
            topic = next((i for i, pattern in enumerate(_TOPICS, 2) if pattern.search(normalized)), None)
        if topic is None:
            continue
        # Dense plot labels and matrix fragments are poor prose evidence.
        lines = quote.splitlines()
        noisy = len(lines) >= 10 and sum(len(line.strip()) <= 12 for line in lines) > len(lines) / 2
        priority = (noisy and not discussion, coverage)
        groups[topic].append((priority, span, f'第 {page} 页 [[证据ID:{key}]]\n{quote}'))
        seen.add(normalized)

    # Reserve the first turn per topic, then prefer comparison conditions
    # and uncovered prose over repeated plot fragments.
    queue = []
    for topic, group in enumerate(groups):
        group.sort(key=lambda item: item[0])
        for rank, ((noisy, coverage), span, block) in enumerate(group):
            priority = (noisy, rank > 0, topic > 2 or rank >= 5, coverage, rank)
            queue.append((priority, span, block))
    selected = []
    ranges = {}
    for _, span, block in sorted(queue, key=lambda item: item[0]):
        if len(block) + 2 > budget:
            continue
        page = ranges.setdefault(span['page'], [])
        if any(start < span['end'] and end > span['start'] for start, end in page):
            continue
        selected.append(block)
        page.append((span['start'], span['end']))
        budget -= len(block) + 2
    return '\n\n'.join(selected)
