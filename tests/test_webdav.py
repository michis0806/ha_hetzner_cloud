"""Tests for the WebDAV client against an in-process server on 127.0.0.1."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator

import aiohttp
import pytest

from custom_components.hetzner_cloud import webdav
from custom_components.hetzner_cloud.webdav import (
    InvalidServerError,
    WebDavAuthError,
    WebDavClient,
    WebDavConnectionError,
    WebDavError,
    WebDavInsufficientStorageError,
    WebDavNotFoundError,
    WebDavResource,
    WebDavUploadIncompleteError,
    base_url_for,
    server_key_for,
)

from .webdav_server import PASSWORD, USERNAME, FakeWebDavServer

MB = 1024 * 1024


@pytest.fixture
async def session() -> AsyncIterator[aiohttp.ClientSession]:
    """A plain client session (these tests do not need Home Assistant)."""
    async with aiohttp.ClientSession() as client_session:
        yield client_session


def make_client(
    session: aiohttp.ClientSession,
    dav: FakeWebDavServer,
    directory: str = "backups",
    password: str = PASSWORD,
) -> WebDavClient:
    return WebDavClient(session, dav.url, USERNAME, password, directory)


async def chunks(*parts: bytes) -> AsyncIterator[bytes]:
    """A source that gives the event loop a turn between chunks, like a file read does."""
    for part in parts:
        await asyncio.sleep(0)
        yield part


# URLs


@pytest.mark.parametrize(
    ("server", "expected"),
    [
        ("u1.your-storagebox.de", "https://u1.your-storagebox.de"),
        ("  u1.your-storagebox.de/ ", "https://u1.your-storagebox.de"),
        ("https://dav.example.net/base/", "https://dav.example.net/base"),
        ("HTTPS://dav.example.net:8443", "HTTPS://dav.example.net:8443"),
    ],
)
def test_base_url_for(server: str, expected: str) -> None:
    assert base_url_for(server) == expected


@pytest.mark.parametrize(
    "server",
    [
        "http://dav.example.net",
        "ftp://dav.example.net",
        "https://user:secret@dav.example.net",
        "user@dav.example.net",
        "https://dav.example.net/?x=1",
        "https://dav.example.net/#frag",
        "dav.example.net?x",
        "https://",
        "https://dav.example.net:99999",
        "https://dav example.net",
        "",
    ],
)
def test_base_url_for_rejects_unsafe_addresses(server: str) -> None:
    with pytest.raises(InvalidServerError):
        base_url_for(server)


def test_server_key_ignores_path_and_case() -> None:
    assert server_key_for("https://DAV.example.net:8443/base") == "https://dav.example.net:8443"
    client = WebDavClient(None, "https://h.example/x", "u", "p", "d")  # type: ignore[arg-type]
    assert client.server_key == "https://h.example"


@pytest.mark.parametrize(
    ("directory", "name", "expected"),
    [
        ("", "", "https://h.example/"),
        ("", "a.tar", "https://h.example/a.tar"),
        ("backups", "", "https://h.example/backups/"),
        ("/a//b/", "x.tar", "https://h.example/a/b/x.tar"),
        ("my backups", "ha ü.tar", "https://h.example/my%20backups/ha%20%C3%BC.tar"),
        ("a#b", "c?d.tar", "https://h.example/a%23b/c%3Fd.tar"),
    ],
)
def test_url_building(directory: str, name: str, expected: str) -> None:
    client = WebDavClient(None, "https://h.example/", "u", "p", directory)  # type: ignore[arg-type]
    assert client.url(name) == expected


# Requests


async def test_check_and_credentials(session: aiohttp.ClientSession, dav: FakeWebDavServer) -> None:
    dav.dirs.add("backups")
    await make_client(session, dav).check()
    with pytest.raises(WebDavAuthError) as err:
        await make_client(session, dav, password="wrong").check()
    assert err.value.status == 401


async def test_check_distinguishes_missing_directory_forbidden_and_server_errors(
    session: aiohttp.ClientSession, dav: FakeWebDavServer
) -> None:
    client = make_client(session, dav)
    with pytest.raises(WebDavNotFoundError):
        await client.check()
    dav.dirs.add("backups")
    dav.status_for["PROPFIND"] = 403
    with pytest.raises(WebDavAuthError):
        await client.check()
    dav.status_for["PROPFIND"] = 500
    with pytest.raises(WebDavConnectionError):
        await client.check()
    dav.status_for["PROPFIND"] = 409
    with pytest.raises(WebDavError) as err:
        await client.check()
    assert type(err.value) is WebDavError and err.value.status == 409


async def test_ensure_directory_creates_parents_and_is_idempotent(
    session: aiohttp.ClientSession, dav: FakeWebDavServer
) -> None:
    client = make_client(session, dav, "ha/backups/main")
    await client.ensure_directory()
    assert {"ha", "ha/backups", "ha/backups/main"} <= dav.dirs
    assert dav.paths("MKCOL") == ["ha", "ha/backups", "ha/backups/main"]
    await client.ensure_directory()  # 405: exists
    await make_client(session, dav, "").ensure_directory()
    assert len(dav.paths("MKCOL")) == 6  # nothing for an empty directory


async def test_ensure_directory_failures(
    session: aiohttp.ClientSession, dav: FakeWebDavServer
) -> None:
    with pytest.raises(WebDavAuthError):
        await make_client(session, dav, "a", password="wrong").ensure_directory()
    dav.status_for["MKCOL"] = 507
    with pytest.raises(WebDavInsufficientStorageError):
        await make_client(session, dav, "a").ensure_directory()


async def test_file_roundtrip_with_odd_names(
    session: aiohttp.ClientSession, dav: FakeWebDavServer
) -> None:
    client = make_client(session, dav, "my backups")
    await client.ensure_directory()
    await client.write("ha ü #1.metadata.json", b'{"a": 1}')
    assert "my backups/ha ü #1.metadata.json" in dav.files
    assert await client.read("ha ü #1.metadata.json") == b'{"a": 1}'
    await client.move("ha ü #1.metadata.json", "renamed.json")
    assert (
        "my backups/renamed.json" in dav.files
        and "my backups/ha ü #1.metadata.json" not in dav.files
    )
    await client.delete("renamed.json")
    assert not dav.files
    with pytest.raises(WebDavNotFoundError):
        await client.read("renamed.json")
    with pytest.raises(WebDavNotFoundError):
        await client.delete("renamed.json")
    with pytest.raises(WebDavNotFoundError):
        await client.move("nothing", "else")


async def test_move_overwrites_the_destination(
    session: aiohttp.ClientSession, dav: FakeWebDavServer
) -> None:
    client = make_client(session, dav)
    await client.ensure_directory()
    await client.write("a", b"new")
    await client.write("b", b"old")
    await client.move("a", "b")
    assert dav.files == {"backups/b": b"new"}


async def test_write_into_missing_directory_is_a_plain_error(
    session: aiohttp.ClientSession, dav: FakeWebDavServer
) -> None:
    with pytest.raises(WebDavError) as err:
        await make_client(session, dav, "missing").write("a", b"x")
    assert err.value.status == 409 and not isinstance(
        err.value, WebDavAuthError | WebDavNotFoundError | WebDavConnectionError
    )


async def test_list_returns_files_and_directories_without_the_collection_itself(
    session: aiohttp.ClientSession, dav: FakeWebDavServer
) -> None:
    client = make_client(session, dav, "ha/backups")
    await client.ensure_directory()
    dav.dirs.add("ha/backups/sub dir")
    await client.write("one.tar", b"12345")
    await client.write("two ü.metadata.json", b"{}")
    await client.write("deep.txt", b"")
    resources = await client.list()
    assert sorted(resources, key=lambda r: r.name) == [
        WebDavResource("deep.txt", False, 0),
        WebDavResource("one.tar", False, 5),
        WebDavResource("sub dir", True, None),
        WebDavResource("two ü.metadata.json", False, 2),
    ]


async def test_list_empty_and_missing_directory(
    session: aiohttp.ClientSession, dav: FakeWebDavServer
) -> None:
    client = make_client(session, dav)
    with pytest.raises(WebDavNotFoundError):
        await client.list()
    await client.ensure_directory()
    assert await client.list() == []


def test_multistatus_parsing_is_tolerant() -> None:
    client = WebDavClient(None, "https://h.example", "u", "p", "d")  # type: ignore[arg-type]
    body = b"""<?xml version="1.0"?>
    <D:multistatus xmlns:D="DAV:">
      <D:response><D:href>/d/</D:href><D:propstat><D:prop><D:resourcetype><D:collection/></D:resourcetype></D:prop></D:propstat></D:response>
      <D:response><D:href>https://h.example/d/a%20b.tar</D:href><D:propstat><D:prop><D:resourcetype/><D:getcontentlength>12</D:getcontentlength></D:prop></D:propstat></D:response>
      <D:response><D:href>/d/bad-length</D:href><D:propstat><D:prop><D:getcontentlength>many</D:getcontentlength></D:prop></D:propstat></D:response>
      <D:response><D:propstat/></D:response>
      <D:response><D:href></D:href></D:response>
      <D:response><D:href>/d/folder/</D:href><D:propstat><D:prop><D:resourcetype><D:collection/></D:resourcetype></D:prop></D:propstat></D:response>
    </D:multistatus>"""
    assert client._parse_multistatus(body) == [
        WebDavResource("a b.tar", False, 12),
        WebDavResource("bad-length", False, None),
        WebDavResource("folder", True, None),
    ]
    with pytest.raises(WebDavError, match="Invalid PROPFIND"):
        client._parse_multistatus(b"<not xml")


# Streaming


async def test_upload_reports_progress_and_stores_the_stream(
    session: aiohttp.ClientSession, dav: FakeWebDavServer
) -> None:
    client = make_client(session, dav)
    await client.ensure_directory()
    progress: list[int] = []
    await client.upload("a.tar", chunks(b"a" * 100, b"b" * 50, b"c" * 7), 157, progress.append)
    assert dav.files["backups/a.tar"] == b"a" * 100 + b"b" * 50 + b"c" * 7
    assert progress == [100, 150, 157]


async def test_upload_sends_content_length_not_chunked(
    session: aiohttp.ClientSession, dav: FakeWebDavServer
) -> None:
    client = make_client(session, dav)
    await client.ensure_directory()
    seen: list[dict[str, str]] = []
    original = dav._do_put

    async def spy(request, path):  # type: ignore[no-untyped-def]
        seen.append(dict(request.headers))
        return await original(request, path)

    dav._do_put = spy  # type: ignore[method-assign]
    await client.upload("a.tar", chunks(b"x" * 10), 10, lambda _: None)
    assert seen[0]["Content-Length"] == "10" and "Transfer-Encoding" not in seen[0]
    assert seen[0]["Authorization"].startswith("Basic ")


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (401, WebDavAuthError),
        (403, WebDavAuthError),
        (404, WebDavNotFoundError),
        (500, WebDavConnectionError),
        (503, WebDavConnectionError),
        (507, WebDavInsufficientStorageError),
    ],
)
async def test_upload_error_statuses(
    session: aiohttp.ClientSession, dav: FakeWebDavServer, status: int, error: type[WebDavError]
) -> None:
    dav.status_for["PUT"] = status
    with pytest.raises(error) as err:
        await make_client(session, dav).upload("a.tar", chunks(b"x"), 1, lambda _: None)
    assert err.value.status == status


async def test_upload_wrong_password_is_an_auth_error(
    session: aiohttp.ClientSession, dav: FakeWebDavServer
) -> None:
    with pytest.raises(WebDavAuthError):
        await make_client(session, dav, password="nope").upload(
            "a.tar", chunks(b"x"), 1, lambda _: None
        )


async def test_interrupted_upload_is_a_connection_error(
    session: aiohttp.ClientSession, dav: FakeWebDavServer, short_transfer_timeout: None
) -> None:
    client = make_client(session, dav)
    await client.ensure_directory()
    dav.abort_put_after = 256 * 1024
    with pytest.raises(WebDavConnectionError):
        await client.upload("a.tar", chunks(*[b"x" * 65536] * 40), 40 * 65536, lambda _: None)
    assert "backups/a.tar" not in dav.files


async def test_failing_source_stream_leaves_nothing_behind(
    session: aiohttp.ClientSession, dav: FakeWebDavServer, short_transfer_timeout: None
) -> None:
    client = make_client(session, dav)
    await client.ensure_directory()

    async def broken() -> AsyncIterator[bytes]:
        await asyncio.sleep(0)
        yield b"x" * 1000
        raise OSError("disk went away")

    with pytest.raises(Exception):  # noqa: B017 - the exact type depends on aiohttp
        await client.upload("a.tar", broken(), 5000, lambda _: None)
    assert "backups/a.tar" not in dav.files


async def test_download_streams_in_chunks(
    session: aiohttp.ClientSession, dav: FakeWebDavServer
) -> None:
    client = make_client(session, dav)
    await client.ensure_directory()
    payload = os.urandom(3 * MB + 17)
    dav.files["backups/big.tar"] = payload
    stream = await client.download("big.tar")
    parts = [part async for part in stream]
    assert b"".join(parts) == payload
    assert len(parts) > 1 and max(len(p) for p in parts) <= webdav.CHUNK_SIZE


@pytest.mark.parametrize(
    ("status", "error"),
    [(404, WebDavNotFoundError), (401, WebDavAuthError), (500, WebDavConnectionError)],
)
async def test_download_errors_are_raised_before_streaming(
    session: aiohttp.ClientSession, dav: FakeWebDavServer, status: int, error: type[WebDavError]
) -> None:
    client = make_client(session, dav)
    if status == 404:
        pass
    else:
        dav.status_for["GET"] = status
    with pytest.raises(error):
        await client.download("missing.tar")


async def test_interrupted_download_is_a_connection_error(
    session: aiohttp.ClientSession, dav: FakeWebDavServer
) -> None:
    client = make_client(session, dav)
    dav.files["backups/big.tar"] = os.urandom(2 * MB)
    dav.fail_get_after = 512 * 1024
    stream = await client.download("big.tar")
    with pytest.raises(WebDavConnectionError):
        async for _ in stream:
            pass


# Transport problems


async def test_connection_refused_in_every_operation(
    session: aiohttp.ClientSession, dav: FakeWebDavServer
) -> None:
    client = make_client(session, dav)
    await dav.stop()
    for call in (
        client.check(),
        client.list(),
        client.read("a"),
        client.write("a", b""),
        client.delete("a"),
        client.move("a", "b"),
        client.ensure_directory(),
        client.upload("a", chunks(b"x"), 1, lambda _: None),
        client.download("a"),
    ):
        with pytest.raises(WebDavConnectionError):
            await call


async def test_request_timeout_becomes_a_connection_error(
    session: aiohttp.ClientSession, dav: FakeWebDavServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(webdav, "REQUEST_TIMEOUT", aiohttp.ClientTimeout(total=0.2))
    dav.stall = True
    with pytest.raises(WebDavConnectionError, match="timed out"):
        await make_client(session, dav).check()


async def test_transfer_timeouts_become_connection_errors(
    session: aiohttp.ClientSession, dav: FakeWebDavServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(webdav, "TRANSFER_TIMEOUT", aiohttp.ClientTimeout(total=0.2))
    dav.stall = True
    client = make_client(session, dav)
    with pytest.raises(WebDavConnectionError, match="Upload timed out"):
        await client.upload("a.tar", chunks(b"x"), 1, lambda _: None)
    with pytest.raises(WebDavConnectionError, match="Download timed out"):
        await client.download("a.tar")


async def test_download_that_stalls_midway_times_out(
    session: aiohttp.ClientSession, dav: FakeWebDavServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(webdav, "TRANSFER_TIMEOUT", aiohttp.ClientTimeout(total=30, sock_read=0.3))
    dav.files["backups/big.tar"] = os.urandom(2 * MB)
    dav.stall_get_after = 512 * 1024
    stream = await make_client(session, dav).download("big.tar")
    with pytest.raises(WebDavConnectionError, match="timed out"):
        async for _ in stream:
            pass


# Exists


async def test_exists(session: aiohttp.ClientSession, dav: FakeWebDavServer) -> None:
    client = make_client(session, dav)
    await client.ensure_directory()
    assert await client.exists("a.tar") is False
    await client.write("a.tar", b"x")
    assert await client.exists("a.tar") is True
    dav.status_for["PROPFIND"] = 500
    with pytest.raises(WebDavConnectionError):
        await client.exists("a.tar")


# The announced size must match what is sent


@pytest.mark.parametrize(
    ("parts", "size", "message"),
    [
        ([b"x" * 5], 10, "ended after 5 of 10 bytes"),
        ([b"x" * 5, b"y" * 10], 10, "larger than the expected 10 bytes"),
        ([b"x" * 65536] * 4, 1024 * 1024, "ended after 262144 of 1048576 bytes"),
    ],
)
async def test_upload_fails_if_the_source_size_differs(
    session: aiohttp.ClientSession,
    dav: FakeWebDavServer,
    parts: list[bytes],
    size: int,
    message: str,
) -> None:
    client = make_client(session, dav)
    await client.ensure_directory()
    async with asyncio.timeout(10):  # fails at once, no read timeout involved
        with pytest.raises(WebDavUploadIncompleteError, match=message):
            await client.upload("a.tar", chunks(*parts), size, lambda _: None)
    assert "backups/a.tar" not in dav.files


async def test_source_errors_fail_the_upload_at_once(
    session: aiohttp.ClientSession, dav: FakeWebDavServer
) -> None:
    """An OSError from the source must not be mistaken for a broken connection."""
    client = make_client(session, dav)
    await client.ensure_directory()

    async def broken() -> AsyncIterator[bytes]:
        await asyncio.sleep(0)
        yield b"x" * 1000
        raise OSError("disk went away")

    async with asyncio.timeout(10):
        with pytest.raises(WebDavUploadIncompleteError, match="disk went away"):
            await client.upload("a.tar", broken(), 5000, lambda _: None)
    assert "backups/a.tar" not in dav.files


async def test_exact_size_upload_succeeds(
    session: aiohttp.ClientSession, dav: FakeWebDavServer
) -> None:
    client = make_client(session, dav)
    await client.ensure_directory()
    await client.upload("a.tar", chunks(b"abc", b"de"), 5, lambda _: None)
    assert dav.files["backups/a.tar"] == b"abcde"


# Connection limit


async def test_requests_respect_the_connection_limit(
    session: aiohttp.ClientSession, dav: FakeWebDavServer
) -> None:
    limit = asyncio.Semaphore(2)
    client = WebDavClient(session, dav.url, USERNAME, PASSWORD, "backups", limit=limit)
    await client.ensure_directory()
    for index in range(6):
        await client.write(f"{index}.json", b"x" * 10)
    running = peak = 0
    original = dav._do_get

    async def slow_get(request, path):  # type: ignore[no-untyped-def]
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.02)
        running -= 1
        return await original(request, path)

    dav._do_get = slow_get  # type: ignore[method-assign]
    await asyncio.gather(*(client.read(f"{index}.json") for index in range(6)))
    assert peak == 2 and limit._value == 2


async def test_download_holds_a_slot_until_it_is_finished_or_closed(
    session: aiohttp.ClientSession, dav: FakeWebDavServer
) -> None:
    limit = asyncio.Semaphore(2)
    client = WebDavClient(session, dav.url, USERNAME, PASSWORD, "backups", limit=limit)
    await client.ensure_directory()
    await client.write("a.tar", b"x" * (3 * MB))

    stream = await client.download("a.tar")
    assert limit._value == 1
    assert len(b"".join([chunk async for chunk in stream])) == 3 * MB
    assert limit._value == 2

    stream = await client.download("a.tar")
    await anext(stream)
    await stream.aclose()  # type: ignore[attr-defined]
    assert limit._value == 2

    # opened but never read: released when the iterator is garbage collected
    stream = await client.download("a.tar")
    assert limit._value == 1
    del stream
    await asyncio.sleep(0.05)
    assert limit._value == 2

    with pytest.raises(WebDavNotFoundError):
        await client.download("missing.tar")
    assert limit._value == 2
