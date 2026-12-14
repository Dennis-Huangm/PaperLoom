"""Prefetch selected PDF revisions. Parsing stays on the generation thread."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import re
import shutil
import time

from ..config import runtime_workers
from ..runtime.jobs.task_runtime import task_checkpoint
from ..sources.pdf_download import reusable_pdf
from ..utils import read_json


class OverviewDownloads:
    def __init__(self, destination, archive):
        self.destination = destination
        self.archive = archive
        self.pool = ThreadPoolExecutor(max_workers=runtime_workers(2), thread_name_prefix="overview-pdf")
        self.pending = {}
        self.history = {}
        self.log = []
        for meta in destination.parent.glob("*/metadata.json"):
            if meta.parent == destination or not re.fullmatch("[a-f0-9]{32}", meta.parent.name):
                continue
            try:
                for paper in read_json(meta, {}).get("sources", []):
                    if paper.get("material") == "fulltext":
                        key = paper["arxiv_id"], paper["version"]
                        self.history.setdefault(key, []).append(meta.parent)
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                continue

    def close(self):
        self.pool.shutdown(wait=True, cancel_futures=True)

    def prepare(self, source):
        key = source["arxiv_id"], source["version"]
        if type(key[1]) is not int or key[1] <= 0 or key in self.pending:
            return
        self.pending[key] = self.pool.submit(copy_context().run, self._fetch, key)

    def _fetch(self, key):
        aid, version = key
        relative = "materials/" + aid.replace("/", "_") + f"v{version}/paper.pdf"
        path = self.destination / relative
        started = time.monotonic()
        for previous in self.history.get(key, []):
            task_checkpoint()
            old = previous / relative
            if not reusable_pdf(old):
                continue
            try:
                with old.open("rb") as stream:
                    stream.seek(-1024, 2)
                    if b"%%EOF" not in stream.read():
                        continue
                path.parent.mkdir(parents=True, exist_ok=True)
                temp = path.with_suffix(".copy")
                try:
                    shutil.copyfile(old, temp)
                    if not reusable_pdf(temp) or temp.stat().st_size != old.stat().st_size:
                        continue
                    temp.replace(path)
                finally:
                    temp.unlink(missing_ok=True)
                return path, "previous_pdf", time.monotonic() - started
            except OSError:
                continue
        task_checkpoint()
        self.archive.download_version(aid, version, path)
        return path, "archive", time.monotonic() - started

    def obtain(self, source):
        key = source["arxiv_id"], source["version"]
        self.prepare(source)
        path, route, seconds = self.pending.pop(key).result()
        self.log.append({"arxiv_id": key[0], "version": key[1], "route": route, "seconds": round(seconds, 2)})
        return path
