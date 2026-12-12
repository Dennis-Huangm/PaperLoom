"""Concurrency boundaries for snapshotting local reading materials."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest

from paperloom.config import AppConfig
from paperloom.reading.reading_chat import ReadingService
from tests.reading.test_reading_references import report


@pytest.fixture
def slow_pdf(tmp_path, monkeypatch):
    rid = report(tmp_path / 'config.yaml')
    root = tmp_path / 'run'
    pdf = (root / rid).with_name('paper.pdf')
    pdf.write_bytes(b'original paper')
    config = AppConfig(output_dir=str(root))
    monkeypatch.setenv(config.llm.api_key_env, 'fixture')
    jobs = Mock()
    jobs.submit.return_value.id = 'job'
    service = ReadingService(root, jobs)
    sid = service.create(config, report_id=rid)['id']
    other = service.create(config, mode='workspace')['id']
    reading, release = Event(), Event()
    read = Path.read_bytes

    def delayed_read(path):
        if path == pdf and not reading.is_set():
            reading.set()
            assert release.wait(8)
        return read(path)

    monkeypatch.setattr(Path, 'read_bytes', delayed_read)
    with ThreadPoolExecutor(2) as pool:
        pending = pool.submit(service.submit, sid, config, text='question', request_id='req')
        try:
            assert reading.wait(3)
            assert pool.submit(service.poll, other).result(2)['id'] == other
            yield service, sid, config, pending, release, pdf
        finally:
            release.set()


@pytest.mark.parametrize('action', ['delete', 'stop', 'references', 'remove_report'])
def test_slow_material_snapshot_does_not_block_other_sessions_or_commit_stale_turns(slow_pdf, action):
    service, sid, _, pending, release, pdf = slow_pdf
    if action == 'references':
        service.set_references(sid, [], workspace=True)
    elif action == 'remove_report':
        pdf.with_name('report.html').unlink()
    else:
        getattr(service, action)(sid)
    release.set()
    with pytest.raises({'delete': LookupError, 'remove_report': ValueError}.get(action, RuntimeError)):
        pending.result(3)
    service.jobs.submit.assert_not_called()
    if action == 'delete':
        assert not service.path(sid).exists()
    else:
        assert not service.get(sid)['messages']


@pytest.mark.parametrize('request_id', ['req', 'different'])
def test_overlapping_submissions_queue_at_most_one_turn(slow_pdf, request_id):
    service, sid, config, pending, release, _ = slow_pdf
    first = service.submit(sid, config, text='question', request_id=request_id)
    release.set()
    if request_id == 'req':
        assert pending.result(3)['messages'] == first['messages']
    else:
        with pytest.raises(RuntimeError):
            pending.result(3)
    service.jobs.submit.assert_called_once()
    assert len(service.get(sid)['messages']) == 2
