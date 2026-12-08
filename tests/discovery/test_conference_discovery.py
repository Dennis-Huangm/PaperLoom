from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from paperloom.config import DiscoveryConfig
from paperloom.discovery.discovery import DiscoveryService
from paperloom.papers.models import Author, Paper


def paper(aid='2101.00001', published=None):
    old = published or datetime(2021, 1, 1, tzinfo=timezone.utc)
    return Paper(aid, 'Reliable agents', [Author('Ada Researcher')], 'Agent reasoning',
                 ['cs.AI'], 'cs.AI', old, old, f'https://arxiv.org/abs/{aid}',
                 f'https://arxiv.org/pdf/{aid}')


def test_neurips_follows_main_volume_before_association_and_caches_it(tmp_path):
    import httpx
    from paperloom.discovery.conference_discovery import ConferenceClient
    root = 'https://proceedings.neurips.cc/paper_files/paper/2025'
    main = root + '/vol38-main-conference'
    pages = {
        root: '<a href="/paper_files/paper/2025/vol38-main-conference">Advances in Neural Information Processing Systems 38 Main Conference</a>'
              '<ul class="paper-list"><li data-track="creative_ai_track"><a href="hash/art-Abstract-Creative_AI_Track.html">Art</a><i>Ada Researcher</i></li></ul>',
        main: '<ul class="paper-list"><li data-track="conference"><a href="/paper_files/paper/2025/hash/test-Abstract-Conference.html">Reliable agents</a><span class="paper-authors">Ada Researcher</span></li></ul>',
    }
    with ConferenceClient() as directory:
        directory.client.close()
        directory.client = httpx.Client(transport=httpx.MockTransport(
            lambda r: httpx.Response(200, text=pages[str(r.url)])))
        cfg = DiscoveryConfig(mode='conference', conferences=['neurips'],
            conference_year_from=2025, conference_year_to=2025)
        arxiv = SimpleNamespace(find_by_title=Mock(return_value=[paper()]))
        papers, states = directory.discover(cfg, arxiv, tmp_path, [])
        assert len(papers) == 1
        assert states['neurips:2025']['source_url'] == main
        assert states['neurips:2025']['directory_count'] == 1
        assert directory.discover(cfg, arxiv, tmp_path, [])[1]['neurips:2025']['cached']
        arxiv.find_by_title.assert_called_once_with('Reliable agents')


@pytest.mark.parametrize('label', ['Proceedings of ICML 2025', 'ICML 2025 Proceedings'])
def test_icml_index_accepts_main_proceedings_names_only(label, tmp_path):
    import httpx
    from paperloom.discovery.conference_discovery import ConferenceClient
    def handler(request):
        if request.url.path == '/':
            return httpx.Response(200, text=f'<ul><li><a href="v267">Volume 267</a> {label}</li>'
                '<li><a href="v292">Volume 292</a> TerraBytes at ICML 2025</li></ul>')
        assert request.url.path.rstrip('/') == '/v267'
        return httpx.Response(200, text='<div class="paper"><p class="title">Reliable agents</p>'
            '<p class="authors">Ada Researcher</p><p class="links"><a href="https://proceedings.mlr.press/v267/test.html">abs</a></p></div>')
    with ConferenceClient() as directory:
        directory.client.close()
        directory.client = httpx.Client(transport=httpx.MockTransport(handler))
        cfg = DiscoveryConfig(mode='conference', conferences=['icml'],
            conference_year_from=2025, conference_year_to=2025)
        arxiv = SimpleNamespace(find_by_title=Mock(return_value=[paper()]))
        result = DiscoveryService(cfg, arxiv, None, tmp_path, conferences=directory).discover()
    assert [p.title for p in result.papers] == ['Reliable agents']
    assert result.papers[0].conference_publications[0]['conference'] == 'icml'
    assert result.papers[0].conference_publications[0]['year'] == 2025
    assert result.sources['icml:2025']['status'] == 'ok'
    assert result.sources['icml:2025']['directory_count'] == 1
    arxiv.find_by_title.assert_called_once_with('Reliable agents')


def test_acl_untyped_historical_volume_reports_the_actual_limitation(tmp_path):
    import httpx
    from paperloom.discovery.conference_discovery import ConferenceClient
    fixture = '<collection><volume id="1"><meta><year>2011</year><venue>acl</venue>'
    fixture += '<booktitle>Proceedings of the 49th Annual Meeting of the Association for Computational Linguistics</booktitle>'
    fixture += '</meta><paper id="1"><title>Reliable agents</title></paper></volume></collection>'
    with ConferenceClient() as directory:
        directory.client.close()
        directory.client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=fixture)))
        cfg = DiscoveryConfig(mode='conference', conferences=['acl'],
            conference_year_from=2011, conference_year_to=2011)
        arxiv = SimpleNamespace(find_by_title=Mock())
        papers, states = directory.discover(cfg, arxiv, tmp_path, [])
    assert not papers
    assert states['acl:2011']['status'] == 'failed'
    assert '无法可靠区分' in states['acl:2011']['error']
    arxiv.find_by_title.assert_not_called()


@pytest.mark.parametrize('year,vid,expected_url', [
    (2019, '1', 'https://aclanthology.org/P19-1001/'),
    (2020, 'main', 'https://aclanthology.org/2020.acl-main.1/'),
])
def test_acl_2019_2020_unified_main_volume_is_admitted_as_main_paper(year, vid, expected_url, tmp_path):
    import httpx
    from paperloom.discovery.conference_discovery import ConferenceClient
    fixture = (
        f'<collection><volume id="{vid}"><meta><year>{year}</year><venue>acl</venue>'
        '<booktitle>Proceedings of the Annual Meeting of the Association for Computational Linguistics</booktitle>'
        '</meta><paper id="1"><title>Reliable agents</title><author><first>Ada</first><last>Researcher</last></author></paper></volume>'
        f'<volume id="demos"><meta><year>{year}</year><venue>acl</venue>'
        '<booktitle>Proceedings of the ACL System Demonstrations</booktitle>'
        '</meta><paper id="1"><title>Demo agents</title><author><first>Ada</first><last>Researcher</last></author></paper></volume></collection>'
    )
    with ConferenceClient() as directory:
        directory.client.close()
        directory.client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=fixture)))
        cfg = DiscoveryConfig(mode='conference', conferences=['acl'],
            conference_year_from=year, conference_year_to=year)
        arxiv = SimpleNamespace(find_by_title=Mock(return_value=[paper()]))
        result = DiscoveryService(cfg, arxiv, None, tmp_path, conferences=directory).discover()
    assert [p.title for p in result.papers] == ['Reliable agents']
    pub = result.papers[0].conference_publications[0]
    assert pub['paper_type'] == 'main'
    assert pub['evidence_url'] == expected_url
    assert result.sources[f'acl:{year}']['directory_count'] == 1


@pytest.mark.parametrize('status_code,current,status', [(404, True, 'unpublished'),
    (404, False, 'failed'), (403, True, 'failed')])
def test_missing_directory_is_not_a_successful_empty_result(tmp_path, status_code, current, status):
    import httpx
    from paperloom.discovery.conference_discovery import ConferenceClient
    year = datetime.now(timezone.utc).year - (0 if current else 1)
    with ConferenceClient() as directory:
        directory.client.close()
        directory.client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(status_code)))
        cfg = DiscoveryConfig(mode='conference', conferences=['neurips'],
            conference_year_from=year, conference_year_to=year)
        papers, states = directory.discover(cfg, SimpleNamespace(), tmp_path, [])
    assert not papers
    state = states[f'neurips:{year}']
    assert state['status'] == status
    if status_code == 404:
        assert '官方目录地址' in state['error']


@pytest.mark.parametrize('year', [1987, 2021, 2022, 2024])
def test_neurips_preserves_single_volume_formats_and_excludes_other_tracks(year, tmp_path):
    import httpx
    from paperloom.discovery.conference_discovery import ConferenceClient
    suffix = '-Conference' if year >= 2022 else ''
    track_attr = ' data-track="none"' if year < 2022 else ''
    fixture = f'<ul class="paper-list"><li{track_attr}><a href="/paper_files/paper/{year}/hash/a-Abstract{suffix}.html">Reliable agents</a><i>Ada Researcher</i></li>'
    fixture += '<li data-track="datasets_and_benchmarks"><a href="b-Abstract-Datasets_and_Benchmarks.html">Dataset</a><i>Ada Researcher</i></li></ul>'
    with ConferenceClient() as directory:
        directory.client.close()
        directory.client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=fixture)))
        cfg = DiscoveryConfig(mode='conference', conferences=['neurips'],
            conference_year_from=year, conference_year_to=year)
        arxiv = SimpleNamespace(find_by_title=Mock(return_value=[paper()]))
        result = DiscoveryService(cfg, arxiv, None, tmp_path, conferences=directory).discover()
    assert [p.title for p in result.papers] == ['Reliable agents']
    assert result.papers[0].conference_publications[0]['conference'] == 'neurips'
    assert result.papers[0].conference_publications[0]['year'] == year
    assert result.sources[f'neurips:{year}']['status'] == 'ok'
    assert result.sources[f'neurips:{year}']['directory_count'] == 1
    arxiv.find_by_title.assert_called_once_with('Reliable agents')


def test_conference_mode_keeps_old_arxiv_upload_and_roundtrips_evidence(tmp_path):
    p = paper()
    p.conference_publications = [{'conference': 'icml', 'year': 2022,
        'paper_type': 'long', 'evidence_url': 'https://proceedings.mlr.press/v162/example.html',
        'association_evidence': 'title and authors'}]
    config = DiscoveryConfig(mode='conference', conferences=['ICML'],
                             conference_year_from=2022, conference_year_to=2022)
    directory = SimpleNamespace(discover=Mock(return_value=([p], {'icml:2022': {'status': 'ok', 'count': 1}})))
    arxiv = SimpleNamespace(search=Mock(side_effect=AssertionError('must not search recent papers')))
    result = DiscoveryService(config, arxiv, None, tmp_path, conferences=directory).discover()
    assert [item.arxiv_id for item in result.papers] == ['2101.00001']
    assert result.papers[0].discovery_sources == ['conference']
    saved = Paper.from_dict(result.papers[0].to_dict())
    assert saved.conference_publications[0]['year'] == 2022
    assert result.sources['icml:2022']['status'] == 'ok'


def test_mixed_merges_same_paper_and_preserves_partial_failure(tmp_path):
    p = paper(published=datetime.now(timezone.utc))
    historic = paper()
    historic.conference_publications = [{'conference': 'icml', 'year': 2022,
        'paper_type': 'long', 'evidence_url': 'https://proceedings.mlr.press/v162/a.html',
        'association_evidence': 'title and authors'}]
    directory = SimpleNamespace(discover=Mock(return_value=([historic], {
        'icml:2022': {'status': 'ok', 'count': 1}, 'iclr:2022': {'status': 'failed', 'error': 'offline'}})))
    arxiv = SimpleNamespace(search=Mock(return_value=[p]), get_many=Mock(return_value=[]))
    cfg = DiscoveryConfig(mode='mixed', conferences=['ICML', 'ICLR'],
        conference_year_from=2022, conference_year_to=2022, alphaxiv_fallback_enabled=False)
    result = DiscoveryService(cfg, arxiv, None, tmp_path, conferences=directory).discover()
    assert len(result.papers) == 1
    assert result.papers[0].published == p.published
    assert result.papers[0].discovery_sources == ['arxiv', 'conference']
    assert result.papers[0].conference_publications[0]['year'] == 2022
    assert result.sources['iclr:2022']['status'] == 'failed'


def test_official_directory_matches_title_and_authors_and_reuses_cache(tmp_path):
    import httpx
    from paperloom.discovery.conference_discovery import ConferenceClient
    fixture = '<collection id="2024.acl"><volume id="long"><meta><year>2024</year><venue>acl</venue><booktitle>Long Papers</booktitle></meta><paper id="1"><title>Reliable agents</title><author><first>Ada</first><last>Researcher</last></author></paper></volume><volume id="short"><meta><year>2024</year><venue>acl</venue></meta><paper id="1"><title>Short agents</title></paper></volume></collection>'
    directory = ConferenceClient()
    directory.client.close()
    directory.client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=fixture)))
    arxiv = SimpleNamespace(find_by_title=Mock(return_value=[paper()]), search=Mock())
    cfg = DiscoveryConfig(mode='conference', conferences=['ACL'],
        conference_year_from=2024, conference_year_to=2024)
    with directory:
        service = DiscoveryService(cfg, arxiv, None, tmp_path, conferences=directory)
        result = service.discover()
        assert [p.arxiv_id for p in result.papers] == ['2101.00001']
        assert result.sources['acl:2024']['directory_count'] == 1
        assert result.papers[0].conference_publications[0]['evidence_url'] == 'https://aclanthology.org/2024.acl-long.1/'
        second = service.discover()
        assert second.sources['acl:2024']['cached']
        assert second.papers[0].arxiv_id == '2101.00001'
        assert arxiv.find_by_title.call_count == 1


def test_web_can_save_conference_scope_and_reject_invalid_years(tmp_path):
    import re
    from fastapi.testclient import TestClient
    from paperloom.web import create_app
    from paperloom.profiles.profiles import ProfileManager
    from paperloom.config import load_config
    cfg = tmp_path / 'config.yaml'
    cfg.write_text('output_dir: run\n', encoding='utf-8')
    app = create_app(cfg)
    manager = ProfileManager(tmp_path)
    with TestClient(app) as client:
        active = manager.active_id()
        page = client.get(f'/profiles/{active}/edit')
        revision = re.search(r'name="profile_revision" value="([^"]+)"', page.text)[1]
        form = dict(profile_id=active, profile_revision=revision, name='Agents', description='Reliable agents',
            keywords='agents', negative_keywords='', categories='cs.AI', lookback_days=2,
            max_candidates=100, recommendation_count=5, mode='conference', conferences=['ACL', 'NIPS'],
            conference_year_from=2022, conference_year_to=2024)
        response = client.post(f'/profiles/{active}/edit', data=form, follow_redirects=False)
        assert response.status_code == 303
        loaded = load_config(cfg).discovery
        assert loaded.mode == 'conference'
        assert loaded.conferences == ['acl', 'neurips']
        assert loaded.conference_year_from == 2022
        assert '会议论文' in client.get(f'/profiles/{active}/edit').text
        assert client.get('/conferences').status_code == 200
        assert client.post('/api/jobs/conferences', data={**form, 'conference_year_from': 2025}).status_code == 400


def test_openreview_uses_api2_for_migrated_year_and_only_accepted_main_papers(tmp_path):
    import httpx
    from paperloom.discovery.conference_discovery import ConferenceClient
    def handler(request):
        assert request.url.host == 'api2.openreview.net'
        assert request.url.params['content.venueid'] == 'ICLR.cc/2023/Conference'
        return httpx.Response(200, json={'count': 3, 'notes': [
            {'id': 'accepted', 'content': {k: {'value': v} for k, v in {
                'venueid': 'ICLR.cc/2023/Conference', 'venue': 'ICLR 2023 notable-top-5%',
                'title': 'Reliable agents', 'authors': ['Ada Researcher'], 'abstract': 'Agents'}.items()}},
            {'id': 'rejected', 'content': {'venueid': {'value': 'ICLR.cc/2023/Conference/Rejected_Submission'},
                'venue': {'value': 'ICLR 2023 poster'}, 'title': {'value': 'Rejected'}}},
            {'id': 'workshop', 'content': {'venueid': {'value': 'ICLR.cc/2023/Workshop'},
                'venue': {'value': 'ICLR 2023 poster'}, 'title': {'value': 'Workshop'}}}]})
    directory = ConferenceClient()
    directory.client.close()
    directory.client = httpx.Client(transport=httpx.MockTransport(handler))
    cfg = DiscoveryConfig(mode='conference', conferences=['ICLR'], conference_year_from=2023, conference_year_to=2023)
    arxiv = SimpleNamespace(find_by_title=Mock(return_value=[paper()]))
    with directory:
        result = DiscoveryService(cfg, arxiv, None, tmp_path, conferences=directory).discover()
    assert len(result.papers) == 1
    assert result.papers[0].conference_publications[0]['evidence_url'] == 'https://openreview.net/forum?id=accepted'
    assert result.sources['iclr:2023']['directory_count'] == 1


@pytest.mark.parametrize('year,reply_inv,reply_field,reply_val', [
    (2018, 'ICLR.cc/2018/Conference/-/Acceptance_Decision', 'decision', 'Accept (Poster)'),
    (2019, 'ICLR.cc/2019/Conference/-/Paper1/Meta_Review', 'recommendation', 'Accept (Oral)'),
    (2022, 'ICLR.cc/2022/Conference/-/Paper1/Decision', 'decision', 'Accept (Spotlight)'),
])
def test_openreview_api1_fallback_omits_count_param_and_handles_historical_decisions(
        year, reply_inv, reply_field, reply_val, tmp_path):
    import httpx
    from paperloom.discovery.conference_discovery import ConferenceClient

    def handler(request):
        if request.url.host == 'api2.openreview.net':
            return httpx.Response(200, json={'count': 0, 'notes': []})
        assert request.url.host == 'api.openreview.net'
        assert 'count' not in request.url.params
        notes = [
            {
                'id': 'acc1',
                'content': {'title': 'Reliable agents', 'authors': ['Anonymous']},
                'details': {
                    'original': {'content': {'title': 'Reliable agents', 'authors': ['Ada Researcher'], 'abstract': 'Agents'}},
                    'directReplies': [{'invitation': reply_inv, 'content': {reply_field: reply_val}}],
                },
            },
            {
                'id': 'rej1',
                'content': {'title': 'Rejected', 'authors': ['Ada Researcher']},
                'details': {
                    'directReplies': [
                        {'invitation': f'ICLR.cc/{year}/Conference/-/Paper2/Meta_Review', 'content': {'recommendation': 'Accept (Poster)'}},
                        {'invitation': f'ICLR.cc/{year}/Conference/-/Paper2/Decision', 'content': {'decision': 'Reject'}},
                    ],
                },
            },
        ]
        return httpx.Response(200, json={'count': len(notes), 'notes': notes})

    directory = ConferenceClient()
    directory.client.close()
    directory.client = httpx.Client(transport=httpx.MockTransport(handler))
    cfg = DiscoveryConfig(mode='conference', conferences=['ICLR'], conference_year_from=year, conference_year_to=year)
    arxiv = SimpleNamespace(find_by_title=Mock(return_value=[paper()]))
    with directory:
        result = DiscoveryService(cfg, arxiv, None, tmp_path, conferences=directory).discover()
    assert [p.title for p in result.papers] == ['Reliable agents']
    assert result.sources[f'iclr:{year}']['directory_count'] == 1


def test_openreview_account_login_is_used_only_for_official_api(tmp_path, monkeypatch):
    import httpx
    from paperloom.discovery.conference_discovery import ConferenceClient
    monkeypatch.setenv('OPENREVIEW_USERNAME', 'reader@example.org')
    monkeypatch.setenv('OPENREVIEW_PASSWORD', 'test-only-password')
    def handler(request):
        if request.url.path == '/login':
            import json
            assert request.url.host == 'api2.openreview.net'
            assert json.loads(request.content)['id'] == 'reader@example.org'
            return httpx.Response(200, json={'token': 'test-token'})
        assert request.headers['Authorization'] == 'Bearer test-token'
        assert request.url.params['count'] == 'true'
        return httpx.Response(200, json={'count': 1, 'notes': [{'id': 'accepted', 'content': {
            'venueid': {'value': 'ICLR.cc/2024/Conference'}, 'venue': {'value': 'ICLR 2024 poster'},
            'title': {'value': 'Reliable agents'}, 'authors': {'value': ['Ada Researcher']}}}]})
    directory = ConferenceClient()
    directory.client.close()
    directory.client = httpx.Client(transport=httpx.MockTransport(handler))
    cfg = DiscoveryConfig(mode='conference', conferences=['ICLR'], conference_year_from=2024, conference_year_to=2024)
    with directory:
        result = DiscoveryService(cfg, SimpleNamespace(find_by_title=Mock(return_value=[paper()])), None,
                                  tmp_path, conferences=directory).discover()
    assert len(result.papers) == 1
    serialized = str(result.to_dict()) + str(result.papers[0].to_dict())
    assert 'test-token' not in serialized and 'test-only-password' not in serialized


def test_ambiguous_authors_and_budget_are_reported_without_false_matches(tmp_path):
    import httpx
    from paperloom.discovery.conference_discovery import ConferenceClient
    fixture = '<collection><volume id="long"><meta><year>2024</year><venue>acl</venue></meta>' + ''.join(
        f'<paper id="{i}"><title>{title}</title><author><first>Ada</first><last>Researcher</last></author></paper>'
        for i, title in enumerate(['Reliable agents', 'Different authors', 'Beyond budget'], 1)) + '</volume></collection>'
    other = paper('2101.00002')
    wrong = paper(); wrong.title = 'Different authors'; wrong.authors = [Author('Bob Researcher')]
    arxiv = SimpleNamespace(find_by_title=Mock(side_effect=[[paper(), other], [wrong]]))
    cfg = DiscoveryConfig(mode='conference', conferences=['ACL'], conference_year_from=2024,
                          conference_year_to=2024, max_candidates=2)
    with ConferenceClient() as directory:
        directory.client.close()
        directory.client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=fixture)))
        result = DiscoveryService(cfg, arxiv, None, tmp_path, conferences=directory).discover()
    assert result.papers == []
    status = result.sources['acl:2024']
    assert (status['uncertain'], status['unmatched'], status['not_examined']) == (1, 1, 1)
    assert status['status'] == 'truncated'


def test_manual_browse_is_readonly_until_explicit_collection(tmp_path, monkeypatch):
    import time
    from fastapi.testclient import TestClient
    from paperloom.web import create_app
    from paperloom.profiles.profiles import ProfileManager
    from paperloom.papers.library import PaperLibraryStore
    from paperloom.runtime.research_clients import ResearchClients
    p = paper()
    p.conference_publications = [{'conference': 'acl', 'year': 2024, 'paper_type': 'long',
        'evidence_url': 'https://aclanthology.org/2024.acl-long.1/', 'association_evidence': 'title and authors'}]
    monkeypatch.setattr(ResearchClients, 'conferences', property(lambda self: SimpleNamespace(
        discover=lambda *a, **kw: ([p], {'acl:2024': {'status': 'ok', 'count': 1}}))))
    monkeypatch.setattr(ResearchClients, 'arxiv', property(lambda self: SimpleNamespace()))
    monkeypatch.setattr(ResearchClients, 'alphaxiv', property(lambda self: SimpleNamespace()))
    cfg = tmp_path / 'config.yaml'
    cfg.write_text('output_dir: run\n', encoding='utf-8')
    app = create_app(cfg)
    manager = ProfileManager(tmp_path)
    active = manager.active_id()
    before = cfg.read_bytes()
    library = PaperLibraryStore(tmp_path / 'run', active)
    state = library.state.snapshot()
    with TestClient(app) as client:
        response = client.post('/api/jobs/conferences', data={'profile_id': active, 'mode': 'conference',
            'conferences': 'ACL', 'conference_year_from': 2024, 'conference_year_to': 2024,
            'topic_mode': 'browse', 'max_candidates': 2})
        assert response.status_code == 202
        for _ in range(100):
            job = client.get('/api/jobs/' + response.json()['id']).json()
            if job['status'] in {'succeeded', 'failed', 'completed', 'cancelled'}:
                break
            time.sleep(.02)
        assert job['status'] == 'succeeded', job
        page = client.get('/conferences')
        assert 'Reliable agents' in page.text
        from bs4 import BeautifulSoup
        search_form = BeautifulSoup(page.text, 'html.parser').select_one('.conference-search-form')
        assert search_form.select_one('[name="conference_year_from"]')['value'] == '2024'
        assert search_form.select_one('[name="conference_year_to"]')['value'] == '2024'
        assert search_form.select_one('[name="topic_mode"] option[selected]')['value'] == 'browse'
        assert search_form.select_one('[name="max_candidates"]')['value'] == '2'
        assert cfg.read_bytes() == before and library.state.snapshot() == state
        import re
        search_id = re.search(r'name="search_id" value="([^"]+)"', page.text)[1]
        save = client.post('/conferences/save', data={'profile_id': active,
            'search_id': search_id, 'arxiv_id': p.arxiv_id}, follow_redirects=False)
        assert save.status_code == 303
        assert library.all()[p.arxiv_id]['paper']['conference_publications'][0]['year'] == 2024
        manager.save({'id': 'beta', 'name': 'Beta'}); manager.activate('beta')
        assert client.get('/conferences?search_id=' + search_id).status_code == 404
        assert client.post('/conferences/save', data={'profile_id': active,
            'search_id': search_id, 'arxiv_id': p.arxiv_id}).status_code == 409


def test_cached_candidates_do_not_prevent_progress_to_later_papers(tmp_path):
    import httpx
    from paperloom.discovery.conference_discovery import ConferenceClient
    fixture = '<collection><volume id="long"><meta><year>2024</year><venue>acl</venue></meta>' + ''.join(
        f'<paper id="{i}"><title>{title}</title><author><first>Ada</first><last>Researcher</last></author></paper>'
        for i, title in enumerate(['Reliable agents', 'Later agents'], 1)) + '</volume></collection>'
    later = paper('2101.00002'); later.title = 'Later agents'
    arxiv = SimpleNamespace(find_by_title=Mock(side_effect=[[paper()], [later]]))
    cfg = DiscoveryConfig(mode='conference', conferences=['ACL'], conference_year_from=2024,
                          conference_year_to=2024, max_candidates=1)
    with ConferenceClient() as directory:
        directory.client.close()
        directory.client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=fixture)))
        service = DiscoveryService(cfg, arxiv, None, tmp_path, conferences=directory)
        first = service.discover()
        assert len(first.papers) == 1
        second = service.discover()
        assert {p.arxiv_id for p in second.papers} == {'2101.00001', '2101.00002'}
        assert second.sources['acl:2024']['not_examined'] == 0
        third = service.discover(excluded_ids={'2101.00001'})
        assert [p.arxiv_id for p in third.papers] == ['2101.00002']
    assert arxiv.find_by_title.call_count == 2


def test_historical_cvpr_reads_each_day_and_preserves_old_evidence_paths(tmp_path):
    import httpx
    from paperloom.discovery.conference_discovery import ConferenceClient
    def handler(request):
        if request.url.params.get('day') in ('all', None):
            return httpx.Response(200, text='<a href="CVPR2018.py?day=2018-06-19">Day 1</a><a href="CVPR2018.py?day=2018-06-20">Day 2</a>')
        title = 'Reliable agents' if request.url.params['day'].endswith('19') else 'Later agents'
        return httpx.Response(200, text=f'<dl><dt class="ptitle"><a href="content_cvpr_2018/html/{title.replace(" ", "_")}.html">{title}</a></dt><dd><form class="authsearch"><input name="query" value="Ada Researcher"></form></dd></dl>')
    later = paper('2101.00002'); later.title = 'Later agents'
    cfg = DiscoveryConfig(mode='conference', conferences=['CVPR'], conference_year_from=2018, conference_year_to=2018)
    with ConferenceClient() as directory:
        directory.client.close()
        directory.client = httpx.Client(transport=httpx.MockTransport(handler))
        result = DiscoveryService(cfg, SimpleNamespace(find_by_title=Mock(side_effect=[[paper()], [later]])),
                                  None, tmp_path, conferences=directory).discover()
    assert len(result.papers) == 2
    assert result.sources['cvpr:2018']['directory_count'] == 2
    assert result.papers[0].conference_publications[0]['evidence_url'].startswith('https://openaccess.thecvf.com/content_cvpr_2018/')


def test_pipeline_conference_recommendations_respect_history_and_feedback(tmp_path):
    from paperloom.config import AppConfig
    from paperloom.discovery.pipeline import DailyPipeline
    from paperloom.papers.feedback import FeedbackStore
    from paperloom.runtime.research_clients import ResearchClients
    from paperloom.utils import write_json
    values = [paper(f'2101.0000{i}') for i in range(1, 4)]
    for p in values:
        p.conference_publications = [{'conference': 'acl', 'year': 2024, 'paper_type': 'long',
            'evidence_url': 'https://aclanthology.org/2024.acl-long.1/', 'association_evidence': 'title and authors'}]
    cfg = AppConfig(output_dir=str(tmp_path), profile_id='a')
    cfg.discovery = DiscoveryConfig(mode='conference', conferences=['ACL'], conference_year_from=2024,
        conference_year_to=2024, min_score=-100, minimum_concept_groups=0)
    cfg.ranking.llm_rerank = False
    write_json(tmp_path / 'state-a.json', {'processed': [values[0].arxiv_id]})
    FeedbackStore(tmp_path, 'a').set(values[1].to_dict(), 'not_relevant')
    clients = ResearchClients(cfg, arxiv=SimpleNamespace(search=Mock(side_effect=AssertionError('recent search'))),
        alphaxiv=SimpleNamespace(), llm=SimpleNamespace(enabled=False), conferences=SimpleNamespace(
            discover=lambda *a, **kw: (values, {'acl:2024': {'status': 'ok', 'count': 3}})))
    pipeline = DailyPipeline(cfg, tmp_path, clients=clients)
    run = tmp_path / '2026-10-01'; run.mkdir()
    selected, _, _ = pipeline._select_candidates(pipeline._rank_candidates(run, False), False)
    assert [p.arxiv_id for p in selected] == [values[2].arxiv_id]
    assert selected[0].conference_publications[0]['year'] == 2024


@pytest.mark.parametrize("translation,expected_title,matches", [
    ('{"terms":["robot navigation"]}', "Robot navigation", 1),
    ('{"terms":[]}', "Cloud pricing", 0),
])
def test_chinese_custom_topic_applies_before_association_budget(tmp_path, translation, expected_title, matches):
    from paperloom.discovery.conference_discovery import ConferenceClient, ConferenceRecord, conference_topic_terms

    llm = SimpleNamespace(enabled=True, chat=Mock(return_value=translation))
    topic = "机器人导航"
    config = DiscoveryConfig(mode="conference", conferences=["icml"], conference_year_from=2024,
                             conference_year_to=2024, interest_description=topic, max_candidates=1,
                             positive_keywords=conference_topic_terms(topic, llm))
    records = [ConferenceRecord("icml", 2024, title, ["Ada Researcher"], "https://example.org")
               for title in ["Cloud pricing", "Robot navigation"]]
    arxiv = SimpleNamespace(find_by_title=Mock(return_value=[]))
    with ConferenceClient() as directory:
        directory._directory = Mock(return_value=(records, "https://example.org"))
        _, states = directory.discover(config, arxiv, tmp_path, set())
    arxiv.find_by_title.assert_called_once_with(expected_title)
    assert states["icml:2024"]["topic_matches"] == matches
    assert config.interest_description == topic


def test_single_slot_checks_matching_volume_before_unrelated_volume(tmp_path):
    from paperloom.discovery.conference_discovery import ConferenceClient, ConferenceRecord
    config = DiscoveryConfig(mode="conference", conferences=["icml", "acl"], conference_year_from=2024,
                             conference_year_to=2024, max_candidates=1, positive_keywords=["robot navigation"])
    arxiv = SimpleNamespace(find_by_title=Mock(return_value=[]))
    with ConferenceClient() as directory:
        directory._directory = lambda venue, year: ([ConferenceRecord(venue, year,
            "Robot navigation" if venue == "acl" else "Cloud pricing", [], "https://example.org")], "https://example.org")
        directory.discover(config, arxiv, tmp_path, set())
    arxiv.find_by_title.assert_called_once_with("Robot navigation")


def test_directory_scorer_uses_word_boundaries_specificity_and_negative_keywords(tmp_path):
    from paperloom.discovery.conference_discovery import ConferenceClient, ConferenceRecord

    config = DiscoveryConfig(
        mode="conference",
        conferences=["iclr"],
        conference_year_from=2025,
        conference_year_to=2025,
        max_candidates=1,
        positive_keywords=["AI", "agent", "autonomous research agent"],
        negative_keywords=["survey"],
    )
    records = [
        ConferenceRecord("iclr", 2025, "Training domain adaptation models", ["A"], "https://example.org/1",
                         "Certain gains in explainable training."),
        ConferenceRecord("iclr", 2025, "Survey of AI agent systems", ["B"], "https://example.org/2",
                         "An AI agent survey."),
        ConferenceRecord("iclr", 2025, "Autonomous research agent for closed-loop experiments", ["C"], "https://example.org/3",
                         "An autonomous research agent."),
    ]
    arxiv = SimpleNamespace(find_by_title=Mock(return_value=[]))
    with ConferenceClient() as directory:
        directory._directory = lambda venue, year: (records, "https://example.org")
        _, states = directory.discover(config, arxiv, tmp_path, set())
    arxiv.find_by_title.assert_called_once_with("Autonomous research agent for closed-loop experiments")
    # "Training domain..." contains "ai" only as substring, never as a whole word;
    # "Survey..." is penalized by negative keyword "survey".
    assert states["iclr:2025"]["topic_matches"] == 1


def test_budget_truncation_is_not_reported_as_job_warning_or_incomplete_source(tmp_path, monkeypatch):
    import time
    from fastapi.testclient import TestClient
    from paperloom.profiles.profiles import ProfileManager
    from paperloom.runtime.research_clients import ResearchClients
    from paperloom.web import create_app

    p = paper()
    p.conference_publications = [{'conference': 'icml', 'year': 2026, 'paper_type': 'long',
        'evidence_url': 'https://proceedings.mlr.press/v306/a.html', 'association_evidence': 'title and authors'}]
    monkeypatch.setattr(ResearchClients, 'conferences', property(lambda self: SimpleNamespace(
        discover=lambda *a, **kw: ([p], {
            'icml:2026': {'status': 'truncated', 'directory_count': 500, 'matched': 1, 'unmatched': 0,
                          'uncertain': 0, 'association_failed': 0, 'not_examined': 499, 'count': 1},
        }))))
    monkeypatch.setattr(ResearchClients, 'arxiv', property(lambda self: SimpleNamespace()))
    monkeypatch.setattr(ResearchClients, 'alphaxiv', property(lambda self: SimpleNamespace()))
    cfg = tmp_path / 'config.yaml'
    cfg.write_text('output_dir: run\n', encoding='utf-8')
    app = create_app(cfg)
    active = ProfileManager(tmp_path).active_id()
    with TestClient(app) as client:
        response = client.post('/api/jobs/conferences', data={'profile_id': active, 'mode': 'conference',
            'conferences': 'ICML', 'conference_year_from': 2026, 'conference_year_to': 2026,
            'topic_mode': 'browse', 'max_candidates': 1})
        assert response.status_code == 202
        for _ in range(100):
            job = client.get('/api/jobs/' + response.json()['id']).json()
            if job['status'] in {'succeeded', 'succeeded_with_warnings', 'failed', 'cancelled'}:
                break
            time.sleep(.02)
        assert job['status'] == 'succeeded'
        assert job['warnings'] == []
        page = client.get('/conferences')
        assert '已按本次关联预算完成检索' in page.text
        assert '个来源已检索' in page.text
        assert '按预算完成' in page.text
