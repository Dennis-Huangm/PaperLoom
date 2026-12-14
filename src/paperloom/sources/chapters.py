"""Choose topic boundaries on the original text, before inserting evidence IDs."""
from __future__ import annotations

from dataclasses import dataclass
import re


@dataclass(frozen=True)
class Chapter:
    start: int
    title: str
    depth: int
    appendix: bool


_NUMBER = re.compile(r"([1-9]\d?|[A-Z])((?:\.\d+){0,3})[.)]?\s+([A-Z一-鿿].{1,94})$")
_PLAIN = re.compile(
    r"introduction|background|related work|methods?|methodology|experiments?|evaluation|"
    r"results|analysis|discussion|conclusions?|limitations|ablation study|"
    r"引言|背景|相关工作|方法|实验|实验结果|讨论|结论|局限性|消融实验", re.I)
_APP = re.compile(r"(?i:appendix|appendices|supplementary material|附录)(?:\s*([A-Z])\b"
                  r"(?:(?:\s*[:：–-]\s*|\s+)[A-Z一-鿿][^.。]{1,86})?)?")
_REF = re.compile(r"(?:\d+\.?\s*)?(?:references|bibliography|参考文献)", re.I)


def headings(text: str, *, markdown: bool = False) -> list[Chapter]:
    """Require ordered labels to reject numbers and axis labels in PDF figures."""
    lines = text.splitlines(keepends=True)
    result = []
    offset = main = letter = 0
    appendix = bibliography = split_numbers = False
    skip = -1
    intro = re.search(r"(?im)^[ \t#]*1\.?\s+(?:introduction|引言)\s*$", text)
    for i, raw in enumerate(lines):
        start = offset
        offset += len(raw)
        line = raw.strip()
        if i == skip or not line or len(line) > 110 or line.startswith("|"):
            continue
        if intro and start < intro.start():
            continue
        mark = re.match(r"^(#{1,5})\s+", line) if markdown else None
        title = line[mark.end():] if mark else line
        split = re.fullmatch(r"(?:\d{1,2}|[A-Z])(?:\.\d+)*\.?", title) and i + 1 < len(lines)
        if split:
            title += " " + lines[i + 1].strip()
        if len(title) > 100 or title.endswith((".", "。", ",", "，", ";")):
            continue
        depth = 1
        if _REF.fullmatch(title):
            bibliography = True
            continue
        if app := _APP.fullmatch(title):
            appendix, bibliography = True, False
            if app[1]:
                letter = ord(app[1]) - 64
        elif match := _NUMBER.fullmatch(title):
            label, suffix, name = match.groups()
            depth += suffix.count(".")
            if label.isalpha():
                if not (appendix or bibliography or mark or (split and main >= 2)):
                    continue
                if re.search(r"\b[A-Z]\.\s+[A-Z]", name) or (not appendix and not split and
                        re.match(r"A (?:Study|Survey|Review|Novel|New|Unified)\b", title)):
                    continue
                if ord(label) - 64 != letter + (not suffix):
                    continue
                letter, appendix, bibliography = ord(label) - 64, True, False
            elif bibliography or appendix:
                continue
            elif suffix:
                if int(label) != main:
                    continue
            else:
                if split_numbers and not (split or mark or _PLAIN.fullmatch(name)):
                    continue
                if not (split or mark) and (re.search(r"\b(?:University|Institute|Department|School of)\b", name)
                        or re.search(r"\b(?:we|they|this|the) (?:introduce|propose|show|system|engine)\b", name)
                        or re.search(r"[,;]\s+[a-z]", name)):
                    continue
                if int(label) != main + 1 and not (_PLAIN.fullmatch(name) and int(label) > main):
                    continue
                if i and not mark and re.fullmatch(r"[\d. %+-]+", lines[i - 1].strip()):
                    continue
                main = int(label)
                split_numbers |= bool(split)
        elif bibliography:
            continue
        elif mark:
            if re.match(r"(?i)^(?:fig(?:ure)?\.?|table|图|表)\s*\d", title):
                continue
            depth = max(1, len(mark[1]) - 1)
        elif main or appendix or not _PLAIN.fullmatch(title) or (result and result[-1].title.endswith(title)):
            continue
        if split:
            skip = i + 1
        result.append(Chapter(start, title, depth, appendix))
    return result


def subject(title: str) -> str:
    for role, pattern in (
        ("消融", r"ablation|sensitivity|消融|敏感性"),
        ("讨论", r"discussion|limitations?|conclusion|future work|讨论|局限|结论"),
        ("背景", r"introduction|related work|background|motivation|引言|相关工作|背景|动机"),
        ("分析", r"analysis|reliability|intervals?|noisy|agreement|statistics|分析|统计|置信"),
        ("实验", r"experiment|results?|evaluation|benchmark|performance|实验|评估|结果|性能"),
    ):
        if re.search(pattern, title, re.I):
            return role
    return "方法"


def chapter_plan(text: str, *, markdown: bool = False) -> list[tuple[int, str]]:
    """Return ordered starts and labels. Empty means use the capacity planner."""
    if len(text) <= 30_000:
        return []
    outline = headings(text, markdown=markdown)
    roots = [h for h in outline if h.depth == 1]
    if not roots:
        return []
    # Front matter belongs with the opening section, including the abstract.
    starts = [0] + [h.start for h in roots[1:]] + [len(text)]
    groups: list[tuple[int, str]] = []
    for index, chapter in enumerate(roots):
        start, end = starts[index:index + 2]
        prev = roots[index - 1]
        same = subject(chapter.title) == subject(prev.title)
        short = min(end - start, start - starts[index - 1]) < 5000
        if (groups and chapter.appendix == prev.appendix and end - groups[-1][0] <= 30_000
                and (same or end - start < 1000 or start - starts[index - 1] < 1000)
                and (short or (chapter.appendix and end - groups[-1][0] < 15_000))):
            pos, title = groups.pop()
            groups.append((pos, title + " / " + chapter.title))
        else:
            groups.append((start, ("附录 " if chapter.appendix else "") + chapter.title))
        # Prefer a child heading near the target, using depth to break ties.
        cursor = groups[-1][0]
        while end - cursor > 40_000:
            candidates = [h for h in outline if h.depth > 1 and cursor + 5000 <= h.start <= cursor + 40_000]
            if not candidates:
                break
            cut = min(candidates, key=lambda h: (abs(h.start - cursor - 24_000), h.depth))
            prefix = "附录 " if chapter.appendix else ""
            groups.append((cut.start, prefix + chapter.title + " / " + cut.title))
            cursor = cut.start
    return groups
