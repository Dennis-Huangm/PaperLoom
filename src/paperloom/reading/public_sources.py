"""Fetch and index a bounded snapshot of a public source for one reading turn."""
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import datetime, timezone
import ipaddress
import itertools
import json
import re
import socket
import time
from urllib.parse import urljoin, urlsplit, urlunsplit

from ..papers.paper_data import base_id, requested_version
from ..sources.pdf_documents import open_document

from bs4 import BeautifulSoup
import httpx


def public_url(value):
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL as exc:
        raise ValueError('来源地址格式无效') from exc
    if (url.scheme not in ('http', 'https') or not url.host or url.userinfo
            or url.port not in (None, 80, 443) or '%' in url.host or chr(92) in value):
        raise ValueError('只支持公开的 HTTP 或 HTTPS 来源')
    return url


def fetch_public(url):
    """Validate every destination, including redirects, before issuing a request."""
    deadline = time.monotonic() + 24
    for _ in range(6):
        target = public_url(url)
        if time.monotonic() >= deadline:
            raise ValueError('读取公开来源超时')
        # Fixed scholarly/code origins can use the user's configured HTTPS proxy
        # (including TUN/fake-IP proxies where local DNS returns RFC 2544 IPs).
        # For user-controlled hosts pin the destination and preserve TLS identity.
        trusted_origin = target.scheme == 'https' and target.host in {
            'github.com', 'raw.githubusercontent.com', 'arxiv.org', 'export.arxiv.org'}
        if trusted_origin:
            destination = target
        else:
            addresses = socket.getaddrinfo(target.host, target.port or (443 if target.scheme == 'https' else 80),
                                           type=socket.SOCK_STREAM)
            ips = [ipaddress.ip_address(a[4][0]) for a in addresses]
            if not ips or any(not ip.is_global or ip.is_multicast for ip in ips):
                raise ValueError('此地址不属于公开网络')
            ip = next((ip for ip in ips if ip.version == 4), ips[0])
            destination = target.copy_with(host=str(ip))
        headers = {'Accept-Encoding': 'identity', 'User-Agent': 'PaperLoom/1.0', 'Host': target.netloc.decode()}
        with httpx.Client(trust_env=trusted_origin, timeout=12, headers=headers) as client:
            with client.stream('GET', destination, extensions={'sni_hostname': target.host}) as response:
                if response.has_redirect_location:
                    url = str(target.join(response.headers['location']))
                    continue
                response.raise_for_status()
                if response.headers.get('Content-Encoding', 'identity').lower() != 'identity':
                    raise ValueError('来源未提供请求的未压缩正文')
                data = bytearray()
                for chunk in response.iter_bytes(65536):
                    if len(data) + len(chunk) > 12 * 1024 * 1024:
                        raise ValueError('来源超过本次可读取的大小')
                    if time.monotonic() >= deadline:
                        raise ValueError('读取公开来源超时')
                    data.extend(chunk)
                return str(target), bytes(data), response.headers.get('content-type', '')
    raise ValueError('来源重定向次数过多')


@dataclass
class Document:
    url: str
    title: str
    text: str
    links: list = field(default_factory=list)
    page_starts: list = field(default_factory=list)
    code_lines: bool = False
    truncated: bool = False
    accessed_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def passage(self, start):
        if start >= len(self.text):
            raise ValueError('偏移量已超过已读取的正文')
        stop = min(len(self.text), start + 750)
        parts = urlsplit(self.url)
        fragment = parts.fragment
        locator = ''
        if self.page_starts:
            page = bisect_right(self.page_starts, start)
            if page < len(self.page_starts):
                stop = min(stop, self.page_starts[page])
            fragment, locator = f'page={page}', f'第 {page} 页'
        elif self.code_lines:
            first = self.text.count('\n', 0, start) + 1
            last = first + self.text[start:stop].rstrip('\n').count('\n')
            fragment, locator = f'L{first}-L{last}', f'第 {first}–{last} 行'
        return self.text[start:stop], urlunsplit(parts._replace(fragment=fragment)), locator, stop


def read_document(url):
    url, data, media = fetch_public(url)
    kind = media.split(';')[0].lower()
    title = urlsplit(url).hostname
    links, pages = [], []
    code_lines = truncated = False
    if data.startswith(b'%PDF-'):
        chunks, size = [], 0
        with open_document(stream=data, filetype='pdf') as pdf:
            title = (pdf.metadata or {}).get('title') or title
            truncated = len(pdf) > 200
            for page in itertools.islice(pdf, 200):
                if size >= 500000:
                    truncated = True
                    break
                pages.append(size)
                chunk = page.get_text() + '\n'
                chunks.append(chunk)
                size += len(chunk)
        text = ''.join(chunks)
    elif kind in ('text/html', 'application/xhtml+xml') or data[:128].lstrip().lower().startswith(b'<!doctype html'):
        soup = BeautifulSoup(data, 'html.parser')
        title = soup.title.get_text(' ', strip=True) if soup.title else title
        text = ''
        # GitHub serves source lines and their resolved revision in the blob payload.
        if urlsplit(url).hostname == 'github.com' and '/blob/' in urlsplit(url).path:
            for script in soup.select('script[type="application/json"][data-target="react-app.embeddedData"]'):
                try:
                    embedded = json.loads(script.string or '{}')
                except ValueError:
                    continue
                payload = embedded.get('payload') if isinstance(embedded, dict) else None
                if not isinstance(payload, dict):
                    continue
                layout = payload.get('codeViewBlobLayoutRoute', payload)
                if not isinstance(layout, dict):
                    continue
                styled = payload.get('codeViewBlobLayoutRoute.StyledBlob', layout.get('blob', {}))
                lines = styled.get('rawLines') if isinstance(styled, dict) else None
                if isinstance(lines, list) and all(isinstance(line, str) for line in lines):
                    text = '\n'.join(lines)
                    code_lines = True
                    ref = layout.get('refInfo')
                    oid = ref.get('currentOid') if isinstance(ref, dict) else None
                    path = layout.get('path', '')
                    if isinstance(oid, str) and re.fullmatch('[a-fA-F0-9]{40}', oid) and isinstance(path, str) and path:
                        url = str(httpx.URL(url.split('/blob/')[0] + '/blob/' + oid + '/' + path))
                    break
        if not code_lines:
            for tag in soup.select('script,style,nav,footer,noscript,template,header'):
                tag.decompose()
            body = soup.find('article') or soup.find('main') or soup
            link_root = soup.find('main') if urlsplit(url).hostname == 'github.com' else body
            current = urlsplit(url)
            aid = current.path.removeprefix('/abs/') if current.hostname == 'arxiv.org' and current.path.startswith('/abs/') else ''
            for anchor in (link_root or body).select('a[href]'):
                target = urljoin(url, anchor['href'])
                if urlsplit(target).scheme in ('http', 'https'):
                    linked = urlsplit(target)
                    if aid and requested_version(aid) and linked.hostname == 'arxiv.org':
                        section, _, linked_id = linked.path.lstrip('/').partition('/')
                        if section in {'pdf', 'html'} and linked_id.removesuffix('.pdf') == base_id(aid):
                            target = urlunsplit(linked._replace(path=f'/{section}/{aid}'))
                    entry = {'title': anchor.get_text(' ', strip=True)[:160], 'url': target[:2000]}
                    if entry not in links:
                        links.append(entry)
                if len(links) == 80:
                    break
            text = body.get_text('\n', strip=True)
    elif kind.startswith('text/') or kind in ('application/json', 'application/xml', 'application/javascript'):
        encoding = httpx.Response(200, headers={'Content-Type': media}).charset_encoding or 'utf-8'
        try:
            text = data.decode(encoding, 'replace')
        except LookupError:
            text = data.decode('utf-8', 'replace')
        parts = urlsplit(url)
        blob = re.fullmatch(r'/([^/]+/[^/]+)/([a-fA-F0-9]{40})/(.+)', parts.path)
        if parts.hostname == 'raw.githubusercontent.com' and blob:
            url = f'https://github.com/{blob[1]}/blob/{blob[2]}/{blob[3]}'
            code_lines = True
    else:
        raise ValueError('该来源没有支持的网页、文本或 PDF 正文')
    if not text.strip():
        raise ValueError('未取得可读正文')
    return Document(url, title[:240], text[:500000], links, pages, code_lines, truncated or len(text) > 500000)
