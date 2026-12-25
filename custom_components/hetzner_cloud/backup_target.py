"""Provisioning helpers for using a Storage Box as backup location.

Two methods are supported:

* WebDAV: this integration provides a backup agent (see ``backup.py``).
* SMB: a Supervisor network storage mount with usage ``backup``. The
  Supervisor's own backup integration then offers it as a location, so this
  integration only creates (and optionally removes) the mount.
"""

from __future__ import annotations

import asyncio
import secrets
import string
from collections.abc import Awaitable, Callable, Mapping
from functools import partial
from typing import Any

from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntry,
    ConfigEntryChange,
    ConfigEntryState,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import instance_id
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.util.hass_dict import HassKey

from .api import (
    Action,
    HetznerAuthenticationError,
    HetznerClient,
    HetznerConnectionError,
    HetznerError,
    HetznerForbiddenError,
    HetznerNotFoundError,
    HetznerRateLimitError,
    Subaccount,
)
from .const import (
    CONF_DIRECTORY,
    CONF_PASSWORD,
    CONF_SERVER,
    CONF_STORAGE_BOX_ID,
    CONF_SUBACCOUNT_ID,
    CONF_USERNAME,
    DOMAIN,
    LOGGER,
    METHOD_SMB,
    METHOD_WEBDAV,
    SUBACCOUNT_HOME_PREFIX,
    SUBACCOUNT_LABEL_ENTRY,
    SUBACCOUNT_LABEL_INSTANCE,
    SUBACCOUNT_LABEL_MANAGED_BY,
    SUBACCOUNT_LABEL_MANAGED_BY_VALUE,
    SUBENTRY_TYPE_BACKUP,
)
from .webdav import WebDavAuthError, WebDavClient, WebDavError, base_url_for, server_key_for

DATA_BACKUP_AGENT_LISTENERS: HassKey[list[Callable[[], None]]] = HassKey(
    f"{DOMAIN}.backup_agent_listeners"
)
DATA_CONNECTION_LIMITS: HassKey[dict[tuple[str, str], asyncio.Semaphore]] = HassKey(
    f"{DOMAIN}.connection_limits"
)

# Storage Boxes allow 10 simultaneous connections per account; stay well below
# so a backup and a listing (or the user's own tools) can run side by side.
MAX_CONNECTIONS = 4

PASSWORD_LENGTH = 32
# A conservative subset of the characters allowed by the Storage Box password
# policy: nothing that needs quoting in URLs, shells or SMB tools.
PASSWORD_SPECIALS = "-_.!"
PASSWORD_ATTEMPTS = 3

# A freshly created or changed subaccount takes a while to become usable: its
# host name was seen to need more than 30 seconds to appear in DNS. Stay below
# the ~100 second request limit of common reverse proxies.
VERIFY_ATTEMPTS = 18
VERIFY_DELAY = 5.0


class ProvisionError(Exception):
    """Provisioning failed; ``reason`` is a translation key for the flow."""

    def __init__(self, reason: str, detail: str = "") -> None:
        """Initialize the error."""
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


@callback
def async_notify_backup_listeners(hass: HomeAssistant) -> None:
    """Tell the backup integration that agents were added or removed."""
    for listener in list(hass.data.get(DATA_BACKUP_AGENT_LISTENERS, [])):
        listener()


def generate_password() -> str:
    """Return a random password that satisfies the Storage Box password policy."""
    alphabet = string.ascii_letters + string.digits + PASSWORD_SPECIALS
    chars = [
        secrets.choice(string.ascii_uppercase),
        secrets.choice(string.ascii_lowercase),
        secrets.choice(string.digits),
        secrets.choice(PASSWORD_SPECIALS),
    ]
    chars += [secrets.choice(alphabet) for _ in range(PASSWORD_LENGTH - len(chars))]
    # Fisher-Yates with a CSPRNG so the required classes are not at fixed positions
    for i in range(len(chars) - 1, 0, -1):
        j = secrets.randbelow(i + 1)
        chars[i], chars[j] = chars[j], chars[i]
    return "".join(chars)


def access_settings_for(method: str) -> dict[str, bool]:
    """Return subaccount access settings enabling only what ``method`` needs."""
    return {
        "reachable_externally": True,
        "samba_enabled": method == METHOD_SMB,
        "ssh_enabled": False,
        "webdav_enabled": method == METHOD_WEBDAV,
        "readonly": False,
    }


def mount_name_for(box_id: int) -> str:
    """Return the Supervisor mount name for a Storage Box (``^[A-Za-z0-9_]+$``)."""
    return f"hetzner_storage_box_{box_id}"


def backup_issue_id(subentry_id: str) -> str:
    """Return the repair issue id for failing backup credentials."""
    return f"backup_auth_{subentry_id}"


@callback
def async_create_auth_issue(hass: HomeAssistant, subentry_id: str, title: str) -> None:
    """Ask the user to fix the credentials of a backup target."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        backup_issue_id(subentry_id),
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key="backup_auth_failed",
        translation_placeholders={"name": title},
    )


@callback
def async_delete_auth_issue(hass: HomeAssistant, subentry_id: str) -> None:
    """Remove the credentials repair issue of a backup target."""
    ir.async_delete_issue(hass, DOMAIN, backup_issue_id(subentry_id))


async def async_instance_tag(hass: HomeAssistant) -> str:
    """Return a short, stable identifier of this Home Assistant instance."""
    return (await instance_id.async_get(hass)).replace("-", "")[:8]


def _is_password_rejection(err: HetznerError) -> bool:
    """Return True if the API rejected the password (policy or known breach)."""
    if isinstance(
        err,
        HetznerAuthenticationError
        | HetznerForbiddenError
        | HetznerNotFoundError
        | HetznerRateLimitError
        | HetznerConnectionError,
    ):
        return False
    return "password" in f"{err} {err.code or ''} {err.details}".lower()


async def _with_new_password(
    client: HetznerClient,
    box_id: int,
    attempt: Callable[[str], Awaitable[Action]],
) -> str:
    """Run ``attempt`` with fresh passwords until the API accepts one.

    Only for idempotent requests (password reset): a rejection reported by
    the action is retried as well.
    """
    poll = partial(client.async_get_storage_box_action, box_id)
    try_number = 0
    while True:
        try_number += 1
        password = generate_password()
        try:
            action = await attempt(password)
            await client.async_wait_for_action(action, poll)
        except HetznerError as err:
            if try_number < PASSWORD_ATTEMPTS and _is_password_rejection(err):
                LOGGER.debug("Generated password was rejected, trying another one: %s", err)
                continue
            raise
        return password


def subaccount_labels(tag: str, entry_id: str) -> dict[str, str]:
    """Return the labels of a subaccount created for a config entry."""
    return {
        SUBACCOUNT_LABEL_MANAGED_BY: SUBACCOUNT_LABEL_MANAGED_BY_VALUE,
        SUBACCOUNT_LABEL_INSTANCE: tag,
        SUBACCOUNT_LABEL_ENTRY: entry_id,
    }


def is_managed_subaccount(subaccount: Subaccount) -> bool:
    """Return True if the subaccount was created by this integration."""
    return subaccount.labels.get(SUBACCOUNT_LABEL_MANAGED_BY) == SUBACCOUNT_LABEL_MANAGED_BY_VALUE


@callback
def async_referenced_subaccounts(
    hass: HomeAssistant, box_id: int, *, exclude_subentry_id: str | None = None
) -> tuple[set[int], set[str]]:
    """Return ids and usernames used by backup targets of any entry on a box."""
    ids: set[int] = set()
    usernames: set[str] = set()
    for entry in hass.config_entries.async_entries(DOMAIN):
        for subentry_id, subentry in entry.subentries.items():
            if (
                subentry.subentry_type != SUBENTRY_TYPE_BACKUP
                or subentry_id == exclude_subentry_id
                or subentry.data.get(CONF_STORAGE_BOX_ID) != box_id
            ):
                continue
            if isinstance(subaccount_id := subentry.data.get(CONF_SUBACCOUNT_ID), int):
                ids.add(subaccount_id)
            if username := subentry.data.get(CONF_USERNAME):
                usernames.add(str(username))
    return ids, usernames


def _free_home_directory(tag: str, subaccounts: list[Subaccount]) -> str:
    """Return a home directory no other subaccount of the box uses."""
    used = {sub.home_directory.strip("/") for sub in subaccounts}
    base = f"{SUBACCOUNT_HOME_PREFIX}/{tag}"
    candidate, number = base, 1
    while candidate in used:
        number += 1
        candidate = f"{base}-{number}"
    return candidate


async def async_provision_subaccount(
    hass: HomeAssistant, client: HetznerClient, entry_id: str, box_id: int, method: str
) -> tuple[Subaccount, str]:
    """Create, or adopt and re-key, the subaccount for a new backup target.

    A subaccount is adopted only if it carries this instance's and this
    config entry's labels and no backup target (of any entry) uses it, so an
    interrupted setup is picked up by the next attempt without ever taking
    over an account that something else relies on. Otherwise a new one is
    created, in a home directory of its own. Raises ``HetznerError``.
    """
    tag = await async_instance_tag(hass)
    labels = subaccount_labels(tag, entry_id)
    access = access_settings_for(method)
    poll = partial(client.async_get_storage_box_action, box_id)
    taken_ids, taken_usernames = async_referenced_subaccounts(hass, box_id)

    subaccounts = await client.async_list_subaccounts(box_id)
    adoptable = [
        sub
        for sub in subaccounts
        if all(sub.labels.get(key) == value for key, value in labels.items())
        and sub.id not in taken_ids
        and sub.username not in taken_usernames
    ]
    if adoptable:
        subaccount_id = adoptable[0].id
        LOGGER.debug("Reusing subaccount %s on storage box %s", subaccount_id, box_id)
        password = await _with_new_password(
            client,
            box_id,
            partial(client.async_reset_subaccount_password, box_id, subaccount_id),
        )
        action = await client.async_update_subaccount_access_settings(box_id, subaccount_id, access)
        await client.async_wait_for_action(action, poll)
        return await client.async_get_subaccount(box_id, subaccount_id), password

    home_directory = _free_home_directory(tag, subaccounts)
    try_number = 0
    while True:
        try_number += 1
        password = generate_password()
        try:
            subaccount_id, action = await client.async_create_subaccount(
                box_id,
                home_directory=home_directory,
                password=password,
                name=f"Home Assistant {tag}",
                labels=labels,
                access_settings=access,
            )
        except HetznerError as err:
            if try_number < PASSWORD_ATTEMPTS and _is_password_rejection(err):
                LOGGER.debug("Generated password was rejected, trying another one: %s", err)
                continue
            raise
        break
    # The create request was accepted: never send a second one. If the action
    # fails, the labelled account is adopted (with a new password) next time.
    await client.async_wait_for_action(action, poll)
    return await client.async_get_subaccount(box_id, subaccount_id), password


async def async_reset_password(client: HetznerClient, box_id: int, subaccount_id: int) -> str:
    """Give an existing subaccount a new generated password and return it."""
    return await _with_new_password(
        client,
        box_id,
        partial(client.async_reset_subaccount_password, box_id, subaccount_id),
    )


async def async_delete_managed_subaccount(
    hass: HomeAssistant,
    client: HetznerClient,
    entry_id: str,
    subentry_id: str,
    data: Mapping[str, Any],
) -> bool:
    """Delete the subaccount of a backup target, if it is provably ours.

    It must carry the labels of this integration and config entry, have the
    stored username, and no other backup target may use it. Returns False
    (and deletes nothing) otherwise, or if it no longer exists.
    """
    box_id = data[CONF_STORAGE_BOX_ID]
    subaccount_id = data[CONF_SUBACCOUNT_ID]
    try:
        subaccount = await client.async_get_subaccount(box_id, subaccount_id)
    except HetznerNotFoundError:
        return False
    taken_ids, taken_usernames = async_referenced_subaccounts(
        hass, box_id, exclude_subentry_id=subentry_id
    )
    reason = None
    if subaccount.labels.get(SUBACCOUNT_LABEL_MANAGED_BY) != SUBACCOUNT_LABEL_MANAGED_BY_VALUE:
        reason = "it was not created by this integration"
    elif subaccount.labels.get(SUBACCOUNT_LABEL_ENTRY) != entry_id:
        reason = "it was created for another config entry"
    elif subaccount.username != data.get(CONF_USERNAME):
        reason = "its username differs from the stored one"
    elif subaccount.id in taken_ids or subaccount.username in taken_usernames:
        reason = "another backup location uses it"
    if reason:
        LOGGER.warning("Not deleting subaccount %s: %s", subaccount_id, reason)
        return False
    action = await client.async_delete_subaccount(box_id, subaccount_id)
    await client.async_wait_for_action(action, partial(client.async_get_storage_box_action, box_id))
    return True


def webdav_client(hass: HomeAssistant, data: Mapping[str, Any]) -> WebDavClient:
    """Return a WebDAV client for backup target data.

    Clients for the same account share one connection limit. Raises
    ``InvalidServerError`` for an unacceptable server address.
    """
    base_url = base_url_for(data[CONF_SERVER])
    limits = hass.data.setdefault(DATA_CONNECTION_LIMITS, {})
    key = (server_key_for(base_url), data[CONF_USERNAME])
    if key not in limits:
        limits[key] = asyncio.Semaphore(MAX_CONNECTIONS)
    return WebDavClient(
        async_get_clientsession(hass),
        base_url,
        data[CONF_USERNAME],
        data[CONF_PASSWORD],
        data.get(CONF_DIRECTORY, ""),
        limit=limits[key],
    )


async def async_verify_webdav(
    hass: HomeAssistant, data: Mapping[str, Any], *, attempts: int = 1
) -> None:
    """Check WebDAV access, creating the backup directory if needed.

    Raises ``ProvisionError`` with ``invalid_backup_auth`` or ``cannot_connect_backup``.
    """
    client = webdav_client(hass, data)
    for attempt in range(1, attempts + 1):
        try:
            await client.ensure_directory()
            await client.check()
        except WebDavAuthError as err:
            if attempt == attempts:
                raise ProvisionError("invalid_backup_auth", str(err)) from err
        except WebDavError as err:
            if attempt == attempts:
                raise ProvisionError("cannot_connect_backup", str(err)) from err
        else:
            return
        await asyncio.sleep(VERIFY_DELAY)


async def async_setup_smb_mount(
    hass: HomeAssistant,
    name: str,
    *,
    server: str,
    share: str,
    username: str,
    password: str,
    attempts: int = 1,
) -> None:
    """Create or update a Supervisor CIFS mount used for backups.

    The Supervisor connects to the share while creating the mount, so success
    also verifies the credentials. A new subaccount needs a moment before it
    works, so automatic setup tries several times (with the same password).
    Raises ``ProvisionError("mount_failed")``.
    """
    # The Supervisor client only works on installations with a Supervisor.
    from aiohasupervisor import SupervisorError
    from aiohasupervisor.models import CIFSMountRequest, MountUsage
    from homeassistant.components.hassio import get_supervisor_client

    request = CIFSMountRequest(
        usage=MountUsage.BACKUP,
        server=server,
        share=share,
        username=username,
        password=password,
    )
    for attempt in range(1, attempts + 1):
        try:
            client = get_supervisor_client(hass)
            info = await client.mounts.info()
            if any(mount.name == name for mount in info.mounts):
                await client.mounts.update_mount(name, request)
            else:
                await client.mounts.create_mount(name, request)
        except SupervisorError as err:
            if attempt == attempts:
                raise ProvisionError("mount_failed", str(err)) from err
            LOGGER.debug("Mounting the share failed (attempt %s): %s", attempt, err)
        else:
            return
        await asyncio.sleep(VERIFY_DELAY)


async def async_remove_smb_mount(hass: HomeAssistant, name: str) -> None:
    """Remove a Supervisor mount; a missing mount is not an error."""
    from aiohasupervisor import SupervisorError, SupervisorNotFoundError
    from homeassistant.components.hassio import get_supervisor_client

    try:
        await get_supervisor_client(hass).mounts.delete_mount(name)
    except SupervisorNotFoundError:
        return
    except SupervisorError as err:
        raise ProvisionError("mount_failed", str(err)) from err


def _backup_state(entry: ConfigEntry) -> tuple[bool, dict[str, Any]]:
    """Return what the agents of an entry depend on: enabled and targets."""
    return entry.disabled_by is None, {
        subentry_id: (subentry.title, dict(subentry.data))
        for subentry_id, subentry in entry.subentries.items()
        if subentry.subentry_type == SUBENTRY_TYPE_BACKUP
    }


@callback
def async_setup_backup_tracking(hass: HomeAssistant) -> None:
    """Keep the backup agents and repair issues in step with the config.

    Agents depend only on the backup targets and on the entry not being
    disabled, not on the entry being loaded: WebDAV needs no Hetzner API, so
    backups keep working while the API is down or the token has expired.
    """
    known = {
        entry.entry_id: _backup_state(entry) for entry in hass.config_entries.async_entries(DOMAIN)
    }

    @callback
    def _async_changed(change: ConfigEntryChange, entry: ConfigEntry) -> None:
        if entry.domain != DOMAIN:
            return
        before = known.pop(entry.entry_id, (False, {}))
        after = (False, {}) if change is ConfigEntryChange.REMOVED else _backup_state(entry)
        if change is not ConfigEntryChange.REMOVED:
            known[entry.entry_id] = after
        for subentry_id in before[1].keys() - after[1].keys():
            async_delete_auth_issue(hass, subentry_id)
        if before == after:
            return
        async_notify_backup_listeners(hass)
        # The per-box "backup location" sensors read the subentries
        if entry.state is ConfigEntryState.LOADED and before[1] != after[1]:
            runtime = entry.runtime_data
            runtime.cloud.async_update_listeners()
            if runtime.storage is not None:
                runtime.storage.async_update_listeners()

    async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, _async_changed)
