"""A small in-process WebDAV server for tests (127.0.0.1, free port).

Implements the verbs the integration uses: PROPFIND, MKCOL, PUT, GET, DELETE
and MOVE, with HTTP Basic authentication. Files live in memory. Behaviour can be
bent per test: ``status_for`` forces a status for a method, ``abort_put_after``
cuts the connection during an upload, ``stall`` never answers.
"""

from __future__ import annotations

import asyncio
import base64
from urllib.parse import quote, unquote, urlsplit
from xml.sax.saxutils import escape

from aiohttp import web

USERNAME = "u900001-sub1"
PASSWORD = "Zx-secret-Pass.1"


class FakeWebDavServer:
    """Records requests and stores files and directories in memory."""

    def __init__(self, username: str = USERNAME, password: str = PASSWORD) -> None:
        """Initialize an empty server."""
        self.username = username
        self.password = password
        self.files: dict[str, bytes] = {}
        self.dirs: set[str] = {""}
        self.requests: list[tuple[str, str]] = []
        self.status_for: dict[str, int] = {}
        self.abort_put_after: int | None = None
        self.fail_get_after: int | None = None
        self.stall_get_after: int | None = None
        self.stall = False
        self.port = 0
        self._runner: web.AppRunner | None = None
        self._release = asyncio.Event()

    @property
    def url(self) -> str:
        """Return the base URL."""
        return f"http://127.0.0.1:{self.port}"

    async def start(self) -> None:
        """Listen on a free port of 127.0.0.1."""
        app = web.Application(client_max_size=0)
        app.router.add_route("*", "/{tail:.*}", self._handle)
        self._runner = web.AppRunner(app, handle_signals=False, shutdown_timeout=0.1)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

    async def stop(self) -> None:
        """Shut the server down."""
        self._release.set()
        if self._runner is not None:
            await self._runner.cleanup()

    def methods(self) -> list[str]:
        """Return the methods seen so far, in order."""
        return [method for method, _ in self.requests]

    def paths(self, method: str) -> list[str]:
        """Return the paths requested with ``method``."""
        return [path for m, path in self.requests if m == method]

    @staticmethod
    def _norm(path: str) -> str:
        return unquote(path).strip("/")

    @staticmethod
    def _parent(path: str) -> str:
        return path.rpartition("/")[0]

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        path = self._norm(request.path)
        self.requests.append((request.method, path))
        if self.stall:
            await self._release.wait()
            return web.Response(status=503)
        token = base64.b64encode(f"{self.username}:{self.password}".encode()).decode()
        if request.headers.get("Authorization") != f"Basic {token}":
            return web.Response(status=401, headers={"WWW-Authenticate": 'Basic realm="dav"'})
        if (status := self.status_for.get(request.method)) is not None:
            if request.method == "PUT":
                await request.read()
            return web.Response(status=status)
        handler = getattr(self, f"_do_{request.method.lower()}", None)
        if handler is None:
            return web.Response(status=405)
        return await handler(request, path)

    async def _do_mkcol(self, request: web.Request, path: str) -> web.StreamResponse:
        if path in self.dirs or path in self.files:
            return web.Response(status=405)
        if self._parent(path) not in self.dirs:
            return web.Response(status=409)
        self.dirs.add(path)
        return web.Response(status=201)

    async def _do_put(self, request: web.Request, path: str) -> web.StreamResponse:
        if self._parent(path) not in self.dirs:
            await request.read()
            return web.Response(status=409)
        received = bytearray()
        async for chunk in request.content.iter_chunked(256 * 1024):
            received += chunk
            if self.abort_put_after is not None and len(received) >= self.abort_put_after:
                request.transport.abort()  # type: ignore[union-attr]
                return web.Response(status=500)
        existed = path in self.files
        self.files[path] = bytes(received)
        return web.Response(status=204 if existed else 201)

    async def _do_get(self, request: web.Request, path: str) -> web.StreamResponse:
        if path not in self.files:
            return web.Response(status=404)
        data = self.files[path]
        response = web.StreamResponse(headers={"Content-Length": str(len(data))})
        await response.prepare(request)
        step = 256 * 1024
        for start in range(0, len(data), step):
            if self.fail_get_after is not None and start >= self.fail_get_after:
                request.transport.abort()  # type: ignore[union-attr]
                return response
            if self.stall_get_after is not None and start >= self.stall_get_after:
                await self._release.wait()
                return response
            await response.write(data[start : start + step])
        await response.write_eof()
        return response

    async def _do_delete(self, request: web.Request, path: str) -> web.StreamResponse:
        if path in self.files:
            del self.files[path]
            return web.Response(status=204)
        return web.Response(status=404)

    async def _do_move(self, request: web.Request, path: str) -> web.StreamResponse:
        if path not in self.files:
            return web.Response(status=404)
        target = self._norm(urlsplit(request.headers["Destination"]).path)
        if target in self.files and request.headers.get("Overwrite", "T") != "T":
            return web.Response(status=412)
        self.files[target] = self.files.pop(path)
        return web.Response(status=201)

    async def _do_propfind(self, request: web.Request, path: str) -> web.StreamResponse:
        if path not in self.dirs and path not in self.files:
            return web.Response(status=404)
        entries = [(path, path in self.dirs, len(self.files.get(path, b"")))]
        if request.headers.get("Depth") == "1" and path in self.dirs:
            prefix = f"{path}/" if path else ""
            for name in sorted(self.dirs | set(self.files)):
                if name and name.startswith(prefix) and "/" not in name[len(prefix) :]:
                    entries.append((name, name in self.dirs, len(self.files.get(name, b""))))
        body = "".join(self._multistatus_entry(*entry) for entry in entries)
        return web.Response(
            status=207,
            content_type="application/xml",
            text=f'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:">{body}</d:multistatus>',
        )

    @staticmethod
    def _multistatus_entry(path: str, is_dir: bool, size: int) -> str:
        href = "/" + quote(path) + ("/" if is_dir else "")
        kind = "<d:collection/>" if is_dir else ""
        length = "" if is_dir else f"<d:getcontentlength>{size}</d:getcontentlength>"
        return (
            f"<d:response><d:href>{escape(href)}</d:href><d:propstat><d:prop>"
            f"<d:resourcetype>{kind}</d:resourcetype>{length}"
            "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
        )
