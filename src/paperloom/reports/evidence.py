"""Source-citation prompt guidance, PDF table inventory, and citation entry point."""
from __future__ import annotations

import re

from ..papers.models import ParsedPaper
from ..sources.source_spans import TABLE_CAPTION, source_table_inventory


EVIDENCE_GUIDANCE = """出处引用是附加阅读信息。在重要陈述旁尽量保留提供的原文片段 ID；
没有 ID 时可以使用 [[证据:逐字复制的连续原文摘录]]，不要拼接或猜测原文。
没有合适出处时正常写作并省略引用，不添加“待核对”“引用冲突”“缺少可定位原文依据”等处理提示。
不自行编造引用编号或 PDF 页码；程序会为可定位的出处生成链接。"""


TOKEN = re.compile(r"\[\[证据:(.*?)\]\]|\[\[证据ID:((?:(?!\[\[)[^\n])*?)\]\]", re.S)


def attach_evidence(report: str, parsed: ParsedPaper | None, *, pdf_available: bool,
                    full_report: bool) -> tuple[str, dict]:
    """Compatibility entry point for optional source links; no content audit."""
    from .report_citations import attach_citations
    return attach_citations(report, parsed, pdf_available=pdf_available, full_report=full_report)
