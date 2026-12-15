"""Freeze extracted tables before synthesis and render each source table once.

Legacy Markdown extraction is an ingestion adapter only. Prose synthesis and
citation repair never supply, merge or edit the catalogue's experimental cells.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import hashlib
import json
import re
import unicodedata

from ..report_citations import TOKEN
from .legacy_tables import display_annotations, display_editorial, read_display_choices
from .placement import destination
from .table_markdown import (
    NUMBERED_HEADING, SOURCE_HEADERS as _SOURCE, SOURCE_LINK as _LINK,
    cell_key as _cell_value, clean_recovered_model_notes, column_key as _column,
    column_role, label, markdown_lines, mask_quotes, note_extractions, section_headings as _headings,
    table_blocks as _blocks, text_key as _value,
)


TABLE_SLOT = re.compile(r'(?m)^[ \t]*\[\[表格:(table-\d+)(?:\|(展开|折叠))?\]\][ \t]*\r?$')
MANAGED_TABLE_BLOCK = re.compile(r'<!-- paperloom-table:(table-\d+):start -->\n.*?\n<!-- paperloom-table:\1:end -->', re.S)


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _sealed_payload(data):
    """A saved catalogue without its seal, refused unless the seal still matches."""
    payload = {k: v for k, v in data.items() if k != 'sha256'}
    if data.get('sha256') != _digest(payload):
        raise ValueError('Invalid or changed table catalogue')
    return payload


def _table_context(paragraphs):
    """Retain table notes; extraction analysis belongs to synthesis prose.

    Legacy notes may append a labelled analysis and its bullet list to a
    matrix. It remains in synthesis_notes, but is not a table footnote to
    display again alongside the model's body analysis.
    """
    analysis = False
    retained = []
    for paragraph in paragraphs:
        heading = re.fullmatch(r'\*\*([^\n]+?)\*\*\s*[：:]?', paragraph.splitlines()[0])
        if heading and re.search(r'(?:结果|结论|观察|趋势).*(?:归纳|总结|分析)|主要发现', heading[1]):
            analysis = True
            continue
        if analysis and re.match(r'(?:[-+*]\s+|\d+[.)]\s+)', paragraph):
            continue
        analysis = False
        retained.append(paragraph)
    return tuple(retained)


def _sub_directives(pattern, replace, text):
    """Only interpret directives outside fenced examples and source quotes."""
    masked = mask_quotes(text)
    fenced = [(offset, offset + len(line)) for offset, line, protected in markdown_lines(masked) if protected]
    parts, cursor = [], 0
    for match in pattern.finditer(masked):
        if any(a <= match.start() < b for a, b in fenced):
            continue
        original = pattern.match(text, match.start())
        parts.extend([text[cursor:match.start()], replace(original)])
        cursor = match.end()
    parts.append(text[cursor:])
    return ''.join(parts)


@dataclass(frozen=True)
class TableRow:
    id: str
    cells: tuple[str, ...]
    category: str
    group_heading: bool = False


@dataclass(frozen=True)
class TableVariant:
    id: str
    condition: str
    headers: tuple[str, ...]
    rows: tuple[TableRow, ...]
    context: tuple[str, ...]
    column_roles: tuple[str, ...] = ()

    def __post_init__(self):
        roles = tuple(column_role(h) for h in self.headers)
        if self.column_roles and self.column_roles != roles:
            raise ValueError('Column roles disagree with source headers')
        object.__setattr__(self, 'column_roles', roles)


def _matrix_lines(variant):
    yield '| ' + ' | '.join(variant.headers) + ' |'
    yield '| ' + ' | '.join(['---'] * len(variant.headers)) + ' |'
    for row in variant.rows:
        yield '| ' + ' | '.join(row.cells) + ' |'


def _name(value):
    text = unicodedata.normalize('NFKC', _value(value)).casefold()
    return ' '.join(re.sub(r'[(),]', ' ', text).split())


def _equivalent_rows(wide, long):
    wi = [i for i, role in enumerate(wide.column_roles) if role == 'data']
    li = [i for i, role in enumerate(long.column_roles) if role == 'data']
    if (wide.condition != long.condition or len(wi) < 3 or len(wide.rows) < 3
            or any(row.category or row.group_heading for v in (wide, long) for row in v.rows)
            or _column(wide.headers[wi[0]]) != 'trainingdata'
            or _column(wide.rows[0].cells[wi[0]]) != 'testdata'
            or len(set(wide.headers[i] for i in wi[1:])) == len(wi) - 1):
        return None
    if [_column(long.headers[i]) for i in li[:2]] != ['trainingdata', 'testdata']:
        return None
    metric = wide.rows[1].cells[wi[0]]
    axes = [(_name(wide.headers[i]), _name(wide.rows[0].cells[i]),
             _column(metric + ' ' + wide.rows[1].cells[i])) for i in wi[1:]]
    if len(set(axes)) != len(axes):
        return None
    metrics = [_column(long.headers[i]) for i in li[2:]]
    if len(set(metrics)) != len(metrics) or set(metrics) != {a[2] for a in axes}:
        return None
    groups = set((a, b) for a, b, _ in axes)
    methods = {_name(row.cells[wi[0]]): index for index, row in enumerate(wide.rows[2:], 2)}
    if len(methods) != len(wide.rows) - 2:
        return None
    expected, required = {}, set()
    for method, index in methods.items():
        for i, axis in zip(wi[1:], axes):
            key = (method, *axis)
            expected[key] = _cell_value(wide.rows[index].cells[i], wide.headers[i])
            if expected[key] != '-':
                required.add(key)
    covered, row_mapping, active_group = set(), [], None
    for row in long.rows:
        first, second = (_name(row.cells[i]) for i in li[:2])
        values = [_cell_value(row.cells[i], long.headers[i]) for i in li[2:]]
        if (first, second) in groups and all(v == '-' for v in values):
            active_group = first, second
            row_mapping.append((0, row))  # sources for the explicit dataset axes
            continue
        candidates = []
        for train, test in groups:
            for method in methods:
                # Explicit long-form axes, or an explicit group row followed
                # by methods. Parentheses/commas only wrap the method label.
                inline = first == train and second == test + ' ' + method
                grouped = active_group == (train, test) and first == method and second == test
                if inline or grouped:
                    candidates.append((method, train, test))
        if len(candidates) != 1:
            return None
        identity = candidates[0]
        for m, value in zip(metrics, values):
            key = (*identity, m)
            if key not in expected or expected[key] != value:
                return None
            if value != '-':
                covered.add(key)
        row_mapping.append((methods[identity[0]], row))
    return row_mapping if covered == required else None


def _reconcile_layouts(variants):
    retained = list(variants)
    for index in range(len(retained)):
        if retained[index] is None:
            continue
        for other in range(len(retained)):
            if index == other or retained[other] is None:
                continue
            wide, long = retained[index], retained[other]
            mapping = _equivalent_rows(wide, long)
            if mapping is None:
                continue
            headers = wide.headers
            ref = next((i for i, role in enumerate(wide.column_roles) if role == 'reference'), None)
            long_refs = [i for i, role in enumerate(long.column_roles) if role == 'reference']
            if long_refs and ref is None:
                ref = len(headers)
                headers += ('原文依据',)
            rows = [replace(r, cells=r.cells + ('',) * (len(headers) - len(r.cells))) for r in wide.rows]
            if ref is not None:
                for target, source in mapping:
                    cells = list(rows[target].cells)
                    cells[ref] = ' '.join(dict.fromkeys([cells[ref], *(source.cells[i] for i in long_refs)])).strip()
                    rows[target] = replace(rows[target], cells=tuple(cells))
            retained[index] = replace(wide, headers=headers, column_roles=(), rows=tuple(rows),
                                      context=tuple(dict.fromkeys(wide.context + long.context)))
            retained[other] = None
    return tuple(v for v in retained if v is not None)


def _coalesce_duplicate_variants(variants):
    """Collapse identical matrices with known multilevel-header typography.

    Only these layout labels are interchangeable with omitted group labels.
    Dataset/split names, units, directions, conditions and every data cell
    remain part of the identity. Prefer the full header; retain both sources.
    """
    grouped = re.compile(r'^(?:Hyperparams|Hyperparameters|Dev Set Accuracy)\s+', re.I)

    def key(variant):
        indices = [i for i, h in enumerate(variant.headers) if label(h) not in _SOURCE]
        headers = tuple(_column(grouped.sub('', variant.headers[i])) for i in indices)
        values = tuple((row.category, row.group_heading,
                        tuple(_cell_value(row.cells[i], variant.headers[i]) for i in indices))
                       for row in variant.rows)
        return variant.condition, headers, values

    combined = {}
    for variant in variants:
        identity = key(variant)
        previous = combined.get(identity)
        if previous is None:
            combined[identity] = variant
            continue
        base = max((previous, variant), key=lambda v: sum(map(len, v.headers)))
        headers = base.headers
        source_index = next((i for i, h in enumerate(headers) if label(h) in _SOURCE), None)
        has_sources = any(label(h) in _SOURCE for v in (previous, variant) for h in v.headers)
        if source_index is None and has_sources:
            source_index = len(headers)
            headers += ('原文依据',)
        rows = []
        for position, row in enumerate(base.rows):
            cells = list(row.cells)
            if source_index is not None:
                sources = dict.fromkeys(v.rows[position].cells[i] for v in (previous, variant)
                                        for i, h in enumerate(v.headers)
                                        if label(h) in _SOURCE and v.rows[position].cells[i])
                cells += [''] * (len(headers) - len(cells))
                cells[source_index] = ' '.join(sources)
            rows.append(replace(row, cells=tuple(cells)))
        combined[identity] = replace(base, headers=headers, rows=tuple(rows), column_roles=(),
                                     context=tuple(dict.fromkeys(previous.context + variant.context)))
    return _reconcile_layouts(tuple(combined.values()))


def _merge_note_variants(variants):
    """Join partial extractions with the same schema and explicit condition."""
    combined = {}
    for variant in variants:
        indices = [i for i, role in enumerate(variant.column_roles) if role == 'data']
        columns = tuple(_column(variant.headers[i]) for i in indices)
        unique = len(set(columns)) == len(columns)
        key = variant.condition, tuple(sorted(columns)) if unique else columns
        previous = combined.get(key)
        if previous is None:
            previous = replace(variant, rows=(), context=())
        headers = previous.headers
        if any(role == 'reference' for role in variant.column_roles) and not any(
                role == 'reference' for role in previous.column_roles):
            headers += ('原文依据',)
        merged = []
        seen = {}
        active_heading = None
        for current in (previous, variant):
            current_indices = [i for i, role in enumerate(current.column_roles) if role == 'data']
            pending_heading = None
            for row in current.rows:
                refs = [value for value, role in zip(row.cells, current.column_roles) if role == 'reference' and value]
                mapping = {_column(h): value for h, value, role in zip(current.headers, row.cells, current.column_roles)
                           if role == 'data'}
                data_values = iter(row.cells[i] for i in current_indices)
                values = tuple(' '.join(refs) if column_role(h) == 'reference' else
                               mapping[_column(h)] if unique else next(data_values) for h in headers)
                if row.group_heading:
                    # Emit a heading only when its group contributes a row.
                    # Reopened groups need their heading even after deduplication.
                    pending_heading = replace(row, cells=values)
                    continue
                data = [(_column(current.headers[i]), _cell_value(row.cells[i], current.headers[i]))
                        for i in current_indices]
                # Evidence inside data cells cannot be moved into a reference
                # column. Keep distinct supporting extracts as separate rows.
                inline_sources = sorted({match[0] for i in current_indices
                                         for pattern in (TOKEN, _LINK)
                                         for match in pattern.finditer(row.cells[i])})
                identity = _digest([row.category, row.group_heading, sorted(data) if unique else data,
                                    inline_sources])
                if identity in seen:
                    index = seen[identity]
                    if refs:
                        cells = list(merged[index].cells)
                        ref_index = next(i for i, h in enumerate(headers) if column_role(h) == 'reference')
                        cells[ref_index] = ' '.join(dict.fromkeys([cells[ref_index], *refs])).strip()
                        merged[index] = replace(merged[index], cells=tuple(cells))
                    continue
                if pending_heading is not None and pending_heading.cells != active_heading:
                    merged.append(pending_heading)
                    active_heading = pending_heading.cells
                pending_heading = None
                seen[identity] = len(merged)
                merged.append(replace(row, cells=values))
        combined[key] = replace(previous, headers=headers, column_roles=(), rows=tuple(merged),
                                context=tuple(dict.fromkeys(previous.context + variant.context)))
    return tuple(combined.values())


@dataclass(frozen=True)
class SourceTable:
    id: str
    number: int
    caption: str
    source_page: int | None
    variants: tuple[TableVariant, ...]


def apply_source_resolutions(notes, resolutions):
    result = list(notes)
    for resolution in resolutions:
        for edit in resolution['edits']:
            index = edit['note_index']
            # The synthesis input may have different citation decorations.
            # Never apply an edit to another occurrence or another note.
            if index < len(result) and result[index].count(edit['before']) == 1:
                result[index] = result[index].replace(edit['before'], edit['after'], 1)
    return result


def _table_caption_heading(title: str) -> int | None:
    match = NUMBERED_HEADING.match(title.strip())
    return int(match[1] or match[2]) if match else None


@dataclass(frozen=True)
class ReportTables:
    tables: tuple[SourceTable, ...]
    # ID partitions reference immutable raw annotations, never replacement text.
    annotations: tuple[dict, ...] = ()
    source_resolutions: tuple[dict, ...] = ()
    editorials: tuple[dict, ...] = ()
    editorial_status: tuple[dict, ...] = ()

    organization: tuple[dict, ...] = ()

    @classmethod
    def from_notes(cls, notes, inventory):
        # Read structure directly: report placement and Markdown rendering do
        # not participate in catalogue construction.
        known = {item['number']: item for item in inventory}
        collected = {}
        for number, rows, context in note_extractions(notes):
            headers = tuple(rows[0]['headers'])
            condition = rows[0].get('heading_qualifier', '')
            table_rows = []
            for row in rows:
                values = tuple(value.strip() for value, _, _ in row['cells'])
                category = str(row.get('category', ''))
                identity = [category, condition, [(h, _cell_value(v, h)) for h, v in zip(headers, values)
                                                if label(h) not in _SOURCE]]
                table_rows.append(TableRow('row-' + _digest(identity)[:20], values, category,
                                           bool(row.get('category_heading_row'))))
            variant = TableVariant('variant-' + _digest([headers, condition])[:20], condition,
                                   headers, tuple(table_rows), _table_context(context))
            entry = collected.setdefault(number, {'caption': rows[0]['table_title'], 'variants': []})
            entry['variants'].append(variant)
        return cls(tuple(SourceTable(f'table-{number}', number, data['caption'],
                                    known.get(number, {}).get('page'),
                                    _coalesce_duplicate_variants(_merge_note_variants(data['variants'])))
                         for number, data in sorted(collected.items())))

    def to_dict(self):
        payload = {'version': 4, 'tables': [asdict(table) for table in self.tables],
                   'organization': list(self.organization),
                   'source_resolutions': list(self.source_resolutions),
                   'assessment': 'extracted_cells; PDF completeness and correctness remain unassessed'}
        # Carry existing display choices through a round trip. Fresh catalogues
        # contain only the active organization plan and frozen extractions.
        for field in ('annotations', 'editorials', 'editorial_status'):
            if records := getattr(self, field):
                payload[field] = list(records)
        return {**payload, 'sha256': _digest(payload)}

    @staticmethod
    def rename_source_ids(data: dict, rename) -> dict:
        """A saved catalogue with ``rename`` applied to its JSON text, sealed again.

        Only an intact catalogue is renamed, and its version and fields stay as saved.
        """
        payload = json.loads(rename(json.dumps(_sealed_payload(data), ensure_ascii=False)))
        return {**payload, 'sha256': _digest(payload)}

    @classmethod
    def from_dict(cls, data):
        if data.get('version') not in {1, 2, 3, 4}:
            raise ValueError('Invalid or changed table catalogue')
        _sealed_payload(data)
        tables = []
        for table in data['tables']:
            if table['id'] != f"table-{table['number']}":
                raise ValueError('Invalid table identity')
            variants = []
            for variant in table['variants']:
                rows = tuple(TableRow(row['id'], tuple(row['cells']), row['category'], row['group_heading'])
                             for row in variant['rows'])
                if any(len(row.cells) != len(variant['headers']) for row in rows):
                    raise ValueError('Unbound table cells')
                variants.append(TableVariant(variant['id'], variant['condition'], tuple(variant['headers']),
                                             rows, tuple(variant['context']), tuple(variant.get('column_roles', ()))))
            tables.append(SourceTable(table['id'], table['number'], table['caption'],
                                      table['source_page'], tuple(variants)))
        if len({t.id for t in tables}) != len(tables):
            raise ValueError('Duplicate source table identities')
        annotations, editorials = read_display_choices(tables, data)
        return cls(tuple(tables), annotations, tuple(data.get('source_resolutions', ())),
                   editorials, tuple(data.get('editorial_status', ())), tuple(data.get('organization', ())))

    def synthesis_notes(self, notes):
        """Keep note analysis; replace all original-table copies with identities."""
        return [self.prepare_draft(note) for note in apply_source_resolutions(notes, self.source_resolutions)]

    def prose(self, report):
        """Remove owned displays before any prose/outline transformation."""
        return _sub_directives(MANAGED_TABLE_BLOCK, lambda m: f'[[表格:{m[1]}|{"折叠" if "<details" in m[0] else "展开"}]]', report)

    def prompt_material(self):
        return json.dumps({'tables': [asdict(table) for table in self.tables]}, ensure_ascii=False)

    def fallback_report(self, report):
        """Keep prose and expose raw matrices when enhanced presentation fails."""
        # Only managed displays are replaced; narrative and scientific notes
        # outside them are retained. This path needs no parser or editorial.
        report = MANAGED_TABLE_BLOCK.sub('', str(report))
        report = TABLE_SLOT.sub('', report)
        blocks = [report.rstrip()]
        for table in self.tables:
            lines = [f'<a id="paper-{table.id}"></a>', '', f'#### {table.caption}', '']
            for variant in table.variants:
                if variant.condition:
                    lines.extend([variant.condition, ''])
                lines.extend(variant.context)
                lines.append('')
                lines.extend(_matrix_lines(variant))
                lines.append('')
            blocks.append('\n'.join(lines))
        return '\n\n'.join(blocks)

    @staticmethod
    def _table_cells_match(table: SourceTable, text: str) -> bool:
        actual = [rows for number, rows, *_ in _blocks(text) if number == table.number]
        expected = [
            [
                tuple((h, _cell_value(v, h)) for h, v, role in zip(variant.headers, row.cells, variant.column_roles) if role == 'data')
                for row in variant.rows
            ]
            for variant in table.variants
        ]
        observed = [
            [
                tuple((h, _cell_value(c[0], h)) for h, c in zip(row['headers'], row['cells']) if column_role(h) == 'data')
                for row in rows
            ]
            for rows in actual
        ]
        return expected == observed

    def data_intact(self, report):
        """Compare only owned data cells and order, never citations or prose."""
        try:
            managed_matches = list(MANAGED_TABLE_BLOCK.finditer(report))
            if managed_matches:
                managed_by_id = {}
                for match in managed_matches:
                    if match[1] in managed_by_id:
                        return False
                    managed_by_id[match[1]] = match[0]
                if len(managed_by_id) != len(self.tables):
                    return False
                return all(
                    (block := managed_by_id.get(table.id)) is not None and self._table_cells_match(table, block)
                    for table in self.tables
                )
            return all(self._table_cells_match(table, report) for table in self.tables)
        except Exception:
            return False

    def prepare_draft(self, draft):
        known = {table.number for table in self.tables}
        headings = list(_headings(draft))
        slotted = {match[1] for match in TABLE_SLOT.finditer(draft)}
        edits = []
        # Replace raw copies of frozen tables only. Unnumbered prose comparison
        # mini-tables that sit alongside an explicit [[表格:table-N]] slot stay intact.
        for number, rows, _, _ in _blocks(draft):
            if number not in known:
                continue
            heading = next((h for h in reversed(headings) if h[0] < rows[0]['header_start']), None)
            if f'table-{number}' in slotted and (heading is None or _table_caption_heading(heading[3]) != number):
                continue
            edits.append((rows[0]['header_start'], rows[-1]['end'], f'[[表格:table-{number}]]'))
        for start, end, replacement in sorted(edits, reverse=True):
            draft = draft[:start] + replacement + draft[end:]
        # Captions are owned by the renderer. Preserve mixed topic headings.
        for start, end, _, title in reversed(_headings(draft)):
            if _table_caption_heading(title) in known:
                draft = draft[:start] + draft[end:]
        return draft

    def render(self, draft):
        # Managed blocks round-trip to slots, so retries never append a second
        # copy. The same immutable cells are used on every render.
        draft = self.prose(draft)
        draft = self.prepare_draft(draft)
        draft = clean_recovered_model_notes(draft, {table.number for table in self.tables})
        by_id = {table.id: table for table in self.tables}
        displayed = set()

        def replace(match):
            table = by_id.get(match[1])
            if table is None:
                # A placement instruction carries no paper data. Its original
                # text remains in report-draft.md, never as reader-facing UI.
                return ''
            if table.id in displayed:
                return f'[Table {table.number}](#paper-{table.id})'
            displayed.add(table.id)
            return self._render_table(table, match[2])

        draft = _sub_directives(TABLE_SLOT, replace, draft)
        for table in self.tables:
            if table.id not in displayed:
                draft, position, _ = destination(draft, table.number, table.caption)
                draft = (draft[:position].rstrip() + '\n\n' + self._render_table(table, None)
                         + '\n\n' + draft[position:])
        return draft

    def _render_table(self, table, display):
        selection = next((a['groups'] for a in self.annotations if a['id'] == table.id), None)
        editorial = next((e for e in self.editorials if e['id'] == table.id), None)
        if self.organization:
            caption, notes = table.caption, tuple('\n\n'.join(v.context) for v in table.variants)
        elif editorial:
            caption, notes = display_editorial(table, editorial)
        else:
            caption, notes = display_annotations(table, selection)
        lines = [f'<!-- paperloom-table:{table.id}:start -->', f'<a id="paper-{table.id}"></a>', '',
                 '#### ' + caption, '']
        for variant, note in zip(table.variants, notes):
            if variant.condition and (self.organization or len(table.variants) > 1):
                lines.extend(['**实验条件：' + variant.condition + '**', ''])
            if note:
                lines.extend(['**说明：** ' + note, ''])
            lines.extend(_matrix_lines(variant))
            lines.append('')
        total_rows = sum(len(v.rows) for v in table.variants)
        max_cols = max((len(v.headers) for v in table.variants), default=0)
        folded = (
            display == '折叠'
            or (display is None and (total_rows >= 10 or max_cols >= 6))
            or (display == '展开' and (total_rows >= 15 or max_cols >= 8))
        )
        if folded:
            lines.insert(2, f'<details class="report-table-details">\n<summary>完整模型与指标结果（Table {table.number}）</summary>\n')
            lines.extend(['</details>', ''])
        lines.append(f'<!-- paperloom-table:{table.id}:end -->')
        return '\n'.join(lines)
