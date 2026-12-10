"""Select source passages from the sections of a stored deep report."""
from collections.abc import Iterator

from markdown_it import MarkdownIt


_EVIDENCE_SECTIONS = {"研究问题与背景", "核心方法", "主要贡献", "实验设置", "关键结果", "局限性", "可复现性"}
_WEEKLY_PRIORITY = {"实验设置", "关键结果", "局限性"}
_DOSSIER_SECTIONS = {
    "研究问题与核心动机": "研究问题与背景",
    "核心方法、算法步骤与附录发现": "核心方法",
    "实验设置与原始表格": "实验设置",
    "关键结果与审稿疑点信号": "关键结果",
    "作者明确陈述的局限性与可复现性": "局限性",
}


def _sections(text: str) -> Iterator[tuple[str, str]]:
    lines = text.split("\n")
    tokens = MarkdownIt("commonmark").disable("inline").parse(text)
    headings = [(token.map[0], tokens[i + 1].content.strip())
                for i, token in enumerate(tokens)
                if token.type == "heading_open" and token.tag == "h2" and token.level == 0 and token.map]
    for i, (start, title) in enumerate(headings):
        end = headings[i + 1][0] if i + 1 < len(headings) else len(lines)
        yield title, "\n".join(lines[start:end]).strip()


def report_excerpt(text: str) -> str:
    """Keep each comparison section within its own budget."""
    sections = [block[:1300] + ("\n[本节摘录已截断]" if len(block) > 1300 else "")
                for title, block in _sections(text) if title in _EVIDENCE_SECTIONS]
    return "\n\n".join(sections) if sections else text[:9000]


def weekly_excerpt(text: str, budget: int) -> str:
    """Share one paper's budget across evidence sections, retaining source order."""
    if len(text) <= budget:
        return text
    sections = [(_DOSSIER_SECTIONS.get(title, title), block) for title, block in _sections(text)
                if title in _EVIDENCE_SECTIONS or title in _DOSSIER_SECTIONS]
    if not sections or budget < 3 * len(sections):
        return text[:budget]
    # Published method sections start with the optional figure gallery. Give
    # the authored explanation its share whenever there is prose after it.
    for i, (title, block) in enumerate(sections):
        if title == "核心方法":
            prefix, marker, gallery = block.partition("<!-- method-figures -->")
            _, end, prose = gallery.partition("<!-- /method-figures -->")
            if marker and end and prose.strip():
                sections[i] = title, prefix.rstrip() + "\n\n" + prose.lstrip()
    # Results, conditions and limitations get double shares. Fill short sections
    # first so their unused space remains available to the longer sections.
    remaining = budget - 2 * (len(sections) - 1)
    weights = [2 if title in _WEEKLY_PRIORITY else 1 for title, _ in sections]
    shares = sum(weights)
    selected = [""] * len(sections)
    for i in sorted(range(len(sections)), key=lambda i: len(sections[i][1]) / weights[i]):
        block = sections[i][1]
        take = min(len(block), remaining * weights[i] // shares)
        selected[i] = block[:take]
        remaining -= take
        shares -= weights[i]
    return "\n\n".join(selected)
