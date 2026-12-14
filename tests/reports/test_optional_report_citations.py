from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from paperloom.config import LLMConfig
from paperloom.papers.models import Paper, ParsedPaper, VerifiedMetadata
from paperloom.reports.report import ReportGenerator
from paperloom.reports.report_citations import attach_citations
from paperloom.reports.render import report_document
from paperloom.sources.source_spans import SourceMaterial, source_spans


@pytest.mark.parametrize('content', [
    '[附录](https://example.org/manual.pdf#page=12)',
    '<a href="https://example.org/manual.pdf#page=12">附录</a>',
    '普通正文 #page=12 和 paper.pdf#page=12。',
    '属性示例 href="paper.pdf#page=12"。',
    '`[示例](paper.pdf#page=12)`',
    '``带 ` 的 [示例](paper.pdf#page=12)``',
    '```markdown\n[示例](paper.pdf#page=12)\n```',
    '~~~~markdown\n<a href="paper.pdf#page=12">示例</a>\n~~~~',
    '````markdown\n```\n[示例](paper.pdf#page=12)\n```\n````',
    '    [示例](paper.pdf#page=12)\n',
])
def test_page_cleanup_preserves_external_links_and_scientific_content(content):
    report, _ = attach_citations(content, ParsedPaper('', []),
                                 pdf_available=False, full_report=False)
    assert report == content


def test_inline_code_around_evidence_is_removed_before_binding():
    page = 'A sufficiently long source excerpt for a usable citation.'
    parsed = ParsedPaper(page, [page])
    key = next(iter(source_spans(parsed)))
    raw = f'用 `foo()` 验证 `[[证据ID:{key}]]` `[[证据:{page}]]`。`[[证据ID:bad]]`'
    report, evidence = attach_citations(raw, parsed, pdf_available=True, full_report=True)
    assert report == '用 `foo()` 验证 [1](paper.pdf#page=1) [1](paper.pdf#page=1)。'
    assert evidence['validated_citations'] == evidence['rejected_citations'] == 1


def test_code_wrapped_page_is_not_a_valid_source_without_a_marker():
    report, evidence = attach_citations('`[5](paper.pdf#page=99)`', ParsedPaper('', []),
                                        pdf_available=True, full_report=True)
    assert report == '[5](paper.pdf)'
    assert evidence['citations'] == []


def test_saved_report_repairs_citations_without_converting_code_examples():
    from bs4 import BeautifulSoup

    link = '[7](paper.pdf#page=2)'
    raw = f'结论 `{link}` `[8](paper.pdf#page=4)`。`示例 {link}`\n\n```md\n`{link}`\n```'
    tree = BeautifulSoup(report_document(raw, 'Paper'), 'html.parser')
    assert [(a.text, a['href']) for a in tree.select('a.report-cite')] == [
        ('7', 'paper.pdf#page=2'), ('8', 'paper.pdf#page=4')]
    assert tree.select_one('p code').text.startswith('示例 ')
    assert tree.select_one('pre code').text.startswith('`[7]')


def test_page_cleanup_only_removes_unregistered_source_link_pages():
    report = ('[原文](paper.pdf#page=99)\n'
              '[原文](https://arxiv.org/pdf/2407.05600v1#page=9)\n'
              '<a href="paper.pdf#page=8">page 8</a>')
    cleaned, _ = attach_citations(report, ParsedPaper('', []),
                                  pdf_available=False, full_report=False)
    assert cleaned == report.replace('#page=99', '').replace('#page=9', '').replace('#page=8', '')


def test_linking_preserves_disagreeing_values_without_numeric_audit():
    source = '| Model | Score |\n|---|---|\n| A | 10.0 |'
    parsed = ParsedPaper(source, [source])
    key = next(iter(source_spans(parsed)))
    raw = f'| Model | Score | Source |\n|---|---|---|\n| A | 99.9 | [[证据ID:{key}]] |'
    report, evidence = attach_citations(raw, parsed, pdf_available=True, full_report=True)
    assert '| A | 99.9 | [1](paper.pdf#page=1) |' in report
    assert evidence['scope'] == 'source_location_only'
    assert 'numeric_audit' not in evidence and 'publication_gate' not in evidence


def test_broken_locator_delivers_original_content_without_internal_tokens(monkeypatch):
    import paperloom.reports.report_citations as module
    monkeypatch.setattr(module, 'source_spans', Mock(side_effect=RuntimeError('locator unavailable')))
    raw = '# Paper\n\nClaim 99.9 [[证据ID:unknown]]\n\n| A | 10 |'
    report, evidence = attach_citations(raw, ParsedPaper('text', ['text']), pdf_available=True, full_report=True)
    assert report == '# Paper\n\nClaim 99.9 \n\n| A | 10 |'
    assert evidence['status'] == 'unavailable'


def test_single_bad_reference_does_not_lose_good_references(monkeypatch):
    import paperloom.reports.report_citations as module
    parsed = ParsedPaper('', ['A sufficiently long source excerpt for a usable citation.'])
    key = next(iter(source_spans(parsed)))
    monkeypatch.setattr(module, 'exact_span', Mock(side_effect=ValueError('malformed ID')))
    report, data = attach_citations(f'A [[证据ID:{key}]] B [[证据ID:bad]]', parsed,
                                     pdf_available=True, full_report=True)
    assert report == 'A [1](paper.pdf#page=1) B '
    assert len(data['citations']) == 1


@pytest.mark.parametrize('id_first', [True, False])
def test_id_and_literal_quote_with_same_text_resolve_independently(id_first):
    parsed = ParsedPaper('', ['A sufficiently long source excerpt for a usable citation.'])
    key = next(iter(source_spans(parsed))).replace('S1-', 'Q1-')
    by_id = f'ID [[证据ID:{key}]]'
    by_quote = f'Quote [[证据:{key}]]'
    parts = [by_id, by_quote] if id_first else [by_quote, by_id]

    report, evidence = attach_citations('\n'.join(parts), parsed, pdf_available=True, full_report=True)

    linked = 'ID [1](paper.pdf#page=1)'
    assert report.splitlines() == ([linked, 'Quote '] if id_first else ['Quote ', linked])
    assert evidence['rejected_citations'] == 1
    assert [entry['source_id'] for entry in evidence['citations']] == [key]


def test_distinct_exact_ids_share_one_page_snapshot_digest(monkeypatch):
    import hashlib

    pages = [f'Page {i} provides a distinct source for this citation.' for i in range(1, 61)]
    parsed = ParsedPaper('', pages)
    keys = [key.replace('S1-', 'Q1-') for key in source_spans(parsed)]
    raw = '\n'.join(f'[[证据ID:{key}]]' for key in keys)
    hash_calls = Mock(wraps=hashlib.sha256)
    monkeypatch.setattr(hashlib, 'sha256', hash_calls)

    _, evidence = attach_citations(raw, parsed, pdf_available=True, full_report=True)

    assert evidence['cited_pages'] == list(range(1, 61))
    assert hash_calls.call_count == 1


def test_unclosed_quote_preserves_prose_and_next_valid_id():

    page = 'A sufficiently long source excerpt for a usable citation.'
    parsed = ParsedPaper(page, [page])
    key = next(iter(source_spans(parsed))).replace('S1-', 'Q1-')
    text = f'Claim [[证据:broken] later prose [[证据ID:{key}]]'
    grounded = SourceMaterial.build(parsed).resolve_citations(text)
    output, evidence = attach_citations(grounded, parsed, pdf_available=True, full_report=True)
    assert output == 'Claim [[证据:broken] later prose [1](paper.pdf#page=1)'
    assert evidence['citations'][0]['source_id'] == key


@pytest.mark.parametrize('id_first', [True, False])
def test_deduplicated_quote_retains_exact_offsets(id_first):
    page = 'A sufficiently long source excerpt for a usable citation.'
    parsed = ParsedPaper(page, [page])
    key = next(iter(source_spans(parsed))).replace('S1-', 'Q1-')
    markers = [f'[[证据ID:{key}]]', f'[[证据:{page}]]']
    _, evidence = attach_citations(' '.join(markers if id_first else reversed(markers)), parsed,
                                   pdf_available=True, full_report=True)
    citation, = evidence['citations']
    assert (citation['source_id'], citation['start'], citation['end']) == (key, 0, len(page))


@pytest.mark.parametrize('failure', ['none', 'table_import', 'table_render'])
def test_generation_survives_optional_table_organization_failure(monkeypatch, failure):
    from paperloom.reports.tables import ReportTables
    assert not hasattr(ReportTables, 'localize_annotations')
    if failure == 'table_import':
        monkeypatch.setattr(ReportTables, 'from_notes', Mock(side_effect=ValueError('broken import')))
    if failure == 'table_render':
        monkeypatch.setattr(ReportTables, 'render', Mock(side_effect=ValueError('broken presentation')))
    # Duplicate Table 1 entries trigger optional semantic table organization under ADR 0016.
    note = (
        '### Table 1: 中文结果\n| Model | Score |\n|---|---|\n| A | 91.2 |\n\n'
        '### Table 1: 中文结果（重复摘录）\n| Model | Score |\n|---|---|\n| A | 91.2 |'
    )
    draft = (
        '# Paper\n\n'
        '## 研究问题与背景\n背景。\n\n'
        '## 核心方法\n方法。\n\n'
        '## 实验设置\n设置。\n\n'
        '## 关键结果\n\n分析结论 91.2。\n\n[[表格:table-1]]\n\n'
        '## 局限性\n局限。'
    )
    if failure == 'table_import':
        draft = draft.replace('[[表格:table-1]]', '### Table 1: 中文结果\n| Model | Score |\n|---|---|\n| A | 91.2 |')

    def chat(system, user, **kwargs):
        if user.startswith('这是论文第'):
            return note
        if kwargs.get('json_mode') or '表格归并计划' in user or 'tables' in system.lower():
            raise RuntimeError('optional editor unavailable')
        return draft

    llm = SimpleNamespace(enabled=True, chat=Mock(side_effect=chat))
    generator = ReportGenerator(llm, LLMConfig())
    result = generator.generate(Paper.from_dict({'arxiv_id': '2501.12345', 'title': 'Paper'}),
                                VerifiedMetadata(), ParsedPaper(note, [note]), [])
    assert '分析结论 91.2' in result and '| A | 91.2 |' in result
    assert llm.chat.call_count == 3


def test_source_pages_do_not_add_model_calls_to_the_analysis_plan():
    parsed = ParsedPaper('A short complete parsed body.', ['Source context ' * 1000] * 20)
    assert len(SourceMaterial.build(parsed).shards) == 1


@pytest.mark.parametrize('available', [True, False])
def test_single_bracket_model_ids_bind_or_disappear_without_changing_prose(available):
    parsed = ParsedPaper('', ['A sufficiently long source excerpt for a usable citation.'])
    key = next(iter(source_spans(parsed)))
    raw = f'方法说明 [证据ID:{key}] [证据ID:unknown]。普通 [text]。'
    report, data = attach_citations(raw, parsed, pdf_available=available, full_report=True)
    expected = '[1](paper.pdf#page=1)' if available else ''
    assert report == f'方法说明 {expected} 。普通 [text]。'
    assert data['validated_citations'] == int(available)


def test_bare_source_ids_render_as_page_links_and_reject_stale_ids():
    parsed = ParsedPaper('', ['A sufficiently long source excerpt for a usable citation.'])
    key = next(iter(source_spans(parsed)))
    precise = key.replace('S1-', 'Q1-')
    stale = key.replace(key.split('-')[1], 'f' * 24)
    raw = f'## 核心方法\n对象池 [{key}]，精确片段 [{precise}]，过期 [{stale}]。'
    report, data = attach_citations(raw, parsed, pdf_available=True, full_report=True)
    html = report_document(report, 'Paper')
    assert 'href="paper.pdf#page=1"' in html
    assert key not in html and precise not in html and stale not in html
    assert data['validated_citations'] == 1 and data['rejected_citations'] == 1


def test_bare_source_id_cleanup_also_runs_when_locator_fails(monkeypatch):
    import paperloom.reports.report_citations as module
    parsed = ParsedPaper('', ['A sufficiently long source excerpt for a usable citation.'])
    key = next(iter(source_spans(parsed)))
    monkeypatch.setattr(module, 'source_spans', Mock(side_effect=RuntimeError('unavailable')))
    report, _ = attach_citations(f'对象池 [{key}]。', parsed, pdf_available=True, full_report=True)
    assert report == '对象池 。'


def test_bare_id_normalization_is_idempotent_and_preserves_markdown_links():
    from paperloom.sources.source_spans import normalize_grouped_source_ids
    key = 'S1-' + 'a' * 24 + '-3-0-490'
    raw = (f'[{key}](https://example.org) [{key}][ref]\n'
           f'[{key}]: https://example.org\n'
           f'\\[{key}] 普通 [text] [41]，未闭合 [{key}')
    assert normalize_grouped_source_ids(raw) == raw
    normalized = normalize_grouped_source_ids(f'[{key}]')
    assert normalized == f'[[证据ID:{key}]]'
    assert normalize_grouped_source_ids(normalized) == normalized


@pytest.mark.parametrize('available', [True, False])
def test_bare_span_ids_in_table_notes_bind_or_disappear(available):
    parsed = ParsedPaper('', ['A sufficiently long source excerpt for a usable citation.'])
    key = next(iter(source_spans(parsed)))
    raw = f'**说明：** 实验条件。证据：[[{key}]] [[S1-unknown]]。'
    report, data = attach_citations(raw, parsed, pdf_available=available, full_report=True)
    expected = '[1](paper.pdf#page=1)' if available else ''
    assert report == f'**说明：** 实验条件。证据：{expected} 。'
    assert data['validated_citations'] == int(available)


@pytest.mark.parametrize('available', [True, False])
def test_single_bracket_bare_source_ids_bind_or_disappear(available):
    parsed = ParsedPaper('', ['A sufficiently long source excerpt for a usable citation.'])
    key = next(iter(source_spans(parsed)))
    raw = f'对象池初始化 [{key}]。普通 [text] 和论文引用 [41]。'
    report, data = attach_citations(raw, parsed, pdf_available=available, full_report=True)
    expected = '[1](paper.pdf#page=1)' if available else ''
    assert report == f'对象池初始化 {expected}。普通 [text] 和论文引用 [41]。'
    assert data['validated_citations'] == int(available)
