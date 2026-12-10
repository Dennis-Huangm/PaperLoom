from dataclasses import replace
import json

from paperloom.reports.tables import ReportTables
from paperloom.reports.tables.legacy_tables import validate_editorial


def sample():
    return ReportTables.from_notes(['### Table 3: Per-dimension MAE\n\nScores use a 1–5 scale.\n\n'
                                   '| Model | MAE |\n|---|---|\n| A | 0.9060 |'], [])


def proposal():
    return {'entries': [{'scope': 'title', 'text': '各维度的平均绝对误差（MAE）', 'sources': ['title']},
                        {'scope': 'v0', 'text': '评分采用 1–5 分量表。', 'sources': ['u1']}], 'omitted': []}


def test_editorial_rejects_missing_sources_changed_numbers_and_html():
    t = sample().tables[0]
    assert validate_editorial(t, proposal())
    for value in ['评分采用 1–7 分量表。', '<script>评分采用 1–5 分量表。</script>']:
        p = proposal(); p['entries'][1]['text'] = value
        assert not validate_editorial(t, p)
    p = proposal(); p['entries'].pop(); p['omitted'] = ['u1']
    assert not validate_editorial(t, p)


def test_wrong_direction_and_cross_variant_merges_are_rejected():
    from paperloom.reports.tables.legacy_tables import editorial_units
    table = sample().tables[0]
    v = table.variants[0]
    table = replace(table, variants=(replace(v, context=('MAE ↓ at 5 runs.',)),
                                      replace(v, id='other', context=('MAE ↑ at 7 runs.',))))
    p = {'entries': [
        {'scope':'title','text':'各维度 MAE','sources':['title']},
        {'scope':'v0','text':'MAE 越低越好，采用 5 次运行。','sources':['u1']},
        {'scope':'v1','text':'MAE 越高越好，采用 7 次运行。','sources':['u2']}], 'omitted':[]}
    assert validate_editorial(table,p)
    p['entries'][1]['text'] = 'MAE 越高越好，采用 5 次运行。'
    assert not validate_editorial(table,p)
    p['entries'][1] = {'scope':'v0','text':'MAE ↑ ↓，采用 5 和 7 次运行。','sources':['u1','u2']}
    p['entries'].pop()
    assert not validate_editorial(table,p)


def test_transcription_notes_are_auditable_but_not_shown_as_scientific_notes():
    from paperloom.reports.tables.legacy_tables import editorial_units
    table = sample().tables[0]
    table = replace(table, variants=(replace(table.variants[0], context=(
        '*注：Table 3 模型行中的命名与 Table 2 保持一致，仅 `Model-X` 在 Table 3 原文中多带连字符。*',
        '在此以文字标记说明；', 'Only held-out samples are evaluated.',)),))
    units = editorial_units(table)
    assert [u['omittable'] for u in units] == [False, True, True, True, False]
    assert 'Model-X' in str(table.variants[0].context)


def test_roman_task_numbers_and_plural_acronyms_allow_natural_translation():
    from paperloom.reports.tables.legacy_tables import _terms, editorial_units
    assert _terms('Part II SVGs') == _terms('任务 2 SVG')
    table = replace(sample().tables[0], caption='Table 3: Part II SVGs')
    assert editorial_units(table)[0]['protected'] == ['2', 'svg']


def test_equivalent_editorial_terms_preserve_versions_and_code_literals():
    from paperloom.reports.tables.legacy_tables import _terms
    assert _terms('Turn-3 DINOv2 DINOv3-based L1-based') == _terms('第 3 轮 DINO-v2 DINOv3 L1')
    assert _terms('DINOv2') != _terms('DINOv3')
    assert _terms('`Turn-3`') != _terms('第 3 轮')
    assert _terms('PDF 原表中包含 Technique 分组列') == _terms('原表中包含 Technique 分组列')
    assert 'pdf' in _terms('PDF 输入文件格式')


def test_source_partition_errors_are_specific_and_models_use_model_column():
    from paperloom.reports.tables.legacy_tables import editorial_errors
    table = sample().tables[0]
    p = proposal(); p['entries'].pop()
    assert any('u1' in error for error in editorial_errors(table, p))
    table = replace(table, variants=(replace(table.variants[0],
        headers=('Technique', 'Model', 'MAE'), column_roles=(),
        rows=(replace(table.variants[0].rows[0], cells=('Unknown', 'Alpha Model', '0.9')),),
        context=('Alpha Model uses a 1–5 scale.',)),))
    assert any('模型名称' in error for error in editorial_errors(table, proposal()))


def test_real_svgeval_source_notes_have_chinese_display_and_correct_ownership():
    from pathlib import Path
    from paperloom.reports.tables.legacy_tables import display_editorial
    stored = json.loads((Path(__file__).parents[1]/'fixtures/table-editorial-svgeval.json').read_text('utf-8'))
    catalogue = ReportTables.from_dict(stored)
    report = catalogue.render('## 关键结果')
    assert catalogue.data_intact(report)
    assert '连字符' not in report
    assert 'Representative rendered' not in report
    assert '在此以文字标记' not in report
    titles = []
    for table, editorial in zip(catalogue.tables, catalogue.editorials):
        caption, notes = display_editorial(table, editorial)
        titles.append(caption)
        if table.number == 4:
            assert '二元诊断' not in str(notes)
        assert '原文' in str(table.variants[0].context) or table.number == 2
    assert all(any('\u4e00' <= ch <= '\u9fff' for ch in title) for title in titles)
