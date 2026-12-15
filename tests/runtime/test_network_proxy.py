import os
import urllib.request

import pytest

from paperloom.config import NetworkConfig
from paperloom.runtime import network_proxy

PROXY = "http://127.0.0.1:7890"


@pytest.fixture
def environment(monkeypatch):
    for name in network_proxy.PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(network_proxy, "_inherited", None)
    return monkeypatch


def _no_proxy() -> set[str]:
    return {item.strip() for item in urllib.request.getproxies().get("no", "").split(",") if item.strip()}


def test_enabled_proxy_routes_web_requests_and_keeps_local_hosts_direct(environment):
    environment.setenv("NO_PROXY", "intranet.example")

    network_proxy.apply_proxy(NetworkConfig(proxy_enabled=True, proxy_url=PROXY))

    proxies = urllib.request.getproxies()
    assert proxies["http"] == proxies["https"] == PROXY
    assert {"intranet.example", "localhost", "127.0.0.1", "::1"} <= _no_proxy()
    assert urllib.request.proxy_bypass_environment("127.0.0.1")
    assert not urllib.request.proxy_bypass_environment("export.arxiv.org")


def test_enabled_proxy_ignores_wildcard_bypass(environment):
    environment.setenv("NO_PROXY", "*")

    network_proxy.apply_proxy(NetworkConfig(proxy_enabled=True, proxy_url=PROXY))

    assert "*" not in _no_proxy()
    assert not urllib.request.proxy_bypass_environment("export.arxiv.org")


@pytest.mark.skipif(os.name == "nt", reason="Windows environment names are case-insensitive")
def test_settings_proxy_overrides_inherited_lowercase_variables(environment):
    # urllib and httpx prefer lowercase proxy variables over uppercase ones.
    environment.setenv("https_proxy", "http://old-proxy:1")
    environment.setenv("all_proxy", "socks5://old-proxy:2")

    network_proxy.apply_proxy(NetworkConfig(proxy_enabled=True, proxy_url=PROXY))

    proxies = urllib.request.getproxies()
    assert proxies["https"] == PROXY
    assert "all" not in proxies


def test_disabling_restores_the_inherited_environment(environment):
    environment.setenv("HTTPS_PROXY", "http://env-proxy:8080")
    environment.setenv("NO_PROXY", "localhost")

    network_proxy.apply_proxy(NetworkConfig(proxy_enabled=True, proxy_url=PROXY))
    assert os.environ["HTTP_PROXY"] == PROXY
    network_proxy.apply_proxy(NetworkConfig(proxy_enabled=False, proxy_url=PROXY))

    assert os.environ["HTTPS_PROXY"] == "http://env-proxy:8080"
    assert "HTTP_PROXY" not in os.environ
    assert os.environ["NO_PROXY"] == "localhost"
    assert network_proxy.inherited_proxy()


def test_disabled_setting_leaves_the_environment_untouched(environment):
    environment.setenv("HTTPS_PROXY", "http://env-proxy:8080")

    network_proxy.apply_proxy(NetworkConfig())

    assert os.environ["HTTPS_PROXY"] == "http://env-proxy:8080"
    assert network_proxy.inherited_proxy()


def test_disabled_without_environment_proxy_connects_directly(environment):
    network_proxy.apply_proxy(NetworkConfig(proxy_url=PROXY))

    assert not {"http", "https", "all"} & set(urllib.request.getproxies())
    assert not network_proxy.inherited_proxy()


def test_inherited_proxy_reports_the_startup_environment_while_overridden(environment):
    network_proxy.apply_proxy(NetworkConfig(proxy_enabled=True, proxy_url=PROXY))

    assert not network_proxy.inherited_proxy()


def test_enabled_proxy_requires_an_address(environment):
    with pytest.raises(ValueError, match="代理地址"):
        network_proxy.apply_proxy(NetworkConfig(proxy_enabled=True))
    assert "HTTP_PROXY" not in os.environ


@pytest.mark.parametrize("value, expected", [
    ("", ""),
    ("  ", ""),
    (" http://127.0.0.1:7890 ", "http://127.0.0.1:7890"),
    ("HTTPS://proxy.example:8443/", "https://proxy.example:8443"),
    ("socks5h://[::1]:1080", "socks5h://[::1]:1080"),
    ("socks5://proxy.lan", "socks5://proxy.lan"),
])
def test_normalize_proxy_url_accepts_supported_addresses(value, expected):
    assert network_proxy.normalize_proxy_url(value) == expected


@pytest.mark.parametrize("value, message", [
    ("127.0.0.1:7890", "http://"),
    ("ftp://proxy.example:21", "http://"),
    ("http://", "http://"),
    ("http://proxy.example:99999", "格式无效"),
    ("http://user:secret@proxy.example:8080", "用户名或密码"),
    ("http://proxy.example:8080/path", "主机和端口"),
    ("http://proxy.example:8080?x=1", "主机和端口"),
])
def test_normalize_proxy_url_rejects_unsupported_addresses(value, message):
    with pytest.raises(ValueError, match=message) as error:
        network_proxy.normalize_proxy_url(value)
    assert "secret" not in str(error.value)
