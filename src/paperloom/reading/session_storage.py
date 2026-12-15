"""Atomic reading sessions with deduplicated report snapshots and durable in-flight answers."""
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4
import json
import logging

from ..utils import read_json, write_json


log = logging.getLogger(__name__)

_MAX_MERGE_BYTES = 64 * 1024**2


def set_aside(path: Path, reason: BaseException, *, answer_only: bool = False) -> bool:
    """Move a damaged session, or only its in-flight answer, to ``damaged/`` beside it.

    Returns whether anything moved. A file that cannot be moved stays where it is.
    """
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    folder = path.parent / 'damaged'
    moved = False
    for file in [path.with_suffix('.progress')] if answer_only else [path, path.with_suffix('.progress')]:
        if not file.exists():
            continue
        target = folder / f'{file.name}.{stamp}'
        try:
            folder.mkdir(exist_ok=True)
            file.replace(target)
        except OSError as exc:
            log.error('阅读会话文件 %s 已损坏（%s），也无法移走：%s', file.name, reason, exc)
            continue
        moved = True
        log.warning('阅读会话文件已损坏，已移到 %s：%s', target, reason)
    return moved


def portable_session_chunks(path, progress_path):
    """Fold live progress into a standalone JSON record for a portable backup."""
    if path.stat().st_size + progress_path.stat().st_size > _MAX_MERGE_BYTES:
        # Preserve both revision-tagged records in one portable document. The
        # reader performs the same merge as it does for a live progress file.
        yield b'{"packed_session":'
        with path.open('rb') as base:
            yield from iter(lambda: base.read(1024 * 1024), b'')
        yield b',"answer_progress":'
        with progress_path.open('rb') as progress:
            yield from iter(lambda: progress.read(1024 * 1024), b'')
        yield b'}'
        return
    for piece in json.JSONEncoder(ensure_ascii=False, indent=2).iterencode(read_packed_session(path)):
        yield piece.encode('utf-8')


def _map_reports(session, transform):
    def map_entry(entry):
        mapped = entry.copy()
        if entry.get('report'):
            mapped['report'] = transform(entry['report'])
        if entry.get('references'):
            mapped['references'] = [
                {**ref, 'report': transform(ref['report'])} if ref.get('report') else ref
                for ref in entry['references']
            ]
        return mapped

    mapped = map_entry(session)
    if 'messages' in session:
        mapped['messages'] = [map_entry(message) for message in session['messages']]
    return mapped


def read_packed_session(path: Path, default=None):
    """Merge the current answer without expanding any report snapshots."""
    session = read_json(path, default)
    if session is None:
        return None
    embedded = None
    if 'packed_session' in session and 'answer_progress' in session:
        embedded = session['answer_progress']
        session = session['packed_session']
    revision = session.pop('progress_revision', None)
    if revision:
        # The main file is committed first. A crash before sidecar cleanup
        # must never apply a progress record from a previous save or turn.
        try:
            progress = embedded if embedded is not None else read_json(path.with_suffix('.progress'), {})
        except FileNotFoundError:
            progress = {}
        if progress.get('revision') == revision:
            answer = progress['answer']
            if answer['id'] != session['messages'][-1]['id']:
                raise ValueError('阅读会话中的回答进度不匹配')
            session['messages'][-1] = answer
            session['updated_at'] = answer['progress_at']
    return session


def write_answer_progress(path: Path, revision: str, answer):
    write_json(path.with_suffix('.progress'), {'revision': revision, 'answer': answer})


def discard_progress(path: Path):
    try:
        path.with_suffix('.progress').unlink(missing_ok=True)
    except PermissionError:
        # A backup can briefly hold this file open on Windows. Only the owning
        # session revision can make it visible again.
        pass


def read_session_history(path: Path):
    """Read visible history fields without expanding snapshots in past messages."""
    session = read_packed_session(path, {})
    session.pop('report_texts', None)
    # Top-level fields are returned in the history list. Messages are searched
    # for visible conversation text and then discarded by the caller.
    session.pop('report', None)
    for ref in session.get('references', []):
        ref.pop('report', None)
    return session


def read_session(path: Path, default=None):
    session = read_packed_session(path, default)
    if session is None or 'report_texts' not in session:
        return session
    texts = session.pop('report_texts')
    if not isinstance(texts, list):
        raise ValueError('阅读会话中的报告正文快照无效')

    def restore(material):
        if 'text_index' not in material:
            return material
        restored = material.copy()
        index = restored.pop('text_index')
        if type(index) is not int or not 0 <= index < len(texts) or not isinstance(texts[index], str):
            raise ValueError('阅读会话中的报告正文快照无效')
        restored['text'] = texts[index]
        return restored

    return _map_reports(session, restore)


def display_history(session):
    """Detach the immutable part of an active turn, omitting private report bodies."""
    history = {**session, 'messages': session['messages'][:-1]}
    return _map_reports(history, lambda material: {k: v for k, v in material.items() if k != 'text'})


def write_session(path: Path, session):
    indices: dict[str, int] = {}

    def pack(material):
        if not isinstance(material.get('text'), str):
            return material
        saved = material.copy()
        text = saved.pop('text')
        saved['text_index'] = indices.setdefault(text, len(indices))
        return saved

    stored = _map_reports(session, pack)
    if indices:
        stored['report_texts'] = list(indices)
    messages = stored.get('messages', [])
    progress_path = path.with_suffix('.progress')
    revision = None
    if messages and messages[-1].get('role') == 'assistant' and messages[-1].get('status') in {'queued', 'running'}:
        revision = uuid4().hex
        stored['progress_revision'] = revision
        # Mark the session as active for backups even before its first delta.
        # Keep any earlier revision readable until the base commits.
        if not progress_path.exists():
            write_json(progress_path, {})
    write_json(path, stored)
    if revision:
        return revision
    discard_progress(path)
    return None
