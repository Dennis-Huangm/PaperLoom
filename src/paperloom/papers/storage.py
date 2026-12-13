from __future__ import annotations

import json
import re
import shutil
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from ..utils import read_json, write_json
from .reading_state import _locked


def write_selection_audit(run_dir: Path, profile_id: str, created_at: datetime, rows: list,
                          search_log: list, sources: dict, scoring: dict) -> str:
    """Keep one immutable per-attempt snapshot, including unsuccessful arXiv queries."""
    queries = {name: state for name, state in sources.items() if name.startswith("arxiv:")}
    selection_id = uuid.uuid4().hex
    write_json(run_dir / f"selection-{profile_id or 'default'}-{selection_id}.json", {
        "profile_id": profile_id, "created_at": created_at.isoformat(), "items": rows,
        "arxiv_queries": queries, "search_log": search_log, "scoring": scoring,
    })
    return selection_id


def published_selection(run_dir: Path, profile_id: str, recommendations: list) -> dict:
    """Match the published batch, never a later failed or simultaneous refresh."""
    if not recommendations:
        return {}
    selection_id = recommendations[0].get("selection_id", "")
    if any(row.get("selection_id", "") != selection_id for row in recommendations):
        return {}
    prefix = f"selection-{profile_id or 'default'}-"
    if selection_id:
        if not isinstance(selection_id, str) or not re.fullmatch(r"[0-9a-f]{32}", selection_id):
            return {}
        paths = [run_dir / f"{prefix}{selection_id}.json"]
    else:
        # Old snapshots have no identifier. Only use an unambiguous full match.
        paths = run_dir.glob(f"{prefix}*.json")

    def identity(row):
        paper = row["paper"]
        return tuple(paper.get(key) for key in ("arxiv_id", "version", "llm_score", "final_score", "title"))

    match = {}
    for path in paths:
        try:
            if path.is_symlink() or not path.is_file():
                continue
            audit = read_json(path)
            if audit.get("profile_id", "") != profile_id:
                continue
            selected = [identity(r) for r in audit["items"] if r.get("selected")]
            published = [identity(r) for r in recommendations]
            if selection_id and selected != published:
                # Partial clearing changes the dashboard, never the saved selection audit.
                retained = set(published)
                if [key for key in selected if key in retained] != published:
                    continue
                for row in audit["items"]:
                    if row.get("selected") and identity(row) not in retained:
                        row["selected"] = False
                audit["partially_cleared"] = True
            elif selected != published:
                continue
            if match:
                return {}
            match = audit
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            continue
    return match


def clear_recommendations(output_root: Path, date_label: str, profile_id: str = "",
                          arxiv_ids: set[str] | None = None) -> None:
    """Remove selected rows (or the whole day), releasing unreferenced dedup IDs."""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_label):
        raise ValueError("日期格式必须为 YYYY-MM-DD")
    date.fromisoformat(date_label)
    if profile_id and not re.fullmatch(r"[\w-]+", profile_id):
        raise ValueError("无效的研究方向")
    root = output_root.resolve()
    folder = root / date_label
    canonical = recommendation_data_path(root, date_label, profile_id)
    legacy = folder / "recommendations.json"
    digest = folder / (f"index-{profile_id}.html" if profile_id else "index.html")
    batch = folder / "batches" / (profile_id or "default")
    state_path = root / (f"state-{profile_id}.json" if profile_id else "state.json")
    paths = [canonical, legacy, digest, folder / "index.html", batch,
             folder / f"no-new-{profile_id or 'default'}.html", state_path]
    if any(path.resolve() != path for path in paths):
        raise ValueError("推荐记录路径不能包含符号链接或目录联接")
    with _locked(output_root / f"publication-{profile_id or 'default'}.lock"):
        payload = read_json(legacy, [])
        if not isinstance(payload, list) or any(not isinstance(item, dict) for item in payload):
            raise ValueError("推荐历史格式错误，已保留原文件")
        rows = read_recommendations(root, date_label, profile_id, strict=True)
        available_ids = {str(row["paper"].get("arxiv_id", "")) for row in rows}
        if arxiv_ids is not None and (not arxiv_ids or not arxiv_ids <= available_ids):
            raise ValueError("所选论文不在当日推荐中，请刷新后重试")
        cleared_ids = available_ids if arxiv_ids is None else arxiv_ids
        kept_rows = [row for row in rows if str(row["paper"].get("arxiv_id", "")) not in cleared_ids]
        retained_ids = retained_recommendation_ids(root, profile_id, excluding_date=date_label)
        released_ids = cleared_ids - retained_ids
        state = read_json(state_path, {})
        if released_ids and state_path.exists():
            if (not isinstance(state, dict) or not isinstance(state.get("processed", []), list)
                    or any(not isinstance(value, str) for value in state.get("processed", []))):
                raise ValueError("已处理状态格式错误，已保留原文件")
            processed = [value for value in state.get("processed", []) if value not in released_ids]
            if processed != state.get("processed", []):
                # Release first: a failed archive write leaves visible history that
                # can be safely cleared again, rather than losing the IDs to release.
                write_json(state_path, {**state, "processed": processed,
                                       "updated_at": datetime.now(timezone.utc).isoformat()})
        # Keep a canonical file, even when empty, to prevent legacy fallback.
        # Untagged legacy rows may also serve other profiles; the tombstone hides
        # them only for the cleared profile without destroying shared history.
        remaining = [item for item in payload
                     if (profile_id and item.get("profile_id") != profile_id)
                     or (arxiv_ids is not None and str((item.get("paper") or {}).get("arxiv_id", "")) not in cleared_ids)]
        write_json(canonical, kept_rows)
        if remaining != payload or not profile_id:
            write_json(legacy, remaining)
            (folder / "index.html").unlink(missing_ok=True)
        digest.unlink(missing_ok=True)
        (folder / f"no-new-{profile_id or 'default'}.html").unlink(missing_ok=True)
        # A partial edit must not erase unrelated historical batch snapshots.
        if arxiv_ids is None and batch.exists():
            shutil.rmtree(batch)


def _recommendation_ids(output_root: Path, date_label: str, profile_id: str) -> set[str]:
    rows = read_recommendations(output_root, date_label, profile_id, strict=True)
    return {str(row["paper"]["arxiv_id"]) for row in rows if row["paper"].get("arxiv_id")}


def retained_recommendation_ids(
    output_root: Path, profile_id: str, *, excluding_date: str
) -> set[str]:
    """Read surviving daily archives, honoring profile scope and empty tombstones."""
    result: set[str] = set()
    for folder in output_root.iterdir():
        if folder.name == excluding_date or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", folder.name):
            continue
        if folder.is_dir():
            result.update(_recommendation_ids(output_root, folder.name, profile_id))
    return result


def recommendation_data_path(
    output_root: Path, date_label: str, profile_id: str = ""
) -> Path:
    """Return the canonical recommendation file for one research profile."""
    filename = f"recommendations-{profile_id}.json" if profile_id else "recommendations.json"
    return output_root / date_label / filename


def read_recommendations(
    output_root: Path, date_label: str, profile_id: str = "", *, strict: bool = False
) -> list[dict[str, Any]]:
    """Read one profile's daily result with legacy-file compatibility."""
    profile_path = recommendation_data_path(output_root, date_label, profile_id)
    legacy_path = output_root / date_label / "recommendations.json"
    source_path = profile_path if profile_path.is_file() else legacy_path
    try:
        payload = read_json(source_path, None)
    except (OSError, json.JSONDecodeError):
        if strict:
            raise ValueError("推荐历史无法读取，已保留原文件") from None
        return []
    if (not isinstance(payload, list) or any(not isinstance(item, dict) for item in payload)
            or (strict and any(not isinstance(item.get("paper"), dict) for item in payload))):
        if strict and source_path.exists():
            raise ValueError("推荐历史格式错误，已保留原文件")
        return []
    if not profile_id:
        return payload
    matching = [
        item for item in payload if str(item.get("profile_id") or "") == profile_id
    ]
    if matching:
        return matching
    if payload and all(not item.get("profile_id") for item in payload):
        return payload
    return []
