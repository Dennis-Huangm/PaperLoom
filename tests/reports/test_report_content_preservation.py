from types import SimpleNamespace

from paperloom.config import LLMConfig
from paperloom.papers.models import Paper, ParsedPaper, VerifiedMetadata
from paperloom.reports.report_citations import attach_citations
from paperloom.reports.report import ReportGenerator
from paperloom.reports.tables.table_markdown import normalize_table_titles
from paperloom.sources.source_spans import source_spans


def test_neutral_table_heading_does_not_certify_completeness():
    report = ('## 关键结果\n\n### Table 5（部分摘录）\n\n'
              '| Model | Score |\n|---|---|\n| A | 1 |\n\n'
              '### 主实验（Table 2 部分数据重现）\n\n说明。')
    normalized = normalize_table_titles(report)
    assert '### Table 5\n' in normalized
    assert '### 主实验（Table 2）' in normalized
    assert '| A | 1 |' in normalized
    assert normalize_table_titles(normalized) == normalized
    _, evidence = attach_citations(normalized, ParsedPaper('Table 5: Results', ['Table 5: Results']),
                                 pdf_available=True, full_report=True)
    assert 'numeric_audit' not in evidence and 'publication_gate' not in evidence


def test_generator_preserves_extracted_table_when_final_model_omits_it():
    source = 'Table 3: Results\n| Model | Score |\n|---|---|\n| Alpha | 91.2 |\n| Beta | 87.1 |'
    parsed = ParsedPaper(source, [source])
    key = next(iter(source_spans(parsed)))
    note = ('### Table 3 主结果\n\n| Model | Score | 依据 |\n|---|---|---|\n'
            f'| Alpha | 91.2 | [[证据ID:{key}]] |\n| Beta | 87.1 | [[证据ID:{key}]] |')
    llm = SimpleNamespace(enabled=True, chat=lambda system, prompt:
                          note if '这是论文第' in prompt else '# Paper\n\n## 关键结果\n表现良好。')
    report = ReportGenerator(llm, LLMConfig()).generate(
        Paper.from_dict({'arxiv_id': '2501.00001', 'title': 'Paper'}), VerifiedMetadata(title='Paper'), parsed, None)
    assert '| Beta | 87.1 |' in report
    published, evidence = attach_citations(report, parsed, pdf_available=True, full_report=True)
    assert '| Beta | 87.1 |' in published
    assert 'numeric_audit' not in evidence and 'publication_gate' not in evidence


def test_missing_numeric_citation_keeps_explanation_with_explicit_uncertainty():
    source = 'The model is evaluated with accuracy on the benchmark.'
    claim = '方法采用逐对象检测，能区分编辑失败原因。准确率为 81.3%，并维护对象状态。'
    report, evidence = attach_citations('# Test\n\n## 关键结果\n\n' + claim,
                                      ParsedPaper(source, [source]), pdf_available=True, full_report=True)
    assert claim in report
    assert 'numeric_audit' not in evidence and 'publication_gate' not in evidence


def test_numeric_summary_is_published_without_review():
    source = 'The paper studies object-based evaluation of editing.'
    report, evidence = attach_citations(
        '# Test\n\n## 一句话总结\n\n该方法达到 91.2% 的准确率。\n\n## 关键结果\n\n定性结果。',
        ParsedPaper(source, [source]), pdf_available=True, full_report=True)
    assert '该方法达到 91.2%' in report and '**[待核对]**' not in report
    assert 'numeric_audit' not in evidence and 'publication_gate' not in evidence


def test_markdown_table_is_not_treated_as_proof_of_pdf_completeness():
    report = '## 关键结果\n\n### Table 3 主结果\n\n| Model | Score |\n|---|---|\n| A | 91.2 |'
    source = 'Table 3: Main results\nModel A 91.2'
    _, evidence = attach_citations(report, ParsedPaper(source, [source]),
                                  pdf_available=True, full_report=True)
    assert 'numeric_audit' not in evidence and 'publication_gate' not in evidence


def test_missing_table_citation_keeps_cells_without_flags():
    report = '# Test\n\n## 关键结果\n\n| Model | Score |\n|---|---|\n| Alpha | 91.2 |'
    output, evidence = attach_citations(report, ParsedPaper('', ['Table 1: Results']),
                                      pdf_available=True, full_report=True)
    assert '| Alpha | 91.2 |' in output and '待核对' not in output
    assert 'numeric_audit' not in evidence and 'publication_gate' not in evidence
