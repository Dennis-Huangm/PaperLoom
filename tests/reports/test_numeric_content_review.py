from paperloom.reports.report_citations import attach_citations
from paperloom.papers.models import ParsedPaper


def test_lookup_limits_preserve_caption_and_prose_without_warning_prefixes():
    report = ('# Paper\n\n## 关键结果\n\n### Table 5\n\n'
              '*结果为 5 次运行的均值 ± 标准差；指标越大越好。*\n\n'
              '| Model | Score |\n|---|---|\n| Alpha | 91.2 |\n\n'
              '方法采用对象检测，准确率为 81.3%，并维护对象状态。')
    output, evidence = attach_citations(report, ParsedPaper('', ['The results average five independent runs.']),
                                      pdf_available=True, full_report=True)
    assert report in output
    assert '**[待核对]**' not in output
    assert '实验数值待核对' not in output
    assert 'numeric_audit' not in evidence and 'publication_gate' not in evidence


def test_disagreeing_values_are_not_annotated_by_citation_binding():
    source = '| Model | Accuracy | Latency |\n|---|---|---|\n| Alpha | 91.2 | 10 |'
    report = ('## 关键结果\n\n| Model | Accuracy | Latency | 原文依据 |\n|---|---|---|---|\n'
              f'| Alpha | 99.9 | 10 | [[证据:{source}]] |')
    output, evidence = attach_citations(report, ParsedPaper(source, [source]),
                                      pdf_available=True, full_report=True)
    assert '| Alpha | 99.9 | 10 |' in output and '引用冲突' not in output
    assert 'numeric_audit' not in evidence and 'publication_gate' not in evidence
