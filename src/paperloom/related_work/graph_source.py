"""Bounded graph and arXiv metadata acquisition with per-source freshness."""
from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from urllib.parse import quote

import httpx

from ..discovery.arxiv_categories import ARXIV_CATEGORIES
from ..discovery.arxiv_client import ArxivClient, parse_feed
from ..papers.paper_data import ARXIV_ID_RE, base_id
from ..sources.semantic_scholar import (
    SEMANTIC_SCHOLAR_BASE as BASE,
    RequestBudgetExceeded,
    SemanticScholarTransport,
)
from .graph_store import normalize_paper
from .graph_model import combine
from ..runtime.jobs.task_runtime import task_warning

FIELDS = 'paperId,title,abstract,year,venue,citationCount,externalIds,url,authors'


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


class GraphSource(SemanticScholarTransport):
    @staticmethod
    def status(status='ok', **values):
        return {'status': status, 'attempted_at': now(), 'fetched_at': '', 'truncated': False, **values}

    def categories(self, nodes, reserve):
        """Hydrate exact arXiv identities without bypassing the graph request budget."""
        ids = {}
        for node in nodes:
            aid = node.get('externalIds', {}).get('ArXiv', '')
            if ARXIV_ID_RE.fullmatch(aid):
                ids.setdefault(base_id(aid), []).append(node['paperId'])
        found = {}
        failures = 0
        truncated = False
        # Reuse the official client's TLS configuration, but own retries and counting here.
        arxiv = ArxivClient(timeout=30, max_retries=0)
        try:
            keys = list(ids)
            for start in range(0, len(keys), 50):
                batch = keys[start:start + 50]
                try:
                    papers = self.request('GET', 'https://export.arxiv.org/api/query',
                        {'id_list': ','.join(batch), 'max_results': len(batch)}, reserve=reserve,
                        arxiv_client=arxiv.client, parse_response=lambda resp: parse_feed(resp.text))
                    for paper in papers:
                        if paper.arxiv_id in batch and paper.categories:
                            for pid in ids[paper.arxiv_id]:
                                found[pid] = paper.categories
                except (httpx.HTTPError, ValueError, ET.ParseError, RequestBudgetExceeded) as exc:
                    failures += 1
                    truncated = isinstance(exc, RequestBudgetExceeded)
                    break
        finally:
            arxiv.client.close()
        status = 'partial' if found and (failures or len(found) < len(nodes)) else 'failed' if failures else 'ok' if len(found) == len(nodes) else 'unknown'
        return found, self.status(status, count=len(found), truncated=truncated,
            fetched_at=now() if found else '', message='按 arXiv 元数据核验类别；未取得类别的论文保留待判断')

    def seed(self, arxiv_id, existing):
        try:
            canonical = base_id(str(arxiv_id))
            value = self.request('GET', BASE + quote('ARXIV:' + canonical, safe=':'), {'fields': FIELDS})
            if not isinstance(value, dict) or not value.get('paperId') or not value.get('title'):
                raise ValueError('来源未返回有效起点')
            return normalize_paper(value), self.status(fetched_at=now(), count=1)
        except (httpx.HTTPError, ValueError, RequestBudgetExceeded) as exc:
            cached = existing.get('seed')
            if not cached:
                raise LookupError('起点论文查询失败，且没有可用缓存') from exc
            task_warning('起点论文', '查询失败，使用上次快照；数据时间未更新')
            previous = existing.get('sources', {}).get('seed', {})
            return cached, self.status('cached', fetched_at=previous.get('fetched_at', ''), message='查询失败，使用缓存')

    def candidates(self, seed, existing):
        seed_id = seed['paperId']
        limits = {'references': self.config.citations.max_references,
                  'citations': self.config.citations.max_citations, 'similar': self.config.citations.max_similar}
        values = {key: [] for key in limits}
        states = {key: self.status(scope='recent' if key == 'similar' else 'paper-relations') for key in limits}
        offsets = {key: 0 for key in limits}
        active = set(limits)
        visited = {key: set() for key in limits}
        def identities():
            combined, mapping = combine({'seed': seed, **values})
            return {n['paperId'] for n in combined if 'seed' not in n['roles']}, mapping

        cross_reserve = math.ceil(self.config.citations.max_nodes / 50)
        hard = [c for c in self.config.discovery.search_plan.get('conditions', [])
                if c.get('kind') in {'required', 'exclude'} and c.get('confirmed')]
        semantic = any(c['text'] not in ARXIV_CATEGORIES for c in hard)
        categorical = any(c['text'] in ARXIV_CATEGORIES for c in hard)
        model_reserve = min(4, math.ceil((self.config.citations.max_candidates + 1) / 20)) if semantic and self.config.ranking.llm_rerank else 0
        condition_reserve = model_reserve + (math.ceil((self.config.citations.max_candidates + 1) / 50) if categorical else 0)
        condition_reserve = min(condition_reserve, max(0, self.limit - 4 - cross_reserve))
        round_number = 0
        # First pages get a fair opportunity, then the global identity cap stops paging.
        while active:
            for key in limits:
                if key not in active:
                    continue
                total_ids, mapping = identities()
                count = len({mapping[p['paperId']] for p in values[key]})
                remaining = limits[key] - count
                if remaining <= 0 or round_number > 0 and len(total_ids) >= self.config.citations.max_candidates:
                    states[key]['truncated'] = True
                    active.remove(key)
                    continue
                first = offsets[key] == 0
                reserve = cross_reserve + condition_reserve + (sum(other in active and offsets[other] == 0 for other in limits if other != key) if first else 0)
                params = {'fields': FIELDS, 'limit': min(50, remaining, self.config.citations.max_candidates)}
                if key == 'similar':
                    params['limit'] = min(500, remaining, self.config.citations.max_candidates)
                    params['from'] = 'recent'
                    url = f'https://api.semanticscholar.org/recommendations/v1/papers/forpaper/{seed_id}'
                else:
                    params['offset'] = offsets[key]
                    url = BASE + seed_id + '/' + key
                try:
                    payload = self.request('GET', url, params, reserve=reserve)
                    if not isinstance(payload, dict):
                        raise ValueError('无效数据格式')
                    rows = payload.get('recommendedPapers' if key == 'similar' else 'data')
                    if not isinstance(rows, list):
                        raise ValueError('来源缺少论文列表')
                    papers = rows if key == 'similar' else [row.get('citedPaper' if key == 'references' else 'citingPaper')
                                                          for row in rows if isinstance(row, dict)]
                    known = {p['paperId'] for p in values[key]}
                    for paper in papers:
                        if not isinstance(paper, dict) or not paper.get('paperId') or not paper.get('title'):
                            continue
                        pid = paper['paperId']
                        if pid == seed_id or pid in known:
                            continue
                        values[key].append(normalize_paper(paper))
                        known.add(pid)
                    states[key].update(fetched_at=now(), status='ok' if values[key] else 'empty')
                    next_page = payload.get('next')
                    visited[key].add(offsets[key])
                    if key == 'similar':
                        states[key]['truncated'] |= len(rows) >= params['limit']
                        active.remove(key)
                    elif type(next_page) is int and next_page >= 0 and next_page not in visited[key]:
                        offsets[key] = next_page
                    else:
                        states[key]['truncated'] |= next_page is not None
                        active.remove(key)
                except (httpx.HTTPError, ValueError, RequestBudgetExceeded) as exc:
                    active.remove(key)
                    cached = existing.get(key, [])
                    # all-cs recommendations from old snapshots cannot masquerade as recent.
                    if key == 'similar' and existing.get('sources', {}).get(key, {}).get('scope') != 'recent':
                        cached = []
                    if values[key]:
                        states[key].update(status='partial', truncated=True)
                    elif cached:
                        values[key] = [normalize_paper(p) for p in cached if isinstance(p, dict) and p.get('paperId') and p.get('title')][:limits[key]]
                        previous = existing.get('sources', {}).get(key, {})
                        states[key].update(status='cached', fetched_at=previous.get('fetched_at', ''), truncated=previous.get('truncated', True))
                    else:
                        states[key]['status'] = 'failed'
                    states[key]['message'] = '请求额度已用尽' if isinstance(exc, RequestBudgetExceeded) else '来源暂时不可用'
                    states[key]['truncated'] |= isinstance(exc, RequestBudgetExceeded)
                    task_warning(key, states[key]['message'])
                states[key]['count'] = len(values[key])
            round_number += 1
        # Canonical IDs count once, even when the source supplied different paper IDs.
        _, mapping = identities()
        per_source = {}
        for key in limits:
            unique = list(dict.fromkeys(mapping[p['paperId']] for p in values[key]))
            states[key]['truncated'] |= len(unique) > limits[key]
            per_source[key] = unique[:limits[key]]
        selected = set()
        for index in range(max((len(v) for v in per_source.values()), default=0)):
            for key in limits:
                if index < len(per_source[key]) and len(selected) < self.config.citations.max_candidates:
                    selected.add(per_source[key][index])
        for key in limits:
            allowed = selected.intersection(per_source[key])
            states[key]['truncated'] |= len(allowed) < len(per_source[key])
            values[key] = [p for p in values[key] if mapping[p['paperId']] in allowed]
            states[key]['count'] = len(allowed)
        return values, states

    def cross_references(self, nodes, existing):
        ids = sorted(n['paperId'] for n in nodes)
        references, records = {}, {}
        previous = existing.get('reference_records', {})
        for start in range(0, len(ids), 50):
            batch_ids = ids[start:start + 50]
            returned = {}
            try:
                batch = self.request('POST', BASE + 'batch', {'fields': 'paperId,references.paperId,references.title'}, {'ids': batch_ids})
                if not isinstance(batch, list):
                    raise ValueError('无效批量引用数据')
                returned = {item['paperId']: item['references'] for item in batch
                            if isinstance(item, dict) and item.get('paperId') in batch_ids and isinstance(item.get('references'), list)}
            except (httpx.HTTPError, ValueError, RequestBudgetExceeded):
                task_warning('交叉引用', '部分交叉引用无法补全，保留可用记录')
            for pid in batch_ids:
                if pid in returned:
                    references[pid] = [r for r in returned[pid] if isinstance(r, dict) and r.get('paperId')]
                    records[pid] = self.status(fetched_at=now(), truncated=len(references[pid]) >= 9999)
                elif pid in previous and pid in existing.get('reference_lists', {}):
                    references[pid] = existing['reference_lists'][pid]
                    records[pid] = self.status('cached', fetched_at=previous[pid].get('fetched_at', ''), truncated=previous[pid].get('truncated', True))
                else:
                    references[pid] = []
                    records[pid] = self.status('failed')
        all_ok = all(r['status'] == 'ok' for r in records.values())
        fetched = [r['fetched_at'] for r in records.values() if r['fetched_at']]
        any_available = any(r['status'] in {'ok', 'cached'} for r in records.values())
        state = self.status('ok' if all_ok else 'partial' if any_available else 'failed', fetched_at=min(fetched, default=''),
                            truncated=any(r['truncated'] for r in records.values()), count=len(records))
        return references, records, state
