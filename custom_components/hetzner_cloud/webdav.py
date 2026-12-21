"""Minimal WebDAV client for Storage Box backups, built on aiohttp."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit
from xml.etree import ElementTree as ET

import aiohttp

# Large transfers: no overall limit worth hitting (12 h), but fail if the
# connection stalls. A connection that is reset or closed by the server fails
# at once with both aiohttp 3.13 (Home Assistant 2026.6) and later versions.
# A connection that silently stops passing packets (no reset, for example a
# dropped NAT mapping) is only noticed by the kernel's TCP retransmission
# timeout while sending, or by ``sock_read`` while waiting for the answer.
# Failing faster would need TCP_USER_TIMEOUT on the socket, which the shared
# Home Assistant session does not let a single request set.
TRANSFER_TIMEOUT = aiohttp.ClientTimeout(
    total=12 * 3600, connect=30, sock_connect=30, sock_read=300
)
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=60, connect=30, sock_connect=30)
CHUNK_SIZE = 256 * 1024

_DAV = "{DAV:}"
_PROPFIND_BODY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<d:propfind xmlns:d="DAV:"><d:prop>'
    "<d:resourcetype/><d:getcontentlength/>"
    "</d:prop></d:propfind>"
)


class WebDavError(Exception):
    """A WebDAV request failed."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        """Initialize the error."""
        super().__init__(message)
        self.status = status


class WebDavAuthError(WebDavError):
    """Credentials were rejected (401/403)."""


class WebDavNotFoundError(WebDavError):
    """The resource does not exist (404)."""


class WebDavConnectionError(WebDavError):
    """The server could not be reached, timed out or failed (5xx)."""


class WebDavInsufficientStorageError(WebDavError):
    """The server has no space left (507)."""


class WebDavUploadIncompleteError(WebDavError):
    """The source did not deliver exactly the announced number of bytes."""


class InvalidServerError(ValueError):
    """The server name or URL is not acceptable."""


# Only HTTPS: the credentials are sent with every request (Basic auth).
ALLOWED_SCHEMES = frozenset({"https"})


@dataclass(frozen=True, slots=True)
class WebDavResource:
    """An entry of a collection listing."""

    name: str
    is_dir: bool
    size: int | None


def base_url_for(server: str) -> str:
    """Return the base URL for a server name or URL entered by the user.

    A bare host name gets ``https://``. A URL must use HTTPS and must not carry
    credentials, a query or a fragment. Raises ``InvalidServerError``.
    """
    server = server.strip()
    if "://" not in server:
        server = f"https://{server}"
    server = server.rstrip("/")
    try:
        parts = urlsplit(server)
        host = parts.hostname
        parts.port  # noqa: B018 - raises ValueError for an invalid port
    except ValueError as err:
        raise InvalidServerError(f"Invalid server address: {err}") from err
    if parts.scheme.lower() not in ALLOWED_SCHEMES:
        raise InvalidServerError("The server address must use https")
    if not host or any(c in parts.netloc for c in " \t"):
        raise InvalidServerError("The server address has no valid host name")
    if "@" in parts.netloc:
        raise InvalidServerError("The server address must not contain credentials")
    if parts.query or parts.fragment or "?" in server or "#" in server:
        raise InvalidServerError("The server address must not contain a query or fragment")
    return server


def server_key_for(base_url: str) -> str:
    """Return scheme, host and port of a base URL, in lower case."""
    parts = urlsplit(base_url)
    return f"{parts.scheme}://{parts.netloc}".lower()


class WebDavClient:
    """Talk to one WebDAV share below a fixed directory."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        base_url: str,
        username: str,
        password: str,
        directory: str = "",
        *,
        limit: asyncio.Semaphore | None = None,
    ) -> None:
        """Initialize the client.

        ``limit`` caps concurrent requests (transfers included), for servers
        that allow only a few connections per account.
        """
        self._session = session
        self._limit = limit
        self._base_url = base_url.rstrip("/")
        token = base64.b64encode(f"{username}:{password}".encode()).decode()
        self._auth_header = {"Authorization": f"Basic {token}"}
        self._directory = "/".join(part for part in directory.strip("/").split("/") if part)

    def _path(self, name: str = "") -> str:
        parts = [self._directory, name] if name else [self._directory]
        path = "/".join(part for part in parts if part)
        return "/" + quote(path) if path else "/"

    @property
    def server_key(self) -> str:
        """Return scheme, host and port: what identifies the server."""
        return server_key_for(self._base_url)

    def _slot(self) -> AbstractAsyncContextManager[object]:
        return self._limit if self._limit is not None else nullcontext()

    def url(self, name: str = "") -> str:
        """Return the absolute URL of a file below the directory."""
        url = self._base_url + self._path(name)
        if not name and not url.endswith("/"):
            url += "/"
        return url

    @staticmethod
    def _raise_for_status(resp: aiohttp.ClientResponse, what: str) -> None:
        if resp.status < 400:
            return
        message = f"{what} failed with HTTP {resp.status}"
        if resp.status in (401, 403):
            raise WebDavAuthError(message, status=resp.status)
        if resp.status == 404:
            raise WebDavNotFoundError(message, status=resp.status)
        if resp.status == 507:
            raise WebDavInsufficientStorageError(message, status=resp.status)
        if resp.status >= 500:
            raise WebDavConnectionError(message, status=resp.status)
        raise WebDavError(message, status=resp.status)

    async def _simple(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        data: bytes | str | None = None,
        ok_statuses: tuple[int, ...] = (),
    ) -> tuple[int, bytes]:
        try:
            async with (
                self._slot(),
                self._session.request(
                    method,
                    url,
                    headers={**self._auth_header, **(headers or {})},
                    data=data,
                    timeout=REQUEST_TIMEOUT,
                ) as resp,
            ):
                body = await resp.read()
                if resp.status not in ok_statuses:
                    self._raise_for_status(resp, method)
                return resp.status, body
        except TimeoutError as err:
            raise WebDavConnectionError(f"{method} timed out") from err
        except aiohttp.ClientError as err:
            raise WebDavConnectionError(f"{method} failed: {err}") from err

    async def check(self) -> None:
        """Verify that the credentials work and the directory is reachable."""
        await self._simple(
            "PROPFIND",
            self.url(),
            headers={"Depth": "0", "Content-Type": "application/xml"},
            data=_PROPFIND_BODY,
        )

    async def exists(self, name: str) -> bool:
        """Return True if a file or collection with this name exists."""
        try:
            await self._simple(
                "PROPFIND",
                self.url(name),
                headers={"Depth": "0", "Content-Type": "application/xml"},
                data=_PROPFIND_BODY,
            )
        except WebDavNotFoundError:
            return False
        return True

    async def ensure_directory(self) -> None:
        """Create the directory (and its parents) if it does not exist."""
        current = ""
        for part in self._directory.split("/") if self._directory else []:
            current = f"{current}/{part}"
            # 405 means the collection already exists
            await self._simple(
                "MKCOL",
                f"{self._base_url}{quote(current)}/",
                ok_statuses=(201, 405),
            )

    async def list(self) -> list[WebDavResource]:
        """List the files of the directory (one level)."""
        _, body = await self._simple(
            "PROPFIND",
            self.url(),
            headers={"Depth": "1", "Content-Type": "application/xml"},
            data=_PROPFIND_BODY,
        )
        return self._parse_multistatus(body)

    def _parse_multistatus(self, body: bytes) -> list[WebDavResource]:
        try:
            root = ET.fromstring(body)
        except ET.ParseError as err:
            raise WebDavError(f"Invalid PROPFIND response: {err}") from err
        own_path = unquote(urlsplit(self.url()).path).rstrip("/")
        resources: list[WebDavResource] = []
        for response in root.iter(f"{_DAV}response"):
            href = response.findtext(f"{_DAV}href")
            if not href:
                continue
            path = unquote(urlsplit(href).path).rstrip("/")
            if path == own_path:
                continue
            is_dir = response.find(f".//{_DAV}resourcetype/{_DAV}collection") is not None
            length = response.findtext(f".//{_DAV}getcontentlength")
            try:
                size = int(length) if length else None
            except ValueError:
                size = None
            resources.append(WebDavResource(name=path.rsplit("/", 1)[-1], is_dir=is_dir, size=size))
        return resources

    async def read(self, name: str) -> bytes:
        """Download a small file completely."""
        _, body = await self._simple("GET", self.url(name))
        return body

    async def write(self, name: str, data: bytes) -> None:
        """Upload a small file."""
        await self._simple("PUT", self.url(name), data=data)

    async def delete(self, name: str) -> None:
        """Delete a file. Raises WebDavNotFoundError if it does not exist."""
        await self._simple("DELETE", self.url(name))

    async def move(self, source: str, destination: str) -> None:
        """Rename a file, replacing the destination."""
        await self._simple(
            "MOVE",
            self.url(source),
            headers={"Destination": self.url(destination), "Overwrite": "T"},
        )

    async def upload(
        self,
        name: str,
        stream: AsyncIterator[bytes],
        size: int,
        on_progress: Callable[[int], None],
    ) -> None:
        """Stream a large file to the server with a fixed Content-Length.

        Raises ``WebDavUploadIncompleteError`` if the source delivers more or
        fewer than ``size`` bytes; the server then never sees a complete
        request, so a truncated file is not accepted as finished.
        """
        sent = 0
        problem: str | None = None

        async def counting() -> AsyncIterator[bytes]:
            nonlocal sent, problem
            try:
                async for chunk in stream:
                    if sent + len(chunk) > size:
                        problem = f"the backup is larger than the expected {size} bytes"
                        raise WebDavUploadIncompleteError(problem)
                    sent += len(chunk)
                    yield chunk
                    on_progress(sent)
            except WebDavUploadIncompleteError:
                raise
            except Exception as err:
                problem = f"reading the backup failed: {err}"
                # Not re-raised as is: aiohttp 3.13 treats an OSError from the
                # body as a connection problem and then waits for the read
                # timeout instead of failing the request.
                raise WebDavUploadIncompleteError(problem) from err
            if sent != size:
                problem = f"the backup ended after {sent} of {size} bytes"
                # Abort the request: the server is still waiting for the rest
                raise WebDavUploadIncompleteError(problem)

        try:
            async with (
                self._slot(),
                self._session.put(
                    self.url(name),
                    data=counting(),
                    headers={**self._auth_header, "Content-Length": str(size)},
                    timeout=TRANSFER_TIMEOUT,
                ) as resp,
            ):
                await resp.read()
                if problem is None:
                    self._raise_for_status(resp, "Upload")
        except WebDavError:
            if problem is None:
                raise
        except TimeoutError as err:
            raise WebDavConnectionError("Upload timed out") from err
        except Exception as err:
            if problem is None:
                if isinstance(err, aiohttp.ClientError):
                    raise WebDavConnectionError(f"Upload failed: {err}") from err
                raise
        if problem is not None:
            raise WebDavUploadIncompleteError(f"Upload of {name} stopped: {problem}")

    async def download(self, name: str) -> AsyncIterator[bytes]:
        """Open a download; errors for the first response are raised right away.

        The returned iterator holds a request slot until it is exhausted,
        closed, or garbage collected.
        """
        slot = self._slot()
        await slot.__aenter__()
        try:
            resp = await self._session.get(
                self.url(name), headers=self._auth_header, timeout=TRANSFER_TIMEOUT
            )
        except BaseException as err:
            await slot.__aexit__(None, None, None)
            if isinstance(err, TimeoutError):
                raise WebDavConnectionError("Download timed out") from err
            if isinstance(err, aiohttp.ClientError):
                raise WebDavConnectionError(f"Download failed: {err}") from err
            raise
        try:
            self._raise_for_status(resp, "Download")
        except WebDavError:
            resp.release()
            await slot.__aexit__(None, None, None)
            raise

        async def iterate() -> AsyncIterator[bytes]:
            try:
                # Primed below: once started, asyncio closes the generator
                # (running this ``finally``) even if nobody reads it to the end.
                yield b""
                async for chunk in resp.content.iter_chunked(CHUNK_SIZE):
                    yield chunk
            except TimeoutError as err:
                raise WebDavConnectionError("Download timed out") from err
            except aiohttp.ClientError as err:
                raise WebDavConnectionError(f"Download failed: {err}") from err
            finally:
                resp.release()
                await slot.__aexit__(None, None, None)

        body = iterate()
        await anext(body)
        return body
