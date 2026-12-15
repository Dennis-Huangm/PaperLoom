"""Version-bound reading conversations, independent of report lifecycle."""
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import unicodedata
import threading
from urllib.parse import quote, urlsplit
import uuid
import base64
import logging
import os
from collections.abc import Collection
from typing import Callable, NamedTuple

from ..papers.paper_data import base_id, requested_version
from ..reports.report_store import explicit_report
from ..runtime.research_clients import ResearchClients
from ..runtime.jobs.task_runtime import TaskCancelled, task_checkpoint
from ..runtime.model_access.llm import LLMClient, ModelRequest
from ..sources.image_headers import image_size
from ..utils import read_json
from .session_storage import (discard_progress, display_history, read_session, read_session_history, set_aside,
                              write_answer_progress, write_session)
from .reading_sources import ReferencedSources
from .reading_math import mark_reading_formulas
from .reading_references import ReadingReferences
from .reading_model import run_reading, failure_message
from .reading_citations import (
    SOURCE_MARKER,
    normalize_source_markers,
    registered_evidence,
    recover_legacy_evidence,
    prepare_source_text,
)

log = logging.getLogger(__name__)


class _RenderedAnswer(NamedTuple):
    inputs: tuple[str, bool, str]
    html: str
    citations: list[dict]


class _ActiveTurn(NamedTuple):
    revision: str
    answer: dict
    history: dict
    report_ids: tuple[str, ...]
    pdf_names: tuple[str, ...]

    @classmethod
    def from_session(cls, revision, session):
        history = deepcopy(display_history(session))
        report_ids = set()
        pdf_names = set()
        for entry in [history, *history['messages']]:
            report_ids.update(ref['report_id'] for ref in entry.get('references', []))
            if entry.get('report'):
                report_ids.add(entry['report']['id'])
            if entry.get('role') != 'assistant':
                continue
            for evidence in registered_evidence(entry).values():
                if evidence.get('kind') != 'external':
                    pdf_names.add(f"{evidence['source_id']}.pdf")
        return cls(revision, deepcopy(session['messages'][-1]), history,
                   tuple(sorted(report_ids)), tuple(sorted(pdf_names)))


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def _record_answer_time(message, now):
    if message.get('status') == 'running':
        message.setdefault('started_at', now)
        message['progress_at'] = now
    if message.get('started_at'):
        if message.get('status') not in {'queued', 'running'}:
            message.setdefault('finished_at', now)
        end = message.get('finished_at') or now
        message['elapsed_seconds'] = max(0, (datetime.fromisoformat(end) -
            datetime.fromisoformat(message['started_at'])).total_seconds())


def history_search(row, query):
    """Match visible conversation text, never hidden tool/report snapshots."""
    def normalize(text):
        return ' '.join(unicodedata.normalize('NFKC', text).casefold().split())

    terms = normalize(query).split()
    if not terms:
        return {}
    fields = [('会话标题', row.get('title', ''))]

    def paper_fields(paper):
        fields.append(('论文标题', paper.get('title', '')))
        aid = paper.get('arxiv_id', '')
        fields.append(('论文 ID', aid + (f"v{paper['version']}" if paper.get('version') else '')))

    paper_fields(row.get('paper') or {})
    for ref in row.get('references', []):
        paper_fields(ref.get('paper') or {})
    for message in row.get('messages', []):
        for ref in message.get('references', []):
            paper_fields(ref.get('paper') or {})
        if message.get('role') in {'user', 'assistant'}:
            fields.append(('提问' if message['role'] == 'user' else '回答', message.get('text', '')))
    searchable = [(label, text, normalize(text)) for label, text in fields if text]
    if not all(any(term in normalized for _, _, normalized in searchable) for term in terms):
        return None
    # Prefer the field matching the most terms; ties keep title-first ordering.
    label, text, _ = max(searchable, key=lambda field: sum(term in field[2] for term in terms))
    text = ' '.join(unicodedata.normalize('NFKC', text).split())
    # Map case-folded offsets back to display text (casefold can expand characters).
    offsets = [i for i, char in enumerate(text) for _ in char.casefold()]
    folded = text.casefold()
    hits = [folded.find(term) for term in terms if term in folded]
    start = max(0, offsets[min(hits)] - 30) if hits else 0
    snippet = ('…' if start else '') + text[start:start + 150] + ('…' if start + 150 < len(text) else '')
    return {'label': label, 'snippet': snippet}


class ReadingService:
    def _start_session(self, path: Path):
        """Resume one saved session at start-up, or set it aside once loading it fails.

        One damaged session must not stop the service: it moves to ``.reading/damaged``.
        When only the in-flight answer is damaged, that answer is set aside alone and the
        conversation stays.
        """
        try:
            return self._resume(path)
        except Exception as exc:  # Whatever a disk error or a manual edit leaves behind.
            failure = exc
        if path.with_suffix('.progress').exists() and set_aside(path, failure, answer_only=True):
            try:
                return self._resume(path)
            except Exception as exc:
                failure = exc
        set_aside(path, failure)

    def _resume(self, path: Path):
        """Recover legacy evidence and mark answers that the restart cut as interrupted."""
        value = read_session(path, {})
        if not isinstance(value, dict):
            raise ValueError('会话内容格式无效')
        messages = value.get('messages', [])
        if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
            raise ValueError('会话消息格式无效')
        changed = recovered = False
        user = {}
        for message in messages:
            if message.get('role') == 'user':
                user = message
            evidence = recover_legacy_evidence(self.root, user, message)
            if evidence:
                registry = registered_evidence(message)
                registry.update({c['id']: c for c in evidence})
                message['evidence'] = list(registry.values())
                normalized = prepare_source_text(message['text'], registry)
                used = set(SOURCE_MARKER.findall(normalized))
                message['citations'] = [c for cid, c in registry.items() if cid in used]
                recovered = True
            if message.get('status') in {'queued', 'running'}:
                message.update(status='interrupted', detail='服务重启，回答已中断；可重试',
                               finished_at=message.get('progress_at', value.get('updated_at')))
                changed = True
        try:
            if changed:
                self.save(value)
            elif recovered:
                # Migration must not reorder old chats or change answer text.
                write_session(path, value)
        except OSError as exc:
            # The file itself is intact; the next start tries again.
            log.error('启动时无法更新阅读会话 %s：%s', path.name, exc)

    def __init__(self, root: Path, jobs, *, hidden_profiles: Callable[[], Collection[str]] = frozenset):
        self.root, self.jobs = root, jobs
        self.materials = ReadingReferences(root, hidden_profiles)
        self.folder = root / '.reading'
        self.folder.mkdir(exist_ok=True)
        self.lock = threading.RLock()
        self._active: dict[str, _ActiveTurn] = {}
        self.listeners: dict[str, set[Callable[[], None]]] = {}
        for path in self.folder.glob('*.json'):
            self._start_session(path)

    def path(self, sid):
        if not re.fullmatch(r'[a-f0-9]{32}', sid):
            raise ValueError('无效会话标识')
        return self.folder / f'{sid}.json'

    def get(self, sid):
        # Windows can reject opening a file while its atomic replacement completes.
        # Polling readers must share the writer lock, not just other writers.
        with self.lock:
            value = read_session(self.path(sid))
        if value is None:
            raise LookupError('阅读会话不存在')
        return value

    def save(self, value):
        with self.lock:
            now = timestamp()
            for message in value.get('messages', []):
                if message.get('role') == 'assistant':
                    _record_answer_time(message, now)
            value['updated_at'] = now
            sid = value['id']
            revision = write_session(self.path(sid), value)
            if revision:
                self._active[sid] = _ActiveTurn.from_session(revision, value)
            else:
                self._active.pop(sid, None)
            self._notify(sid)

    def _notify(self, sid):
        for notify in tuple(self.listeners.get(sid, ())):
            try:
                notify()
            except RuntimeError:
                pass

    def subscribe(self, sid, notify):
        with self.lock:
            self.require_session(sid)
            self.listeners.setdefault(sid, set()).add(notify)

    def require_session(self, sid):
        if not self.path(sid).is_file():
            raise LookupError('阅读会话不存在')

    def unsubscribe(self, sid, notify):
        with self.lock:
            listeners = self.listeners.get(sid, set())
            listeners.discard(notify)
            if not listeners:
                self.listeners.pop(sid, None)

    def present(self, sid, *, render_cache=None):
        return self.poll(sid, render_cache=render_cache)

    def poll(self, sid, revision=None, *, render_cache=None):
        """Return an answer delta only when the caller still holds the same visible history."""
        with self.lock:
            active = self._active.get(sid)
            if active is None:
                value = self.get(sid)
        if active is None:
            return self._render_view(value, render_cache, {}, {})
        report_cache = {}
        sources = {name: (self.folder / 'sources' / name).exists() for name in active.pdf_names}
        states = []
        for rid in active.report_ids:
            record = self.materials.lookup(rid, report_cache)
            paper = record.paper if record and isinstance(record.paper, dict) else {}
            states.append((record is not None, paper.get('arxiv_id'), paper.get('version'),
                           bool(record and record.markdown_path.is_file())))
        updated_at = active.answer.get('progress_at', active.history['updated_at'])
        # Legacy sessions without explicit references discover their paper via the catalog.
        token = None
        if 'references' in active.history:
            token = hashlib.sha256(json.dumps([active.revision, states, sources]).encode()).hexdigest()
        if token and token == revision:
            delta = {'references': [], 'messages': [deepcopy(active.answer)]}
            answer, = self._render_view(delta, render_cache, report_cache, sources, partial=True)['messages']
            return {'view_revision': token, 'answer_update': answer, 'updated_at': updated_at}
        value = deepcopy(active.history)
        value['messages'].append(deepcopy(active.answer))
        value['updated_at'] = updated_at
        if token:
            value['view_revision'] = token
        return self._render_view(value, render_cache, report_cache, sources)

    def _render_view(self, value, render_cache, report_cache, source_available, *, partial=False):
        from ..reports.markdown_rendering import ReportRenderError
        from ..reports.render import markdown_with_math
        if value.get('report'):
            value['report'].pop('text', None)
        if render_cache is not None and not partial:
            for removed in render_cache.keys() - {m.get('id') for m in value['messages']}:
                del render_cache[removed]
        references = self.materials.references(value, report_cache=report_cache)
        value['references'] = self.materials.present(references, report_cache=report_cache)
        for message in value['messages']:
            if 'references' in message:
                message['references'] = self.materials.present(message['references'], report_cache=report_cache)
            report = message.get('report')
            if report:
                report['missing'] = self.materials.lookup(report['id'], report_cache) is None
                report.pop('text', None)
            if message['role'] != 'assistant':
                continue
            if message.get('status') == 'running' and message.get('started_at'):
                message['elapsed_seconds'] = max(0, (datetime.now(timezone.utc) -
                    datetime.fromisoformat(message['started_at'])).total_seconds())
            citations = registered_evidence(message)
            # The full registry is durable server state, not the visible list of
            # excerpts actually referenced by this answer.
            message.pop('evidence', None)
            for item in citations.values():
                if item.get('kind') != 'external':
                    source_name = f"{item['source_id']}.pdf"
                    if source_name not in source_available:
                        source_available[source_name] = (self.folder / 'sources' / source_name).exists()
                    item['available'] = source_available[source_name]
            streaming = message.get('status') in {'queued', 'running'}
            mid = message.get('id')
            if render_cache is not None and mid is not None:
                # Keep registry order and JSON types: e.g. legacy true and 1
                # compare equal in Python but render different page labels.
                evidence_key = json.dumps(list(citations.values()), ensure_ascii=False, sort_keys=True) if citations else ''
                render_inputs = (message['text'], streaming, evidence_key)
                cached = render_cache.get(mid)
                if cached is not None and cached.inputs == render_inputs:
                    message['html'], message['citations'] = cached.html, cached.citations
                    continue
            text = prepare_source_text(message['text'], citations, streaming=streaming)
            used = set(SOURCE_MARKER.findall(text))
            message['citations'] = [c for cid, c in citations.items() if cid in used]
            citation_urls = set()
            def citation(match):
                item = citations.get(match[1])
                if not item:
                    return '（引用未核实）'
                if item.get('kind') == 'external':
                    target = urlsplit(item['url'])
                    if target.scheme not in ('http', 'https') or not target.hostname:
                        return '（外部来源地址无效）'
                    url = quote(item['url'], safe=":/?#@!$&*+,;=%-._~")
                    citation_urls.add(url)
                    return f'[来源 · {target.hostname}]({url})'
                label = f"第{item['page']}页"
                title = (item.get('paper_title') or item.get('paper_id') or '原文').replace('"', '&quot;').replace('\n', ' ')
                if item['available']:
                    citation_urls.add(item['url'])
                return f'[{label}]({item["url"]} "{title}")' if item['available'] else f"（{label}，文件已缺失）"
            text = SOURCE_MARKER.sub(citation, text)
            # Treat tag examples as literal text, including inside code spans.
            # Deleting angle-bracket content loses SVG names and comparisons.
            try:
                message['html'] = markdown_with_math(
                    text, allow_html=False, prepare_inline=mark_reading_formulas, allowed_links=citation_urls)[0]
            except ReportRenderError:
                # An incomplete table in a stream must not hide the rest of the conversation.
                # The client displays the original answer using textContent until it parses.
                message['html'] = ''
            if render_cache is not None and mid is not None:
                render_cache[mid] = _RenderedAnswer(render_inputs, message['html'], message['citations'])
        return value

    def events(self, sid):
        """Project one initial snapshot, then only the affected messages for this subscriber."""
        previous = None
        revision = None
        fields = {}
        render_cache = {}
        while True:
            value = self.poll(sid, revision, render_cache=render_cache)
            if 'answer_update' in value:
                answer = value['answer_update']
                changed = [] if previous[answer['id']] == answer else [answer]
                previous[answer['id']] = answer
                yield 'update', {**fields, 'updated_at': value['updated_at'], 'messages': changed}
                continue
            revision = value.get('view_revision')
            current = {m['id']: m for m in value['messages']}
            fields = {k: v for k, v in value.items() if k != 'messages'}
            if previous is None or list(current) != list(previous):
                event, payload = 'snapshot', value
            else:
                event = 'update'
                payload = {**fields, 'messages': [m for mid, m in current.items() if previous.get(mid) != m]}
            previous = current
            yield event, payload

    def list(self, aid='', q='', *, include_empty=True, mode=''):
        with self.lock:
            results = []
            for path in self.folder.glob('*.json'):
                row = read_session_history(path)
                if not include_empty and not row.get('messages'):
                    continue
                if mode and row.get('mode', 'report') != mode:
                    continue
                if aid and not any(r['paper'].get('arxiv_id') == base_id(aid) for r in self.materials.references(row)):
                    continue
                match = history_search(row, q)
                if match is None:
                    continue
                item = dict({k: v for k, v in row.items() if k != 'messages'},
                            message_count=len(row.get('messages', [])))
                if match:
                    item['search_match'] = match
                results.append(item)
            return sorted(results, key=lambda row: row['updated_at'], reverse=True)

    def report(self, aid, rid):
        report = explicit_report(self.root, base_id(aid), rid)
        if not report:
            raise LookupError('指定报告不存在')
        if requested_version(aid) and report.paper.get('version') != requested_version(aid):
            raise ValueError('报告修订版不匹配')
        return report

    def create(self, config, aid='', *, report_id='', report_ids=None, mode='report', new=False, origin='', source_date=''):
        references = (self.materials.resolve(report_ids) if report_ids is not None else
                      self.materials.resolve([report_id]) if report_id else
                      self.materials.for_paper(aid) if aid else [])
        if mode == 'report' and len(references) != 1:
            raise ValueError('报告侧栏只能引用当前报告对应的一篇论文')
        if aid and references and (base_id(aid) != references[0]['paper']['arxiv_id'] or
                requested_version(aid) and requested_version(aid) != references[0]['paper']['version']):
            raise ValueError('报告与指定论文版本不匹配')
        paper = references[0]['paper'] if references else {}
        with self.lock:
            if mode == 'report' and not new:
                existing = next((row for row in self.list(aid or paper['arxiv_id'])
                    if row.get('mode', 'report') == 'report' and row['paper']['version'] == paper['version']
                    and not row.get('archived')), None)
                if existing:
                    value = self.get(existing['id'])
                    value['references'] = references
                    self.save(value)
                    return self.present(existing['id'])
            value = {'format': 2, 'id': uuid.uuid4().hex, 'paper': paper, 'mode': mode,
                     'references': references, 'title': paper.get('title') or '新阅读对话',
                     'created_at': timestamp(), 'messages': []}
            self.save(value)
            return value

    def set_references(self, sid, report_ids, *, workspace=False):
        with self.lock:
            value = self.get(sid)
            if value.get('archived'):
                raise ValueError('归档会话只读，请新建对话')
            if any(m['status'] in {'queued', 'running'} for m in value['messages']):
                raise RuntimeError('请先停止正在生成的回答，再调整引用')
            old = {r['report_id']: r for r in self.materials.references(value)}
            added = {r['report_id']: r for r in self.materials.resolve([rid for rid in report_ids if rid not in old])}
            references = [deepcopy(old[rid] if rid in old else added[rid]) for rid in dict.fromkeys(report_ids)]
            if len({r['paper']['arxiv_id'] for r in references}) != len(references):
                raise ValueError('同一会话不能同时引用同一论文的不同报告版本')
            if not workspace and value.get('mode', 'report') == 'report':
                if len(references) != 1 or references[0]['paper']['arxiv_id'] != value['paper']['arxiv_id'] or references[0]['paper']['version'] != value['paper']['version']:
                    raise ValueError('报告侧栏只能引用当前报告对应的论文版本')
            value.update(references=references, format=2)
            if workspace:
                value['mode'] = 'workspace'
            self.save(value)
            return self.present(sid)

    def rename(self, sid, title):
        if not title.strip() or len(title) > 200:
            raise ValueError('会话标题需为 1–200 个字符')
        with self.lock:
            value = self.get(sid)
            value['title'] = title.strip()
            self.save(value)
            return value

    def delete(self, sid):
        with self.lock:
            self.stop(sid)
            self.path(sid).unlink()
            discard_progress(self.path(sid))
            self._notify(sid)

    def rollback(self, sid, mid):
        with self.lock:
            value = self.get(sid)
            if value.get('archived'):
                raise ValueError('归档会话只读，请新建对话')
            if any(m['status'] in {'queued', 'running'} for m in value['messages']):
                raise RuntimeError('请先停止正在生成的回答，再回退')
            index = next((i for i, m in enumerate(value['messages']) if m['id'] == mid), None)
            if index is None:
                raise ValueError('这轮对话已改变，请刷新后重试')
            if value['messages'][index]['role'] == 'assistant':
                index -= 1
            if index < 0 or value['messages'][index]['role'] != 'user':
                raise ValueError('找不到原问题')
            original = value['messages'][index]
            draft = {key: original[key] for key in ('text', 'selection', 'images', 'web_enabled') if key in original}
            if original.get('report'):
                draft['report'] = {'id': original['report']['id']}
            archive = deepcopy(value)
            archive.update(id=uuid.uuid4().hex, archived=True, title=value['title'] + ' · 回退前归档',
                           archive_of=sid, created_at=timestamp())
            self.save(archive)
            value['messages'] = value['messages'][:index]
            value.pop('memory', None)
            self.save(value)
            return {'session': self.present(sid), 'draft': draft, 'archive_id': archive['id']}

    def settings(self, config):
        saved = read_json(self.folder / 'settings' / 'config.json', {})
        settings = {**{'independent': False, 'model': config.llm.model, 'images': True,
                   'reasoning_effort': 'high',
                   'max_tools': 10, 'max_tokens': 4000}, **saved,
                'key_configured': bool(os.getenv('PAPERLOOM_READING_API_KEY')),
                'base_url': os.getenv('PAPERLOOM_READING_BASE_URL', '')}
        settings['effective_model'] = settings['model'] if settings['independent'] else config.llm.model
        return settings

    def submit(self, sid, config, *, text, request_id, selection='', report_id='', images=None, retry_of='', web_enabled=True):
        settings = self.settings(config)
        model = settings['effective_model']
        key_name = 'PAPERLOOM_READING_API_KEY' if settings['independent'] else config.llm.api_key_env
        url_name = 'PAPERLOOM_READING_BASE_URL' if settings['independent'] else config.llm.base_url_env
        key, url = os.getenv(key_name), os.getenv(url_name)
        if not key and not url:
            raise ValueError('请先配置阅读模型的 API Key 或兼容服务地址')
        if images and not settings['images']:
            raise ValueError('当前模型未启用图片能力，请更换配置')
        validated = []
        for picture in images or []:
            if not re.fullmatch(r'data:image/(?:png|jpeg|webp);base64,[A-Za-z0-9+/=]+', picture):
                raise ValueError('只接受 PNG、JPEG 或 WebP 图片')
            raw = base64.b64decode(picture.split(',', 1)[1], validate=True)
            if len(raw) > 5 * 1024 * 1024:
                raise ValueError('单张图片不能超过 5 MiB')
            # The header, not a decode: a 300 KiB PNG can expand to 600 MiB of pixels.
            size = image_size(raw)
            if size is None:
                raise ValueError('图片无法读取，只接受 PNG、JPEG 或 WebP 图片')
            if size[0] * size[1] > 20000000:
                raise ValueError('图片像素过大，请缩小到 2000 万像素以内')
            validated.append(picture)
        # get() returns a detached session. PDF reads, hashing and snapshot writes
        # must not hold the lock used by every session's stream and polling path.
        value = self.get(sid)
        if value.get('archived'):
            raise ValueError('归档会话只读，请新建对话')
        if any(m.get('request_id') == request_id for m in value['messages']):
            return value
        if retry_of:
            original = next((m for m in value['messages'] if m['id'] == retry_of and m['role'] == 'user'), None)
            if not original:
                raise ValueError('找不到需要重试的问题')
            # Retry the original question; report eligibility and image capability are rechecked below.
            web_enabled = original.get('web_enabled', False)
            text, selection, validated = original['text'], original.get('selection', ''), original.get('images', [])
            if validated and not settings['images']:
                raise ValueError('当前模型未启用图片能力，请更换配置')
        if any(m['status'] in {'queued', 'running'} for m in value['messages']):
            raise RuntimeError('当前会话正在回答，请等待或停止后发送')
        references = self.materials.references(value)
        saved_materials = None
        if retry_of:
            saved_materials = original.get('references')
            # Early single-paper sessions stored the snapshot only under report.
            old_report = original.get('report') or {}
            if saved_materials is None and old_report.get('id') and isinstance(old_report.get('text'), str):
                saved_materials = [{'report_id': old_report['id'], 'paper': value['paper'], 'report': old_report}]
            if saved_materials is not None:
                references = saved_materials
        materials = ([] if not references and value.get('mode') == 'workspace'
                     else self.materials.snapshot(references, reuse_saved=saved_materials is not None))
        report = None
        if report_id:
            report = next((r['report'] for r in materials if r['report_id'] == report_id), None)
            if report is None:
                raise ValueError('选区来源不在本轮引用范围中')
        elif retry_of:
            report = deepcopy(original.get('report'))
        elif value.get('mode', 'report') == 'report':
            report = materials[0]['report']
        if selection and not report:
            raise ValueError('提问选区需要指定来源报告')
        if references:
            # A report may have disappeared or changed version during a long read.
            self.materials.validate(references)
        with self.lock:
            current = self.get(sid)
            if any(m.get('request_id') == request_id for m in current['messages']):
                return current
            if current != value:
                raise RuntimeError('准备材料期间会话已改变，请刷新后重试')
            user = {'id': uuid.uuid4().hex, 'role': 'user', 'text': text, 'selection': selection,
                    'report': report, 'references': materials, 'images': validated, 'status': 'completed',
                    'request_id': request_id, 'created_at': timestamp(), 'retry_of': retry_of, 'web_enabled': web_enabled}
            answer = {'id': uuid.uuid4().hex, 'role': 'assistant', 'text': '', 'status': 'queued',
                      'model': model, 'citations': [], 'created_at': timestamp(), 'detail': '排队中'}
            if not value['messages'] and value['title'] in {value['paper'].get('title'), '新阅读对话'}:
                value['title'] = ' '.join(text.split())[:60]
            value['messages'].extend([user, answer])
            self.save(value)
            try:
                job = self.jobs.submit('reading', value['title'],
                    lambda: self.generate(sid, answer['id'], deepcopy(value), user, deepcopy(config),
                                          settings, model, key_name, url_name),
                    identity=f'reading:{sid}:{request_id}', profile_id=config.profile_id)
            except Exception:
                answer.update(status='failed', detail='任务提交失败，请重试')
                self.save(value)
                raise
            answer['job_id'] = job.id
            self.save(value)
            return value

    def update_answer(self, sid, mid, **fields):
        with self.lock:
            active = self._active.get(sid)
            if not active or active.answer['id'] != mid:
                raise TaskCancelled()
            message = active.answer.copy()
            if 'citations' in fields or 'evidence' in fields:
                evidence = registered_evidence(message)
                for item in [*fields.get('evidence', []), *fields.get('citations', [])]:
                    evidence[item['id']] = deepcopy(item)
                fields['evidence'] = list(evidence.values())
            message.update(deepcopy(fields))
            evidence = registered_evidence(message)
            normalized = prepare_source_text(message.get('text', ''), evidence,
                                             streaming=message['status'] in {'queued', 'running'})
            used = set(SOURCE_MARKER.findall(normalized))
            message['citations'] = [c for cid, c in evidence.items() if cid in used]
            if message['status'] == 'running':
                _record_answer_time(message, timestamp())
                write_answer_progress(self.path(sid), active.revision, message)
                self._active[sid] = active._replace(answer=message)
                self._notify(sid)
            else:
                value = self.get(sid)
                value['messages'][-1] = message
                self.save(value)

    def generate(self, sid, mid, value, user, config, settings, model, key_name, url_name):
        update = lambda **fields: self.update_answer(sid, mid, **fields)
        def checkpoint():
            task_checkpoint()
            with self.lock:
                active = self._active.get(sid)
                if not active or active.answer['id'] != mid:
                    raise TaskCancelled()
        try:
            update(status='running', detail='正在阅读问题')
            # The reading model's own connection, through the same gateway as every model call.
            gateway = LLMClient(replace(config.llm, model=model, api_key_env=key_name, base_url_env=url_name,
                                        figure_model_preset_id=''))
            with ResearchClients(config) as clients, closing(gateway):
                sources = ReferencedSources(self.root, value, user, clients, update, settings['images'])
                allowed = set(sources.sources)
                known_citations = {c['id']: c for m in value['messages'][:-2]
                                   for c in m.get('citations', []) if c.get('paper_id') in allowed}
                sources.citations = list(known_citations.values())
                update(citations=sources.citations)
                from .reading_context import make_context
                output_budget = settings['max_tokens']
                def summarize(text):
                    nonlocal output_budget
                    checkpoint()
                    update(detail='正在整理较早讨论')
                    allowance = min(1000, settings['max_tokens'] // 3)
                    output_budget -= allowance
                    summary = gateway.complete(ModelRequest(
                        role='general', user=text, max_tokens=allowance, label='整理较早讨论',
                        system='压缩阅读讨论，保留用户问题、已解释概念、未决问题和引用 ID。不要创造事实。摘要不是原文证据。')).text
                    checkpoint()
                    if not summary.strip():
                        raise RuntimeError('讨论摘要为空，请重试')
                    return summary
                messages, memory = make_context(value, user, images=settings['images'], summarize=summarize)
                if memory['text']:
                    with self.lock:
                        checkpoint()
                        stored = self.get(sid)
                        stored['memory'] = memory
                        self.save(stored)
                    update(summarized=True)
                answer, limited = run_reading(gateway, messages, sources, update, checkpoint,
                    max_tools=settings['max_tools'], max_tokens=output_budget,
                    reasoning_effort=settings['reasoning_effort'])
                known = {c['id'] for c in sources.citations}
                answer = prepare_source_text(answer, known)
                # A paper ID or invented marker cannot be repaired by guessing which
                # excerpt supports a claim. Keep the limitation visible in saved text.
                answer = SOURCE_MARKER.sub(lambda m: m[0] if m[1] in known else '（引用未核实）', answer)
                used = set(SOURCE_MARKER.findall(answer))
                update(text=answer, status='completed', limited=limited,
                       evidence=sources.citations,
                       citations=[c for c in sources.citations if c['id'] in used],
                       detail='本轮查阅或输出已停止，可发送“继续”' if limited else '回答完成')
        except TaskCancelled:
            try:
                if self.jobs.closed:
                    update(status='interrupted', detail='服务已关闭，保留部分回答')
                else:
                    update(status='stopped', detail='回答已停止，保留部分内容')
            except TaskCancelled:
                pass
            raise
        except Exception as exc:
            # SDK exceptions may include request details; do not persist credentials or raw responses.
            message = failure_message(exc)
            try:
                update(status='failed', detail=message)
            except TaskCancelled:
                pass
            raise RuntimeError(message) from None

    def stop(self, sid):
        job_ids = []
        with self.lock:
            value = self.get(sid)
            for message in value['messages']:
                if message['status'] in {'queued', 'running'}:
                    message.update(status='stopped', detail='回答已停止，保留部分内容')
                    if message.get('job_id'):
                        job_ids.append(message['job_id'])
            self.save(value)
        for job_id in job_ids:
            self.jobs.cancel(job_id)
        return value
