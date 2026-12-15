"""Recover aligned result tables from the PDF text layer before excerpting."""
from __future__ import annotations

from collections import Counter, defaultdict
from statistics import median
import re

import pymupdf

from ..runtime.jobs.task_runtime import task_checkpoint
from ..sources.pdf_documents import open_document


def _rows(lines):
    rows = []
    for box, value in sorted(lines, key=lambda item: item[0].y0):
        if not rows or abs(rows[-1][0][0].y0 - box.y0) > box.height * .35:
            rows.append([])
        rows[-1].append((box, value))
    return [sorted(row, key=lambda cell: cell[0].x0) for row in rows]


def _center(box):
    return (box.x0 + box.x1) / 2


def _carry_labels(rows, rules, divider):
    """A model name can be vertically centered across several training settings."""
    if not rows:
        return rows
    left = min(b.x0 for row in rows for b, _ in row)
    right = max(b.x1 for row in rows for b, _ in row)
    cuts = sorted(r.y0 for r in rules if r.height < 1.5 and r.x0 <= left + 1
                  and r.x1 >= right - 1 and r.y0 >= divider)
    if len(cuts) < 3 or cuts[-1] <= rows[-1][0][0].y0:
        return rows
    result = []
    for top, bottom in zip(cuts, cuts[1:]):
        group = [row for row in rows if top <= row[0][0].y0 < bottom]
        labels = [(b, v) for row in group for b, v in row if b.x0 < left + 2]
        if len(group) < 2 or len(labels) != 1:
            return rows
        box, value = labels[0]
        others = [[cell for cell in row if cell[0] is not box] for row in group]
        if any(row and row[0][0].x0 <= box.x1 for row in others):
            return rows
        if abs((box.y0 + box.y1) / 2 - (top + bottom) / 2) > box.height * .4:
            return rows
        result.extend([labels[0], *row] for row in others if row)
    return result or rows


def _columns(headers, centers, rules):
    """Resolve spanning labels by the dividers at *their own* height."""
    paths = [[] for _ in centers]
    for box, text in headers:
        x, y = _center(box), (box.y0 + box.y1) / 2
        # A PDF text span may contain several leaf labels. Split only on
        # one-to-one alignment, never by the number of words alone.
        words = list(re.finditer(r"\S+", text))
        covered = [i for i, c in enumerate(centers) if box.x0 <= c <= box.x1]
        if (len(covered) == len(words) > 1 and not any(b.y0 > box.y1 and
                box.x0 <= _center(b) <= box.x1 for b, _ in headers)
                and all(abs(box.x0 + box.width * (w.start() + w.end()) / (2 * len(text)) - centers[i])
                        < min(abs(c - centers[i]) for j, c in enumerate(centers) if i != j) * .3
                        for i, w in zip(covered, words))):
            for i, word in zip(covered, words):
                paths[i].append(word[0])
            continue
        # Short horizontal rules delimit grouped labels in borderless tables.
        underline = next((r for r in rules if r.height < 1.5 and r.width > box.width
                          and 0 <= r.y0 - box.y1 < box.height
                          and abs(_center(r) - x) < 2 and r.width < centers[-1] - centers[0]), None)
        if underline:
            for i, v in enumerate(centers):
                if underline.x0 <= v <= underline.x1:
                    paths[i].append(text)
            continue
        walls = [r.x0 for r in rules if r.width < 1.5 and r.y0 <= y <= r.y1]
        left = max((v for v in walls if v < x), default=-1)
        right = min((v for v in walls if v > x), default=float('inf'))
        indices = [i for i, v in enumerate(centers) if left < v < right]
        if not indices:
            return []
        closest = min(indices, key=lambda i: abs(centers[i] - x))
        # Subcolumns can share one box with their parent. Distinct leaf
        # labels on the same baseline belong to their own column only.
        siblings = [b for b, _ in headers if abs(b.y0 - box.y0) < box.height * .4
                    and left < _center(b) < right]
        if not walls and len(indices) > 1:
            # A centered label between two lower columns may cover both.
            neighbors = sorted(indices, key=lambda i: abs(centers[i] - x))[:2]
            a, b = (centers[i] for i in neighbors)
            if abs((a + b) / 2 - x) < abs(a - b) * .18 and any(
                    child.y0 > box.y1 and min(a, b) - 6 <= _center(child) <= max(a, b) + 6
                    for child, _ in headers):
                indices = neighbors
            else:
                indices = [closest]
        elif len(siblings) > 1:
            indices = [closest]
        elif indices[0] == 0 and len(indices) > 1 and x > centers[1]:
            indices = indices[1:]
        for i in indices:
            paths[i].append(text)
    names = [" / ".join(path) for path in paths]
    names[0] = names[0] or "行名"
    if not all(names) or len(set(names)) != len(names):
        return []
    return names


def _grid(lines, rules, divider):
    # Some papers place the first rule *after* the random baselines.
    above = _rows([(b, t) for b, t in lines if b.y0 < divider])
    for index, row in enumerate(above):
        if sum(bool(re.fullmatch(r"\d+\.\d+%?", v)) for _, v in row[1:]) >= 2:
            if index > 1 and len(above[index-1]) == 1 and abs(above[index-1][0][0].x0 - row[0][0].x0) < 2:
                row = above[index-1]
            divider = row[0][0].y0 - .1
            break
    headers = [(b, t) for b, t in lines if b.y0 < divider]
    rows = _rows([(b, t) for b, t in lines if b.y0 >= divider])
    footer = ""
    if rows and len(rows[-1]) == 2 and re.match(r"[∆Δ]", rows[-1][0][1]):
        footer = "\n" + " ".join(value for _, value in rows.pop())
    rows = _carry_labels(rows, rules, divider)
    counts = Counter(len(row) for row in rows if len(row) >= 3)
    if not headers or not counts:
        return None
    width, count = counts.most_common(1)[0]
    if count < 2 or any(len(row) not in (1, width) for row in rows):
        return None
    data = [row for row in rows if len(row) == width]
    centers = [median(_center(row[i][0]) for row in data) for i in range(width)]
    for row in data:
        if sum(bool(re.search(r"\d", v)) for _, v in row[1:]) < 2:
            return None
        if any(abs(_center(row[i][0]) - centers[i]) >=
               min(abs(x - centers[i]) for j, x in enumerate(centers) if j != i) / 2
               for i in range(1, width)):
            return None
    names = _columns(headers, centers, rules)
    if not names or any("|" in value for _, value in lines):
        return None
    output = [names, ["---"] * width]
    for row in rows:
        if len(row) == 1 and re.fullmatch(r"[-+.\d% ]+", row[0][1]):
            return None
        output.append([value for _, value in row] + [""] * (width - len(row)))
    return "\n".join("|" + "|".join(row) + "|" for row in output) + footer


def _page_text(page, text):
    rules = [d["rect"] for d in page.get_drawings()]
    boundaries = defaultdict(list)
    for r in rules:
        if r.width >= 120 and r.height < 1.5:
            boundaries[round(r.x0), round(r.x1)].append(r.y0)
    lines = [(pymupdf.Rect(line["bbox"]), "".join(s["text"] for s in line["spans"]))
             for block in page.get_text("dict", flags=0)["blocks"] for line in block.get("lines", [])]
    for (left, right), ys in boundaries.items():
        ys = sorted(set(ys))
        if len(ys) > 64:
            continue
        for i, top in enumerate(ys[:-2]):
            if not 4 < ys[i + 1] - top < 100:
                continue
            for bottom in reversed(ys[i + 2:]):
                inside = [(b, t) for b, t in lines if left <= _center(b) <= right
                          and top < (b.y0 + b.y1) / 2 < bottom]
                raw = "\n".join(t for _, t in inside)
                if not raw or text.count(raw) != 1:
                    continue
                before, _, after = text.partition(raw)
                if not (re.search(r"(?im)^(?:Table|表)\s*[\dA-Z].{0,300}\s*$", before[-320:])
                        or re.match(r"\s*(?:Table|表)\s*[\dA-Z]", after, re.I)):
                    continue
                local = [r for r in rules if left - 1 <= r.x0 and r.x1 <= right + 1 and top <= r.y0 <= bottom]
                grid = _grid(inside, local, ys[i + 1])
                if grid:
                    text = before + grid + after
                    break
    return text


def aligned_text(pdf_path, parsed):
    """Keep Docling's own Markdown. Replace only exact spans on their original page."""
    if getattr(parsed, "parser", None) != "pymupdf":
        return parsed.text
    text = parsed.text
    try:
        with open_document(pdf_path) as pdf:
            for i, page_text in enumerate(parsed.page_texts):
                if not re.search(r"(?im)^(?:Table|表)\s*[\dA-Z]", page_text):
                    continue
                task_checkpoint()
                try:
                    replacement = _page_text(pdf[i], page_text)
                except (ValueError, RuntimeError, IndexError):
                    continue
                marker = f"[第 {i + 1} 页]\n"
                text = text.replace(marker + page_text, marker + replacement, 1)
    except (OSError, RuntimeError, ValueError):  # The PDF cannot be opened.
        return parsed.text
    return text
