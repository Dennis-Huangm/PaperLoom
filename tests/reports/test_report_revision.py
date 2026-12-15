from pathlib import Path
from types import SimpleNamespace

import pytest

from paperloom.config import AppConfig
from paperloom.papers.models import FigureCandidate, ParsedPaper, VerifiedMetadata
from paperloom.reports.report_figures import experiment_block
from paperloom.reports.report_revision import revise_report
from paperloom.utils import read_json, write_json
from tests.model_fakes import MockModel


@pytest.fixture
def saved(tmp_path):
    folder = tmp_path / '2026-11-01' / 'reports' / 'source'
    folder.mkdir(parents=True)
    paper = dict(arxiv_id='1312.6114', version=11, metadata_status='complete', title='Paper',
                 authors=[{'name': 'Author'}])
    write_json(folder / 'metadata.json', dict(paper=paper, verified=VerifiedMetadata(title='Paper').to_dict(),
                                             profile_id='original', report_quality='full'))
    (folder / 'report.html').write_text('original')
    figures = [FigureCandidate(folder / f'{n}.png', n, f'Figure {n}: source', role='experiment',
                               explanation=f'旧解读{n}', image_available=False) for n in (2, 3)]
    rows = [dict(page=f.page, caption=f.caption, explanation=f.explanation, filename=None) for f in figures]
    write_json(folder / 'experiment-figures.json', rows)
    report = ('# Paper\n\n## 关键结果\n\n' + '\n\n'.join(experiment_block(f, f.page) for f in figures)
              + '\n\n<!-- experiment-finding:2,3 -->\n\n旧结论\n\n<!-- /experiment-finding -->\n\n无关段落。')
    (folder / 'report.md').write_text(report, encoding='utf-8')
    return folder


def revise(folder, stage, clients=None, **options):
    root = folder.parents[2]
    return revise_report(root, AppConfig(), clients, '1312.6114v11',
                         (folder/'report.html').relative_to(root).as_posix(), stage,
                         '012345abcdef', '2026-11-02', **options)


def test_render_and_retry_do_not_access_clients_or_change_markdown(saved):
    path = revise(saved, 'render')
    assert path.read_bytes() == (saved/'report.md').read_bytes()
    assert path == revise(saved, 'render')
    assert 'revision-012345abcdef' in path.with_suffix('.html').read_text(encoding='utf-8')
    assert (saved/'report.html').read_text() == 'original'
    assert read_json(path.with_name('metadata.json'))['profile_id'] == 'original'


def test_figure_updates_one_reading_and_reviews_its_shared_finding(saved):
    calls = []
    def explain(n, paper, fig, parsed):
        calls.append(n)
        fig.explanation = '新的中文解读'
        fig.explanation_basis = 'text'
    def review(system, prompt):
        calls.append('cross')
        assert '旧解读2' in prompt and '新的中文解读' in prompt
        return 'REVIEW'
    clients = SimpleNamespace(reporter=SimpleNamespace(explain_figure=explain), llm=SimpleNamespace(chat=review))
    path = revise(saved, 'figure', clients, figure=3)
    result = path.read_text(encoding='utf-8')
    assert calls == [3, 'cross']
    assert '新的中文解读' in result and '旧解读2' in result and '旧解读3' not in result
    assert '跨图结论待复核' in result and '旧结论' not in result and result.endswith('无关段落。')
    assert read_json(path.with_name('experiment-figures.json'))[0] == read_json(saved/'experiment-figures.json')[0]


@pytest.mark.parametrize('cut', [False, True])
def test_figure_keeps_its_html_image_without_a_new_crop_unless_it_is_cut_short(saved, cut):
    # No paper.pdf here, so no new crop: the arXiv original must survive unless it is partial.
    import random
    import pymupdf
    png = pymupdf.Pixmap(pymupdf.csRGB, 32, 32, random.Random(3).randbytes(32 * 32 * 3), False).tobytes('png')
    (saved/'experiment-figure-03.png').write_bytes(png[: len(png) // 2] if cut else png)
    rows = read_json(saved/'experiment-figures.json')
    rows[1].update(filename='experiment-figure-03.png', source='html_figure')
    write_json(saved/'experiment-figures.json', rows)
    shown = []
    def explain(n, paper, fig, parsed):
        shown.append(fig.image_available)
        fig.explanation, fig.explanation_basis = '新的中文解读', 'visual'
    clients = SimpleNamespace(reporter=SimpleNamespace(explain_figure=explain),
                              llm=SimpleNamespace(chat=lambda system, prompt: 'KEEP'))
    path = revise(saved, 'figure', clients, figure=3)
    result = path.read_text(encoding='utf-8')
    assert shown == [not cut]
    assert read_json(path.with_name('experiment-figures.json'))[1]['image_available'] is (not cut)
    assert ('![论文实验图 Figure 3](experiment-figure-03.png)' in result) is (not cut)


def test_provider_error_during_shared_finding_check_still_publishes_the_reading(saved, monkeypatch):
    import httpx
    from openai import APIConnectionError
    warnings = []
    monkeypatch.setattr('paperloom.reports.report_revision.task_warning',
                        lambda component, message: warnings.append((component, message)))
    def explain(n, paper, fig, parsed):
        fig.explanation = '新的中文解读'
        fig.explanation_basis = 'text'
    def unavailable(system, prompt):
        raise APIConnectionError(request=httpx.Request('POST', 'https://model.invalid/v1/chat/completions'))
    clients = SimpleNamespace(reporter=SimpleNamespace(explain_figure=explain), llm=SimpleNamespace(chat=unavailable))
    result = revise(saved, 'figure', clients, figure=3).read_text(encoding='utf-8')
    assert '新的中文解读' in result and '跨图结论待复核' in result
    assert ('跨图结论', '核对未完成（APIConnectionError）。') in warnings


def test_failed_scoped_revision_does_not_publish_or_modify_source(saved):
    with pytest.raises(ValueError, match='实验图 8'):
        revise(saved, 'figure', object(), figure=8)
    assert list(saved.parents[2].glob('*/reports/*/metadata.json')) == [saved/'metadata.json']


def test_republish_uses_no_model_and_retains_source_page_links(saved):
    from paperloom.reports.tables import ReportTables
    (saved/'report-draft.md').write_text('# Paper\n\n## 关键结果\n\n[[实验图:figure-3]]', encoding='utf-8')
    write_json(saved/'tables.json', ReportTables(()).to_dict())
    text = revise(saved, 'publish').read_text(encoding='utf-8')
    assert text.count('旧解读3') == 1 and '[查看原文第 3 页](https://arxiv.org/pdf/1312.6114v11#page=3)' in text


PAGES = ['Front matter of the paper.',
         'Ablation: removing the memory module reduces accuracy by 7 points.',
         'Limitations: the method needs a fixed budget and fails on scanned inputs.']


def _current_reading(folder):
    """Save a PDF and return its page texts as the installed PyMuPDF reads them."""
    import pymupdf as fitz
    from paperloom.reports import report_revision
    with fitz.open() as doc:
        for text in PAGES:
            doc.new_page().insert_text((50, 50), text)
        doc.save(folder / 'paper.pdf')
    return report_revision._source_text(folder).page_texts


def _issued_for(folder, reading, pages, *, draft='report-draft.md'):
    """Save the attempt as before page texts were kept: its source IDs name ``reading``."""
    from paperloom.reports.report_citations import attach_citations
    from paperloom.reports.tables import ReportTables
    from paperloom.sources.source_spans import source_spans
    keys = {span['page']: key for key, span in source_spans(ParsedPaper('', reading)).items()}
    prose = '# Paper\n\n## 关键结果\n\n' + '\n\n'.join(f'第 {n} 页的结论。[[证据ID:{keys[n]}]]' for n in pages)
    (folder / draft).write_text(prose, encoding='utf-8')
    write_json(folder / 'tables.json', ReportTables(()).to_dict())
    write_json(folder / 'evidence.json', attach_citations(prose, ParsedPaper('', reading), pdf_available=True,
                                                          full_report=True)[1])
    write_json(folder / 'metadata.json', dict(read_json(folder / 'metadata.json'), parsed_pages=len(reading)))
    return keys


def _cited_pages(report):
    """Pages of the numbered source links (figure blocks link their pages without a number)."""
    import re
    return re.findall(r'\[\d+\]\(paper\.pdf#page=(\d+)', report.read_text(encoding='utf-8'))


def test_republish_moves_citations_issued_for_another_pymupdf_reading(saved, monkeypatch):
    from paperloom.reports.report_attempt import ReportAttempt
    from paperloom.sources.source_spans import page_text_digest
    current = _current_reading(saved)
    older = [page.replace(' ', '  ', 1) for page in current]  # e.g. an older version kept a second space
    keys = _issued_for(saved, older, (2, 3))
    original = (saved / 'report-draft.md').read_text(encoding='utf-8')
    warnings = []
    monkeypatch.setattr('paperloom.reports.report_revision.task_warning', lambda *args: warnings.append(args))
    revised = revise(saved, 'publish')
    assert _cited_pages(revised) == ['2', '3'] and not warnings
    digest = page_text_digest(current)[:24]
    evidence = read_json(revised.with_name('evidence.json'))
    assert evidence['validated_citations'] == 2 and evidence['rejected_citations'] == 0
    assert all(c['source_id'].startswith(f'Q1-{digest}-') for c in evidence['citations'])
    copy = ReportAttempt(revised.parent)
    assert copy.page_texts().page_texts == current
    assert keys[2] not in copy.draft() and f'Q1-{digest}-2-' in copy.draft()
    assert (saved / 'report-draft.md').read_text(encoding='utf-8') == original
    assert not (saved / 'page-texts.json').exists()


def test_republish_warns_about_citations_the_current_reading_cannot_locate(saved, monkeypatch):
    current = _current_reading(saved)
    older = current[:2] + [current[2].replace('scanned inputs', 'scanned or handwritten inputs')]
    _issued_for(saved, older, (2, 3))
    warnings = []
    monkeypatch.setattr('paperloom.reports.report_revision.task_warning', lambda *args: warnings.append(args))
    assert _cited_pages(revise(saved, 'publish')) == ['2']
    assert warnings == [('原文出处', 'PDF 文本与生成报告时的读取结果不同，1 条出处无法重新定位，修订版中已省略。')]


def test_republish_binds_to_the_saved_page_texts_without_reading_the_pdf(saved, monkeypatch):
    from paperloom.reports.report_attempt import ReportAttempt
    older = [page.replace(' ', '  ', 1) for page in _current_reading(saved)]
    keys = _issued_for(saved, older, (2,))
    ReportAttempt(saved).save_page_texts(ParsedPaper('', older, total_pages=3))
    monkeypatch.setattr('paperloom.reports.report_revision._source_text',
                        lambda *args, **kwargs: pytest.fail('read the PDF again'))
    revised = revise(saved, 'publish')
    assert [c['source_id'] for c in read_json(revised.with_name('evidence.json'))['citations']] == [keys[2]]
    assert ReportAttempt(revised.parent).page_texts().page_texts == older


def test_rewrite_hands_the_writer_ids_for_the_current_reading(saved):
    import re
    from paperloom.reports.report import ReportGenerator
    from paperloom.sources.source_spans import page_text_digest
    current = _current_reading(saved)
    keys = _issued_for(saved, [page.replace(' ', '  ', 1) for page in current], (2,), draft='report-fact-draft.md')
    digest = page_text_digest(current)[:24]

    def chat(system, user, **kwargs):
        assert keys[2] not in user
        token = re.search(rf'\[\[证据ID:Q1-{digest}-2-\d+-\d+\]\]', user)[0]
        return '# Paper\n\n## 核心方法\n加入记忆模块。\n\n## 关键结果\n去掉记忆后准确率下降。' + token

    revised = revise(saved, 'rewrite', SimpleNamespace(reporter=ReportGenerator(MockModel(chat=chat), AppConfig().llm)))
    assert _cited_pages(revised) == ['2']


def test_rebind_rewrites_every_saved_material_that_names_a_moved_id(tmp_path):
    import json
    from paperloom.reports.report_attempt import ReportAttempt
    from paperloom.reports.report_citations import attach_citations
    from paperloom.reports.tables import ReportTables
    from paperloom.sources.source_spans import page_text_digest, source_spans
    older = ParsedPaper('', ['Ablation:  removing the memory module reduces accuracy by 7 points.'])
    current = ParsedPaper('', ['Ablation: removing the memory module reduces accuracy by 7 points.'])
    key = next(iter(source_spans(older)))
    current_key = next(iter(source_spans(current)))  # e.g. issued by an earlier revision
    catalogue = ReportTables((), organization=({'notes': [f'消融结果 [[{key}]]']},)).to_dict()
    named = {'report-draft.md': f'结论。[[证据ID:{key}]] 另一处。[[证据ID:{current_key}]]',
             'report-fact-draft.md': f'事实。[[证据ID:{key}]]',
             'tables.json': json.dumps(catalogue, ensure_ascii=False)}
    for name, text in named.items():
        (tmp_path / name).write_text(text, encoding='utf-8')
    write_json(tmp_path / 'evidence.json',
               attach_citations(named['report-draft.md'], older, pdf_available=True, full_report=True)[1])
    attempt = ReportAttempt(tmp_path)
    assert attempt.rebind(current) == 0
    moved = f'Q1-{page_text_digest(current.page_texts)[:24]}-1-'
    rebound = {name: (tmp_path / name).read_text(encoding='utf-8') for name in named}
    assert all(key not in text and moved in text for text in rebound.values())
    assert current_key in rebound['report-draft.md']
    # The sealed catalogue is sealed again, so it still loads.
    assert moved in attempt.tables().organization[0]['notes'][0]
    assert attempt.rebind(current) == 0
    assert rebound == {name: (tmp_path / name).read_text(encoding='utf-8') for name in named}


def test_rebind_never_reseals_a_changed_table_catalogue(tmp_path):
    import json
    from paperloom.reports.report_attempt import ReportAttempt
    from paperloom.reports.report_citations import attach_citations
    from paperloom.reports.tables import ReportTables
    from paperloom.sources.source_spans import source_spans
    older = ParsedPaper('', ['Ablation:  removing the memory module reduces accuracy by 7 points.'])
    key = next(iter(source_spans(older)))
    catalogue = ReportTables((), organization=({'notes': [f'[[{key}]]']},)).to_dict()
    catalogue['organization'][0]['notes'].append('edited after it was sealed')
    (tmp_path / 'tables.json').write_text(json.dumps(catalogue), encoding='utf-8')
    write_json(tmp_path / 'evidence.json',
               attach_citations(f'[[证据ID:{key}]]', older, pdf_available=True, full_report=True)[1])
    with pytest.raises(ValueError, match='changed table catalogue'):
        ReportAttempt(tmp_path).rebind(ParsedPaper('', ['Ablation: removing the memory module reduces accuracy by 7 points.']))


def test_cancel_at_revision_commit_preserves_only_original(saved):
    from unittest.mock import Mock
    from paperloom.runtime.jobs.task_runtime import TaskCancelled, TaskHooks, bind_task_hooks

    hooks = TaskHooks(lambda *_: None, lambda *_: None, lambda: False, commit=Mock(side_effect=TaskCancelled))
    with bind_task_hooks(hooks), pytest.raises(TaskCancelled):
        revise(saved, 'render')
    assert list(saved.parents[2].glob('*/reports/*/metadata.json')) == [saved/'metadata.json']


def test_checked_reading_is_bound_to_image_caption_and_paper(saved):
    from paperloom.papers.models import Paper
    from paperloom.reports.report_checkpoint import fingerprint
    from paperloom.reports.reviewed_material import apply_figure_review, figure_review_signature, reviewed_material
    root = saved.parents[2]
    paper = Paper.from_dict(read_json(saved/'metadata.json')['paper'])
    img = saved/'plot.png'
    img.write_bytes(b'checked bytes')
    fig = FigureCandidate(img, 6, 'Figure 3: Test', role='experiment')
    reading = {'explanation': '已核对解读', 'signature': figure_review_signature(fig, '已核对解读')}
    path = root/'metadata-cache'/'reviews'/(fingerprint([paper.arxiv_id, paper.version])+'.json')
    write_json(path, dict(arxiv_id=paper.arxiv_id, version=paper.version, title=paper.title,
                          authors=['Author'], figures={'3': reading}))
    record = reviewed_material(root, paper)
    apply_figure_review(fig, record['figures'])
    assert fig.explanation == reading['explanation'] and fig.review_signature == reading['signature']
    paper.version += 1
    assert not reviewed_material(root, paper)
    img.write_bytes(b'changed')
    new = FigureCandidate(img, 6, fig.caption, role='experiment')
    apply_figure_review(new, record['figures'])
    assert not new.review_signature and not new.explanation


def test_metadata_update_marks_only_obsolete_body_claim(saved):
    d = read_json(saved/'metadata.json')
    d['verified']['doi'] = '10.1234/old'
    write_json(saved/'metadata.json', d)
    with (saved/'report.md').open('a', encoding='utf-8') as stream:
        stream.write('\n\n引用本研究的 DOI 为 10.1234/old。')
    v = VerifiedMetadata(title='Paper', doi='10.1234/new', sources=['Crossref'])
    path = revise(saved, 'metadata', SimpleNamespace(verifier=SimpleNamespace(verify=lambda p: v)))
    result = path.read_text(encoding='utf-8')
    assert r'10\.1234/new' in result and result.count('下段沿用旧记录') == 1 and '无关段落。' in result


def test_local_publication_review_preserves_more_precise_verified_fields():
    from paperloom.reports.reviewed_material import apply_publication_review
    current = VerifiedMetadata(venue='Conference', publication_date='2025-10-27', doi='10.1234/example')
    assert not apply_publication_review(current, {'venues': [], 'sources': []})
    assert apply_publication_review(current, {'venues': ['Conference'], 'sources': ['proceedings'], 'date': '2025'})
    assert (current.doi, current.publication_date) == ('10.1234/example', '2025-10-27')


def test_legacy_english_method_caption_is_collapsed_on_republication():
    from paperloom.reports.report_publication import finalize_report_structure
    cap = 'Figure 1: Original explanation in English.'
    fig = FigureCandidate(Path('method.png'), 1, cap, explanation=cap)
    output = finalize_report_structure('# Paper\n\n## 核心方法\n正文。', [fig])
    assert output.count(cap) == 1
    assert '中文解读暂不可用。' in output and f'<p>{cap}</p></details>' in output


def test_rewrite_revision_upgrades_legacy_draft_and_prefers_saved_fact_draft(saved):
    from paperloom.reports.tables import ReportTables

    note = '### Table 1: Scores\n\n| Model | Score |\n|---|---|\n| A | 91.2 |'
    catalogue = ReportTables.from_notes([note], [{'number': 1}])
    legacy_draft = '# Paper\n\n## 核心方法\n书面体原文转述。\n\n## 关键结果\n[[表格:table-1]]\n\n[[实验图:figure-3]]'
    (saved / 'report-draft.md').write_text(legacy_draft, encoding='utf-8')
    write_json(saved / 'tables.json', catalogue.to_dict())

    seen_inputs = []

    def rewrite_for_readability(fact_draft, paper, *, tables=None, figures=None, metadata=None, parsed=None):
        seen_inputs.append(fact_draft)
        return (
            '# Paper\n\n## 核心方法\n先建立直觉再看细节。\n\n'
            '## 关键结果\n[[表格:table-1]]\n\n[[实验图:figure-3]]\n\n'
            '## 论文速记卡\n- **核心做法**：示例。'
        )

    clients = SimpleNamespace(reporter=SimpleNamespace(rewrite_for_readability=rewrite_for_readability))
    revised_path = revise(saved, 'rewrite', clients)
    revised_text = revised_path.read_text(encoding='utf-8')
    revised_dir = revised_path.parent

    assert read_json(revised_dir / 'metadata.json')['report_delivery'] == 'readable'
    assert seen_inputs == [legacy_draft]
    assert '先建立直觉再看细节' in revised_text
    assert '## 论文速记卡' in revised_text
    assert '| A | 91.2 |' in revised_text
    assert revised_text.count('旧解读3') == 1
    assert (revised_dir / 'report-fact-draft.md').read_text(encoding='utf-8') == legacy_draft
    assert '先建立直觉再看细节' in (revised_dir / 'report-draft.md').read_text(encoding='utf-8')
    assert read_json(revised_dir / 'metadata.json')['revision_stage'] == 'rewrite'
    assert (saved / 'report-draft.md').read_text(encoding='utf-8') == legacy_draft

    # Re-rewriting a report that already has report-fact-draft.md reads the original fact draft, not the rewritten prose.
    seen_inputs.clear()
    second_path = revise_report(
        saved.parents[2],
        AppConfig(),
        clients,
        '1312.6114v11',
        (revised_dir / 'report.html').relative_to(saved.parents[2]).as_posix(),
        'rewrite',
        'abcdef012345',
        '2026-11-03',
    )
    assert seen_inputs == [legacy_draft]
    assert second_path.is_file()


def test_rewrite_revision_rejects_missing_draft_or_broken_rewrite(saved):
    from paperloom.reports.tables import ReportTables

    with pytest.raises(ValueError, match='底稿'):
        revise(saved, 'rewrite', SimpleNamespace(reporter=SimpleNamespace(rewrite_for_readability=lambda *a, **k: '')))

    (saved / 'report-draft.md').write_text('# Paper\n\n## 核心方法\n原方法。\n\n## 关键结果\n原结果。', encoding='utf-8')
    write_json(saved / 'tables.json', ReportTables(()).to_dict())
    bad_clients = SimpleNamespace(reporter=SimpleNamespace(rewrite_for_readability=lambda *a, **k: '# Paper\n\n## 一句话总结\n截断'))
    with pytest.raises(ValueError, match='不完整'):
        revise(saved, 'rewrite', bad_clients)
    assert list(saved.parents[2].glob('*/reports/*/metadata.json')) == [saved / 'metadata.json']


def test_web_reports_page_and_jobs_api_support_revision_stage(tmp_path):
    stage = "rewrite"
    from fastapi.testclient import TestClient
    from paperloom.runtime.jobs.job_requests import recovery_note
    from paperloom.web import create_app

    cfg = tmp_path / 'config.yaml'
    cfg.write_text('output_dir: run\n', encoding='utf-8')
    folder = tmp_path / 'run' / '2026-12-08' / 'reports' / 'sample'
    folder.mkdir(parents=True)
    paper = dict(arxiv_id='2610.09218', version=1, metadata_status='complete', title='RLDiscover',
                 authors=[{'name': 'Haoran Li'}])
    write_json(folder / 'metadata.json', dict(paper=paper, verified=VerifiedMetadata(title='RLDiscover').to_dict(),
                                             profile_id='', report_quality='full', report_delivery='fact_draft'))
    (folder / 'report.md').write_text('# RLDiscover\n\n## 核心方法\nBody', encoding='utf-8')
    (folder / 'report.html').write_text('<html></html>', encoding='utf-8')

    label = '精读改写'
    assert label in recovery_note('report', {'parameters': {'stage': stage}})
    from dataclasses import dataclass

    @dataclass
    class _Queued:
        id: str
        status: str
        detail: str

    captured = []
    with TestClient(create_app(cfg)) as client:
        page = client.get('/reports?direction=').text
        assert f'value="{stage}"' in page and label in page
        assert 'value="review"' not in page and '重新审读' not in page
        assert '事实底稿' in page and 'data-stage="rewrite"' in page
        app = client.app
        def _submit(detail, req, identity=''):
            captured.append(req)
            return _Queued(id='job-1', status='queued', detail=detail)
        app.state.jobs.submit_request = _submit
        resp = client.post(
            '/api/jobs/report',
            data={
                'arxiv_id': '2610.09218',
                'origin': 'report',
                'report_id': '2026-12-08/reports/sample/report.html',
                'stage': stage,
            },
        )
        assert resp.status_code == 202
        assert captured[0]['parameters']['stage'] == stage
        retired = client.post('/api/jobs/report', data={
            'arxiv_id': '2610.09218', 'origin': 'report', 'stage': 'review',
            'report_id': '2026-12-08/reports/sample/report.html',
        })
        assert retired.status_code == 400 and len(captured) == 1


def test_retry_failed_revision_applies_updated_output_limit(tmp_path, monkeypatch):
    stage = "rewrite"
    from paperloom.config import LLMConfig
    from paperloom.runtime.jobs.job_requests import capture_request
    from paperloom.runtime.jobs.manager import JobManager

    config = AppConfig(output_dir=str(tmp_path / 'run'), profile_id='alpha')
    config.llm.report_output_limit = 8192
    root = Path(config.output_dir)
    manager = JobManager(root)
    seen_limits = []
    monkeypatch.setattr(
        'paperloom.runtime.jobs.manager.recovery_runner',
        lambda req, _out, _cp: (lambda: seen_limits.append(req['config']['llm']['report_output_limit']) or root / 'ok.html'),
    )
    request = capture_request(
        'report', config, tmp_path,
        arxiv_id='2610.09218', stage=stage, report_id='2026-12-08/reports/sample/report.html',
        revision_id='012345abcdef', revision_date='2026-12-09',
    )
    try:
        failed = manager.submit('report', 'rewrite', lambda: (_ for _ in ()).throw(RuntimeError('truncated')),
                                request=request, profile_id='alpha')
        import time
        deadline = time.monotonic() + 5
        while manager.get(failed.id).status not in {'failed', 'succeeded'}:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        updated = LLMConfig(model='new-model', report_output_limit=65536,
                            request_timeout_seconds=250, short_request_timeout_seconds=120)
        retried = manager.retry(failed.id, 'alpha', llm=updated)
        deadline = time.monotonic() + 5
        while manager.get(retried.id).status not in {'failed', 'succeeded'}:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert seen_limits == [65536]
        assert retried.revision_stage == stage
        updated_llm = manager.requests[retried.id]['config']['llm']
        assert updated_llm['request_timeout_seconds'] == 250
        assert updated_llm['short_request_timeout_seconds'] == 120
    finally:
        manager.close()
        manager.executor.shutdown(wait=True)




def test_local_rewrite_can_cite_saved_pdf_and_upgrades_only_the_copy(saved):
    import pymupdf as fitz
    import re
    from paperloom.reports.report import ReportGenerator
    from paperloom.reports.tables import ReportTables

    metadata = read_json(saved / 'metadata.json')
    write_json(saved / 'metadata.json', dict(metadata, parsed_pages=2, report_delivery='fact_draft'))
    (saved / 'report-fact-draft.md').write_text('# Paper\n\n## 核心方法\n旧方法。', encoding='utf-8')
    write_json(saved / 'tables.json', ReportTables(()).to_dict())
    with fitz.open() as doc:
        for text in ['Front matter', 'Ablation: removing memory reduces accuracy by 7 points.',
                     'Limitations: omitted page outside the original scope.']:
            doc.new_page().insert_text((50, 50), text)
        doc.save(saved / 'paper.pdf')
    calls = []

    def chat(system, user, **kwargs):
        calls.append(user)
        assert 'removing memory' in user and 'omitted page' not in user
        token = re.search(r'\[\[证据ID:S1-[\da-f]+-2-\d+-\d+\]\]', user)[0]
        return '# Paper\n\n## 核心方法\n加入记忆模块。\n\n## 关键结果\n去掉记忆后准确率下降。' + token

    generator = ReportGenerator(MockModel(chat=chat), AppConfig().llm)
    revised = revise(saved, 'rewrite', SimpleNamespace(reporter=generator))
    assert len(calls) == 1 and 'paper.pdf#page=2' in revised.read_text(encoding='utf-8')
    assert read_json(revised.with_name('metadata.json'))['report_delivery'] == 'readable'
    assert read_json(saved / 'metadata.json')['report_delivery'] == 'fact_draft'


def test_interrupted_local_revision_reuses_completed_steps(saved, monkeypatch):
    stage = "rewrite"
    import pymupdf as fitz
    from paperloom.reports import report_revision
    from paperloom.reports.report import ReportGenerator
    from paperloom.reports.tables import ReportTables
    from paperloom.runtime.jobs.task_runtime import TaskHooks, bind_task_hooks
    from paperloom.runtime.model_access.llm import ModelResponse
    from paperloom.sources.source_spans import source_spans

    with fitz.open() as doc:
        doc.new_page().insert_text((50, 50), 'The main experiment used 95% confidence intervals.')
        doc.save(saved / 'paper.pdf')
    key = next(iter(source_spans(report_revision._source_text(saved))))
    article = f'## 核心方法\n主实验采用 95% 区间。[[证据ID:{key}]]'
    (saved / 'report-fact-draft.md').write_text(article, encoding='utf-8')
    write_json(saved / 'tables.json', ReportTables(()).to_dict())
    expected = ['writing']
    calls, state = [], {}

    def complete(request, **kwargs):
        calls.append(request.role)
        return ModelResponse(article, 'stop')

    def fail_save(*args, **kwargs):
        raise OSError('disk full')

    model = SimpleNamespace(enabled=True, complete=complete, endpoint_identity=lambda role: 'test')
    clients = SimpleNamespace(reporter=ReportGenerator(model, AppConfig().llm))
    hooks = TaskHooks(lambda *a: None, lambda *a: None, lambda: False, state.__setitem__)
    with bind_task_hooks(hooks):
        with monkeypatch.context() as patch:
            patch.setattr('paperloom.reports.report_attempt.save_report_files', fail_save)
            with pytest.raises(OSError, match='disk full'):
                revise(saved, stage, clients)
        assert calls == expected and 'report_progress' not in state
        assert revise(saved, stage, clients, resume=state['report_work']).is_file()
        assert calls == expected
