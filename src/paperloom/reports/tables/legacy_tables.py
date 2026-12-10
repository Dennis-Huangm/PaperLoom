"""Read historical caption selections and render the default source annotations."""
from __future__ import annotations

from collections import Counter
import re

from ..report_citations import TOKEN
from .table_markdown import column_key as _column, text_key as _value


_NUMBERED = re.compile(r'^(?:Table\s+(\d+)|表\s*(\d+))\s*[：:.]?\s*', re.I)
_DIAGNOSTIC = re.compile(r'[（(](?:(?:片段引用不可用|分片摘录未能唯一定位)[，,]\s*缺少可定位原文依据|当前材料缺少可定位原文依据)[）)]')
_PREFIX = re.compile(r'^(?:表注说明|原文标题|原文表头及说明|中文解释|中文说明|表格说明|说明)\s*[：:]\s*')


def _clean(text):
    text = _DIAGNOSTIC.sub('', text)
    text = re.sub(r'(?m)^\s*>\s?', '', text).strip()
    # Presentation wrappers and labels, not multiplication/formula characters.
    text = re.sub(r'^\*{1,2}([^*]+)\*{1,2}(?=[：:])', r'\1', text)
    if text.startswith('*') and text.endswith('*'):
        text = text.strip('*').strip()
    text = _PREFIX.sub('', text)
    return re.sub(r'\s+([。；;])', r'\1', text).strip()


def _clauses(text):
    # Find boundaries on masked text so punctuation inside citations, inline
    # code/math and links cannot split their original syntax.
    masked = TOKEN.sub(lambda m: 'x' * len(m[0]), text)
    masked = re.sub(r'`+[^`]*`+|\$[^$]*\$|\\\(.*?\\\)|\[[^]]+\]\([^)]*\)',
                    lambda m: 'x' * len(m[0]), masked)
    # Parenthetical units/caveats and quoted formats are one semantic unit.
    # Splitting at their internal comma could promote half a bracket to a title.
    pairs = {'(': ')', '（': '）', '“': '”', '‘': '’', '[': ']'}
    stack, spans = [], []
    for i, char in enumerate(masked):
        if char in pairs:
            stack.append((i, pairs[char]))
        elif stack and char == stack[-1][1]:
            begin, _ = stack.pop()
            if not stack:
                spans.append((begin, i + 1))
    for begin, end in spans:
        masked = masked[:begin] + 'x' * (end - begin) + masked[end:]
    boundary = re.compile(r'[。；;，]|(?<!Avg)(?<!Fig)(?<!Tab)(?<!vs)(?<=[a-zA-Z])\.(?=\s+[A-Z])')
    cuts = [0, *(m.end() for m in boundary.finditer(masked)), len(text)]
    return [text[a:b].strip() for a, b in zip(cuts, cuts[1:]) if text[a:b].strip()]


def annotation_units(table):
    """Stable units scoped to one source table and its individual variants."""
    model_names = {name for variant in table.variants
                   for index, header in enumerate(variant.headers)
                   if _column(header) in {'model', 'method', 'rubricgenerator'}
                   for row in variant.rows
                   if (name := _value(row.cells[index])) and name not in {'-', '—', '–'}}
    def own_caption(text):
        match = _NUMBERED.match(text)
        if match and int(match[1] or match[2]) == table.number:
            text = text[match.end():]
        suffix = r'\s*[（(](?:Table\s+|表\s*)' + str(table.number) + r'[）)]\s*$'
        if re.search(suffix, text, flags=re.I):
            text = re.sub(suffix, '', text, flags=re.I)
            text = re.sub(r'^[（(]\d+[）)]\s*', '', text)
        return text
    title = own_caption(_clean(table.caption))
    title_key = re.sub(r'\s+', ' ', TOKEN.sub('', title)).strip().rstrip('。.，,；;')
    units = [{'id': 'title' if i == 0 else f'caption-{i}', 'scope': 'table', 'text': text}
             for i, text in enumerate(_clauses(title) or [''])]
    for vi, variant in enumerate(table.variants):
        for pi, paragraph in enumerate(variant.context):
            if re.search(r'(?m)^\s*(?:```|~~~|\$\$|\\\[|[-+*]\s+|\d+[.)]\s+)', paragraph):
                units.append({'id': f'v{vi}-p{pi}-block', 'scope': f'v{vi}', 'text': _DIAGNOSTIC.sub('', paragraph), 'verbatim': True})
                continue
            for li, line in enumerate(paragraph.splitlines()):
                text = _clean(line)
                # A processing provenance sentence is retained in JSON, not a
                # scientific table note. Do not match notes with other facts.
                if re.fullmatch(r'[（(]?表格数据依据正文\s+Appendix\s+[A-Z]\s+与\s+Table\s+\d+\s+原文陈述\s*[）)]?', text, re.I):
                    continue
                text = own_caption(text)
                # A caption with and without its locator is the same title.
                # Keep independently cited/qualified notes, without requiring
                # a model to decide an exact textual duplicate.
                if re.sub(r'\s+', ' ', TOKEN.sub('', text)).strip().rstrip('。.，,；;') == title_key:
                    locators = [m[0] for m in TOKEN.finditer(text) if m[0] not in units[0]['text']]
                    if locators:
                        units[0]['text'] += ' ' + ' '.join(dict.fromkeys(locators))
                    continue
                for si, clause in enumerate(_clauses(text)):
                    units.append({'id': f'v{vi}-p{pi}-l{li}-s{si}', 'scope': f'v{vi}', 'text': clause})
    # Short opaque IDs reduce transcription mistakes in the selector response;
    # variant ownership is a separate field, never encoded in an editable ID.
    return [{**unit, 'id': 'title' if i == 0 else f'u{i}',
             'protected': sorted(protected_terms(unit['text'], model_names))}
            for i, unit in enumerate(units)]


def protected_terms(text, model_names=()):
    """Reject lost numbers, named models, code terms and metric directions.

    This is a conservative guard, not a claim of proving semantic equivalence.
    Scientific caveats without these tokens are covered by the selector's
    equivalence decision; the raw clauses remain available for review.
    """
    text = TOKEN.sub('', text)
    text = text.replace('\\uparrow', '↑').replace('\\downarrow', '↓')
    names = re.findall(r'\b[A-Za-z][A-Za-z0-9]*(?:[-_][A-Za-z0-9]+)+(?:\.\d+)*', text)
    names = {n.casefold() for n in names if re.search(r'\d', n) or n.split('-')[0].isupper()}
    names.update(n.casefold() for n in re.findall(
        r'\b(?:[A-Z]{2,}[A-Za-z0-9]*|[A-Z][a-z]+(?:[A-Z][A-Za-z0-9]*)+)\b', text))
    names.update(name.casefold() for name in model_names if re.search(
        r'(?<![A-Za-z0-9_])' + re.escape(name) + r'(?![A-Za-z0-9_])', text, re.I))
    return names | set(re.findall(r'`([^`]+)`', text)) | set(re.findall(r'\d+(?:[.,]\d+)*|[↑↓±]', text))


def validate_groups(units, groups):
    if not isinstance(groups, list) or not all(isinstance(g, list) and g and all(isinstance(i, str) for i in g) for g in groups):
        return False
    by_id = {unit['id']: unit for unit in units}
    if Counter(i for group in groups for i in group) != Counter(by_id.keys()):
        return False
    for group in groups:
        if len(group) > 1 and any(by_id[i].get('verbatim') for i in group):
            return False
        scopes = {by_id[i]['scope'] for i in group} - {'table'}
        if len(scopes) > 1:
            return False  # similar wording under different conditions stays
        terms = lambda unit: set(unit.get('protected', ())) | protected_terms(unit['text'])
        if not set().union(*(terms(by_id[i]) for i in group)) <= terms(by_id[group[0]]):
            return False
    return True


def display_annotations(table, groups=None):
    units = annotation_units(table)
    by_id = {u['id']: u for u in units}
    groups = groups if groups is not None and validate_groups(units, groups) else [[u['id']] for u in units]
    title_group = next(g for g in groups if 'title' in g)
    title = by_id[title_group[0]]['text'].rstrip('。.，,；;')
    notes = [[] for _ in table.variants]
    seen = set()
    for group in groups:
        if group is title_group:
            continue
        selected = by_id[group[0]]
        scope = next((by_id[i]['scope'] for i in group if by_id[i]['scope'] != 'table'), 'v0')
        key = scope, selected['text']
        if key not in seen:
            notes[int(scope[1:])].append(('\n\n' + selected['text'] + '\n\n') if selected.get('verbatim') else selected['text'])
            seen.add(key)
    caption = f'Table {table.number}' + (f': {title}' if title else '')
    # Selection can move a clause which originally introduced the next one.
    # A standalone note must not end in its original connective punctuation.
    return caption, tuple(re.sub(r'[，,；;]\s*$', '。', ' '.join(note)) for note in notes)


def editorial_units(table):
    result = []
    transcription_notes = [p.strip('* ') for v in table.variants for p in v.context
                           if re.fullmatch(r'\*?注[：:]\s*Table\s*\d+\s*模型行中的命名与\s*Table\s*\d+\s*保持一致[，,]\s*仅[^\n。]*连字符。?\*?', p)]
    for unit in annotation_units(table):
        text = TOKEN.sub('', unit['text']).strip(' 、,，。；;')
        # Only standalone processing remarks may be omitted. Scientific notes
        # (including missing values, source discrepancies and conditions) remain.
        provenance = any(text and text in p for p in transcription_notes) or bool(re.fullmatch(
            r'(?:注[：:]\s*)?(?:Table\s*\d+\s*模型行中的命名与\s*Table\s*\d+\s*保持一致.*连字符[。]?|'
            r'原文?表格?第一列展示.*在此以文字标记说明[。；;]?|'
            r'原表\s*SVG Input\s*单元格展示.*无文字文本[。；;]?|'
            r'在此以文字标记说明)', text))
        result.append({**unit, 'text': text, 'protected': sorted(_terms(text)),
                       'omittable': not text or provenance})
    return result


def _terms(text):
    text = TOKEN.sub('', text)
    # Code literals keep their exact spelling, including hyphens and case.
    literals = set(re.findall(r'`([^`]+)`', text))
    text = re.sub(r'`[^`]+`', '', text)
    # Grammatical plurals and Roman task numbers are not distinct identifiers.
    text = re.sub(r'\b([A-Z]{2,})s\b', r'\1', text)
    text = re.sub(r'\bPart\s+II\b', 'Part 2', text)
    text = re.sub(r'\bPart\s+I\b', 'Part 1', text)
    text = re.sub(r'\bTurn[- ](\d+)\b', r'轮次 \1', text, flags=re.I)
    text = re.sub(r'\bDINO-v(\d+)\b', r'DINOv\1', text, flags=re.I)
    text = re.sub(r'\b(DINOv\d+|L\d+)-based\b', r'\1', text, flags=re.I)
    # This is a provenance prefix, not a scientific PDF input/output format.
    text = re.sub(r'\bPDF\s*(?=原表)', '', text)
    return protected_terms(text) | literals


def validate_editorial(table, editorial):
    return not editorial_errors(table, editorial)


def editorial_errors(table, editorial):
    """Actionable, source-scoped diagnostics for repair and persisted fallback."""
    if not isinstance(editorial, dict):
        return ['输出必须是 JSON 对象。']
    entries = editorial.get('entries')
    omitted = editorial.get('omitted', [])
    if not isinstance(entries, list) or not entries or not isinstance(omitted, list):
        return ['entries 必须是非空列表，omitted 必须是列表。']
    units = {u['id']: u for u in editorial_units(table)}
    used = []
    errors = []
    for index, entry in enumerate(entries):
        where = f'entries[{index}]'
        if not isinstance(entry, dict):
            return [f'{where} 必须是对象。']
        text, sources, scope = entry.get('text'), entry.get('sources'), entry.get('scope')
        if (not isinstance(text, str) or not text.strip() or '\n' in text
                or not re.search(r'[\u4e00-\u9fff]', text)
                or re.search(r'<|>|\[\[|\]\(|^#|\|', text)
                or not isinstance(sources, list) or not sources
                or any(not isinstance(s, str) or s not in units for s in sources)):
            return [f'{where} 必须包含单行中文 text 和有效的来源 ID 列表 sources，不能含 HTML、链接或表格。']
        if any(units[s]['omittable'] for s in sources):
            errors.append(f'{where} 的可省略来源应放入 omitted：' + ', '.join(s for s in sources if units[s]['omittable']))
        if not isinstance(scope, str) or scope not in {'title', *(f'v{i}' for i in range(len(table.variants)))}:
            return [f'{where} 的 scope 无效。']
        scopes = {units[s]['scope'] for s in sources} - {'table'}
        if len(scopes) > 1 or (scopes and scope != 'title' and scope not in scopes):
            errors.append(f'{where} 跨越实验变体或 scope 与来源不符。')
        # Model names, numbers and metric abbreviations cannot vanish. Direction
        # arrows may be expressed naturally in Chinese without changing meaning.
        original = ' '.join(units[s]['text'] for s in sources)
        needed = _terms(original) - {'↑', '↓'}
        model_names = [row.cells[i] for v in table.variants for i, h in enumerate(v.headers)
                       if _column(h) in {'model', 'method', 'rubricgenerator'}
                       for row in v.rows if i < len(row.cells)]
        if any(name in original and name not in text for name in model_names if len(name) > 1):
            errors.append(f'{where} 遗漏或改写了来源中的完整模型名称。')
        if not needed <= _terms(text):
            errors.append(f'{where}（来源 {", ".join(sources)}）遗漏受保护术语/数字：' + ', '.join(sorted(needed - _terms(text))))
        if ('↑' in original and not re.search(r'↑|越高越好|越大越好', text)
                or '↓' in original and not re.search(r'↓|越低越好|越小越好', text)):
            errors.append(f'{where} 遗漏指标方向，需保留箭头或越高/越低越好。')
        # Reject newly invented numeric facts or identifiers. Column names can
        # legitimately be used to explain the source's metric definitions.
        allowed = original + ' ' + ' '.join(h for v in table.variants for h in v.headers)
        if not _terms(text) <= _terms(allowed):
            errors.append(f'{where} 引入来源未支持的术语/数字：' + ', '.join(sorted(_terms(text) - _terms(allowed))))
        used.extend(sources)
    if sum(e.get('scope') == 'title' for e in entries) != 1:
        errors.append('必须且只能有一个 scope=title 的表题。')
    if any(not isinstance(s, str) or s not in units or not units[s]['omittable'] for s in omitted):
        return errors + ['omitted 只能包含标为 omittable=true 的来源 ID。']
    if Counter(used + omitted) != Counter(units.keys()):
        counts = Counter(used + omitted)
        errors.append('每个来源 ID 必须恰好分配一次；遗漏：' + ', '.join(sorted(set(units) - set(counts)))
                      + '；重复：' + ', '.join(sorted(s for s, n in counts.items() if n > 1)))
    return errors


def display_editorial(table, editorial):
    title = next(e['text'] for e in editorial['entries'] if e['scope'] == 'title')
    notes = []
    units = {u['id']: u for u in annotation_units(table)}
    for i in range(len(table.variants)):
        parts = []
        for entry in editorial['entries']:
            if entry['scope'] != f'v{i}':
                continue
            refs = list(dict.fromkeys(m[0] for s in entry['sources'] for m in TOKEN.finditer(units[s]['text'])))
            parts.append(entry['text'] + (' ' + ' '.join(refs) if refs else ''))
        notes.append(' '.join(parts))
    return f'Table {table.number}: {title}', tuple(notes)


def read_display_choices(tables, data):
    annotations = data.get('annotations', [])
    known = {t.id: t for t in tables}
    if not isinstance(annotations, list) or any(
            not isinstance(a, dict) or a.get('id') not in known or
            not validate_groups(annotation_units(known[a['id']]), a.get('groups')) for a in annotations):
        raise ValueError('Invalid table annotation selection')
    if len({a['id'] for a in annotations}) != len(annotations):
        raise ValueError('Duplicate table annotation selections')
    editorials = data.get('editorials', [])
    if (not isinstance(editorials, list) or any(not isinstance(e, dict) or e.get('id') not in known
            or not validate_editorial(known[e['id']], e) for e in editorials)
            or len({e['id'] for e in editorials}) != len(editorials)):
        raise ValueError('Invalid localized table annotations')
    return tuple(annotations), tuple(editorials)
