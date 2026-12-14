"""Plan non-overlapping reading ranges and bounded, non-citable context."""
from __future__ import annotations

import re
from collections import Counter, defaultdict


def estimate_tokens(text: str) -> int:
    """Conservative proxy for heterogeneous tokenizers, not a tokenizer guarantee."""
    # Charge Latin prose in groups of three, digits and markup more heavily,
    # and count non-ASCII by UTF-8 length (roughly 1.5 tokens per CJK glyph).
    latin = sum(len(s) for s in re.findall(r"[a-zA-Z ]+", text))
    ascii_symbols = sum(1 for c in text if c.isascii()) - latin
    return (latin + 2) // 3 + (len(text.encode()) - latin + ascii_symbols + 1) // 2


_CHAPTER = re.compile(
    r"^(?:#{1,5}\s+|(?:\d{1,2}(?:\.\d+)*[.)]?|[A-Z]\.)\s+[A-Z一-鿿]"
    r"|(?i:introduction|related work|methods?|methodology|experiments?|results|discussion|"
    r"conclusions?|references|bibliography|引言|相关工作|方法|实验|结论|参考文献)$)")
_APPENDIX = re.compile(r"^(?:appendix|appendices|supplementary material|附录)(?:\s*[A-Z])?(?:[.:： ]+.{1,75})?$", re.I)


def boundary_strength(text: str) -> int:
    lines = text.lstrip().splitlines()[:3]
    if not lines:
        return 0
    title = lines[0].strip().lstrip("# ").strip()
    if _APPENDIX.fullmatch(title) and not title.endswith((".", "。")):
        return 4
    if len(lines) > 1 and re.fullmatch(r"\d{1,2}(?:\.\d+)*\.?|[A-Z]", title):
        title += " " + lines[1].strip()
    if len(title) <= 96 and not title.endswith((".", "。")):
        if lines[0].startswith("#") or _CHAPTER.match(title):
            return 2
        if re.match(r"^[A-Z] [A-Z一-鿿]", title) and re.fullmatch(r"[A-Z]", lines[0].strip()):
            return 4 if title.startswith("A ") else 2
    return 0


def _page_breaks(pages: list[str]) -> list[int]:
    # Ignore a repeated conference/paper header, but not a repeated short
    # chapter marker or the beginning of a table carried across pages.
    lines = [p.strip().splitlines()[:4] for p in pages]
    headers = Counter(line.strip() for page in lines for line in page[:2]
                      if len(line) >= 15 and not boundary_strength(line))
    strengths = []
    for page in lines:
        while page and headers[page[0].strip()] >= 3:
            page = page[1:]
        strengths.append(boundary_strength("\n".join(page)))
    return strengths


def page_groups(units: list[tuple[int, str]], pages: list[str], limit: int,
                tokens: int | None) -> list[tuple[int, int]]:
    """Minimize calls first, then prefer chapter breaks and balanced loads."""
    costs = [estimate_tokens(text) if tokens else 0 for _, text in units]
    strengths = _page_breaks(pages)
    breaks = [strengths[p - 1] if i and p != units[i - 1][0] else 0
              for i, (p, _) in enumerate(units)]
    # Each entry stores calls, layout penalty, and the previous cut.
    plans = [(0, 0.0, 0)]
    for end in range(1, len(units) + 1):
        best = None
        chars = count = 0
        for start in range(end - 1, -1, -1):
            chars += len(units[start][1]) + (2 if chars else 0)
            count += costs[start] + (2 if count else 0)
            if chars > limit or (tokens and count > tokens):
                break
            calls, penalty, _ = plans[start]
            load = max(chars / limit, count / tokens if tokens else 0)
            # Prefer leaving space for a short guide on *every* shard over
            # filling one to the brim and leaving another almost empty.
            tight = limit - chars < 300 or (tokens is not None and tokens - count < 602)
            candidate = (calls + 1, penalty + (1 - load) ** 2 + 5 * tight - breaks[start], start)
            if best is None or candidate < best:
                best = candidate
        if best is None:
            raise ValueError("模型上下文不足以容纳单个原文证据段，请检查上下文窗口与报告输出上限。")
        plans.append(best)
    result = []
    end = len(units)
    while end:
        start = plans[end][2]
        result.append((start, end))
        end = start
    return result[::-1]


_APP_TITLE = re.compile(
    r"(?m)^(?:(?:Appendix|APPENDIX|附录)[ \t]*)?([A-Z])[.:：]?(?:[ \t]+|\n)"
    r"([A-Z一-鿿][^\n]{2,86})$")
_CAPTION = re.compile(r"(?im)^(figure|fig\.?|table|图|表)[ \t]*(\d+)(?:[ \t]*[:.|：][ \t]*|\s+)(.{2,110})")
_REF = re.compile(r"(?i)(?:\b(?:appendix|section|app\.|sec\.)|附录|\u00a7)\s*([A-Z])\b"
                  r"|(\bfigure|\bfig\.?|\btable|图|表)\s*(\d+)\b")
_DEFINITION = re.compile(
    r"\b(?:we (?:define|denote|introduce|propose|study|ask)|denotes?|defined as|stands for|"
    r"where [A-Za-z]\w* (?:is|are)|let [A-Za-z]\w* be)\b|定义为|表示为|记为|本文提出|研究问题", re.I)


def _label(name: str, number: str) -> str:
    return ("Table " if name.lower() in ("table", "表") else "Figure ") + number


def _plain(text: str) -> str:
    return " ".join(re.sub(r"\[P\d+-S\d+\]|=== PDF 第 \d+ 页 ===", "", text).split())


def _links(pages: list[str]) -> dict[int, list[tuple[int, str]]]:
    """Index actual headings and captions, including references back to the main text."""
    destinations = {}
    appendix = False
    for n, page in enumerate(pages, 1):
        if re.search(r"(?im)^(?:appendix|appendices|附录|references|bibliography)\s*$", page):
            appendix = True
        for match in _APP_TITLE.finditer(page):
            if not appendix and not match[0].startswith(("Appendix", "APPENDIX", "附录")):
                continue
            if not match[2].endswith((".", "。")):
                destinations.setdefault("Appendix " + match[1], (n, match[2]))
        for match in _CAPTION.finditer(page):
            if re.match(r"(?:also )?(?:lists?|shows?|presents?|compares?|gives?|places?|reports?|applies|in)\b",
                        match[3], re.I):
                continue
            destinations.setdefault(_label(match[1], match[2]), (n, match[3]))
    links = defaultdict(list)
    seen = set()
    for n, page in enumerate(pages, 1):
        for match in _REF.finditer(page):
            key = ("Appendix " + match[1].upper()) if match[1] else _label(match[2], match[3])
            if key not in destinations or (n, key) in seen:
                continue
            target, title = destinations[key]
            if target == n:
                continue
            seen.add((n, key))
            excerpt = _plain(page[max(0, match.start() - 38):match.end() + 42])
            link = f"p{n} …{excerpt}… → {key} (p{target}) {_plain(title)[:65]}"
            links[n].append((target, link))
            links[target].append((n, link))
    return links


def reading_contexts(pages: list[str], abstract: str, bodies: list[str], ranges: list[tuple[int, int]],
                     limit: int, tokens: int | None, *, topics: list[str] | None = None) -> list[str]:
    if len(bodies) <= 1:
        return [""] * len(bodies)
    links = _links(pages)
    front = _plain(abstract) or _plain(pages[0] if pages else bodies[0])
    definitions = []
    for n, page in enumerate(pages, 1):
        for sentence in re.split(r"(?<=[.!?。！？])\s+", _plain(page)):
            if _DEFINITION.search(sentence) and len(sentence) <= 360:
                definitions.append(f"p{n} {sentence}")
    contexts = []
    for i, (body, (start, end)) in enumerate(zip(bodies, ranges)):
        room = min(4800, limit // 7, limit - len(body))
        if tokens:
            room = min(room, (tokens - estimate_tokens(body) - 2) // 2)
        if room < 250:
            contexts.append("")
            continue
        parts = ["跨片导读（仅辅助理解，不作引用依据，不重复抽取其他片的事实或表格）。",
                 "摘要或开篇节选　" + front[:min(1400, room // 3)]]
        if topics and topics[i] and room >= 1300:
            outline = " · ".join(f"{j} {title}" for j, title in enumerate(topics, 1))
            parts.append("分片目录　" + _plain(outline)[:min(650, room // 6)])
        width = min(370, room // 10)
        if i:
            parts.append("上一片末尾　…" + _plain(bodies[i - 1])[-width:])
        if i + 1 < len(bodies):
            parts.append("下一片开头　" + _plain(bodies[i + 1])[:width] + "…")
        glossary = " ".join(definitions)[:min(850, room // 5)]
        if glossary:
            parts.append("问题、术语与符号原文节选　" + glossary)
        related = [line for n in range(start, end + 1) for target, line in links[n]
                   if not start <= target <= end]
        seen = set()
        for line in sorted(related, key=lambda x: "→ Appendix" not in x):
            target = line.rsplit("→ ", 1)[-1]
            if target not in seen and len("\n".join(parts)) + len(line) + 40 <= room:
                parts.append(line)
                seen.add(target)
        parts.append("以下为本片原文，只有本片标出的证据 ID 可引用。")
        context = "\n".join(parts) + "\n\n"
        contexts.append(context if len(context) <= room else "")
    return contexts
