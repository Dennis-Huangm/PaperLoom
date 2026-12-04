import json
from types import SimpleNamespace as NS

import httpx
import pytest
from fastapi.testclient import TestClient
from openai.resources.chat.completions import Completions

from paperloom.discovery.active_search import ActiveSearch
from paperloom.reading import public_sources
from paperloom.web import create_app
from tests.reading.test_reading_chat import config_path, wait_answer


def test_public_tools_preserve_excerpts_across_restart(config_path, monkeypatch):
    monkeypatch.setenv('LLM_API_KEY', 'fixture')
    url = 'https://example.org/data-card'
    fetched = []

    def fetch(target):
        fetched.append(target)
        return target, b'<article><h1>Evaluation</h1><p>The held-out split contains 24 examples.</p></article>', 'text/html'

    monkeypatch.setattr(public_sources, 'fetch_public', fetch)
    monkeypatch.setattr(ActiveSearch, 'web_leads', staticmethod(lambda query: [{'title':'Dataset', 'url':url, 'snippet':'Preview'}]))
    tools = [('search_web', {'query':'data card'}), ('search_papers', {'mode':'id', 'query':'2401.12345v1'}),
             ('open_source', {'url':url}), ('find_in_source', {'url':url, 'query':'held-out'})]

    def complete(_self, *, messages, **kwargs):
        results = [json.loads(m['content']) for m in messages if m['role'] == 'tool']
        count = len(results)
        if count < len(tools):
            name, args = tools[count]
            call = NS(index=0, id=str(count), function=NS(name=name, arguments=json.dumps(args)))
            yield NS(choices=[NS(delta=NS(content=None, tool_calls=[call]), finish_reason='tool_calls')])
        else:
            assert results[1]['results'][0]['url'].endswith('2401.12345v1')
            cid = results[-1]['passages'][0]['citation_id']
            yield NS(choices=[NS(delta=NS(content=f'24 个样本。[[来源:{cid}]]', tool_calls=[]), finish_reason='stop')])

    monkeypatch.setattr(Completions, 'create', complete)
    with TestClient(create_app(config_path)) as client:
        sid = client.post('/api/reading/sessions', json={'mode':'workspace'}).json()['id']
        path = '/api/reading/sessions/' + sid
        client.post(path+'/messages', json={'text':'查数据划分', 'request_id':'once'}).raise_for_status()
        answer = wait_answer(client, sid)['messages'][-1]
        assert answer['status'] == 'completed', answer['detail']
        assert fetched == [url]
        assert [step['name'] for step in answer['steps']] == [name for name, _ in tools]
        citation, = answer['citations']
        assert citation['accessed_at'] and '24 examples' in citation['quote']
        assert url in answer['html'] and '[[来源:' not in answer['html']
    with TestClient(create_app(config_path)) as client:
        restored = client.get(path).json()
        assert restored['references'] == []
        assert restored['messages'][-1]['citations'] == [citation]
        assert fetched == [url]


def test_private_redirect_never_connects_to_private_host(monkeypatch):
    requested = []
    def stream(_self, method, destination, **kwargs):
        from contextlib import nullcontext
        requested.append(str(destination))
        return nullcontext(httpx.Response(302, headers={'location':'http://127.0.0.1/'}))
    monkeypatch.setattr(httpx.Client, 'stream', stream)
    monkeypatch.setattr(public_sources.socket, 'getaddrinfo',
                        lambda host, *a, **kw: [(2,1,6,'',(host if host=='127.0.0.1' else '1.1.1.1',80))])
    with pytest.raises(ValueError, match='公开网络'):
        public_sources.fetch_public('http://example.org')
    assert requested == ['http://1.1.1.1']


def test_unversioned_arxiv_link_reads_resolved_revision(tmp_path):
    from paperloom.config import AppConfig
    from paperloom.reading.external_tools import ExternalTools
    paper = NS(arxiv_id='1706.03762', version=7)
    clients = NS(config=AppConfig(), arxiv=NS(get=lambda aid:paper))
    sources = ExternalTools(clients, tmp_path)
    assert sources.document_url('https://arxiv.org/pdf/1706.03762.pdf') == 'https://arxiv.org/pdf/1706.03762v7'
    assert sources.document_url('https://arxiv.org/pdf/1706.03762v3') == 'https://arxiv.org/pdf/1706.03762v3'


def test_github_blob_with_changed_metadata_still_reads_visible_text(monkeypatch):
    body = (b'<script type="application/json" data-target="react-app.embeddedData">'
            b'{"payload":[]}</script><main>README content</main>')
    monkeypatch.setattr(public_sources, 'fetch_public', lambda url: (url, body, 'text/html'))
    doc = public_sources.read_document('https://github.com/example/project/blob/main/README.md')
    assert doc.text == 'README content' and not doc.code_lines


def test_raw_github_source_links_to_revision_and_lines(monkeypatch):
    sha = 'a' * 40
    monkeypatch.setattr(public_sources, 'fetch_public', lambda url: (url, b'one\ntwo\n', 'text/plain'))
    doc = public_sources.read_document(f'https://raw.githubusercontent.com/org/repo/{sha}/src/main.py')
    assert doc.passage(4)[1] == f'https://github.com/org/repo/blob/{sha}/src/main.py#L2-L2'
