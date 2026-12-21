"""Tests for the WebDAV backup agent against an in-process WebDAV server."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from collections.abc import AsyncIterator, Callable, Coroutine
from types import MappingProxyType
from typing import Any

import pytest
from aiohttp import web
from homeassistant.components.backup import AgentBackup, BackupAgentError, BackupNotFound
from homeassistant.components.backup.agent import BackupAgentUnreachableError
from homeassistant.config_entries import ConfigEntryDisabler, ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hetzner_cloud import backup as backup_module
from custom_components.hetzner_cloud.backup import (
    HetznerStorageBoxBackupAgent,
    async_get_backup_agents,
    async_register_backup_agents_listener,
)
from custom_components.hetzner_cloud.backup_target import DATA_BACKUP_AGENT_LISTENERS
from custom_components.hetzner_cloud.const import DOMAIN
from custom_components.hetzner_cloud.webdav import WebDavResource

from .const import BOX_ID
from .webdav_server import PASSWORD, USERNAME, FakeWebDavServer

MB = 1024 * 1024
DIRECTORY = "ha/backups"
STEM = "Test_backup_2026-01-01_00.00_00000000"


def subentry_data(
    server: str, *, password: str = PASSWORD, directory: str = DIRECTORY, method: str = "webdav"
) -> dict[str, Any]:
    return {
        "storage_box_id": BOX_ID,
        "method": method,
        "managed": False,
        "subaccount_id": None,
        "server": server,
        "username": USERNAME,
        "password": password,
        "directory": directory,
        "share": USERNAME,
    }


def make_agent(
    hass: HomeAssistant, dav: FakeWebDavServer, **kwargs: Any
) -> HetznerStorageBoxBackupAgent:
    subentry = ConfigSubentry(
        data=MappingProxyType(subentry_data(dav.url, **kwargs)),
        subentry_type="backup_target",
        title="backup-box (WebDAV)",
        unique_id=f"storage_box_{BOX_ID}",
    )
    return HetznerStorageBoxBackupAgent(hass, MockConfigEntry(domain=DOMAIN, data={}), subentry)


def make_backup(size: int, backup_id: str = "abc123", name: str = "Test backup") -> AgentBackup:
    return AgentBackup(
        addons=[],
        backup_id=backup_id,
        date="2026-01-01T00:00:00+00:00",
        database_included=True,
        extra_metadata={},
        folders=[],
        homeassistant_included=True,
        homeassistant_version="2026.6.0",
        name=name,
        protected=True,
        size=size,
    )


def stream_of(*parts: bytes) -> Callable[[], Coroutine[Any, Any, AsyncIterator[bytes]]]:
    async def open_stream() -> AsyncIterator[bytes]:
        async def generate() -> AsyncIterator[bytes]:
            for part in parts:
                await asyncio.sleep(0)
                yield part

        return generate()

    return open_stream


async def upload(
    agent: HetznerStorageBoxBackupAgent,
    backup: AgentBackup,
    data: bytes,
    progress: list[int] | None = None,
) -> None:
    await agent.async_upload_backup(
        open_stream=stream_of(data),
        backup=backup,
        on_progress=lambda *, bytes_uploaded, **_: (
            progress.append(bytes_uploaded) if progress is not None else None
        ),
    )


async def download(agent: HetznerStorageBoxBackupAgent, backup_id: str) -> bytes:
    return b"".join([chunk async for chunk in await agent.async_download_backup(backup_id)])


def put_backup(
    dav: FakeWebDavServer, backup: AgentBackup, data: bytes = b"data", directory: str = DIRECTORY
) -> None:
    """Place a finished backup (tar plus metadata) on the server."""
    parts = directory.split("/")
    for index in range(1, len(parts) + 1):
        dav.dirs.add("/".join(parts[:index]))
    stem = (
        f"{directory}/{STEM}" if backup.backup_id == "abc123" else f"{directory}/{backup.backup_id}"
    )
    dav.files[f"{stem}.tar"] = data
    dav.files[f"{stem}.metadata.json"] = json.dumps(backup.as_dict()).encode()


# Identity


async def test_agent_identity(hass: HomeAssistant, dav: FakeWebDavServer) -> None:
    agent = make_agent(hass, dav)
    assert agent.domain == DOMAIN and agent.name == "backup-box (WebDAV)"
    assert agent.agent_id == f"{DOMAIN}.{agent.unique_id}"


async def test_agents_are_created_for_webdav_targets_of_enabled_entries(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    def target(method: str, box: int) -> ConfigSubentry:
        return ConfigSubentry(
            data=MappingProxyType(
                {**subentry_data("h.example", method=method), "storage_box_id": box}
            ),
            subentry_type="backup_target",
            title=f"{method}",
            unique_id=f"storage_box_{box}",
        )

    web, smb = target("webdav", 1), target("smb", 2)
    other = ConfigSubentry(
        data=MappingProxyType({"method": "webdav"}), subentry_type="other", title="x", unique_id="x"
    )
    for subentry in (web, smb, other):
        hass.config_entries.async_add_subentry(init_integration, subentry)
    agents = await async_get_backup_agents(hass)
    assert [agent.unique_id for agent in agents] == [web.subentry_id]
    # WebDAV needs no Hetzner API: an entry that is not loaded keeps its agents
    await hass.config_entries.async_unload(init_integration.entry_id)
    assert [agent.unique_id for agent in await async_get_backup_agents(hass)] == [web.subentry_id]
    # a disabled entry provides none
    await hass.config_entries.async_set_disabled_by(
        init_integration.entry_id, ConfigEntryDisabler.USER
    )
    assert await async_get_backup_agents(hass) == []


async def test_listener_registration(hass: HomeAssistant) -> None:
    calls: list[int] = []
    first = async_register_backup_agents_listener(hass, listener=lambda: calls.append(1))
    second = async_register_backup_agents_listener(hass, listener=lambda: calls.append(2))
    assert len(hass.data[DATA_BACKUP_AGENT_LISTENERS]) == 2
    first()
    assert len(hass.data[DATA_BACKUP_AGENT_LISTENERS]) == 1
    second()
    assert DATA_BACKUP_AGENT_LISTENERS not in hass.data


# Round trip


async def test_roundtrip(hass: HomeAssistant, dav: FakeWebDavServer) -> None:
    agent = make_agent(hass, dav)
    backup = make_backup(11)
    progress: list[int] = []
    await upload(agent, backup, b"hello world", progress)
    assert progress == [11]
    # layout is compatible with the core WebDAV integration: name.tar + name.metadata.json
    assert sorted(dav.files) == [f"{DIRECTORY}/{STEM}.metadata.json", f"{DIRECTORY}/{STEM}.tar"]
    assert json.loads(dav.files[f"{DIRECTORY}/{STEM}.metadata.json"]) == backup.as_dict()
    assert dav.files[f"{DIRECTORY}/{STEM}.tar"] == b"hello world"
    # data goes to a temporary name first, is renamed, and the metadata comes last
    assert dav.methods()[-3:] == ["PUT", "MOVE", "PUT"]
    puts = dav.paths("PUT")
    assert puts == [f"{DIRECTORY}/{STEM}.tar.part", f"{DIRECTORY}/{STEM}.metadata.json"]

    assert await agent.async_list_backups() == [backup]
    assert await agent.async_get_backup("abc123") == backup
    assert await download(agent, "abc123") == b"hello world"

    await agent.async_delete_backup("abc123")
    assert dav.files == {}
    assert await agent.async_list_backups() == []
    for call in (
        agent.async_get_backup("abc123"),
        agent.async_download_backup("abc123"),
        agent.async_delete_backup("abc123"),
    ):
        with pytest.raises(BackupNotFound):
            await call


async def test_large_upload_is_streamed_with_progress(
    hass: HomeAssistant, dav: FakeWebDavServer
) -> None:
    agent = make_agent(hass, dav)
    count, size = 40, 40 * MB
    chunk = os.urandom(MB)
    sent = hashlib.sha256()
    for _ in range(count):
        sent.update(chunk)

    async def open_stream() -> AsyncIterator[bytes]:
        async def generate() -> AsyncIterator[bytes]:
            for _ in range(count):
                await asyncio.sleep(0)
                yield chunk

        return generate()

    progress: list[int] = []
    await agent.async_upload_backup(
        open_stream=open_stream,
        backup=make_backup(size),
        on_progress=lambda *, bytes_uploaded, **_: progress.append(bytes_uploaded),
    )
    assert len(progress) == count
    assert progress == sorted(progress) and len(set(progress)) == count
    assert progress[0] == MB and progress[-1] == size
    assert len(dav.files[f"{DIRECTORY}/{STEM}.tar"]) == size
    assert hashlib.sha256(dav.files[f"{DIRECTORY}/{STEM}.tar"]).digest() == sent.digest()
    assert not [name for name in dav.files if name.endswith(".part")]
    # and back again, intact
    received = hashlib.sha256()
    total = 0
    async for part in await agent.async_download_backup("abc123"):
        received.update(part)
        total += len(part)
    assert total == size and received.digest() == sent.digest()


# Partial and failed uploads


async def test_interrupted_upload_is_never_listed_and_cleans_up(
    hass: HomeAssistant, dav: FakeWebDavServer, short_transfer_timeout: None
) -> None:
    agent = make_agent(hass, dav)
    dav.abort_put_after = 64 * 1024
    with pytest.raises(BackupAgentUnreachableError):
        await upload(agent, make_backup(MB), b"x" * MB)
    dav.abort_put_after = None
    assert not [name for name in dav.files if name.endswith(".metadata.json")]
    assert await agent.async_list_backups() == []
    assert not [name for name in dav.files if name.endswith(".part")]


async def test_source_stream_failure_leaves_no_backup(
    hass: HomeAssistant, dav: FakeWebDavServer, short_transfer_timeout: None
) -> None:
    agent = make_agent(hass, dav)

    async def open_stream() -> AsyncIterator[bytes]:
        async def generate() -> AsyncIterator[bytes]:
            await asyncio.sleep(0)
            yield b"x" * 1000
            raise OSError("source vanished")

        return generate()

    with pytest.raises(Exception):  # noqa: B017 - raised by aiohttp, wrapping the source error
        await agent.async_upload_backup(
            open_stream=open_stream, backup=make_backup(5000), on_progress=lambda **_: None
        )
    assert not [name for name in dav.files if name.endswith(".metadata.json")]
    assert await agent.async_list_backups() == []


async def test_move_failure_other_than_unsupported_cleans_up_and_raises(
    hass: HomeAssistant, dav: FakeWebDavServer
) -> None:
    agent = make_agent(hass, dav)
    dav.status_for["MOVE"] = 500
    with pytest.raises(BackupAgentUnreachableError):
        await upload(agent, make_backup(4), b"data")
    assert not dav.files or not [n for n in dav.files if n.endswith(".metadata.json")]
    assert not [n for n in dav.files if n.endswith(".part")]
    assert not backup_module._MOVE_UNSUPPORTED_SERVERS


@pytest.mark.parametrize("status", [405, 501])
async def test_move_unsupported_falls_back_to_direct_upload_and_remembers(
    hass: HomeAssistant, dav: FakeWebDavServer, status: int
) -> None:
    agent = make_agent(hass, dav)
    dav.status_for["MOVE"] = status
    opened: list[int] = []

    def counting_stream(*parts: bytes) -> Callable[[], Coroutine[Any, Any, AsyncIterator[bytes]]]:
        inner = stream_of(*parts)

        async def open_stream() -> AsyncIterator[bytes]:
            opened.append(1)
            return await inner()

        return open_stream

    await agent.async_upload_backup(
        open_stream=counting_stream(b"abcd"), backup=make_backup(4), on_progress=lambda **_: None
    )
    assert len(opened) == 2, "the stream is opened again for the direct upload"
    assert dav.files[f"{DIRECTORY}/{STEM}.tar"] == b"abcd"
    assert not [n for n in dav.files if n.endswith(".part")]
    assert dav.paths("PUT")[-1].endswith(".metadata.json"), "metadata is written last"
    # remembered per server (scheme, host and port), not per directory
    assert backup_module._MOVE_UNSUPPORTED_SERVERS == {dav.url}

    # the next upload does not even try MOVE
    moves = len(dav.paths("MOVE"))
    await agent.async_upload_backup(
        open_stream=counting_stream(b"efgh"),
        backup=make_backup(4, "second", name="Second backup"),
        on_progress=lambda **_: None,
    )
    assert len(dav.paths("MOVE")) == moves
    assert len(opened) == 3


async def test_direct_upload_failure_removes_the_partial_file(
    hass: HomeAssistant, dav: FakeWebDavServer, short_transfer_timeout: None
) -> None:
    agent = make_agent(hass, dav)
    backup_module._MOVE_UNSUPPORTED_SERVERS.add(dav.url)  # MOVE is known not to work here
    dav.abort_put_after = 1
    with pytest.raises(BackupAgentUnreachableError):
        await upload(agent, make_backup(100), b"x" * 100)
    dav.abort_put_after = None
    assert not [n for n in dav.files if n.endswith(".metadata.json")]
    assert not [n for n in dav.files if n.endswith(".tar")]
    assert dav.paths("MOVE") == []


# Errors


async def test_bad_credentials_raise_agent_error_and_create_a_repair(
    hass: HomeAssistant, dav: FakeWebDavServer
) -> None:
    agent = make_agent(hass, dav, password="wrong")
    for call in (agent.async_list_backups(), agent.async_get_backup("x")):
        with pytest.raises(BackupAgentError) as err:
            await call
        assert not isinstance(err.value, BackupNotFound | BackupAgentUnreachableError)
        assert "credentials" in str(err.value)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"backup_auth_{agent.unique_id}")
    assert issue is not None and issue.translation_key == "backup_auth_failed"
    assert issue.translation_placeholders == {"name": "backup-box (WebDAV)"}
    with pytest.raises(BackupAgentError):
        await upload(agent, make_backup(1), b"x")
    with pytest.raises(BackupAgentError):
        await agent.async_download_backup("x")
    with pytest.raises(BackupAgentError):
        await agent.async_delete_backup("x")


async def test_unreachable_server(hass: HomeAssistant, dav: FakeWebDavServer) -> None:
    agent = make_agent(hass, dav)
    await dav.stop()
    with pytest.raises(BackupAgentUnreachableError):
        await agent.async_list_backups()
    with pytest.raises(BackupAgentUnreachableError):
        await upload(agent, make_backup(1), b"x")
    with pytest.raises(BackupAgentUnreachableError):
        await agent.async_download_backup("x")


async def test_server_errors_become_agent_errors(
    hass: HomeAssistant, dav: FakeWebDavServer
) -> None:
    put_backup(dav, make_backup(4))
    agent = make_agent(hass, dav)
    dav.status_for["PROPFIND"] = 409
    with pytest.raises(BackupAgentError, match="request failed") as err:
        await agent.async_list_backups()
    assert not isinstance(err.value, BackupAgentUnreachableError)
    dav.status_for["PROPFIND"] = 500
    with pytest.raises(BackupAgentUnreachableError):
        await agent.async_list_backups()


async def test_full_storage_box_is_not_reported_as_unreachable(
    hass: HomeAssistant, dav: FakeWebDavServer
) -> None:
    agent = make_agent(hass, dav)
    dav.status_for["PUT"] = 507
    with pytest.raises(BackupAgentError, match="Storage Box is full") as err:
        await upload(agent, make_backup(4), b"data")
    assert not isinstance(err.value, BackupAgentUnreachableError)
    assert not [n for n in dav.files if n.endswith((".part", ".tar", ".metadata.json"))]


async def test_download_interrupted_midway_is_translated(
    hass: HomeAssistant, dav: FakeWebDavServer
) -> None:
    put_backup(dav, make_backup(2 * MB), os.urandom(2 * MB))
    agent = make_agent(hass, dav)
    dav.fail_get_after = 512 * 1024
    stream = await agent.async_download_backup("abc123")
    with pytest.raises(BackupAgentUnreachableError):
        async for _ in stream:
            pass


async def test_download_of_backup_whose_tar_vanished(
    hass: HomeAssistant, dav: FakeWebDavServer
) -> None:
    put_backup(dav, make_backup(4))
    agent = make_agent(hass, dav)
    del dav.files[f"{DIRECTORY}/{STEM}.tar"]
    with pytest.raises(BackupNotFound):
        await agent.async_download_backup("abc123")


async def test_delete_tolerates_files_that_are_already_gone(
    hass: HomeAssistant, dav: FakeWebDavServer
) -> None:
    put_backup(dav, make_backup(4))
    agent = make_agent(hass, dav)
    await agent.async_list_backups()
    del dav.files[f"{DIRECTORY}/{STEM}.tar"]
    await agent.async_delete_backup("abc123")
    assert dav.files == {}


# Listing


async def test_listing_ignores_other_files_and_bad_metadata(
    hass: HomeAssistant, dav: FakeWebDavServer, caplog: pytest.LogCaptureFixture
) -> None:
    good = make_backup(4)
    put_backup(dav, good)
    dav.files[f"{DIRECTORY}/notes.txt"] = b"not a backup"
    dav.files[f"{DIRECTORY}/orphan.tar"] = b"no metadata"
    dav.files[f"{DIRECTORY}/broken.metadata.json"] = b"{not json"
    dav.files[f"{DIRECTORY}/partial.metadata.json"] = b'{"backup_id": "x"}'
    dav.files[f"{DIRECTORY}/list.metadata.json"] = b"[1, 2]"
    dav.dirs.add(f"{DIRECTORY}/folder.metadata.json")
    caplog.set_level(logging.WARNING)
    agent = make_agent(hass, dav)
    assert await agent.async_list_backups() == [good]
    assert caplog.text.count("Skipping invalid backup metadata file") == 3


async def test_metadata_that_vanishes_between_listing_and_reading_is_skipped(
    hass: HomeAssistant, dav: FakeWebDavServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    good = make_backup(4)
    put_backup(dav, good)
    agent = make_agent(hass, dav)
    original = agent._client.list

    async def list_with_ghost() -> list[WebDavResource]:
        return [*await original(), WebDavResource("ghost.metadata.json", False, 2)]

    monkeypatch.setattr(agent._client, "list", list_with_ghost)
    assert await agent.async_list_backups() == [good]


async def test_listing_missing_directory_is_empty(
    hass: HomeAssistant, dav: FakeWebDavServer
) -> None:
    assert await make_agent(hass, dav).async_list_backups() == []


async def test_listing_is_cached_and_invalidated_by_changes(
    hass: HomeAssistant, dav: FakeWebDavServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    put_backup(dav, make_backup(4))
    agent = make_agent(hass, dav)
    await agent.async_list_backups()
    await agent.async_get_backup("abc123")
    await agent.async_list_backups()
    assert len(dav.paths("PROPFIND")) == 1, "served from the cache"

    second = make_backup(4, "second", "Second")
    await upload(agent, second, b"data")
    assert {b.backup_id for b in await agent.async_list_backups()} == {"abc123", "second"}
    assert len(dav.paths("PROPFIND")) == 2

    await agent.async_delete_backup("second")
    assert {b.backup_id for b in await agent.async_list_backups()} == {"abc123"}

    # the cache also expires by itself
    count = len(dav.paths("PROPFIND"))
    await agent.async_list_backups()
    assert len(dav.paths("PROPFIND")) == count
    agent._cache_expires = 0.0
    await agent.async_list_backups()
    assert len(dav.paths("PROPFIND")) == count + 1


async def test_metadata_is_read_with_bounded_concurrency(
    hass: HomeAssistant, dav: FakeWebDavServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    for index in range(6):
        put_backup(dav, make_backup(4, f"id{index}", f"Backup {index}"))
    agent = make_agent(hass, dav)
    running = peak = 0
    original = agent._client.read

    async def tracked(name: str) -> bytes:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        try:
            await asyncio.sleep(0.01)
            return await original(name)
        finally:
            running -= 1

    monkeypatch.setattr(agent._client, "read", tracked)
    assert len(await agent.async_list_backups()) == 6
    assert peak == backup_module.METADATA_CONCURRENCY


async def test_repair_issue_is_not_created_for_other_errors(
    hass: HomeAssistant, dav: FakeWebDavServer
) -> None:
    agent = make_agent(hass, dav)
    dav.status_for["PROPFIND"] = 500
    with pytest.raises(BackupAgentError):
        await agent.async_list_backups()
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"backup_auth_{agent.unique_id}") is None


# Settings that cannot work


async def test_invalid_stored_server_surfaces_as_agent_error(hass: HomeAssistant) -> None:
    """No dav fixture here, so plain HTTP is refused like in production."""
    subentry = ConfigSubentry(
        data=MappingProxyType(subentry_data("http://dav.example.net")),
        subentry_type="backup_target",
        title="backup-box (WebDAV)",
        unique_id=f"storage_box_{BOX_ID}",
    )
    agent = HetznerStorageBoxBackupAgent(hass, MockConfigEntry(domain=DOMAIN, data={}), subentry)
    calls = (
        agent.async_list_backups(),
        agent.async_get_backup("abc123"),
        agent.async_delete_backup("abc123"),
        agent.async_download_backup("abc123"),
        upload(agent, make_backup(4), b"data"),
    )
    for call in calls:
        with pytest.raises(BackupAgentError, match="must use https") as err:
            await call
        assert not isinstance(err.value, BackupNotFound | BackupAgentUnreachableError)


async def test_agents_of_invalid_targets_do_not_break_the_others(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    for box, server in ((1, "http://dav.example.net"), (2, "u1.example.net")):
        hass.config_entries.async_add_subentry(
            init_integration,
            ConfigSubentry(
                data=MappingProxyType({**subentry_data(server), "storage_box_id": box}),
                subentry_type="backup_target",
                title=f"box {box}",
                unique_id=f"storage_box_{box}",
            ),
        )
    agents = await async_get_backup_agents(hass)
    assert sorted(agent.name for agent in agents) == ["box 1", "box 2"]


# Parallel requests and the listing cache


async def test_parallel_deletes_share_one_listing_and_stay_below_the_limit(
    hass: HomeAssistant, dav: FakeWebDavServer
) -> None:
    ids = [f"id{index}" for index in range(8)]
    for backup_id in ids:
        put_backup(dav, make_backup(4, backup_id, f"Backup {backup_id}"))
    agent = make_agent(hass, dav)
    running = peak = 0
    original = dav._do_delete

    async def slow_delete(request, path):  # type: ignore[no-untyped-def]
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        return await original(request, path)

    dav._do_delete = slow_delete  # type: ignore[method-assign]
    await asyncio.gather(*(agent.async_delete_backup(backup_id) for backup_id in ids))
    assert dav.paths("PROPFIND").count(DIRECTORY) == 1, "one listing for all callers"
    assert 1 < peak <= backup_module_limit() < 10
    assert not [name for name in dav.files if name.startswith(DIRECTORY)]
    # the deleted backups were removed from the cache, which is still valid
    assert await agent.async_list_backups() == []
    assert dav.paths("PROPFIND").count(DIRECTORY) == 1


def backup_module_limit() -> int:
    from custom_components.hetzner_cloud.backup_target import MAX_CONNECTIONS

    return MAX_CONNECTIONS


async def test_agents_for_the_same_account_share_the_connection_limit(
    hass: HomeAssistant, dav: FakeWebDavServer
) -> None:
    first, second = make_agent(hass, dav), make_agent(hass, dav)
    assert first.client._limit is second.client._limit
    other = make_agent(hass, dav, directory="other")
    assert other.client._limit is first.client._limit, "same account, other folder"


async def test_upload_updates_a_valid_cache_after_the_metadata_is_written(
    hass: HomeAssistant, dav: FakeWebDavServer
) -> None:
    put_backup(dav, make_backup(4))
    agent = make_agent(hass, dav)
    await agent.async_list_backups()
    second = make_backup(4, "second", "Second")
    await upload(agent, second, b"data")
    assert {b.backup_id for b in await agent.async_list_backups()} == {"abc123", "second"}
    assert dav.paths("PROPFIND").count(DIRECTORY) == 1
    assert await download(agent, "second") == b"data"


async def test_failed_upload_does_not_show_up_in_a_valid_cache(
    hass: HomeAssistant, dav: FakeWebDavServer
) -> None:
    agent = make_agent(hass, dav)
    await agent.async_list_backups()
    dav.status_for["PUT"] = 500
    with pytest.raises(BackupAgentUnreachableError):
        await upload(agent, make_backup(4), b"data")
    assert await agent.async_list_backups() == []


# Deleting


async def test_delete_removes_the_metadata_first(
    hass: HomeAssistant, dav: FakeWebDavServer
) -> None:
    put_backup(dav, make_backup(4))
    agent = make_agent(hass, dav)
    await agent.async_delete_backup("abc123")
    assert dav.paths("DELETE") == [
        f"{DIRECTORY}/{STEM}.metadata.json",
        f"{DIRECTORY}/{STEM}.tar",
    ]


async def test_failed_tar_delete_leaves_no_listed_backup(
    hass: HomeAssistant, dav: FakeWebDavServer
) -> None:
    put_backup(dav, make_backup(4))
    agent = make_agent(hass, dav)
    original = dav._do_delete

    async def fail_tar(request, path):  # type: ignore[no-untyped-def]
        if path.endswith(".tar"):
            return web.Response(status=500)
        return await original(request, path)

    dav._do_delete = fail_tar  # type: ignore[method-assign]
    with pytest.raises(BackupAgentUnreachableError):
        await agent.async_delete_backup("abc123")
    agent._cache_expires = 0.0
    assert await agent.async_list_backups() == []


# File names


async def test_files_are_addressed_by_the_names_seen_in_the_listing(
    hass: HomeAssistant, dav: FakeWebDavServer
) -> None:
    """Backups copied by hand or written by other tools keep their own names."""
    backup = make_backup(4, "copied", "Copied backup")
    dav.dirs.update({"ha", DIRECTORY})
    dav.files[f"{DIRECTORY}/my copy.tar"] = b"data"
    dav.files[f"{DIRECTORY}/my copy.metadata.json"] = json.dumps(backup.as_dict()).encode()
    agent = make_agent(hass, dav)
    assert await download(agent, "copied") == b"data"
    await agent.async_delete_backup("copied")
    assert not [name for name in dav.files if name.startswith(f"{DIRECTORY}/my copy")]


@pytest.mark.parametrize(
    ("name", "stem"),
    [
        ("../../etc/passwd", "_.._etc_passwd_2026-01-01_00.00_00000000"),
        ('a\\b:c*d?e"f<g>h|i', "a_b_c_d_e_f_g_h_i_2026-01-01_00.00_00000000"),
        ("..", "_2026-01-01_00.00_00000000"),
    ],
)
async def test_backup_names_are_sanitised(
    hass: HomeAssistant, dav: FakeWebDavServer, name: str, stem: str
) -> None:
    agent = make_agent(hass, dav)
    await upload(agent, make_backup(4, name=name), b"data")
    assert sorted(dav.files) == [
        f"{DIRECTORY}/{stem}.metadata.json",
        f"{DIRECTORY}/{stem}.tar",
    ]
    assert await download(agent, "abc123") == b"data"


# Overwriting and the MOVE fallback


async def test_upload_refuses_to_overwrite_an_existing_backup(
    hass: HomeAssistant, dav: FakeWebDavServer
) -> None:
    put_backup(dav, make_backup(4), b"original")
    agent = make_agent(hass, dav)
    with pytest.raises(BackupAgentError, match="already exists"):
        await upload(agent, make_backup(4, "other-id"), b"new!")
    assert dav.files[f"{DIRECTORY}/{STEM}.tar"] == b"original"
    assert dav.paths("PUT") == []


async def test_direct_upload_failure_keeps_a_file_that_existed_before(
    hass: HomeAssistant, dav: FakeWebDavServer
) -> None:
    dav.dirs.update({"ha", DIRECTORY})
    dav.files[f"{DIRECTORY}/{STEM}.tar"] = b"older file without metadata"
    agent = make_agent(hass, dav)
    backup_module._MOVE_UNSUPPORTED_SERVERS.add(dav.url)
    dav.status_for["PUT"] = 500
    with pytest.raises(BackupAgentUnreachableError):
        await upload(agent, make_backup(4), b"data")
    assert dav.paths("DELETE") == []
    assert f"{DIRECTORY}/{STEM}.tar" in dav.files


@pytest.mark.parametrize("status", [400, 409, 412, 502])
async def test_other_move_failures_are_ordinary_errors(
    hass: HomeAssistant, dav: FakeWebDavServer, status: int
) -> None:
    agent = make_agent(hass, dav)
    dav.status_for["MOVE"] = status
    with pytest.raises(BackupAgentError):
        await upload(agent, make_backup(4), b"data")
    assert not backup_module._MOVE_UNSUPPORTED_SERVERS
    assert dav.paths("PUT") == [f"{DIRECTORY}/{STEM}.tar.part"], "no second upload"
    assert not [n for n in dav.files if n.endswith((".part", ".metadata.json"))]


async def test_move_forbidden_is_not_reported_as_bad_credentials(
    hass: HomeAssistant, dav: FakeWebDavServer
) -> None:
    agent = make_agent(hass, dav)
    dav.status_for["MOVE"] = 403
    with pytest.raises(BackupAgentError, match="refused to rename"):
        await upload(agent, make_backup(4), b"data")
    assert not backup_module._MOVE_UNSUPPORTED_SERVERS
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"backup_auth_{agent.unique_id}") is None


# Size check


@pytest.mark.parametrize("data", [b"abc", b"abcdef"])
async def test_upload_with_a_wrong_size_never_gets_metadata(
    hass: HomeAssistant, dav: FakeWebDavServer, data: bytes
) -> None:
    agent = make_agent(hass, dav)
    async with asyncio.timeout(10):
        with pytest.raises(BackupAgentError, match="bytes") as err:
            await upload(agent, make_backup(4), data)
    assert not isinstance(err.value, BackupAgentUnreachableError)
    assert not [n for n in dav.files if n.endswith((".part", ".tar", ".metadata.json"))]
    assert await agent.async_list_backups() == []


# Repair issue lifecycle


async def test_auth_issue_is_cleared_when_access_works_again(
    hass: HomeAssistant, dav: FakeWebDavServer
) -> None:
    agent = make_agent(hass, dav)
    dav.password = "changed"
    with pytest.raises(BackupAgentError):
        await agent.async_list_backups()
    issue_id = f"backup_auth_{agent.unique_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    dav.password = PASSWORD
    await agent.async_list_backups()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None

    dav.password = "changed"
    agent._cache_expires = 0.0
    with pytest.raises(BackupAgentError):
        await agent.async_list_backups()
    dav.password = PASSWORD
    await upload(agent, make_backup(4), b"data")
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
