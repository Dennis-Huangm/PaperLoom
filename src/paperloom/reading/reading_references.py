"""Resolve reading materials exclusively from the local report library."""
from collections.abc import Callable, Collection
from copy import deepcopy
import hashlib
import uuid

from ..papers.paper_data import base_id, requested_version
from ..reports.report_store import find_report_by_id, html_reports, quality_rank


class ReadingReferences:
    def __init__(self, root, hidden_profiles: Callable[[], Collection[str]] = frozenset):
        self.root = root
        # Returns the deleted research directions, asked anew each time: their reports stay hidden.
        self.hidden_profiles = hidden_profiles

    def _visible(self, records):
        hidden = self.hidden_profiles()
        return [record for record in records
                if record and str(record.metadata.get('profile_id') or '') not in hidden]

    def catalog(self):
        chosen = {}
        for record in self._visible(html_reports(self.root)):
            paper = record.paper
            aid, version = paper.get('arxiv_id'), paper.get('version')
            if not aid or type(version) is not int or version < 1:
                continue
            previous = chosen.get(aid)
            rank = lambda r: (r.paper['version'], quality_rank(r.metadata), r.html_path.stat().st_mtime_ns)
            if previous is None or rank(record) > rank(previous):
                chosen[aid] = record
        return [self.describe(record) for record in chosen.values()]

    def describe(self, record):
        return {'report_id': record.report_id, 'paper': record.paper,
                'missing': not record.markdown_path.is_file()}

    def lookup(self, report_id, report_cache):
        """Reuse both hits and misses within one reading operation."""
        if report_id not in report_cache:
            report_cache[report_id] = find_report_by_id(self.root, report_id, exact_catalog_id=True)
        return report_cache[report_id]

    def resolve(self, report_ids, *, report_cache=None):
        report_cache = {} if report_cache is None else report_cache
        result, papers = [], set()
        for rid in dict.fromkeys(report_ids):
            record = self.lookup(rid, report_cache)
            if not record or not record.markdown_path.is_file():
                raise ValueError('报告缺失或不可读，请恢复报告或移除该引用')
            paper = record.paper
            aid, version = paper.get('arxiv_id'), paper.get('version')
            if not aid or type(version) is not int or version < 1:
                raise ValueError('报告未记录明确论文版本，不能引用')
            if aid in papers:
                raise ValueError('同一会话不能同时引用同一论文的不同报告版本')
            papers.add(aid)
            result.append(self.describe(record))
        return result

    def for_paper(self, aid, *, report_cache=None):
        version = requested_version(aid)
        report_cache = {} if report_cache is None else report_cache
        report_cache.update((r.report_id, r) for r in html_reports(self.root))
        matches = [r for r in self._visible(report_cache.values())
                   if r and r.paper.get('arxiv_id') == base_id(aid)
                   and (not version or r.paper.get('version') == version)
                   and type(r.paper.get('version')) is int and r.markdown_path.is_file()]
        if not matches:
            raise ValueError('生成对应版本的报告后才可阅读对话')
        chosen = max(matches, key=lambda r: (r.paper['version'], quality_rank(r.metadata), r.html_path.stat().st_mtime_ns))
        return self.resolve([chosen.report_id], report_cache=report_cache)

    def references(self, value, *, report_cache=None):
        if 'references' in value:
            return value['references']
        paper = value['paper']
        try:
            return self.for_paper(f"{paper['arxiv_id']}v{paper['version']}", report_cache=report_cache)
        except ValueError:
            return [{'report_id': '', 'paper': paper, 'missing': True}]

    def validate(self, references, *, report_cache=None):
        resolved = self.resolve([r['report_id'] for r in references], report_cache=report_cache)
        if len(resolved) != len(references):
            raise ValueError('引用范围无效，请重新选择论文')
        for old, new in zip(references, resolved):
            if any(old['paper'].get(k) != new['paper'].get(k) for k in ('arxiv_id', 'version')):
                raise ValueError('报告版本已改变，请移除引用后重新选择')
        return resolved

    def present(self, references, *, report_cache=None):
        report_cache = {} if report_cache is None else report_cache
        result = []
        for ref in references:
            try:
                self.validate([ref], report_cache=report_cache)
                missing = False
            except ValueError:
                missing = True
            result.append({'report_id': ref['report_id'], 'paper': ref['paper'], 'missing': missing})
        return result

    def snapshot(self, references, *, reuse_saved=False):
        report_cache = {}
        validated = self.validate(references, report_cache=report_cache)
        if not validated:
            raise ValueError('请先引用至少一篇已有报告的论文')
        result = []
        for original, ref in zip(references, validated, strict=True):
            record = report_cache[ref['report_id']]
            try:
                text = record.markdown_path.read_text(encoding='utf-8')
            except (OSError, UnicodeError) as exc:
                raise ValueError('报告缺失或不可读，请恢复报告或移除该引用') from exc
            if not text.strip():
                raise ValueError('报告内容为空，请重新生成报告')
            # Retry uses the original round after validating today’s report.
            saved = original.get('report') or {}
            if reuse_saved and saved.get('id') == ref['report_id'] and isinstance(saved.get('text'), str):
                result.append(deepcopy(original))
                continue
            material = {'id': ref['report_id'], 'text': text}
            if record.pdf_path.is_file():
                data = record.pdf_path.read_bytes()
                source_id = hashlib.sha256(data).hexdigest()
                cache = self.root / '.reading' / 'sources'
                cache.mkdir(parents=True, exist_ok=True)
                target = cache / f'{source_id}.pdf'
                if not target.exists():
                    temporary = cache / f'{source_id}-{uuid.uuid4().hex}.tmp'
                    try:
                        temporary.write_bytes(data)
                        try:
                            temporary.replace(target)
                        except PermissionError:
                            # Another session can publish the identical hash first
                            # and have it open for reading on Windows.
                            if not target.is_file():
                                raise
                    finally:
                        temporary.unlink(missing_ok=True)
                material['source_id'] = source_id
            result.append({**ref, 'report': material})
        return result
