from types import SimpleNamespace

import pytest

from paperloom.reading.reading_chat import ReadingService


@pytest.mark.parametrize('terminal', ['completed', 'failed', 'stopped'])
def test_execution_time_freezes_at_terminal_state(tmp_path, monkeypatch, terminal):
    service = ReadingService(tmp_path, SimpleNamespace(cancel=lambda _: None))
    sid = 'a' * 32
    value = {'id': sid, 'messages': [{'id': 'answer', 'role': 'assistant', 'status': 'queued'}]}
    service.save(value)
    monkeypatch.setattr('paperloom.reading.reading_chat.timestamp', lambda: '2026-10-07T00:00:00+00:00')
    service.update_answer(sid, 'answer', status='running')
    monkeypatch.setattr('paperloom.reading.reading_chat.timestamp', lambda: '2026-10-07T00:01:18+00:00')
    if terminal == 'stopped':
        service.stop(sid)
    else:
        service.update_answer(sid, 'answer', status=terminal)
    assert service.get(sid)['messages'][0]['elapsed_seconds'] == 78
    monkeypatch.setattr('paperloom.reading.reading_chat.timestamp', lambda: '2026-10-08T00:00:00+00:00')
    service.save(service.get(sid))
    assert service.get(sid)['messages'][0]['elapsed_seconds'] == 78


def test_restart_uses_last_progress_not_downtime(tmp_path, monkeypatch):
    service = ReadingService(tmp_path, None)
    sid = 'b' * 32
    monkeypatch.setattr('paperloom.reading.reading_chat.timestamp', lambda: '2026-10-07T00:00:00+00:00')
    service.save({'id': sid, 'messages': [{'id': 'answer', 'role': 'assistant', 'status': 'running'}]})
    monkeypatch.setattr('paperloom.reading.reading_chat.timestamp', lambda: '2026-10-07T00:00:12+00:00')
    service.update_answer(sid, 'answer', text='Partial')
    monkeypatch.setattr('paperloom.reading.reading_chat.timestamp', lambda: '2026-10-08T00:00:00+00:00')
    recovered = ReadingService(tmp_path, None).get(sid)['messages'][0]
    assert recovered['status'] == 'interrupted'
    assert recovered['elapsed_seconds'] == 12


def test_old_progress_cannot_overwrite_a_new_revision_or_terminal_save(tmp_path):
    service = ReadingService(tmp_path, None)
    sid = 'c' * 32
    service.save({'id': sid, 'messages': [{'id': 'answer', 'role': 'assistant', 'status': 'queued'}]})
    progress = service.path(sid).with_suffix('.progress')
    service.update_answer(sid, 'answer', status='running', text='first')
    stale = progress.read_bytes()
    service.update_answer(sid, 'answer', text='second')
    service.rename(sid, 'New title')
    progress.write_bytes(stale)
    assert service.get(sid)['messages'][-1]['text'] == 'second'
    service.update_answer(sid, 'answer', status='completed', text='final')
    progress.write_bytes(stale)  # e.g. a crash between committing the base and cleanup
    recovered = ReadingService(tmp_path, None).get(sid)
    assert recovered['title'] == 'New title'
    assert recovered['messages'][-1]['text'] == 'final'


def test_live_subscribers_share_history_and_reconnect_at_current_progress(tmp_path, monkeypatch):
    service = ReadingService(tmp_path, None)
    sid = 'd' * 32
    original = {'id': sid, 'title': 'original', 'references': [], 'messages': [
        {'id': 'user', 'role': 'user', 'status': 'completed', 'text': 'question',
         'report': {'id': 'missing', 'text': 'x' * 256000}},
        {'id': 'answer', 'role': 'assistant', 'status': 'queued', 'text': ''},
    ]}
    service.save(original)
    original['messages'][0]['text'] = 'mutated after saving'
    subscribers = [{}, {}]
    with monkeypatch.context() as patch:
        patch.setattr(service, 'get', lambda _: pytest.fail('stream reread the session history'))
        streams = [service.events(sid), service.events(sid)]
        service.subscribe(sid, lambda: None)
        for stream in streams:
            assert next(stream)[0] == 'snapshot'
        for text in ('first', 'second', 'third'):
            service.update_answer(sid, 'answer', status='running', text=text)
            for cache in subscribers:
                view = service.present(sid, render_cache=cache)
                assert view['messages'][0]['text'] == 'question'
                assert 'text' not in view['messages'][0]['report']
                assert view['messages'][-1]['text'] == text
                view['messages'][0]['text'] = 'subscriber-local edit'
            for stream in streams:
                kind, payload = next(stream)
                assert kind == 'update'
                assert [(m['id'], m['text']) for m in payload['messages']] == [('answer', text)]
        assert next(service.events(sid))[1]['messages'][-1]['text'] == 'third'
        assert service.present(sid, render_cache={})['messages'][-1]['text'] == 'third'
    service.rename(sid, 'renamed')
    assert next(streams[0])[1]['title'] == 'renamed'
    assert service.present(sid)['title'] == 'renamed'
    service.update_answer(sid, 'answer', status='completed', text='done')
    assert service.present(sid)['messages'][-1]['text'] == 'done'
    service.delete(sid)
    with pytest.raises(LookupError):
        service.present(sid)


def test_delete_succeeds_when_windows_backup_keeps_progress_file_open(tmp_path, monkeypatch):
    service = ReadingService(tmp_path, None)
    sid = 'e' * 32
    service.save({'id': sid, 'references': [], 'messages': [
        {'id': 'answer', 'role': 'assistant', 'status': 'running', 'text': ''}]})
    path = service.path(sid)
    original_unlink = type(path).unlink

    def unlink(file, *args, **kwargs):
        if file.suffix == '.progress':
            raise PermissionError('File in use')
        return original_unlink(file, *args, **kwargs)

    monkeypatch.setattr(type(path), 'unlink', unlink)
    service.delete(sid)
    assert path.with_suffix('.progress').exists()
    with pytest.raises(LookupError):
        service.get(sid)
