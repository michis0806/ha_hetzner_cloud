"""Binary sensors for Hetzner Cloud servers and Storage Boxes."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import Server, StorageBox
from .coordinator import HetznerConfigEntry
from .entity import HetznerServerEntity, HetznerStorageBoxEntity, async_add_dynamic_entities

# Coordinator based, no polling from entities
PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class HetznerServerBinarySensorEntityDescription(BinarySensorEntityDescription):
    """Describes a server binary sensor."""

    value_fn: Callable[[Server], bool]


@dataclass(frozen=True, kw_only=True)
class HetznerStorageBoxBinarySensorEntityDescription(BinarySensorEntityDescription):
    """Describes a Storage Box binary sensor."""

    value_fn: Callable[[StorageBox], bool]


SERVER_BINARY_SENSORS: tuple[HetznerServerBinarySensorEntityDescription, ...] = (
    HetznerServerBinarySensorEntityDescription(
        key="backups",
        translation_key="backups",
        value_fn=lambda server: server.backup_window is not None,
    ),
    HetznerServerBinarySensorEntityDescription(
        key="rescue_mode",
        translation_key="rescue_mode",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda server: server.rescue_enabled,
    ),
    HetznerServerBinarySensorEntityDescription(
        key="locked",
        translation_key="locked",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda server: server.locked,
    ),
    HetznerServerBinarySensorEntityDescription(
        key="delete_protection",
        translation_key="delete_protection",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda server: server.delete_protection,
    ),
)

STORAGE_BOX_BINARY_SENSORS: tuple[HetznerStorageBoxBinarySensorEntityDescription, ...] = (
    HetznerStorageBoxBinarySensorEntityDescription(
        key="snapshot_plan",
        translation_key="snapshot_plan",
        value_fn=lambda box: box.snapshot_plan_enabled,
    ),
    HetznerStorageBoxBinarySensorEntityDescription(
        key="reachable_externally",
        translation_key="reachable_externally",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda box: box.reachable_externally,
    ),
    HetznerStorageBoxBinarySensorEntityDescription(
        key="ssh_enabled",
        translation_key="ssh_enabled",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda box: box.ssh_enabled,
    ),
    HetznerStorageBoxBinarySensorEntityDescription(
        key="samba_enabled",
        translation_key="samba_enabled",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda box: box.samba_enabled,
    ),
    HetznerStorageBoxBinarySensorEntityDescription(
        key="webdav_enabled",
        translation_key="webdav_enabled",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda box: box.webdav_enabled,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HetznerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Hetzner Cloud binary sensors."""
    cloud = entry.runtime_data.cloud
    async_add_dynamic_entities(
        entry,
        cloud,
        lambda coordinator: coordinator.data.servers,
        lambda server_id: (
            HetznerServerBinarySensor(cloud, server_id, description)
            for description in SERVER_BINARY_SENSORS
        ),
        async_add_entities,
    )

    if (storage := entry.runtime_data.storage) is not None:
        async_add_dynamic_entities(
            entry,
            storage,
            lambda coordinator: coordinator.data.storage_boxes,
            lambda box_id: (
                HetznerStorageBoxBinarySensor(storage, box_id, description)
                for description in STORAGE_BOX_BINARY_SENSORS
            ),
            async_add_entities,
        )


class HetznerServerBinarySensor(HetznerServerEntity, BinarySensorEntity):
    """Binary sensor for a Hetzner Cloud server."""

    entity_description: HetznerServerBinarySensorEntityDescription

    @property
    def is_on(self) -> bool:
        """Return the state."""
        return self.entity_description.value_fn(self.server)


class HetznerStorageBoxBinarySensor(HetznerStorageBoxEntity, BinarySensorEntity):
    """Binary sensor for a Hetzner Storage Box."""

    entity_description: HetznerStorageBoxBinarySensorEntityDescription

    @property
    def is_on(self) -> bool:
        """Return the state."""
        return self.entity_description.value_fn(self.storage_box)
