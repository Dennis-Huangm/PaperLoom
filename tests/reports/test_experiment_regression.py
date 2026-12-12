"""Offline coverage of the opt-in live experiment regression tool."""
from pathlib import Path
import json
import runpy

import pytest

from paperloom.runtime.model_access.llm import ModelRequest, ModelResponse


def test_recording_gateway_rejects_changed_prompts_and_never_silently_goes_live(tmp_path):
    script = Path(__file__).resolve().parents[2] / 'scripts/maintenance/experiment_regression.py'
    gateway = runpy.run_path(str(script))['RecordingGateway']
    calls = []

    class FakeClient:
        def complete(self, request, *, on_attempt):
            calls.append(request.role)
            assert not request.retry_on_error
            on_attempt({'event': 'finished', 'prompt_tokens': 100, 'reasoning_tokens': 0, 'other': 'ignored'})
            return ModelResponse('一份已完成的结果', 'stop')

    request = ModelRequest('extraction', '抽取', '输入原文')
    live = gateway(tmp_path, FakeClient())
    result = live.complete(request)
    metrics = json.loads((tmp_path / 'extraction/metrics.json').read_text('utf8'))
    assert metrics['elapsed'] >= 0 and metrics['role'] == 'extraction'
    assert metrics['attempts'] == [{'prompt_tokens': 100, 'reasoning_tokens': 0}]
    with pytest.raises(ValueError, match='repeated'):
        live.complete(request)
    assert gateway(tmp_path, None).complete(request).text == result.text
    with pytest.raises(ValueError, match='stale replay'):
        gateway(tmp_path, None).complete(ModelRequest('extraction', '抽取', '其他论文'))
    with pytest.raises(FileNotFoundError):
        gateway(tmp_path, None).complete(ModelRequest('writing', '改写', '缺少存档'))
    assert calls == ['extraction']


def test_fresh_recording_round_trip_and_pdf_pin(tmp_path):
    import hashlib
    import re

    import fitz

    script = Path(__file__).resolve().parents[2] / 'scripts/maintenance/experiment_regression.py'
    module = runpy.run_path(str(script))
    library = tmp_path / 'library'
    folder = library / '2026-01-01/reports/2506.00001-v1-test'
    folder.mkdir(parents=True)
    recordings = tmp_path / 'records'
    recordings.mkdir()
    with fitz.open() as pdf:
        pdf.new_page().insert_text((40, 80), 'An independent test case with no table and two different scores.')
        pdf.save(folder / 'paper.pdf')
    (folder / 'metadata.json').write_text(json.dumps({
        'paper': {'arxiv_id': '2506.00001', 'version': 1, 'metadata_status': 'complete', 'title': 'Test'}
    }), encoding='utf8')
    digest = hashlib.sha256((folder / 'paper.pdf').read_bytes()).hexdigest()
    module['CASES']['2506.00001'] = (1, digest, 0, 'No table')
    calls = []

    class FakeClient:
        def complete(self, request, *, on_attempt):
            calls.append(request.role)
            if request.role == 'extraction':
                return ModelResponse('- 实验记录：{"条件":"示例","结果":"双分数"} [[P1-S1]]', 'stop')
            if request.role == 'review':
                return ModelResponse('{"edits":[]}', 'stop')
            token = re.search(r'\[\[证据ID:Q1-[a-f0-9-]+\]\]', request.user)[0]
            return ModelResponse('## 研究问题与背景\n## 核心方法\n## 实验设置\n## 关键结果\n两个分数。'
                                 + token + '\n## 局限性\n', 'stop')

    assert module['run_case'](library, recordings, '2506.00001', FakeClient())
    assert module['run_case'](library, recordings, '2506.00001', None)
    assert calls == ['extraction', 'writing']
    with pytest.raises(ValueError, match='review missing'):
        module['run_case'](library, recordings, '2506.00001', None, review=True)
    reviewed = tmp_path / 'reviewed'
    reviewed.mkdir()
    assert module['run_case'](library, reviewed, '2506.00001', FakeClient(), review=True)
    assert module['run_case'](library, reviewed, '2506.00001', None, review=True)
    assert calls[-3:] == ['extraction', 'writing', 'review']
    assert len(list(folder.iterdir())) == 2
    (folder / 'paper.pdf').write_bytes(b'changed')
    with pytest.raises(FileNotFoundError, match='No matching local PDF'):
        module['run_case'](library, recordings, '2506.00001', FakeClient())
    assert calls == ['extraction', 'writing', 'extraction', 'writing', 'review']
