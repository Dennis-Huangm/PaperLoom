"""Incremental, deduplicated backups of this installation to a WebDAV folder, and imports.

Repository layout in the configured folder::

    repository.json                   format marker
    index-0.json.gz, index-1.json.gz  alternating copies of the catalogue (packs, their contents,
                                      snapshots); the higher generation wins, so a damaged write
                                      leaves the previous copy readable
    lock.json                         the writing installation's lease
    packs/<sha256>.zip                file contents named by SHA-256, about 64 MB per pack
    snapshots/<id>.json.gz            every backed-up path with its content hash

A backup selects what the local backup does with reports, reading sessions, optionally PDFs
and .env, hashes the files (reusing hashes while size and mtime are unchanged), uploads only
contents the catalogue lacks and records a snapshot. Text goes first, then images, then PDFs,
and the catalogue is saved after every pack: an interrupted backup resumes where it stopped,
and a failed upload still records a partial snapshot of what arrived. Each installation keeps
its newest snapshots; packs that no snapshot uses are deleted after a two-day grace period.

An import downloads one snapshot into a private staging folder and verifies every file. The
swap happens at the next start, before the application opens its data: the configuration,
profiles and output folder move to ``backups/before-import-*``, the staged copies take their
place, and this installation keeps its own network and cloud backup settings. Scheduled
digests stay paused until confirmed, as after a local restore. A swap that fails at any step
puts every change back.
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import socket
import time
from typing import Callable, Iterable, Iterator
import uuid
import zipfile
import zlib

import yaml

from .. import __version__
from ..config import CloudBackupConfig, load_config
from ..reading.session_storage import portable_session_chunks
from ..runtime.jobs.task_runtime import task_progress, task_warning
from ..runtime.model_access.settings import dotenv_values, save_config_settings, update_dotenv
from ..runtime.network_proxy import PROXY_VARIABLES
from ..runtime.webdav import WebDav, WebDavError, normalize_url
from ..utils import read_json, write_json
from .backup import BackupService, allowed, migrated_payload, needs_migration, rename_directory, sha

STATE = ".cloud-backup"
PACK_TARGET = 64 * 1024**2
FILE_LIMIT = 400 * 1024**2
LEASE = timedelta(minutes=30)
RENEW = timedelta(minutes=10)
# Seconds a new lease waits before reading it back: long enough for a rival write to land.
LEASE_SETTLE = 3.0
PRUNE_GRACE = timedelta(days=2)
_INDEX = "paperloom-cloud-index"
_SNAPSHOT = "paperloom-cloud-snapshot"
_REPOSITORY = "paperloom-cloud-backup"
_HEX = re.compile(r"[a-f0-9]{64}")
_SNAPSHOT_ID = re.compile(r"\d{8}T\d{6}Z-[a-f0-9]{8}")
_TEXT = {".json", ".md", ".html", ".yaml", ".yml", ".txt", ".css", ".js", ".svg", ".env"}
_IMAGES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico"}
_RESTORE_MARKER = ".paperloom-restore.json"
log = logging.getLogger(__name__)


class CloudBackupError(RuntimeError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def default_device() -> str:
    return " ".join(socket.gethostname().split())[:40] or "PaperLoom"


def _aware(value: str) -> bool:
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def size_label(size: int) -> str:
    return f"{size / 1024**3:.2f} GB" if size >= 1024**3 else f"{size / 1024**2:.1f} MB"


def _rank(key: str) -> int:
    """Upload order: configuration, then text, images and other files such as PDFs."""
    suffix = PurePosixPath(key).suffix.lower() or PurePosixPath(key).name.lower()
    return 0 if key.startswith("project/") else 1 if suffix in _TEXT else 2 if suffix in _IMAGES else 3


def _compressible(key: str) -> bool:
    """Configuration and text shrink in a pack; images and PDFs are compressed already."""
    return _rank(key) <= 1


def settings_update(*, url: str, folder: str, device: str, auto: bool, time_of_day: str, include_pdfs: bool,
                    include_secrets: bool, keep: str | int) -> dict:
    """Validated values for the `cloud_backup` configuration section."""
    folder = "/".join(part.strip() for part in folder.replace("\\", "/").split("/") if part.strip())
    if (not folder or len(folder) > 200
            or any(part in {".", ".."} or re.search(r"[\x00-\x1f<>:\"|?*]", part) for part in folder.split("/"))):
        raise ValueError("云端文件夹名称无效，例如 PaperLoom")
    device = " ".join(device.split())
    if not device or len(device) > 40:
        raise ValueError("本机名称需要 1–40 个字符，用来区分不同电脑的备份")
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", time_of_day.strip()):
        raise ValueError("自动备份时间格式为 HH:MM")
    try:
        keep = int(keep)
    except (TypeError, ValueError):
        raise ValueError("保留份数需为整数") from None
    if not 1 <= keep <= 90:
        raise ValueError("保留份数需在 1–90 之间")
    return {"url": normalize_url(url), "folder": folder, "device": device, "auto": bool(auto),
            "time": time_of_day.strip(), "include_pdfs": bool(include_pdfs),
            "include_secrets": bool(include_secrets), "keep": keep}


def save_settings(config_path: Path, *, username: str, password: str, **values) -> None:
    """Save the cloud backup section to config.yaml and a new account, if given, to .env.

    An empty password keeps the saved one. Raises ValueError for invalid values.
    """
    section = settings_update(**values)
    current = load_config(config_path).cloud_backup
    account = {current.username_env: username.strip()} if username.strip() else {}
    if password:
        account[current.password_env] = password
    save_config_settings(config_path, {"cloud_backup": section})
    if account:
        update_dotenv(config_path.parent / ".env", account)


def _content(path: Path, companion: Path | None) -> Iterator[bytes]:
    if companion is not None and companion.is_file():
        yield from portable_session_chunks(path, companion)
        return
    with path.open("rb") as source:
        yield from iter(lambda: source.read(1024 * 1024), b"")


def _companion(files: dict[str, Path], key: str) -> Path | None:
    """A reading session's live answer, which its backed-up JSON carries."""
    return files.get(key.removesuffix(".json") + ".progress") if key.endswith(".json") else None


def _hashed(chunks: Iterable[bytes], write: Callable[[bytes], object] | None = None) -> tuple[str, int]:
    """SHA-256 and length of a stream, copied to `write` on the way when given."""
    value, size = hashlib.sha256(), 0
    for chunk in chunks:
        if write is not None:
            write(chunk)
        value.update(chunk)
        size += len(chunk)
    return value.hexdigest(), size


@dataclass
class Catalogue:
    """Packs with the contents they hold, and the snapshots that use them."""
    generation: int = 0
    packs: dict[str, dict] = field(default_factory=dict)
    snapshots: dict[str, dict] = field(default_factory=dict)

    @classmethod
    def load(cls, data: bytes) -> "Catalogue":
        value = json.loads(gzip.decompress(data))
        if not isinstance(value, dict) or value.get("format") != _INDEX or value.get("version") != 1:
            raise ValueError("unsupported catalogue")
        generation, packs, snapshots = value["generation"], value["packs"], value["snapshots"]
        if type(generation) is not int or not isinstance(packs, dict) or not isinstance(snapshots, dict):
            raise ValueError("invalid catalogue")
        for name, pack in packs.items():
            blobs = pack.get("blobs") if isinstance(pack, dict) else None
            if (not _HEX.fullmatch(name) or not isinstance(blobs, dict) or type(pack.get("size")) is not int
                    or not isinstance(pack.get("uploaded_at"), str) or not _aware(pack["uploaded_at"])
                    or any(not _HEX.fullmatch(digest) or not isinstance(entry, list) or len(entry) != 2
                           or not isinstance(entry[0], str) or type(entry[1]) is not int
                           for digest, entry in blobs.items())):
                raise ValueError("invalid pack entry")
        for identifier, summary in snapshots.items():
            if (not _SNAPSHOT_ID.fullmatch(identifier) or not isinstance(summary, dict)
                    or not isinstance(summary.get("device"), str) or not isinstance(summary.get("created_at"), str)
                    or not isinstance(summary.get("packs"), list)):
                raise ValueError("invalid snapshot entry")
        return cls(generation, packs, snapshots)

    def dump(self) -> bytes:
        return gzip.compress(json.dumps({"format": _INDEX, "version": 1, "generation": self.generation,
                                         "packs": self.packs, "snapshots": self.snapshots},
                                        ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    def locations(self) -> dict[str, tuple[str, str]]:
        """Each stored content's pack and member name."""
        return {digest: (name, entry[0]) for name, pack in self.packs.items() for digest, entry in pack["blobs"].items()}

    def history(self, device: str | None = None) -> list[tuple[str, dict]]:
        """Snapshots, newest first, optionally of one installation."""
        return sorted(((identifier, summary) for identifier, summary in self.snapshots.items()
                       if device is None or summary["device"] == device),
                      key=lambda item: (item[1]["created_at"], item[0]), reverse=True)

    def expire(self, device: str, keep: int) -> list[str]:
        """Drop an installation's snapshots beyond the newest `keep`, never its newest complete one."""
        mine = self.history(device)
        kept = {identifier for identifier, _ in mine[:keep]}
        kept.update(next(([identifier] for identifier, summary in mine if summary.get("complete")), []))
        removed = [identifier for identifier, _ in mine if identifier not in kept]
        for identifier in removed:
            del self.snapshots[identifier]
        return removed

    def unused(self, now: datetime) -> list[str]:
        """Packs no snapshot uses, once a resumed upload has had time to claim them."""
        if not self.snapshots:
            return []
        used = {name for summary in self.snapshots.values() for name in summary["packs"]}
        return [name for name, pack in self.packs.items()
                if name not in used and datetime.fromisoformat(pack["uploaded_at"]) < now - PRUNE_GRACE]


class Repository:
    """One backup repository: a folder on a WebDAV server."""

    def __init__(self, dav: WebDav, folder: str, *, now: Callable[[], datetime] = _now,
                 sleep: Callable[[float], None] = time.sleep):
        self.dav = dav
        self.folder = folder.strip("/")
        self.now = now
        self.sleep = sleep

    def close(self) -> None:
        self.dav.close()

    def path(self, *parts: str) -> str:
        return "/".join([self.folder, *parts])

    def folder_exists(self) -> bool:
        return self.dav.stat(self.folder + "/") is not None

    def initialize(self) -> None:
        if self.dav.stat(self.path("repository.json")) is not None:
            return
        try:
            self.dav.make_folders(self.path("packs"))
            self.dav.make_folders(self.path("snapshots"))
        except WebDavError as exc:
            if exc.status in {403, 409}:
                raise CloudBackupError(f"无法在云端创建文件夹「{self.folder}」：{exc}。坚果云可先在网页端新建这个文件夹") from exc
            raise
        self.dav.put_bytes(self.path("repository.json"), json.dumps(
            {"format": _REPOSITORY, "version": 1, "created_at": self.now().isoformat()}).encode("utf-8"))

    def catalogue(self) -> Catalogue:
        found, damaged = [], False
        for slot in (0, 1):
            data = self.dav.get_bytes(self.path(f"index-{slot}.json.gz"), limit=256 * 1024**2)
            if data is None:
                continue
            try:
                found.append(Catalogue.load(data))
            except (ValueError, KeyError, TypeError, AttributeError, OSError, EOFError, zlib.error):
                damaged = True
        if found:
            return max(found, key=lambda catalogue: catalogue.generation)
        if damaged:
            raise CloudBackupError("云端备份目录已损坏，无法读取。请换一个云端文件夹重新备份")
        return Catalogue()

    def save(self, catalogue: Catalogue) -> None:
        # Write the slot the previous generation does not occupy.
        catalogue.generation += 1
        self.dav.put_bytes(self.path(f"index-{catalogue.generation % 2}.json.gz"), catalogue.dump())

    def _lock(self) -> dict | None:
        data = self.dav.get_bytes(self.path("lock.json"), limit=64 * 1024)
        try:
            value = json.loads(data) if data is not None else None
        except ValueError:
            return None
        return value if isinstance(value, dict) else None

    @contextmanager
    def lease(self, instance: str, device: str) -> Iterator[Callable[[], None]]:
        """Hold the writer's lease; call the yielded function during long transfers to keep it."""
        current = self._lock()
        if current and current.get("instance") != instance:
            try:
                expires = datetime.fromisoformat(str(current.get("expires_at")))
            except ValueError:
                expires = self.now()
            if expires > self.now():
                raise CloudBackupError(f"「{current.get('device') or '另一台设备'}」正在使用这个云端备份，"
                                       f"请在 {expires.astimezone().strftime('%H:%M')} 后重试")
        token = uuid.uuid4().hex
        renewed = self.now()

        def write() -> None:
            self.dav.put_bytes(self.path("lock.json"), json.dumps(
                {"token": token, "instance": instance, "device": device,
                 "expires_at": (self.now() + LEASE).isoformat()}, ensure_ascii=False).encode("utf-8"))

        def held() -> bool:
            return (self._lock() or {}).get("token") == token

        def renew() -> None:
            nonlocal renewed
            if self.now() - renewed < RENEW:
                return
            if not held():
                raise CloudBackupError("另一台设备接管了这个云端备份，本次操作已停止")
            write()
            renewed = self.now()

        write()
        # A device that read the lock before this write may still be writing its own; the
        # last write wins, so only the device that reads back its token holds the lease.
        self.sleep(LEASE_SETTLE)
        if not held():
            raise CloudBackupError("另一台设备同时开始使用这个云端备份，请稍后重试")
        try:
            yield renew
        finally:
            try:
                if held():
                    self.dav.delete(self.path("lock.json"))
            except WebDavError:
                pass

    def put_snapshot(self, identifier: str, snapshot: dict) -> None:
        self.dav.put_bytes(self.path("snapshots", f"{identifier}.json.gz"),
                           gzip.compress(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode("utf-8")))

    def snapshot(self, identifier: str) -> dict:
        data = self.dav.get_bytes(self.path("snapshots", f"{identifier}.json.gz"), limit=512 * 1024**2)
        if data is None:
            raise CloudBackupError("云端缺少这个备份的文件清单")
        try:
            value = json.loads(gzip.decompress(data))
        except (ValueError, OSError, EOFError, zlib.error) as exc:
            raise CloudBackupError("云端备份的文件清单已损坏") from exc
        return _checked_snapshot(value, identifier)

    def put_pack(self, name: str, source: Path) -> None:
        self.dav.put_file(self.path("packs", f"{name}.zip"), source)

    def download_pack(self, name: str, destination: Path) -> None:
        for attempt in range(3):
            digest = hashlib.sha256()
            try:
                self.dav.download(self.path("packs", f"{name}.zip"), destination, on_chunk=digest.update)
            except WebDavError as exc:
                # A refused request will be refused again; only an interrupted transfer is retried.
                if exc.status is not None or attempt == 2:
                    raise
                continue
            if digest.hexdigest() == name:
                return
            if attempt == 2:
                raise CloudBackupError("云端备份数据校验失败，可能已被修改或损坏")

    def delete(self, *parts: str) -> None:
        self.dav.delete(self.path(*parts))


def _checked_snapshot(value: object, identifier: str) -> dict:
    if (not isinstance(value, dict) or value.get("format") != _SNAPSHOT or value.get("version") != 1
            or value.get("id") != identifier or not isinstance(value.get("files"), list)
            or not all(isinstance(value.get(key), str) for key in ("source_project", "source_output", "device"))):
        raise CloudBackupError("不支持的云端备份格式")
    keys = []
    for entry in value["files"]:
        if (not isinstance(entry, list) or len(entry) != 3 or not isinstance(entry[0], str)
                or not isinstance(entry[1], str) or not _HEX.fullmatch(entry[1]) or type(entry[2]) is not int or entry[2] < 0):
            raise CloudBackupError("云端备份的文件清单无效")
        try:
            permitted = allowed(entry[0])
        except ValueError:
            permitted = False
        if not permitted:
            raise CloudBackupError(f"云端备份包含不支持的路径：{entry[0]}")
        keys.append(entry[0])
    if "project/config.yaml" not in keys or len({key.casefold() for key in keys}) != len(keys):
        raise CloudBackupError("云端备份缺少配置文件，或包含重复路径")
    return value


class _Digests:
    """Content hashes of local files, reused while size and modification time are unchanged."""

    def __init__(self, path: Path):
        self.path = path
        cached = read_json(path, None)
        self.cached = cached["files"] if isinstance(cached, dict) and isinstance(cached.get("files"), dict) else {}
        self.current: dict[str, list] = {}

    def digest(self, key: str, path: Path, companion: Path | None) -> tuple[str, int]:
        stat = path.stat()
        marker = [stat.st_size, stat.st_mtime_ns]
        if companion is not None and companion.is_file():
            other = companion.stat()
            marker += [other.st_size, other.st_mtime_ns]
        cached = self.cached.get(key)
        if isinstance(cached, list) and len(cached) == 3 and cached[0] == marker:
            digest, size = cached[1], cached[2]
        else:
            digest, size = _hashed(_content(path, companion))
        self.current[key] = [marker, digest, size]
        return digest, size

    def save(self) -> None:
        write_json(self.path, {"version": 1, "files": self.current})


class _Pack:
    """A ZIP being filled with contents named by sequence number."""

    def __init__(self, folder: Path):
        folder.mkdir(parents=True, exist_ok=True)
        self.path = folder / f"{uuid.uuid4().hex}.zip.part"
        self.archive = zipfile.ZipFile(self.path, "w", allowZip64=True)
        self.blobs: dict[str, list] = {}
        self.count = 0

    @property
    def size(self) -> int:
        return self.archive.fp.tell() if self.archive.fp else self.path.stat().st_size

    def add(self, chunks: Iterable[bytes], *, compress: bool) -> tuple[str, int]:
        info = zipfile.ZipInfo(f"{self.count:06d}", date_time=(1980, 1, 1, 0, 0, 0))
        info.compress_type = zipfile.ZIP_DEFLATED if compress else zipfile.ZIP_STORED
        self.count += 1
        with self.archive.open(info, "w", force_zip64=True) as target:
            digest, size = _hashed(chunks, target.write)
        self.blobs.setdefault(digest, [info.filename, size])
        return digest, size

    def close(self) -> str:
        self.archive.close()
        return sha(self.path)

    def discard(self) -> None:
        try:
            self.archive.close()
        except (OSError, ValueError):
            pass
        self.path.unlink(missing_ok=True)


class CloudBackup:
    """Back this installation up to its configured WebDAV folder, and stage imports from it."""

    def __init__(self, config_path: Path, *, transport=None, sleep: Callable[[float], None] = time.sleep,
                 now: Callable[[], datetime] = _now):
        self.config_path = Path(config_path).resolve()
        self.project = self.config_path.parent
        self.state = self.project / STATE
        self.transport = transport
        self.sleep = sleep
        self.now = now

    def settings(self) -> CloudBackupConfig:
        return load_config(self.config_path).cloud_backup

    def device(self) -> str:
        return self.settings().device.strip() or default_device()

    def configured(self) -> bool:
        settings = self.settings()
        return bool(os.environ.get(settings.username_env, "").strip() and os.environ.get(settings.password_env))

    def _repository(self, *, attempts: int = 4) -> Repository:
        settings = self.settings()
        username = os.environ.get(settings.username_env, "").strip()
        password = os.environ.get(settings.password_env, "")
        if not username or not password:
            raise CloudBackupError("请先保存 WebDAV 账号和应用密码")
        try:
            dav = WebDav(settings.url, username, password, transport=self.transport, attempts=attempts,
                         sleep=self.sleep)
        except ValueError as exc:
            raise CloudBackupError(str(exc)) from exc
        return Repository(dav, settings.folder, now=self.now, sleep=self.sleep)

    def instance(self) -> str:
        path = self.state / "instance.json"
        value = read_json(path, None)
        if isinstance(value, dict) and isinstance(value.get("id"), str) and re.fullmatch(r"[a-f0-9]{32}", value["id"]):
            return value["id"]
        identifier = uuid.uuid4().hex
        write_json(path, {"id": identifier})
        return identifier

    def check(self) -> dict:
        """Reach the server and report what the configured folder holds."""
        with closing(self._repository(attempts=2)) as repository:
            if not repository.folder_exists():
                return {"folder": False, "snapshots": 0, "stored": 0}
            catalogue = repository.catalogue()
            return {"folder": True, "snapshots": len(catalogue.snapshots),
                    "stored": sum(pack["size"] for pack in catalogue.packs.values())}

    def snapshots(self) -> list[dict]:
        with closing(self._repository(attempts=2)) as repository:
            catalogue = repository.catalogue()
        return [{"id": identifier, **{key: value for key, value in summary.items() if key != "packs"}}
                for identifier, summary in catalogue.history()]

    def backup(self) -> dict:
        """Upload what the catalogue lacks and record a snapshot.

        Runs beside background tasks: every file is read whole once and the application replaces
        files atomically, so each backed-up file is consistent on its own; a report still being
        written is complete in the next backup.
        """
        settings = self.settings()
        device = self.device()
        service = BackupService(self.config_path)
        files = service.selection(reports=True, pdfs=settings.include_pdfs, secrets=settings.include_secrets,
                                  reading_sessions=True)
        digests = _Digests(self.state / "hashes.json")
        work = self.state / "upload"
        shutil.rmtree(work, ignore_errors=True)
        task_progress("正在连接云端…", 0)
        with closing(self._repository()) as repository:
            repository.initialize()
            with repository.lease(self.instance(), device) as renew:
                catalogue = repository.catalogue()
                entries, pending = self._scan(files, digests, catalogue)
                digests.save()
                try:
                    uploaded, packs = self._upload(repository, catalogue, files, entries, pending, work, renew)
                except WebDavError as exc:
                    try:
                        recorded, _ = self._record(repository, catalogue, device, settings, entries, service)
                    except WebDavError:
                        recorded = None
                    note = "，已上传的内容记为部分备份" if recorded else "，已上传的内容已保存"
                    raise CloudBackupError(f"{exc}{note}，下次备份会从中断处继续") from exc
                finally:
                    shutil.rmtree(work, ignore_errors=True)
                task_progress("正在记录本次备份…", 95)
                recorded, missing = self._record(repository, catalogue, device, settings, entries, service)
                removed, pruned = self._expire(repository, catalogue, device, settings.keep)
                requests = repository.dav.requests
        return {"snapshot": recorded, "files": len(entries), "bytes": sum(size for _, size in entries.values()),
                "uploaded": uploaded, "packs": packs, "missing": missing, "removed_snapshots": removed,
                "removed_packs": pruned, "stored": sum(pack["size"] for pack in catalogue.packs.values()),
                "requests": requests}

    def _scan(self, files: dict[str, Path], digests: _Digests, catalogue: Catalogue
              ) -> tuple[dict[str, tuple[str, int]], list[str]]:
        known = catalogue.locations()
        entries: dict[str, tuple[str, int]] = {}
        pending: list[tuple[int, str]] = []
        queued: set[str] = set()
        keys = sorted(key for key in files if not key.endswith(".progress"))
        for number, key in enumerate(keys, 1):
            if number % 500 == 0:
                task_progress(f"正在检查本地文件 {number}/{len(keys)}", 1)
            try:
                digest, size = digests.digest(key, files[key], _companion(files, key))
            except FileNotFoundError:
                continue
            if size > FILE_LIMIT:
                task_warning("云端备份", f"{key} 超过 400 MB，未上传")
                continue
            entries[key] = (digest, size)
            if digest not in known and digest not in queued:
                queued.add(digest)
                pending.append((_rank(key), key))
        return entries, [key for _, key in sorted(pending)]

    def _upload(self, repository: Repository, catalogue: Catalogue, files: dict[str, Path],
                entries: dict[str, tuple[str, int]], pending: list[str], work: Path,
                renew: Callable[[], None]) -> tuple[int, int]:
        total = sum(entries[key][1] for key in pending) or 1
        done = packs = 0
        pack: _Pack | None = None
        try:
            for key in pending:
                pack = pack or _Pack(work)
                try:
                    entries[key] = pack.add(_content(files[key], _companion(files, key)), compress=_compressible(key))
                except FileNotFoundError:
                    entries.pop(key, None)
                    continue
                done += entries[key][1]
                task_progress(f"正在上传 {size_label(done)} / {size_label(total)}", 3 + round(90 * done / total))
                if pack.size >= PACK_TARGET:
                    self._publish(repository, catalogue, pack)
                    pack, packs = None, packs + 1
                    renew()
            if pack is not None and pack.blobs:
                self._publish(repository, catalogue, pack)
                pack, packs = None, packs + 1
        finally:
            if pack is not None:
                pack.discard()
        return done, packs

    def _publish(self, repository: Repository, catalogue: Catalogue, pack: _Pack) -> None:
        name = pack.close()
        repository.put_pack(name, pack.path)
        catalogue.packs[name] = {"size": pack.path.stat().st_size, "uploaded_at": self.now().isoformat(),
                                 "blobs": pack.blobs}
        repository.save(catalogue)
        pack.path.unlink(missing_ok=True)

    def _record(self, repository: Repository, catalogue: Catalogue, device: str, settings: CloudBackupConfig,
                entries: dict[str, tuple[str, int]], service: BackupService) -> tuple[str | None, int]:
        locations = catalogue.locations()
        available = sorted([key, digest, size] for key, (digest, size) in entries.items() if digest in locations)
        missing = len(entries) - len(available)
        if not available:
            return None, missing
        fingerprint = hashlib.sha256(json.dumps(available).encode("utf-8")).hexdigest()
        history = catalogue.history(device)
        if history and history[0][1].get("fingerprint") == fingerprint:
            return None, missing
        moment = self.now()
        identifier = f"{moment:%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}"
        repository.put_snapshot(identifier, {
            "format": _SNAPSHOT, "version": 1, "id": identifier, "device": device,
            "created_at": moment.isoformat(), "app_version": __version__,
            "source_project": str(self.project), "source_output": str(service.output),
            "options": {"pdfs": settings.include_pdfs, "secrets": settings.include_secrets}, "files": available,
        })
        catalogue.snapshots[identifier] = {
            "device": device, "created_at": moment.isoformat(), "app_version": __version__,
            "files": len(available), "bytes": sum(item[2] for item in available), "complete": not missing,
            "missing": missing, "secrets": any(item[0] == "project/.env" for item in available),
            "fingerprint": fingerprint, "packs": sorted({locations[item[1]][0] for item in available}),
        }
        repository.save(catalogue)
        return identifier, missing

    def _expire(self, repository: Repository, catalogue: Catalogue, device: str, keep: int) -> tuple[int, int]:
        removed = catalogue.expire(device, keep)
        unused = catalogue.unused(self.now())
        if not removed and not unused:
            return 0, 0
        for name in unused:
            del catalogue.packs[name]
        # Publish the catalogue first, so it never names a deleted file.
        repository.save(catalogue)
        for identifier in removed:
            repository.delete("snapshots", f"{identifier}.json.gz")
        for name in unused:
            repository.delete("packs", f"{name}.zip")
        return len(removed), len(unused)

    # Imports

    @property
    def _marker(self) -> Path:
        return self.state / "import.json"

    def pending_import(self) -> dict | None:
        value = read_json(self._marker, None)
        return value if isinstance(value, dict) else None

    def discard_import(self) -> None:
        if (self.pending_import() or {}).get("status") == "applying":
            raise CloudBackupError("导入正在替换数据，不能取消")
        shutil.rmtree(self.state / "import", ignore_errors=True)
        (self.state / "download.zip").unlink(missing_ok=True)
        self._marker.unlink(missing_ok=True)

    def retry_import(self) -> None:
        """Ready a failed import again; the failed swap put its staged copy back intact."""
        marker = self.pending_import()
        if (not marker or marker.get("status") != "failed"
                or not (self.state / "import" / "project" / "config.yaml").is_file()):
            raise CloudBackupError("没有可以重试的导入")
        retry = {key: marker[key] for key in ("version", "snapshot", "device", "created_at", "files", "bytes",
                                               "secrets", "staged_at") if key in marker}
        write_json(self._marker, {**retry, "status": "staged"})

    def prepare_import(self, identifier: str) -> dict:
        """Download and verify one snapshot; the next start swaps it in."""
        if not _SNAPSHOT_ID.fullmatch(identifier):
            raise CloudBackupError("无效的备份编号")
        self.discard_import()
        staging = self.state / "import"
        task_progress("正在读取云端备份…", 0)
        try:
            with closing(self._repository()) as repository, repository.lease(self.instance(), self.device()) as renew:
                catalogue = repository.catalogue()
                summary = catalogue.snapshots.get(identifier)
                if summary is None:
                    raise CloudBackupError("云端没有这个备份，请刷新备份列表")
                snapshot = repository.snapshot(identifier)
                files = snapshot["files"]
                locations = catalogue.locations()
                absent = sum(digest not in locations for _, digest, _ in files)
                if absent:
                    raise CloudBackupError(f"云端缺少 {absent} 个文件的数据，无法导入这个备份")
                total = sum(size for _, _, size in files)
                free = shutil.disk_usage(self.project).free
                if free < total + 2 * PACK_TARGET + 256 * 1024**2:
                    raise CloudBackupError(f"磁盘空间不足：导入需要约 {size_label(total)}，当前可用 {size_label(free)}")
                grouped: dict[str, dict[str, tuple[str, int, list[str]]]] = defaultdict(dict)
                for key, digest, size in files:
                    pack, member = locations[digest]
                    grouped[pack].setdefault(member, (digest, size, []))[2].append(key)
                staging.mkdir(parents=True)
                download = self.state / "download.zip"
                done = 0
                for number, (pack, members) in enumerate(sorted(grouped.items()), 1):
                    task_progress(f"正在下载第 {number}/{len(grouped)} 个数据包 · {size_label(done)} / {size_label(total)}",
                                  2 + round(90 * done / max(total, 1)))
                    repository.download_pack(pack, download)
                    with zipfile.ZipFile(download) as archive:
                        for member, (digest, size, keys) in members.items():
                            self._extract(archive, member, digest, size, [staging / key for key in keys])
                            done += size * len(keys)
                    download.unlink()
                    renew()
            task_progress("正在调整导入的配置…", 95)
            for key, _, _ in files:
                if needs_migration(key):
                    path = staging / key
                    path.write_bytes(migrated_payload(key, path.read_bytes(), source_project=snapshot["source_project"],
                                                      source_output=snapshot["source_output"], target=self.project))
            self._keep_local_settings(staging / "project" / "config.yaml")
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            (self.state / "download.zip").unlink(missing_ok=True)
            raise
        marker = {"version": 1, "status": "staged", "snapshot": identifier, "device": summary["device"],
                  "created_at": summary["created_at"], "files": len(files), "bytes": total,
                  "secrets": (staging / "project" / ".env").is_file(), "staged_at": self.now().isoformat()}
        write_json(self._marker, marker)
        return marker

    @staticmethod
    def _extract(archive: zipfile.ZipFile, member: str, digest: str, size: int, targets: list[Path]) -> None:
        first, *others = targets
        first.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(member) as source, first.open("wb") as output:
            stored = _hashed(iter(lambda: source.read(1024 * 1024), b""), output.write)
        if stored != (digest, size):
            raise CloudBackupError("云端备份数据校验失败，可能已被修改或损坏")
        for target in others:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(first, target)

    def _keep_local_settings(self, imported: Path) -> None:
        """This installation keeps its own proxy, low-memory and cloud backup settings."""
        payload = yaml.safe_load(imported.read_text(encoding="utf-8")) or {}
        local = yaml.safe_load(self.config_path.read_text(encoding="utf-8")) if self.config_path.is_file() else {}
        if not isinstance(payload, dict) or not isinstance(local, dict):
            raise CloudBackupError("导入的配置文件格式错误")
        for section in ("network", "low_memory", "cloud_backup"):
            if section in local:
                payload[section] = local[section]
            else:
                payload.pop(section, None)
        imported.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False), encoding="utf-8")


def _configured_output(config_path: Path) -> Path | None:
    """The output folder as configured, without following links; None when unreadable."""
    try:
        output = Path(load_config(config_path).output_dir)
    except (OSError, ValueError, TypeError, AttributeError, yaml.YAMLError):
        return None
    return Path(os.path.normpath(output if output.is_absolute() else config_path.parent / output))


def _journal_swap(config_path: Path, marker: dict) -> dict:
    """Plan the swap of a staged import; nothing in the installation has changed yet."""
    project = config_path.parent
    staging = project / STATE / "import"
    staged_config = staging / "project" / "config.yaml"
    if not staged_config.is_file():
        raise CloudBackupError("暂存的导入缺少配置文件")
    try:
        imported = load_config(staged_config)
    except (OSError, ValueError, TypeError, AttributeError, yaml.YAMLError) as exc:
        raise CloudBackupError(f"导入的配置无法读取，备份可能来自更新版本的 PaperLoom：{exc}") from exc
    stamp = f"before-import-{datetime.now():%Y%m%d-%H%M%S}"
    before, number = project / "backups" / stamp, 1
    while os.path.lexists(before):
        before, number = project / "backups" / f"{stamp}-{number}", number + 1
    before.mkdir(parents=True)
    # Copies, not moves: the swap edits .env and the restore marker in place, and a rollback
    # restores them from here.
    for name in (".env", _RESTORE_MARKER):
        if (project / name).is_file():
            shutil.copy2(project / name, before / name)
    run = project / "run"
    moves = [(config_path, before / config_path.name), (project / "profiles", before / "profiles"), (run, before / "run")]
    output = _configured_output(config_path)
    kept_output = ""
    if output is not None and output != run:
        if output.is_relative_to(project):
            moves.append((output, before / output.relative_to(project)))
        else:
            # Another disk, perhaps: leave it as it is, the imported configuration uses run/.
            kept_output = str(output)
    moves = [move for move in moves if os.path.lexists(move[0])]
    moves += [move for move in ((staged_config, config_path), (staging / "project" / "profiles", project / "profiles"),
                                (staging / "data", run)) if os.path.lexists(move[0])]
    env = staging / "project" / ".env"
    return {**marker, "status": "applying", "before": str(before), "kept_output": kept_output,
            "moves": [[str(source), str(target)] for source, target in moves],
            "env": str(env) if env.is_file() else "",
            # Proxy variables describe this machine's network, like the proxy setting itself.
            "keep_env": [imported.cloud_backup.username_env, imported.cloud_backup.password_env,
                         *PROXY_VARIABLES]}


def _put_back(live: Path, saved: Path) -> None:
    if saved.is_file():
        shutil.copy2(saved, live)
    else:
        live.unlink(missing_ok=True)


def _swap(project: Path, marker: dict) -> None:
    """Carry out a journaled swap; any failure undoes every step, including earlier runs' steps."""
    before = Path(marker["before"])
    done = []
    environment: dict[str, str | None] = {}
    try:
        for source, target in (map(Path, move) for move in marker["moves"]):
            if os.path.lexists(source) and not os.path.lexists(target):
                target.parent.mkdir(parents=True, exist_ok=True)
                rename_directory(source, target)
            done.append((source, target))
        if marker.get("env"):
            values = {key: value for key, value in dotenv_values(Path(marker["env"])).items()
                      if key not in set(marker["keep_env"])}
            environment = {key: os.environ.get(key) for key in values}
            if values:
                update_dotenv(project / ".env", values)
        # Scheduled digests stay paused until confirmed, so two servers never both send them.
        write_json(project / _RESTORE_MARKER, {"version": 1, "source": "cloud-import",
                                               "snapshot": marker["snapshot"], "device": marker["device"]})
    except BaseException:
        for source, target in reversed(done):
            if os.path.lexists(target) and not os.path.lexists(source):
                rename_directory(target, source)
        _put_back(project / ".env", before / ".env")
        _put_back(project / _RESTORE_MARKER, before / _RESTORE_MARKER)
        # update_dotenv also set this process's variables, which start-up loads .env into.
        for key, value in environment.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        for name in (".env", _RESTORE_MARKER):
            (before / name).unlink(missing_ok=True)
        try:
            before.rmdir()
        except OSError:
            pass  # Something could not be moved back; keep it for inspection.
        raise


def apply_pending_import(config_path: Path) -> str | None:
    """Swap a staged cloud import into place; call before anything opens the project data.

    The installation ends up either imported or as it was. Returns a message when an import
    was applied or failed.
    """
    config_path = Path(config_path).absolute()
    project = config_path.parent
    state = project / STATE
    marker_path = state / "import.json"
    marker = read_json(marker_path, None)
    if not isinstance(marker, dict) or marker.get("status") not in {"staged", "applying"}:
        return None
    try:
        if marker["status"] == "staged":
            marker = _journal_swap(config_path, marker)
            write_json(marker_path, marker)
        _swap(project, marker)
    except Exception as exc:
        try:
            write_json(marker_path, {**marker, "status": "failed", "error": str(exc), "failed_at": _now().isoformat()})
        except OSError:
            log.exception("无法记录云端导入失败")
        log.error("云端导入未能完成，数据保持原样：%s", exc)
        return f"云端导入未能完成，数据保持原样：{exc}"
    record = {**marker, "status": "applied", "applied_at": _now().isoformat()}
    # The imported data is live from here on; tidying up may fail without undoing it.
    for tidy in (lambda: (state / "hashes.json").unlink(missing_ok=True),
                 lambda: write_json(Path(marker["before"]) / "cloud-import.json", record),
                 lambda: write_json(state / "applied.json", record),
                 lambda: marker_path.unlink(missing_ok=True),
                 lambda: shutil.rmtree(state / "import", ignore_errors=True)):
        try:
            tidy()
        except OSError:
            log.exception("云端导入已完成，整理记录时出错")
    message = f"已导入「{marker['device']}」的云端备份，原数据保存在 {marker['before']}"
    if marker.get("kept_output"):
        message += f"；原输出目录 {marker['kept_output']} 保持原位"
    log.warning(message)
    return message
