"""Diagnostics support for the Hetzner Cloud integration."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_API_TOKEN
from homeassistant.core import HomeAssistant

from .api import StorageBox
from .coordinator import HetznerConfigEntry

TO_REDACT = {
    CONF_API_TOKEN,
    "title",
    "name",
    "description",
    "username",
    "ipv4",
    "ipv6",
    "server",
    "system",
    "password",
    "share",
    "directory",
    "home_directory",
}


def _box_data(box: StorageBox) -> dict[str, Any]:
    """Return a Storage Box as a dict; redaction only descends into lists."""
    data = asdict(box)
    for key in ("snapshots", "subaccounts"):
        if data[key] is not None:
            data[key] = list(data[key])
    return data


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: HetznerConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    runtime = entry.runtime_data
    cloud = runtime.cloud
    storage = runtime.storage

    data: dict[str, Any] = {
        "entry": {
            "title": entry.title,
            "data": dict(entry.data),
            "options": dict(entry.options),
            "subentries": [
                {
                    "subentry_type": subentry.subentry_type,
                    "title": subentry.title,
                    "data": dict(subentry.data),
                }
                for subentry in entry.subentries.values()
            ],
        },
        "rate_limits": {url: asdict(limit) for url, limit in runtime.client.rate_limits.items()},
        "cloud": {
            "last_update_success": cloud.last_update_success,
            "update_interval": str(cloud.update_interval),
            "metrics_enabled": cloud.metrics_enabled,
            "servers": [asdict(server) for server in cloud.data.servers.values()],
            "metrics": {
                str(server_id): asdict(metrics) for server_id, metrics in cloud.data.metrics.items()
            },
        },
        "storage": None,
    }
    if storage is not None:
        data["storage"] = {
            "last_update_success": storage.last_update_success,
            "update_interval": str(storage.update_interval),
            "storage_boxes": [_box_data(box) for box in storage.data.storage_boxes.values()],
        }
    return async_redact_data(data, TO_REDACT)
