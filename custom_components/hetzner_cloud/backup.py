"""Backup agent storing Home Assistant backups on a Storage Box via WebDAV.

Layout (compatible with the core WebDAV integration): every backup is a
``<name>.tar`` plus a ``<name>.metadata.json`` with ``AgentBackup.as_dict()``.
Only metadata files are listed, and the metadata is written last (and deleted
first), so a partial upload or delete never shows up as a backup.

The agents need only the backup target data, not a loaded config entry: the
Hetzner API is not involved in storing or reading backups.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Callable, Coroutine
from functools import wraps
from time import monotonic
from typing import Any, Concatenate

from homeassistant.components.backup import (
    AgentBackup,
    BackupAgent,
    BackupAgentError,
    BackupNotFound,
    OnProgressCallback,
    suggested_filename,
)
from homeassistant.components.backup.agent import BackupAgentUnreachableError
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.json import json_dumps
from homeassistant.util.async_ import gather_with_limited_concurrency
from homeassistant.util.json import JSON_DECODE_EXCEPTIONS, json_loads_object

from .backup_target import (
    DATA_BACKUP_AGENT_LISTENERS,
    async_create_auth_issue,
    async_delete_auth_issue,
    webdav_client,
)
from .const import CONF_METHOD, DOMAIN, LOGGER, METHOD_WEBDAV, SUBENTRY_TYPE_BACKUP
from .webdav import (
    InvalidServerError,
    WebDavAuthError,
    WebDavClient,
    WebDavConnectionError,
    WebDavError,
    WebDavInsufficientStorageError,
    WebDavNotFoundError,
)

CACHE_TTL = 300
# Below the per-account connection limit of the client (see backup_target)
METADATA_CONCURRENCY = 2
PART_SUFFIX = ".part"
METADATA_SUFFIX = ".metadata.json"
# Only these answers to MOVE mean "MOVE is not available on this server"
MOVE_UNSUPPORTED = frozenset({405, 501})
# Characters not allowed in a backup file name
_UNSAFE_CHARS = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]')

# Servers (scheme, host and port) that rejected MOVE; uploads then go to the
# final name directly
_MOVE_UNSUPPORTED_SERVERS: set[str] = set()


async def async_get_backup_agents(hass: HomeAssistant, **kwargs: Any) -> list[BackupAgent]:
    """Return one agent per WebDAV backup target of all entries not disabled.

    Whether the entry is loaded does not matter: an API outage, rate limit or
    expired token must not make scheduled backups skip the Storage Box.
    """
    return [
        HetznerStorageBoxBackupAgent(hass, entry, subentry)
        for entry in hass.config_entries.async_entries(
            DOMAIN, include_ignore=False, include_disabled=False
        )
        for subentry in entry.subentries.values()
        if subentry.subentry_type == SUBENTRY_TYPE_BACKUP
        and subentry.data.get(CONF_METHOD) == METHOD_WEBDAV
    ]


@callback
def async_register_backup_agents_listener(
    hass: HomeAssistant,
    *,
    listener: Callable[[], None],
    **kwargs: Any,
) -> Callable[[], None]:
    """Register a listener called when agents are added or removed."""
    hass.data.setdefault(DATA_BACKUP_AGENT_LISTENERS, []).append(listener)

    @callback
    def remove_listener() -> None:
        hass.data[DATA_BACKUP_AGENT_LISTENERS].remove(listener)
        if not hass.data[DATA_BACKUP_AGENT_LISTENERS]:
            del hass.data[DATA_BACKUP_AGENT_LISTENERS]

    return remove_listener


def _filenames(backup: AgentBackup) -> tuple[str, str]:
    """Return the tar and metadata file names for a new backup.

    The backup name is chosen by the user; characters that would leave the
    directory or are not valid in file names are replaced.
    """
    base = suggested_filename(backup).rsplit(".", 1)[0]
    base = _UNSAFE_CHARS.sub("_", base).lstrip(".") or "backup"
    return f"{base}.tar", f"{base}{METADATA_SUFFIX}"


def _handle_errors[R, **P](
    func: Callable[Concatenate[HetznerStorageBoxBackupAgent, P], Coroutine[Any, Any, R]],
) -> Callable[Concatenate[HetznerStorageBoxBackupAgent, P], Coroutine[Any, Any, R]]:
    """Translate WebDAV errors into backup agent errors."""

    @wraps(func)
    async def wrapper(self: HetznerStorageBoxBackupAgent, *args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return await func(self, *args, **kwargs)
        except WebDavError as err:
            raise self.translate_error(err) from err

    return wrapper


class HetznerStorageBoxBackupAgent(BackupAgent):
    """Store backups in the home directory of a Storage Box subaccount."""

    domain = DOMAIN

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, subentry: ConfigSubentry) -> None:
        """Initialize the agent."""
        super().__init__()
        self._hass = hass
        self._subentry = subentry
        self.name = subentry.title
        self.unique_id = subentry.subentry_id
        self._client: WebDavClient | None = None
        self._config_error = ""
        try:
            self._client = webdav_client(hass, subentry.data)
        except (InvalidServerError, KeyError, TypeError, AttributeError) as err:
            # Reported by every operation instead of breaking all agents
            self._config_error = str(err)
        self._lock = asyncio.Lock()
        self._cache: dict[str, AgentBackup] = {}
        # File names seen in the listing, per backup id: (tar, metadata)
        self._names: dict[str, tuple[str, str]] = {}
        self._cache_expires = 0.0

    @property
    def client(self) -> WebDavClient:
        """Return the WebDAV client, or raise if the stored settings are invalid."""
        if self._client is None:
            raise BackupAgentError(
                f"Invalid settings for backup location {self.name}: {self._config_error}"
            )
        return self._client

    def translate_error(self, err: WebDavError) -> BackupAgentError:
        """Return the backup error for a WebDAV error."""
        if isinstance(err, WebDavAuthError):
            async_create_auth_issue(self._hass, self._subentry.subentry_id, self.name)
            return BackupAgentError(f"Storage Box rejected the credentials: {err}")
        if isinstance(err, WebDavInsufficientStorageError):
            return BackupAgentError(f"The Storage Box is full: {err}")
        if isinstance(err, WebDavConnectionError):
            return BackupAgentUnreachableError(str(err))
        return BackupAgentError(f"Storage Box request failed: {err}")

    @callback
    def _async_access_works(self) -> None:
        async_delete_auth_issue(self._hass, self._subentry.subentry_id)

    async def async_download_backup(self, backup_id: str, **kwargs: Any) -> AsyncIterator[bytes]:
        """Download a backup file."""
        try:
            await self._async_find(backup_id)
            tar_name, _ = self._names[backup_id]
            stream = await self.client.download(tar_name)
        except WebDavNotFoundError as err:
            raise BackupNotFound(f"Backup {backup_id} not found") from err
        except WebDavError as err:
            raise self.translate_error(err) from err
        return self._wrap_stream(stream)

    async def _wrap_stream(self, stream: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        try:
            async for chunk in stream:
                yield chunk
        except WebDavError as err:
            raise self.translate_error(err) from err

    @_handle_errors
    async def async_upload_backup(
        self,
        *,
        open_stream: Callable[[], Coroutine[Any, Any, AsyncIterator[bytes]]],
        backup: AgentBackup,
        on_progress: OnProgressCallback,
        **kwargs: Any,
    ) -> None:
        """Upload a backup: data to a temporary name, rename, then metadata."""
        client = self.client
        tar_name, meta_name = _filenames(backup)
        server = client.server_key

        def progress(sent: int) -> None:
            on_progress(bytes_uploaded=sent)

        await client.ensure_directory()
        if await client.exists(meta_name):
            raise BackupAgentError(f"A backup named {meta_name} already exists")

        if server not in _MOVE_UNSUPPORTED_SERVERS:
            part_name = tar_name + PART_SUFFIX
            try:
                await client.upload(part_name, await open_stream(), backup.size, progress)
            except WebDavError:
                await self._async_delete_quietly(part_name)
                raise
            try:
                await client.move(part_name, tar_name)
            except WebDavError as err:
                await self._async_delete_quietly(part_name)
                if isinstance(err, WebDavAuthError) and err.status == 403:
                    # Right after an accepted PUT the credentials are fine:
                    # the server refused the rename itself.
                    raise WebDavError(
                        f"The server refused to rename the uploaded file: {err}", status=403
                    ) from err
                if err.status not in MOVE_UNSUPPORTED:
                    raise
                # The upload itself succeeded, only MOVE is not available:
                # upload again directly to the final name, and remember.
                LOGGER.info("Server does not support MOVE (%s), uploading directly", err)
                _MOVE_UNSUPPORTED_SERVERS.add(server)
            else:
                await self._async_finish_upload(backup, tar_name, meta_name)
                return

        # Never delete a file that was there before this upload started
        tar_existed = await client.exists(tar_name)
        try:
            await client.upload(tar_name, await open_stream(), backup.size, progress)
        except WebDavError:
            if not tar_existed:
                await self._async_delete_quietly(tar_name)
            raise
        await self._async_finish_upload(backup, tar_name, meta_name)

    async def _async_finish_upload(
        self, backup: AgentBackup, tar_name: str, meta_name: str
    ) -> None:
        await self.client.write(meta_name, json_dumps(backup.as_dict()).encode())
        self._async_access_works()
        async with self._lock:
            # Keep a valid cache valid; a listing that is due re-reads anyway
            self._cache[backup.backup_id] = backup
            self._names[backup.backup_id] = (tar_name, meta_name)

    async def _async_delete_quietly(self, name: str) -> None:
        try:
            await self.client.delete(name)
        except WebDavError as err:
            LOGGER.debug("Could not remove %s: %s", name, err)

    @_handle_errors
    async def async_delete_backup(self, backup_id: str, **kwargs: Any) -> None:
        """Delete a backup: metadata first, so a half-deleted backup is not listed."""
        await self._async_find(backup_id)
        tar_name, meta_name = self._names[backup_id]
        for name in (meta_name, tar_name):
            try:
                await self.client.delete(name)
            except WebDavNotFoundError:
                LOGGER.debug("%s was already gone", name)
        async with self._lock:
            self._cache.pop(backup_id, None)
            self._names.pop(backup_id, None)

    @_handle_errors
    async def async_list_backups(self, **kwargs: Any) -> list[AgentBackup]:
        """List backups."""
        return list((await self._async_list()).values())

    @_handle_errors
    async def async_get_backup(self, backup_id: str, **kwargs: Any) -> AgentBackup:
        """Return a backup."""
        return await self._async_find(backup_id)

    async def _async_find(self, backup_id: str) -> AgentBackup:
        if backup := (await self._async_list()).get(backup_id):
            return backup
        raise BackupNotFound(f"Backup {backup_id} not found")

    async def _async_list(self) -> dict[str, AgentBackup]:
        # Concurrent callers (the backup manager runs deletes in parallel)
        # wait for one listing instead of each starting their own.
        async with self._lock:
            if monotonic() < self._cache_expires:
                return self._cache
            client = self.client
            try:
                resources = await client.list()
            except WebDavNotFoundError:
                resources = []
            self._async_access_works()

            async def load(name: str) -> tuple[str, AgentBackup] | None:
                try:
                    backup = AgentBackup.from_dict(json_loads_object(await client.read(name)))
                except WebDavNotFoundError:
                    return None
                except (*JSON_DECODE_EXCEPTIONS, KeyError, TypeError, ValueError) as err:
                    LOGGER.warning("Skipping invalid backup metadata file %s: %s", name, err)
                    return None
                return name, backup

            loaded = await gather_with_limited_concurrency(
                METADATA_CONCURRENCY,
                *(
                    load(resource.name)
                    for resource in resources
                    if not resource.is_dir and resource.name.endswith(METADATA_SUFFIX)
                ),
            )
            self._cache = {}
            self._names = {}
            for item in loaded:
                if item is None:
                    continue
                meta_name, backup = item
                self._cache[backup.backup_id] = backup
                self._names[backup.backup_id] = (
                    meta_name.removesuffix(METADATA_SUFFIX) + ".tar",
                    meta_name,
                )
            self._cache_expires = monotonic() + CACHE_TTL
            return self._cache
