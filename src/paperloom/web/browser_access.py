"""Accept local browsers by default, or a single authenticated HTTPS proxy."""
import hmac
from urllib.parse import urlparse

from fastapi import Request
from fastapi.responses import JSONResponse

from ..config import BrowserAccess, public_host, resolve_browser_access


_LOCAL = {"127.0.0.1", "localhost", "::1", "testserver"}


def _from_proxy(headers, secret: str) -> bool:
    supplied = headers.getlist("x-paperloom-proxy-secret")
    return len(supplied) == 1 and hmac.compare_digest(supplied[0].encode(), secret.encode())


def browser_error(request: Request, access: BrowserAccess) -> JSONResponse | None:
    headers = request.headers
    domain = access.public_host
    if len(headers.getlist("host")) != 1:
        return JSONResponse({"detail": "无效的访问地址"}, status_code=400)
    if domain:
        # Nginx authenticates EVERY route, overwrites the user header, and
        # forwards HTTPS to a loopback-only listener. Do not trust forwarded Host.
        if headers["host"].lower() != domain:
            return JSONResponse({"detail": "请通过配置的域名访问"}, status_code=400)
        if (request.url.scheme != "https" or len(headers.getlist("x-paperloom-user")) != 1
                or not headers["x-paperloom-user"].strip()
                or access.proxy_secret and not _from_proxy(headers, access.proxy_secret)):
            return JSONResponse({"detail": "需要经过认证的 HTTPS 代理"}, status_code=403)
    else:
        try:
            host = request.url.hostname
        except ValueError:
            host = None
        if host not in _LOCAL:
            return JSONResponse({"detail": "仅允许通过本机地址访问"}, status_code=400)
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return None
    origin = headers.get("origin")
    if domain:
        valid = origin == f"https://{domain}"
    else:
        try:
            parsed = urlparse(origin) if origin is not None else None
            valid = parsed is None or (parsed.scheme in {"http", "https"} and parsed.hostname in _LOCAL)
        except ValueError:
            valid = False
    if not valid or len(headers.getlist("origin")) > 1 or headers.get("sec-fetch-site") == "cross-site":
        return JSONResponse({"detail": "已拒绝跨站请求"}, status_code=403)
    return None
