import asyncio
import json
import subprocess
import sys
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from paperloom.config import AppConfig
from paperloom.discovery import network_diagnostics as network
from paperloom.discovery.network_diagnostics import _client
from paperloom.discovery.arxiv_client import ArxivClient, ArxivUnavailable
from paperloom.web import create_app


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    from paperloom.runtime.model_access import rate_limit
    monkeypatch.setattr(rate_limit, "_COOLDOWN_UNTIL", {})
    monkeypatch.setattr(rate_limit, "_LAST_REQUEST", {})
    monkeypatch.setenv("PAPERLOOM_RATE_LIMIT_DIR", str(tmp_path / "limits"))
    monkeypatch.setenv("ALPHAXIV_API_KEY", "test-secret")
    monkeypatch.setenv("OPENALEX_API_KEY", "test-secret")
    monkeypatch.setenv("SEMANTIC_SCHOLAR_API_KEY", "test-secret")
    monkeypatch.setattr(network, "_client", lambda key: pytest.fail("unexpected network request"))


def transport(monkeypatch, handler):
    def mock_client(key):
        client = httpx.AsyncClient if key == "arxiv-api" else httpx.Client
        return client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(network, "_client", mock_client)


def test_settings_checks_only_when_requested_and_no_credentials_in_result(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    path.write_text("output_dir: run\n", encoding="utf8")
    with TestClient(create_app(path)) as client:
        page = client.get("/settings")
        assert page.status_code == 200 and page.text.count('class="network-grid network-row"') == 5
        base = "/settings/network-check/"
        assert client.post(base + "unknown").status_code == 404
        assert client.post(base + "openalex", headers={"Origin": "https://example.com"}).status_code == 403
        assert client.post(base + "openalex", headers={"X-Paperloom-Profile": "stale"}).status_code == 409
        def handler(request):
            assert request.url.host == "api.openalex.org"
            assert request.url.params["api_key"] == "test-secret"
            return httpx.Response(403, text="test-secret")
        transport(monkeypatch, handler)
        result = client.post(base + "openalex", json={"url": "https://example.com"})
        assert result.headers["cache-control"] == "no-store"
        assert result.json()["status"] == "denied" and "test-secret" not in result.text
        transport(monkeypatch, lambda _: httpx.Response(200, text='<feed xmlns="http://www.w3.org/2005/Atom"/>'))
        assert client.post(base + "arxiv-api").json()["status"] == "ok"


def test_cooldown_prevents_second_request_and_preserves_success(monkeypatch, tmp_path):
    path = tmp_path / "limits" / "arxiv-api.json"
    path.parent.mkdir()
    path.write_text('{"last_success":1234}', encoding="utf8")
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "65", "X-Cache": "HIT"})
    transport(monkeypatch, handler)
    result = network.probe("arxiv-api", AppConfig())
    assert result["status"] == "limited" and result["http_status"] == 429
    assert 64 <= result["retry_in"] <= 65 and result["last_success"] == 1234
    again = network.probe("arxiv-api", AppConfig())
    assert again["status"] == "cooldown" and len(calls) == 1
    assert json.loads(path.read_text())["cooldown_until"] > time.time() + 60


def test_draft_check_shares_cooldown_and_never_retries():
    calls = []
    def limited(request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "65"})
    client = ArxivClient()
    client.client.close()
    with httpx.Client(transport=httpx.MockTransport(limited)) as transport:
        client.client = transport
        with pytest.raises(httpx.HTTPStatusError):
            client.search(["cs.RO"], 365, 1, query_groups=[["world model"]], quick_check=True)
        assert len(calls) == 1
        assert network.probe("arxiv-api", AppConfig())["status"] == "cooldown"
        assert network.timing("arxiv-api")["retry_in"] >= 64


def test_normal_arxiv_request_cools_down_diagnostics(monkeypatch):
    client = ArxivClient(max_retries=0)
    client.client.close()
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(429))) as fake:
        client.client = fake
        with pytest.raises(ArxivUnavailable):
            client.get("1706.03762")
    assert network.probe("arxiv-api", AppConfig())["status"] == "cooldown"


@pytest.mark.parametrize("key", network.SERVICES)
def test_html_is_not_a_success(monkeypatch, key):
    transport(monkeypatch, lambda _: httpx.Response(200, text="<html>blocked</html>"))
    result = network.probe(key, AppConfig())
    assert result["status"] == "invalid" and result["last_success"] is None


def test_mcp_only_checks_tool_list_and_skips_without_key(monkeypatch):
    monkeypatch.delenv("ALPHAXIV_API_KEY")
    assert network.probe("alphaxiv", AppConfig())["status"] == "unconfigured"
    monkeypatch.setenv("ALPHAXIV_API_KEY", "test-secret")
    calls = []
    def handler(request):
        data = json.loads(request.content)
        calls.append(data["method"])
        if data["method"] == "initialize":
            return httpx.Response(200, json={"id": 1, "result": {"protocolVersion": "2025-03-26"}})
        if data["method"] == "notifications/initialized":
            return httpx.Response(202)
        return httpx.Response(200, json={"id": 2, "result": {"tools": [{"name": "discover_papers"}]}})
    transport(monkeypatch, handler)
    assert network.probe("alphaxiv", AppConfig())["status"] == "ok"
    assert calls == ["initialize", "notifications/initialized", "tools/list"]


def test_pdf_range_and_last_success(monkeypatch):
    def handler(request):
        assert request.headers["Range"] == "bytes=0-1023"
        return httpx.Response(206, content=b"%PDF-1.7")
    transport(monkeypatch, handler)
    result = network.probe("arxiv-pdf", AppConfig())
    assert result["status"] == "ok" and result["elapsed_ms"] >= 0
    assert result["last_success"] == network.timing("arxiv-pdf")["last_success"]


def test_timeout_is_not_a_rate_limit(monkeypatch):
    def handler(request):
        raise httpx.ReadTimeout("test-secret", request=request)
    transport(monkeypatch, handler)
    result = network.probe("semantic-scholar", AppConfig())
    assert result["status"] == "timeout" and result["retry_in"] == 0
    assert "test-secret" not in str(result)


def test_cross_process_occupancy_and_cooldown_skip_network():
    from paperloom.runtime.model_access.rate_limit import shared_rate_limit, defer_rate_limit
    code = """from paperloom.config import AppConfig
from paperloom.discovery import network_diagnostics as n
def unexpected(key):
    raise AssertionError("should not connect")
n._client = unexpected
print(n.probe("arxiv-api", AppConfig())["status"])"""
    def child():
        return subprocess.check_output([sys.executable, "-c", code], timeout=10, text=True).strip()
    with shared_rate_limit("arxiv-api", 3):
        assert child() == "busy"
        defer_rate_limit("arxiv-api", 30)
    assert child() == "cooldown"


@pytest.mark.parametrize("body,expected", [
    ('<feed xmlns="http://www.w3.org/2005/Atom"/>', "ok"),
    ('<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Error</title></entry></feed>', "invalid"),
])
def test_arxiv_distinguishes_empty_feed_and_error(monkeypatch, body, expected):
    transport(monkeypatch, lambda _: httpx.Response(200, text=body))
    assert network.probe("arxiv-api", AppConfig())["status"] == expected


@pytest.mark.parametrize("headers", [{"Age": "1141", "X-Cache": "MISS, HIT, HIT"}, {"Age": "50"}])
def test_one_dynamic_request_marks_cached_response_inconclusive(monkeypatch, headers):
    calls = []
    def handler(request):
        calls.append(request)
        assert "submittedDate:[" in request.url.params["search_query"]
        assert "transformer" not in str(request.url)
        assert request.headers["Cache-Control"] == "no-cache, no-store"
        assert request.headers["Pragma"] == "no-cache"
        return httpx.Response(200, text='<feed xmlns="http://www.w3.org/2005/Atom"/>', headers=headers)
    transport(monkeypatch, handler)
    result = network.probe("arxiv-api", AppConfig())
    assert len(calls) == 1 and result["status"] == "cached"
    assert result["cache"] == ("hit" if "X-Cache" in headers else "unknown")
    assert result["age_seconds"] == int(headers["Age"])
    assert result["last_success"] is None


@pytest.mark.parametrize("elapsed, expected", [(10, "ok"), (10.001, "slow")])
def test_dynamic_search_slow_success_and_cache_miss(monkeypatch, elapsed, expected):
    clock = [100.0]
    def handler(request):
        assert "submittedDate:[" in request.url.params["search_query"]
        assert request.url.params["max_results"] == "1"
        clock[0] += elapsed
        return httpx.Response(200, text='<feed xmlns="http://www.w3.org/2005/Atom"/>',
                              headers={"Age": "0", "X-Cache": "MISS, MISS, MISS"})
    transport(monkeypatch, handler)
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    result = network.probe("arxiv-api", AppConfig())
    assert result["status"] == expected and result["last_success"]
    assert result["cache"] == "miss" and result["age_seconds"] == 0


def test_cache_without_clear_evidence_is_unknown():
    info = network.cache_info(httpx.Headers({"X-Cache": "unknown-secret", "Age": "NaN"}))
    assert info == {"cache": "unknown", "age_seconds": None}


def test_distinct_timeouts():
    async def check():
        async with _client("arxiv-api") as client:
            assert client.timeout.connect == client.timeout.read == 45
            assert not client.follow_redirects
    asyncio.run(check())
    with _client("arxiv-pdf") as client:
        assert client.timeout.connect == client.timeout.read == 10


def test_arxiv_total_deadline_cancels_transfer(monkeypatch):
    cancelled = []
    async def handler(request):
        try:
            await asyncio.sleep(5)
        finally:
            cancelled.append(True)
    monkeypatch.setattr(network, "ARXIV_TIMEOUT", .05)
    transport(monkeypatch, handler)
    result = network.probe("arxiv-api", AppConfig())
    assert result["status"] == "timeout" and cancelled == [True]
    assert result["last_success"] is None
