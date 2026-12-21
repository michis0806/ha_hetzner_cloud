"""Sensors for Hetzner Cloud servers and Storage Boxes."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfDataRate, UnitOfInformation
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.typing import StateType

from .api import Server, ServerMetrics, StorageBox, Subaccount
from .backup_target import is_managed_subaccount
from .const import (
    BACKUP_METHODS,
    CONF_METHOD,
    CONF_STORAGE_BOX_ID,
    METRIC_SENSOR_KEYS,
    SERVER_STATUSES,
    STORAGE_BOX_STATUSES,
    SUBENTRY_TYPE_BACKUP,
)
from .coordinator import HetznerConfigEntry
from .entity import HetznerServerEntity, HetznerStorageBoxEntity, async_add_dynamic_entities

# Coordinator based, no polling from entities
PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class HetznerServerSensorEntityDescription(SensorEntityDescription):
    """Describes a server sensor."""

    value_fn: Callable[[Server, ServerMetrics | None], StateType | datetime]


@dataclass(frozen=True, kw_only=True)
class HetznerStorageBoxSensorEntityDescription(SensorEntityDescription):
    """Describes a Storage Box sensor."""

    value_fn: Callable[[StorageBox], StateType | datetime]
    attributes_fn: Callable[[StorageBox], Mapping[str, Any] | None] | None = None


def _status(value: str, options: list[str]) -> str | None:
    return value if value in options else None


def _percentage(part: int | float | None, total: int | float | None) -> float | None:
    if part is None or not total:
        return None
    return round(part / total * 100, 2)


def _cpu_usage(server: Server, metrics: ServerMetrics | None) -> float | None:
    """CPU usage of the whole server in %.

    The API reports usage per vCPU (100 = one full core), so normalise by cores.
    """
    if metrics is None or metrics.cpu is None:
        return None
    cores = server.cores or 1
    return round(min(metrics.cpu / cores, 100.0), 2)


def _metric(attr: str) -> Callable[[Server, ServerMetrics | None], float | None]:
    def value(server: Server, metrics: ServerMetrics | None) -> float | None:
        if metrics is None:
            return None
        return getattr(metrics, attr)

    return value


def _free_space(box: StorageBox) -> int | None:
    if box.capacity is None or box.size is None:
        return None
    return max(box.capacity - box.size, 0)


def _snapshot_count(box: StorageBox) -> int | None:
    return None if box.snapshots is None else len(box.snapshots)


def _subaccount_count(box: StorageBox) -> int | None:
    return None if box.subaccounts is None else len(box.subaccounts)


def _subaccount_attributes(box: StorageBox) -> dict[str, Any] | None:
    if box.subaccounts is None:
        return None
    return {"subaccounts": [_subaccount_info(sub) for sub in box.subaccounts]}


def _subaccount_info(sub: Subaccount) -> dict[str, Any]:
    return {
        "username": sub.username,
        "name": sub.name,
        "description": sub.description,
        "home_directory": sub.home_directory,
        "ssh": sub.ssh_enabled,
        "samba": sub.samba_enabled,
        "webdav": sub.webdav_enabled,
        "reachable_externally": sub.reachable_externally,
        "readonly": sub.readonly,
        "created": sub.created.isoformat() if sub.created else None,
        "managed": is_managed_subaccount(sub),
    }


def _last_snapshot(box: StorageBox) -> datetime | None:
    if not box.snapshots:
        return None
    return max((s.created for s in box.snapshots if s.created is not None), default=None)


SERVER_SENSORS: tuple[HetznerServerSensorEntityDescription, ...] = (
    HetznerServerSensorEntityDescription(
        key="status",
        translation_key="server_status",
        device_class=SensorDeviceClass.ENUM,
        options=SERVER_STATUSES,
        value_fn=lambda server, _: _status(server.status, SERVER_STATUSES),
    ),
    # Traffic counters reset at the start of each billing month.
    HetznerServerSensorEntityDescription(
        key="ingoing_traffic",
        translation_key="ingoing_traffic",
        device_class=SensorDeviceClass.DATA_SIZE,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfInformation.BYTES,
        suggested_unit_of_measurement=UnitOfInformation.GIBIBYTES,
        suggested_display_precision=2,
        value_fn=lambda server, _: server.ingoing_traffic,
    ),
    HetznerServerSensorEntityDescription(
        key="outgoing_traffic",
        translation_key="outgoing_traffic",
        device_class=SensorDeviceClass.DATA_SIZE,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfInformation.BYTES,
        suggested_unit_of_measurement=UnitOfInformation.GIBIBYTES,
        suggested_display_precision=2,
        value_fn=lambda server, _: server.outgoing_traffic,
    ),
    HetznerServerSensorEntityDescription(
        key="included_traffic_usage",
        translation_key="included_traffic_usage",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        value_fn=lambda server, _: _percentage(server.outgoing_traffic, server.included_traffic),
    ),
    HetznerServerSensorEntityDescription(
        key="cpu_usage",
        translation_key="cpu_usage",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        value_fn=_cpu_usage,
    ),
    HetznerServerSensorEntityDescription(
        key="network_in",
        translation_key="network_in",
        device_class=SensorDeviceClass.DATA_RATE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfDataRate.BYTES_PER_SECOND,
        suggested_unit_of_measurement=UnitOfDataRate.MEGABITS_PER_SECOND,
        suggested_display_precision=2,
        value_fn=_metric("network_in_bandwidth"),
    ),
    HetznerServerSensorEntityDescription(
        key="network_out",
        translation_key="network_out",
        device_class=SensorDeviceClass.DATA_RATE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfDataRate.BYTES_PER_SECOND,
        suggested_unit_of_measurement=UnitOfDataRate.MEGABITS_PER_SECOND,
        suggested_display_precision=2,
        value_fn=_metric("network_out_bandwidth"),
    ),
    HetznerServerSensorEntityDescription(
        key="disk_read",
        translation_key="disk_read",
        device_class=SensorDeviceClass.DATA_RATE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfDataRate.BYTES_PER_SECOND,
        suggested_unit_of_measurement=UnitOfDataRate.MEGABYTES_PER_SECOND,
        suggested_display_precision=2,
        value_fn=_metric("disk_read_bandwidth"),
    ),
    HetznerServerSensorEntityDescription(
        key="disk_write",
        translation_key="disk_write",
        device_class=SensorDeviceClass.DATA_RATE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfDataRate.BYTES_PER_SECOND,
        suggested_unit_of_measurement=UnitOfDataRate.MEGABYTES_PER_SECOND,
        suggested_display_precision=2,
        value_fn=_metric("disk_write_bandwidth"),
    ),
    HetznerServerSensorEntityDescription(
        key="disk_read_iops",
        translation_key="disk_read_iops",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="IOPS",
        suggested_display_precision=1,
        entity_registry_enabled_default=False,
        value_fn=_metric("disk_read_iops"),
    ),
    HetznerServerSensorEntityDescription(
        key="disk_write_iops",
        translation_key="disk_write_iops",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="IOPS",
        suggested_display_precision=1,
        entity_registry_enabled_default=False,
        value_fn=_metric("disk_write_iops"),
    ),
    HetznerServerSensorEntityDescription(
        key="network_in_packets",
        translation_key="network_in_packets",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="packets/s",
        suggested_display_precision=1,
        entity_registry_enabled_default=False,
        value_fn=_metric("network_in_pps"),
    ),
    HetznerServerSensorEntityDescription(
        key="network_out_packets",
        translation_key="network_out_packets",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="packets/s",
        suggested_display_precision=1,
        entity_registry_enabled_default=False,
        value_fn=_metric("network_out_pps"),
    ),
    HetznerServerSensorEntityDescription(
        key="ipv4_address",
        translation_key="ipv4_address",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda server, _: server.ipv4,
    ),
    HetznerServerSensorEntityDescription(
        key="ipv6_network",
        translation_key="ipv6_network",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda server, _: server.ipv6,
    ),
    HetznerServerSensorEntityDescription(
        key="server_type",
        translation_key="server_type",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda server, _: server.server_type,
    ),
    HetznerServerSensorEntityDescription(
        key="location",
        translation_key="location",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda server, _: server.location,
    ),
    HetznerServerSensorEntityDescription(
        key="created",
        translation_key="created",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda server, _: server.created,
    ),
)

STORAGE_BOX_SENSORS: tuple[HetznerStorageBoxSensorEntityDescription, ...] = (
    HetznerStorageBoxSensorEntityDescription(
        key="used_space",
        translation_key="used_space",
        device_class=SensorDeviceClass.DATA_SIZE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfInformation.BYTES,
        suggested_unit_of_measurement=UnitOfInformation.GIBIBYTES,
        suggested_display_precision=2,
        value_fn=lambda box: box.size,
    ),
    HetznerStorageBoxSensorEntityDescription(
        key="used_space_data",
        translation_key="used_space_data",
        device_class=SensorDeviceClass.DATA_SIZE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfInformation.BYTES,
        suggested_unit_of_measurement=UnitOfInformation.GIBIBYTES,
        suggested_display_precision=2,
        value_fn=lambda box: box.size_data,
    ),
    HetznerStorageBoxSensorEntityDescription(
        key="used_space_snapshots",
        translation_key="used_space_snapshots",
        device_class=SensorDeviceClass.DATA_SIZE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfInformation.BYTES,
        suggested_unit_of_measurement=UnitOfInformation.GIBIBYTES,
        suggested_display_precision=2,
        value_fn=lambda box: box.size_snapshots,
    ),
    HetznerStorageBoxSensorEntityDescription(
        key="capacity",
        translation_key="capacity",
        device_class=SensorDeviceClass.DATA_SIZE,
        native_unit_of_measurement=UnitOfInformation.BYTES,
        suggested_unit_of_measurement=UnitOfInformation.GIBIBYTES,
        suggested_display_precision=0,
        value_fn=lambda box: box.capacity,
    ),
    HetznerStorageBoxSensorEntityDescription(
        key="free_space",
        translation_key="free_space",
        device_class=SensorDeviceClass.DATA_SIZE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfInformation.BYTES,
        suggested_unit_of_measurement=UnitOfInformation.GIBIBYTES,
        suggested_display_precision=2,
        value_fn=_free_space,
    ),
    HetznerStorageBoxSensorEntityDescription(
        key="usage",
        translation_key="usage",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        value_fn=lambda box: _percentage(box.size, box.capacity),
    ),
    HetznerStorageBoxSensorEntityDescription(
        key="status",
        translation_key="storage_box_status",
        device_class=SensorDeviceClass.ENUM,
        options=STORAGE_BOX_STATUSES,
        value_fn=lambda box: _status(box.status, STORAGE_BOX_STATUSES),
    ),
    HetznerStorageBoxSensorEntityDescription(
        key="snapshot_count",
        translation_key="snapshot_count",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_snapshot_count,
    ),
    HetznerStorageBoxSensorEntityDescription(
        key="last_snapshot",
        translation_key="last_snapshot",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=_last_snapshot,
    ),
    HetznerStorageBoxSensorEntityDescription(
        key="subaccount_count",
        translation_key="subaccount_count",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_subaccount_count,
        attributes_fn=_subaccount_attributes,
    ),
    HetznerStorageBoxSensorEntityDescription(
        key="location",
        translation_key="location",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda box: box.location,
    ),
    HetznerStorageBoxSensorEntityDescription(
        key="hostname",
        translation_key="hostname",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda box: box.server,
    ),
)

BACKUP_LOCATION_SENSOR = SensorEntityDescription(
    key="backup_location",
    translation_key="backup_location",
    device_class=SensorDeviceClass.ENUM,
    options=BACKUP_METHODS,
    entity_category=EntityCategory.DIAGNOSTIC,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HetznerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Hetzner Cloud sensors."""
    cloud = entry.runtime_data.cloud
    server_descriptions = [
        description
        for description in SERVER_SENSORS
        if cloud.metrics_enabled or description.key not in METRIC_SENSOR_KEYS
    ]
    async_add_dynamic_entities(
        entry,
        cloud,
        lambda coordinator: coordinator.data.servers,
        lambda server_id: (
            HetznerServerSensor(cloud, server_id, description)
            for description in server_descriptions
        ),
        async_add_entities,
    )

    if (storage := entry.runtime_data.storage) is not None:
        async_add_dynamic_entities(
            entry,
            storage,
            lambda coordinator: coordinator.data.storage_boxes,
            lambda box_id: [
                *(
                    HetznerStorageBoxSensor(storage, box_id, description)
                    for description in STORAGE_BOX_SENSORS
                ),
                HetznerStorageBoxBackupSensor(storage, box_id, BACKUP_LOCATION_SENSOR),
            ],
            async_add_entities,
        )


class HetznerServerSensor(HetznerServerEntity, SensorEntity):
    """Sensor for a Hetzner Cloud server."""

    entity_description: HetznerServerSensorEntityDescription

    @property
    def available(self) -> bool:
        """Metric sensors are unavailable while no metrics are known."""
        if not super().available:
            return False
        return self.entity_description.key not in METRIC_SENSOR_KEYS or self.metrics is not None

    @property
    def native_value(self) -> StateType | datetime:
        """Return the sensor value."""
        return self.entity_description.value_fn(self.server, self.metrics)


class HetznerStorageBoxSensor(HetznerStorageBoxEntity, SensorEntity):
    """Sensor for a Hetzner Storage Box."""

    entity_description: HetznerStorageBoxSensorEntityDescription

    # A list of subaccounts would bloat the database with every change.
    _unrecorded_attributes = frozenset({"subaccounts"})

    @property
    def native_value(self) -> StateType | datetime:
        """Return the sensor value."""
        return self.entity_description.value_fn(self.storage_box)

    @property
    def extra_state_attributes(self) -> Mapping[str, Any] | None:
        """Return the extra attributes of the sensor, if it has any."""
        if (attributes_fn := self.entity_description.attributes_fn) is None:
            return None
        return attributes_fn(self.storage_box)


class HetznerStorageBoxBackupSensor(HetznerStorageBoxEntity, SensorEntity):
    """How this Storage Box is connected as backup location, if at all."""

    @property
    def native_value(self) -> str:
        """Return the configured backup method or ``none``."""
        for subentry in self.coordinator.config_entry.subentries.values():
            if (
                subentry.subentry_type == SUBENTRY_TYPE_BACKUP
                and subentry.data.get(CONF_STORAGE_BOX_ID) == self.box_id
            ):
                return str(subentry.data.get(CONF_METHOD))
        return "none"
