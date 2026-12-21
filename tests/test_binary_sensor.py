"""Tests for the binary sensors."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from .common import FakeHetzner, advance, entity_id, load_fixture

SetupEntry = Callable[..., Awaitable[MockConfigEntry]]


@pytest.mark.parametrize(
    ("unique_id", "expected"),
    [
        ("server_1001_backups", "off"),  # backup_window null
        ("server_1001_rescue_mode", "off"),
        ("server_1001_locked", "off"),
        ("server_1001_delete_protection", "on"),
        ("server_1002_backups", "on"),  # backup_window "22-02"
        ("server_1002_rescue_mode", "on"),
        ("server_1002_locked", "on"),
        ("server_1002_delete_protection", "off"),
        ("storage_box_3001_snapshot_plan", "off"),
        ("storage_box_3001_reachable_externally", "off"),
        ("storage_box_3001_ssh_enabled", "on"),
        ("storage_box_3001_samba_enabled", "on"),
        ("storage_box_3001_webdav_enabled", "off"),
    ],
)
async def test_binary_sensor_states(
    hass: HomeAssistant, init_integration: MockConfigEntry, unique_id: str, expected: str
) -> None:
    eid = entity_id(hass, "binary_sensor", unique_id)
    assert eid, unique_id
    assert hass.states.get(eid).state == expected


async def test_diagnostic_category(hass: HomeAssistant, init_integration: MockConfigEntry) -> None:
    registry = er.async_get(hass)
    for key in (
        "server_1001_rescue_mode",
        "server_1001_locked",
        "server_1001_delete_protection",
        "storage_box_3001_ssh_enabled",
        "storage_box_3001_reachable_externally",
    ):
        assert (
            registry.async_get(entity_id(hass, "binary_sensor", key)).entity_category
            == "diagnostic"
        )
    for key in ("server_1001_backups", "storage_box_3001_snapshot_plan"):
        assert registry.async_get(entity_id(hass, "binary_sensor", key)).entity_category is None


async def test_null_fields_read_as_off(
    hass: HomeAssistant, setup_entry: SetupEntry, api: FakeHetzner
) -> None:
    api.servers = [load_fixture("server_sparse")]
    api.boxes = [load_fixture("storage_box_sparse")]
    await setup_entry()
    for key in (
        "server_1003_backups",
        "server_1003_rescue_mode",
        "server_1003_locked",
        "server_1003_delete_protection",
        "storage_box_3002_reachable_externally",
        "storage_box_3002_ssh_enabled",
        "storage_box_3002_samba_enabled",
        "storage_box_3002_webdav_enabled",
    ):
        assert hass.states.get(entity_id(hass, "binary_sensor", key)).state == "off", key
    assert (
        hass.states.get(entity_id(hass, "binary_sensor", "storage_box_3002_snapshot_plan")).state
        == "on"
    )


async def test_binary_sensors_follow_updates(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    api.servers[0]["rescue_enabled"] = True
    api.servers[0]["backup_window"] = "02-06"
    api.boxes[0]["snapshot_plan"] = {"max_snapshots": 3}
    api.boxes[0]["access_settings"]["webdav_enabled"] = True
    await advance(hass, 61)
    await advance(hass, 16 * 60)
    assert (
        hass.states.get(entity_id(hass, "binary_sensor", "server_1001_rescue_mode")).state == "on"
    )
    assert hass.states.get(entity_id(hass, "binary_sensor", "server_1001_backups")).state == "on"
    assert (
        hass.states.get(entity_id(hass, "binary_sensor", "storage_box_3001_snapshot_plan")).state
        == "on"
    )
    assert (
        hass.states.get(entity_id(hass, "binary_sensor", "storage_box_3001_webdav_enabled")).state
        == "on"
    )
