"""Run cloud backups and imports beside the task queue, and start the daily backup.

Uploads are network-bound and stream from disk, so they do not take the low-memory task
slot that model work uses. One backup or import runs at a time on its own thread.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
import threading
from typing import Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ...config import load_config
from ...papers.cloud_backup import STATE, CloudBackup, CloudBackupError, size_label
from ...runtime.webdav import WebDavError
from ...utils import read_json, write_json
from .task_runtime import TaskCancelled, TaskHooks, bind_task_hooks

POLL_SECONDS = 60
# A failed daily backup (a busy lease, a network error) is tried again later the same day.
DAILY_ATTEMPTS = 3
DAILY_RETRY = timedelta(minutes=30)
log = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class CloudBackupRunner:
    def __init__(self, config_path: Path, *, service: Callable[[], CloudBackup] | None = None,
                 now: Callable[[], datetime] = _now):
        self.config_path = Path(config_path).resolve()
        self.state = self.config_path.parent / STATE
        self.service = service or (lambda: CloudBackup(self.config_path))
        self.now = now
        self.lock = threading.Lock()
        self.cancel = threading.Event()
        self.stopping = threading.Event()
        self.worker: threading.Thread | None = None
        self.poller: threading.Thread | None = None
        self.current: dict | None = None

    @property
    def busy(self) -> bool:
        return self.worker is not None and self.worker.is_alive()

    def _history(self) -> dict:
        value = read_json(self.state / "status.json", None)
        return value if isinstance(value, dict) else {}

    def status(self) -> dict:
        with self.lock:
            current = dict(self.current) if self.current else None
            history = self._history()
        service = self.service()
        return {"running": current, "backup": history.get("backup"), "import": history.get("import"),
                "pending_import": service.pending_import(), "applied": read_json(self.state / "applied.json", None),
                "configured": service.configured(), "device": service.device()}

    def start(self, kind: str, *, snapshot: str = "", trigger: str = "manual") -> None:
        if kind not in {"backup", "import"}:
            raise ValueError(kind)
        with self.lock:
            if self.busy:
                raise CloudBackupError("已有云端备份或导入正在进行")
            if self.stopping.is_set():
                raise CloudBackupError("服务正在关闭")
            self.cancel.clear()
            self.current = {"kind": kind, "trigger": trigger, "detail": "正在准备…", "percent": 0,
                            "started_at": self.now().isoformat()}
            self.worker = threading.Thread(target=self._run, args=(kind, snapshot, trigger, self.current["started_at"]),
                                           name="paperloom-cloud-backup", daemon=True)
            self.worker.start()

    def stop(self) -> None:
        self.cancel.set()

    def _progress(self, detail: str, percent: int | None) -> None:
        with self.lock:
            if self.current is not None:
                self.current.update(detail=detail, percent=percent if percent is not None else self.current["percent"])

    def _run(self, kind: str, snapshot: str, trigger: str, started_at: str) -> None:
        record: dict = {"trigger": trigger, "started_at": started_at, "warnings": []}
        hooks = TaskHooks(progress=self._progress,
                          warning=lambda component, message: record["warnings"].append(message),
                          is_cancelled=lambda: self.cancel.is_set() or self.stopping.is_set())
        try:
            with bind_task_hooks(hooks):
                service = self.service()
                result = service.backup() if kind == "backup" else service.prepare_import(snapshot)
            record.update(ok=True, result=result, message=_summary(kind, result))
        except TaskCancelled:
            record.update(ok=False, message="已停止，已上传的内容下次备份会继续使用" if kind == "backup" else "已停止导入")
        except (CloudBackupError, WebDavError, OSError, ValueError) as exc:
            record.update(ok=False, message=str(exc))
        except Exception as exc:  # Keep the thread's failure visible instead of losing it.
            log.exception("云端%s失败", "备份" if kind == "backup" else "导入")
            record.update(ok=False, message=f"{type(exc).__name__}: {exc}")
        finally:
            record["finished_at"] = self.now().isoformat()
            with self.lock:
                self.current = None
                history = self._history()
                history[kind] = record
                if trigger == "auto" and isinstance(history.get("daily"), dict):
                    history["daily"]["done"] = bool(record.get("ok"))
                write_json(self.state / "status.json", history)

    def tick(self, now: datetime | None = None) -> bool:
        """Start the daily backup once its time has passed; True when one started.

        A failed attempt is retried after half an hour, up to three attempts a day.
        """
        app = load_config(self.config_path)
        settings = app.cloud_backup
        if not settings.auto or not self.service().configured() or self.busy:
            return False
        try:
            zone = ZoneInfo(app.timezone)
        except (ZoneInfoNotFoundError, ValueError):
            zone = timezone.utc
        moment = now or self.now()
        local = moment.astimezone(zone)
        hour, minute = map(int, settings.time.split(":"))
        if (local.hour, local.minute) < (hour, minute):
            return False
        with self.lock:
            history = self._history()
            daily = history.get("daily") if isinstance(history.get("daily"), dict) else {}
            if daily.get("date") != local.date().isoformat():
                daily = {"date": local.date().isoformat(), "attempts": 0, "done": False}
            retry_at = daily.get("retry_at")
            if (daily["done"] or daily["attempts"] >= DAILY_ATTEMPTS
                    or retry_at and moment < datetime.fromisoformat(retry_at)):
                return False
            daily.update(attempts=daily["attempts"] + 1, retry_at=(moment + DAILY_RETRY).isoformat())
            history["daily"] = daily
            write_json(self.state / "status.json", history)
        try:
            self.start("backup", trigger="auto")
        except CloudBackupError:
            return False
        return True

    def start_schedule(self) -> None:
        def poll() -> None:
            while not self.stopping.wait(POLL_SECONDS):
                try:
                    self.tick()
                except Exception:
                    log.exception("自动云端备份检查失败")
        self.poller = threading.Thread(target=poll, name="paperloom-cloud-schedule", daemon=True)
        self.poller.start()

    def close(self, timeout: float = 20.0) -> None:
        self.stopping.set()
        for thread in (self.poller, self.worker):
            if thread is not None:
                thread.join(timeout=timeout)


def _summary(kind: str, result: dict) -> str:
    if kind == "import":
        return (f"已下载并校验 {result['files']} 个文件（{size_label(result['bytes'])}），"
                "重启服务后替换为这份备份")
    if result["snapshot"] is None and not result["uploaded"]:
        return f"资料没有变化，云端已有最新备份（{result['files']} 个文件）"
    text = f"已备份 {result['files']} 个文件（{size_label(result['bytes'])}），本次上传 {size_label(result['uploaded'])}"
    if result["missing"]:
        text += f"，另有 {result['missing']} 个文件未能上传，下次会继续"
    if result["removed_snapshots"]:
        text += f"，清理了 {result['removed_snapshots']} 份旧备份"
    return text
