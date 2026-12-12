from copy import deepcopy
from types import SimpleNamespace

import pytest

from paperloom.config import AppConfig
from paperloom.profiles.profile_plan import new_draft
from paperloom.profiles.profile_preview import preview_profile
from paperloom.runtime.research_clients import ResearchClients


def test_preview_has_independent_visible_date_range(monkeypatch):
    cfg = AppConfig()
    draft = new_draft(cfg, 'svg', 'SVG', ['SVG'], [], [], 'SVG research', {})
    draft['discovery']['lookback_days'] = 2
    before = deepcopy(draft)
    calls = []
    def search(categories, days, limit, **kwargs):
        calls.append(days)
        return []
    monkeypatch.setattr(ResearchClients, 'arxiv', property(lambda _: SimpleNamespace(search=search)))
    monkeypatch.setattr(ResearchClients, 'alphaxiv', property(lambda _: SimpleNamespace(enabled=False)))
    monkeypatch.setattr(ResearchClients, 'llm', property(lambda _: SimpleNamespace(enabled=False)))
    result = preview_profile(draft, cfg)
    assert calls == [90]
    assert result['scope']['lookback_days'] == 90
    assert result['scope']['daily_lookback_days'] == 2
    assert result['scope']['date_from'] < result['scope']['date_to']
    assert draft == before
    calls.clear()
    result = preview_profile(draft, cfg, lookback_days=2)
    assert calls == [2]
    assert result['scope']['lookback_days'] == 2


@pytest.mark.parametrize('days', [0, 366, True, '90'])
def test_preview_rejects_invalid_range(days):
    with pytest.raises(ValueError):
        preview_profile({}, AppConfig(), lookback_days=days)


def test_conference_preview_spends_budget_only_on_uncached_records(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from paperloom.discovery.conference_discovery import ConferenceClient, ConferenceRecord
    from tests.discovery.test_conference_discovery import paper

    cfg = AppConfig(output_dir=str(tmp_path))
    draft = new_draft(cfg, 'agents', 'Agents', ['agents'], [], [], 'Agents', {})
    draft['discovery'].update(mode='conference', conferences=['ACL'], conference_year_from=2024,
                              conference_year_to=2024, max_candidates=50)
    records = [ConferenceRecord('acl', 2024, f'Agents {i}', ['Ada Researcher'], 'https://example.org')
               for i in range(31)]
    directory = Mock(return_value=(records, 'https://example.org'))
    def find(title):
        result = paper('2101.00001')
        result.title = title
        return [result] if title == 'Agents 30' else []
    lookup = Mock(side_effect=find)
    monkeypatch.setattr(ConferenceClient, '_directory', directory)
    monkeypatch.setattr(ResearchClients, 'arxiv', SimpleNamespace(find_by_title=lookup))
    monkeypatch.setattr(ResearchClients, 'alphaxiv', SimpleNamespace(enabled=False))
    monkeypatch.setattr(ResearchClients, 'llm', SimpleNamespace(enabled=False))
    first = preview_profile(draft, cfg)
    assert lookup.call_count == 30 and first['sources']['acl:2024']['not_examined'] == 1
    second = preview_profile(draft, cfg)
    assert lookup.call_count == 31 and directory.call_count == 1
    assert second['counts']['retrieved'] == 1 and second['sources']['acl:2024']['cached']
    assert {p.name for p in tmp_path.iterdir()} == {'.conference-cache'}
