from bs4 import BeautifulSoup

from paperloom.reports.render import _readable_draft
from paperloom.reports.report_presentation import compact_report
from paperloom.reports.tables.placement import destination


def test_report_view_compacts_only_unknown_source_cells_without_touching_scores():
    report = ('#### Table 12\n| Models | Winrate (%) | 原文依据 |\n|---|---|---|\n'
              '| A | 50.55 | 当前材料缺少可定位原文依据 |\n| B | 45.45 | [1](paper.pdf#page=16) |')
    output = compact_report(report)
    assert '| A | 50.55 |  |' in output
    assert '45.45' in output and 'paper.pdf#page=16' in output


def test_readable_draft_never_renders_internal_markers_or_orphan_details_as_code_blocks():
    draft = (
        '## 核心方法\n\n'
        '<!-- method-figures -->\n\n'
        '### 方法图解析\n\n'
        '[查看论文原文](paper.pdf)\n\n'
        '<!-- /method-figures -->\n\n'
        '<details class="report-table-details">\n<summary>Table 1</summary>\n\n'
        '| A | B |\n|---|---|\n| 1 | 2 |\n\n'
        '</details>\n'
    )
    body, _ = _readable_draft(draft)
    tree = BeautifulSoup(body, 'html.parser')
    assert tree.select('pre.report-layout-fallback') == []
    assert 'method-figures' not in body
    assert '&lt;/details&gt;' not in body


def test_destination_never_splices_table_inside_existing_managed_table_block():
    report = (
        '## 关键结果\n\n'
        '#### 任务说明\n\n'
        '讨论 Table 7 的结果。\n\n'
        '<!-- paperloom-table:table-4:start -->\n'
        '<a id="paper-table-4"></a>\n\n'
        '#### Table 4: 任务定义\n\n'
        '| Task | N |\n|---|---|\n| A | 10 |\n\n'
        '<!-- paperloom-table:table-4:end -->\n'
    )
    _, pos, _ = destination(report, 7, '图像裁剪结果')
    start = report.index('<!-- paperloom-table:table-4:start -->')
    end = report.index('<!-- paperloom-table:table-4:end -->')
    assert not (start < pos < end)
    assert pos == start
