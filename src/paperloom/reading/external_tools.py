"""Public research tools sharing the turn's call budget and evidence registry."""
import hashlib
import re
from urllib.parse import urlsplit, urlunsplit
from xml.etree.ElementTree import ParseError

import httpx

from ..discovery.active_search import ActiveSearch
from ..papers.paper_data import ARXIV_ID_RE, requested_version
from .public_sources import read_document

EXTERNAL_TOOL_LABELS = {
    'search_web': '搜索网页',
    'search_papers': '检索文献',
    'find_in_source': '定位来源片段',
    'open_source': '打开来源',
}


class ExternalTools:
    def __init__(self, clients, root):
        self.search = ActiveSearch(clients.config, clients, root, overview=True)
        self.documents = {}

    def document_url(self, url):
        parts = urlsplit(url)
        if parts.netloc != 'arxiv.org' or parts.scheme != 'https':
            return url
        section, _, aid = parts.path.lstrip('/').partition('/')
        aid = aid.removesuffix('.pdf')
        if section not in {'abs', 'pdf', 'html'} or not ARXIV_ID_RE.fullmatch(aid) or requested_version(aid):
            return url
        # Resolve a bare ID before fetching so the evidence is tied to the bytes of that revision.
        try:
            papers = self.search.lookup_papers('id', aid, {})
        except (httpx.HTTPError, LookupError, OSError, ParseError):
            return url
        if papers and papers[0].version:
            return urlunsplit(parts._replace(path=f'/{section}/{aid}v{papers[0].version}'))
        return url

    def execute(self, name, args):
        query = args.get('query', '')
        try:
            if name == 'search_web':
                return {'results': self.search.web_leads(query), 'note': '候选网页，打开来源后再引用'}, []
            if name == 'search_papers':
                mode = args.get('mode', 'topic')
                papers = self.search.lookup_papers(mode, query, {})
                results = []
                for paper in papers[:10]:
                    aid = paper.arxiv_id + (f'v{paper.version}' if paper.version else '')
                    results.append({'id': aid, 'title': paper.title, 'abstract': paper.abstract[:1600],
                                    'url': f'https://arxiv.org/abs/{aid}', 'pdf': f'https://arxiv.org/pdf/{aid}'})
                return {'results': results, 'note': '打开论文记录或 PDF 获取可引用的依据'}, []
            url = args['url']
            doc = self.documents.get(url)
            if doc is None:
                doc = read_document(self.document_url(url))
                self.documents[url] = self.documents[doc.url] = doc
            offset = args.get('offset', 0)
            if name == 'find_in_source':
                match = re.search(re.escape(query), doc.text[offset:], re.IGNORECASE)
                if not match:
                    return {'found': False, 'title': doc.title, 'truncated': doc.truncated}, []
                offset += match.start()
                start = max(0, offset - 230)
                if doc.page_starts:
                    start = max(start, max(p for p in doc.page_starts if p <= offset))
            else:
                start = offset
            passages, evidence = [], []
            for _ in range(4):
                quote, target, location, start = doc.passage(start)
                if quote.strip():
                    cid = hashlib.sha256(f'{doc.accessed_at}|{target}|{start}|{quote}'.encode()).hexdigest()[:16]
                    evidence.append({'kind': 'external', 'id': cid, 'url': target, 'title': doc.title,
                                     'quote': quote, 'location': location, 'accessed_at': doc.accessed_at})
                    passages.append({'citation_id': cid, 'text': quote, 'location': location})
                if start >= len(doc.text):
                    break
            result = {'title': doc.title, 'url': doc.url, 'passages': passages, 'truncated': doc.truncated,
                      'next_offset': start if start < len(doc.text) else None}
            if name == 'open_source':
                result['links'] = doc.links
            return result, evidence
        except httpx.HTTPStatusError as exc:
            raise ValueError(f'来源服务返回 HTTP {exc.response.status_code}') from exc
        except (httpx.HTTPError, httpx.InvalidURL, OSError, ParseError, LookupError) as exc:
            raise ValueError('公开来源请求失败：' + type(exc).__name__) from exc
