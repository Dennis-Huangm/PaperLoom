"""Keep the role of each observation explicit in the compact Markdown dossier."""
from __future__ import annotations

import json
import re

from .tables.table_markdown import markdown_lines

EXPERIMENT_FACT_GUIDANCE = """关键实证结论用下列单行结构替代普通结果要点（不要另抄表格，不用代码围栏）：
- 实验记录：{"条件":"图表号、数据集、模型、划分、预算与统计单位","指标":"名称、方向与单位","参考":["参照名称及原值"],"候选":["被评对象名称及原值"],"结果":"谁相对谁、绝对值或相对变化","边界":"适用范围、混杂或不确定性"} [[证据ID:P页-S段]]
每条只写一个可比较的设置，JSON 字段值为字符串，参考和候选为字符串数组，每个对象一项。运行示例也按此格式记录；未编辑的原始项、父项或对照组单列为参考，不计入候选数。不同指标的最优者、不同预算、分母、划分、置信水平或估计目标不要混写。留出未使用样本、失败输出和统计子集若有说明须保留。无依据字段省略，无实验不造记录。把短锚点写在 JSON 后，必须覆盖实际数值及其条件；跨段或跨页时同时引用相关片段，不要只引图注或前半句。"""

_FIELDS = ('条件', '指标', '参考', '候选', '结果', '边界')
_RECORD = re.compile(r'^([ \t]*[-*] +)实验记录[：:]\s*(\{.*\})(.*)$')


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError('Ambiguous experiment fields')
    return fields


def _render_record(line: str) -> str:
    match = _RECORD.match(line)
    if not match:
        return line
    try:
        fields = json.loads(match[2], object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        return line
    if not isinstance(fields, dict) or not fields or fields.keys() - set(_FIELDS):
        return line
    parts = []
    for name in _FIELDS:
        if name not in fields:
            continue
        value = fields[name]
        if name in ('参考', '候选'):
            if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
                return line
            if not value:
                continue
            value = '；'.join(value)
        if not isinstance(value, str) or not value.strip() or re.search(r'[\x00-\x1f\ud800-\udfff]', value):
            return line
        label = '参考（不计入候选）' if name == '参考' and fields.get('候选') else name
        parts.append(f'【{label}】{value}')
    if not parts:
        return line
    return match[1] + '实验记录：' + ' '.join(parts) + match[3] + line[match.end():]


def render_experiment_facts(note: str) -> str:
    """Do not infer values, reclassify objects or rewrite malformed, legacy or fenced notes."""
    return ''.join(line if fenced else _render_record(line) for _, line, fenced in markdown_lines(note))
