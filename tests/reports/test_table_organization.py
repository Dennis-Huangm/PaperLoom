import json
from paperloom.reports.tables import ReportTables, organize_tables


def test_model_merges_semantic_duplicates_without_retyping_cells():
    matrix = '| Step | FID |\n|---|---|\n| 0 | 29.76 |'
    notes = [f'### Table 4: Refinement Nmax = 3\n\n{matrix}',
             f'### Table 4: 原文标题，三轮修正\n\n{matrix}']
    def chat(key, system, prompt):
        return json.dumps({'tables': [{'number': 4, 'caption': '迭代修正', 'variants': [
            {'schema': 'e1', 'condition': '', 'note': '从初稿开始迭代。', 'rows': [['e1-r1', 'e2-r1']]}]}]})
    result = organize_tables(notes, [{'number': 4}], None, chat)
    output = result.render('[[表格:table-4]]')
    assert output.count('| 0 | 29.76 |') == 1
    assert '迭代修正' in output and '从初稿开始迭代' in output
    restored = ReportTables.from_dict(result.to_dict())
    assert restored.render('[[表格:table-4]]') == output
    assert len(restored.organization[0]['extractions']) == 2


def test_model_text_is_not_reinterpreted_by_legacy_caption_rules():
    note = '### Table 1\n| A | B |\n|---|---|\n| x | 2 |'
    def chat(*args):
        return json.dumps({'tables': [{'number': 1, 'caption': '质量。成本与 N = 3', 'variants': [
            {'schema': 'e1', 'condition': '', 'note': '单位为秒。数值越低越好。', 'rows': [['e1-r1']]}]}]})
    output = organize_tables([note], [], None, chat).render('[[表格:table-1]]')
    assert '#### Table 1: 质量。成本与 N = 3\n' in output
    assert '**说明：** 单位为秒。数值越低越好。\n' in output


import pytest
from paperloom.runtime.jobs.task_runtime import TaskCancelled


@pytest.mark.parametrize('response', [RuntimeError('offline'), 'not json',
    '{"tables":[]}', '{"tables":[{"number":1,"caption":"结果","variants":[{"schema":"e1","condition":"","note":"","rows":[["missing"]]}]}]}'])
def test_failed_organization_keeps_readable_data_without_retry(response):
    calls = []
    def chat(*args):
        calls.append(args)
        if isinstance(response, Exception):
            raise response
        return response
    note = '### Table 1: 结果\n| Model | Score |\n|---|---|\n| A | 91.2 |'
    output = organize_tables([note], [], None, chat).render('[[表格:table-1]]')
    assert '| A | 91.2 |' in output
    assert len(calls) == 1
    assert '核查' not in output and '失败' not in output


def test_user_cancellation_is_not_swallowed():
    def chat(*args):
        raise TaskCancelled()
    with pytest.raises(TaskCancelled):
        organize_tables(['### Table 1\n| A | B |\n|---|---|\n| x | 2 |'], [], None, chat)


def test_model_retains_distinct_conditions_with_identical_numbers():
    matrix = '| Model | Score |\n|---|---|\n| A | 91.2 |'
    notes = [f'### Table 1\n\n数据集：{dataset}\n\n{matrix}' for dataset in ('甲', '乙')]
    def chat(*args):
        return json.dumps({'tables': [{'number': 1, 'caption': '两个数据集', 'variants': [
            {'schema': f'e{i}', 'condition': name, 'note': '', 'rows': [[f'e{i}-r1']]}
            for i, name in enumerate(('甲', '乙'), 1)]}]})
    result = organize_tables(notes, [], None, chat)
    output = result.render('[[表格:table-1]]')
    assert output.count('| A | 91.2 |') == 2
    assert '**实验条件：甲**' in output and '**实验条件：乙**' in output


def test_report_generation_uses_organized_tables_without_semantic_rule_import(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from paperloom.config import LLMConfig
    from paperloom.papers.models import Paper, ParsedPaper, VerifiedMetadata
    from paperloom.reports.report import ReportGenerator
    note = '### Table 1\n| Model | Score |\n|---|---|\n| A | 91.2 |'
    plan = {'tables': [{'number': 1, 'caption': '模型表现', 'variants': [
        {'schema': 'e1', 'condition': '', 'note': '分数越高越好。', 'rows': [['e1-r1', 'e2-r1']]}]}]}
    prose = (
        '# Paper\n\n## 研究问题与背景\n背景。\n\n## 核心方法\n方法。\n\n'
        '## 实验设置\n设置。\n\n## 关键结果\n\n精读分析。\n\n[[表格:table-1]]\n\n## 局限性\n局限。'
    )
    legacy = Mock(side_effect=AssertionError('Legacy semantic importer must not run'))
    monkeypatch.setattr(ReportTables, 'from_notes', legacy)
    # Multi-shard extraction with duplicate Table 1 triggers ADR 0008 LLM table organization.
    big_text = ('A' * 3000) + '\n\n' + ('B' * 3000)
    llm = SimpleNamespace(enabled=True, chat=Mock(side_effect=[note, note, json.dumps(plan), prose]))
    result = ReportGenerator(llm, LLMConfig(max_chunk_chars=4000, analysis_workers=1)).generate(
        Paper.from_dict({'arxiv_id': '2501.12345', 'title': 'Paper'}),
        VerifiedMetadata(), ParsedPaper(big_text, [big_text]), [])
    assert '模型表现' in result and '分数越高越好。' in result and '| A | 91.2 |' in result
    assert llm.chat.call_count == 4
    legacy.assert_not_called()


def test_organization_api_failure_is_a_single_outbound_attempt():
    from types import SimpleNamespace
    from unittest.mock import Mock
    from paperloom.config import LLMConfig
    from paperloom.runtime.model_access.llm import LLMClient
    from paperloom.reports.report import ReportGenerator
    client = Mock()
    client.with_options.return_value = client
    client.chat.completions.create.side_effect = RuntimeError('offline')
    llm = LLMClient.__new__(LLMClient)
    llm.config, llm.client = LLMConfig(), client
    generator = ReportGenerator(llm, llm.config)
    note = '### Table 1\n| A | B |\n|---|---|\n| x | 2 |'
    output = organize_tables([note], [], None, generator._chat).render('[[表格:table-1]]')
    assert '| x | 2 |' in output
    assert client.chat.completions.create.call_count == 1
    assert client.with_options.call_args.kwargs["max_retries"] == 0
    assert client.with_options.call_args.kwargs["timeout"].read == 180


def test_source_marker_in_header_never_leaks_internal_mask():
    note = '### Table 1\n| Model | Score [[证据ID:S1-test]] |\n|---|---|\n| A | 91.2 |'
    def chat(key, system, prompt):
        assert 'XXX' not in prompt
        return json.dumps({'tables': [{'number': 1, 'caption': '结果', 'variants': [
            {'schema': 'e1', 'condition': '', 'note': '', 'rows': [['e1-r1']]}]}]})
    result = organize_tables([note], [], None, chat)
    assert result.organization
    output = result.render('[[表格:table-1]]')
    assert 'XXX' not in output
    assert 'Score [[证据ID:S1-test]]' in output


def test_failed_organization_preserves_sibling_matrix_footnotes_and_conditions():
    note = ('### Table 2: Results\n\n数据集：甲\n\n'
            '| Model | Score |\n|---|---|\n| A | 1 |\n\n'
            '*甲实验只包含测试样本。*\n\n数据集：乙\n\n'
            '| Model | Score |\n|---|---|\n| A | 2 |\n\n'
            '*乙实验使用额外训练数据。*')
    def offline(*args):
        raise RuntimeError('offline')
    result = organize_tables([note], [{'number': 2}], None, offline)
    variants = result.tables[0].variants
    assert len(variants) == 2
    first = next(v for v in variants if v.rows[0].cells[1] == '1')
    second = next(v for v in variants if v.rows[0].cells[1] == '2')
    assert any('甲实验只包含测试样本' in note for note in first.context)
    assert not any('乙实验使用额外训练数据' in note for note in first.context)
    assert any('乙实验使用额外训练数据' in note for note in second.context)
    assert '数据集：甲' in first.condition and '数据集：乙' in second.condition


@pytest.mark.parametrize('edit', ['', 'different value', 'ambiguous source', 'unverified header', 'no full matrix'])
@pytest.mark.parametrize(('heading', 'headers'), [
    ('Table 2: Fragment', '| | | |'),
    ('6.2 Table 2（本片段可见部分；列名缺失）', '| | 待核对列1 | 待核对列2 |'),
    ('Table 2 / Table 3（片段数值行）', '| | 列1（待核对） | 列2（待核对） |'),
    ('Table 2 / Table 3', '| | First value | Second value |'),
    ('6.2 Table 2: Fragment', '| | 待核对列1 | Spatial |'),
])
def test_headerless_fragment_requires_a_unique_source_and_an_already_present_matrix(edit, heading, headers):
    from paperloom.papers.models import ParsedPaper
    from paperloom.sources.source_spans import source_table_inventory

    overall = '### Table 2: Overall\n\n| Model | Accuracy |\n|---|---|\n| Alpha | 71.9 |'
    full = ('### Table 3: By dimension\n\n| Model | MAE | Spatial |\n|---|---|---|\n'
            '| Alpha | 0.72 | 0.84 |\n| Beta | 0.68 | 0.81 |\n| Gamma | 0.59 | 0.73 |')
    fragment = (f'### {heading}\n\nMissing column names.\n\n{headers}\n'
                '|---|---|---|\n| eta | 0.68 | 0.81 |\n| Gamma | 0.59 | 0.73 |\n\n'
                'Fragment-only annotation.\n\n### Other results\n\nUnrelated prose.')
    pages = ['Table 2: Overall\nModel Accuracy\nAlpha 71.9',
             'Table 3: By dimension\nModel MAE Spatial\n'
             'Alpha 0.72 0.84\nBeta 0.68 0.81\nGamma 0.59 0.73']
    if edit == 'different value':
        fragment = fragment.replace('0.81', '0.82')
    if edit == 'ambiguous source':
        pages[0] += '\nBeta 0.68 0.81\nGamma 0.59 0.73'
    if edit == 'unverified header':
        full = full.replace('| MAE |', '| Unknown metric |')
    if edit == 'no full matrix':
        full = ''
    notes = [overall, full, fragment]
    parsed = ParsedPaper('', pages)
    prompts = []

    def offline(key, system, prompt):
        prompts.append(prompt)
        raise RuntimeError('offline')

    result = organize_tables(notes, source_table_inventory(parsed), parsed, offline)
    report = result.render('[[表格:table-2]]\n\n[[表格:table-3]]')
    if edit or 'Spatial' in headers:
        assert len(result.tables[0].variants) == 2
        assert not result.source_resolutions
    else:
        assert len(result.tables[0].variants) == 1
        assert '| Beta | 0.68 | 0.81 |' in report
        assert '| eta |' not in report and 'Fragment-only annotation' not in report
        assert 'Fragment-only annotation' not in prompts[0]
        synthesis = '\n'.join(result.synthesis_notes(notes))
        assert 'Fragment-only annotation' not in synthesis
        assert 'Unrelated prose.' in synthesis
        assert ReportTables.from_dict(result.to_dict()).source_resolutions == result.source_resolutions


def test_checkpoint_write_failure_escapes_optional_organization():
    from paperloom.reports.report_checkpoint import CheckpointWriteError
    def fail(*args):
        raise CheckpointWriteError('disk full')
    with pytest.raises(CheckpointWriteError):
        organize_tables(['### Table 1\n| A | B |\n|---|---|\n| x | 2 |'], [], None, fail)


def test_table_organization_prompt_is_compact_and_places_rules_in_system_and_tail():
    from paperloom.papers.models import ParsedPaper

    unrelated_prose = '无关背景段落。' * 1500
    note = (
        f'## 引言\n\n{unrelated_prose}\n\n'
        '### Table 2: Main results\n\n'
        '实验条件：标准测试集。\n\n'
        '| Model | Score |\n|---|---|\n| Alpha | 91.2 |\n\n'
        '*注：分数越高越好。*\n'
    )
    huge_page = ('Unrelated filler text. ' * 400) + 'Table 2: Main results\nAlpha 91.2\n' + ('Trailing filler. ' * 400)
    parsed = ParsedPaper(huge_page, [huge_page])
    captured = {}

    def chat(key, system, prompt):
        captured['system'] = system
        captured['prompt'] = prompt
        return json.dumps({'tables': [{'number': 2, 'caption': '主结果', 'variants': [
            {'schema': 'e1', 'condition': '标准测试集', 'note': '分数越高越好。', 'rows': [['e1-r1']]}]}]})

    result = organize_tables([note], [{'number': 2, 'page': 1, 'title': 'Main results'}], parsed, chat)
    assert '"tables"' in captured['system']
    assert captured['prompt'].rstrip().endswith('不要输出任何额外说明或提问。')
    assert '无关背景段落' not in captured['prompt']
    assert '实验条件：标准测试集' in captured['prompt']
    assert '分数越高越好' in captured['prompt']
    assert 'Table 2: Main results' in captured['prompt']
    assert len(captured['prompt']) < 6000
    assert result.organization[0]['notes'] == [note]
