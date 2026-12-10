"""Markdown pipe-table primitives shared across table extraction and rendering."""
from __future__ import annotations

import re
import unicodedata

from ..markdown_rendering import _CODE_SPAN, _TABLE_MATH
from ..quality import numbers
from ..report_citations import TOKEN


def column_role(header: str) -> str:
    value = unicodedata.normalize('NFKC', header).strip(' *`').casefold()
    value = re.sub(r'\s+', '', value)
    return 'reference' if re.fullmatch(
        r'(?:依据|原文依据|支持依据)(?:\((?:摘录|证据id|来源|引用)\))?', value
    ) else 'data'


def reference_label(header: str) -> str:
    """Canonical label for legacy adapters; typed catalogues keep raw headers."""
    return '原文依据' if column_role(header) == 'reference' else header


def mask_quotes(text):
    # Keep character offsets, but hide source newlines, pipes and headings.
    return TOKEN.sub(lambda m: "X" * len(m[0]), text)


def cells(line):
    """Return cell text and offsets without splitting escaped/code/math pipes."""
    line = line.rstrip("\r\n")
    protected = _CODE_SPAN.sub(lambda m: m[0].replace("|", "X"), line)
    protected = _TABLE_MATH.sub(lambda m: m[0].replace("|", "X"), protected)
    cuts = []
    for match in re.finditer(r"\|", protected):
        before = protected[:match.start()]
        if (len(before) - len(before.rstrip("\\"))) % 2 == 0:
            cuts.append(match.start())
    if not cuts:
        return []
    bounds = [-1, *cuts, len(line)]
    result = [(line[a + 1:b].strip(), a + 1, b) for a, b in zip(bounds, bounds[1:])]
    if not result[0][0]:
        result.pop(0)
    if result and not result[-1][0]:
        result.pop()
    return result


def markdown_lines(masked):
    """Yield source offset, masked line and fence membership, including delimiters."""
    offset = 0
    fence = None
    for line in masked.splitlines(keepends=True):
        marker = re.match(r'^ {0,3}(`{3,}|~{3,})', line)
        protected = fence is not None or marker is not None
        if marker:
            if fence is None:
                fence = marker[1]
            elif marker[1][0] == fence[0] and len(marker[1]) >= len(fence):
                fence = None
        yield offset, line, protected
        offset += len(line)


def tables(text):
    masked = mask_quotes(text)
    lines = list(markdown_lines(masked))
    i = 0
    while i + 1 < len(lines):
        header_start, line, fenced = lines[i]
        header = cells(line) if not fenced else []
        separator = cells(lines[i + 1][1])
        if not header or len(separator) != len(header) or not all(re.fullmatch(r":?-+:?", c[0]) for c in separator):
            i += 1
            continue
        headers = [c[0] for c in header]
        i += 2
        while i < len(lines) and not lines[i][2] and (row := cells(lines[i][1])) and len(row) <= len(headers):
            start, line, _ = lines[i]
            # Markdown pads short rows with empty trailing cells. Keep reading
            # subsequent rows after a short category/group heading as a table.
            end = len(line.rstrip("\r\n"))
            row += [("", end, end)] * (len(headers) - len(row))
            yield {"headers": headers, "cells": row, "start": start,
                   "header_start": header_start,
                   "end": start + len(line.rstrip("\r\n")),
                   "raw": text[start:start + len(line.rstrip("\r\n"))]}
            i += 1


def normalize_table_separators(text):
    """Pad missing separator cells, preserving headers and every data cell."""
    scanned = list(markdown_lines(mask_quotes(text)))
    lines = [text[offset:offset + len(line)] for offset, line, _ in scanned]
    for index, (_, line, fenced) in enumerate(scanned[:-1]):
        if fenced or not line.lstrip().startswith('|'):
            continue
        headers = cells(line)
        separator = cells(scanned[index + 1][1])
        if (separator and len(separator) < len(headers)
                and all(re.fullmatch(r':?-{3,}:?', c[0]) for c in separator)):
            newline = '\n' if lines[index + 1].endswith('\n') else ''
            indent = re.match(r'\s*', lines[index + 1])[0]
            values = [c[0] for c in separator] + ['---'] * (len(headers) - len(separator))
            lines[index + 1] = indent + '| ' + ' | '.join(values) + ' |' + newline
    return ''.join(lines)


def label(text):
    value = unicodedata.normalize("NFKC", text).strip().casefold()
    value = re.sub(r"\[\d+(?:,\s*\d+)*\][†‡⋆★☆*]*\s*$", "", value)
    value = re.sub(r"\s+", " ", value.strip(" *`†‡⋆★☆"))
    # A known extraction suffix does not turn an evidence column into a metric.
    return reference_label(value)


def scalar(text):
    value = text.strip(" *`")
    found = numbers(value)
    return next(iter(found)) if len(found) == 1 and re.fullmatch(
        r"[+−-]?(?:\d[\d,]*(?:\.\d+)?)(?:[eE][+-]?\d+)?\s*(?:%|ms|s|GB|MB|GiB|MiB|k)?", value) else None


TABLE_NUMBER = re.compile(r'(?:\bTable\s+(\d+)\b|表\s*(\d+)(?!\d))', re.I)
NUMBERED_HEADING = re.compile(TABLE_NUMBER.pattern + r"\b", re.I)
SOURCE_LINK = re.compile(r'\[\d+\]\(paper\.pdf#page=\d+(?: "[^"]*")?\)')
SOURCE_HEADERS = {'依据', '原文依据', '支持依据'}
CATEGORY_HEADERS = {'模型分类', 'model category', 'level', 'difficulty', '难度'}
_CONDITION = re.compile(
    r'\b(?:training|test|dev|validation)\s+(?:split|set|data(?:set)?)\b|'
    r'\b(?:temperature|seed|batch(?:\s+size)?|precision|conditions?|settings?|dataset|units?)\s*[:=：]|'
    r'\b(?:fp|bf)\d+\b|(?:训练集|测试集|验证集|数据集|实验条件|温度|种子|批量|精度|单位)\s*[:=：]', re.I)


def column_key(text):
    value = label(text)
    value = re.sub(r'\\\(\s*\\(uparrow|downarrow)\s*\\\)|\$\s*\\(uparrow|downarrow)\s*\$',
                   lambda m: '↑' if (m[1] or m[2]) == 'uparrow' else '↓', value)
    # Closed presentation aliases only: conditions, units and directions stay
    # in the key. Never use numeric similarity to infer a column mapping.
    aliases = {'方法 (method)': 'method', '模型 (model)': 'model', 'models': 'model', 'methods': 'method',
               'level': 'difficulty', '难度': 'difficulty', '模型分类': 'model category',
               '统计指标 (statistic)': 'statistic', '对应数值 (value)': 'value',
               '准则生成器 (rubric generator)': 'rubric generator',
               '胜 (win)': 'win', '平 (tie)': 'tie', '负 (loss)': 'loss',
               '胜率 (win rate)': 'win rate', '胜率': 'win rate',
               '对比项 (comparison)': 'comparison', '对比项 (baseline)': 'comparison',
               'baseline': 'comparison', 'rl 奖励设计': 'method', '模型': 'model', '方法': 'method',
               '类别 / 模型': 'model', '模型 / 方案': 'model', '方法/模型': 'model',
               '总计 (overall)': 'overall', 'overall (总计)': 'overall'}
    value = aliases.get(value, value)
    value = re.sub(r'\bmmsvg-(?=illustration\b|icon\b)', '', value)
    return re.sub(r'[\s:：]+', '', value)


def cell_key(value, header):
    value = text_key(value)
    if value in {'', '-', '–', '—'}:
        return '-'
    if column_key(header) in {'method', 'model'}:
        value = re.sub(r'\s*[（(]本文[）)]$', '', value)
        # Typography around annotations is not a different model variant.
        # Preserve spaces within names: "GPT-4o mini" != "GPT-4omini".
        value = re.sub(r'\s*([()\[\]])\s*', r'\1', value)
    if column_key(header) == 'comparison':
        value = re.sub(r'^vs\.?\s+', '', value, flags=re.I)
    if column_key(header) == 'rubricgenerator' and value in {'-', '–', '—'}:
        value = '-'
    if column_key(header) == 'statistic':
        aliases = {'提示词数 (Prompts)': 'Prompts', '平均输入 Token (Avg. Input Tokens)': 'Avg. Input Tokens',
                   '平均准则 Token (Avg. Rubric Tokens)': 'Avg. Rubric Tokens',
                   '平均输出 Token (Avg. Output Tokens)': 'Avg. Output Tokens',
                   '总成本 (Total Cost)': 'Total Cost', '单提示词成本 (Cost / Prompt)': 'Cost / Prompt',
                   'Prompts 数量': 'Prompts', '平均输入 Tokens (Avg. Input Tokens)': 'Avg. Input Tokens',
                   '平均细则 Tokens (Avg. Rubric Tokens)': 'Avg. Rubric Tokens',
                   '平均输出 Tokens (Avg. Output Tokens)': 'Avg. Output Tokens',
                   '总开销 (Total Cost, 美元)': 'Total Cost', '单条 Prompt 成本 (Cost / Prompt)': 'Cost / Prompt'}
        value = aliases.get(value, value)
    return re.sub(r'\s*±\s*', '±', value)


def text_key(text):
    # Presentation and evidence are not experimental data. Do not normalise
    # numbers, units, model names or conditions when comparing rows.
    text = TOKEN.sub('', text)
    text = SOURCE_LINK.sub('', text)
    text = re.sub(r'\*\*([^*]+)\*\*|`([^`]+)`', lambda m: m[1] or m[2], text)
    return re.sub(r'\s+', ' ', text).strip()


def matrix_groups(text):
    groups = {}
    for row in tables(text):
        groups.setdefault(row['header_start'], []).append(row)
    return groups


def numbered_matrices(groups, headings):
    for start, rows in groups.items():
        heading = next((h for h in reversed(headings) if h[0] < start), None)
        match = NUMBERED_HEADING.search(heading[3]) if heading else None
        if match:
            yield start, rows, heading, int(match[1] or match[2])


def table_blocks(text):
    headings = section_headings(text)
    groups = matrix_groups(text)
    for start, rows, heading, number in numbered_matrices(groups, headings):
        context = text[heading[1]:start]
        title = re.sub(r'[（(](?:部分摘录|部分数据重现|具备文本引用之部分)[）)]', '', heading[3]).strip()
        title = re.sub(r'(?<=\d)\s+部分数据重现', '', title)
        title = re.sub(r'^原文标题\s*[：:]\s*', '', title)
        # Bilingual caption translations commonly appear in parentheses. They
        # are context to preserve, not a different experimental setting. Bind
        # explicit setting qualifiers; preserve all other title text below too.
        setting = re.compile(r'=|\b(?:temperature|seed|batch|fp\d+|bf\d+|ablation|split|precision)\b|温度|种子|批量|消融|划分', re.I)
        qualifiers = [value.strip() for value in re.findall(r'[（(]([^）)]+)[）)]', title)
                      if setting.search(value)]
        if '=' in title and not qualifiers:
            qualifiers.append(TABLE_NUMBER.sub('',
                                     TOKEN.sub('', title)).strip(' .:：。'))
        # Keep the introductory conditions; don't duplicate earlier sibling tables.
        earlier = [position for position in groups if heading[1] < position < start]
        if earlier:
            local = text[groups[max(earlier)][-1]['end']:start]
            shared = text[heading[1]:min(earlier)]
            # An explicit introduction between sibling matrices belongs to
            # the following one. Otherwise inherit the common introduction.
            context = local if _CONDITION.search(text_key(local)) else shared + '\n\n' + local
        # Conditions can be separate notes before or after a matrix, rather
        # than caption suffixes. Bind them for every consumer of this adapter:
        # source reconciliation, row deduplication and frozen variants.
        stop = min([len(text), *(h[0] for h in headings if h[0] > rows[-1]['end'])])
        # Do not also claim a following matrix's introduction as this one's
        # trailing footnote. Only the last matrix owns the section tail.
        trailing = '' if any(start < position < stop for position in groups) else text[rows[-1]['end']:stop]
        condition_context = []
        for paragraph in re.split(r'\n\s*\n', context + '\n\n' + trailing):
            value = text_key(paragraph).strip(' *')
            if _CONDITION.search(value):
                qualifiers.append(value)
                condition_context.append(paragraph.strip())
        qualifier = ' '.join(dict.fromkeys(qualifiers))
        if TABLE_NUMBER.sub('', title).strip():
            context = title + '\n\n' + context
        # Task tables commonly use a merged first column. Make its meaning
        # explicit before deduplication; identical scores in different tasks
        # must never collapse into one row.
        task = ''
        category = ''
        category_heading = None
        category_columns = [i for i, header in enumerate(rows[0]['headers']) if label(header) in CATEGORY_HEADERS]
        for row in rows:
            row['table_title'] = title
            row['heading_qualifier'] = qualifier
            row['condition_context'] = tuple(condition_context)
            row['cells'] = [(row['raw'][begin:end], begin, end) for _, begin, end in row['cells']]
            first = text_key(row['cells'][0][0])
            if category_columns:
                category_values = sorted((column_key(row['headers'][i]), re.sub(r'\s+models$', '', text_key(row['cells'][i][0]).casefold()))
                                         for i in category_columns)
                row['category'] = category_values[0][1] if len(category_values) == 1 else tuple(category_values)
            elif first and all(not text_key(cell[0]) for header, cell in zip(row['headers'][1:], row['cells'][1:])
                               if label(header) not in SOURCE_HEADERS):
                category = re.sub(r'\s+models$', '', first, flags=re.I).casefold()
                category_heading = row['raw']
                row['category_heading_row'] = True
            elif category:
                row['category'] = category
                row['category_heading'] = category_heading
        if label(rows[0]['headers'][0]) in {'task', '任务'}:
            for row in rows:
                value, begin, finish = row['cells'][0]
                if value.strip():
                    task = value.strip()
                elif task:
                    row['cells'][0] = (task, begin, finish)
                    row['raw'] = row['raw'][:begin] + ' ' + task + ' ' + row['raw'][finish:]
                    # Expanding a merged task cell shifts every later column.
                    # Recompute local offsets before rendering or merging it.
                    row['cells'] = [(row['raw'][a:b], a, b) for _, a, b in cells(mask_quotes(row['raw']))]
                    row['cells'] += [('', len(row['raw']), len(row['raw']))] * (len(row['headers']) - len(row['cells']))
        yield number, rows, text[start:rows[-1]['end']], context


def section_headings(text):
    """Ignore fenced examples and quoted evidence while finding real sections."""
    result = []
    for offset, line, fenced in markdown_lines(mask_quotes(text)):
        if not fenced and (match := re.match(r'^(#{2,6})\s+([^\n]+)', line)):
            # Masking is only for structural discovery. Display text must come
            # from the original offsets, including any source reference.
            title = text[offset + match.start(2):offset + match.end(2)].strip()
            result.append((offset, offset + len(line), len(match[1]), title))
    return result


def normalize_model_groups(text):
    """Expand a closed Open/Closed merged column, never an arbitrary blank one."""
    for _, rows, _, _ in reversed(list(table_blocks(text))):
        headers = rows[0]['headers']
        if len(headers) < 2 or headers[0].strip() or column_key(headers[1]) != 'model':
            continue
        groups = {text_key(row['cells'][0][0]) for row in rows if text_key(row['cells'][0][0])}
        if not groups or not groups <= {'Open', 'Closed'}:
            continue
        lines = ['| ' + ' | '.join(['Model Category', *headers[1:]]) + ' |',
                 '| ' + ' | '.join(['---'] * len(headers)) + ' |']
        group = ''
        for row in rows:
            values = [row['raw'][a:b].strip() for _, a, b in row['cells']]
            if values[0]:
                group = values[0]
            values[0] = group
            lines.append('| ' + ' | '.join(values) + ' |')
        text = text[:rows[0]['header_start']] + '\n'.join(lines) + text[rows[-1]['end']:]
    return text


def _before_next_condition(text):
    paragraphs = re.finditer(r'(?m)^.+(?:\n(?!\n).+)*', text)
    stop = next((m.start() for m in paragraphs if _CONDITION.search(text_key(m[0]))), len(text))
    return text[:stop]


def note_extractions(notes):
    """Read each original matrix once, retaining its own conditions and footnotes."""
    for note in notes:
        text = normalize_table_separators(note)
        text = normalize_model_groups(text)
        blocks = list(table_blocks(text))
        sections = section_headings(text)
        for index, (number, rows, _, context) in enumerate(blocks):
            start, end = rows[0]['header_start'], rows[-1]['end']
            stop = next((h[0] for h in sections if h[0] > end), len(text))
            following = next((b for b in blocks[index + 1:] if b[1][0]['header_start'] < stop), None)
            if following:
                between = text[end:following[1][0]['header_start']]
                trailing = _before_next_condition(between)
            else:
                trailing = text[end:stop]
            if index and blocks[index - 1][1][-1]['end'] < start:
                previous_end = blocks[index - 1][1][-1]['end']
                same_section = not any(previous_end < h[0] < start for h in sections)
                if same_section:
                    between = text[previous_end:start]
                    previous_tail = _before_next_condition(between).strip()
                    if previous_tail:
                        context = context.replace(previous_tail, '', 1)
            paragraphs = tuple(dict.fromkeys(p.strip() for p in
                               re.split(r'\n\s*\n', context + '\n\n' + trailing)
                               if p.strip() and p.strip() != rows[0]['table_title']))
            yield number, rows, paragraphs


_EXTRACTION_MISSING = {
    '当前材料截断', '当前材料未提供', '当前片段未提供', '当前材料缺少数值',
    '当前材料未完全保留', '当前材料缺少可定位原文依据',
}


def normalize_table_titles(report: str) -> str:
    """Remove extraction-stage labels without claiming PDF completeness."""
    for start, end, _, title in reversed(section_headings(report)):
        if not TABLE_NUMBER.search(title):
            continue
        heading = report[start:end]
        heading = re.sub(r'[（(](?:部分摘录|部分数据重现|具备文本引用之部分)[）)]', '', heading)
        heading = re.sub(r'(?<=\d)\s+部分数据重现', '', heading)
        report = report[:start] + heading + report[end:]
    return report


def clean_recovered_model_notes(report: str, numbers) -> str:
    for start, end, level, title in reversed(section_headings(report)):
        match = next((m for m in TABLE_NUMBER.finditer(title) if m[1]), None)
        if not match or int(match[1]) not in numbers:
            continue
        stop = next((h[0] for h in section_headings(report) if h[0] > start and h[2] <= level), len(report))
        body = report[end:stop]
        if any(text_key(c[0]) in _EXTRACTION_MISSING for row in tables(body)
               for h, c in zip(row['headers'], row['cells']) if label(h) not in SOURCE_HEADERS):
            continue
        body = re.sub(r'(?m)^\*\(注[：:][^\n]*由于分片取回[^\n]*主表中作缺失说明[^\n]*$', '', body)
        body = re.sub(r'当前材料中部分[^。\n]*数据行未在有效证据片段中重现数值[^。\n]*。', '', body)
        report = report[:end] + body + report[stop:]
    return report
