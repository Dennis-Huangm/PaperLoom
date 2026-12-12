"""Small regression cases from the RecRSI v1 acceptance run (2610.39352)."""
from types import SimpleNamespace

from paperloom.papers.models import ParsedPaper
from paperloom.reports.report_figures import FigureCue
from paperloom.reports.synthesis import DOSSIER_MARKER, ReportSynthesis
from paperloom.sources.rewrite_excerpts import rewrite_excerpts
from paperloom.sources.source_spans import ID_TOKEN, exact_span, source_spans


def paper_text(*pages):
    return ParsedPaper('\n'.join(pages), list(pages))


def test_split_appendix_after_references_reopens_excerpts():
    parsed = paper_text('References\n[1] Ablation study of another algorithm.',
                        '[2] Smith. Implementation details from a different paper.',
                        'A\nLimitations\nLonger searches on larger datasets remain to be evaluated.',
                        'B\nImplementation Details\nThe reserved audit subset is not used.')
    text = rewrite_excerpts(parsed, '', '')
    assert 'Longer searches' in text and 'reserved audit' in text
    assert 'Smith' not in text and 'another algorithm' not in text


def test_float_sections_follow_discussion_not_caption_and_ignore_bibliography():
    from paperloom.sources.experiment_context import experiment_context

    context = experiment_context([
        '4.1 Experimental Setup\nFigure 3 . Quality and risk of the signals.\n'
        '4.3\n(RQ2) Comparing Selection Signals\nTheir candidate sets differ after the first round (Table 4, Figure 3):',
        '4.4\n(RQ3) Evolution Dynamics and Cost\nFinally, Figures 4 and 5 show how short trials change the course.',
        'References\n[1] Figure 3 shows results of a different model.',
        'E\nCase Study: Five Rounds on LastFM\nFigure 6 follows all four methods through the five rounds on LastFM.\n'
        'G\nEqual GPU-Budget Comparison\nTable 7 reports the paired bootstrap.',
        'Figure 6: Every round of every method on LastFM.\nFigure 60 shows a different result.',
    ])
    assert context.figures[3].section == context.tables[4].section == '4.3 (RQ2) Comparing Selection Signals'
    assert context.figures[4].section == context.figures[5].section == '4.4 (RQ3) Evolution Dynamics and Cost'
    assert context.figures[6].section == 'E Case Study: Five Rounds on LastFM'
    assert context.tables[7].section == 'G Equal GPU-Budget Comparison'


def test_writer_rebinds_old_inventory_and_drops_an_unoffered_but_locatable_id(monkeypatch):
    from paperloom.reports import synthesis
    from paperloom.papers.models import Paper

    parsed = paper_text('Front', 'E\nCase Study: Five Rounds on LastFM\nFigure 6 follows all methods through five rounds.')
    offered = next(iter(source_spans(parsed)))
    invented = 'Q' + offered[1:]
    assert exact_span(invented, parsed)
    old = DOSSIER_MARKER + '\n## 紧凑事实档案\n保存事实。\n\n## 实验图清单\n- Figure 6（G Equal GPU-Budget Comparison）：Figure 6\n'
    cue = FigureCue(6, 'experiment', 'Figure 6 . Every method after five rounds. Top: select NDCG.', 'G Equal GPU-Budget Comparison')
    warnings = []
    monkeypatch.setattr(synthesis, 'task_warning', lambda *args: warnings.append(args))
    def complete(req):
        assert 'G Equal GPU' not in req.user and 'E Case Study' in req.user
        assert 'Top: select NDCG.' in req.user and offered in req.user and invented not in req.user
        return SimpleNamespace(text='\n'.join('## ' + title for title in synthesis.REPORT_SECTION_ORDER[1:]) +
                               f'\n\n图6展示完整重训结果。该方法的轮次更少。[[证据ID:{invented}]] [[{offered}]]\n:::实验图组 6\n:::')
    result = ReportSynthesis(SimpleNamespace(complete=complete), workers=1).write_report(
        old, Paper('test', 'Example', [], '', [], '', None, None, '', ''), figure_cues=[cue], parsed=parsed)
    assert result.accepted and result.fact_draft == old and '轮次更少' in result.draft
    assert ID_TOKEN.findall(result.draft) == [offered]
    assert len(warnings) == 2


def test_same_page_appendix_does_not_expose_bibliography_or_cut_an_existing_id():
    parsed = paper_text('References\n[1] Smith (2020).\nA Survey of Algorithms\nProceedings of the conference.\n'
                        'A.1 Additional Results\nAblation shows that the second encoder is essential.')
    text = rewrite_excerpts(parsed, '', '')
    assert 'second encoder' in text and 'Smith' not in text and 'Survey' not in text
    key, = ID_TOKEN.findall(text)
    assert exact_span(key, parsed)['quote'] in text


def test_ambiguous_mentions_do_not_move_a_float_and_chinese_ids_are_exact():
    from paperloom.sources.experiment_context import experiment_context

    ctx = experiment_context(['3.1 First setting\nFigure 2 shows results.\n3.2 Second setting\nFigure 2 shows more.',
                              '4.2 模型消融\n图20显示基线对比，表3给出了相同的趋势。'])
    assert set(ctx.figures) == {20} and ctx.tables[3].section == '4.2 模型消融'


def test_prefer_uncovered_fraction_not_first_partial_intersection():
    from paperloom.sources.source_spans import page_text_digest

    parsed = paper_text('Algorithm A: a long explanation of the first encoder. ' * 3,
                        'Algorithm B: a long explanation of the other encoder. ' * 3)
    prefix = 'Q1-' + page_text_digest(parsed.page_texts)[:24]
    # B's overlapping quotes cover 70, not 120 characters. A's cover 100.
    fact = f'[[证据ID:{prefix}-1-0-100]][[证据ID:{prefix}-2-0-60]][[证据ID:{prefix}-2-10-70]]'
    text = rewrite_excerpts(parsed, fact, '', budget=245)
    assert 'Algorithm B' in text and 'Algorithm A' not in text


def test_scope_warnings_ignore_contrasts_negations_and_mixed_metrics():
    from paperloom.reports.experiment_scope import scope_warnings
    from paperloom.reports.tables import ReportTables
    from paperloom.sources.experiment_context import ExperimentContext

    cues = [FigureCue(3, 'experiment', 'Ablation: Test gain vs. worst select drop'),
            FigureCue(6, 'experiment', 'Every method after five rounds: select NDCG.')]
    tables = ReportTables.from_notes(['### Table 3: Equal budget of one GPU hour, Test results\n'
                                      '| item | score |\n|---|---|\n| x | 2 |'], [{'number': 3}])
    def check(text):
        return scope_warnings(text, cues, tables, ExperimentContext())

    assert len(check('图6中的Test结果更高。\n\n表3使用了固定五轮。\n\n图3是主实验。')) == 3
    assert check('Table 3 给出的是验证集结果。')
    assert not check('图6不能说明轮次更少。\n\n图6与表3的等时间预算不同。\n\n图3给出 Test 增益。')
    assert not check('图6报告 select 分数，并非测试集结果。\n\n表3为等 GPU 预算。')


def test_id_filter_expands_groups_without_repairing_changed_prefixes():
    from paperloom.reports.report_citations import filter_writer_ids

    key = next(iter(source_spans(paper_text('One sentence long enough to count as evidence.'))))
    offered = f'[[证据ID:{key}]]'
    text, dropped = filter_writer_ids(f'可读结论。[[证据ID:{key}], [证据ID:Q{key[1:]}]]', offered)
    assert dropped == 1 and text.strip() == '可读结论。' + offered
    text, dropped = filter_writer_ids(f'结论\\[[证据ID:fake]][[证据ID: {key} ]][[证据:自行拼接]]', offered)
    assert dropped == 2 and text == '结论' + offered
    legacy = '[[证据:已经提供的原文摘录]]'
    assert filter_writer_ids(legacy, legacy) == (legacy, 0)


def test_no_body_ids_warns_without_fabricating_a_link_or_retrying(monkeypatch):
    from paperloom.reports import synthesis
    from paperloom.papers.models import Paper

    warnings = []
    calls = []
    monkeypatch.setattr(synthesis, 'task_warning', lambda *args: warnings.append(args))
    parsed = paper_text('Source text long enough to match a canonical ID.')
    key = next(iter(source_spans(parsed)))
    def complete(req):
        calls.append(req)
        return SimpleNamespace(text='## 关键结果\n未带出处的结论。')

    result = ReportSynthesis(SimpleNamespace(complete=complete), workers=1).write_report(
        f'## 关键结果\n事实。[[证据ID:{key}]]', Paper('test', 'Example', [], '', [], '', None, None, '', ''), parsed=parsed)
    assert result.accepted and result.draft == '## 关键结果\n未带出处的结论。'
    assert len(calls) == 1 and len(warnings) == 1 and '证据 ID' in warnings[0][1]
