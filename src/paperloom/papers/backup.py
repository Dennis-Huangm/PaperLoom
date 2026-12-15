"""Local portable backups and previewed restores into managed, isolated folders."""
from __future__ import annotations

from contextlib import closing
import builtins
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import time
import uuid
import zipfile
import zlib
from typing import BinaryIO, IO

import yaml

from ..config import load_config
from ..reading.session_storage import portable_session_chunks
from ..reports.report_store import StoredReport, iter_report_records, quality_rank
from ..runtime.jobs.job_store import JobStore
from .paper_data import base_id
from .reading_state import _locked
from ..utils import write_json, read_json


MAX_FILES = 100000
MAX_TOTAL = 20 * 1024**3
MAX_FILE = 2 * 1024**3
DATA_DIRS = {"papers", "version-batches", "versions", "weekly", "comparisons", "citations",
             "metadata-cache", "direction-overviews"}
EXTENSIONS = {".json", ".md", ".html", ".pdf", ".png", ".jpg", ".jpeg", ".webp", ".svg"}
READING_SETTINGS = ".reading/settings/config.json"
PROFILE_PATH = re.compile(r"project/profiles/(?:(deleted-profiles)/)?([a-z0-9][a-z0-9-]{0,62}\.yaml)")


def _stream_digest(stream: IO[bytes]) -> str:
    value = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        value.update(block)
    return value.hexdigest()


def sha(path: Path) -> str:
    with path.open("rb") as stream:
        return _stream_digest(stream)

def safe_name(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if (not value or "\\" in value or path.is_absolute() or str(path) != value
            or any(part in {".", ".."} or part.endswith((".", " "))
                   or re.search(r'[<>:"|?*\x00-\x1f]', part)
                   or re.fullmatch(r"(?i)(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", part)
                   for part in path.parts)):
        raise ValueError("备份包含不安全的文件路径")
    return path


def allowed(value: str) -> bool:
    parts = safe_name(value).parts
    if value in {"project/config.yaml", "project/.env", "project/profiles/active.txt"}:
        return True
    if PROFILE_PATH.fullmatch(value):
        return True
    if parts[0] != "data" or len(parts) < 2:
        return False
    data = parts[1:]
    if data[0] == ".reading":
        return bool(re.fullmatch(r"data/\.reading/(?:[a-f0-9]{32}\.json|sources/[a-f0-9]{64}\.pdf|settings/config\.json)",
                                 value))
    if any(part.startswith(".") for part in data) and not (len(data) == 2 and data[0] == ".jobs"):
        return False
    if len(data) == 1:
        return Path(data[0]).suffix.lower() == ".json"
    if data[0] == ".jobs":
        return bool(re.fullmatch(r"[a-f0-9]+\.json", data[1]))
    if (len(data) == 5 and data[0] == 'citations' and data[2] == 'snapshots'
            and re.fullmatch(r'[a-f0-9]{32}', data[3]) and data[4] in {'graph.js', 'graph.css', 'app-icon.ico'}):
        return True
    return (data[0] in DATA_DIRS or bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", data[0]))) and Path(data[-1]).suffix.lower() in EXTENSIONS


def contained(path: Path, root: Path) -> Path:
    path.resolve().relative_to(root.resolve())
    if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        raise ValueError("备份和恢复不接受符号链接或目录联接")
    return path


def inventory(root: Path) -> dict[str, Path]:
    result: dict[str, Path] = {}
    if not root.exists():
        return result
    contained(root, root)
    for directory, folders, files in os.walk(root, followlinks=False):
        for name in folders + files:
            contained(Path(directory) / name, root)
        for name in files:
            path = Path(directory) / name
            result[path.relative_to(root).as_posix()] = path
    return result


def _tree_snapshot(root: Path) -> tuple[str, dict[str, str]]:
    digests = {name: sha(path) for name, path in sorted(inventory(root).items())
               if not name.endswith(".lock")}
    fingerprint = hashlib.sha256(json.dumps(list(digests.items())).encode()).hexdigest()
    return fingerprint, digests


def tree_hash(root: Path) -> str:
    fingerprint, _ = _tree_snapshot(root)
    return fingerprint


def rename_directory(source: Path, target: Path) -> None:
    for attempt in range(8):
        try:
            source.rename(target)
            return
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in {5, 32, 33} or attempt == 7:
                raise
            time.sleep(min(.02 * 2**attempt, .2))


_REPORT_FOLDER = re.compile(r"\d{4}-\d{2}-\d{2}/reports/[^/\"\\\\]+")


def _generated(record: StoredReport) -> float:
    try:
        return datetime.fromisoformat(str(record.metadata.get("generated_at"))).timestamp()
    except ValueError:
        return record.metadata_path.stat().st_mtime


def _named_reports(output: Path) -> set[str]:
    """Report folders a reading session or comparison names; asking on needs the report itself."""
    named: set[str] = set()
    for path in (*output.glob(".reading/*.json"), *output.glob("comparisons/**/*.json")):
        try:
            with path.open(encoding="utf-8", errors="replace") as source:
                tail = ""
                for chunk in iter(lambda: source.read(1024 * 1024), ""):
                    named.update(_REPORT_FOLDER.findall(tail + chunk))
                    tail = (tail + chunk)[-512:]
        except OSError:
            continue
    return named


def superseded_reports(output: Path) -> set[str]:
    """Generated folders that a newer generation of the same work replaces, relative to `output`.

    Each paper keeps, per research direction, the newest report of its latest version and its
    best report of any version, so an abstract fallback never displaces the only full report.
    Revisions count as generations of their paper. Reports a reading session or comparison
    names are kept. A direction overview keeps the attempts its state still names. Folders
    without readable metadata are never superseded.
    """
    groups: dict[tuple[str, str], list[tuple[int, float, int, str]]] = {}
    for record in iter_report_records(output):
        paper = record.metadata.get("paper")
        if not isinstance(paper, dict) or not isinstance(paper.get("arxiv_id"), str) or not paper["arxiv_id"]:
            continue
        try:
            generated = _generated(record)
        except OSError:
            continue
        version = paper["version"] if type(paper.get("version")) is int else 0
        key = (base_id(paper["arxiv_id"]), str(record.metadata.get("profile_id") or ""))
        groups.setdefault(key, []).append((version, generated, quality_rank(record.metadata),
                                           record.metadata_path.parent.relative_to(output).as_posix()))
    superseded = set()
    for items in groups.values():
        latest = max(item[0] for item in items)
        newest = max((item for item in items if item[0] == latest), key=lambda item: item[1])
        best = max(items, key=lambda item: (item[2], item[0], item[1]))
        superseded.update(item[3] for item in items if item[3] not in {newest[3], best[3]})
    superseded -= _named_reports(output)
    for path in output.glob("direction-overviews/*/state.json"):
        try:
            state = read_json(path, {})
        except (OSError, ValueError):
            continue
        named = {entry.get("id") for section in ("attempts", "articles")
                 for entry in ((state.get(section) or {}) if isinstance(state, dict) else {}).values()
                 if isinstance(entry, dict)}
        if not named:
            continue
        for folder in path.parent.iterdir():
            if folder.is_dir() and re.fullmatch(r"[0-9a-f]{32}", folder.name) and folder.name not in named:
                superseded.add(folder.relative_to(output).as_posix())
    return superseded


def needs_migration(name: str) -> bool:
    """Whether a backed-up file names paths of the installation it came from."""
    return name == "project/config.yaml" or (name.startswith(("data/.jobs/", "data/version-batches/", "data/version-state-"))
                                             and name.endswith(".json"))


def migrated_payload(name: str, raw: bytes, *, source_project: str | None, source_output: str | None,
                     target: Path) -> bytes:
    """Point a backed-up configuration or task record at the installation in `target`.

    The configuration keeps its output in the relative `run` folder. Task, batch and
    version records have their project and output paths moved from the source prefixes.
    """
    if name == "project/config.yaml":
        config = yaml.safe_load(raw)
        if not isinstance(config, dict):
            raise ValueError("备份配置格式错误")
        config["output_dir"] = "run"
        return yaml.safe_dump(config, allow_unicode=True, sort_keys=False).encode("utf-8")
    payload = json.loads(raw)
    def rewrite(value):
        if isinstance(value, list):
            return [rewrite(item) for item in value]
        if not isinstance(value, dict):
            return value
        result = {}
        for key, item in value.items():
            if key in {"project_root", "output_dir", "report_path", "pdf_path"} and isinstance(item, str):
                normalized = item.replace("\\", "/")
                for source, destination in ((source_output, target / "run"), (source_project, target)):
                    prefix = str(source or "").replace("\\", "/").rstrip("/")
                    if prefix and (normalized.casefold() == prefix.casefold() or normalized.casefold().startswith(prefix.casefold() + "/")):
                        item = str(destination) + normalized[len(prefix):]
                        break
                if key == "project_root":
                    item = str(target)
                if key == "output_dir":
                    item = str(target / "run")
            result[key] = rewrite(item)
        return result
    return json.dumps(rewrite(payload), ensure_ascii=False, indent=2).encode("utf-8")


class BackupService:
    def __init__(self, config_path: Path):
        self.config_path = config_path.resolve()
        self.project = self.config_path.parent
        config = load_config(self.config_path)
        output = Path(config.output_dir)
        self.output = (output if output.is_absolute() else self.project / output).resolve()
        self.backups = contained(self.project / "backups", self.project)
        self.restores = contained(self.project / "restored", self.project)

    def selection(self, reports: bool, pdfs: bool, secrets: bool, reading_sessions: bool) -> dict[str, Path]:
        """Backed-up files by archive name; a reading session's `.progress` rides with its JSON."""
        files = {"project/config.yaml": self.config_path}
        if secrets and (self.project / ".env").is_file():
            files["project/.env"] = contained(self.project / ".env", self.project)
        for name, path in inventory(self.project / "profiles").items():
            key = "project/profiles/" + name
            if allowed(key):
                files[key] = path
        superseded = superseded_reports(self.output) if reports or pdfs else set()
        for name, path in inventory(self.output).items():
            key = "data/" + name
            if "/".join(PurePosixPath(name).parts[:3]) in superseded:
                continue
            if reading_sessions and re.fullmatch(r"\.reading/[a-f0-9]{32}\.progress", name):
                # Track concurrent edits through the final stat check. The
                # archive carries this answer inside its owning session JSON.
                if path.with_suffix(".json").is_file():
                    files[key] = path
                continue
            if not allowed(key):
                continue
            parts = PurePosixPath(name).parts
            # Reading chat preferences are settings, kept without the sessions.
            if parts[0] == ".reading" and not reading_sessions and name != READING_SETTINGS:
                continue
            artifact = ("reports" in parts or parts[0] in {"weekly", "comparisons", "citations", "versions", "direction-overviews"}
                        or path.suffix.lower() not in {".json", ".pdf"})
            if path.suffix.lower() == ".pdf":
                if not pdfs:
                    continue
            elif artifact and not reports and not (pdfs and path.name == "metadata.json" and path.with_name("paper.pdf").is_file()):
                continue
            files[key] = path
        return files

    def create(self, *, reports=False, pdfs=False, secrets=False, reading_sessions=False) -> Path:
        self.backups.mkdir(parents=True, exist_ok=True)
        name = f"paperloom-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}.zip"
        destination = self.backups / name
        temporary = destination.with_suffix(".tmp")
        files = self.selection(reports, pdfs, secrets, reading_sessions)
        before = {key: (p.stat().st_size, p.stat().st_mtime_ns) for key, p in files.items()}
        if len(files) > MAX_FILES or sum(item[0] for item in before.values()) > MAX_TOTAL:
            raise ValueError("备份超出首版限制（10 万文件 / 20 GiB）")
        entries = []
        try:
            with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
                for key, path in sorted(files.items()):
                    if before[key][0] > MAX_FILE:
                        raise ValueError("单文件不能超过 2 GiB")
                    if path.suffix == ".progress":
                        continue
                    digest = hashlib.sha256()
                    progress_key = key.removesuffix(".json") + ".progress"
                    size = 0
                    with path.open("rb") as source, archive.open(key, "w", force_zip64=True) as target:
                        blocks = (portable_session_chunks(path, files[progress_key]) if progress_key in files
                                  else iter(lambda: source.read(1024 * 1024), b""))
                        for block in blocks:
                            target.write(block)
                            digest.update(block)
                            size += len(block)
                    entries.append({"path": key, "size": size, "sha256": digest.hexdigest()})
                manifest = {"format": "paperloom-backup", "version": 1, "created_at": datetime.now(timezone.utc).isoformat(),
                            "source_project": str(self.project), "source_output": str(self.output),
                            "options": {"reports": reports, "pdfs": pdfs, "secrets": secrets,
                                        "reading_sessions": reading_sessions}, "files": entries}
                archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            after = self.selection(reports, pdfs, secrets, reading_sessions)
            if before != {key: (p.stat().st_size, p.stat().st_mtime_ns) for key, p in after.items()}:
                raise ValueError("资料在备份期间发生变化，请等待任务结束并停止编辑后重试")
            self.inspect(temporary)
            temporary.replace(destination)
            return destination
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def inspect(path: Path | BinaryIO) -> dict:
        try:
            with zipfile.ZipFile(path) as archive:
                infos = archive.infolist()
                if len(infos) > MAX_FILES + 1 or sum(item.file_size for item in infos) > MAX_TOTAL:
                    raise ValueError("备份大小或文件数超出限制")
                names = [item.filename for item in infos]
                if len({name.casefold() for name in names}) != len(names):
                    raise ValueError("备份包含重复或大小写冲突路径")
                info = archive.getinfo("manifest.json")
                if info.file_size > 16 * 1024**2:
                    raise ValueError("备份清单过大")
                manifest = json.loads(archive.read(info))
                if manifest.get("format") != "paperloom-backup" or manifest.get("version") != 1:
                    raise ValueError("不支持的备份格式或版本")
                if any(not isinstance(manifest.get(key), str) for key in ("created_at", "source_project", "source_output")):
                    raise ValueError("备份来源或时间记录无效")
                records = manifest["files"]
                if len({item["path"] for item in records}) != len(records) or set(names) != {"manifest.json", *(item["path"] for item in records)}:
                    raise ValueError("备份文件与清单不一致")
                if "project/config.yaml" not in names:
                    raise ValueError("备份缺少配置文件")
                profile_files = [match[2] for name in names if (match := PROFILE_PATH.fullmatch(name))]
                if len(set(profile_files)) != len(profile_files):
                    raise ValueError("备份同时包含同一方向的已保存和已删除记录")
                for record in records:
                    name = record["path"]
                    if not allowed(name):
                        raise ValueError("备份包含不支持的路径")
                    info = archive.getinfo(name)
                    mode = info.external_attr >> 16
                    if info.is_dir() or stat.S_ISLNK(mode) or info.flag_bits & 1 or info.file_size > MAX_FILE:
                        raise ValueError("备份包含链接、加密文件或过大文件")
                    if type(record["size"]) is not int or info.file_size != record["size"]:
                        raise ValueError("备份文件长度不匹配")
                    with archive.open(info) as source:
                        member_hash = _stream_digest(source)
                    if member_hash != record["sha256"]:
                        raise ValueError("备份完整性校验失败")
                manifest["has_secrets"] = "project/.env" in names
                return manifest
        except (zipfile.BadZipFile, zlib.error, KeyError, TypeError, AttributeError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("备份损坏或清单无效") from exc

    def target(self, name: str) -> Path:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}", name):
            raise ValueError("恢复目录名称仅支持 1–48 位字母、数字、短横线和下划线")
        safe_name(name)
        target = contained(self.restores / name, self.project)
        if target == self.output or target in self.output.parents or self.output in target.parents:
            raise ValueError("恢复目录不能与当前输出目录重叠")
        if target.exists() and not (target / ".paperloom-restore.json").is_file():
            raise ValueError("已有目录不是本功能创建的恢复目录，请换一个名称")
        return target

    @staticmethod
    def _mapped(name: str) -> str:
        return name.removeprefix("project/") if name.startswith("project/") else "run/" + name.removeprefix("data/")

    @staticmethod
    def _other_profile_path(name: str, target: Path) -> Path | None:
        profile = PROFILE_PATH.fullmatch(name)
        if not profile:
            return None
        folder = target / "profiles"
        if profile[1] is None:
            folder /= "deleted-profiles"
        return contained(folder / profile[2], target)

    def _bytes(self, archive, record, manifest, target):
        name = record["path"]
        # Most files (especially PDFs) are streamed separately without loading into memory.
        raw = archive.read(name)
        if hashlib.sha256(raw).hexdigest() != record["sha256"]:
            raise ValueError("备份内容已变化，请重新预览")
        return migrated_payload(name, raw, source_project=manifest.get("source_project"),
                                source_output=manifest.get("source_output"), target=target)

    def preview(self, archive_path: Path, name: str, mode="keep") -> dict:
        with archive_path.open("rb") as source:
            plan, _ = self._restore_plan(archive_path, name, mode, source)
        return plan

    def _restore_plan(self, archive_path: Path, name: str, mode: str, source: BinaryIO) -> tuple[dict, dict]:
        if mode not in {"keep", "replace"}:
            raise ValueError("无效的冲突处理方式")
        target = self.target(name)
        archive_hash = _stream_digest(source)
        source.seek(0)
        manifest = self.inspect(source)
        current_hash, target_digests = _tree_snapshot(target)
        files = []
        with zipfile.ZipFile(source) as archive:
            for record in manifest["files"]:
                mapped = self._mapped(record["path"])
                path = contained(target / mapped, target)
                fingerprint = record["sha256"]
                if needs_migration(record["path"]):
                    if record["size"] > 64 * 1024**2:
                        raise ValueError("需要迁移的配置或任务记录过大")
                    fingerprint = hashlib.sha256(self._bytes(archive, record, manifest, target)).hexdigest()
                existing = target_digests.get(mapped)
                if existing is None and path.is_file():
                    # A filesystem alias can resolve to a differently spelled inventory entry.
                    existing = sha(path)
                if path.exists() and not path.is_file():
                    raise ValueError("恢复文件与已有目录冲突")
                other_profile = self._other_profile_path(record["path"], target)
                if other_profile is not None and other_profile.exists():
                    if not other_profile.is_file():
                        raise ValueError("恢复方向与已有目录冲突")
                    action = "保留" if mode == "keep" else "替换"
                else:
                    action = "新增" if existing is None else "相同" if existing == fingerprint else "保留" if mode == "keep" else "替换"
                files.append({"path": mapped, "action": action})
        token = hashlib.sha256(json.dumps([archive_hash, str(target), current_hash, mode]).encode()).hexdigest()
        plan = {"archive": str(archive_path.resolve()), "name": name, "target": str(target), "mode": mode,
                "token": token, "archive_hash": archive_hash, "tree_hash": current_hash, "files": files,
                "created_at": manifest["created_at"], "has_secrets": manifest["has_secrets"],
                "counts": {action: sum(item["action"] == action for item in files) for action in ("新增", "相同", "保留", "替换")}}
        return plan, manifest

    def restore(self, archive_path: Path, name: str, *, token: str, mode="keep") -> dict:
        self.restores.mkdir(parents=True, exist_ok=True)
        target = self.target(name)
        with (_locked(self.restores / f".{name}.lock"),
              closing(JobStore(self.restores / ".owners" / name, guard_restore=False)),
              archive_path.open("rb") as archive_source):
            if self.pending(name):
                raise ValueError("该目录有中断的恢复操作，请先整理中断恢复，再重新预览")
            plan, manifest = self._restore_plan(archive_path, name, mode, archive_source)
            if plan["token"] != token:
                raise ValueError("备份或目标目录已变化，请重新预览后再恢复")
            if target.exists():
                owner = JobStore(target / "run", guard_restore=False)
                owner.close()
            identity = uuid.uuid4().hex
            stage = self.restores / f".stage-{identity}"
            before = self.restores / f"{name}-before-{identity[:12]}"
            journal = self.restores / f".restore-{identity}.json"
            try:
                if target.exists():
                    shutil.copytree(target, stage)
                else:
                    stage.mkdir()
                actions = {item["path"]: item["action"] for item in plan["files"]}
                with zipfile.ZipFile(archive_source) as archive:
                    for record in manifest["files"]:
                        mapped = self._mapped(record["path"])
                        if actions[mapped] in {"相同", "保留"}:
                            continue
                        destination = stage / mapped
                        other_profile = self._other_profile_path(record["path"], stage)
                        if other_profile is not None:
                            other_profile.unlink(missing_ok=True)
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        if needs_migration(record["path"]):
                            destination.write_bytes(self._bytes(archive, record, manifest, target))
                        else:
                            with archive.open(record["path"]) as source, destination.open("wb") as output:
                                digest = hashlib.sha256()
                                for block in iter(lambda: source.read(1024 * 1024), b""):
                                    digest.update(block)
                                    output.write(block)
                                if digest.hexdigest() != record["sha256"]:
                                    raise ValueError("备份内容已变化，请重新预览")
                if str(load_config(stage / "config.yaml").output_dir) != "run":
                    raise ValueError("恢复配置必须使用独立 run 目录；请选择替换冲突配置")
                if sha(archive_path) != plan["archive_hash"] or tree_hash(target) != plan["tree_hash"]:
                    raise ValueError("资料在恢复期间发生变化，请重新预览")
                write_json(stage / ".paperloom-restore.json", {"version": 1, "archive_sha256": plan["archive_hash"],
                                                              "generation": identity})
                write_json(journal, {"status": "prepared", "target": str(target), "before": str(before), "stage": str(stage)})
                if target.exists():
                    rename_directory(target, before)
                try:
                    rename_directory(stage, target)
                except BaseException:
                    if before.exists() and not target.exists():
                        rename_directory(before, target)
                    raise
                write_json(journal, {"status": "complete", "target": str(target), "before": str(before) if before.exists() else ""})
                return {"target": str(target), "before": str(before) if before.exists() else "", "counts": plan["counts"]}
            finally:
                if stage.exists():
                    # This is our own randomly named staging directory, never the target.
                    contained(stage, self.restores)
                    shutil.rmtree(stage)

    def list(self) -> list[dict]:
        return [{"name": path.name, "path": str(path), "size": path.stat().st_size}
                for path in sorted(self.backups.glob("paperloom-*.zip"), reverse=True) if path.is_file()]

    def pending(self, name: str | None = None) -> builtins.list[dict]:
        result = []
        for path in self.restores.glob(".restore-*.json"):
            try:
                value = read_json(path)
            except (OSError, ValueError):
                continue
            if (
                isinstance(value, dict)
                and value.get("status") == "prepared"
                and value.get("target")
                and (name is None or Path(value["target"]).name == name)
            ):
                result.append({**value, "journal": str(path)})
        return result

    def recover_interrupted(self) -> int:
        count = 0
        for value in self.pending():
            target = Path(value["target"])
            name = target.name
            self.target(name)
            before = Path(value["before"])
            if (target.parent != self.restores or before.parent != self.restores
                    or not re.fullmatch(re.escape(name) + r"-before-[a-f0-9]{12}", before.name)):
                raise ValueError("恢复日志路径无效，请检查本地恢复记录")
            with _locked(self.restores / f".{name}.lock"), closing(JobStore(self.restores / ".owners" / name, guard_restore=False)):
                contained(before, self.restores)
                if not target.exists() and before.exists():
                    rename_directory(before, target)
                # A published target is kept. Unpublished staging data is retained
                # for inspection; no user data is deleted during crash recovery.
                write_json(Path(value["journal"]), {**value, "status": "reconciled"})
                count += 1
        return count
