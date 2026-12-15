"""Route outbound HTTP through the proxy chosen in settings.

httpx and the OpenAI SDK read the standard proxy variables whenever a client is
created, so overriding them in this process covers every research service and
model request. Clients built after a change use the new route. With the setting
off, the variables the process started with stay in effect.
"""
from __future__ import annotations

import os
import threading
from urllib.parse import urlsplit

from ..config import NetworkConfig

PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                   "http_proxy", "https_proxy", "all_proxy", "no_proxy")
_ROUTES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
_SCHEMES = ("http", "https", "socks5", "socks5h")
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")

_lock = threading.Lock()
# The variables as they were before the setting first took over; None while it is off.
_inherited: dict[str, str | None] | None = None


def normalize_proxy_url(value: str) -> str:
    value = value.strip()
    if not value:
        return ""
    try:
        parsed = urlsplit(value)
        parsed.port
    except ValueError:
        raise ValueError("代理地址格式无效，例如 http://127.0.0.1:7890") from None
    scheme = parsed.scheme.lower()
    if scheme not in _SCHEMES or not parsed.hostname:
        raise ValueError("代理地址需以 http://、https://、socks5:// 或 socks5h:// 开头并包含主机，"
                         "例如 http://127.0.0.1:7890")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("代理地址不能包含用户名或密码；需要认证的代理请在 .env 中设置 HTTPS_PROXY")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("代理地址只需填写协议、主机和端口")
    return f"{scheme}://{parsed.netloc}"


def apply_proxy(network: NetworkConfig) -> None:
    """Make new HTTP clients in this process follow the saved proxy setting."""
    url = normalize_proxy_url(network.proxy_url) if network.proxy_enabled else ""
    if network.proxy_enabled and not url:
        raise ValueError("启用网络代理时需要填写代理地址")
    global _inherited
    with _lock:
        if _inherited is not None:
            for name, value in _inherited.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        if not url:
            _inherited = None
            return
        _inherited = {name: os.environ.get(name) for name in PROXY_VARIABLES}
        bypass = [*_LOCAL_HOSTS]
        for name in ("NO_PROXY", "no_proxy"):
            for host in (_inherited[name] or "").split(","):
                host = host.strip()
                # A wildcard would send nothing through the proxy the user just chose.
                if host and host != "*" and host not in bypass:
                    bypass.append(host)
        for name in PROXY_VARIABLES:
            os.environ.pop(name, None)
        os.environ.update(HTTP_PROXY=url, HTTPS_PROXY=url, NO_PROXY=",".join(bypass))


def inherited_proxy() -> bool:
    """Whether the variables this process started with already name a proxy."""
    with _lock:
        source = _inherited if _inherited is not None else os.environ
        return any(source.get(name) for name in _ROUTES)
