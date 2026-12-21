"""The Hetzner Cloud integration."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_API_TOKEN, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .api import (
    HetznerClient,
    HetznerConnectionError,
    HetznerError,
    HetznerRateLimitError,
    Server,
    StorageBox,
)
from .backup_target import async_delete_auth_issue, async_setup_backup_tracking
from .const import (
    DOMAIN,
    LOGGER,
    METRIC_SENSOR_KEYS,
    SERVER_DEVICE_PREFIX,
    STORAGE_BOX_DEVICE_PREFIX,
)
from .coordinator import (
    HetznerCloudCoordinator,
    HetznerConfigEntry,
    HetznerRuntimeData,
    HetznerStorageCoordinator,
    storage_issue_id,
)

STALE_UPDATES_BEFORE_REMOVAL = 2

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.SENSOR,
    Platform.SWITCH,
]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the parts that do not depend on a loaded config entry."""
    async_setup_backup_tracking(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: HetznerConfigEntry) -> bool:
    """Set up Hetzner Cloud from a config entry."""
    client = HetznerClient(async_get_clientsession(hass), entry.data[CONF_API_TOKEN])

    cloud = HetznerCloudCoordinator(hass, entry, client)
    await cloud.async_config_entry_first_refresh()

    storage: HetznerStorageCoordinator | None = None
    if (boxes := await _async_fetch_storage_boxes(client)) is not None:
        storage = HetznerStorageCoordinator(hass, entry, client, initial_boxes=boxes)
        await storage.async_config_entry_first_refresh()

    entry.runtime_data = HetznerRuntimeData(client=client, cloud=cloud, storage=storage)

    if not cloud.metrics_enabled:
        _async_remove_metric_entities(hass, entry)

    _async_track_devices(
        hass,
        entry,
        cloud,
        SERVER_DEVICE_PREFIX,
        lambda: cloud.data.servers,
    )
    if storage is not None:
        _async_track_devices(
            hass,
            entry,
            storage,
            STORAGE_BOX_DEVICE_PREFIX,
            lambda: storage.data.storage_boxes,
        )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: HetznerConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: HetznerConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow removing a device only if its resource no longer exists in Hetzner.

    Without a loaded entry nothing is known about the resources; removal is
    allowed then, and the device comes back once the entry loads if the
    resource still exists.
    """
    if entry.state is not ConfigEntryState.LOADED:
        return True
    runtime = entry.runtime_data
    current = {f"{SERVER_DEVICE_PREFIX}_{server_id}" for server_id in runtime.cloud.data.servers}
    if runtime.storage is not None:
        current |= {
            f"{STORAGE_BOX_DEVICE_PREFIX}_{box_id}" for box_id in runtime.storage.data.storage_boxes
        }
    return not any(
        domain == DOMAIN and identifier in current
        for domain, identifier in device_entry.identifiers
    )


async def async_remove_entry(hass: HomeAssistant, entry: HetznerConfigEntry) -> None:
    """Remove the repair issues of a deleted entry."""
    ir.async_delete_issue(hass, DOMAIN, storage_issue_id(entry.entry_id))
    for subentry_id in entry.subentries:
        async_delete_auth_issue(hass, subentry_id)


async def _async_fetch_storage_boxes(client: HetznerClient) -> list[StorageBox] | None:
    """Fetch Storage Boxes, or return None if this token cannot use that API.

    A token without Storage Box access (401, 403 or any other client error)
    is fine: the entry is set up with servers only. Rate limiting, server
    errors and connection problems are transient and retried.
    """
    try:
        return await client.async_get_storage_boxes()
    except (HetznerRateLimitError, HetznerConnectionError) as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="update_failed",
            translation_placeholders={"error": str(err)},
        ) from err
    except HetznerError as err:
        LOGGER.info("Storage Boxes are not available with this API token (%s)", err)
        return None


@callback
def _async_remove_metric_entities(hass: HomeAssistant, entry: HetznerConfigEntry) -> None:
    """Remove metric sensors left over after server metrics were turned off."""
    ent_reg = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        if entity.domain == Platform.SENSOR and entity.unique_id.startswith(
            f"{SERVER_DEVICE_PREFIX}_"
        ):
            key = entity.unique_id.split("_", 2)[-1]
            if key in METRIC_SENSOR_KEYS:
                ent_reg.async_remove(entity.entity_id)


@callback
def _async_track_devices(
    hass: HomeAssistant,
    entry: HetznerConfigEntry,
    coordinator: HetznerCloudCoordinator | HetznerStorageCoordinator,
    prefix: str,
    get_resources: Callable[[], Mapping[int, Server | StorageBox]],
) -> None:
    """Keep devices in sync with Hetzner.

    Devices of deleted resources are removed together with their entities, and
    renamed or resized resources get their device name and model updated.
    New resources are added by the platforms themselves. A device is only
    removed after its resource was missing from two successful updates in a
    row, so a single odd response cannot wipe devices.
    """
    missing_since: dict[str, int] = {}

    @callback
    def _async_sync() -> None:
        if not coordinator.last_update_success:
            return
        resources = get_resources()
        dev_reg = dr.async_get(hass)
        for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
            resource_id = _resource_id(device, prefix)
            if resource_id is None:
                continue
            resource = resources.get(resource_id)
            if resource is None:
                missing_since[device.id] = missing_since.get(device.id, 0) + 1
                if missing_since[device.id] >= STALE_UPDATES_BEFORE_REMOVAL:
                    LOGGER.debug("Removing device of deleted %s %s", prefix, resource_id)
                    missing_since.pop(device.id)
                    dev_reg.async_remove_device(device.id)
                continue
            missing_since.pop(device.id, None)
            model = resource.server_type if isinstance(resource, Server) else resource.box_type
            if device.name != resource.name or device.model != model:
                dev_reg.async_update_device(device.id, name=resource.name, model=model)

    _async_sync()
    entry.async_on_unload(coordinator.async_add_listener(_async_sync))


def _resource_id(device: dr.DeviceEntry, prefix: str) -> int | None:
    for domain, identifier in device.identifiers:
        if domain != DOMAIN or not identifier.startswith(f"{prefix}_"):
            continue
        try:
            return int(identifier.removeprefix(f"{prefix}_"))
        except ValueError:
            continue
    return None
