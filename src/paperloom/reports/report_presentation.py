"""Clean generator diagnostics and compact historical appendices for HTML views.

Source Markdown and JSON remain intact; compact_report changes only their HTML view.
"""
from __future__ import annotations

import re

from .report_citations import unwrap_citation_code


def clean_report_diagnostics(text: str) -> str:
    """Remove known generator diagnostics without rewriting scientific content."""
    # Protect fenced examples. Only exact generated phrases/headings are edited.
    parts = re.split(r'(?ms)(^ {0,3}`{3,}[^\n]*\n.*?^ {0,3}`{3,}[^\n]*(?:\n|$)|^ {0,3}~{3,}[^\n]*\n.*?^ {0,3}~{3,}[^\n]*(?:\n|$))', text)
    for index in range(0, len(parts), 2):
        part = parts[index]
        part = re.sub(r'(?ms)^## (?:引用与核对|原文依据与覆盖|实验数值核对)\s*\n.*?(?=^## |\Z)', '', part)
        part = re.sub(r'(?m)^> \*\*(?:实验数值待核对|数值引用存在冲突)\*\*[^\n]*(?:\n|$)', '', part)
        part = part.replace('**[待核对]** ', '').replace('（引用冲突）', '').replace('（待核对）', '')
        part = re.sub(r'（(?:原文摘录未能唯一定位，请核对|(?:片段引用不可用|分片摘录未能唯一定位)，缺少可定位原文依据|当前材料缺少可定位原文依据|模型提供的页码未核对)）', '', part)
        part = part.replace('当前材料缺少可定位原文依据', '')
        part = re.sub(r'(?m)^定量陈述暂不展示。\s*$', '', part)
        part = part.replace('## 待核对内容恢复', '## 补充实验数据')
        part = part.replace('以下内容曾因引用核对失败被隐藏，现保留供核查；由于旧占位符无法唯一定位，未自动插回正文。', '')
        part = part.replace('## 原文表格索引', '## 补充原文表格')
        part = part.replace('下列原文表格尚未确认完整复刻；未按表号匹配的表也可能以其他标题出现。链接仅指向原文位置，数值未逐项核验。', '')
        part = part.replace('：正文未按表号匹配；', '：').replace('：部分摘录；', '：')
        part = part.replace('请先查看文末“实验数值核对”，再使用这些结果。', '')
        part = part.replace('使用前请[核对原文与数值](evidence.json)。', '')
        parts[index] = part
    return ''.join(parts)


def compact_report(markdown_text: str) -> str:
    markdown_text = clean_report_diagnostics(markdown_text)
    # Only recognize real level-two headings, not examples inside code fences.
    headings = []
    offset = 0
    fence = None
    for line in markdown_text.splitlines(keepends=True):
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if fence:
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence):
                fence = None
        elif marker:
            fence = marker[1]
        elif match := re.match(r"^##[ \t]+([^\r\n]+)", line):
            headings.append((offset, match[1].strip()))
        offset += len(line)
    links = {}
    parts = []
    cursor = 0
    for i, (start, title) in enumerate(headings):
        end = headings[i + 1][0] if i + 1 < len(headings) else len(markdown_text)
        section = markdown_text[start:end]
        replacement = None
        if title == "条目依据与待核对原因":
            replacement = ""
        elif title == "固定证据摘录":
            entries = list(re.finditer(r'<h3 id="(p\d+-[a-z0-9]+)">[^<]+</h3>', section))
            for j, entry in enumerate(entries):
                stop = entries[j + 1].start() if j + 1 < len(entries) else len(section)
                block = section[entry.end():stop]
                # Source links emitted by the comparison writer are on their
                # own lines; links inside quoted model prose are not trusted.
                link = re.search(r"(?m)^\[(?:PDF 第 \d+ 页|打开所用阅读报告)\]\(([^\s)]+)\)", block)
                links[entry[1]] = link[1] if link else "sources.json"
            replacement = "[查看固定来源快照](sources.json) · [查看条目核对详情](matrix.json)\n\n"
        if replacement is not None:
            parts.extend((markdown_text[cursor:start], replacement))
            cursor = end
    parts.append(markdown_text[cursor:])
    # Older saved reports can still contain backticks around bound links.
    result = unwrap_citation_code("".join(parts), resolved=True)
    for anchor, target in links.items():
        result = result.replace(f"](#{anchor})", f"]({target})")
    # Keep references compact; page information belongs in the hover title.
    return re.sub(r'\[(?:原文第 \d+ 页 · 引用 )?(\d+)\]\(paper\.pdf#page=(\d+)\)',
                  lambda m: f'[{m[1]}](paper.pdf#page={m[2]} "原文第 {m[2]} 页")', result)
