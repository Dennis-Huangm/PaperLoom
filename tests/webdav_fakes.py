"""An in-memory WebDAV server for httpx.MockTransport."""
from __future__ import annotations

import base64
from typing import Callable
from urllib.parse import quote, unquote

import httpx

PREFIX = "/dav/"
URL = "https://dav.example.com/dav/"


class FakeDav:
    def __init__(self, username: str = "reader@example.com", password: str = "app-password"):
        self.credentials = "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()
        self.files: dict[str, bytes] = {}
        self.folders: set[str] = {""}
        self.log: list[tuple[str, str]] = []
        # Return a response to override the server for one request, or None to serve it.
        self.intercept: Callable[[str, str], httpx.Response | None] | None = None
        self.transport = httpx.MockTransport(self.handle)

    def puts(self, prefix: str) -> list[str]:
        return [path for method, path in self.log if method == "PUT" and path.startswith(prefix)]

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.headers.get("Authorization") != self.credentials:
            return httpx.Response(401)
        path = unquote(request.url.path)
        assert path.startswith(PREFIX), path
        relative = path[len(PREFIX):].strip("/")
        method = request.method
        self.log.append((method, relative))
        if self.intercept is not None and (response := self.intercept(method, relative)) is not None:
            return response
        parent = relative.rsplit("/", 1)[0] if "/" in relative else ""
        if method == "PROPFIND":
            if relative in self.folders:
                entries = [(relative, True, 0)]
                if request.headers.get("Depth") == "1":
                    prefix = relative + "/" if relative else ""
                    entries += [(folder, True, 0) for folder in sorted(self.folders)
                                if folder.startswith(prefix) and folder != relative and "/" not in folder[len(prefix):]]
                    entries += [(name, False, len(data)) for name, data in sorted(self.files.items())
                                if name.startswith(prefix) and "/" not in name[len(prefix):]]
            elif relative in self.files:
                entries = [(relative, False, len(self.files[relative]))]
            else:
                return httpx.Response(404)
            body = "".join(
                f"<d:response><d:href>{quote(PREFIX + name + ('/' if folder and name else ''))}</d:href>"
                f"<d:propstat><d:prop><d:resourcetype>{'<d:collection/>' if folder else ''}</d:resourcetype>"
                f"{'' if folder else f'<d:getcontentlength>{size}</d:getcontentlength>'}</d:prop></d:propstat></d:response>"
                for name, folder, size in entries)
            return httpx.Response(207, text=f'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:">{body}</d:multistatus>')
        if method == "MKCOL":
            if relative in self.folders or relative in self.files:
                return httpx.Response(405)
            if parent not in self.folders:
                return httpx.Response(409)
            self.folders.add(relative)
            return httpx.Response(201)
        if method == "PUT":
            if parent not in self.folders:
                return httpx.Response(409)
            self.files[relative] = request.read()
            return httpx.Response(201)
        if method == "GET":
            return httpx.Response(200, content=self.files[relative]) if relative in self.files else httpx.Response(404)
        if method == "DELETE":
            if relative in self.files:
                del self.files[relative]
                return httpx.Response(204)
            return httpx.Response(404)
        return httpx.Response(405)
