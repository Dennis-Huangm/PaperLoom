import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from paperloom.utils import write_json
from paperloom.web import create_app
from tests.reading.test_reading_chat import config_path, wait_answer
from tests.reading.test_reading_references import report


def test_session_snapshots_survive_rewrites_restart_retry_and_rollback(config_path, monkeypatch):
    old_text = 'original-marker ' + 'a' * 31984
    new_text = 'revised-marker ' + 'b' * 31985
    root = config_path.parent / 'run'
    rid = report(config_path)
    markdown = (root / rid).with_name('report.md')
    markdown.write_text(old_text, encoding='utf-8')
    monkeypatch.setenv('LLM_API_KEY', 'fixture')
    seen = []

    def read(_client, _model, _messages, sources, update, checkpoint, **kwargs):
        result = sources.execute('read_report', {'paper_id': '2401.12345v1'})
        seen.append((result['text'], result['total_chars']))
        return 'done', False

    monkeypatch.setattr('paperloom.reading.reading_chat.run_reading', read)
    summary = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='summary'))])
    monkeypatch.setattr('paperloom.reading.reading_chat.create_completion', lambda *a, **kw: summary)

    def ask(client, sid, request_id, **extra):
        response = client.post(f'/api/reading/sessions/{sid}/messages',
                               json={'text': 'question', 'request_id': request_id, **extra})
        response.raise_for_status()
        assert response.json() == {'id': sid, 'request_id': request_id}
        value = wait_answer(client, sid)
        assert value['messages'][-1]['status'] == 'completed'
        return value['messages'][-2]['id']

    with TestClient(create_app(config_path)) as client:
        sid = client.post('/api/reading/sessions', json={'mode': 'report', 'report_id': rid}).json()['id']
        path = root / '.reading' / f'{sid}.json'
        first = ask(client, sid, 'first')
        # Simulate an existing installation with the inline message representation.
        write_json(path, client.app.state.reading.get(sid))
        assert path.read_text(encoding='utf-8').count(old_text) == 2

    with TestClient(create_app(config_path)) as client:
        for i in range(9):
            ask(client, sid, f'continued-{i}')
        assert seen == [(old_text[:12000], len(old_text))] * 10
        assert path.read_text(encoding='utf-8').count(old_text) == 1
        markdown.write_text(new_text, encoding='utf-8')
        revised = ask(client, sid, 'revised')
        assert seen[-1] == (new_text[:12000], len(new_text))

    with TestClient(create_app(config_path)) as client:
        pdf = markdown.with_name('paper.pdf')
        pdf.write_bytes(b'replacement material')
        read_bytes = Path.read_bytes

        def guard_pdf(path):
            assert path != pdf, 'Retry read the current PDF instead of using the saved materials'
            return read_bytes(path)

        with monkeypatch.context() as retry:
            retry.setattr(Path, 'read_bytes', guard_pdf)
            ask(client, sid, 'retry', retry_of=first)
        assert seen[-1] == (old_text[:12000], len(old_text))
        assert client.post(f'/api/reading/sessions/{sid}/messages',
                           json={'text': 'duplicate', 'request_id': 'retry'}).json() == {'id': sid, 'request_id': 'retry'}
        assert client.patch(f'/api/reading/sessions/{sid}', json={'title': 'Renamed'}).json() == {'id': sid, 'title': 'Renamed'}
        for response in (client.post('/api/reading/sessions', json={'report_id': rid}),
                         client.put(f'/api/reading/sessions/{sid}/references', json={'report_ids': [rid]})):
            response.raise_for_status()
            assert response.json()['id'] == sid
            assert old_text not in response.text and new_text not in response.text
        for url in ('/api/reading/sessions', f'/api/reading/sessions/{sid}'):
            payload = client.get(url).text
            assert old_text not in payload and new_text not in payload
        result = client.post(f'/api/reading/sessions/{sid}/rollback', json={'message_id': revised}).json()
        assert result['draft']['report'] == {'id': rid}
        assert old_text not in str(result) and new_text not in str(result)
        archive_path = path.with_name(result['archive_id'] + '.json')
        archived = archive_path.read_text(encoding='utf-8')
        assert archived.count(old_text) == archived.count(new_text) == 1
        active = path.read_text(encoding='utf-8')
        assert active.count(old_text) == 1 and new_text not in active
        archive = client.app.state.reading.get(result['archive_id'])
        assert archive['messages'][-2]['references'][0]['report']['text'] == old_text


def test_retry_legacy_single_paper_message_reads_its_original_report(config_path, monkeypatch):
    root = config_path.parent / 'run'
    rid = report(config_path)
    old_text = 'snapshot saved before per-message references existed'
    paper = json.loads((root / rid).with_name('metadata.json').read_text(encoding='utf-8'))['paper']
    sid = 'b' * 32
    message = {'role': 'user', 'id': 'original', 'text': 'question',
               'status': 'completed', 'report': {'id': rid, 'text': old_text}}
    write_json(root / '.reading' / f'{sid}.json', {'format': 1, 'id': sid, 'title': 'legacy', 'paper': paper,
                                                   'messages': [message]})
    monkeypatch.setenv('LLM_API_KEY', 'fixture')

    def read(_client, _model, _messages, sources, update, checkpoint, **kwargs):
        return sources.execute('read_report', {'paper_id': '2401.12345v1'})['text'], False

    monkeypatch.setattr('paperloom.reading.reading_chat.run_reading', read)
    with TestClient(create_app(config_path)) as client:
        response = client.post(f'/api/reading/sessions/{sid}/messages',
                               json={'text': 'retry', 'request_id': 'retry', 'retry_of': 'original'})
        response.raise_for_status()
        assert wait_answer(client, sid)['messages'][-1]['text'] == old_text


def test_interrupted_snapshot_save_keeps_previous_session(config_path, monkeypatch):
    with TestClient(create_app(config_path)) as client:
        reading = client.app.state.reading
        sid = reading.create(None, mode='workspace')['id']
        value = reading.get(sid)
        body = 'shared report text'
        selected = {'id': 'a', 'text': body, 'source_id': 'pdf-a'}
        other = {'id': 'b', 'text': body, 'source_id': 'pdf-b'}
        value['messages'] = [{'role': 'user', 'report': selected, 'references': [{'report': other}]}]
        reading.save(value)
        path = reading.path(sid)
        before = path.read_bytes()
        assert before.count(body.encode()) == 1
        assert reading.get(sid)['messages'] == value['messages']
        value['messages'][0]['report']['text'] = 'replacement'

        def interrupt(_source, _destination):
            raise OSError('interrupted write')

        with monkeypatch.context() as scoped:
            scoped.setattr(Path, 'replace', interrupt)
            with pytest.raises(OSError, match='interrupted write'):
                reading.save(value)
        assert path.read_bytes() == before
        assert reading.get(sid)['messages'][0]['report']['text'] == body
