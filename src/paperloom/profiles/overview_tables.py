"""Keep experimental comparisons together when excerpting an overview source."""
from __future__ import annotations

from collections import Counter
import re
from dataclasses import dataclass

_CAPTION = re.compile(r"^(?:#+\s*)?(?:Table|表)\s*(?:[A-Z]\.?)?\d+(?:\.\d+)*[.:：\s]", re.I)
_HEADER = re.compile(r"\b(?:models?|methods?|benchmarks?|metrics?|accuracy|Acc|Answerer)\b|模型|方法|指标", re.I)
_CELL = r"(?:[↑↓±+−-]?\d+(?:,\d{3})*(?:\.\d+)?[kKMB%]?[*∗†‡]?|[-–—])"
_CELLS = re.compile(rf"^(?:{_CELL}\s+)*{_CELL}$")
_ROW = re.compile(rf"\S.*?(?:\s+{_CELL}){{2,}}$")
_KEY_ROW = re.compile(r"\b(?:ours?|proposed|base(?:line)?|fine[- ]?tuned|full|final|hybrid|only|w/o)\b|基线|本文", re.I)


@dataclass
class Comparison:
    header: str
    rows: list[str]

    def excerpt(self, limit, terms, *, protocol_scales=()):
        """Prefer the whole table. When necessary omit rows, never parts of cells."""
        full = self._render(self.header, range(len(self.rows)))
        if len(full) <= limit:
            return full
        header = self.header + "\n[仅摘录部分完整行]"
        remaining = limit - len(header)

        # In a table with a delta column, a dash starts a new base model.
        # Repeated method names alone (e.g. "Vantage") do not identify a model.
        fields = [row.splitlines()[-1].strip("|").split("|") if "|" in row
                  else row.splitlines() for row in self.rows]
        anchors = [i for i, cells in enumerate(fields) if cells[-1].strip() in {"-", "–", "—"}]
        paired = len(anchors) >= 2 and re.search(r"[∆Δ]|improvement|gain", self.header, re.I)
        labels = Counter(cells[0] for cells in fields)
        groups = []
        anchor = None
        for i, row in enumerate(self.rows):
            if paired and i in anchors:
                anchor = i
                continue
            indices = [anchor, i] if anchor is not None else [i]
            if not paired and protocol_scales and _KEY_ROW.search(row):
                # A method and its adjacent same-size control should fit or
                # drop together. Adjacency alone does not establish a baseline.
                for j in (i + 1, i - 1):
                    if 0 <= j < len(fields) and not _KEY_ROW.search(self.rows[j]) and any(
                            size in fields[i][0].lower() and size in fields[j][0].lower()
                            for size in protocol_scales):
                        indices.append(j)
                        break
            text = " ".join(self.rows[j] for j in indices).casefold()
            last = paired and (i + 1 in anchors or i == len(fields) - 1)
            sizes = set(re.findall(r"(?<![\d.])\d+(?:\.\d+)?[bm]\b", text))
            score = (bool(sizes.intersection(protocol_scales)), sum(term in text for term in terms),
                     bool(_KEY_ROW.search(row)),
                     bool(last and labels[fields[i][0]] > 1), i == 0)
            groups.append((score, indices))
        selected = []
        for _, indices in sorted(groups, key=lambda group: group[0], reverse=True):
            new = [i for i in indices if i not in selected]
            size = sum(len(self.rows[i]) + 1 for i in new)
            if size <= remaining:
                selected.extend(new)
                remaining -= size
        if len(selected) < 2:
            return ""
        return self._render(header, sorted(selected))

    def _render(self, header, indices):
        parts = [header]
        previous = ""
        for i in indices:
            row = self.rows[i]
            if row.startswith("|") and "\n" in row:
                group, row = row.rsplit("\n", 1)
                if group != previous:
                    parts.append(group)
                previous = group
            parts.append(row)
        return "\n".join(parts)


def _markdown(lines, start):
    end = start
    rows = []
    while end < len(lines) and lines[end].startswith("|") and lines[end].count("|") >= 2:
        # Docling pads cells to the widest value in the column.
        line = re.sub(r"[ \t]*\|[ \t]*", "|", lines[end])
        rows.append(re.sub(r"-{4,}", "---", line) if re.fullmatch(r"[ |:-]+", line) else line)
        end += 1
    split = next((i + 1 for i, row in enumerate(rows) if re.fullmatch(r"[ |:-]+", row)), 1)
    header = rows[:split]
    data, group, variant_group = [], "", False
    for index, row in enumerate(rows[split:], split):
        cells = [c.strip() for c in row.split("|") if c.strip()]
        # Rows such as "Model | 3B | 32 | - | ... | -" identify variants
        # listed below them. Never excerpt a "+ think" row without its model.
        variant = index + 1 < len(rows) and rows[index + 1].startswith("|+")
        if len(cells) == 1 or (variant and len(cells) > 3 and all(c in ("-", "–", "—") for c in cells[3:])):
            group = row
            variant_group = variant
            continue
        if variant_group and not row.startswith("|+"):
            group = ""
            variant_group = False
        if not data and not group and not re.search(r"\d", row):
            header.append(row)
            continue
        data.append((group + "\n" if group else "") + row)
    # Docling repeats the spanning label in each column, with a second
    # header row after the Markdown separator. Retain both levels.
    if len(header) > 2 and split == 2:
        levels = [r.strip()[1:-1].split("|") for r in [header[0], *header[2:]]]
        if (all(r.startswith("|") and r.endswith("|") for r in header)
                and len({len(level) for level in levels}) == 1
                and all(not level[0].strip() for level in levels[1:])):
            names = [" / ".join(dict.fromkeys(v for v in column if v)) for column in zip(*levels)]
            if all(names) and len(set(names)) == len(names):
                header = ["|" + "|".join(names) + "|", header[1]]
    return end, header, data


def _plain(lines, start):
    # PyMuPDF frequently returns one cell per line. Keep their source order
    # without inferring which column a missing value belongs to.
    end, rows = start, []
    while end < len(lines):
        i = end
        while i < min(len(lines), end + 5) and lines[i] and len(lines[i]) < 140:
            if _CAPTION.match(lines[i]) or lines[i].startswith("|"):
                break
            inline = _ROW.fullmatch(lines[i])
            if inline or _CELLS.fullmatch(lines[i]):
                j = i + 1
                while j < len(lines) and _CELLS.fullmatch(lines[j]):
                    j += 1
                if not inline and j - i < 2:
                    break
                rows.append("\n".join(lines[end:j]))
                end = j
                break
            i += 1
        if end <= i:
            break
    return end, rows


def _caption(lines, i):
    end = i + 1
    while end < min(len(lines), i + 5) and lines[end] and not lines[end].startswith("|"):
        label_only = end == i + 1 and re.fullmatch(r"(?:Table|表)\s*\d+\.", lines[i], re.I)
        if ((lines[end - 1].endswith((".", "。")) and not label_only)
                or _HEADER.fullmatch(lines[end]) or _CAPTION.match(lines[end])):
            break
        end += 1
    return end


def page_parts(page):
    """Yield prose and self-contained tables, never crossing a physical page."""
    lines = [line.strip() for line in page.splitlines()]
    cursor = i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("|") and line.count("|") >= 2:
            start = i
            end, header, rows = _markdown(lines, i)
        elif _ROW.fullmatch(line) or (i + 1 < len(lines) and _CELLS.fullmatch(line)
                                     and _CELLS.fullmatch(lines[i + 1])):
            start = i if _ROW.fullmatch(line) else max(cursor, i - 1)
            end, rows = _plain(lines, start)
            if len(rows) < 2:
                i = max(i + 1, end)
                continue
            h = start
            while h > max(cursor, start - 25) and lines[h - 1] and len(lines[h - 1]) < 80:
                if _CAPTION.match(lines[h - 1]) or re.fullmatch(r"\(\d+\)", lines[h - 1]):
                    break
                if lines[h - 1].endswith((".", "。")) and not re.search(r"\b\w{1,4}\.$", lines[h - 1]):
                    break
                h -= 1
            header = lines[h:start]
            start = h
        else:
            i += 1
            continue
        # A caption can precede the header or immediately follow the last row.
        before = next((k for k in range(start - 1, max(cursor - 1, start - 7), -1)
                       if _CAPTION.match(lines[k])), None)
        after = end + int(end < len(lines) and not lines[end])
        if before is not None and not any(l.startswith("|") for l in lines[before:start]):
            header = lines[before:start] + header
            start = before
        elif after < len(lines) and _CAPTION.match(lines[after]):
            end = _caption(lines, after)
            header = lines[after:end] + header
        if end < len(lines) and re.match(r"^[∆Δ].*\d+\.\d+", lines[end]):
            # Preserve a sparse gain footer with its table, outside metric columns.
            header.append(lines[end])
            end += 1
        if header and rows:
            yield "\n".join(lines[cursor:start])
            yield Comparison("\n".join(header), rows)
            cursor = end
        i = max(i + 1, end)
    yield "\n".join(lines[cursor:])
