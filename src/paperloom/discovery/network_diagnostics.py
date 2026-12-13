"""User-initiated checks. Never return remote text, URLs, credentials or exception details."""
from __future__ import annotations

import asyncio
import math
import os
import ssl
import time
from datetime import datetime, timedelta, timezone

import httpx

from .. import __version__
from ..config import AppConfig
from ..runtime.model_access.rate_limit import (
    ServiceBusy, diagnostic_slot, retry_after_seconds, service_timing,
)
from ..sources.arxiv_response import cache_info, feed_status
from ..sources.semantic_scholar import SEMANTIC_SCHOLAR_BASE
from .alphaxiv import AlphaXivClient, AlphaXivError
from .arxiv_client import ArxivClient, arxiv_tls_context


SERVICES = {
    "arxiv-api": "arXiv 检索 API",
    "arxiv-pdf": "arXiv PDF",
    "alphaxiv": "alphaXiv MCP",
    "semantic-scholar": "Semantic Scholar",
    "openalex": "OpenAlex",
}
PAPER = "1706.03762"
ARXIV_TIMEOUT = 45


def timing(key: str) -> dict:
    try:
        state = service_timing(key)
    except (OSError, ValueError, OverflowError):
        return {"last_success": None, "retry_in": 0}
    return {"last_success": state["last_success"],
            "retry_in": max(0, math.ceil(state["cooldown_until"] - time.time()))}


async def _arxiv_query() -> httpx.Response:
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=365)
    query = f'cat:cs.CV AND submittedDate:[{start:%Y%m%d%H%M} TO {now:%Y%m%d%H%M}]'
    # Bound the entire transfer, including a response that keeps trickling in.
    async with asyncio.timeout(ARXIV_TIMEOUT), _client("arxiv-api") as client:
        return await client.get("https://export.arxiv.org/api/query",
                                params={"search_query": query, "max_results": 1},
                                headers={"Cache-Control": "no-cache, no-store", "Pragma": "no-cache"})


def _check(key: str, config: AppConfig, client: httpx.Client) -> bool:
    meta = config.metadata
    if key == "arxiv-pdf":
        with client.stream("GET", f"https://arxiv.org/pdf/{PAPER}",
                           headers={"Range": "bytes=0-1023", "Accept-Encoding": "identity"}) as response:
            response.raise_for_status()
            return next(response.iter_bytes(chunk_size=5), b"") == b"%PDF-"
    if key == "alphaxiv":
        discovery = config.discovery
        alpha = AlphaXivClient(os.getenv(discovery.alphaxiv_api_key_env, ""),
                               discovery.alphaxiv_endpoint, client=client)
        return alpha.check_discovery_tool()
    if key == "semantic-scholar":
        token = os.getenv(meta.semantic_scholar_api_key_env)
        response = client.get(SEMANTIC_SCHOLAR_BASE + "ARXIV:" + PAPER,
                              params={"fields": "title"}, headers={"x-api-key": token} if token else {})
        response.raise_for_status()
        data = response.json()
        return isinstance(data, dict) and bool(data.get("paperId") and data.get("title"))
    if key == "openalex":
        params = {"search": "Attention Is All You Need", "per_page": "1", "select": "id,title"}
        token = os.getenv(meta.openalex_api_key_env)
        if token:
            params["api_key"] = token
        if meta.openalex_email:
            params["mailto"] = meta.openalex_email
        response = client.get("https://api.openalex.org/works", params=params)
        response.raise_for_status()
        data = response.json()
        return isinstance(data, dict) and isinstance(data.get("results"), list)
    raise ValueError("未知服务")


def _client(key: str) -> httpx.Client | httpx.AsyncClient:
    headers = {"User-Agent": f"PaperLoom/{__version__}"}
    if key == "arxiv-api":
        return httpx.AsyncClient(timeout=ARXIV_TIMEOUT, follow_redirects=False, verify=arxiv_tls_context(), headers=headers)
    if key == "arxiv-pdf":
        return ArxivClient(timeout=10, max_retries=0).client
    return httpx.Client(timeout=10, headers=headers)


def _attempt(key: str, config: AppConfig, state: dict) -> dict:
    responses = []
    start = time.monotonic()
    try:
        if key == "arxiv-api":
            response = asyncio.run(_arxiv_query())
            responses.append(response)
            status = feed_status(response)
        else:
            with _client(key) as client:
                client.event_hooks["response"].append(responses.append)
                valid = _check(key, config, client)
            status = "ok" if valid else "invalid"
    except (httpx.TimeoutException, TimeoutError):
        status = "timeout"
    except (httpx.TransportError, OSError) as exc:
        status = "tls" if isinstance(exc, ssl.SSLError) or "SSL" in str(exc).upper() else "network"
    except (httpx.HTTPError, AlphaXivError, ValueError, TypeError, AttributeError):
        status = "invalid"
    elapsed = round((time.monotonic() - start) * 1000)
    response = responses[-1] if responses else None
    code = response.status_code if response is not None and status not in {"network", "timeout", "tls"} else None
    if code == 429:
        status = "limited"
        delay = retry_after_seconds(response.headers.get("Retry-After", ""))
        state["cooldown_until"] = time.time() + max(10, delay)
    elif code in (401, 403):
        status = "denied"
    elif code and code >= 300:
        status = "http_error"
    cache = cache_info(response.headers) if key == "arxiv-api" and code is not None else {}
    if status == "ok":
        state["last_success"] = time.time()
    if status == "ok" and key == "arxiv-api" and elapsed > 10_000:
        status = "slow"
    return {"status": status, "http_status": code, "elapsed_ms": elapsed, **cache}


def probe(key: str, config: AppConfig) -> dict:
    if key not in SERVICES:
        raise ValueError("未知检索服务")
    if key == "alphaxiv" and not os.getenv(config.discovery.alphaxiv_api_key_env, "").strip():
        return {"status": "unconfigured", **timing(key)}
    interval = config.metadata.semantic_scholar_min_interval if key == "semantic-scholar" else 0
    try:
        with diagnostic_slot(key, interval) as state:
            result = _attempt(key, config, state)
    except ServiceBusy:
        result = {"status": "busy"}
    except (OSError, ValueError, OverflowError):
        result = {"status": "state_error"}
    snapshot = timing(key)
    if result["status"] == "busy" and snapshot["retry_in"]:
        result["status"] = "cooldown"
    return {**result, **snapshot}
