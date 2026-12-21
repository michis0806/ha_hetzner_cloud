"""Buttons for Hetzner Cloud servers and Storage Boxes."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from homeassistant.components.button import (
    ButtonDeviceClass,
    ButtonEntity,
    ButtonEntityDescription,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import SNAPSHOT_DESCRIPTION
from .coordinator import HetznerConfigEntry
from .entity import (
    HetznerServerEntity,
    HetznerStorageBoxEntity,
    async_add_dynamic_entities,
    async_run_action,
)

# Actions are independent per resource and mostly spent waiting for Hetzner,
# so they do not need to be serialised.
PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class HetznerServerButtonEntityDescription(ButtonEntityDescription):
    """Describes a server action button."""

    action: str
    payload: Mapping[str, Any] | None = field(default=None)


SERVER_BUTTONS: tuple[HetznerServerButtonEntityDescription, ...] = (
    HetznerServerButtonEntityDescription(
        key="reboot",
        translation_key="reboot",
        device_class=ButtonDeviceClass.RESTART,
        action="reboot",
    ),
    HetznerServerButtonEntityDescription(
        key="reset",
        translation_key="reset",
        device_class=ButtonDeviceClass.RESTART,
        entity_registry_enabled_default=False,
        action="reset",
    ),
    HetznerServerButtonEntityDescription(
        key="power_off",
        translation_key="power_off",
        entity_registry_enabled_default=False,
        action="poweroff",
    ),
    # Server snapshots are billed, so this button is disabled by default.
    HetznerServerButtonEntityDescription(
        key="create_snapshot",
        translation_key="create_snapshot",
        entity_registry_enabled_default=False,
        action="create_image",
        payload={"type": "snapshot", "description": SNAPSHOT_DESCRIPTION},
    ),
)

STORAGE_BOX_SNAPSHOT_BUTTON = ButtonEntityDescription(
    key="create_snapshot",
    translation_key="create_snapshot",
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HetznerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Hetzner Cloud buttons."""
    cloud = entry.runtime_data.cloud
    async_add_dynamic_entities(
        entry,
        cloud,
        lambda coordinator: coordinator.data.servers,
        lambda server_id: (
            HetznerServerButton(cloud, server_id, description) for description in SERVER_BUTTONS
        ),
        async_add_entities,
    )

    if (storage := entry.runtime_data.storage) is not None:
        async_add_dynamic_entities(
            entry,
            storage,
            lambda coordinator: coordinator.data.storage_boxes,
            lambda box_id: [
                HetznerStorageBoxSnapshotButton(storage, box_id, STORAGE_BOX_SNAPSHOT_BUTTON)
            ],
            async_add_entities,
        )


class HetznerServerButton(HetznerServerEntity, ButtonEntity):
    """Run an action on a Hetzner Cloud server."""

    entity_description: HetznerServerButtonEntityDescription

    async def async_press(self) -> None:
        """Start the action and wait for it to finish."""
        client = self.coordinator.client
        description = self.entity_description
        await async_run_action(
            self,
            partial(
                client.async_server_action,
                self.server_id,
                description.action,
                description.payload,
            ),
            partial(client.async_get_server_action, self.server_id),
        )


class HetznerStorageBoxSnapshotButton(HetznerStorageBoxEntity, ButtonEntity):
    """Create a manual snapshot of a Storage Box."""

    async def async_press(self) -> None:
        """Create the snapshot and wait for it to finish."""
        client = self.coordinator.client
        await async_run_action(
            self,
            partial(client.async_create_storage_box_snapshot, self.box_id, SNAPSHOT_DESCRIPTION),
            partial(client.async_get_storage_box_action, self.box_id),
        )
