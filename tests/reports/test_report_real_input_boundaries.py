from paperloom.papers.models import ParsedPaper
from paperloom.reports.report_citations import attach_citations
from paperloom.sources.source_spans import source_table_inventory
from paperloom.reports.tables import ReportTables


def test_period_caption_inventory_ignores_inline_references():
    page = 'See Table 5. We compare methods below.\nTable 5. Error rates of ensembles\nTable 6: CIFAR results\n'
    inventory = source_table_inventory(ParsedPaper(page, [page]))
    assert [(i['number'], i['title']) for i in inventory] == [(5, 'Error rates of ensembles'), (6, 'CIFAR results')]


def test_malformed_reference_with_nested_brackets_and_pipes_cannot_erase_table():
    note = ('### Table 5: Error rates\n\n| method | error | 原文依据 |\n|---|---|---|\n'
            '| VGG [41] | 7.32 | [[证据ID:逐字复制:VGG [41] | 7.32]] |\n'
            '| ResNet | 3.57 | [[证据ID:unknown]] |')
    catalogue = ReportTables.from_notes([note], [])
    assert len(catalogue.tables) == 1
    rows = catalogue.tables[0].variants[0].rows
    assert [r.cells[:2] for r in rows] == [('VGG [41]', '7.32'), ('ResNet', '3.57')]
    rendered, _ = attach_citations(catalogue.render('## Results'), None, pdf_available=False, full_report=True)
    assert '| VGG [41] | 7.32 |' in rendered and '| ResNet | 3.57 |' in rendered
    assert '[[证据ID:' not in rendered


def test_unclosed_reference_cannot_swallow_prose_before_the_next_reference():
    text = 'Score 91.2 [[证据ID:broken]；temperature=0.8 and gain=42 [[证据ID:unknown]]'
    cleaned, _ = attach_citations(text, None, pdf_available=False, full_report=True)
    assert cleaned == text.removesuffix('[[证据ID:unknown]]')


def test_explicit_wide_and_long_dataset_axes_have_one_lossless_matrix():
    wide = ('### Table 9: Results\n| training data | Train A | Train A | Train B | Train B |\n'
            '|---|---|---|---|---|\n| test data | Val | Val | Test | Test |\n'
            '| mAP | @.5 | @.75 | @.5 | @.75 |\n| Model (X) | 41.5 | 21.2 | 53.3 | 32.2 |')
    long = ('### Table 9: Results\n| training data | test data | mAP @.5 | mAP @.75 |\n'
            '|---|---|---|---|\n| Train A | Val (Model, X) | 41.5 | 21.2 |\n'
            '| **Train B** | **Test** | | |\n| Model (X) | Test | 53.3 | 32.2 |')
    result = ReportTables.from_notes([wide, long], [])
    assert len(result.tables[0].variants) == 1
    assert '53.3' in result.render('## Results')
    for changed in (long.replace('32.2', '32.3'), long.replace('Train B', 'Train C'),
                    long.replace('mAP @.75', 'mAP @.8'), long.replace('| 53.3 | 32.2 |', '| | |')):
        assert len(ReportTables.from_notes([wide, changed], []).tables[0].variants) == 2


def test_model_scheme_header_alias_does_not_duplicate_identical_detection_results():
    note = '### Table 12: Results\n| 模型 / 方案 | val2 | test |\n|---|---|---|\n| A | 60.5 | 58.8 |'
    other = note.replace('模型 / 方案', '方法/模型')
    result = ReportTables.from_notes([note, other], [])
    assert len(result.tables[0].variants) == 1
    assert result.render('## Results').count('60.5') == 1
    assert len(ReportTables.from_notes([note, other.replace('58.8', '58.9')], []).tables[0].variants[0].rows) == 2


def test_layout_reconciliation_keeps_group_references_and_distinct_categories():
    from dataclasses import replace
    from paperloom.reports.tables.report_tables import TableVariant, TableRow, _reconcile_layouts
    wide = TableVariant('w', '', ('training data', 'Train A', 'Train A'), (
        TableRow('test', ('test data', 'Val', 'Val'), ''),
        TableRow('metric', ('mAP', '@.5', '@.75'), ''),
        TableRow('x', ('Model X', '41.5', '21.2'), ''),), ('wide note',))
    long = TableVariant('l', '', ('training data', 'test data', 'mAP @.5', 'mAP @.75', '原文依据'), (
        TableRow('group', ('Train A', 'Val', '', '', '[[证据ID:group-source]]'), ''),
        TableRow('x', ('Model X', 'Val', '41.5', '21.2', '[[证据ID:model-source]]'), ''),), ('long note',))
    for variants in ((wide, long), (long, wide)):
        result = _reconcile_layouts(variants)
        assert len(result) == 1
        assert 'group-source' in str(result[0].rows)
        assert 'model-source' in str(result[0].rows)
        assert set(result[0].context) == {'wide note', 'long note'}
    categorized = replace(long, rows=(long.rows[0], replace(long.rows[1], category='independent-condition')))
    assert len(_reconcile_layouts((wide, categorized))) == 2
    assert len(_reconcile_layouts((wide, replace(long, condition='seed=42')))) == 2


def test_merged_model_group_and_recovered_note_render_in_a_mixed_discussion_heading():
    note = ('### Table 1: Results\n| | Model | Score |\n|---|---|---|\n'
            '| Open | A | 1 |\n| | B | 2 |')
    catalogue = ReportTables.from_notes([note], [])
    report = catalogue.render('## Results\n\n### Discussion of Table 1\n\n'
                              '*(注：由于分片取回，主表中作缺失说明。)*\n\n[[表格:table-1]]')
    assert '| Open | A | 1 |' in report and '| Open | B | 2 |' in report
    assert 'Discussion of Table 1' in report and '由于分片取回' not in report
