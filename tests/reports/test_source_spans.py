"""Source IDs survive lossy model notes without weakening legacy quote checks."""
import re
from types import SimpleNamespace

import pytest

from paperloom.config import LLMConfig
from paperloom.reports.report_citations import attach_citations, strip_tokens
from paperloom.papers.models import Author, Paper, ParsedPaper, VerifiedMetadata
from paperloom.reports.report import ReportGenerator
from paperloom.reports.report_publication import finalize_report_structure
from paperloom.reports.report_metadata import protect_metadata
from paperloom.sources.source_spans import source_spans
from tests.model_fakes import MockModel


def test_grouped_ids_expand_but_unknown_ids_never_become_valid_sources():
    from paperloom.sources.source_spans import normalize_grouped_source_ids
    parsed = ParsedPaper(SOURCE, [SOURCE])
    key = next(iter(source_spans(parsed)))
    text = f'Score 8526 [[证据ID: {key}], [证据ID: invented]]'
    output = normalize_grouped_source_ids(text)
    assert output == f'Score 8526 [[证据ID:{key}]] [[证据ID:invented]]'
    published, evidence = attach_citations(output, parsed, pdf_available=True, full_report=True)
    assert evidence['validated_citations'] == 1
    assert evidence['rejected_citations'] == 1
    assert 'Score 8526' in published and 'paper.pdf#page=1' in published


SOURCE = "Model CLIP DINOv2 MSE Invalid\nBaseline – no edit 0.9634 0.9011 10488 0\nGPT-4o mini 0.9040 0.8058 8526 14"


def test_escaped_markers_produce_clickable_links_and_preserve_math():
    from markdown_it import MarkdownIt
    parsed = ParsedPaper(SOURCE, [SOURCE])
    key = next(iter(source_spans(parsed)))
    prefix = r"\[x = 8526\] "
    draft = prefix + rf"\[[证据ID:{key}]]\[[证据ID:invented]]。"
    report, evidence = attach_citations(draft, parsed, pdf_available=True, full_report=True)
    assert report == prefix + '[1](paper.pdf#page=1)。'
    assert '<a href="paper.pdf#page=1">' in MarkdownIt().render(report)
    assert evidence['rejected_citations'] == 1
    assert strip_tokens(draft) == prefix + '。'
    assert strip_tokens(rf"\\[[证据ID:{key}]]") == "\\\\"


def paper():
    return Paper.from_dict({'arxiv_id': '2506.15903', 'title': 'VectorEdits', 'version': 1,
                            'authors': [{'name': 'Marek Kadlčík'}], 'metadata_source': 'arxiv',
                            'metadata_status': 'complete', 'categories': ['cs.LG']})


def test_ids_are_deterministic_page_bound_and_invalidated_by_changed_text():
    parsed = ParsedPaper('parser text', ['title ' * 100, SOURCE, ''])
    spans = source_spans(parsed)
    assert spans == source_spans(parsed)
    for span in spans.values():
        assert parsed.page_texts[span['page'] - 1][span['start']:span['end']] == span['quote']
        assert len(span['quote']) <= 500
    assert set(spans).isdisjoint(source_spans(ParsedPaper('', ['title ' * 100, SOURCE + ' changed', ''])))


def test_located_quotes_move_to_the_page_text_another_extraction_reads():
    from paperloom.sources.source_spans import exact_span, page_text_digest, relocate_citations
    # Two PyMuPDF versions differed only in spacing and compatibility forms (e.g. "\ufb01").
    old = ParsedPaper('', ['Front matter', 'Ablation:  removing the memory module reduces accuracy by 7 points.\n'
                           'Limitations: the \ufb01xed budget excludes scanned inputs.'])
    new = ParsedPaper('', ['Front matter', 'Ablation: removing the memory\nmodule reduces accuracy by 7 points.\n'
                           'Limitations: the fixed budget excludes scanned inputs.'])
    citations = [{'source_id': key, 'page': span['page'], 'start': span['start'], 'end': span['end'],
                  'quote': ' '.join(span['quote'].split())} for key, span in source_spans(old).items()]
    moved = relocate_citations(citations, new)
    assert set(moved) == {citation['source_id'] for citation in citations}
    digest = page_text_digest(new.page_texts)
    for span in moved.values():
        assert span['source_id'].startswith(f'Q1-{digest[:24]}-2-')
        assert exact_span(span['source_id'], new) == span
    report, evidence = attach_citations(f'记忆模块有效。[[证据ID:{span["source_id"]}]]', new,
                                        pdf_available=True, full_report=True)
    assert evidence['validated_citations'] == 1 and report == '记忆模块有效。[1](paper.pdf#page=2)'


def test_relocation_stays_on_the_cited_page_and_prefers_the_nearest_repeat():
    from paperloom.sources.source_spans import relocate_citations
    sentence = 'The baseline accuracy is reported in every table.'
    new = ParsedPaper('', ['Only the first page carries this sentence here.',
                           f'{sentence}\nFiller text between the two repeats.\n{sentence}'])
    second = new.page_texts[1].rindex(sentence)
    moved = relocate_citations([
        {'source_id': 'near', 'page': 2, 'start': second + 3, 'quote': sentence},
        {'source_id': 'other-page', 'page': 2, 'start': 0, 'quote': 'Only the first page carries this sentence here.'},
        {'source_id': 'gone', 'page': 2, 'start': 0, 'quote': 'A sentence this reading never produced at all.'},
        {'source_id': 'no-page', 'page': 9, 'start': 0, 'quote': sentence},
    ], new)
    assert set(moved) == {'near'} and moved['near']['start'] == second


def test_id_attaches_source_without_judging_claim_values():
    parsed = ParsedPaper(SOURCE, [SOURCE])
    key = next(iter(source_spans(parsed)))
    raw = f'## 关键结果\n\n| 模型 | MSE | 依据 |\n| --- | --- | --- |\n| GPT-4o mini | 8526 | [[证据ID:{key}]] |\n| wrong | 8527 | [[证据ID:{key}]] |'
    report, evidence = attach_citations(raw, parsed, pdf_available=True, full_report=True)
    citation = evidence['citations'][0]
    assert citation['source_id'] == key and citation['page'] == 1
    assert citation['quote'] == ' '.join(SOURCE.split())
    assert citation['start'] == 0 and citation['end'] == len(SOURCE)
    assert evidence['source_spans']['cited'] == 1
    assert 'numeric_audit' not in evidence and 'publication_gate' not in evidence
    assert '[[证据ID:' not in report and 'paper.pdf#page=1' in report


def test_repeated_page_text_can_be_anchored_by_id_but_not_legacy_quote():
    parsed = ParsedPaper('', [SOURCE, SOURCE])
    key = next(k for k, s in source_spans(parsed).items() if s['page'] == 2)
    report, evidence = attach_citations(f'[[证据:{SOURCE}]]\n[[证据ID:{key}]]', parsed,
                                       pdf_available=True, full_report=True)
    assert evidence['rejected_citations'] == 1
    assert evidence['cited_pages'] == [2]
    assert 'paper.pdf#page=1' not in report


def test_unknown_stale_and_unavailable_ids_never_get_links():
    parsed = ParsedPaper('', [SOURCE])
    key = next(iter(source_spans(parsed)))
    for selected, available, full in [(parsed, False, True), (parsed, True, False),
                                      (ParsedPaper('', [SOURCE + ' changed']), True, True)]:
        report, evidence = attach_citations(f'[[证据ID:{key}]] [[证据ID:invented]]', selected,
                                           pdf_available=available, full_report=full)
        assert not evidence['citations'] and evidence['rejected_citations'] == 2
        assert 'paper.pdf#page=' not in report


def test_numbered_subheading_is_not_a_result_but_unsupported_calculation_is():
    parsed = ParsedPaper('', [SOURCE])
    key = next(iter(source_spans(parsed)))
    _, evidence = attach_citations(f'## 关键结果\n\n### 2. 结果\nMSE 8526 [[证据ID:{key}]]\n\n比例 13.9% [[证据ID:{key}]]',
                                  parsed, pdf_available=True, full_report=True)
    assert 'numeric_audit' not in evidence and 'publication_gate' not in evidence


@pytest.mark.parametrize('marker', ['[[证据ID:{key}]]', '[{key}]'])
def test_production_generation_carries_ids_into_final_report_and_protects_names(marker):
    parsed = ParsedPaper(SOURCE, [SOURCE])
    calls = []
    def chat(system, user):
        calls.append(user)
        if len(calls) == 1:
            assert '[P1-S1]' in user
            return 'GPT-4o mini MSE 8526 ' + marker.format(key='P1-S1')
        key = re.search(r'Q1-[a-f0-9]{24}-\d+-\d+-\d+', user)[0]
        return (
            '# Wrong title\n\n| 字段 | 内容 |\n| --- | --- |\n'
            '| 作者 | Marek K駆lcík |\n| 机构 | Masaryk University |\n\n'
            '## 研究问题与背景\n背景。\n\n## 核心方法\n方法。\n\n## 实验设置\n设置。\n\n'
            '## 关键结果\nGPT-4o mini MSE 8526 ' + marker.format(key=key) + '\n\n## 局限性\n局限。'
        )
    raw = ReportGenerator(MockModel(chat=chat), LLMConfig()).generate(paper(), VerifiedMetadata(), parsed, None)
    final, evidence = attach_citations(finalize_report_structure(raw, None), parsed, pdf_available=True, full_report=True)
    assert len(calls) == 2 and '8526' in calls[1]
    assert 'paper.pdf#page=1' in final
    assert 'Marek Kadlčík' in final and 'K駆lcík' not in final
    assert '机构（论文摘录，未核实） | Masaryk University' in final
    assert final.startswith('# VectorEdits')
    assert 'numeric_audit' not in evidence and 'publication_gate' not in evidence
    assert evidence['validated_citations'] == 1


def test_structured_front_matter_handles_missing_authors_and_combined_model_row():
    model = '# Wrong\n\n## 基本信息表\n\n| 字段 | 内容 |\n| --- | --- |\n| 作者及机构 | Invented / Fake |\n| 首次公开日期 | 2099-01-01 |\n\n## 核心方法\n原报告的方法与作者评论保持。'
    metadata = VerifiedMetadata(authors=[Author('Marek Kadlcik', ['Known institute'])])
    result = protect_metadata(model, paper(), metadata)
    assert 'Marek Kadlčík' in result and 'Marek Kadlcik' not in result
    assert 'Invented' not in result and '2099-01-01' not in result
    assert 'Known institute' in result and '原报告的方法与作者评论保持。' in result
    p = paper()
    p.authors = []
    result = protect_metadata(model, p, metadata)
    assert 'Marek Kadlcik' in result
    assert '| 作者 | 未核实 |' in protect_metadata(model, p, VerifiedMetadata())


def test_metadata_values_cannot_create_links_html_or_extra_table_columns():
    p = paper()
    p.authors = [Author('<img src=x> A|B [name](https://invalid.test)')]
    result = protect_metadata('# Title\n\n## 核心方法\nBody', p, VerifiedMetadata())
    assert '<img' not in result and '|B' not in result.replace('\\|', '')
    assert '[name](' not in result


def test_page_only_source_changes_invalidate_checkpoint_prompts(tmp_path):
    from unittest.mock import Mock
    from paperloom.config import AppConfig
    from paperloom.reports.report_checkpoint import ReportCheckpoint, bind_report_checkpoint
    config = AppConfig(output_dir=str(tmp_path), profile_id='test')
    valid_report = (
        '# Paper\n\n## 研究问题与背景\n背景。\n\n## 核心方法\nBody\n\n'
        '## 实验设置\n设置。\n\n## 关键结果\n结果。\n\n## 局限性\n局限。'
    )
    llm = MockModel(chat=Mock(return_value=valid_report))
    generator = ReportGenerator(llm, config.llm)
    checkpoint = ReportCheckpoint(tmp_path, config, paper())
    with bind_report_checkpoint(checkpoint):
        generator.generate(paper(), VerifiedMetadata(), ParsedPaper(SOURCE, [SOURCE]), None)
        assert llm.chat.call_count == 2
        generator.generate(paper(), VerifiedMetadata(), ParsedPaper(SOURCE, [SOURCE]), None)
        assert llm.chat.call_count == 2
        # Parser Markdown is identical, but changed physical-page text must not
        # reuse a chunk response carrying IDs from the former page snapshot.
        generator.generate(paper(), VerifiedMetadata(), ParsedPaper(SOURCE, [SOURCE + ' changed']), None)
        assert llm.chat.call_count >= 3


def test_real_pdf_pipeline_persists_id_locations_for_comparison(tmp_path):
    import pymupdf as fitz
    from paperloom.config import AppConfig, PDFConfig
    from paperloom.sources.pdf_pipeline import PDFParser
    from paperloom.reports.report_builder import PaperReportBuilder
    from paperloom.utils import read_json
    from paperloom.reports.comparison import ComparisonService
    from paperloom.reports.report_attempt import ReportAttempt
    from paperloom.sources.source_spans import page_text_digest
    source = tmp_path / 'source.pdf'
    with fitz.open() as pdf:
        pdf.new_page().insert_text((50, 50), 'GPT-4o mini MSE 8526 on the vector editing benchmark.', fontsize=9)
        pdf.save(source)
    config = AppConfig(output_dir=str(tmp_path / 'run'), profile_id='test')
    config.pdf = PDFConfig(parser='pymupdf', use_docling_if_available=False)
    parser = PDFParser(config.pdf)
    import re
    def chat(system, user):
        if '[P1-S1]' in user:
            return '- 核心结果：MSE 8526 [[证据ID:P1-S1]]'
        key = re.search(r'Q1-[a-f0-9]{24}-\d+-\d+-\d+', user)[0]
        return (
            '# Paper\n\n## 研究问题与背景\n背景。\n\n## 核心方法\n方法。\n\n'
            f'## 实验设置\n设置。\n\n## 关键结果\nMSE 8526 [[证据ID:{key}]]\n\n## 局限性\n局限。'
        )
    llm = MockModel(chat=chat)
    clients = SimpleNamespace(llm=llm, reporter=ReportGenerator(llm, config.llm), parser=parser,
                              verifier=SimpleNamespace(verify=lambda p: VerifiedMetadata()),
                              arxiv_html=SimpleNamespace(fetch=lambda *a: []))
    papers = [paper(), paper()]
    papers[1].arxiv_id = '2502.19453'
    for p in papers:
        result = PaperReportBuilder(config, tmp_path, clients=clients).process_paper(p, tmp_path / 'run/2026-09-25', False, local_pdf=source)
        evidence = read_json(result.report_path.with_name('evidence.json'))
        assert evidence['citations'][0]['source_id'].startswith('Q1-')
        assert evidence['source_spans']['cited'] == 1
        # The page texts the citations were located in are kept with the report.
        kept = ReportAttempt(result.report_path.parent).page_texts()
        assert page_text_digest(kept.page_texts) == evidence['citations'][0]['text_sha256']
        assert kept.total_pages == 1 and '8526' in kept.page_texts[0]
    snapshot = ComparisonService(config, tmp_path, clients=SimpleNamespace(llm=None)).prepare(['2506.15903v1', '2502.19453v1'])
    for entry in snapshot['sources']:
        quotes = [q for q in entry['evidence'] if q['kind'] == 'quote']
        assert len(quotes) == 1 and quotes[0]['page'] == 1 and '8526' in quotes[0]['text']
        assert quotes[0]['source_id'].startswith('Q1-') and quotes[0]['start'] == 0
        assert len(quotes[0]['text_sha256']) == 64
