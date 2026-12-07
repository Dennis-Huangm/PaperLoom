from decimal import Decimal

from paperloom.reports.evidence import TOKEN
from paperloom.reports.tables.table_quality import (
    cells,
    label,
    normalize_table_separators,
    scalar,
    tables,
)


def test_cells_respects_code_spans_math_and_escaped_pipes():
    row = r"| Model | `a|b` | $x|y$ | foo\|bar |"
    parsed = [text for text, _, _ in cells(row)]
    assert parsed == ["Model", "`a|b`", "$x|y$", r"foo\|bar"]


def test_tables_skips_fenced_blocks_and_pads_short_rows():
    doc = (
        "```markdown\n| Ignored | Col |\n|---|---|\n| X | 1 |\n```\n\n"
        "| Model | A | B |\n|---|---|---|\n"
        "| **Category** |\n"
        "| Alpha | 91.2 | 88.0 |\n"
    )
    rows = list(tables(doc, TOKEN))
    assert len(rows) == 2
    assert [c[0] for c in rows[0]["cells"]] == ["**Category**", "", ""]
    assert [c[0] for c in rows[1]["cells"]] == ["Alpha", "91.2", "88.0"]


def test_normalize_table_separators_pads_short_separator_without_touching_data():
    doc = "| Model | A | B |\n|---|---|\n| Alpha | 1 | 2 |\n"
    fixed = normalize_table_separators(doc, TOKEN)
    assert "| --- | --- | --- |" in fixed
    assert "| Alpha | 1 | 2 |" in fixed


def test_label_and_scalar_normalize_reference_headers_and_numbers():
    assert label("**原文依据（证据ID）**") == "原文依据"
    assert scalar("91.2%") == (Decimal("91.2"), "%")
    assert scalar("not-a-number") is None
