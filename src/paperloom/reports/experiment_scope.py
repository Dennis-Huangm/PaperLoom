"""Advisory scope mismatches only. No numerical judgments, retries or prose edits."""
from __future__ import annotations

import re
from typing import Sequence

from ..sources.experiment_context import ExperimentContext
from .report_figures import FigureCue
from .tables import ReportTables

_REFERENCE = re.compile(r'(图|表|\bfigure|\bfig\.?|\btable)\s*(\d{1,5})(?!\d)', re.I)
_FIXED = re.compile(r'\b(?:after|fixed|same|through the) (?:\w+ )?rounds?\b|\b\w+ rounds on\b|固定.{0,4}轮|轮后|相同轮数', re.I)
_TIME = re.compile(r'equal gpu[- ]budget|equal (?:time|budget of (?:\w+ )?(?:gpu )?(?:hour|minute|second))|等(?:时间|\s*GPU)\s*预算|固定时间', re.I)
_VALIDATION = re.compile(r'(?<![a-z])(?:validation|select)(?![a-z])|验证集|选择集', re.I)
_TEST = re.compile(r'(?<![a-z])test(?![a-z])|测试集', re.I)
_ABLATION = re.compile(r'\bablation\b|消融', re.I)


def _conflict(source: str, claim: str) -> str:
    if re.search(r'并非|不是|并不|不能|未必|不意味着|不代表|不说明|而非|没有|并无|[?？]', claim):
        return ''
    if _FIXED.search(source) and not _TIME.search(source):
        if _TIME.search(claim) or re.search(r'轮(?:次|数)?(?:更|较)[多少]|[更较][多少]的?轮次|节省了?轮数', claim):
            return '原文描述固定轮数，请核对是否混入等时间预算或不同轮数的结论。'
    if _TIME.search(source) and not _FIXED.search(source) and _FIXED.search(claim):
        return '原文描述等时间预算，请核对是否误写为固定轮数。'
    if _VALIDATION.search(source) and not _TEST.search(source) and _TEST.search(claim) and not _VALIDATION.search(claim):
        return '原文提到验证或选择集，请核对是否误写为测试集。'
    if _TEST.search(source) and not _VALIDATION.search(source) and _VALIDATION.search(claim) and not _TEST.search(claim):
        return '原文提到测试集，请核对是否误写为验证或选择集。'
    if _ABLATION.search(source) and '主实验' not in source and '主实验' in claim and not _ABLATION.search(claim):
        return '原文标为消融，请核对是否误写为主实验。'
    return ''


def scope_warnings(text: str, cues: Sequence[FigureCue], catalogue: ReportTables,
                   context: ExperimentContext) -> list[str]:
    sources = {}
    for cue in cues:
        if cue.is_numbered_experiment:
            mention = context.figures.get(cue.number)
            sources['图', cue.number] = (mention.section if mention else cue.section) + ' ' + cue.caption
    for table in catalogue.tables:
        mention = context.tables.get(table.number)
        sources['表', table.number] = (mention.section if mention else '') + ' ' + table.caption
    warnings = []
    for paragraph in re.split(r'\n\s*\n', text):
        refs = list(_REFERENCE.finditer(paragraph))
        if len(refs) != 1 or len(paragraph) > 600 or paragraph.lstrip().startswith(('|', '#', ':::')):
            continue
        ref = refs[0]
        label = '图' if ref[1].lower().startswith(('图', 'fig')) else '表'
        number = int(ref[2])
        source = sources.get((label, number))
        if source and (message := _conflict(source, paragraph)):
            warnings.append(f'{label} {number}：{message}')
    return list(dict.fromkeys(warnings))
