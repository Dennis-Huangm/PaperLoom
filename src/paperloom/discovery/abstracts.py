from __future__ import annotations

import hashlib
import os
import re
import threading
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from ..config import AppConfig
from ..runtime.model_access.llm import LLMClient
from ..utils import extract_json_object, normalize_space, read_json, write_json
from ..runtime.jobs.task_runtime import task_warning
from ..reports.report_store import (
    StoredReport,
    iter_report_records,
    matching_record,
    matching_report,
    profile_matches,
)
from ..reports.summary_cleaning import clean_summary_text


_CACHE_LOCK = threading.Lock()
_CACHE_VERSION = 3


def _cache_key(config: AppConfig, arxiv_id: str) -> str:
    return f"{config.profile_id or 'default'}::{arxiv_id}"


def _signature(config: AppConfig, paper: dict[str, Any]) -> str:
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
            config.llm.base_url_env,
            os.getenv(config.llm.base_url_env, ""),
        ]
    )
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def _extract_section(markdown: str, heading: str) -> str:
    match = re.search(
        rf"(?ms)^##\s+{re.escape(heading)}\s*\n(.*?)(?=^##\s+|\Z)",
        markdown,
    )
    if match:
        summary = clean_summary_text(normalize_space(
            re.sub(r"(?m)^\s*[-*]\s+", "", re.sub(r"[*_`>]", "", match.group(1)))
        ))
        if summary:
            return summary
    return ""


def _report_section(output_root: Path, profile_id: str, paper: dict, heading: str) -> str:
    report = matching_report(output_root, profile_id, paper)
    if not report:
        return ""
    return _extract_section(report.read_text(encoding="utf-8"), heading)


class _ReportSectionLookup:
    """Lazy single-scan index for fallback report excerpts within one localization pass."""

    def __init__(
        self,
        output_root: Path,
        profile_id: str,
        records: Iterable[StoredReport] | None = None,
    ) -> None:
        self._output_root = output_root
        self._profile_id = profile_id
        self._source_records = records
        self._by_paper: dict[tuple[Any, Any], list[StoredReport]] | None = None
        self._matched_paths: dict[tuple[Any, Any], Path | None] = {}
        self._markdown_cache: dict[Path, str] = {}

    def _ensure_index(self) -> dict[tuple[Any, Any], list[StoredReport]]:
        if self._by_paper is None:
            indexed: dict[tuple[Any, Any], list[StoredReport]] = {}
            records = (
                self._source_records
                if self._source_records is not None
                else iter_report_records(self._output_root)
            )
            for record in records:
                try:
                    if not profile_matches(record.metadata, self._profile_id):
                        continue
                    stored = record.paper
                    key = (stored.get("arxiv_id"), stored.get("version"))
                except (AttributeError, TypeError):
                    continue
                indexed.setdefault(key, []).append(record)
            self._by_paper = indexed
        return self._by_paper

    def section(self, paper: dict[str, Any], heading: str) -> str:
        key = (paper.get("arxiv_id"), paper.get("version"))
        if key not in self._matched_paths:
            bucket = self._ensure_index().get(key)
            if bucket:
                match = matching_record(bucket, self._profile_id, paper)
                self._matched_paths[key] = match.markdown_path if match else None
            else:
                self._matched_paths[key] = None
        report_path = self._matched_paths[key]
        if report_path is None:
            return ""
        markdown = self._markdown_cache.get(report_path)
        if markdown is None:
            markdown = report_path.read_text(encoding="utf-8")
            self._markdown_cache[report_path] = markdown
        return _extract_section(markdown, heading)


def _clip(value: str, maximum: int) -> str:
    value = normalize_space(clean_summary_text(value))
    if len(value) <= maximum:
        return value
    prefix = value[:maximum]
    cut = max(prefix.rfind(mark) for mark in "。！？；")
    if cut >= maximum // 2:
        return prefix[: cut + 1]
    return prefix.rstrip("，、：; ") + "…"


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
            and cached.get("signature") == _signature(config, paper)
            and cached.get("abstract_zh")
            and cached.get("recommendation_detail")
            and (not generate or cached.get("source") == "llm-localization")
        ):
            paper["abstract_zh"] = clean_summary_text(str(cached["abstract_zh"]))
            paper["recommendation_detail"] = clean_summary_text(str(cached["recommendation_detail"]))
        elif not generate and existing_abstract_zh and existing_detail:
            paper["abstract_zh"] = existing_abstract_zh
            paper["recommendation_detail"] = existing_detail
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
            source = "\n\n".join(
                f"ID: {paper.get('arxiv_id', '')}\n标题: {paper.get('title', '')}\n已有短理由: {paper.get('recommendation_reason') or '无'}\n英文摘要: {str(paper.get('abstract') or '')[:2600]}"
                for paper in llm_missing
            )
            try:
                raw = llm.chat(
                    "你是严谨的 AI 论文阅读编辑。只依据提供的标题、摘要和研究兴趣写作，不得夸大贡献或补写结果。",
                    f"""研究方向：{config.profile_name}
研究兴趣：{config.discovery.interest_description or '未单独描述'}
重点关键词：{', '.join(config.discovery.positive_keywords) or '未配置'}

请为以下论文分别生成“摘要精要”和“推荐依据”。

{source}

要求：
1. `abstract_zh`：2-3 句、120-220 字，不逐句翻译；依次交代研究问题、核心方法和摘要中明确给出的关键结果。专有名词、指标和重要数值不得丢失。
2. `recommendation_detail`：2-3 句、100-180 字；明确说明它与上述研究方向的连接点、最值得关注的具体机制/证据，以及可能带来的研究启发。禁止使用“主题相关、值得阅读、具有重要意义”等空泛表述；不要重复“arXiv发现”等检索来源标签。
3. 摘要没有提供数值或局限时不要自行补充。两段文字都不要添加 PDF 页码、原文编号等定位引用，也不要输出 Markdown 分隔线。
4. 只返回 JSON：{{"papers":[{{"id":"arXiv ID","abstract_zh":"摘要精要","recommendation_detail":"推荐依据"}}]}}。""",
                    json_mode=True,
                )
                payload = extract_json_object(raw)
                translated = {
                    str(item.get("id") or ""): {
                        "abstract_zh": _clip(clean_summary_text(str(item.get("abstract_zh") or "")), 220),
                        "recommendation_detail": _clip(
                            clean_summary_text(str(item.get("recommendation_detail") or "")), 180
                        ),
                    }
                    for item in payload.get("papers", [])
                    if item.get("id")
                    and item.get("abstract_zh")
                    and item.get("recommendation_detail")
                }
                if len(translated) < len(llm_missing):
                    task_warning(
                        "LLM 摘要生成",
                        f"模型只返回了 {len(translated)}/{len(llm_missing)} 篇论文的有效摘要，"
                        "缺失部分已使用抽取式结果回退。",
                    )
            except Exception as exc:
                task_warning(
                    "LLM 摘要生成",
                    "中文摘要和推荐依据生成失败，已使用原始摘要或关键词结果回退。"
                    f"请检查 LLM Base URL、模型名和服务状态（{type(exc).__name__}: {exc}）。",
                )
                translated = {}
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
            or _clip(report_lookup.section(paper, "一句话总结"), 220)
        )
        if not abstract_zh:
            abstract_zh = _clip(
                str(
                    paper.get("abstract")
                    or paper.get("recommendation_reason")
                    or ""
                ),
                220,
            )
        recommendation_detail = (
            str(generated.get("recommendation_detail") or "")
            or existing_detail
            or _clip(report_lookup.section(paper, "为什么值得阅读"), 180)
        )
        if not recommendation_detail:
            recommendation_detail = _clip(
                str(paper.get("recommendation_reason") or abstract_zh), 180
            )
        abstract_zh = clean_summary_text(abstract_zh)
        recommendation_detail = clean_summary_text(recommendation_detail)
        paper["abstract_zh"] = abstract_zh
        paper["recommendation_detail"] = recommendation_detail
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
