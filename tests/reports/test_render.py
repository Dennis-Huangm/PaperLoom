from pathlib import Path
import pytest
from bs4 import BeautifulSoup

from paperloom.reports.render import markdown_with_math, render_report


@pytest.mark.parametrize('container', ['<pre>', '<script>', '```markdown'])
def test_managed_table_cannot_disappear_inside_a_text_container(tmp_path, container):
    from paperloom.reports.tables import ReportTables
    from paperloom.reports.markdown_rendering import ReportRenderError
    catalogue = ReportTables.from_notes(['### Table 1: Scores\n| Model | Score |\n|---|---|\n| A | 91.2 |'], [{'number':1}])
    # The isolated block is valid, but its surrounding prose is not.
    block = catalogue.render('[[表格:table-1]]')
    destination = tmp_path/'report.html'
    destination.write_text('previous good report',encoding='utf-8')
    render_report('## Results\n\n'+container+'\n'+block,destination,'Paper')
    tree = BeautifulSoup(destination.read_text(encoding='utf-8'), 'html.parser')
    assert [cell.get_text() for cell in tree.select('article td')] == ['A', '91.2']
    assert not tree.select_one('article').find('script')


def test_adjacent_currency_cells_are_not_a_math_expression():
    source = ('| Statistic | Icon | Illustration | Overall |\n|---|---|---|---|\n'
              '| Total Cost | $1,135.77 | $877.35 | $2,013.12 |\n'
              '| Cost / Prompt | $0.0582 | $0.0783 | $0.0655 |')
    tree = BeautifulSoup(markdown_with_math(source)[0], 'html.parser')
    assert [[c.get_text() for c in row.select('td')] for row in tree.select('tbody tr')] == [
        ['Total Cost', '$1,135.77', '$877.35', '$2,013.12'],
        ['Cost / Prompt', '$0.0582', '$0.0783', '$0.0655']]
    assert not tree.select('.math-inline')


def test_currency_in_prose_stays_literal_and_numeric_math_still_renders():
    tree = BeautifulSoup(markdown_with_math('Costs $5 and $10. Formula: $1+2$; norm: $|x|$.')[0], 'html.parser')
    assert 'Costs $5 and $10.' in tree.get_text()
    assert [m.get_text() for m in tree.select('.math-inline')] == ['1+2', '|x|']


def test_report_math_handles_overescaped_delimiters_in_figure_and_prose():
    from paperloom.reports.render import report_document
    source = r'''- **一句话看懂**：参数（\\(q\\)、\\(\varepsilon\\)、\\(\beta\\)）和 \\(\text{FER}_0\\)。

正文 \(J(\theta) = \mathbb{E}[u]\\)，\\(x\)，\(y\)，\(s =\(s = 0, \dots, 4\\)。
'''
    tree = BeautifulSoup(report_document(source, 'Fixture'), 'html.parser')
    assert [m.get_text() for m in tree.select('article .math-inline')] == [
        'q', r'\varepsilon', r'\beta', r'\text{FER}_0', r'J(\theta) = \mathbb{E}[u]', 'x', 'y', r's = 0, \dots, 4']


def test_overescaped_math_keeps_table_pipes_and_literal_code():
    source = r'''| 统计量 | 原文 |
| --- | --- |
| \\(P(a|b)\\) | `\\(q\\)` |

    \\[example\\]
'''
    tree = BeautifulSoup(markdown_with_math(source)[0], 'html.parser')
    assert tree.select_one('td .math-inline').get_text() == 'P(a|b)'
    assert [c.get_text().strip() for c in tree.select('code')] == [r'\\(q\\)', r'\\[example\\]']


def test_missing_opening_delimiter_only_repaired_for_clear_tex_tuple_in_prose():
    source = r'取 (q, \varepsilon, \beta)\\) 或 (a, b)\\)，普通 (q, \beta)，示例 `(q, \beta)\\)`。'
    tree = BeautifulSoup(markdown_with_math(source)[0], 'html.parser')
    assert [m.get_text() for m in tree.select('.math-inline')] == [r'(q, \varepsilon, \beta)']
    assert r'或 (a, b)\)，普通 (q, \beta)' in tree.get_text()
    assert tree.code.get_text() == r'(q, \beta)\\)'


@pytest.mark.parametrize('opening,closing', [(r'\[', r'\\]'), (r'\\[', r'\\]'), (r'\\[', r'\]')])
def test_overescaped_display_math_preserves_line_breaks_and_citations(opening, closing):
    tex = r'\begin{aligned}a &= b \\[2pt] c &= d\end{aligned}'
    source = f'{opening}\n{tex}{closing} [7](paper.pdf#page=3)'
    tree = BeautifulSoup(markdown_with_math(source)[0], 'html.parser')
    assert tree.select_one('.math-block').get_text() == tex
    assert tree.select_one('.math-citations a')['href'] == 'paper.pdf#page=3'


@pytest.mark.parametrize('prefix,indent', [('说明文字：', ''), ('### 结果', ''),
                                           ('- **胜率**：', '  '), ('1. **胜率**：', '   '),
                                           ('- **胜率**：', '    ')])
def test_tables_interrupt_prose_and_render_inside_list_items(prefix, indent):
    source = (prefix + '\n' + indent + '| 模型 | 得分 | 依据 |\n'
              + indent + '| :--- | ---: | :---: |\n'
              + indent + '| GPT-4o | 82.72 | [原文](paper.pdf#page=10) |\n'
              + indent + '| DeepSeek-R1 | 74.19 | 待核对 |\n'
              + '\n后续说明。')
    tree = BeautifulSoup(markdown_with_math(source)[0], 'html.parser')
    table = tree.find('table')
    assert table is not None
    assert [[c.get_text() for c in row.select('td')] for row in table.select('tbody tr')] == [
        ['GPT-4o', '82.72', '原文'], ['DeepSeek-R1', '74.19', '待核对']]
    assert table.select_one('a')['href'] == 'paper.pdf#page=10'
    assert table.select('th')[1].get('align') == 'right'
    assert '后续说明' not in table.get_text()
    if indent:
        assert table.find_parent('li') is not None


def test_table_boundaries_preserve_code_examples_and_non_table_pipes():
    source = '''```markdown
说明：
| A | B |
| --- | --- |
| 1 | 2 |
```

    | A | B |
    | --- | --- |
    | 1 | 2 |

ordinary | prose
still | prose
'''
    tree = BeautifulSoup(markdown_with_math(source)[0], 'html.parser')
    assert not tree.find('table')
    assert len(tree.select('pre code')) == 2
    assert '| A | B |' in tree.select_one('pre code').get_text()


def test_table_like_content_in_nested_code_is_not_promoted():
    for source in ['- Example:\n\n        | A | B |\n        | --- | --- |\n        | 1 | 2 |',
                   '- Example:\n  ```markdown\n  | A | B |\n  | --- | --- |\n  | 1 | 2 |\n  ```']:
        assert '<table>' not in markdown_with_math(source)[0]


def test_table_in_list_after_prose_without_any_blank_line():
    source = '''生成任务结果如下：
- **文本到图形**：结论。
- **胜率表**：
  | 模型 | 胜率 |
  | --- | --- |
  | A | 61.54 |
  | B | 50.55 |
'''
    tree = BeautifulSoup(markdown_with_math(source)[0], 'html.parser')
    assert tree.table and tree.table.find_parent('li')
    assert len(tree.select('ul > li')) == 2
    assert len(tree.select('tbody tr')) == 2


def test_table_keeps_math_code_pipes_escaped_pipes_and_following_text():
    source = r'''结果：
| 表达式 | 名称 | 值 |
| --- | --- | --- |
| \(a \mid b\) | `a|b` 与 A\|B | **82.72** |
后续普通文字。
'''
    tree = BeautifulSoup(markdown_with_math(source)[0], 'html.parser')
    cells = tree.select('table tbody td')
    assert len(cells) == 3
    assert cells[0].select_one('.math-inline')
    assert cells[1].code.get_text() == 'a|b' and 'A|B' in cells[1].get_text()
    assert cells[2].strong.get_text() == '82.72'
    assert '后续普通文字' not in tree.table.get_text()


def test_file_report_math_assets_resolve_to_existing_local_files(tmp_path):
    from urllib.parse import urljoin, urlsplit
    from urllib.request import url2pathname
    from html.parser import HTMLParser
    class Assets(HTMLParser):
        def __init__(self):
            super().__init__()
            self.paths = []
        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == 'script' and attrs.get('src'):
                self.paths.append(attrs['src'])
            if tag == 'link' and attrs.get('href'):
                self.paths.append(attrs['href'])
    target = tmp_path / 'report.html'
    render_report(r'# Test' + '\n\n' + r'像素为 \(512 \times 512\)。', target, 'Test')
    document = target.read_text(encoding='utf-8')
    assert 'class="math-inline"' in document and r'512 \times 512' in document
    parser = Assets()
    parser.feed(document)
    assert any('katex.min.js' in p for p in parser.paths)
    for reference in parser.paths:
        resolved = urlsplit(urljoin(target.as_uri(), reference))
        assert resolved.scheme == 'file'
        path = Path(url2pathname(resolved.path))
        assert path.is_file(), f'Local report asset is missing: {path}'


def test_report_presentation_omits_verbose_comparison_audit_section():
    from paperloom.reports.render import report_document
    text = '# Compare\n\n## 比较矩阵\nKeep matrix\n\n## 条目依据与待核对原因\nVerbose detail\n### P1\nQuote\n\n## 固定证据摘录\nKeep sources'
    document = report_document(text, 'Compare')
    assert '条目依据与待核对原因' not in document and 'Verbose detail' not in document
    assert 'Keep matrix' in document and 'Keep sources' not in document
    assert 'src="/static/vendor/katex/katex.min.js"' in document
    assert 'src="/static/report.js?v=' in document


def test_legacy_comparison_links_survive_without_repeated_source_text():
    from paperloom.reports.render import report_document
    text = '''# Compare

## 比较矩阵
[P1:Q1](#p1-q1) [P1:R](#p1-r) [P1:A](#p1-a)

## 固定证据摘录
<h3 id="p1-q1">P1:Q1</h3>

[PDF 第 2 页](../../day/paper.pdf#page=2)

> Repeated quote

<h3 id="p1-r">P1:R</h3>

[打开所用阅读报告](../../day/report.html)

> 原陈述：\\#\\#\\# 1. **long repeated claim**

<h3 id="p1-a">P1:A</h3>

> Repeated abstract
'''
    document = report_document(text, 'Compare')
    assert '固定证据摘录' not in document and '原陈述' not in document
    assert 'Repeated quote' not in document and 'Repeated abstract' not in document
    assert 'href="../../day/paper.pdf#page=2"' in document
    assert 'href="../../day/report.html"' in document
    assert 'href="sources.json"' in document
    assert 'href="#p1-' not in document


def test_legacy_numeric_audit_keeps_warning_without_duplicating_markdown_claim():
    from paperloom.reports.render import report_document
    text = '''# Paper

> **实验数值待核对**：1 个条目缺少对应原文依据。请先查看文末“实验数值核对”，再使用这些结果。

## 关键结果
### 1. 质量排名
**评测分析**：13.9%

## 原文依据与覆盖
已定位 2 条摘录。

### 实验数值核对
本次检查 2 个数值条目，发现 1 个待核对条目；未提示不代表结论正确。

- **数值待核对 · 关键结果**：13.9%。原陈述：\\#\\#\\# 1. **评测分析**

### 原文 1
[PDF 第 2 页](paper.pdf#page=2)
> repeated quote
'''
    document = report_document(text, 'Paper')
    assert '原陈述' not in document and 'repeated quote' not in document
    assert '<strong>评测分析</strong>' in document and '质量排名</h3>' in document
    assert '实验数值待核对' not in document and 'href="evidence.json"' not in document


def test_markdown_math_preserves_display_latex() -> None:
    source = r"""## 核心方法

\[
V \xrightarrow{\psi} C \xrightarrow{\text{render}} \tilde V
\]
"""

    body, toc = markdown_with_math(source)

    assert 'class="math-block"' in body
    assert r"\xrightarrow{\psi}" in body
    assert "核心方法" in toc
    assert "<p>[" not in body


def test_render_report_includes_local_katex_and_sidebar_navigation(tmp_path: Path) -> None:
    destination = tmp_path / "report.html"

    render_report(
        "# Paper\n\n## 核心方法\n\n内容",
        destination,
        "Paper",
        arxiv_id="2407.05600",
    )

    page = destination.read_text(encoding="utf-8")
    assert "/static/vendor/katex/katex.min.js" in page
    assert "/static/vendor/katex/katex.min.css" in page
    assert BeautifulSoup(page, 'html.parser').select_one('.report-sidebar') is not None
    assert 'aria-label="报告目录"' in page
    assert "返回报告库" in page
    assert 'id="report-library-add"' in page
    assert 'data-arxiv-id="2407.05600"' in page
    script = (Path(__file__).parents[2] / "src/paperloom/static/report.js").read_text(encoding="utf-8")
    assert "/static/report.js" in page
    assert "/api/library/status" in script
    assert "/api/library/add" in script
    assert "scroll-padding-top:24px" in page
    assert "position:relative;z-index:10" in page
    assert "position:sticky;top:18px" in page
    assert "max-width:1920px" in page
    assert "grid-template-columns:270px minmax(0,1fr)" in page
    assert "window.scrollTo(0,0)" in script
def test_display_formula_with_adjacent_pdf_citation_still_renders_as_math():
    from paperloom.reports.render import markdown_with_math
    from bs4 import BeautifulSoup
    source = '### Formula\n\\[\ny = \\mathcal{F}(x) + x\n\\] [21](paper.pdf#page=3)\n\nMeaning.'
    tree = BeautifulSoup(markdown_with_math(source)[0], 'html.parser')
    assert tree.select_one('.math-block').get_text() == r'y = \mathcal{F}(x) + x'
    assert tree.select_one('a[href="paper.pdf#page=3"]').get_text() == '21'


def test_report_document_keeps_formula_after_citation_tooltip_decoration():
    from paperloom.reports.render import report_document
    source = '说明：\n' + r'\[x = y + 1\] [12](paper.pdf#page=3)'
    tree = BeautifulSoup(report_document(source, 'Paper'), 'html.parser')
    assert tree.select_one('.math-block').get_text() == 'x = y + 1'
    assert tree.select_one('a[href="paper.pdf#page=3"]')['title'] == '原文第 3 页'


def test_layout_fallback_keeps_pdf_citations_with_hover_titles_clickable():
    from paperloom.reports.render import report_document
    source = '''| A | B |
|---|---|
| 1 | 2 | [42](paper.pdf#page=9 "原文第 9 页") |'''
    tree = BeautifulSoup(report_document(source, 'Paper'), 'html.parser')
    assert tree.select_one('article .report-layout-fallback a')['href'] == 'paper.pdf#page=9'
    assert '1 | 2' in tree.select_one('article').get_text()


def test_front_matter_metadata_renders_as_compact_card_with_collapsible_full_table():
    from paperloom.reports.render import report_document
    source = """# RLDiscover

| 字段 | 内容 |
| --- | --- |
| 中文标题 | RLDiscover：自动发现强化学习算法 |
| 作者 | Haoran Li |
| arXiv ID | 2610.09218 |
| arXiv 修订版 | 1 |
| 首次公开日期 | 2026-10-06 |
| 会议或期刊 | 未核实 |
| 链接 | [https://arxiv.org/abs/2610.09218v1](<https://arxiv.org/abs/2610.09218v1>) |

## 一句话总结

让大模型自动演化强化学习算法。
"""
    tree = BeautifulSoup(report_document(source, 'RLDiscover'), 'html.parser')
    card = tree.select_one('.report-meta-card')
    assert card is not None
    assert 'RLDiscover：自动发现强化学习算法' in card.get_text()
    assert '2610.09218' in card.get_text()
    details = card.select_one('details.report-metadata-details')
    assert details is not None and not details.has_attr('open')
    table = details.select_one('table.report-metadata')
    assert table is not None and 'Haoran Li' in table.get_text()


def test_numeric_pdf_citations_render_with_lightweight_superscript_class():
    from paperloom.reports.render import report_document
    source = '## 关键结果\n\n提升 39.8% [1](paper.pdf#page=2) [2](paper.pdf#page=6)。\n\n[查看论文原文](paper.pdf#page=2)'
    tree = BeautifulSoup(report_document(source, 'Paper'), 'html.parser')
    cites = tree.select('a.report-cite')
    assert [a.get_text(strip=True) for a in cites] == ['1', '2']
    full_link = tree.find('a', string='查看论文原文')
    assert full_link is not None and 'report-cite' not in (full_link.get('class') or [])


def test_mermaid_fenced_blocks_wrap_safely_and_resolve_local_vendor_assets(tmp_path: Path):
    from urllib.parse import urljoin, urlsplit
    from urllib.request import url2pathname

    plain_target = tmp_path / 'plain.html'
    render_report('# Plain\n\n## 核心方法\n普通段落。', plain_target, 'Plain')
    assert 'mermaid.min.js' not in plain_target.read_text(encoding='utf-8')

    diagram_md = """# Paper

## 核心方法

流程示意：

```mermaid
flowchart LR
  A["Phase 1（单组件）"] --> B["Phase 2（联合演化）"]
```
"""
    target = tmp_path / 'diagram.html'
    render_report(diagram_md, target, 'Paper')
    document = target.read_text(encoding='utf-8')
    tree = BeautifulSoup(document, 'html.parser')
    container = tree.select_one('.report-mermaid')
    assert container is not None
    code = container.select_one('pre code.language-mermaid')
    assert code is not None and 'flowchart LR' in code.get_text()
    scripts = [tag['src'] for tag in tree.select('script[src]')]
    assert any('vendor/mermaid/mermaid.min.js' in src for src in scripts)
    assert any('mermaid-init.js' in src for src in scripts)
    for src in scripts:
        resolved = urlsplit(urljoin(target.as_uri(), src))
        assert Path(url2pathname(resolved.path)).is_file(), f'Missing local script: {src}'


def test_mermaid_init_script_re_renders_flowcharts_and_falls_back_on_disallowed_diagrams():
    import shutil
    import subprocess

    node = shutil.which('node')
    if not node:
        pytest.skip('node runtime unavailable')
    script = r"""
const fs = require('fs');
const vm = require('vm');
let initCount = 0, renderCount = 0;
function makeContainer(src) {
  const pre = {hidden: false};
  const code = {textContent: src};
  const cls = new Set(['report-mermaid']);
  return {
    dataset: {},
    isConnected: true,
    children: [],
    classList: {add: c => cls.add(c), has: c => cls.has(c)},
    querySelector: sel => sel.includes('code') ? code : pre,
    appendChild(el) { this.children.push(el); },
    pre,
  };
}
const c1 = makeContainer('flowchart LR\n  A --> B');
const c2 = makeContainer('flowchart TD\n  X --> Y');
const c3 = makeContainer('sequenceDiagram\n  A->>B: hi');
const ctx = {
  window: {
    mermaid: {
      initialize() { initCount++; },
      async render(id, src) { renderCount++; return {svg: `<svg id="${id}">${src}</svg>`}; },
    },
  },
  document: {
    readyState: 'complete',
    createElement: tag => ({tag, className: '', innerHTML: ''}),
    querySelectorAll: sel => sel === '.report-mermaid' ? [c1] : [],
  },
};
vm.runInNewContext(fs.readFileSync('src/paperloom/static/mermaid-init.js', 'utf8'), ctx);
setTimeout(() => {
  ctx.window.PaperLoomMermaid.render({querySelectorAll: () => [c2, c3]});
  setTimeout(() => {
    if (initCount !== 1) throw new Error(`expected 1 init, got ${initCount}`);
    if (renderCount !== 2) throw new Error(`expected 2 renders, got ${renderCount}`);
    if (c1.dataset.mermaidState !== 'rendered' || c2.dataset.mermaidState !== 'rendered') {
      throw new Error('expected rendered state for flowcharts');
    }
    if (c3.dataset.mermaidState !== 'fallback' || !c3.classList.has('report-mermaid-fallback')) {
      throw new Error('expected fallback for non-flowchart diagram');
    }
  }, 20);
}, 20);
"""
    result = subprocess.run([node, '-e', script], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


