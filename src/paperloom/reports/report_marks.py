"""User-assigned reading marks and importance ratings in the report catalog."""
import logging
from pathlib import Path

from ..papers.reading_state import _locked
from ..utils import read_json, write_json


READING_MARKS = {
    "focus": "重点",
    "to_study": "待精读",
    "skimmed": "略读",
    "unread": "未读",
    "read": "已读",
    "reading": "在读",
}


class ReportMarkStore:
    def __init__(self, output_root: Path):
        self.path = output_root / "report-marks.json"

    def _read(self) -> dict:
        records = read_json(self.path, {})
        if not isinstance(records, dict):
            raise ValueError("报告阅读记录格式错误")
        for entry in records.values():
            if (not isinstance(entry, dict) or not isinstance(entry.get("mark"), str)
                    or entry["mark"] not in READING_MARKS or type(entry.get("rating")) is not int
                    or not 0 <= entry["rating"] <= 5):
                raise ValueError("报告阅读记录格式错误")
        return records

    def snapshot(self) -> dict:
        try:
            return self._read()
        except (OSError, ValueError):
            logging.getLogger(__name__).warning("无法读取报告阅读记录：%s", self.path, exc_info=True)
            return {}

    def update(self, key: str, mark: str | None, rating: int | None) -> dict:
        if mark is None and rating is None:
            raise ValueError("请选择阅读标记或重要程度")
        if mark is not None and mark not in READING_MARKS:
            raise ValueError("无效的阅读标记")
        if rating is not None and (type(rating) is not int or not 0 <= rating <= 5):
            raise ValueError("重要程度应为一至五星，或清空评分")
        with _locked(self.path.with_suffix(".lock")):
            records = self._read()
            entry = records.setdefault(key, {"mark": "unread", "rating": 0})
            if mark is not None:
                entry["mark"] = mark
            if rating is not None:
                entry["rating"] = rating
            write_json(self.path, records)
            return entry
