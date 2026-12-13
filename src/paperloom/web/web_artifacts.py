"""Safe local report presentation, including artifacts made by older releases."""
from pathlib import Path
import html
import logging
import re
import stat

from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from ..profiles.profiles import PROFILE_ID_RE
from ..reports.render import report_document
from ..reports.markdown_rendering import ReportRenderError
from ..reports.report_visits import ReportVisitStore
from ..utils import read_json


_DATE_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ALLOWED_ARTIFACT_ROOTS = frozenset({
    "weekly",
    "comparisons",
    "citations",
    "versions",
    "version-batches",
    "papers",
})
_ALLOWED_SINGLE_FILE_SUFFIXES = frozenset({
    ".html",
    ".md",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".avif",
    ".svg",
    ".pdf",
})
_BLOCKED_SUFFIXES = frozenset({".lock", ".log", ".db", ".sqlite", ".sqlite3", ".env"})


def is_allowed_artifact_path(path: str) -> bool:
    """Explicit allowlist for browser-servable published artifacts under output_root."""
    parts = Path(path).parts
    if not parts:
        return False
    for part in parts:
        folded = part.casefold()
        if not folded or folded.startswith(".") or folded in {"..", "/"}:
            return False
        if Path(folded).suffix in _BLOCKED_SUFFIXES:
            return False
    if len(parts) == 1:
        # Standalone single-report directory mounts serve rendered report/media files only.
        return Path(parts[0]).suffix.casefold() in _ALLOWED_SINGLE_FILE_SUFFIXES
    root = parts[0]
    if root == "direction-overviews":
        # Each run also contains private search data and downloaded materials.
        return (
            len(parts) == 4
            and PROFILE_ID_RE.fullmatch(parts[1]) is not None
            and re.fullmatch(r"[0-9a-f]{32}", parts[2]) is not None
            and parts[3] in {"report.html", "report.md"}
        )
    return bool(_DATE_DIR_RE.fullmatch(root) or root in _ALLOWED_ARTIFACT_ROOTS)


class ReportStaticFiles(StaticFiles):
    def _record_open(self, path: str) -> None:
        parts = Path(path).parts
        # Only single-paper catalog reports participate, never weekly/overview pages.
        if (len(parts) != 4 or parts[1] != 'reports'
                or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', parts[0])):
            return
        metadata, info = self.lookup_path(Path(path).with_name('metadata.json').as_posix())
        if not info or not stat.S_ISREG(info.st_mode):
            return
        try:
            payload = read_json(Path(metadata), {}) or {}
            if not isinstance(payload, dict):
                return
            paper = payload.get('paper') or {}
            if not isinstance(paper, dict):
                return
            ReportVisitStore(Path(self.directory)).record(
                str(paper.get('arxiv_id') or ''), Path(path).as_posix())
        except (OSError, ValueError):
            # A history write failure must not prevent reading the report.
            logging.getLogger(__name__).warning('无法保存报告打开记录：%s', path, exc_info=True)

    def _report(self, path: str) -> str | None:
        # Use StaticFiles' containment and symlink checks for every source file.
        markdown_name = Path(path).with_suffix('.md').as_posix()
        source, info = self.lookup_path(markdown_name)
        if not info or not stat.S_ISREG(info.st_mode):
            return None
        metadata_name = Path(path).with_name('metadata.json').as_posix()
        metadata, metadata_info = self.lookup_path(metadata_name)
        payload: dict = {}
        if metadata_info and stat.S_ISREG(metadata_info.st_mode):
            try:
                payload = read_json(Path(metadata), {}) or {}
            except (OSError, ValueError):
                pass
        if not isinstance(payload, dict):
            payload = {}
        paper = payload.get('paper') or {}
        if not isinstance(paper, dict):
            paper = {}
        # Legacy unscoped artifacts can be saved through the report catalog.
        arxiv_id = str(paper.get('arxiv_id') or '') if payload.get('profile_id') else ''
        return report_document(Path(source).read_text(encoding='utf-8'),
                               str(payload.get('title') or paper.get('title') or Path(path).parent.name), arxiv_id,
                               profile_id=str(payload.get('profile_id') or ''), report_id=Path(path).as_posix(),
                               catalog_arxiv_id=str(paper.get('arxiv_id') or ''),
                               image_root=Path(source).parent)

    def _task_result(self, path: str, kind: str) -> str | None:
        from bs4 import BeautifulSoup
        from ..runtime.task_result import task_document
        source, info = self.lookup_path(Path(path).with_suffix('.md').as_posix())
        if info and stat.S_ISREG(info.st_mode):
            content = Path(source).read_text(encoding='utf-8')
        else:
            source, info = self.lookup_path(path)
            if not info or not stat.S_ISREG(info.st_mode):
                return None
            tree = BeautifulSoup(Path(source).read_text(encoding='utf-8'), 'html.parser')
            article = tree.select_one('.report-article')
            if article is None:
                return None
            # Legacy receipts have HTML only. Re-sanitize extracted content.
            content = article.decode_contents()
        return task_document(content, '版本追踪与同步', kind)

    async def get_response(self, path, scope):
        if not is_allowed_artifact_path(path):
            from starlette.exceptions import HTTPException
            raise HTTPException(status_code=404)
        if Path(path).name == 'index.html' and Path(path).parts and Path(path).parts[0] == 'citations':
            from ..related_work.graph_store import read_graph
            from ..related_work.graph_render import render_graph
            graph_name = Path(path).with_name('graph.json').as_posix()
            graph_path, info = self.lookup_path(graph_name)
            if info and stat.S_ISREG(info.st_mode):
                try:
                    graph = await run_in_threadpool(read_graph, Path(graph_path))
                    document = await run_in_threadpool(render_graph, graph, '/static/')
                except (ValueError, TypeError, KeyError, OSError):
                    return HTMLResponse('<h1>图谱暂时无法读取</h1><p>数据损坏或版本不受支持，请重新生成或更新应用。</p>', status_code=422)
                return HTMLResponse(document, headers={'Cache-Control': 'no-cache'})
        response = await super().get_response(path, scope)
        from ..runtime.task_result import artifact_kind
        kind = artifact_kind(path)
        if scope['method'] in {'GET', 'HEAD'} and (kind or Path(path).name == 'report.html'):
            try:
                document = (await run_in_threadpool(self._task_result, path, kind) if kind
                            else await run_in_threadpool(self._report, path))
            except ReportRenderError as exc:
                return HTMLResponse(
                    '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
                    '<title>报告排版检查未通过</title><h1>报告排版检查未通过</h1>'
                    f'<p>{html.escape(str(exc))}</p><p><a href="report.md">查看原始 Markdown</a></p></html>',
                    status_code=422, headers={'Cache-Control': 'no-cache'})
            if document is not None:
                response = HTMLResponse(document, headers={'Cache-Control': 'no-cache'})
        if Path(path).name == 'report.html':
            # HTML-only legacy reports must also reach us on repeated opens.
            response.headers['Cache-Control'] = 'no-cache'
        if (scope['method'] == 'GET' and Path(path).name == 'report.html'
                and (200 <= response.status_code < 300 or response.status_code == 304)):
            await run_in_threadpool(self._record_open, path)
        return response
