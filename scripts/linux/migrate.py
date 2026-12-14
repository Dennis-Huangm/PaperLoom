"""Offline migration of live Windows references. Never rewrite archival report contents."""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import json
from pathlib import Path, PureWindowsPath
import shutil
import sys
import tempfile

from paperloom.utils import write_json


@dataclass(frozen=True, slots=True)
class _OutputDir:
    path: Path
    resolved: Path


@dataclass(slots=True)
class MigrationReport:
    changed: int = 0
    backup: Path | None = None
    skipped: list[str] = field(default_factory=list)
    ambiguous_outputs: list[str] = field(default_factory=list)
    ambiguous_projects: list[str] = field(default_factory=list)


def _parse_windows_path(value) -> PureWindowsPath | None:
    if not isinstance(value, str) or not value.strip():
        return None
    path = PureWindowsPath(value)
    if not path.is_absolute() or path.drive.startswith("\\") or ".." in path.parts:
        return None
    return path


def _parts_key(path: PureWindowsPath) -> tuple[str, ...]:
    return tuple(part.casefold() for part in path.parts)


def _reject_symlinks_within(path: Path, scope: _OutputDir) -> Path:
    current = path
    while True:
        if current.is_symlink():
            raise ValueError(f"拒绝通过符号链接访问迁移路径：{current}")
        if current == scope.path:
            break
        parent = current.parent
        if parent == current:
            raise ValueError(f"迁移路径超出输出目录边界：{path}")
        current = parent
    resolved = path.resolve()
    if not resolved.is_relative_to(scope.resolved):
        raise ValueError(f"迁移路径超出输出目录边界：{path}")
    return resolved


def _validate_layout(project: Path, output: Path) -> tuple[Path, _OutputDir]:
    if project.is_symlink():
        raise ValueError("项目目录不能是符号链接")
    if output.is_symlink():
        raise ValueError("输出目录不能是符号链接")
    project_resolved = project.resolve()
    output_resolved = output.resolve()
    if (not output.is_dir() or output_resolved == project_resolved
            or output_resolved == output_resolved.parent
            or project_resolved.is_relative_to(output_resolved)):
        raise ValueError("请指定独立且已复制好的输出目录")
    scope = _OutputDir(output, output_resolved)
    if (project / "backups").is_symlink():
        raise ValueError("backups 目录不能是符号链接")
    jobs_dir = output / ".jobs"
    if jobs_dir.exists() or jobs_dir.is_symlink():
        _reject_symlinks_within(jobs_dir, scope)
        if not jobs_dir.is_dir():
            raise ValueError(".jobs 必须是目录")
        lock = jobs_dir / "owner.lock"
        if lock.exists() or lock.is_symlink():
            _reject_symlinks_within(lock, scope)
        for path in sorted(jobs_dir.glob("*.json")):
            _reject_symlinks_within(path, scope)
    for path in sorted(output.glob("version-state-*.json")):
        _reject_symlinks_within(path, scope)
    collab = output / "collaboration.json"
    if collab.exists() or collab.is_symlink():
        _reject_symlinks_within(collab, scope)
    return project_resolved, scope


def _target_file(scope: _OutputDir, suffix: tuple[str, ...]) -> Path | None:
    if not suffix:
        return None
    try:
        resolved = _reject_symlinks_within(scope.path.joinpath(*suffix), scope)
    except ValueError:
        return None
    return resolved if resolved.is_file() else None


def _read_dict(path: Path, skipped: list[str]) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON 顶层不是对象")
        return data
    except (OSError, ValueError, TypeError):
        skipped.append(str(path))
        return None


def _iter_version_events(data: dict):
    items = data.get("items")
    if not isinstance(items, dict):
        return
    for item in items.values():
        if not isinstance(item, dict):
            continue
        events = item.get("events")
        if not isinstance(events, list):
            continue
        for event in events:
            if isinstance(event, dict):
                yield event


def _relocate(raw, scope: _OutputDir, source_output: PureWindowsPath | None, *, versions: bool = False):
    if source_output is None:
        return raw
    path = _parse_windows_path(raw)
    if not path:
        return raw
    prefix_parts = _parts_key(source_output)
    path_parts = _parts_key(path)
    if len(path_parts) <= len(prefix_parts) or path_parts[:len(prefix_parts)] != prefix_parts:
        return raw
    suffix = path.parts[len(prefix_parts):]
    if versions and suffix[0].casefold() != "versions":
        return raw
    target = _target_file(scope, suffix)
    return str(target) if target is not None else raw


def _resolve_unique(
    explicit: PureWindowsPath | None,
    observed: dict[tuple[str, ...], PureWindowsPath],
) -> tuple[PureWindowsPath | None, list[str]]:
    if explicit is not None:
        return explicit, []
    if len(observed) == 1:
        return next(iter(observed.values())), []
    if len(observed) > 1:
        return None, [str(path) for path in observed.values()]
    return None, []


def _infer_sources(
    project_resolved: Path,
    scope: _OutputDir,
    version_records: list[tuple[Path, dict]],
    job_records: list[tuple[Path, dict]],
    collab_data: dict | None,
    *,
    source_project: str | None = None,
    source_output: str | None = None,
) -> tuple[PureWindowsPath | None, PureWindowsPath | None, list[str], list[str]]:
    explicit_project = _parse_windows_path(source_project) if source_project is not None else None
    if source_project is not None and explicit_project is None:
        raise ValueError("source_project 必须是 Windows 绝对路径，且不能包含 .. 或 UNC 路径")
    explicit_output = _parse_windows_path(source_output) if source_output is not None else None
    if source_output is not None and explicit_output is None:
        raise ValueError("source_output 必须是 Windows 绝对路径，且不能包含 .. 或 UNC 路径")

    observed_outputs: dict[tuple[str, ...], PureWindowsPath] = {}
    observed_projects: dict[tuple[str, ...], PureWindowsPath] = {}
    target_project = _parse_windows_path(str(project_resolved))
    target_output = _parse_windows_path(str(scope.resolved))
    target_project_key = _parts_key(target_project) if target_project is not None else None
    target_output_key = _parts_key(target_output) if target_output is not None else None

    def record(bucket: dict[tuple[str, ...], PureWindowsPath], ignore_key: tuple[str, ...] | None, candidate: PureWindowsPath | None) -> None:
        if candidate is None:
            return
        key = _parts_key(candidate)
        if key != ignore_key:
            bucket.setdefault(key, candidate)

    if collab_data is not None:
        record(observed_outputs, target_output_key, _parse_windows_path(collab_data.get("storage_root")))

    for _, data in job_records:
        request = data.get("request")
        if not isinstance(request, dict):
            continue
        job_root = _parse_windows_path(request.get("project_root"))
        record(observed_projects, target_project_key, job_root)
        cfg = request.get("config")
        if isinstance(cfg, dict):
            raw_out = cfg.get("output_dir")
            win_out = _parse_windows_path(raw_out)
            if win_out is not None:
                record(observed_outputs, target_output_key, win_out)
            elif job_root is not None and isinstance(raw_out, str) and raw_out.strip() and not raw_out.startswith(("/", "\\")):
                rel = PureWindowsPath(raw_out)
                if not rel.is_absolute() and ".." not in rel.parts:
                    record(observed_outputs, target_output_key, job_root.joinpath(*rel.parts))

    for _, data in version_records:
        for event in _iter_version_events(data):
            path = _parse_windows_path(event.get("report_path"))
            if path is None:
                continue
            for index in range(1, len(path.parts) - 1):
                if path.parts[index].casefold() != "versions":
                    continue
                if _target_file(scope, path.parts[index:]) is not None:
                    record(observed_outputs, target_output_key, PureWindowsPath(*path.parts[:index]))

    effective_output, ambiguous_outputs = _resolve_unique(explicit_output, observed_outputs)
    if (effective_output is None and not ambiguous_outputs
            and explicit_project is not None and scope.resolved.is_relative_to(project_resolved)):
        effective_output = explicit_project.joinpath(*scope.resolved.relative_to(project_resolved).parts)

    effective_project, ambiguous_projects = _resolve_unique(explicit_project, observed_projects)
    return effective_project, effective_output, ambiguous_projects, ambiguous_outputs


def migrate(
    project: Path,
    output: Path,
    *,
    apply: bool = False,
    source_project: str | None = None,
    source_output: str | None = None,
) -> MigrationReport:
    project_resolved, scope = _validate_layout(project, output)
    report = MigrationReport()

    version_records: list[tuple[Path, dict]] = []
    for path in sorted(output.glob("version-state-*.json")):
        data = _read_dict(path, report.skipped)
        if data is not None:
            version_records.append((path, data))

    job_records: list[tuple[Path, dict]] = []
    jobs_dir = output / ".jobs"
    if jobs_dir.is_dir():
        for path in sorted(jobs_dir.glob("*.json")):
            data = _read_dict(path, report.skipped)
            if data is not None:
                job_records.append((path, data))

    collab_path = output / "collaboration.json"
    collab_data = _read_dict(collab_path, report.skipped) if collab_path.is_file() else None

    effective_project, effective_output, ambiguous_projects, ambiguous_outputs = _infer_sources(
        project_resolved,
        scope,
        version_records,
        job_records,
        collab_data,
        source_project=source_project,
        source_output=source_output,
    )
    report.ambiguous_projects = ambiguous_projects
    report.ambiguous_outputs = ambiguous_outputs

    def save(path: Path, data: dict) -> None:
        report.changed += 1
        if not apply:
            return
        if report.backup is None:
            parent = project_resolved / "backups"
            if parent.is_symlink():
                raise ValueError("backups 目录不能是符号链接")
            parent.mkdir(mode=0o700, exist_ok=True)
            report.backup = Path(tempfile.mkdtemp(prefix="windows-paths-", dir=parent))
        resolved_path = _reject_symlinks_within(path, scope)
        copy = report.backup / resolved_path.relative_to(scope.resolved)
        copy.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.copy2(resolved_path, copy)
        write_json(resolved_path, data)

    for path, data in version_records:
        dirty = False
        for event in _iter_version_events(data):
            raw = event.get("report_path")
            updated = _relocate(raw, scope, effective_output, versions=True)
            if updated != raw:
                event["report_path"] = updated
                dirty = True
        if dirty:
            save(path, data)

    for path, data in job_records:
        request = data.get("request")
        if not isinstance(request, dict):
            continue
        raw_root = request.get("project_root")
        win_root = _parse_windows_path(raw_root)
        if (effective_project is not None and win_root is not None
                and _parts_key(win_root) == _parts_key(effective_project)
                and raw_root != str(project_resolved)):
            request["project_root"] = str(project_resolved)
            save(path, data)

    if collab_data is not None:
        operations = collab_data.get("operations")
        if isinstance(operations, dict):
            dirty = False
            for operation in operations.values():
                if not isinstance(operation, dict):
                    continue
                request = operation.get("request")
                if isinstance(request, dict):
                    for key in ("report_path", "report_html", "pdf_path"):
                        raw = request.get(key)
                        updated = _relocate(raw, scope, effective_output)
                        if updated != raw:
                            request[key] = updated
                            dirty = True
                targets = operation.get("targets")
                if isinstance(targets, dict):
                    for step in targets.values():
                        if not isinstance(step, dict):
                            continue
                        downloaded = step.get("downloaded_pdf")
                        if isinstance(downloaded, dict):
                            raw = downloaded.get("path")
                            updated = _relocate(raw, scope, effective_output)
                            if updated != raw:
                                downloaded["path"] = updated
                                dirty = True
            # Keep storage_root unchanged. A move must invalidate desktop associations.
            if dirty:
                save(collab_path, collab_data)

    return report


def _run_migration(
    project: Path,
    output: Path,
    *,
    apply: bool,
    source_project: str | None = None,
    source_output: str | None = None,
) -> MigrationReport:
    _validate_layout(project, output)
    if apply:
        from paperloom.runtime.jobs.job_store import JobStore

        store = JobStore(output)
        try:
            return migrate(
                project,
                output,
                apply=True,
                source_project=source_project,
                source_output=source_output,
            )
        finally:
            store.close()
    return migrate(
        project,
        output,
        apply=False,
        source_project=source_project,
        source_output=source_output,
    )


def _print_report(result: MigrationReport, *, apply: bool) -> None:
    print("Changed" if apply else "Would change", result.changed, "file(s).", "Backup:", result.backup)
    if result.skipped:
        print(f"Skipped {len(result.skipped)} unreadable file(s):", ", ".join(result.skipped))
    if result.ambiguous_outputs:
        print(
            "Skipped ambiguous Windows output paths; rerun with --source-output:",
            ", ".join(result.ambiguous_outputs),
        )
    if result.ambiguous_projects:
        print(
            "Skipped ambiguous Windows project roots; rerun with --source-project:",
            ", ".join(result.ambiguous_projects),
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="写入变更并在 backups/ 下保留原文件备份")
    mode.add_argument("--auto", action="store_true", help="供 setup.sh 调用：默认输出目录自动应用，自定义目录只读预览")
    parser.add_argument("--output", help="指定输出目录，默认读取 config.yaml 的 output_dir")
    parser.add_argument("--source-project", help="指定原 Windows 项目根目录（如 D:\\PaperLoom）")
    parser.add_argument("--source-output", help="指定原 Windows 输出目录（如 D:\\PaperLoom\\run）")
    args = parser.parse_args(argv)
    project = Path.cwd()
    from paperloom.config import load_config

    configured = str(args.output or load_config(project / "config.yaml").output_dir)
    if args.auto:
        if _parse_windows_path(configured) is not None and not configured.startswith("/"):
            print(
                "config.yaml output_dir still looks like a Windows path; "
                "update output_dir to a Linux path, then run scripts/linux/migrate.py.",
                file=sys.stderr,
            )
            return 0
        raw_output = Path(configured)
        output = raw_output if raw_output.is_absolute() else project / raw_output
        if not output.exists() and not output.is_symlink():
            return 0
        if output.is_symlink():
            raise SystemExit("输出目录不能是符号链接")
        if not output.is_dir():
            return 0
        is_default = not project.is_symlink() and output.resolve() == (project / "run").resolve()
        if not is_default:
            print("Configured custom output_dir detected. Previewing Windows path migration (read-only):")
        try:
            result = _run_migration(
                project,
                output,
                apply=is_default,
                source_project=args.source_project,
                source_output=args.source_output,
            )
        except (ValueError, RuntimeError) as exc:
            raise SystemExit(str(exc)) from exc
        _print_report(result, apply=is_default)
        if not is_default:
            print("To apply, stop PaperLoom and run: .venv-linux/bin/python scripts/linux/migrate.py --apply")
        return 0

    raw_output = Path(configured)
    output = raw_output if raw_output.is_absolute() else project / raw_output
    try:
        result = _run_migration(
            project,
            output,
            apply=args.apply,
            source_project=args.source_project,
            source_output=args.source_output,
        )
    except (ValueError, RuntimeError) as exc:
        raise SystemExit(str(exc)) from exc
    _print_report(result, apply=args.apply)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
