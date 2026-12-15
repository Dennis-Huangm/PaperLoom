"""Deterministic, page-bound source spans for model references, not entailment."""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
import hashlib
import json
import re
from typing import Any, Sequence
import unicodedata

from ..papers.models import ParsedPaper
from ..utils import normalize_space
from .shard_planning import boundary_strength, estimate_tokens, page_groups, reading_contexts
from .chapters import chapter_plan


SPAN_VERSION = 1
ID_TOKEN = re.compile(r"\[\[证据ID:((?:(?!\[\[)[^\n])*?)\]\]")
QUOTE_TOKEN = re.compile(r"\[\[证据:((?:(?!\[\[证据(?:ID)?:).)*?)\]\]", re.S)
EXACT_ID = re.compile(r"Q1-([a-f0-9]{24})-(\d{1,6})-(\d{1,10})-(\d{1,10})")
# Any fixed (S1) or exact (Q1) source ID; group 1 is the page-text digest it was issued for.
SOURCE_ID = re.compile(r"[SQ]1-([a-f0-9]{24})-\d{1,6}-\d{1,10}-\d{1,10}")


def normalize_grouped_source_ids(text: str) -> str:
    """Expand a model's bracketed ID list without inferring any source identity.

    Every emitted ID still goes through the ordinary source validation gate.
    Leave arbitrary prose and incomplete groups untouched.
    """
    pattern = r'\[\[证据ID:\s*[A-Za-z0-9-]+\s*\](?:\s*[,，]\s*\[证据ID:\s*[A-Za-z0-9-]+\s*\])+\s*\]'
    text = re.sub(pattern, lambda match: ' '.join(f'[[证据ID:{key}]]' for key in
                  re.findall(r'证据ID:\s*([A-Za-z0-9-]+)', match[0])), text)
    # Table annotations may omit the prefix and retain only a source-span ID.
    text = re.sub(r'\[\[([SQ]1-[A-Za-z0-9-]+)\]\]',
                  lambda match: f'[[证据ID:{match[1]}]]', text)
    # Prose may use a bare ID with a single bracket pair as well. Require the
    # complete span-ID shape and leave Markdown links/definitions untouched.
    # This only repairs syntax; stale or invented IDs still fail source lookup.
    text = re.sub(r'(?<![\[\\])\[([SQ]1-[a-f0-9]{24}-\d+-\d+-\d+)\](?![\](:\[])',
                  lambda match: f'[[证据ID:{match[1]}]]', text)
    # Some models emit a single bracket pair even with double-bracket guidance.
    # Repair only the delimiter; the ordinary binder still validates the ID.
    return re.sub(r'(?<!\[)\[证据ID:\s*([A-Za-z0-9-]+)\s*\](?!\])',
                  lambda match: f'[[证据ID:{match[1]}]]', text)


def page_text_digest(pages: list[str]) -> str:
    return hashlib.sha256(json.dumps(pages, ensure_ascii=False).encode('utf-8')).hexdigest()


def source_spans(parsed: ParsedPaper | None, *, digest: str | None = None) -> dict[str, dict]:
    pages = parsed.page_texts if parsed else []
    digest = digest or page_text_digest(pages)
    spans = {}
    for page_number, page in enumerate(pages, 1):
        start = 0
        while start < len(page):
            end = min(start + 500, len(page))
            if end < len(page):
                boundary = page.rfind("\n", start + 250, end)
                if boundary > start:
                    end = boundary + 1
            quote = page[start:end]
            if len(re.sub(r"\s+", "", quote)) >= 20:
                key = f"S{SPAN_VERSION}-{digest[:24]}-{page_number}-{start}-{end}"
                spans[key] = {"source_id": key, "page": page_number, "start": start, "end": end,
                              "quote": quote, "text_sha256": digest}
            if end == len(page):
                break
            start = end - 100  # Overlap preserves short sentences/table rows at boundaries.
    return spans


def exact_span(key: str, parsed: ParsedPaper | None, *, digest: str | None = None) -> dict | None:
    """Validate a quoted-text range against this complete page-text snapshot.

    Q1 ranges complement the fixed S1 windows; they never reinterpret unknown
    S1 IDs. Position validity is not semantic support for the attached claim.
    """
    match = EXACT_ID.fullmatch(key)
    if not match or not parsed:
        return None
    digest = digest or page_text_digest(parsed.page_texts)
    page, start, end = map(int, match.groups()[1:])
    if match[1] != digest[:24] or not 1 <= page <= len(parsed.page_texts):
        return None
    text = parsed.page_texts[page - 1]
    if not 0 <= start < end <= len(text) or end - start > 4000:
        return None
    quote = text[start:end]
    if not 20 <= len(re.sub(r'\s+', '', unicodedata.normalize('NFKC', quote))) <= 600:
        return None
    return {'source_id': key, 'page': page, 'start': start, 'end': end,
            'quote': quote, 'text_sha256': digest}


def _normalized_index(text: str) -> tuple[str, list[int]]:
    """``text`` without whitespace and NFKC per character, with each kept character's offset."""
    chars, offsets = [], []
    for offset, char in enumerate(text):
        for normalized in unicodedata.normalize('NFKC', char):
            if not normalized.isspace():
                chars.append(normalized)
                offsets.append(offset)
    return ''.join(chars), offsets


def relocate_citations(citations: Sequence[dict], parsed: ParsedPaper) -> dict[str, dict]:
    """Find located citations again in page texts that another PDF extraction produced.

    A saved quote must reappear verbatim on its own page, apart from whitespace and
    NFKC compatibility forms; of several occurrences the one nearest its old offset
    wins. Returns the exact range in ``parsed`` for each source ID that moved.
    """
    digest = page_text_digest(parsed.page_texts)
    indexes: dict[int, tuple[str, list[int]]] = {}
    moved = {}
    for citation in citations:
        key, page, quote = citation.get('source_id'), citation.get('page'), citation.get('quote')
        if not (isinstance(key, str) and isinstance(quote, str) and type(page) is int
                and 1 <= page <= len(parsed.page_texts)):
            continue
        needle = _normalized_index(quote)[0]
        if page not in indexes:
            indexes[page] = _normalized_index(parsed.page_texts[page - 1])
        text, offsets = indexes[page]
        old = citation['start'] if type(citation.get('start')) is int else 0
        best = None
        position = text.find(needle) if needle else -1
        while position >= 0:
            start, end = offsets[position], offsets[position + len(needle) - 1] + 1
            if best is None or abs(start - old) < abs(best[0] - old):
                best = start, end
            position = text.find(needle, position + 1)
        span = best and exact_span(f'Q1-{digest[:24]}-{page}-{best[0]}-{best[1]}', parsed, digest=digest)
        if span:
            moved[key] = span
    return moved


def ground_note_quotes(notes: list[str], parsed: ParsedPaper, spans: dict[str, dict]) -> tuple[list[str], dict[str, dict], dict]:
    """Replace only uniquely located, continuous legacy quotes with exact IDs.

    No fuzzy matching, punctuation repair, ellipsis removal, table reordering or
    cross-page joining. Source offsets retain the original PDF extraction text.
    Unresolved quotation markers are omitted without modifying their claims.
    """
    digest = page_text_digest(parsed.page_texts)
    index = [_normalized_index(page) for page in parsed.page_texts]
    bank = dict(spans)
    stats = {'quotes_seen': 0, 'quotes_grounded': 0, 'quotes_unresolved': 0}
    cache = {}

    def replace(match):
        stats['quotes_seen'] += 1
        needle = re.sub(r'\s+', '', unicodedata.normalize('NFKC', match[1]))
        if needle not in cache:
            locations = []
            if 20 <= len(needle) <= 600:
                for page_number, (text, offsets) in enumerate(index, 1):
                    position = text.find(needle)
                    while position >= 0:
                        start, end = offsets[position], offsets[position + len(needle) - 1] + 1
                        key = f'Q1-{digest[:24]}-{page_number}-{start}-{end}'
                        span = exact_span(key, parsed, digest=digest)
                        if span and re.sub(r'\s+', '', unicodedata.normalize('NFKC', span['quote'])) == needle:
                            locations.append(span)
                        if len(locations) > 1:
                            break
                        position = text.find(needle, position + 1)
                    if len(locations) > 1:
                        break
            cache[needle] = locations[0] if len(locations) == 1 else None
        span = cache[needle]
        if span:
            stats['quotes_grounded'] += 1
            bank[span['source_id']] = span
            return f'[[证据ID:{span["source_id"]}]]'
        stats['quotes_unresolved'] += 1
        return ''

    cleaned = [QUOTE_TOKEN.sub(replace, note) for note in notes]
    # Fixed and precise spans share one bounded, document-ordered source bank.
    bank = dict(sorted(bank.items(), key=lambda item: (item[1]['page'], item[1]['start'], item[1]['end'])))
    return cleaned, bank, stats


TABLE_CAPTION = re.compile(
    r"(?:(?P<line>^[ \t]*)|\b(?=Table\s+\d+\s*[:：]))Table\s+(?P<number>\d+)\s*[:：.]\s*(?P<title>[^\r\n]*)",
    re.I | re.M,
)
MARKDOWN_CAPTION = re.compile(r"^(?:#{1,6}[ \t]*)?Table[ \t]+(\d+)[ \t]*[:：.][ \t]*(.*)$", re.I | re.M)


def _table_captions(parsed: ParsedPaper | None) -> dict[int, tuple[int, re.Match[str]]]:
    found: dict[int, tuple[int, re.Match[str]]] = {}
    titles: dict[int, set[str]] = {}
    if parsed and parsed.parser == "docling":
        for match in MARKDOWN_CAPTION.finditer(parsed.text):
            titles.setdefault(int(match[1]), set()).add(normalize_space(match[2]).casefold())

    def rank(number, match):
        return (normalize_space(match['title']).casefold() in titles.get(number, ()), match['line'] is not None)

    for page, content in enumerate(parsed.page_texts if parsed else [], 1):
        for match in TABLE_CAPTION.finditer(content):
            number = int(match['number'])
            prior = found.get(number)
            if prior is None or rank(number, match) > rank(number, prior[1]):
                found[number] = page, match
    return found


def _table_inventory(captions: dict[int, tuple[int, re.Match[str]]]) -> list[dict[str, Any]]:
    inventory = []
    for number, (page, match) in sorted(captions.items()):
        title = match['title']
        visual = re.search(r"qualitative\s+(?:examples|results)|定性(?:示例|样例)", title, re.I)
        inventory.append({"number": number, "page": page, "title": " ".join(title.split())[:160],
                          "kind": "visual" if visual else "matrix"})
    return inventory


def source_table_inventory(parsed: ParsedPaper | None) -> list[dict[str, Any]]:
    """List PDF table captions with physical pages, independent of model notes."""
    return _table_inventory(_table_captions(parsed))


def _aligned_page_context(chunk: str, table_captions: dict[int, tuple[int, re.Match[str]]],
                          entries: list[list[tuple[int, str]]], start_page: int, end_page: int,
                          limit: int) -> tuple[str, tuple[int, int]]:
    """Select whole physical-page segments, giving each explicit table nearby evidence first."""
    numbers = {int(m[1]) for m in MARKDOWN_CAPTION.finditer(chunk)}
    table_pages: dict[int, set[int]] = {}
    for number in numbers.intersection(table_captions):
        page, match = table_captions[number]
        table_pages.setdefault(page, set()).add(match.start('number'))
    aligned = sorted(set(range(start_page, end_page + 1)) | table_pages.keys())
    # Rank segments by distance to the caption, preferring following rows on ties.
    # Emit the selected segments in physical order so their anchors keep their meaning.
    candidates = []
    for page in aligned:
        segments = entries[page - 1]
        captions = []
        if page in table_pages:
            ends = [end for end, _ in segments]
            captions = [bisect_right(ends, offset) for offset in table_pages[page]]
        for i, (_, text) in enumerate(segments):
            distance = min((2 * abs(i - pos) + (i < pos) for pos in captions), default=0)
            candidates.append((not captions, distance, page, i, text))
    selected: dict[int, list[tuple[int, str]]] = {}
    remaining = limit
    for _, _, page, i, text in sorted(candidates):
        header = f"=== PDF 第 {page} 页 ==="
        cost = len(text) + 1
        if page not in selected:
            cost += len(header) + (2 if selected else 0)
        if cost <= remaining:
            selected.setdefault(page, []).append((i, text))
            remaining -= cost
    blocks = ["\n".join([f"=== PDF 第 {page} 页 ===", *(text for _, text in sorted(selected[page]))])
              for page in sorted(selected)]
    return "\n\n".join(blocks), (aligned[0], aligned[-1])


_ANCHOR_ID_TOKEN = re.compile(
    r"\[?\[证据ID:\s*(P\d+-S\d+(?:\s*[,，、]\s*P\d+-S\d+)*)\s*\]?\]"
)
_GROUPED_ANCHOR_BLOCK = re.compile(
    r"\[\s*(\[证据ID:\s*P\d+-S\d+(?:\s*[,，、]\s*P\d+-S\d+)*\s*\](?:\s*[,，、]\s*\[证据ID:\s*P\d+-S\d+(?:\s*[,，、]\s*P\d+-S\d+)*\s*\])+)\s*\]"
)
# Some extractors emit [[P1-S2]] next to [[证据ID:P1-S1]]. Resolve only
# explicit short tags, not Markdown links, escaped brackets or arbitrary IDs.
_DOUBLE_ANCHOR_TOKEN = re.compile(
    r"(?<![\[\\])\[\[\s*(P\d+-S\d+(?:\s*[,，、]\s*P\d+-S\d+)*)\s*\]\](?![\](:])"
)
_BARE_ANCHOR_TOKEN = re.compile(
    r"(?<![\[\\])\[(P\d+-S\d+(?:\s*[,，、]\s*P\d+-S\d+)*)\](?![\](:\[])"
)


_SENTENCE_END = re.compile(r"""(?:[。！？]|[.!?](?=["'”’）)]*(?:\s|$)))["'”’）)]*\s*""")
_ABBREVIATION = re.compile(r'(?i)\b(?:figs?|eqs?|tab|sec|ref|dr|prof|vs|al|e\.g|i\.e|[a-z])\.$')


def sentence_ends(page: str) -> list[int]:
    """Physical offsets, not normalized text: a PDF line wrap need not end a claim."""
    ends = []
    for match in _SENTENCE_END.finditer(page):
        pos = match.start()
        if page[pos] == '.' and _ABBREVIATION.search(page, max(0, pos - 12), pos + 1):
            continue
        ends.append(match.end())
    return ends


def _segment_page_text(page: str, *, target_nfkc: int = 420, max_nfkc: int = 550) -> list[tuple[int, int, bool]]:
    """Partition one physical page into contiguous non-overlapping segments matching exact_span bounds."""
    if not page:
        return []
    weights = [
        0 if ch.isspace() else len(re.sub(r"\s+", "", unicodedata.normalize("NFKC", ch)))
        for ch in page
    ]
    n = len(page)
    ends = sentence_ends(page)
    segments: list[tuple[int, int, bool, int]] = []  # (start, end, anchored, nfkc_count)
    start = 0
    while start < n:
        cursor = start
        count = 0
        while cursor < n and count < max_nfkc and (cursor - start) < 3400:
            if count and count + weights[cursor] > max_nfkc:
                break
            count += weights[cursor]
            cursor += 1
        end = cursor
        if end < n:
            search_lo = start + max(1, (end - start) // 2)
            # Prefer the last complete sentence. A table, equation or very
            # long sentence can still fall back to the old line/word cuts.
            last = bisect_right(ends, end) - 1
            if last >= 0 and ends[last] >= search_lo:
                end = ends[last]
            else:
                split = page.rfind("\n", search_lo, end)
                if split < 0 and count >= target_nfkc:
                    split = page.rfind(" ", search_lo, end)
                if split >= 0:
                    end = split + 1
            count = sum(weights[start:end])
        if count < 20:
            if segments and segments[-1][2] and (segments[-1][3] + count) <= 580 and (end - segments[-1][0]) <= 3800:
                prev_start, _, _, prev_count = segments[-1]
                segments[-1] = (prev_start, end, True, prev_count + count)
            else:
                segments.append((start, end, False, count))
        else:
            segments.append((start, end, True, count))
        start = end
    return [(s, e, anchored) for s, e, anchored, _ in segments]


def split_text_preserving_tables(text: str, max_chars: int, *, tokens: int | None = None,
                                 reserve: int = 0) -> list[str]:
    size = max(4000, max_chars)
    target = max(1, tokens - reserve) if tokens else None
    table_ranges: list[tuple[int, int]] = []
    for match in re.finditer(r"(?m)^\|[^\n]*(?:\n\|[^\n]*)+\n?", text):
        start = match.start()
        prefix = text[:start].rstrip()
        paragraph_start = prefix.rfind("\n\n") + 2 if "\n\n" in prefix else 0
        if re.match(r"(?:#{1,6}\s*)?(?:Table\s+\d+|表\s*\d+)\s*[:：.]", prefix[paragraph_start:], re.I):
            start = paragraph_start
        table_ranges.append((start, match.end()))
    chapters = [m.start() for m in re.finditer(r"(?m)^(?:#{1,5} |[A-Z一-鿿0-9]).{0,96}$", text)
                if boundary_strength(m[0]) >= 2]
    chunks: list[str] = []
    cursor = 0
    while cursor < len(text):
        end = min(cursor + size, len(text))
        if target and estimate_tokens(text[cursor:end]) > target:
            low, high = cursor, end
            while high - low > 1:
                mid = (low + high) // 2
                if estimate_tokens(text[cursor:mid]) <= target:
                    low = mid
                else:
                    high = mid
            end = low
        if end < len(text):
            lower = (cursor + end) // 2
            i = bisect_right(chapters, end) - 1
            boundary = chapters[i] if i >= 0 and chapters[i] >= lower else text.rfind("\n\n", lower, end)
            if boundary > cursor:
                end = boundary
        for start, finish in table_ranges:
            if start <= end < finish and end > start:
                end = start if start > cursor else finish
                break
        if end <= cursor or (tokens and estimate_tokens(text[cursor:end]) > tokens):
            raise ValueError("模型上下文不足以容纳完整原表，请检查上下文窗口与报告输出上限。")
        chunks.append(text[cursor:end])
        cursor = end
    return chunks or [""]


def source_supplement(parsed: ParsedPaper | None) -> str:
    """Pass bounded original front matter and URL contexts past lossy notes."""
    if parsed is None or (not parsed.page_texts and not (parsed.text or "").strip()):
        return "无补充原文。"
    front = parsed.page_texts[0] if parsed.page_texts else parsed.text
    front = front[:5000]
    blocks = ["首页原文节选（可能截断；作者自述不等于外部核验）：\n" + front]
    texts = [*parsed.page_texts, parsed.text]
    seen: set[str] = set()
    for text in texts:
        for match in re.finditer(r"https?://[^\s<>]+", text):
            start = max(0, match.start() - 100)
            end = min(len(text), match.end() + 220)
            excerpt = text[start:end].strip()
            key = normalize_space(excerpt)
            if not key or key in seen or excerpt in front:
                continue
            seen.add(key)
            blocks.append("链接附近原文（可能属于参考文献，需判断归属）：\n" + excerpt[:500])
            if len(seen) == 12:
                return "\n\n".join(blocks)
    return "\n\n".join(blocks)


@dataclass(frozen=True, slots=True)
class SourceShard:
    index: int
    total: int
    prompt_text: str
    page_range: tuple[int, int]
    context: str = ""
    topic: str = ""

    @property
    def extraction_text(self) -> str:
        return self.context + self.prompt_text


@dataclass(frozen=True, slots=True)
class SourceMaterial:
    """In-process module packaging parsed PDF text into non-duplicated shards with compact anchors."""

    shards: tuple[SourceShard, ...]
    table_inventory: tuple[dict[str, Any], ...]
    front_supplement: str
    parser: str
    page_texts: tuple[str, ...]
    anchor_map: dict[str, str]
    _parsed: ParsedPaper | None = None

    @classmethod
    def build(cls, parsed: ParsedPaper | None, *, max_shard_chars: int = 100_000,
              abstract: str = "", max_input_tokens: int | None = None,
              mode: str = "economy", chapter_prompt_tokens: int = 0) -> SourceMaterial:
        if parsed is None or not (parsed.text or "").strip():
            return cls(
                shards=(),
                table_inventory=(),
                front_supplement="无补充原文。",
                parser=parsed.parser if parsed else "pymupdf",
                page_texts=(),
                anchor_map={},
                _parsed=parsed,
            )
        limit = max(4000, int(max_shard_chars))
        if max_input_tokens is not None and max_input_tokens < 1:
            raise ValueError("模型上下文没有可用的正文空间。")
        pages = list(parsed.page_texts or [])
        digest = page_text_digest(pages)[:24] if pages else ""
        try:
            table_captions = _table_captions(parsed)
            inventory = tuple(_table_inventory(table_captions))
        except Exception:
            table_captions = {}
            inventory = ()
        anchor_map: dict[str, str] = {}
        page_segments: list[list[tuple[int, str]]] = []
        rendered_units: list[tuple[int, str]] = []  # (page_num, line_block)
        page_chars = sum(map(len, pages))
        text_body_len = len(re.sub(r"\[第 \d+ 页\]\n?", "", parsed.text).strip())
        use_single_page_stream = (
            bool(pages) and parsed.parser != "docling" and text_body_len > 0
            and text_body_len * 0.75 <= page_chars <= text_body_len * 1.25 + 200
        )
        plan = []
        if mode == "chapter":
            plan = chapter_plan("\n".join(pages) if use_single_page_stream else parsed.text,
                                markdown=not use_single_page_stream)
        if plan and max_input_tokens is not None:
            max_input_tokens -= chapter_prompt_tokens
            if max_input_tokens < 512:
                raise ValueError("模型窗口无法容纳章节提示与正文，请调低报告输出上限或使用经济模式。")
        unit_topics: dict[int, str] = {}
        page_offset = 0
        cuts = dict(plan) if use_single_page_stream else {}
        body_limit = min(limit, 40_000) if plan else limit

        for page_num, page in enumerate(pages, start=1):
            # A page can end one chapter and start the next. Keep absolute
            # offsets and page-wide segment numbering across the boundary.
            offsets = [0] + [p - page_offset for p in cuts if page_offset < p < page_offset + len(page)]
            segs = []
            for left, right in zip(offsets, offsets[1:] + [len(page)]):
                segs.extend((left + a, left + b, anchored)
                            for a, b, anchored in _segment_page_text(page[left:right]))
            header = f"=== PDF 第 {page_num} 页 ==="
            seg_idx = 0
            entries = []
            parts = [header]
            size = len(header)
            if page_offset in cuts:
                unit_topics[len(rendered_units)] = cuts[page_offset]
            for start, end, anchored in segs:
                snippet = page[start:end]
                if anchored:
                    seg_idx += 1
                    tag = f"P{page_num}-S{seg_idx}"
                    canonical = f"Q1-{digest}-{page_num}-{start}-{end}"
                    anchor_map[tag] = canonical
                    entry = f"[{tag}] {snippet}"
                else:
                    entry = snippet
                entries.append((end, entry))
                boundary = cuts.get(page_offset + start)
                if len(parts) > 1 and (
                    boundary or size + len(entry) + 1 > body_limit or
                    (max_input_tokens and estimate_tokens("\n".join([*parts, entry])) > max_input_tokens)
                ):
                    rendered_units.append((page_num, "\n".join(parts)))
                    parts = [header]
                    size = len(header)
                    if boundary:
                        unit_topics[len(rendered_units)] = boundary
                parts.append(entry)
                size += len(entry) + 1
            rendered_units.append((page_num, "\n".join(parts)))
            page_segments.append(entries)
            page_offset += len(page) + 1

        shards: list[SourceShard] = []
        if use_single_page_stream:
            grouped = []
            starts = list(unit_topics) or [0]
            for first, last in zip(starts, starts[1:] + [len(rendered_units)]):
                ranges = page_groups(rendered_units[first:last], pages, body_limit, max_input_tokens)
                grouped.extend((first + a, first + b, unit_topics.get(first, "")) for a, b in ranges)
            total = len(grouped)
            for idx, (start, end, topic) in enumerate(grouped, start=1):
                shards.append(
                    SourceShard(
                        index=idx,
                        total=total,
                        prompt_text="\n\n".join(text for _, text in rendered_units[start:end]),
                        page_range=(rendered_units[start][0], rendered_units[end - 1][0]),
                        topic=topic,
                    )
                )
        else:
            # Docling also needs physical evidence. Reserve room for anchors
            # when the raw stream already requires multiple requests.
            reserve = 0
            if max_input_tokens and pages and estimate_tokens(parsed.text) > max_input_tokens:
                reserve = max_input_tokens // 4
            raw_limit = body_limit
            if parsed.parser == "docling" and pages and (plan or len(parsed.text) > limit):
                raw_limit = min(body_limit, max(4000, limit - min(6000, limit // 5)))
            raw_chunks = []
            sections = plan or [(0, "")]
            for (pos, topic), (end, _) in zip(sections, sections[1:] + [(len(parsed.text), "")]):
                for chunk in split_text_preserving_tables(parsed.text[pos:end], raw_limit,
                                                           tokens=max_input_tokens, reserve=reserve):
                    raw_chunks.append((chunk, topic))
            total = len(raw_chunks)
            page_count = len(pages)
            consumed = 0
            for idx, (chunk, topic) in enumerate(raw_chunks, start=1):
                if page_count:
                    p_start = max(1, ((idx - 1) * page_count) // total + 1)
                    p_end = max(p_start, (idx * page_count) // total)
                    if plan:
                        p_start = 1 + consumed * page_count // len(parsed.text)
                        consumed += len(chunk)
                        p_end = 1 + (consumed - 1) * page_count // len(parsed.text)
                    header = "\n\n=== 对应物理页原文与短锚点（仅供表格核对与 [[证据ID:P页-S段]] 引用）===\n"
                    room = limit
                    if total > 1 and raw_limit < limit:
                        room = max(1200, limit - len(chunk) - len(header) - min(1600, limit // 10))
                    if max_input_tokens:
                        remaining = max_input_tokens - estimate_tokens(chunk + header) - 2
                        room = min(room, (remaining - min(reserve // 3, 1200)) // 2)
                    anchor_block, page_range = _aligned_page_context(
                        chunk, table_captions, page_segments, p_start, p_end, room
                    )
                    prompt_text = chunk + header + anchor_block if anchor_block else chunk
                else:
                    prompt_text = chunk
                    page_range = (0, 0)
                shards.append(
                    SourceShard(
                        index=idx,
                        total=total,
                        prompt_text=prompt_text,
                        page_range=page_range,
                        topic=topic,
                    )
                )

        if len(shards) > 1:
            contexts = reading_contexts(pages, abstract, [s.prompt_text for s in shards],
                                        [s.page_range for s in shards], limit, max_input_tokens,
                                        topics=[s.topic for s in shards])
            shards = [SourceShard(s.index, s.total, s.prompt_text, s.page_range, context, s.topic)
                      for s, context in zip(shards, contexts, strict=True)]
        return cls(
            shards=tuple(shards),
            table_inventory=inventory,
            front_supplement=source_supplement(parsed),
            parser=parsed.parser,
            page_texts=tuple(pages),
            anchor_map=anchor_map,
            _parsed=parsed,
        )

    def resolve_citations(self, text: str, *, shard: SourceShard | None = None) -> str:
        """Deterministically expand compact [P3-S4] anchors into canonical Q1 IDs and ground legacy quotes."""
        if not text:
            return text
        anchor_map = self.anchor_map
        if shard is not None:
            # A valid page number is not permission to cite an unseen shard.
            supplied = set(re.findall(r'(?m)^\[(P\d+-S\d+)\] ', shard.prompt_text))
            anchor_map = {tag: anchor_map[tag] for tag in supplied if tag in anchor_map}

        def expand_list(raw_list: str) -> str:
            tags = [item.strip() for item in re.split(r"[,，、]", raw_list) if item.strip()]
            resolved = [f"[[证据ID:{anchor_map[tag]}]]" for tag in tags if tag in anchor_map]
            return " ".join(resolved)

        # Protect fenced code blocks from anchor rewriting.
        parts: list[str] = []
        fenced = False
        buf: list[str] = []

        def flush_prose(lines: list[str]) -> str:
            chunk = "".join(lines)
            chunk = _GROUPED_ANCHOR_BLOCK.sub(
                lambda m: " ".join(
                    f"[[{item.strip().strip('[]')}]]"
                    for item in re.findall(r"\[证据ID:[^\]]+\]", m[1])
                ),
                chunk,
            )
            chunk = _ANCHOR_ID_TOKEN.sub(lambda m: expand_list(m[1]), chunk)
            chunk = _DOUBLE_ANCHOR_TOKEN.sub(lambda m: expand_list(m[1]), chunk)
            chunk = _BARE_ANCHOR_TOKEN.sub(lambda m: expand_list(m[1]) or m[0], chunk)
            return chunk

        for line in text.splitlines(keepends=True):
            if re.match(r"^ {0,3}(?:`{3,}|~{3,})", line):
                if not fenced:
                    if buf:
                        parts.append(flush_prose(buf))
                        buf.clear()
                    fenced = True
                    parts.append(line)
                else:
                    fenced = False
                    parts.append(line)
            elif fenced:
                parts.append(line)
            else:
                buf.append(line)
        if buf:
            parts.append(flush_prose(buf))
        resolved_text = "".join(parts)
        resolved_text = normalize_grouped_source_ids(resolved_text)
        if self._parsed is not None and "[[证据:" in resolved_text:
            try:
                grounded, _, _ = ground_note_quotes([resolved_text], self._parsed, {})
                resolved_text = grounded[0]
            except Exception:
                # An unresolved quotation must not bind against a different
                # shard when the publisher later sees the whole document.
                if shard and shard.total > 1:
                    resolved_text = QUOTE_TOKEN.sub("", resolved_text)
        if shard and shard.total > 1:
            # Legacy quotes and full IDs bypass short-tag expansion. Keep
            # only source ranges covered by this shard's actual evidence.
            ranges = {}
            visible = [tuple(map(int, key.rsplit("-", 3)[1:])) for key in anchor_map.values()]
            for page, start, end in sorted(visible):
                spans = ranges.setdefault(page, [])
                if spans and spans[-1][1] == start:
                    spans[-1] = (spans[-1][0], end)
                else:
                    spans.append((start, end))

            def local_id(match):
                if not re.fullmatch(r"[SQ]1-[a-f0-9]{24}-\d{1,6}-\d{1,10}-\d{1,10}", match[1]):
                    return match[0]
                page, start, end = map(int, match[1].rsplit("-", 3)[1:])
                return match[0] if any(a <= start and end <= b for a, b in ranges.get(page, ())) else ""

            resolved_text = ID_TOKEN.sub(local_id, resolved_text)
        return resolved_text
