from __future__ import annotations

import hashlib
import os
import re
import threading
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from ..config import AppConfig, LLMConfig
from ..runtime.model_access.llm import LLMClient
from ..runtime.model_access.model_connection import connection_address
from ..runtime.model_access.paper_batches import BatchPaperIds, paper_prompt_batches
from ..utils import extract_json_object, normalize_space, read_json, write_json
from ..runtime.jobs.task_runtime import task_checkpoint, task_subprogress, task_warning
from ..reports.report_store import (
    ReportLookup,
    StoredReport,
    iter_report_records,
)
from ..reports.report_excerpts import METHOD_BLOCK
from ..reports.summary_cleaning import clean_summary_text


_CACHE_LOCK = threading.Lock()
_CACHE_VERSION = 3
_LOCALIZE_BATCH_MAX_PAPERS = 8
_LOCALIZE_BATCH_MAX_CHARS = 16_000
_LOCALIZE_RETRY_MAX_PAPERS = 4
_LOCALIZE_RETRY_MAX_CHARS = 10_000
_LLM_ABSTRACT_MAX_CHARS = 480
_LLM_DETAIL_MAX_CHARS = 360
_FALLBACK_ABSTRACT_MAX_CHARS = 420
_FALLBACK_DETAIL_MAX_CHARS = 280
_SENTENCE_END_RE = re.compile(r"[。！？；]|(?<![0-9])[.!?](?=\s|$)")
_TRAILING_WORD_RE = re.compile(r"[A-Za-z0-9_./%-]+$")

_LOCALIZE_SYSTEM_PROMPT = (
    "你是严谨的 AI 论文阅读编辑。只依据提供的标题、摘要和研究兴趣写作，不得夸大贡献或补写结果。\n"
    "请为输入中的每一篇论文分别生成“摘要精要”(`abstract_zh`)和“推荐依据”(`recommendation_detail`)，不得遗漏任何一篇。\n"
    "要求：\n"
    "1. `abstract_zh`：2-3 句、120-220 字，不逐句翻译；依次交代研究问题、核心方法和摘要中明确给出的关键结果。专有名词、指标和重要数值不得丢失。\n"
    "2. `recommendation_detail`：2-3 句、100-180 字；明确说明它与研究方向的连接点、最值得关注的具体机制/证据，以及可能带来的研究启发。禁止使用“主题相关、值得阅读、具有重要意义”等空泛表述；不要重复“arXiv发现”等检索来源标签。\n"
    "3. 摘要没有提供数值或局限时不要自行补充。两段文字都不要添加 PDF 页码、原文编号等定位引用，也不要输出 Markdown 分隔线。\n"
    '4. 只返回 JSON：{"papers":[{"id":"原样复制输入中的 arXiv ID","abstract_zh":"摘要精要","recommendation_detail":"推荐依据"}]}。'
)

_LOCALIZE_PROMPT_TAIL = (
    '\n\n请逐篇覆盖上面给出的全部论文，不要遗漏。只返回 JSON：'
    '{"papers":[{"id":"arXiv ID","abstract_zh":"摘要精要","recommendation_detail":"推荐依据"}]}。'
)


def _cache_key(config: AppConfig, arxiv_id: str) -> str:
    return f"{config.profile_id or 'default'}::{arxiv_id}"


def _with_discovery_note(detail: str, paper: dict[str, Any]) -> str:
    """Append how active search found the paper; the cache keeps only the model's text."""
    note = str(paper.get("discovery_note") or "").strip()
    return f"{detail} {note}".strip() if note and note not in detail else detail


def _signature(config: AppConfig, paper: dict[str, Any], *, address_variable: str | None = None) -> str:
    """Identify the inputs of one localization; the service is its address.

    ``address_variable`` reproduces older entries, which hashed the variable that holds
    the address and its value instead.
    """
    service = ([connection_address(config.llm)] if address_variable is None
               else [address_variable, os.getenv(address_variable, "")])
    source = "\n".join(
        [
            str(_CACHE_VERSION),
            config.profile_id,
            config.profile_name,
            config.discovery.interest_description,
            "|".join(config.discovery.positive_keywords),
            str(paper.get("title", "")),
            str(paper.get("abstract", "")),
            str(paper.get("version")),
            config.llm.model,
            *service,
        ]
    )
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def _known_signatures(config: AppConfig, paper: dict[str, Any]) -> set[str]:
    # Entries from before connections were pinned to presets used the configured or
    # default variable name; tasks pinned to a preset read the preset's own variable.
    variables = {config.llm.base_url_env, LLMConfig().base_url_env}
    return {_signature(config, paper)} | {_signature(config, paper, address_variable=name) for name in variables}


def _extract_section(markdown: str, heading: str) -> str:
    match = re.search(
        rf"(?ms)^##\s+{re.escape(heading)}\s*\n(.*?)(?=^##\s+|\Z)",
        markdown,
    )
    if match:
        summary = clean_summary_text(normalize_space(
            re.sub(r"(?m)^\s*[-*]\s+", "", re.sub(r"[*_`>]", "", METHOD_BLOCK.sub("", match.group(1))))
        ))
        if summary:
            return summary
    return ""


class _ReportSectionLookup:
    """Lazy single-scan index for fallback report excerpts within one localization pass."""

    def __init__(
        self,
        output_root: Path,
        profile_id: str,
        records: Iterable[StoredReport] | None = None,
    ) -> None:
        self._reports = ReportLookup(records if records is not None else iter_report_records(output_root), profile_id)
        self._markdown_cache: dict[tuple, str] = {}

    def section(self, paper: dict[str, Any], heading: str) -> str:
        key = (paper.get("arxiv_id"), paper.get("version"))
        if key not in self._markdown_cache:
            path = self._reports.markdown(paper)
            try:
                self._markdown_cache[key] = path.read_text(encoding="utf-8") if path else ""
            except FileNotFoundError:
                self._markdown_cache[key] = ""
        markdown = self._markdown_cache[key]
        return _extract_section(markdown, heading)


def _looks_clipped(entry: dict[str, Any]) -> bool:
    return any(
        str(entry.get(field) or "").rstrip().endswith(("…", "..."))
        for field in ("abstract_zh", "recommendation_detail")
    )


def _clip(value: str, maximum: int) -> str:
    value = normalize_space(clean_summary_text(value))
    if len(value) <= maximum:
        return value
    prefix = value[:maximum]
    sentence_cuts = [
        match.start()
        for match in _SENTENCE_END_RE.finditer(value[: maximum + 1])
        if match.start() < maximum
    ]
    if sentence_cuts and sentence_cuts[-1] >= maximum // 2:
        return prefix[: sentence_cuts[-1] + 1]
    if re.match(r"[A-Za-z0-9_./%-]", value[maximum]):
        trimmed = _TRAILING_WORD_RE.sub("", prefix)
        if len(trimmed.rstrip()) >= maximum // 2:
            prefix = trimmed
    return prefix.rstrip("，、：,:;（( ") + "…"


def _paper_localization_block(paper: dict[str, Any]) -> str:
    return (
        f"ID: {paper.get('arxiv_id', '')}\n"
        f"标题: {paper.get('title', '')}\n"
        f"已有短理由: {paper.get('recommendation_reason') or '无'}\n"
        f"英文摘要: {str(paper.get('abstract') or '')[:2600]}"
    )


def _request_localization_batch(
    llm: LLMClient,
    header: str,
    batch: list[tuple[dict[str, Any], str]],
) -> dict[str, dict[str, str]]:
    task_checkpoint()
    source = "\n\n".join(block for _, block in batch)
    raw = llm.chat(
        _LOCALIZE_SYSTEM_PROMPT,
        f"{header}{source}{_LOCALIZE_PROMPT_TAIL}",
        json_mode=True,
    )
    payload = extract_json_object(raw)
    rows = payload.get("papers") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ValueError("模型未返回有效摘要列表")
    batch_ids = BatchPaperIds(
        str(paper.get("arxiv_id") or "")
        for paper, _ in batch
        if paper.get("arxiv_id")
    )
    parsed: dict[str, dict[str, str]] = {}
    for item in rows:
        if not isinstance(item, dict):
            continue
        matched_id = batch_ids.match(str(item.get("id") or ""))
        if not matched_id:
            continue
        abstract_zh = _clip(
            clean_summary_text(str(item.get("abstract_zh") or "")),
            _LLM_ABSTRACT_MAX_CHARS,
        )
        detail = _clip(
            clean_summary_text(str(item.get("recommendation_detail") or "")),
            _LLM_DETAIL_MAX_CHARS,
        )
        if abstract_zh and detail:
            parsed[matched_id] = {
                "abstract_zh": abstract_zh,
                "recommendation_detail": detail,
            }
    return parsed


def localize_abstracts(
    config: AppConfig,
    output_root: Path,
    recommendations: list[dict[str, Any]],
    generate: bool = True,
    *,
    report_records: Iterable[StoredReport] | None = None,
) -> None:
    """Attach cached, polished Chinese abstracts to recommendation paper payloads."""
    if not recommendations:
        return
    cache_path = output_root / "abstract-translations.json"
    with _CACHE_LOCK:
        cache = read_json(cache_path, {}) or {}
    report_lookup = _ReportSectionLookup(output_root, config.profile_id, report_records)
    missing: list[dict[str, Any]] = []
    for item in recommendations:
        paper = item.get("paper") or {}
        arxiv_id = str(paper.get("arxiv_id") or "")
        cache_key = _cache_key(config, arxiv_id)
        cached = cache.get(cache_key) or {}
        existing_abstract_zh = clean_summary_text(str(paper.get("abstract_zh") or ""))
        existing_detail = clean_summary_text(str(paper.get("recommendation_detail") or ""))
        if (
            cached.get("version") == _CACHE_VERSION
            and cached.get("signature") in _known_signatures(config, paper)
            and cached.get("abstract_zh")
            and cached.get("recommendation_detail")
            and (
                not generate
                or (
                    cached.get("source") == "llm-localization"
                    and not _looks_clipped(cached)
                )
            )
        ):
            paper["abstract_zh"] = clean_summary_text(str(cached["abstract_zh"]))
            paper["recommendation_detail"] = _with_discovery_note(
                clean_summary_text(str(cached["recommendation_detail"])), paper)
        elif not generate and existing_abstract_zh and existing_detail:
            paper["abstract_zh"] = existing_abstract_zh
            paper["recommendation_detail"] = _with_discovery_note(existing_detail, paper)
        elif (
            paper.get("abstract")
            or existing_abstract_zh
            or existing_detail
            or report_lookup.section(paper, "一句话总结")
            or report_lookup.section(paper, "为什么值得阅读")
        ):
            missing.append(paper)

    translated: dict[str, dict[str, str]] = {}
    llm_missing = [paper for paper in missing if paper.get("abstract")]
    if generate and llm_missing:
        llm = LLMClient(config.llm)
        if llm.enabled:
            header = (
                f"研究方向：{config.profile_name}\n"
                f"研究兴趣：{config.discovery.interest_description or '未单独描述'}\n"
                f"重点关键词：{', '.join(config.discovery.positive_keywords) or '未配置'}\n\n"
                "请为以下论文分别生成“摘要精要”和“推荐依据”。\n\n"
            )
            overhead = len(header) + len(_LOCALIZE_PROMPT_TAIL)
            batch_errors: list[Exception] = []
            errored_ids: set[str] = set()
            try:
                batches = paper_prompt_batches(
                    llm_missing, _paper_localization_block,
                    overhead_chars=overhead,
                    max_papers=_LOCALIZE_BATCH_MAX_PAPERS,
                    max_chars=_LOCALIZE_BATCH_MAX_CHARS,
                )
                total_batches = max(1, len(batches))
                for batch_index, batch in enumerate(batches, start=1):
                    task_subprogress(
                        f"正在生成中文摘要与推荐依据（第 {batch_index}/{total_batches} 批，共 {len(llm_missing)} 篇）…",
                        round(85 * (batch_index - 1) / total_batches),
                    )
                    try:
                        translated.update(_request_localization_batch(llm, header, batch))
                    except Exception as exc:
                        batch_errors.append(exc)
                        errored_ids.update(
                            str(paper.get("arxiv_id") or "")
                            for paper, _ in batch
                            if paper.get("arxiv_id")
                        )

                omitted = [
                    paper
                    for paper in llm_missing
                    if str(paper.get("arxiv_id") or "") not in translated
                    and str(paper.get("arxiv_id") or "") not in errored_ids
                ]
                if omitted:
                    task_subprogress(f"正在补齐遗漏的 {len(omitted)} 篇中文摘要…", 92)
                    for retry_batch in paper_prompt_batches(
                        omitted, _paper_localization_block,
                        overhead_chars=overhead,
                        max_papers=_LOCALIZE_RETRY_MAX_PAPERS,
                        max_chars=_LOCALIZE_RETRY_MAX_CHARS,
                    ):
                        try:
                            translated.update(
                                _request_localization_batch(llm, header, retry_batch)
                            )
                        except Exception as exc:
                            batch_errors.append(exc)
                task_subprogress("中文摘要生成完成", 100)

                if not translated and batch_errors:
                    first_error = batch_errors[0]
                    task_warning(
                        "LLM 摘要生成",
                        "中文摘要和推荐依据生成失败，已使用原始摘要或关键词结果回退。"
                        f"请检查 LLM Base URL、模型名和服务状态（{type(first_error).__name__}: {first_error}）。",
                    )
                elif len(translated) < len(llm_missing):
                    detail_suffix = ""
                    if batch_errors:
                        first_error = batch_errors[0]
                        detail_suffix = (
                            f"（部分批次失败：{type(first_error).__name__}: {first_error}）"
                        )
                    task_warning(
                        "LLM 摘要生成",
                        f"模型只返回了 {len(translated)}/{len(llm_missing)} 篇论文的有效摘要，"
                        f"缺失部分已使用抽取式结果回退{detail_suffix}。",
                    )
            finally:
                client = getattr(llm, "client", None)
                if client is not None:
                    client.close()

    cache_updates: dict[str, dict[str, Any]] = {}
    for paper in missing:
        arxiv_id = str(paper.get("arxiv_id") or "")
        generated = translated.get(arxiv_id) or {}
        existing_abstract_zh = (
            clean_summary_text(str(paper.get("abstract_zh") or "")) if not generate else ""
        )
        existing_detail = (
            clean_summary_text(str(paper.get("recommendation_detail") or "")) if not generate else ""
        )
        abstract_zh = (
            str(generated.get("abstract_zh") or "")
            or existing_abstract_zh
            or _clip(
                report_lookup.section(paper, "一句话总结"),
                _FALLBACK_ABSTRACT_MAX_CHARS,
            )
        )
        if not abstract_zh:
            abstract_zh = _clip(
                str(
                    paper.get("abstract")
                    or paper.get("recommendation_reason")
                    or ""
                ),
                _FALLBACK_ABSTRACT_MAX_CHARS,
            )
        recommendation_detail = (
            str(generated.get("recommendation_detail") or "")
            or existing_detail
            or _clip(
                report_lookup.section(paper, "为什么值得阅读"),
                _FALLBACK_DETAIL_MAX_CHARS,
            )
        )
        if not recommendation_detail:
            recommendation_detail = _clip(
                str(paper.get("recommendation_reason") or abstract_zh),
                _FALLBACK_DETAIL_MAX_CHARS,
            )
        abstract_zh = clean_summary_text(abstract_zh)
        recommendation_detail = clean_summary_text(recommendation_detail)
        paper["abstract_zh"] = abstract_zh
        paper["recommendation_detail"] = _with_discovery_note(recommendation_detail, paper)
        if generate:
            cache_updates[_cache_key(config, arxiv_id)] = {
                "version": _CACHE_VERSION,
                "signature": _signature(config, paper),
                "abstract_zh": abstract_zh,
                "recommendation_detail": recommendation_detail,
                "source": "llm-localization" if arxiv_id in translated else "fallback",
            }
    if cache_updates:
        with _CACHE_LOCK:
            latest_cache = read_json(cache_path, {}) or {}
            latest_cache.update(cache_updates)
            write_json(cache_path, latest_cache)
