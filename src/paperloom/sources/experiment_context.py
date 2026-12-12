"""Physical-page boundaries and explicit body references, independent of float placement."""
from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Sequence

from .figure_sections import appendix_heading_id


@dataclass(frozen=True)
class Mention:
    section: str
    page: int
    offset: int
    direct: bool


@dataclass
class ExperimentContext:
    figures: dict[int, Mention] = field(default_factory=dict)
    tables: dict[int, Mention] = field(default_factory=dict)
    bibliography: dict[int, list[tuple[int, int]]] = field(default_factory=dict)


_REFERENCES = re.compile(r'(?:\d+\.?\s*)?(?:references|bibliography|参考文献)', re.I)
_NUMBER = r'(?:\d+(?:\.\d+)*|[A-Z](?:\.\d+)*)\.?'
_HEADING = re.compile(rf'({_NUMBER})\s+((?:\([A-Z]+\d+\)\s+)?[A-Z\u4e00-\u9fff][^.!?。！？]{{0,95}})')
_REFERENCE = re.compile(r'(\bfigures?\b|\bfigs?\.?|\btables?\b|图|表)\s*(\d{1,5}(?:(?:,\s*|\s+and\s+|、)\d{1,5})*)(?![0-9a-z])', re.I)
_DIRECT = re.compile(r'\s+(?:shows?|reports?|compares?|presents?|illustrates?|follows?|summari[zs]es?|lists?)\b', re.I)


def _headings(page: str):
    """Combine standalone section numbers with their title without changing offsets."""
    lines = page.splitlines(keepends=True)
    offset = 0
    for i, raw in enumerate(lines):
        line = raw.strip()
        title = line
        if re.fullmatch(_NUMBER, line) and i + 1 < len(lines):
            title += ' ' + lines[i + 1].strip()
        yield offset + len(raw) - len(raw.lstrip()), line, title
        offset += len(raw)


def experiment_context(pages: Sequence[str]) -> ExperimentContext:
    result = ExperimentContext()
    section = ''
    in_references = False
    in_appendix = False
    # Prefer a statement describing the figure over a passing cross-reference.
    # If equally strong sections disagree, do not guess from their order.
    candidates = {}
    for number, page in enumerate(pages, 1):
        start = 0
        for offset, line, title in _headings(page):
            if _REFERENCES.fullmatch(title):
                if not in_references:
                    start = offset
                in_references = True
                section = ''
                continue
            # A wrapped bibliography entry such as “A Survey of ...” is not an appendix.
            lettered = title != line or in_appendix or (in_references and not re.match(
                r'A (?:Survey|Review|Study|New|Novel|Unified|General|Simple) (?:of |on |[A-Z])', title))
            appendix = appendix_heading_id(title, allow_lettered=lettered)
            if appendix is not None or re.fullmatch(r'附录(?:\s*[A-Z])?(?:[：: ]+[^。！？]{1,80})?', title):
                if in_references and start < offset:
                    result.bibliography.setdefault(number, []).append((start, offset))
                in_references = False
                in_appendix = True
                section = title
                continue
            if in_references:
                continue
            if match := _HEADING.fullmatch(title):
                label = match[1].rstrip('.')
                # Main chapter titles are too broad to override a layout heading.
                if label[0].isdigit():
                    section = title if '.' in label else ''
                    continue
            if not section:
                continue
            for ref in _REFERENCE.finditer(line):
                rest = line[ref.end():]
                if not ref.start() and re.match(r'\s*[.:：|]', rest):
                    continue  # caption, not a discussion
                figure = ref[1].lower().startswith(('fig', '图'))
                direct = bool(_DIRECT.match(rest))
                mention = Mention(section, number, offset + ref.start(), direct)
                for n in re.findall(r'\d+', ref[2]):
                    choices = candidates.setdefault((figure, int(n)), {})
                    choices.setdefault(direct, {}).setdefault(section, mention)
        if in_references and start < len(page):
            result.bibliography.setdefault(number, []).append((start, len(page)))
    for (figure, n), choices in candidates.items():
        best = choices[max(choices)]
        if len(best) == 1:
            target = result.figures if figure else result.tables
            target[n] = next(iter(best.values()))
    return result
