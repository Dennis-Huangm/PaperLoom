"""Optional source links. A location is not a verdict on a report's claims."""
from __future__ import annotations

import re
import unicodedata

from markdown_it import MarkdownIt

from ..sources.source_spans import ID_TOKEN, QUOTE_TOKEN, exact_span, normalize_grouped_source_ids, page_text_digest, source_spans

EVIDENCE_GUIDANCE = """出处引用是附加阅读信息。在重要陈述旁尽量保留提供的原文片段 ID；
没有 ID 时可以使用 [[证据:逐字复制的连续原文摘录]]，不要拼接或猜测原文。
没有合适出处时正常写作并省略引用，不添加“待核对”“引用冲突”“缺少可定位原文依据”等处理提示。
不自行编造引用编号或 PDF 页码；程序会为可定位的出处生成链接。"""


# A single Markdown escape before a token would disable the generated PDF link.
# Consume it only with a complete marker, leaving math and doubled slashes alone.
TOKEN = re.compile(r"(?:(?<!\\)\\)?(?:" + QUOTE_TOKEN.pattern + "|" + ID_TOKEN.pattern + ")", re.S)


def filter_writer_ids(text: str, supplied: str) -> tuple[str, int]:
    """Only a supplied identity can be reused, even for a physically valid Q1 range."""
    allowed = set(ID_TOKEN.findall(normalize_grouped_source_ids(supplied)))
    dropped = 0

    def keep(match: re.Match) -> str:
        nonlocal dropped
        if match[2] is not None:
            key = match[2].strip()
            if key in allowed:
                return f'[[证据ID:{key}]]'
        elif match[0] in supplied:
            # Legacy drafts may already contain a verbatim quotation marker.
            return match[0]
        dropped += 1
        return ''

    cleaned = TOKEN.sub(keep, normalize_grouped_source_ids(text))
    return cleaned, dropped


def unavailable_citations():
    return {'status': 'unavailable', 'citations': [], 'validated_citations': 0,
            'cited_pages': [], 'scope': 'source_location_only'}


def strip_tokens(report: str) -> str:
    return TOKEN.sub('', normalize_grouped_source_ids(report))


def _strip_model_pages(report: str) -> str:
    """Remove unregistered source-link pages without editing report content."""
    lines = report.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    protected = [(offsets[t.map[0]], offsets[t.map[1]])
                 for t in MarkdownIt('commonmark').parse(report)
                 if t.type in {'fence', 'code_block'} and t.map]
    protected.extend((m.start(), m.end()) for m in re.finditer(
        r'(?<!`)(`+)(?!`)[\s\S]*?(?<!`)\1(?!`)', report))
    links = re.compile(
        r'''(?P<prefix>\]\(\s*<?|<a\b[^>\n]*?\bhref\s*=\s*["'])(?P<url>paper\.pdf|https?://(?:www\.)?arxiv\.org/pdf/[^\s<>"'()#]+)#page\s*=\s*\d+''',
        re.I)
    def clean(match):
        if any(start <= match.start() < end for start, end in protected):
            return match[0]
        return match['prefix'] + match['url']
    return links.sub(clean, report)


def attach_citations(report: str, parsed, *, pdf_available: bool, full_report: bool):
    """Never withhold prose or change values because a citation is unavailable."""
    try:
        return _attach(report, parsed, pdf_available=pdf_available, full_report=full_report)
    except Exception:
        # All work here is optional, local and read-only. Cancellation derives
        # from BaseException and must still propagate; publication I/O is outside.
        return strip_tokens(report), unavailable_citations()


def _attach(report, parsed, *, pdf_available, full_report):
    normalize = lambda text: re.sub(r'\s+', '', unicodedata.normalize('NFKC', text))
    report = normalize_grouped_source_ids(report)
    # Model-written page fragments have no registered location. Keep the PDF
    # link itself; only the binder below supplies page-specific references.
    report = _strip_model_pages(report)
    pages = parsed.page_texts if parsed and pdf_available and full_report else []
    normalized = [normalize(page) for page in pages]
    digest = page_text_digest(pages) if pages else None
    spans = source_spans(parsed, digest=digest) if pages else {}
    citations, by_location = [], {}
    id_cache, quote_cache = {}, {}
    rejected = 0
    headings = list(re.finditer(r'(?m)^##\s+([^\n]+)', report))

    def replace(match):
        nonlocal rejected
        try:
            if match[2] is not None:
                key = match[2].strip()
                if key not in id_cache:
                    id_cache[key] = (spans.get(key) or exact_span(key, parsed, digest=digest)) if pages else None
                source = id_cache[key]
            else:
                quote = match[1]
                needle = normalize(quote)
                if needle not in quote_cache:
                    matches = [i + 1 for i, page in enumerate(normalized) if needle and needle in page]
                    quote_cache[needle] = ({'page': matches[0], 'quote': quote}
                                           if 20 <= len(needle) <= 600 and len(matches) == 1 else None)
                source = quote_cache[needle]
            if source is None:
                rejected += 1
                return ''
            quote = ' '.join(source['quote'].split())
            key = (source['page'], quote)
            citation = by_location.get(key)
            if citation is None:
                citation = {'id': len(citations) + 1, 'page': source['page'], 'quote': quote, 'sections': []}
                by_location[key] = citation
                citations.append(citation)
            if 'source_id' in source and 'source_id' not in citation:
                citation.update({k: source[k] for k in ('source_id', 'start', 'end', 'text_sha256')})
            section = next((h[1].strip() for h in reversed(headings) if h.start() < match.start()), '')
            if section and section not in citation['sections']:
                citation['sections'].append(section)
            return f'[{citation["id"]}](paper.pdf#page={citation["page"]})'
        except Exception:
            rejected += 1
            return ''

    output = TOKEN.sub(replace, report)
    return output, {'status': 'located' if citations else 'unavailable',
                    'scope': 'source_location_only', 'citations': citations,
                    'validated_citations': len(citations), 'rejected_citations': rejected,
                    'source_spans': {'available': len(spans), 'cited': sum('source_id' in c for c in citations)},
                    'parsed_pages': len(pages), 'total_pages': parsed.total_pages if parsed else None,
                    'cited_pages': sorted({c['page'] for c in citations})}
