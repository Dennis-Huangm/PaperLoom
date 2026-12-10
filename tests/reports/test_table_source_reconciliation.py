"""Conflicting extractions must not become additional experimental rows."""
from paperloom.reports.tables import ReportTables
import pytest


GOOD = '''### Table 3: Architecture variations

| Model | N | dff | PPL | BLEU | 原文依据 |
|---|---|---|---|---|---|
| base | 6 | 1024 | 4.92 | 25.8 | [[证据ID:p9-good]] |
| small | 2 | 512 | 6.11 | 23.7 | [[证据ID:p9-good]] |
| big | 6 | 4096 | 4.33 | 26.4 | [[证据ID:p9-good]] |
'''
BAD = GOOD.replace('1024', '2048').replace('p9-good', 'p9-bad')
@pytest.mark.parametrize('placement', ['before', 'after'])
@pytest.mark.parametrize('conflicting', [False, True])
def test_explicit_note_conditions_keep_independent_variants(placement, conflicting):
    def condition(note, split):
        text = f'Training split: {split}.\n\n'
        return note.replace('\n\n', '\n\n' + text, 1) if placement == 'before' else note + '\n' + text
    notes = [condition(GOOD, 'test'), condition(BAD if conflicting else GOOD, 'dev')]
    catalogue = ReportTables.from_notes(notes, [{'number': 3}])
    assert not catalogue.source_resolutions
    variants = catalogue.tables[0].variants
    assert len(variants) == 2
    assert all(len(v.rows) == 3 for v in variants)
    assert len({v.condition for v in variants}) == 2
    output = catalogue.render('## Results')
    assert output.count('| base |') == 2
    assert 'Training split: test.' in output and 'Training split: dev.' in output
    if conflicting:
        assert '2048' in output and '1024' in output
    assert catalogue.data_intact(output)


def test_conditions_between_sibling_matrices_belong_to_the_following_matrix():
    note = (GOOD.replace('\n\n', '\n\nTraining split: test.\n\n', 1)
            + '\nTraining split: dev.\n\n' + BAD.split('\n\n', 1)[1])
    catalogue = ReportTables.from_notes([note], [{'number': 3}])
    assert not catalogue.source_resolutions
    variants = {variant.condition: variant for variant in catalogue.tables[0].variants}
    assert set(variants) == {'Training split: test.', 'Training split: dev.'}
    assert variants['Training split: test.'].rows[0].cells[2] == '1024'
    assert variants['Training split: dev.'].rows[0].cells[2] == '2048'
