"""Locate and encode complete figure panels above a PDF caption."""
from __future__ import annotations

import re
from pathlib import Path

import pymupdf as fitz


def overlaps_horizontally(rect: fitz.Rect, region: fitz.Rect) -> bool:
    return min(rect.x1, region.x1) - max(rect.x0, region.x0) > 4


def _outer_boxes(drawings):
    # A plot can have dozens of nested axis clips. The outermost box
    # includes axis labels and legends that those clips omit.
    level = None
    for drawing in drawings:
        if level is not None and drawing["level"] > level:
            continue
        level = None
        if drawing["type"] == "clip":
            level = drawing["level"]
            yield drawing["scissor"]


def _aligned_clip(drawings, caption, floor, line):
    tolerance = min(16, caption.width * 0.05)
    boxes = []
    for box in _outer_boxes(drawings):
        if box.y0 < floor or box.y1 > caption.y0 + 1 or box.height < 2 * line:
            continue
        aligned = abs(box.x0 - caption.x0) <= tolerance and abs(box.x1 - caption.x1) <= tolerance
        # A centered figure may be narrower than its full-line caption or
        # wider than a short caption. A single side panel is not centered.
        centered = (abs((box.x0 + box.x1) - (caption.x0 + caption.x1)) <= max(2 * line, .1 * caption.width)
                    and 0.55 * caption.width <= box.width <= 1.5 * caption.width)
        if aligned or centered:
            boxes.append(box)
    bounds = fitz.Rect()
    for box in sorted(boxes, key=lambda r: r.y1, reverse=True):
        if (bounds.y0 if bounds else caption.y0) - box.y1 > max(20, 2.6 * line):
            break
        bounds |= box
    if bounds.height < 4 * line:
        return None
    return fitz.Rect(bounds.x0 - 4, max(floor, bounds.y0 - 4),
                     bounds.x1 + 4, min(caption.y0, bounds.y1 + 3))


def _block_text(block):
    return " ".join("".join(s["text"] for s in ln["spans"]) for ln in block["lines"]).strip()


def _text_boundary(blocks, region, floor, line, visuals):
    """Find the end of nearby prose, not tiny icons embedded in the prose."""
    table_top = None
    # Prompt examples can contain paragraphs of their own inside a frame.
    frames = [r for r in visuals if 0 <= region.y1 - r.y1 <= 3 * line and r.height > 4 * line]
    for block in blocks:
        rect = fitz.Rect(block["bbox"])
        if not (floor < rect.y1 < region.y1 - 4 * line and overlaps_horizontally(rect, region)):
            continue
        lines = block.get("lines", [])
        if any(frame.contains(rect) for frame in frames):
            continue
        text = _block_text(block)
        if re.match(r"(?i)^table\s+\d+[.:|]", text):
            table_top = max(table_top or 0, rect.y1)
        elif re.search(r"\b(?:Project Page|Homepage|Correspondence)\b", text, re.I):
            floor = max(floor, rect.y1 + 1)
        elif (re.match(r"^\d+(?:\.\d+)+\s+[A-Z]", text)
              and lines[0]["spans"][0]["flags"] & 16):
            floor = max(floor, rect.y1 + 1)
        elif (len(lines) >= 3 and len(text) > 180 and rect.width > region.width * 0.7
              and all(ln["bbox"][2] - ln["bbox"][0] > region.width * 0.65 for ln in lines[:-1])
              and text.endswith((".", "。"))):
            floor = max(floor, rect.y1 + 1)
    return floor, table_top


def _panel_labels(blocks, region, line):
    """Include subcaptions/typeset column headers outside imported graphics."""
    labels = []
    for block in blocks:
        box = fitz.Rect(block["bbox"])
        if (box.x0 < region.x0 - 2 or box.x1 > region.x1 + 2
                or box.y0 < region.y0 or box.y1 > region.y1):
            continue
        lines = block["lines"]
        # A row of short strings sharing a baseline above the panel grid.
        columns = (len(lines) >= 3 and box.height <= 3 * line and box.width > .55 * region.width
                   and all(ln["bbox"][2] - ln["bbox"][0] < .4 * region.width for ln in lines)
                   and not re.search(r"\d+\.\d+\s+\d+\.\d+", _block_text(block)))
        if columns or re.match(r"^\([a-zA-Z0-9]\)\s", _block_text(block)):
            labels.append(box)
    return labels


def _cluster_clip(page, drawings, blocks, caption, floor, line, neighbors):
    """Fallback for bitmaps and diagrams without an aligned outer box."""
    region = fitz.Rect(caption.x0 - 3, floor, caption.x1 + 3, caption.y0)
    images = [fitz.Rect(info["bbox"]) for info in page.get_image_info()]
    visuals = list(images)
    visuals.extend(d["rect"] for d in drawings if d["type"] not in ("clip", "group") and d.get("rect"))
    floor, table_top = _text_boundary(blocks, region, floor, line, visuals)
    region.y0 = floor
    # Short, left-aligned captions sometimes cover only the first bitmap
    # of a tiled figure. Extend through adjacent panels on the same row.
    panels = [r for r in images if r.y0 >= floor and r.y1 <= caption.y0 + 4
              and min(r.width, r.height) >= 3 * line
              and not any(overlaps_horizontally(r, other) for other in neighbors)]
    for seed in panels:
        if not overlaps_horizontally(seed, caption) or caption.y0 - seed.y1 > max(35, 3.5 * line):
            continue
        row = [r for r in panels if abs(r.y0 - seed.y0) <= line and abs(r.y1 - seed.y1) <= line]
        for panel in sorted(row, key=lambda r: abs(r.x0 - seed.x0)):
            if panel.x0 <= region.x1 + 2 * line and panel.x1 >= region.x0 - 2 * line:
                region.x0 = min(region.x0, panel.x0 - 3)
                region.x1 = max(region.x1, panel.x1 + 3)
    candidates = [r for r in visuals if r.y0 >= floor and r.y1 <= caption.y0 + 4
                  and overlaps_horizontally(r, region)
                  and not any(overlaps_horizontally(r, other) for other in neighbors)]
    # A table's horizontal rules can sit within one line of the illustration.
    # Stop before the rules only when there is a table caption above them.
    top = caption.y0
    # Descriptions below side-by-side panels may span multiple lines.
    for label in _panel_labels(blocks, region, line):
        if 0 <= caption.y0 - label.y1 <= 1.5 * line:
            top = min(top, label.y0)
    label_top = top
    for rect in sorted(candidates, key=lambda r: r.y1, reverse=True):
        if top - rect.y1 > max(35, 3.5 * line):
            break
        if (table_top is not None and table_top < rect.y0 < top - 2
                and rect.height < 1.5 and rect.width > 0.65 * caption.width
                and caption.y0 - top > 4 * line):
            floor = max(floor, rect.y1 + 1)
            break
        top = min(top, rect.y0)
        region.x0 = min(region.x0, rect.x0 - 3)
        region.x1 = max(region.x1, rect.x1 + 3)
    if top == label_top:
        return fitz.Rect()
    # A short caption can be much narrower than the panel headers. Recheck
    # their horizontal extent after growing the region to the artwork.
    region.y0 = floor
    for box in sorted(_panel_labels(blocks, region, line), key=lambda r: r.y1, reverse=True):
        if box.y0 >= floor and abs(box.y1 - top) <= 1.2 * line:
            top = min(top, box.y0)
    return fitz.Rect(region.x0, max(floor, top - 5), region.x1, caption.y0 - 2)


def _trim_blank_edges(page, clip):
    """Use a low-resolution ink mask to reject blank crops and trim large margins."""
    zoom = min(1.0, 320 / max(clip.width, clip.height))
    mask = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), clip=clip, colorspace=fitz.csGRAY, alpha=False)
    pixels = mask.samples
    white = bytes(range(248, 256))
    ink = []
    for offset in range(0, len(pixels), mask.width):
        row = pixels[offset:offset + mask.width]
        left = mask.width - len(row.lstrip(white))
        if left < mask.width:
            ink.append((offset // mask.width, left, len(row.rstrip(white))))
    if not ink:
        return fitz.Rect()
    left, right = min(x for _, x, _ in ink), max(x for _, _, x in ink)
    top, bottom = ink[0][0], ink[-1][0] + 1
    return fitz.Rect(
        (mask.x + left) / zoom - 4 if left > mask.width * .14 else clip.x0,
        (mask.y + top) / zoom - 4 if top > mask.height * .14 else clip.y0,
        (mask.x + right) / zoom + 4 if right < mask.width * .86 else clip.x1,
        (mask.y + bottom) / zoom + 4 if bottom < mask.height * .86 else clip.y1,
    ) & clip


def figure_clip(page, drawings, blocks, caption, floor, body_size, captions):
    line = max(8, min(14, body_size))
    neighbors = [r for _, _, r in captions
                 if abs(r.y0 - caption.y0) < line and not overlaps_horizontally(r, caption)]
    clip = _aligned_clip(drawings, caption, floor, line)
    if clip is None or any(overlaps_horizontally(clip, other) for other in neighbors):
        clip = _cluster_clip(page, drawings, blocks, caption, floor, line, neighbors)
    elif caption.y0 - clip.y1 > line:
        below = fitz.Rect(clip.x0, clip.y1 - 3, clip.x1, caption.y0)
        if _panel_labels(blocks, below, line):
            clip.y1 = caption.y0 - 2
    clip = clip & page.rect
    if clip.is_empty or clip.height < 4 * line:
        return fitz.Rect()
    clip = _trim_blank_edges(page, clip)
    if min(clip.width, clip.height) < 3 * line:
        return fitz.Rect()
    return clip


def save_figure(page: fitz.Page, clip: fitz.Rect, path: Path) -> Path:
    """Keep text and sparse line plots lossless. Compress dense photographic panels."""
    scale = min(5.0, 1920 / max(clip.width, clip.height))
    pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=clip, alpha=False)
    data = pix.tobytes("png")
    if len(data) > max(400_000, pix.width * pix.height * 0.4):
        jpeg = pix.tobytes("jpeg", jpg_quality=95)
        if len(jpeg) < 0.8 * len(data):
            path, data = path.with_suffix(".jpg"), jpeg
    path.write_bytes(data)
    return path
