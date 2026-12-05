"""Publish a delta over OpenSSH and atomically select the complete static library."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import tarfile
import tempfile
import uuid
from pathlib import Path
from typing import Any

from .mobile_export import export_catalog

REMOTE_ROOT = "/var/lib/paperloom-mobile"
# Files shared with the previous release are hard links. --unlink-first ensures
# replacing a changed file cannot modify the library people are still reading.
ACTIVATE = """
set -eu
cd "$3"
exec 9>publish.lock
flock -x 9
old=$(readlink current || :)
[ "$old" = "$1" ] || { echo '报告库已由另一发布更新，请重试' >&2; exit 1; }
stage=$2
mkdir "$stage"
cleanup() {
    if [ "$(readlink current || :)" != "$stage" ]; then rm -rf -- "$stage"; fi
    rm -f -- "$stage.link"
}
trap cleanup EXIT
if [ -n "$old" ]; then cp -al "$old/." "$stage/"; fi
tar -xzf - --unlink-first --no-same-owner -C "$stage"
test -f "$stage/site/index.html"
test -f "$stage/manifest.json"
ln -s "$stage" "$stage.link"
mv -Tf "$stage.link" current
trap - EXIT
if [ -n "$old" ]; then rm -rf -- "$old" || echo "Previous release cleanup postponed" >&2; fi
"""


def _ssh(host: str, command: str, **kwargs) -> bytes:
    binary = "ssh"
    if os.name == "nt":
        system_ssh = Path(os.environ["SystemRoot"]) / "System32/OpenSSH/ssh.exe"
        if system_ssh.is_file():
            binary = str(system_ssh)
    result = subprocess.run([binary, "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                             "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
                             host, command], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=900, **kwargs)
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise OSError(detail[-500:] or "SSH 发布中断，请重试。")
    return result.stdout


def publish_mobile(host: str, items: list[dict[str, Any]]) -> dict[str, int]:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", host):
        raise ValueError("手机报告库需要有效的 SSH 主机别名")
    raw = _ssh(host, f"cd {REMOTE_ROOT} && if test -L current; then cat current/manifest.json; "
                     "elif test ! -e current; then echo '{}'; else exit 1; fi", stdin=subprocess.DEVNULL)
    previous = json.loads(raw)
    old = previous.get("release", "")
    if previous and not re.fullmatch(r"release-[0-9a-f]{32}", old):
        raise ValueError("服务器报告库清单无效")
    with tempfile.TemporaryDirectory(prefix="paperloom-mobile-") as folder:
        root = Path(folder)
        site = root / "site"
        entries = export_catalog(items, site, previous.get("entries", {}))
        hashes = previous.get("files", {}).copy()
        changed = []
        for file in sorted(site.rglob("*")):
            if file.is_file():
                key = file.relative_to(site).as_posix()
                digest = hashlib.sha256(file.read_bytes()).hexdigest()
                if hashes.get(key) != digest:
                    changed.append(file)
                    hashes[key] = digest
        if changed or entries != previous.get("entries"):
            release = "release-" + uuid.uuid4().hex
            manifest = {"release": release, "entries": entries, "files": hashes}
            (root / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
            with tempfile.TemporaryFile() as stream:
                with tarfile.open(fileobj=stream, mode="w:gz", compresslevel=2) as archive:
                    for file in [*changed, root / "manifest.json"]:
                        archive.add(file, arcname=file.relative_to(root).as_posix())
                stream.seek(0)
                command = shlex.join(["bash", "-c", ACTIVATE, "publish", old, release, REMOTE_ROOT])
                _ssh(host, command, stdin=stream)
    return {"reports": len(entries), "files": len(changed)}
