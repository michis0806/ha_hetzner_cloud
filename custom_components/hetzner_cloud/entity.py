"""Base entities for the Hetzner Cloud integration."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable

from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity, EntityDescription
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import (
    Action,
    HetznerActionError,
    HetznerAuthenticationError,
    HetznerError,
    HetznerForbiddenError,
    HetznerMaintenanceError,
    HetznerRateLimitError,
    HetznerResourceLimitError,
    Server,
    ServerMetrics,
    StorageBox,
)
from .const import DOMAIN, LOGGER, MANUFACTURER, SERVER_DEVICE_PREFIX, STORAGE_BOX_DEVICE_PREFIX
from .coordinator import HetznerCloudCoordinator, HetznerConfigEntry, HetznerStorageCoordinator


def server_device_identifier(server_id: int) -> tuple[str, str]:
    """Return the device registry identifier of a server."""
    return (DOMAIN, f"{SERVER_DEVICE_PREFIX}_{server_id}")


def storage_box_device_identifier(box_id: int) -> tuple[str, str]:
    """Return the device registry identifier of a Storage Box."""
    return (DOMAIN, f"{STORAGE_BOX_DEVICE_PREFIX}_{box_id}")


def server_device_info(server: Server) -> DeviceInfo:
    """Return device info for a server."""
    return DeviceInfo(
        identifiers={server_device_identifier(server.id)},
        name=server.name,
        manufacturer=MANUFACTURER,
        model=server.server_type,
        serial_number=str(server.id),
        sw_version=server.image,
    )


def storage_box_device_info(box: StorageBox) -> DeviceInfo:
    """Return device info for a Storage Box."""
    return DeviceInfo(
        identifiers={storage_box_device_identifier(box.id)},
        name=box.name,
        manufacturer=MANUFACTURER,
        model=box.box_type,
        serial_number=str(box.id),
    )


async def async_run_action(
    entity: CoordinatorEntity,
    start: Callable[[], Awaitable[Action]],
    poll: Callable[[int], Awaitable[Action]],
) -> Action | None:
    """Start an action, wait for it to finish and refresh the coordinator.

    Errors while starting are translated into ``HomeAssistantError``. A 403
    "forbidden" means the token is read-only, which is a valid setup, so it
    does not trigger reauth. Once the action was accepted, problems while
    polling it are only logged: raising would invite the user to start it a
    second time (a second reboot, a second billed snapshot).
    Returns the last known action state, or None if polling failed.
    """
    coordinator = entity.coordinator
    client = coordinator.client
    try:
        action = await start()
    except HetznerForbiddenError as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="permission_denied"
        ) from err
    except HetznerAuthenticationError as err:
        coordinator.config_entry.async_start_reauth(coordinator.hass)
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="invalid_auth") from err
    except HetznerRateLimitError as err:
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="rate_limited") from err
    except HetznerMaintenanceError as err:
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="maintenance") from err
    except HetznerResourceLimitError as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="resource_limit_exceeded",
            translation_placeholders={"error": str(err)},
        ) from err
    except HetznerError as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="action_failed",
            translation_placeholders={"error": str(err)},
        ) from err

    result: Action | None = None
    try:
        result = await client.async_wait_for_action(action, poll)
    except HetznerActionError as err:
        await coordinator.async_request_refresh()
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="action_failed",
            translation_placeholders={"error": str(err)},
        ) from err
    except HetznerError as err:
        LOGGER.warning(
            "Action %s (%s) was started, but its progress could not be checked: %s",
            action.id,
            action.command,
            err,
        )
    else:
        if result.status == "running":
            LOGGER.debug(
                "Action %s (%s) is still running, not waiting any longer",
                result.id,
                result.command,
            )
    await coordinator.async_request_refresh()
    return result


class HetznerServerEntity(CoordinatorEntity[HetznerCloudCoordinator]):
    """Base entity for a Hetzner Cloud server."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: HetznerCloudCoordinator,
        server_id: int,
        description: EntityDescription,
    ) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self.entity_description = description
        self.server_id = server_id
        self._attr_unique_id = f"{SERVER_DEVICE_PREFIX}_{server_id}_{description.key}"
        self._attr_device_info = server_device_info(coordinator.data.servers[server_id])

    @property
    def server(self) -> Server:
        """Return the current server data."""
        return self.coordinator.data.servers[self.server_id]

    @property
    def metrics(self) -> ServerMetrics | None:
        """Return the latest metrics of the server, if any."""
        return self.coordinator.data.metrics.get(self.server_id)

    @property
    def available(self) -> bool:
        """Return if the server still exists."""
        return super().available and self.server_id in self.coordinator.data.servers


class HetznerStorageBoxEntity(CoordinatorEntity[HetznerStorageCoordinator]):
    """Base entity for a Hetzner Storage Box."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: HetznerStorageCoordinator,
        box_id: int,
        description: EntityDescription,
    ) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self.entity_description = description
        self.box_id = box_id
        self._attr_unique_id = f"{STORAGE_BOX_DEVICE_PREFIX}_{box_id}_{description.key}"
        self._attr_device_info = storage_box_device_info(coordinator.data.storage_boxes[box_id])

    @property
    def storage_box(self) -> StorageBox:
        """Return the current Storage Box data."""
        return self.coordinator.data.storage_boxes[self.box_id]

    @property
    def available(self) -> bool:
        """Return if the Storage Box still exists."""
        return super().available and self.box_id in self.coordinator.data.storage_boxes


@callback
def async_add_dynamic_entities[CoordinatorT: (HetznerCloudCoordinator, HetznerStorageCoordinator)](
    entry: HetznerConfigEntry,
    coordinator: CoordinatorT,
    get_ids: Callable[[CoordinatorT], Iterable[int]],
    create: Callable[[int], Iterable[Entity]],
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add entities for resources now and whenever new ones show up in Hetzner.

    Removal of deleted resources is handled centrally by removing their
    devices, see ``__init__.py``.
    """
    known: set[int] = set()

    @callback
    def _async_check() -> None:
        if not coordinator.last_update_success:
            return
        current = set(get_ids(coordinator))
        known.intersection_update(current)
        if new_ids := current - known:
            known.update(new_ids)
            async_add_entities(
                [entity for resource_id in sorted(new_ids) for entity in create(resource_id)]
            )

    _async_check()
    entry.async_on_unload(coordinator.async_add_listener(_async_check))
