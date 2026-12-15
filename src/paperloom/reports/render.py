from __future__ import annotations

import html
import hashlib
import logging
import os
import re
from paperloom.resources import PACKAGE_ROOT
from pathlib import Path
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

import nh3
from bs4 import BeautifulSoup

from ..papers.models import Paper, ReportArtifact, VerifiedMetadata
from .tables import MANAGED_TABLE_BLOCK
from .report_presentation import compact_report
from .markdown_rendering import ReportRenderError, render_markdown
from ..utils import atomic_write_text
from ..runtime.jobs.task_runtime import task_warning
from .summary_cleaning import clean_summary_text

logger = logging.getLogger(__name__)


STYLE = """
body{font-family:"Segoe UI","PingFang SC","Noto Sans SC","Microsoft YaHei",system-ui,sans-serif;max-width:1040px;margin:0 auto;padding:28px 24px 48px;color:#1e2328;background:#f6f4ef;line-height:1.65}
main,article{background:#fff;border:1px solid #ddd7cc;border-radius:10px;padding:24px 28px;margin-bottom:16px}
a{color:#b8560a;text-decoration:none} a:hover{color:#9a4506;text-decoration:underline}
h1{font-family:Georgia,"Songti SC","Noto Serif SC",serif;line-height:1.3;margin:0 0 12px} h2{line-height:1.35}
.paper{display:grid;grid-template-columns:1fr auto;gap:18px;align-items:start}
.score{background:#fdf2e7;color:#b8560a;border:1px solid #ebc7a4;border-radius:999px;padding:5px 11px;font-weight:700;font-variant-numeric:tabular-nums}
.meta{color:#66707a;font-size:.875rem}
img{max-width:100%;height:auto;border-radius:6px} table{border-collapse:collapse;width:100%}
td,th{border:1px solid #ddd7cc;padding:9px 11px;text-align:left} th{background:#faf8f4}
code{background:#f3f0e9;padding:2px 5px;border-radius:4px;font-family:Consolas,monospace}
blockquote{border-left:3px solid #b8560a;background:#faf8f4;margin-left:0;padding:10px 16px;color:#485058}
"""

REPORT_STYLE = """
:root{--bg:#f6f4ef;--surface:#fff;--surface-subtle:#faf8f4;--ink:#1e2328;--muted:#66707a;--line:#ddd7cc;--accent:#b8560a;--accent-hover:#9a4506;--accent-soft:#fdf2e7;--accent-border:#ebc7a4;--green:#266d47}
*{box-sizing:border-box;min-width:0}html{scroll-behavior:smooth;scroll-padding-top:24px}body{margin:0;background:var(--bg);color:var(--ink);font-family:"Segoe UI","PingFang SC","Noto Sans SC","Microsoft YaHei",system-ui,sans-serif;font-size:1rem;line-height:1.75}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}.report-topbar{height:58px;background:var(--surface);border-bottom:1px solid var(--line);display:flex;align-items:center;justify-content:space-between;padding:0 22px;position:relative;z-index:10}
.report-brand{display:flex;align-items:center;gap:10px;color:var(--ink);font-weight:700;font-size:.9375rem}.report-brand:hover{text-decoration:none}.report-brand img{width:28px;height:28px;border-radius:6px;display:block}.report-brand .brand-sep{color:#c6beb1;font-weight:400}.report-brand .brand-sec{color:var(--muted);font-weight:500;font-size:.8125rem}.report-actions{display:flex;align-items:center;gap:8px}.report-actions a,.report-actions button{height:34px;border:1px solid var(--line);border-radius:6px;background:#fff;color:#485058;padding:0 11px;display:inline-flex;align-items:center;gap:7px;font:inherit;font-size:.75rem;font-weight:600;cursor:pointer}.report-actions button:hover,.report-actions a:hover{background:var(--surface-subtle);text-decoration:none}.toc-toggle{display:none!important}
.report-actions button.saved{border-color:var(--accent-border);background:var(--accent-soft);color:var(--accent)}
.report-shell{max-width:1920px;margin:0 auto;display:grid;grid-template-columns:270px minmax(0,1fr);gap:24px;justify-content:stretch;padding:42px 20px 72px}.report-sidebar{position:sticky;top:18px;align-self:start;max-height:calc(100vh - 36px);overflow:auto;padding:0 10px 0 0}.toc-title{font-size:.75rem;font-weight:700;letter-spacing:.1em;color:var(--muted);margin:0 0 10px;text-transform:uppercase}.toc-doc-title{font-size:.8125rem;line-height:1.45;font-weight:650;margin:0 0 16px;display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}.report-toc ul{list-style:none;margin:0;padding:0}.report-toc li{margin:0}.report-toc a{display:block;color:#485058;border-left:2px solid var(--line);padding:6px 10px;font-size:.75rem;line-height:1.4}.report-toc a:hover{color:var(--accent);border-left-color:var(--accent);text-decoration:none;background:var(--accent-soft)}.report-toc ul ul a{padding-left:22px;font-size:.75rem;color:var(--muted)}
.report-article{background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:56px 64px;overflow:hidden}.report-article h1,.report-article h2,.report-article h3,.report-article h4{scroll-margin-top:24px}.report-content>h1:first-child{font-family:Georgia,"Songti SC","Noto Serif SC",serif;font-size:2.15em;line-height:1.25;letter-spacing:-.015em;margin:0 0 34px;overflow-wrap:anywhere}.report-article h2{font-size:1.45em;line-height:1.32;margin:44px 0 16px;border-top:1px solid #ebe7df;padding-top:24px}.report-article h3{font-size:1.125em;line-height:1.4;margin:28px 0 12px}.report-article h4{font-size:1em;margin:22px 0 10px}.report-article p{margin:0 0 15px}.report-article ul,.report-article ol{padding-left:1.5em;margin:10px 0 18px}.report-article li{margin:6px 0}.report-article blockquote{margin:18px 0;border-left:3px solid var(--accent);background:var(--surface-subtle);padding:12px 16px;color:#485058}.report-article blockquote p:last-child{margin-bottom:0}
.report-article table{border-collapse:collapse;width:100%;margin:18px 0 28px;font-size:.875em;display:table}.report-article th,.report-article td{border:1px solid var(--line);padding:10px 12px;text-align:left;vertical-align:top;overflow-wrap:anywhere}.report-article th{background:var(--surface-subtle);font-weight:700}.report-article tr:nth-child(even) td{background:#fcfbf8}.report-article code{background:#f3f0e9;border-radius:4px;padding:2px 5px;font:90% Consolas,"SFMono-Regular",monospace}.report-article pre{overflow:auto;background:#22201d;color:#efece6;padding:16px;border-radius:8px;font-size:.8125em}.report-article pre code{background:transparent;padding:0}.report-article img{display:block;max-width:100%;height:auto;margin:24px auto 12px;border:1px solid var(--line);border-radius:6px}.report-article img+em{display:block;text-align:center;color:var(--muted);font-size:.8125em}
.report-article table{display:block;width:max-content;max-width:100%;margin-left:auto;margin-right:auto;overflow-x:auto}.report-article th,.report-article td{overflow-wrap:normal;word-break:normal}.report-article [align="right"]{text-align:right}.report-article [align="center"]{text-align:center}
.report-table-details{margin:18px 0 26px;border:1px solid var(--line);border-radius:5px;padding:10px 14px}.report-table-details>summary{cursor:pointer;color:var(--accent);font-weight:600}.report-table-details[open]>summary{margin-bottom:12px}
.math-block{margin:22px 0;overflow-x:auto;overflow-y:hidden;text-align:center;padding:12px 4px}.math-inline{white-space:nowrap}.katex{font-size:1.08em}.math-block .katex-display{margin:0}.math-with-citations{display:flex;align-items:center;justify-content:safe center;gap:.65em;max-width:100%;overflow-x:auto;margin:22px 0;padding:12px 4px}.math-with-citations>.math-block{flex:0 0 auto;margin:0;padding:0;overflow:visible}.math-with-citations .katex-display{margin:0}.math-citations{flex:0 0 auto;white-space:nowrap}
.math-error{color:#a33;background:#fff1f1;padding:8px;border-radius:4px}
@media(max-width:1050px){.report-shell{grid-template-columns:210px minmax(0,1fr);gap:16px;padding:34px 14px 60px}.report-article{padding:42px 38px}.report-content>h1:first-child{font-size:1.9375em}}
@media(max-width:760px){html{scroll-padding-top:16px}body{font-size:.9375rem}.report-topbar{padding:0 12px}.report-actions>a{display:none}.toc-toggle{display:inline-flex!important}.report-shell{display:block;padding:22px 10px 48px}.report-sidebar{display:none;position:fixed;inset:58px 0 0 0;max-height:none;background:rgba(245,245,243,.98);padding:22px;z-index:25}.report-sidebar.open{display:block}.report-article{padding:34px 20px}.report-article h1,.report-article h2,.report-article h3,.report-article h4{scroll-margin-top:16px}.report-content>h1:first-child{font-size:1.6875em;margin-bottom:28px}.report-article h2{font-size:1.3125em;margin-top:38px}.report-article table{display:block;overflow-x:auto;white-space:normal}.report-article th,.report-article td{min-width:130px}}
.report-article{position:relative;overflow-wrap:anywhere}
.report-article th:first-child,.report-article td:first-child{min-width:7em}
.report-article th,.report-article td{min-width:7em}
.report-article th:last-child,.report-article td:last-child{min-width:10em}
.report-article .comparison-matrix th:not(:first-child),.report-article .comparison-matrix td:not(:first-child){min-width:260px}
.math-block,.math-inline{position:relative;overflow-wrap:normal}
.math-inline{display:inline-block;max-width:100%;padding:0 3px;overflow-x:auto;overflow-y:hidden;vertical-align:middle}
.math-block .katex-display{width:max-content;min-width:100%}
.report-actions>*{flex-shrink:0;white-space:nowrap}
.report-article table:focus-visible,.math-block:focus-visible,.math-inline:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
@media(max-width:480px){.report-topbar{height:104px;display:grid;grid-template-columns:1fr;gap:6px;padding:8px 12px}.report-actions{justify-content:flex-start;gap:6px}.report-actions button{padding:0 8px;font-size:.75rem}.report-sidebar{top:104px}}
.report-article table.report-metadata{display:table;width:100%;table-layout:fixed}
.report-article .report-metadata th,.report-article .report-metadata td{min-width:0;white-space:normal;overflow-wrap:anywhere}
.report-article .report-metadata th:first-child,.report-article .report-metadata td:first-child{width:11em}
.report-meta-card{margin:-14px 0 28px;padding:14px 18px;border:1px solid var(--line);border-radius:8px;background:var(--surface-subtle)}
.report-meta-title{margin:0 0 8px;font-size:1.05em;font-weight:650;color:var(--ink)}
.report-meta-pills{display:flex;flex-wrap:wrap;gap:6px 14px;align-items:center;font-size:.82em;color:var(--muted);margin-bottom:8px}
.report-meta-pills span{display:inline-flex;align-items:center;gap:4px}
.report-metadata-details{margin-top:6px;border-top:1px dashed var(--line);padding-top:8px}
.report-metadata-details>summary{cursor:pointer;font-size:.82em;font-weight:600;color:var(--accent)}
.report-metadata-details[open]>summary{margin-bottom:10px}
.report-mermaid{margin:20px 0 24px;padding:14px 16px;border:1px solid var(--line);border-radius:8px;background:var(--surface-subtle);overflow-x:auto}
.report-mermaid-svg{display:flex;justify-content:center}
.report-mermaid-svg svg{max-width:100%;height:auto}
.report-mermaid-fallback pre{margin:0}
@media(max-width:760px){.report-article .report-metadata th:first-child,.report-article .report-metadata td:first-child{width:8em}}
@media print{.report-topbar,.report-sidebar{display:none!important}.report-shell{display:block;padding:0}.report-article{border:0;padding:0}.report-article h2{break-after:avoid}.report-article img,.math-block,.report-mermaid{break-inside:avoid}}
""" + (PACKAGE_ROOT / "static" / "report-citations.css").read_text(encoding="utf-8")

def clean_report_html(fragment: str, allowed_links: set[str] | None = None) -> str:
    # Generated/external Markdown is content, never application code. Allow
    # evidence formatting and escaped math elements, not active HTML.
    tags = {"p", "br", "hr", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote",
            "ul", "ol", "li", "strong", "em", "b", "i", "del", "s", "sub", "sup",
            "pre", "code", "table", "thead", "tbody", "tr", "th", "td", "a", "img", "div", "span", "details", "summary"}
    attributes = {"*": {"class"},
                  "h1": {"id"}, "h2": {"id"}, "h3": {"id"}, "h4": {"id"}, "h5": {"id"}, "h6": {"id"},
                  "a": {"id", "href", "title"},
                  "img": {"src", "alt", "title", "width", "height"},
                  "th": {"colspan", "rowspan", "align"}, "td": {"colspan", "rowspan", "align"},
                  "ol": {"start"},
                  "details": {"open"},
                  "div": {"data-display"}, "span": {"data-display"}}
    if allowed_links is not None:
        # Only registered evidence may create links in a reading answer.
        # Paper images enter the conversation through its attachment workflow.
        return nh3.clean(fragment, tags=tags - {'img'}, attributes=attributes,
                         attribute_filter=lambda tag, attr, value: (
                             None if attr == 'href' and value not in allowed_links else value),
                         url_schemes={'http', 'https'})
    return nh3.clean(fragment, tags=tags, attributes=attributes,
                     url_schemes={"http", "https", "mailto"})


def markdown_with_math(markdown_text: str, *, allow_html: bool = True, prepare_inline=None,
                       allowed_links: set[str] | None = None) -> tuple[str, str]:
    return render_markdown(markdown_text, lambda fragment: clean_report_html(fragment, allowed_links),
                           allow_html=allow_html, prepare_inline=prepare_inline)


def summary_html(text: str) -> str:
    """Render public paper summaries with the shared dialect and no active media."""
    text = clean_summary_text(text)
    try:
        body, _ = markdown_with_math(text or "")
    except ReportRenderError:
        return f"<p>{html.escape(text or '')}</p>"
    return nh3.clean(body, tags={"p", "br", "em", "strong", "code", "pre", "ul", "ol", "li",
                                  "span", "div", "sub", "sup", "blockquote"},
                     attributes={"span": {"class", "data-display"}, "div": {"class", "data-display"}})


def _check_managed_table_html(source, tree):
    """The complete page must render each owned matrix as it does in isolation.

    Markdown-level preservation alone misses an enclosing code/HTML container.
    This check runs before atomic publication and on live HTML regeneration.
    """
    def cells(matrix):
        return [[cell.get_text(' ', strip=True) for cell in row.find_all(['th', 'td'], recursive=False)]
                for row in matrix.find_all('tr')]
    for match in MANAGED_TABLE_BLOCK.finditer(source):
        anchors = tree.find_all(id='paper-' + match[1])
        expected = BeautifulSoup(markdown_with_math(match[0])[0], 'html.parser').find_all('table')
        actual = []
        if len(anchors) == 1 and not anchors[0].find_parent(['pre', 'code']):
            for node in anchors[0].find_all_next(['a', 'table']):
                if node.name == 'a' and re.fullmatch(r'paper-table-\d+', node.get('id', '')):
                    break
                if node.name == 'table':
                    actual.append(node)
                    if len(actual) == len(expected):
                        break
        if not expected or [cells(t) for t in actual] != [cells(t) for t in expected]:
            raise ReportRenderError(f'{match[1]} 未正确显示为网页表格，已停止发布 HTML；原始数据保留。')


def _reader_asset_url(asset_base: str, filename: str) -> str:
    version = hashlib.sha256((PACKAGE_ROOT / "static" / filename).read_bytes()).hexdigest()[:12]
    return html.escape(f"{asset_base.rstrip('/')}/{filename}?v={version}", quote=True)


def _readable_draft(source):
    """Contain a layout failure to individual blocks, retaining their text."""
    # Strip internal managed/figure HTML comment markers so they never render as fallback code blocks.
    source = re.sub(r'(?m)^[ \t]*<!--\s*(?:paperloom-(?:table:|source-page:)[^>]*|/?method-figures|/?experiment-figures)\s*-->[ \t]*\n?', '', source)
    source = re.sub(r'<!-- paperloom-(?:table:|source-page:)[^>]*-->', '', source)
    blocks = []
    for block in re.split(r'\n[ \t]*\n', source):
        stripped = block.strip()
        if not stripped:
            continue
        # Standalone HTML comment or orphaned </details> boundary from blank-line splitting
        # carries no reader text and must never become a dark fallback <pre> block.
        if re.fullmatch(r'(?:<!--.*?-->|</?details\b[^>]*>)', stripped, re.S | re.I):
            continue
        try:
            # Isolate raw containers; they must not swallow later text/tables.
            if re.search(r'<(?:script|style|pre)\b', block, re.I):
                raise ValueError('raw container')
            body, _ = markdown_with_math(block)
            if body.strip():
                blocks.append(body)
            continue
        except Exception:
            pass
        escaped = html.escape(block)
        escaped = re.sub(r'\[([^\]\n]+)\]\((paper\.pdf#page=\d+)(?: &quot;[^\n]*?&quot;)?\)',
                         r'<a href="\2">\1</a>', escaped)
        blocks.append('<pre class="report-layout-fallback" style="white-space:pre-wrap;overflow-wrap:anywhere">'
                      + escaped + '</pre>')
    tree = BeautifulSoup('\n'.join(blocks), 'html.parser')
    entries, used = [], set()
    for index, heading in enumerate(tree.find_all(['h2', 'h3']), 1):
        anchor = heading.get('id') or f'draft-section-{index}'
        while anchor in used:
            anchor += '-1'
        used.add(anchor)
        heading['id'] = anchor
        entries.append(f'<li><a href="#{html.escape(anchor, quote=True)}">{html.escape(heading.get_text())}</a></li>')
    return str(tree), '<ul>' + ''.join(entries) + '</ul>'


def _version_local_images(tree: BeautifulSoup, root: Path) -> None:
    root = root.resolve()
    for image in tree.find_all('img', src=True):
        try:
            source = urlsplit(image['src'])
            if source.scheme or source.netloc or source.path.startswith(('/', '\\')):
                continue
            path = (root / unquote(source.path)).resolve()
            if not path.is_relative_to(root):
                continue
            version = hashlib.sha256(path.read_bytes()).hexdigest()[:12]
        except (OSError, ValueError, RuntimeError):
            continue
        query = [(key, value) for key, value in parse_qsl(source.query, keep_blank_values=True) if key != 'v']
        query.append(('v', version))
        image['src'] = urlunsplit(source._replace(query=urlencode(query)))


def _add_css_class(tag, name: str) -> None:
    raw = tag.get('class')
    existing = raw.split() if isinstance(raw, str) else list(raw or ())
    if name not in existing:
        existing.append(name)
        tag['class'] = ' '.join(existing)


def _decorate_front_metadata(tree: BeautifulSoup) -> None:
    """Present front-matter metadata as a compact summary card plus collapsible full table."""
    front_table = tree.find('table')
    if not (
        front_table is not None
        and not front_table.find_previous('h2')
        and [th.get_text(strip=True) for th in front_table.select('thead th')] == ['字段', '内容']
    ):
        return
    _add_css_class(front_table, 'report-metadata')
    rows = front_table.select('tbody tr')
    fields: dict[str, str] = {}
    link_href = ''
    for row in rows:
        cells = row.find_all('td', recursive=False)
        if len(cells) < 2:
            continue
        key = cells[0].get_text(strip=True)
        text = cells[1].get_text(' ', strip=True)
        fields[key] = text
        if key == '链接':
            anchor = cells[1].find('a', href=True)
            if anchor:
                link_href = str(anchor['href'])

    card = tree.new_tag('section', attrs={'class': 'report-meta-card', 'aria-label': '论文基本信息'})
    zh_title = fields.get('中文标题', '')
    if zh_title and zh_title not in {'未提供', '未核实'}:
        heading = tree.new_tag('p', attrs={'class': 'report-meta-title'})
        heading.string = zh_title
        card.append(heading)

    pills = tree.new_tag('div', attrs={'class': 'report-meta-pills'})
    arxiv_id = fields.get('arXiv ID', '')
    revision = fields.get('arXiv 修订版', '')
    if arxiv_id and arxiv_id != '未核实':
        pill = tree.new_tag('span')
        ver = f' v{revision}' if revision and revision.isdigit() else ''
        pill.string = f'arXiv:{arxiv_id}{ver}'
        pills.append(pill)
    pub_date = fields.get('首次公开日期', '')
    if pub_date and pub_date != '未核实':
        pill = tree.new_tag('span')
        pill.string = f'公开日期：{pub_date}'
        pills.append(pill)
    venue = fields.get('会议或期刊', '')
    if venue and venue != '未核实':
        pill = tree.new_tag('span')
        pill.string = f'会议/期刊：{venue}'
        pills.append(pill)
    if link_href:
        anchor = tree.new_tag('a', href=link_href, target='_blank', rel='noopener noreferrer')
        anchor.string = 'arXiv 原文页'
        pills.append(anchor)
    if pills.contents:
        card.append(pills)

    details = tree.new_tag('details', attrs={'class': 'report-metadata-details'})
    summary = tree.new_tag('summary')
    summary.string = f'展开完整论文信息（共 {len(rows)} 项）'
    details.append(summary)
    front_table.replace_with(card)
    details.append(front_table)
    card.append(details)


def _decorate_citations(tree: BeautifulSoup) -> None:
    """Mark PDF page citations and numbered links matching the overview bibliography."""
    references = {}
    heading = tree.find('h2', string='参考文献')
    bibliography = heading.find_next_sibling() if heading else None
    if bibliography and bibliography.name == 'ol':
        for number, item in enumerate(bibliography.find_all('li', recursive=False), 1):
            link = item.find('a', href=True)
            if link and link['href'].startswith('https://arxiv.org/abs/'):
                references[str(number)] = link
    for anchor in tree.find_all('a', href=True):
        number = anchor.get_text(strip=True)
        if not re.fullmatch(r'\d+', number):
            continue
        href = anchor['href']
        if not re.fullmatch(r'(?:\./)?paper\.pdf#page=\d+', href):
            reference = references.get(number)
            if reference is None or reference is anchor or reference['href'] != href:
                continue
            anchor['title'] = f"参考文献 {number} · {reference.get_text(strip=True)}"
            anchor['target'] = '_blank'
            anchor['rel'] = 'noopener noreferrer'
        _add_css_class(anchor, 'report-cite')


def _decorate_mermaid(tree: BeautifulSoup) -> None:
    """Wrap fenced Mermaid code blocks in a dedicated container for safe client rendering."""
    for code in list(tree.select('pre > code')):
        classes = list(code.get('class') or [])
        if 'language-mermaid' not in classes:
            continue
        pre = code.parent
        if pre is None or pre.parent is None or 'report-mermaid' in (pre.parent.get('class') or []):
            continue
        wrapper = tree.new_tag('div', attrs={'class': 'report-mermaid'})
        pre.replace_with(wrapper)
        wrapper.append(pre)


def overview_content(markdown_text: str) -> str:
    """Decorate citations without applying single-paper report cleanup to an overview."""
    body, _ = markdown_with_math(markdown_text)
    tree = BeautifulSoup(body, 'html.parser')
    _decorate_citations(tree)
    return str(tree)


def report_content(markdown_text: str, image_root: Path | None = None) -> tuple[str, str]:
    try:
        markdown_text = compact_report(markdown_text)
        body, toc = markdown_with_math(markdown_text)
        tree = BeautifulSoup(body, 'html.parser')
        _check_managed_table_html(markdown_text, tree)
    except Exception as exc:
        # Keep valid paragraphs and tables rendered; expose only malformed
        # blocks as escaped draft text. Saving errors remain real errors.
        logger.warning("报告排版检查未通过，已按段落降级显示：%s", exc)
        task_warning("报告排版", "部分段落未通过排版检查，已按原文显示；原始 Markdown 已保留。")
        body, toc = _readable_draft(markdown_text)
        tree = BeautifulSoup(body, 'html.parser')
    _decorate_front_metadata(tree)
    _decorate_citations(tree)
    _decorate_mermaid(tree)
    if image_root is not None:
        _version_local_images(tree, image_root)
    return str(tree), toc


def report_document(
    markdown_text: str,
    title: str,
    arxiv_id: str = "",
    *, profile_id: str = "", report_id: str = "", asset_base: str = "/static",
    catalog_arxiv_id: str = "",
    image_root: Path | None = None,
) -> str:
    body, toc = report_content(markdown_text, image_root)
    escaped_title = html.escape(title)
    assets = html.escape(asset_base.rstrip("/"), quote=True)
    reader_css = _reader_asset_url(asset_base, "report-browser.css")
    reader_script = _reader_asset_url(asset_base, "report.js")
    browser_script = _reader_asset_url(asset_base, "report-browser.js")
    library_action = ""
    if arxiv_id:
        library_action = (
            '<button id="report-library-add" type="button" '
            f'data-arxiv-id="{html.escape(arxiv_id, quote=True)}" '
            f'data-profile-id="{html.escape(profile_id, quote=True)}" '
            f'data-report-id="{html.escape(report_id, quote=True)}">'
            '<i class="far fa-bookmark" aria-hidden="true"></i>'
            '<span>加入文献库</span></button>'
        )
    mermaid_scripts = (
        f'<script defer src="{assets}/vendor/mermaid/mermaid.min.js"></script>'
        f'<script defer src="{_reader_asset_url(asset_base, "mermaid-init.js")}"></script>'
        if 'class="report-mermaid"' in body
        else ""
    )
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>{escaped_title}</title>
<script src="{_reader_asset_url(asset_base, 'display-preferences.js')}"></script>
<link rel="stylesheet" href="{assets}/vendor/fontawesome/css/all.min.css">
<link rel="icon" href="{assets}/app-icon.ico" sizes="any">
<link rel="stylesheet" href="{assets}/vendor/katex/katex.min.css">
<link rel="stylesheet" href="{_reader_asset_url(asset_base, 'tokens.css')}">
<style>{REPORT_STYLE}</style><link rel="stylesheet" href="{reader_css}"><link rel="stylesheet" href="{_reader_asset_url(asset_base, 'reading-chat.css')}"></head><body>
<header class="report-topbar"><a class="report-brand" href="/reports"><img src="{assets}/app-icon.png" alt="" width="28" height="28"><span>PaperLoom</span><span class="brand-sep">/</span><span class="brand-sec">本地报告</span></a>
<div class="report-actions"><a href="/reports"><i class="fas fa-arrow-left" aria-hidden="true"></i>返回报告库</a>{library_action}<div class="report-font-preference" data-font-preference="report" hidden>
<label for="report-font-size">正文字号</label><select id="report-font-size"></select><button type="button" aria-label="恢复默认正文字号" title="恢复默认正文字号"><i class="fas fa-undo" aria-hidden="true"></i></button>
</div><div class="report-width-preference" data-display-preference="reportWidth" hidden>
<button type="button" class="report-width-toggle" popovertarget="report-width-panel"><i class="fas fa-arrows-alt-h" aria-hidden="true"></i>阅读宽度<i class="fas fa-chevron-down" aria-hidden="true"></i></button>
<div id="report-width-panel" class="report-width-panel" popover>
<div class="report-width-heading"><label for="report-reading-width">阅读宽度</label>
<output for="report-reading-width" aria-hidden="true"></output>
</div>
<div class="report-width-controls">
<input id="report-reading-width" type="range" autofocus>
<div class="report-width-presets" role="group" aria-label="阅读宽度预设"></div>
</div></div>
</div><button type="button" id="report-print"><i class="fas fa-print" aria-hidden="true"></i>打印</button><button class="toc-toggle" type="button" aria-label="展开目录" aria-expanded="false"><i class="fas fa-list" aria-hidden="true"></i>目录</button><button type="button" class="reading-open" aria-controls="report-reading" aria-expanded="false" disabled>阅读对话 / 提问选区</button></div></header>
<p id="report-action-message" role="status"></p>
<button id="report-toc-toggle" class="report-nav-toggle" type="button" aria-controls="report-toc-sidebar" aria-expanded="false" hidden><i class="fas fa-list" aria-hidden="true"></i> 目录</button>
<button id="report-papers-toggle" class="report-nav-toggle" type="button" aria-controls="report-papers" aria-expanded="false" hidden><i class="fas fa-book" aria-hidden="true"></i> 论文</button>
<div class="report-shell"><aside class="report-sidebar report-nav-panel" id="report-toc-sidebar" aria-label="报告目录边栏"><div class="report-nav-heading"><h2>报告目录</h2><button id="report-toc-close" class="report-nav-close" type="button" aria-label="收起目录">收起 <i class="fas fa-chevron-left" aria-hidden="true"></i></button></div><p class="toc-doc-title">{escaped_title}</p><nav class="report-toc" aria-label="报告目录">{toc}</nav>
<div id="report-toc-resize" role="separator" tabindex="0" aria-label="调整报告目录宽度" aria-orientation="vertical" aria-controls="report-toc-sidebar" hidden></div></aside><article class="report-article"><div class="report-content">{body}</div></article>
<aside id="report-papers" class="report-nav-panel" aria-label="本地报告论文" data-arxiv-id="{html.escape(catalog_arxiv_id or arxiv_id, quote=True)}" data-report-id="{html.escape(report_id, quote=True)}" hidden>
<div id="report-papers-resize" role="separator" tabindex="0" aria-label="调整论文边栏宽度" aria-orientation="vertical" aria-valuemin="260" aria-valuemax="440" aria-valuenow="320"></div>
<div class="report-nav-heading"><h2>本地报告</h2><button id="report-papers-close" class="report-nav-close" type="button" aria-label="收起论文边栏">收起 <i class="fas fa-chevron-right" aria-hidden="true"></i></button></div>
<label class="report-papers-search-label" for="report-papers-search">查找论文</label><input id="report-papers-search" type="search" placeholder="标题、作者或 arXiv ID" autocomplete="off">
<p id="report-papers-status" role="status"></p><button id="report-papers-retry" type="button" hidden>重新加载</button><button id="report-papers-clear" type="button" hidden>清空搜索</button>
<nav id="report-papers-list" aria-label="切换论文报告"></nav></aside></div>
<button id="report-toc-backdrop" class="report-nav-backdrop" type="button" aria-label="关闭目录边栏" tabindex="-1" hidden></button>
<button id="report-papers-backdrop" class="report-nav-backdrop" type="button" aria-label="关闭论文边栏" tabindex="-1" hidden></button>
<script async src="{assets}/vendor/katex/katex.min.js"></script><script defer src="{_reader_asset_url(asset_base, 'math.js')}"></script>{mermaid_scripts}<script defer src="{reader_script}"></script><script defer src="{browser_script}"></script><script defer src="{_reader_asset_url(asset_base, 'reading-chat.js')}"></script></body></html>"""

def _local_asset_base(destination: Path) -> str:
    # Disk artifacts must also work when opened via file://.
    static = PACKAGE_ROOT / "static"
    try:
        return quote(Path(os.path.relpath(static, destination.resolve().parent)).as_posix(), safe="/")
    except ValueError:  # Windows destinations may reside on another drive.
        return static.as_uri()


def render_report(markdown_text: str, destination: Path, title: str, arxiv_id: str = "",
                  *, profile_id: str = "", report_id: str = "") -> None:
    # HTTP report views are freshly rendered by ReportStaticFiles using /static.
    atomic_write_text(destination, report_document(markdown_text, title, arxiv_id,
                                                  profile_id=profile_id, report_id=report_id,
                                                  asset_base=_local_asset_base(destination),
                                                  image_root=destination.parent))



def _safe_http_url(url: str) -> str:
    candidate = str(url or "").strip()
    parsed = urlsplit(candidate)
    if parsed.scheme.lower() in {"http", "https"}:
        return html.escape(candidate, quote=True)
    return "#"


def render_digest(artifacts: list[ReportArtifact], destination: Path, date_label: str) -> str:
    cards: list[str] = []
    escaped_date = html.escape(str(date_label))
    for artifact in artifacts:
        paper = artifact.paper
        report_html = artifact.report_path.with_suffix(".html")
        relative = report_html.relative_to(destination.parent).as_posix()
        authors = ", ".join(author.name for author in paper.authors[:5])
        venue = artifact.metadata.venue or "会议/期刊未核实"
        cards.append(
            f"""<main class='paper'><div><h2><a href='{html.escape(relative, quote=True)}'>{html.escape(paper.title)}</a></h2>
<div class='meta'>{html.escape(authors)} · {html.escape(venue)} · arXiv:{html.escape(paper.arxiv_id)}</div>
<p>{html.escape(paper.recommendation_reason or paper.abstract[:260])}</p>
<a href='{_safe_http_url(paper.abs_url)}'>arXiv</a> · <a href='{html.escape(relative, quote=True)}'>阅读报告</a></div>
<div class='score'>{paper.final_score:.1f}</div></main>"""
        )
    body = "\n".join(cards) or "<main><p>本次没有符合条件的新论文。</p></main>"
    page = f"<!doctype html><html lang='zh-CN'><meta charset='utf-8'><meta name='viewport' content='width=device-width'><title>arXiv 科研日报 {escaped_date}</title><link rel='icon' href='{_local_asset_base(destination)}/app-icon.ico' sizes='any'><style>{STYLE}</style><body><h1>arXiv 科研日报 · {escaped_date}</h1>{body}</body></html>"
    destination.write_text(page, encoding="utf-8")
    return page


def _daily_search_html(summary: dict) -> str:
    if not summary or not (summary.get("actions") or summary.get("scoring")):
        return ""
    parts, details = [], []
    if summary["actions"]:
        parts.append(f"Agent 主动补查 · {summary['attempts']} 次 · 新增 {summary['added']} 篇候选"
                     f" · 独立入选 {len(summary['unique_selected'])} 篇")
        details.append(f"<p>去重后找到 {summary['found']} 篇，命中最终推荐 {summary['selected']} 篇。</p>")
        for paper in summary["unique_selected"]:
            details.append(f"<p>独立入选 · {html.escape(paper['title'])}</p>")
        for row in summary["actions"]:
            text = " · ".join(str(row[k]) for k in ("tool", "query", "reason", "error") if row.get(k))
            if row.get("groups"):
                text += " · " + " AND ".join("(" + " OR ".join(g) + ")" for g in row["groups"])
            if "found" in row:
                text += f" · 找到 {len(row['found'])} 篇 · 新增 {row['added']} 篇候选 · 独立贡献 {row['unique_selected']} 篇"
            if "leads" in row:
                text += f" · 找到 {len(row['leads'])} 条网页线索"
            details.append(f"<p>{html.escape(text)}</p>")
    if scoring := summary.get("scoring"):
        if scoring.get("extra"):
            details.append(f"<p>首轮评估 {scoring['initial']} 篇，追加评估 {scoring['extra']} 篇，"
                           f"其中 {scoring['extra_selected']} 篇入选。</p>")
        retry = f" + 补评 {scoring['retries']} 批" if scoring['retries'] else ""
        parts.append(f"模型评分 · {scoring['batches']} 批{retry} · {scoring['seconds']} 秒")
        details.append(f"<p>并发上限 {scoring['workers']} 批 · 补评 {scoring['retries']} 批"
                       + (" · 遇到限流" if scoring["throttled"] else "") + "</p>")
    return ("<main><details style='overflow-wrap:anywhere'><summary>" + " · ".join(parts)
            + "</summary>" + "".join(details) + "</details></main>")


def render_recommendations(
    papers: list[Paper],
    metadata: dict[str | tuple[str, int | None], VerifiedMetadata],
    destination: Path,
    date_label: str,
    *,
    daily_search: dict | None = None,
) -> str:
    cards: list[str] = []
    escaped_date = html.escape(str(date_label))
    for paper in papers:
        verified = metadata.get((paper.arxiv_id, paper.version), metadata.get(paper.arxiv_id, VerifiedMetadata()))
        authors = ", ".join(author.name for author in paper.authors[:6])
        venue = verified.venue or "会议/期刊未核实"
        reason = paper.recommendation_reason or "依据研究类别、关键词和发布时间完成自动筛选。"
        interest = paper.ranking_explanation.get("recent_interest") or {}
        guidance = ""
        if interest.get("status") == "ready":
            samples = "；".join(f"{s.get('title') or s.get('arxiv_id')} · {s.get('arxiv_id')}"
                               for s in interest.get("samples", []))
            guidance = ("<details><summary>本次推荐的收藏引导</summary><p>关注点："
                        + html.escape(interest.get("focus", "")) + "</p><p>补充检索词："
                        + html.escape("、".join(interest.get("query_terms", [])))
                        + "</p><p>参考收藏：" + html.escape(samples) + "</p></details>")
        cards.append(
            f"""<main class='paper'><div><h2><a href='{_safe_http_url(paper.abs_url)}'>{html.escape(paper.title)}</a></h2>
<div class='meta'>{html.escape(authors)} · {html.escape(venue)} · arXiv:{html.escape(paper.arxiv_id)}</div>
<p><strong>推荐理由：</strong>{html.escape(reason)}</p>
{guidance}
<p><strong>{"摘要" if paper.abstract_kind == "full" else "摘要预览（待补全）"}：</strong>{html.escape(paper.abstract[:900])}</p>
<a href='{_safe_http_url(paper.abs_url)}'>摘要页</a> · <a href='{_safe_http_url(paper.pdf_url)}'>PDF</a></div>
<div class='score'>{paper.final_score:.1f}</div></main>"""
        )
    body = "\n".join(cards) or "<main><p>本次没有符合条件的新论文。</p></main>"
    page = f"<!doctype html><html lang='zh-CN'><meta charset='utf-8'><meta name='viewport' content='width=device-width'><title>arXiv 每日推荐 {escaped_date}</title><link rel='icon' href='{_local_asset_base(destination)}/app-icon.ico' sizes='any'><style>{STYLE}</style><body><h1>arXiv 每日推荐 · {escaped_date}</h1><p>深度阅读报告不会自动生成；需要时请使用 arXiv ID 主动生成并保存在本地。</p>{_daily_search_html(daily_search or {})}{body}</body></html>"
    atomic_write_text(destination, page)
    return page
