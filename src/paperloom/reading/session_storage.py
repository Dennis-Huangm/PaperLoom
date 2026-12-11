"""Keep immutable report text once per reading session, in the session's atomic JSON file."""
from pathlib import Path

from ..utils import read_json, write_json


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


def read_session_history(path: Path):
    """Read visible history fields without expanding snapshots in past messages."""
    session = read_json(path, {})
    session.pop('report_texts', None)
    # Top-level fields are returned in the history list. Messages are searched
    # for visible conversation text and then discarded by the caller.
    session.pop('report', None)
    for ref in session.get('references', []):
        ref.pop('report', None)
    return session


def read_session(path: Path, default=None):
    session = read_json(path, default)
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
    write_json(path, stored)
