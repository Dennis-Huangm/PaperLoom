"""A small WebDAV client: the requests a cloud backup repository needs.

PROPFIND (depth 0), MKCOL, PUT, GET and DELETE over httpx. Requests follow
the process proxy settings like every other outbound client. Transient network
failures and server errors are retried a few times. A provider's rate limit is
not retried: Jianguoyun (坚果云) allows 600 requests per 30 minutes (1500 on paid
plans), blocks for hours once exceeded, and accepts files up to 500 MB, so callers
send few, large files.
"""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
from pathlib import Path
import time
from typing import Callable
from urllib.parse import quote, unquote, urlsplit
from xml.etree import ElementTree

import httpx

from .. import __version__

_RETRIED = {500, 502, 503, 504}
_LISTING_LIMIT = 8 * 1024**2
_PROPFIND = (b'<?xml version="1.0" encoding="utf-8"?><d:propfind xmlns:d="DAV:"><d:prop>'
             b'<d:resourcetype/><d:getcontentlength/></d:prop></d:propfind>')


class WebDavError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Entry:
    name: str
    folder: bool
    size: int


def normalize_url(value: str) -> str:
    """Return the server address with a trailing slash, refusing plain HTTP to public hosts."""
    value = value.strip()
    try:
        parts = urlsplit(value)
        parts.port
    except ValueError:
        raise ValueError("WebDAV 地址格式无效，例如 https://dav.jianguoyun.com/dav/") from None
    if parts.scheme not in {"https", "http"} or not parts.hostname or parts.query or parts.fragment:
        raise ValueError("WebDAV 地址需以 https:// 开头，例如 https://dav.jianguoyun.com/dav/")
    if parts.username is not None or parts.password is not None:
        raise ValueError("WebDAV 地址不能包含账号或密码，请分别填写")
    if parts.scheme == "http" and not _private_host(parts.hostname):
        raise ValueError("公网 WebDAV 服务必须使用 https://，避免账号和应用密码以明文传输")
    return value if value.endswith("/") else value + "/"


def _private_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_private or address.is_loopback


def _throttled(response: httpx.Response) -> bool:
    return response.status_code == 429 or (response.status_code == 503 and "blocked" in response.text.lower())


def _failure(method: str, path: str, response: httpx.Response) -> WebDavError:
    status = response.status_code
    messages = {
        401: "WebDAV 账号或应用密码不正确。坚果云需使用「账户信息 → 安全选项 → 第三方应用管理」生成的应用密码",
        403: f"WebDAV 服务拒绝访问 {path}：请检查文件夹权限，以及云端空间或本月上传流量是否用尽",
        404: f"云端没有找到 {path}",
        409: f"云端缺少 {path} 的上级文件夹",
        413: f"{path} 超过 WebDAV 服务允许的单个文件大小",
        423: f"云端文件 {path} 已被锁定",
        507: "云端存储空间不足",
    }
    if _throttled(response):
        return WebDavError("WebDAV 服务暂时限制了访问频率（坚果云免费版每 30 分钟 600 次请求，付费版 1500 次），"
                           "请过一段时间再试", status)
    return WebDavError(messages.get(status, f"WebDAV 请求失败：{method} {path} 返回 {status}"), status)


class WebDav:
    def __init__(self, url: str, username: str, password: str, *,
                 transport: httpx.BaseTransport | None = None, timeout: float = 120.0,
                 attempts: int = 4, sleep: Callable[[float], None] = time.sleep):
        self.root = normalize_url(url)
        self.attempts = attempts
        self._sleep = sleep
        self.requests = 0
        self.client = httpx.Client(
            auth=httpx.BasicAuth(username, password), transport=transport, follow_redirects=True,
            timeout=httpx.Timeout(timeout, connect=20.0), headers={"User-Agent": f"PaperLoom/{__version__}"},
        )

    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> "WebDav":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def url(self, path: str) -> str:
        parts = [quote(part, safe="") for part in path.split("/") if part]
        return self.root + "/".join(parts) + ("/" if parts and path.endswith("/") else "")

    def _send(self, method: str, path: str, *, ok: tuple[int, ...], missing_ok: bool = False,
              body: Callable[[], object] | None = None, headers: dict[str, str] | None = None,
              stream: bool = False) -> httpx.Response | None:
        failure: WebDavError | None = None
        for attempt in range(self.attempts):
            if attempt:
                self._sleep(min(2.0 * 2 ** attempt, 20.0))
            content = body() if body is not None else None
            try:
                request = self.client.build_request(method, self.url(path), content=content, headers=headers)
                response = self.client.send(request, stream=stream)
            except httpx.HTTPError as exc:
                failure = WebDavError(f"连接 WebDAV 服务失败：{exc}")
                continue
            finally:
                if hasattr(content, "close"):
                    content.close()
            self.requests += 1
            if response.status_code in ok:
                return response
            response.read()
            response.close()
            if missing_ok and response.status_code == 404:
                return None
            failure = _failure(method, path, response)
            if response.status_code not in _RETRIED or _throttled(response):
                raise failure
        raise failure or WebDavError(f"WebDAV 请求失败：{method} {path}")

    def stat(self, path: str) -> Entry | None:
        """A file or folder's properties, or None when it does not exist."""
        response = self._send("PROPFIND", path, ok=(207,), missing_ok=True, body=lambda: _PROPFIND,
                              headers={"Depth": "0", "Content-Type": "application/xml; charset=utf-8"})
        if response is None:
            return None
        if len(response.content) > _LISTING_LIMIT:
            raise WebDavError(f"WebDAV 返回的 {path} 属性过大")
        try:
            item = next(ElementTree.fromstring(response.content).iter("{DAV:}response"))
        except (ElementTree.ParseError, StopIteration) as exc:
            raise WebDavError(f"WebDAV 返回了无法解析的 {path} 属性") from exc
        href = unquote(urlsplit(item.findtext("{DAV:}href", "")).path).rstrip("/")
        length = (item.findtext(".//{DAV:}getcontentlength") or "").strip()
        return Entry(href.rsplit("/", 1)[-1], item.find(".//{DAV:}resourcetype/{DAV:}collection") is not None,
                     int(length) if length.isdigit() else 0)

    def make_folders(self, path: str) -> None:
        """Create each missing folder along a path; existing folders are kept."""
        current = ""
        for part in (part for part in path.split("/") if part):
            current = f"{current}/{part}" if current else part
            if self.stat(current + "/") is None:
                self._send("MKCOL", current + "/", ok=(200, 201, 405))

    def put_bytes(self, path: str, data: bytes) -> None:
        self._send("PUT", path, ok=(200, 201, 204), body=lambda: data,
                   headers={"Content-Type": "application/octet-stream"})

    def put_file(self, path: str, source: Path) -> None:
        # httpx reads an open file in 64 KiB chunks and sends its Content-Length.
        self._send("PUT", path, ok=(200, 201, 204), body=lambda: source.open("rb"),
                   headers={"Content-Type": "application/octet-stream"})

    def get_bytes(self, path: str, *, limit: int) -> bytes | None:
        """A small file's content, or None when it does not exist."""
        response = self._send("GET", path, ok=(200,), missing_ok=True, stream=True)
        if response is None:
            return None
        data = bytearray()
        try:
            for chunk in response.iter_bytes():
                data.extend(chunk)
                if len(data) > limit:
                    raise WebDavError(f"云端文件 {path} 超出预期大小")
        except httpx.HTTPError as exc:
            raise WebDavError(f"读取 {path} 时连接中断：{exc}") from exc
        finally:
            response.close()
        return bytes(data)

    def download(self, path: str, destination: Path, *, on_chunk: Callable[[bytes], None] | None = None) -> None:
        response = self._send("GET", path, ok=(200,), stream=True)
        assert response is not None
        try:
            with destination.open("wb") as output:
                for chunk in response.iter_bytes(1024 * 1024):
                    output.write(chunk)
                    if on_chunk is not None:
                        on_chunk(chunk)
        except httpx.HTTPError as exc:
            raise WebDavError(f"下载 {path} 时连接中断：{exc}") from exc
        finally:
            response.close()

    def delete(self, path: str) -> None:
        self._send("DELETE", path, ok=(200, 204), missing_ok=True)
