"""Shared, budget-tracked Semantic Scholar & arXiv API transport.

Placed in ``sources/`` so both ``discovery`` and ``related_work`` share the same
rate-limit, Retry-After cap, and request-budget seam without a cross-domain
dependency from ``discovery`` into ``related_work``.
"""
from __future__ import annotations

import math
import os
import time

import httpx

from .. import __version__
from ..runtime.jobs.task_runtime import task_checkpoint
from ..runtime.model_access.rate_limit import defer_rate_limit, retry_after_seconds, shared_rate_limit
from .arxiv_response import record_arxiv_success

SEMANTIC_SCHOLAR_BASE = "https://api.semanticscholar.org/graph/v1/paper/"


class RequestBudgetExceeded(RuntimeError):
    pass


class SemanticScholarTransport:
    def __init__(self, client, config):
        self.client = client
        self.config = config
        self.used = 0
        self.limit = config.citations.max_requests

    def request(
        self,
        method,
        url,
        params,
        payload=None,
        reserve=0,
        *,
        arxiv_client=None,
        parse_response=None,
    ):
        headers = {"User-Agent": f"PaperLoom/{__version__}"}
        key = os.getenv(self.config.metadata.semantic_scholar_api_key_env)
        if key and arxiv_client is None:
            headers["x-api-key"] = key
        for attempt in range(self.config.citations.max_retries + 1):
            task_checkpoint()
            if self.used >= self.limit - reserve:
                raise RequestBudgetExceeded("已达到本次请求额度")
            self.used += 1
            delay = min(2 ** attempt, 30)
            try:
                # Release the shared service lock before backoff or cancellation.
                service = "arxiv-api" if arxiv_client is not None else "semantic-scholar"
                interval = 3.0 if arxiv_client is not None else self.config.citations.min_interval
                with shared_rate_limit(service, interval, task_checkpoint) as timing:
                    task_checkpoint()
                    client = arxiv_client if arxiv_client is not None else self.client
                    response = client.request(method, url, params=params, json=payload, headers=headers)
                    if arxiv_client is not None:
                        if response.status_code == 429:
                            requested = retry_after_seconds(response.headers.get("Retry-After", ""))
                            defer_rate_limit(service, max(10 * 2**attempt, requested))
                        else:
                            record_arxiv_success(response, timing)
                response.raise_for_status()
                return parse_response(response) if parse_response is not None else response.json()
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 429 and exc.response.status_code < 500:
                    raise
                try:
                    delay = min(30, max(0, float(exc.response.headers.get("Retry-After", delay))))
                except ValueError:
                    pass
                if exc.response.status_code == 429 and arxiv_client is None:
                    try:
                        requested = float(exc.response.headers.get("Retry-After", 0))
                    except (TypeError, ValueError):
                        requested = 0
                    bounded = min(30.0, max(0.0, requested)) if math.isfinite(requested) else 0.0
                    delay = max(1.2, delay, bounded)
                    defer_rate_limit("semantic-scholar", delay)
                if attempt == self.config.citations.max_retries:
                    raise
            except httpx.TransportError:
                if attempt == self.config.citations.max_retries:
                    raise
            if self.used >= self.limit - reserve:
                raise RequestBudgetExceeded("已达到本次请求额度")
            deadline = time.monotonic() + delay
            while time.monotonic() < deadline:
                task_checkpoint()
                time.sleep(min(0.1, max(0, deadline - time.monotonic())))
        raise RuntimeError("请求未完成")
