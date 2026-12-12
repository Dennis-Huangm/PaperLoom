"""Independent review must not compromise ordinary delivery or evidence identity."""
import json
from types import SimpleNamespace

import pytest

from paperloom.config import LLMConfig
from paperloom.papers.models import Paper, ParsedPaper, VerifiedMetadata
from paperloom.reports.prose_review import ReviewInput, apply_review, review_input, review_prose
from paperloom.reports.report import ReportGenerator
from paperloom.reports.report_checkpoint import CheckpointWriteError
from paperloom.runtime.jobs.task_runtime import TaskCancelled
from paperloom.runtime.model_access.llm import ModelResponse
from paperloom.sources.source_spans import SourceMaterial

QUOTE = 'The main experiment used 95% confidence intervals.'
SECOND = 'The evaluation used 100 pairs and three models.'
PAGES = [QUOTE, SECOND]
PDF = ParsedPaper('\n'.join(PAGES), PAGES)
KEYS = list(SourceMaterial.build(PDF).anchor_map.values())
FIRST, OTHER = (f'[[证据ID:{key}]]' for key in KEYS)
FACT = '主实验 95%。' + FIRST + ' 100 对。' + OTHER
DRAFT = '## 关键结果\r\n已报告主实验。' + FIRST + '\r\n人工评估有 10 对。\r\n'
DATA = review_input(DRAFT, FACT, FACT, PDF)


def suggestion(**kwargs):
    return dict({'line': 2, 'op': 'append', 'text': '主实验采用 95% 区间。',
                 'sources': [{'id': 'E1', 'quote': QUOTE}]}, **kwargs)


def raw(*items):
    return json.dumps({'edits': items}, ensure_ascii=False)


def test_review_budget_counts_newlines_between_sources(monkeypatch):
    windows = {key: {'page': 1, 'quote': 'x' * (28000 - len('E1 p1 '))} for key in KEYS}
    monkeypatch.setattr('paperloom.reports.prose_review.source_spans', lambda *a, **kw: windows)
    assert list(review_input(DRAFT, FACT, FACT, PDF).sources) == ['E1']


def test_reversed_relative_gain_is_not_a_supported_decrease():
    quote = 'RecRSI improves Test NDCG@10 over Random-of-3 by 26.3% on CDs and 103.4% on Office'
    data = ReviewInput('', DATA.lines, {'E1': (KEYS[0], quote)})
    sources = [{'id': 'E1', 'quote': quote}]
    wrong = suggestion(text='随机选择分别比 RecRSI 低 26.3% 和 103.4%。', sources=sources)
    right = suggestion(text='RecRSI 相对随机选择分别提高 26.3% 和 103.4%。', sources=sources)
    assert apply_review(DRAFT, data, raw(wrong)).draft == DRAFT
    assert apply_review(DRAFT, data, raw(right)).applied == (2,)


def test_apply_disjoint_edits_preserving_offsets_and_validated_evidence():
    assert '95%→E1' in DATA.prompt
    corrected = suggestion(line=3, op='replace', old='10 对', text='100 对',
                           sources=[{'id': 'E2', 'quote': SECOND}])
    result = apply_review(DRAFT, DATA, raw(suggestion(), corrected))
    assert result.applied == (2, 3)
    assert result.draft == ('## 关键结果\r\n已报告主实验。' + FIRST + ' 主实验采用 95% 区间。'
                            + FIRST + '\r\n人工评估有 100 对。' + OTHER + '\r\n')
    cite = suggestion(op='cite', text='', sources=[{'id': 'E2', 'quote': SECOND}])
    assert apply_review(DRAFT, DATA, raw(cite)).draft == DRAFT.replace(FIRST, FIRST + OTHER)


def test_plain_replacement_with_separate_bold_phrase_preserves_formatting():
    edit = suggestion(line=2, op='replace', old='10 对', text='100 对',
                      sources=[{'id': 'E2', 'quote': SECOND}])
    for line in ('评估有 10 对。另有**三种模型**。', '**三种模型**，评估有 10 对。'):
        draft = '## 关键结果\n' + line
        data = review_input(draft, FACT, FACT, PDF)
        assert apply_review(draft, data, raw(edit)).draft == draft.replace('10 对', '100 对') + OTHER
    for line in ('评估有 **10 对**。', '评估有 **约 10 对样本**。', '评估有 10 对**样本**。',
                 '评估有 10 对。**未闭合', '评估有 10 对。*斜体*', '评估有 10 对。$x$ **模型**',
                 '评估有 10 对。[模型](paper.pdf)'):
        draft = '## 关键结果\n' + line
        data = review_input(draft, FACT, FACT, PDF)
        assert apply_review(draft, data, raw(edit)).draft == draft


def test_numeric_gaps_are_only_hints_and_distinct_quotes_can_share_one_id():
    draft = '## 关键结果\n评估用了 100 对。' + FIRST
    data = review_input(draft, FACT, FACT, PDF)
    assert 'L2 100→E2' in data.prompt
    assert apply_review(draft, data, raw()).draft == draft
    cite = suggestion(op='cite', text='', sources=[
        {'id': 'E2', 'quote': 'The evaluation used 100 pairs'},
        {'id': 'E2', 'quote': 'and three models.'}])
    assert apply_review(draft, data, raw(cite)).draft == draft + OTHER
    assert apply_review(draft, data, raw(suggestion(text='区间为 -95%。'))).draft == draft
    partial = suggestion(op='replace', old='10', text='95%')
    assert apply_review(draft, data, raw(partial)).draft == draft


@pytest.mark.parametrize('change', [
    dict(line=True), dict(line=1), dict(line=-1), dict(line=9), dict(op='flag'),
    dict(text='主实验为 99.8%。'), dict(text='增加 95% 。\n## 结论'),
    dict(text='伪造。[[表格:table-1]]。'), dict(text='[链接](file:///tmp)。'),
    dict(sources=[]), dict(sources=[{'id': 'E100', 'quote': QUOTE}]),
    dict(sources=[{'id': 'E2', 'quote': QUOTE}]), dict(sources=[{'id': 'E1', 'quote': '95%'}]),
    dict(op='replace', old=KEYS[0], text='证据'), dict(op='cite', text=''),
])
def test_invalid_suggestions_do_not_mutate_draft(change):
    result = apply_review(DRAFT, DATA, raw(suggestion(**change)))
    assert result.draft == DRAFT and result.pending and not result.applied


def test_conflicts_structural_blocks_stale_lines_and_unknown_material():
    draft = DRAFT + ('| 第一项 | 第二项 |\n~~~\n这里是代码。\n~~~\n'
                     ':::实验图组 3\n图组结论。\n:::\n[[表格:table-1]]\n'
                     '\\[\n公式行。\n\\]\n## 结论\n- 列表项。\n')
    data = review_input(draft, FACT, FACT, PDF)
    assert set(data.lines) == {2, 3}
    assert apply_review(draft, data, raw(suggestion(), suggestion())).draft == draft
    changed = draft.replace('已报告', '新写的')
    assert apply_review(changed, data, raw(suggestion())).draft == changed
    assert review_input(draft, FACT, '', PDF) is None
    assert review_input(draft, FACT, FACT, ParsedPaper('other', ['other'])) is None
    assert review_input(draft, '无底稿出处', FACT, PDF) is None


def test_independent_review_never_rewrites_on_failure_or_structural_rejection():
    for text, reason in [('bad', 'stop'), (raw(suggestion()), 'length'),
                         (raw(suggestion()), 'stop'), (raw(*[suggestion()]*9), 'stop')]:
        client = SimpleNamespace(complete=lambda req: ModelResponse(text, reason))
        assert review_prose(client, DRAFT, FACT, FACT, PDF, lambda _: False) == DRAFT

    def fail(request):
        raise TimeoutError()

    assert review_prose(SimpleNamespace(complete=fail), DRAFT, FACT, FACT, PDF, bool) == DRAFT


@pytest.mark.parametrize('error', [TaskCancelled, CheckpointWriteError])
def test_cancellation_and_storage_errors_propagate(error):
    def fail(request):
        raise error()

    with pytest.raises(error):
        review_prose(SimpleNamespace(complete=fail), DRAFT, FACT, FACT, PDF, bool)


@pytest.mark.parametrize('enabled', [True, False])
def test_real_compose_and_local_rewrite_use_one_optional_review(enabled):
    calls = []
    article = ('## 研究问题与背景\n## 核心方法\n## 实验设置\n## 关键结果\n'
               '研究者报告了主实验。' + FIRST + '\n## 局限性\n')

    def complete(request, **kwargs):
        calls.append(request.role)
        if request.role == 'extraction':
            return ModelResponse('主实验 95%。[[P1-S1]]', 'stop')
        if request.role == 'writing':
            return ModelResponse(article, 'stop')
        assert request.role == 'review' and request.json_mode and request.requires_stop
        assert request.cache_key == 'report-review' and not request.retry_on_error
        assert QUOTE in request.user and 'L5 ' in request.user
        return ModelResponse(raw(suggestion(line=5)), 'stop')

    paper = Paper.from_dict({'arxiv_id': 'test', 'title': 'Study'})
    client = SimpleNamespace(enabled=True, complete=complete, endpoint_identity=lambda role: 'test')
    generator = ReportGenerator(client, LLMConfig(report_review=enabled))
    report = generator.compose(paper, VerifiedMetadata(), PDF, [])
    assert calls == ['extraction', 'writing'] + (['review'] if enabled else [])
    assert ('主实验采用' in report.draft) is enabled
    assert '主实验采用' not in report.fact_draft
    calls.clear()
    revised = generator.rewrite_for_readability(report.fact_draft, paper, parsed=PDF)
    assert calls == ['writing'] + (['review'] if enabled else [])
    assert revised == report.draft
