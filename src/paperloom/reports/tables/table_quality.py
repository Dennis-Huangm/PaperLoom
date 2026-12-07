"""Markdown pipe-table primitives shared across table extraction and rendering."""
from __future__ import annotations

import re
import unicodedata

from ..markdown_rendering import _CODE_SPAN, _TABLE_MATH
from ..quality import numbers
from .table_schema import reference_label


def mask_quotes(text, token):
    # Keep character offsets, but hide source newlines, pipes and headings.
    return token.sub(lambda m: "X" * len(m[0]), text)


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


def tables(text, token):
    masked = mask_quotes(text, token)
    lines = masked.splitlines(keepends=True)
    offsets, offset = [], 0
    for line in lines:
        offsets.append(offset)
        offset += len(line)
    fence = None
    i = 0
    while i + 1 < len(lines):
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})", lines[i])
        if marker:
            if fence is None:
                fence = marker[1]
            elif marker[1][0] == fence[0] and len(marker[1]) >= len(fence):
                fence = None
        header = cells(lines[i]) if not fence else []
        separator = cells(lines[i + 1])
        if not header or len(separator) != len(header) or not all(re.fullmatch(r":?-+:?", c[0]) for c in separator):
            i += 1
            continue
        headers = [c[0] for c in header]
        header_start = offsets[i]
        i += 2
        while i < len(lines) and (row := cells(lines[i])) and len(row) <= len(headers):
            start = offsets[i]
            # Markdown pads short rows with empty trailing cells. Keep reading
            # subsequent rows after a short category/group heading as a table.
            end = len(lines[i].rstrip("\r\n"))
            row += [("", end, end)] * (len(headers) - len(row))
            yield {"headers": headers, "cells": row, "start": start,
                   "header_start": header_start,
                   "end": start + len(lines[i].rstrip("\r\n")),
                   "raw": text[start:start + len(lines[i].rstrip("\r\n"))]}
            i += 1


def normalize_table_separators(text, token):
    """Pad missing separator cells, preserving headers and every data cell."""
    masked = mask_quotes(text, token).splitlines(keepends=True)
    # A multiline quotation becomes one masked logical line. Slice originals
    # at those same offsets instead of indexing physical and logical lines.
    lines, offset = [], 0
    for line in masked:
        lines.append(text[offset:offset + len(line)])
        offset += len(line)
    fence = None
    for index in range(len(lines) - 1):
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})", masked[index])
        if marker:
            if fence is None:
                fence = marker[1]
            elif marker[1][0] == fence[0] and len(marker[1]) >= len(fence):
                fence = None
        if fence or not masked[index].lstrip().startswith('|'):
            continue
        headers = cells(masked[index])
        separator = cells(masked[index + 1])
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
