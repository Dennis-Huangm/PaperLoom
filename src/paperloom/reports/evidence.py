"""Source-citation prompt guidance, PDF table inventory, and citation entry point."""
from __future__ import annotations

import re

from ..papers.models import ParsedPaper


EVIDENCE_GUIDANCE = """出处引用是附加阅读信息。在重要陈述旁尽量保留提供的原文片段 ID；
没有 ID 时可以使用 [[证据:逐字复制的连续原文摘录]]，不要拼接或猜测原文。
没有合适出处时正常写作并省略引用，不添加“待核对”“引用冲突”“缺少可定位原文依据”等处理提示。
不自行编造引用编号或 PDF 页码；程序会为可定位的出处生成链接。"""


TOKEN = re.compile(r"\[\[证据:(.*?)\]\]|\[\[证据ID:((?:(?!\[\[)[^\n])*?)\]\]", re.S)
TABLE_CAPTION = re.compile(r"(?:\b(?=Table\s+\d+\s*[:：])|^[ \t]*)Table\s+(\d+)\s*[:：.]\s*([^\r\n]*)", re.I | re.M)


def source_table_inventory(parsed: ParsedPaper | None) -> list[dict]:
    """List PDF table captions with physical pages, independent of model notes."""
    found = {}
    for page, content in enumerate(parsed.page_texts if parsed else [], 1):
        for match in TABLE_CAPTION.finditer(content):
            number = int(match[1])
            found.setdefault(number, {"number": number, "page": page,
                                      "title": " ".join(match[2].split())[:160],
                                      "kind": ('visual' if re.search(r'qualitative\s+(?:examples|results)|定性(?:示例|样例)', match[2], re.I)
                                               else 'matrix')})
    return [found[number] for number in sorted(found)]


def attach_evidence(report: str, parsed: ParsedPaper | None, *, pdf_available: bool,
                    full_report: bool) -> tuple[str, dict]:
    """Compatibility entry point for optional source links; no content audit."""
    from .report_citations import attach_citations
    return attach_citations(report, parsed, pdf_available=pdf_available, full_report=full_report)
