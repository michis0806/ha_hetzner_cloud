"""Tests for setup, unload and the device lifecycle."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from types import MappingProxyType

import pytest
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState, ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hetzner_cloud import async_remove_config_entry_device, async_remove_entry
from custom_components.hetzner_cloud import backup as backup_platform
from custom_components.hetzner_cloud.backup_target import async_create_auth_issue
from custom_components.hetzner_cloud.const import DOMAIN

from .common import (
    FakeHetzner,
    Reply,
    advance,
    entity_id,
    load_fixture,
    make_box,
    make_server,
    page_of,
    reauth_started,
)
from .const import BOX_ID, SERVER_ID, SERVER_OFF_ID, SUBACCOUNT_HOST, SUBACCOUNT_ID, SUBACCOUNT_USER

SetupEntry = Callable[..., Awaitable[MockConfigEntry]]


def _device(hass: HomeAssistant, identifier: str) -> dr.DeviceEntry | None:
    # async_get_device is deprecated in newer Home Assistant and its replacements are
    # missing in older ones: go through the entries of this integration
    registry = dr.async_get(hass)
    for entry in hass.config_entries.async_entries(DOMAIN):
        for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
            if (DOMAIN, identifier) in device.identifiers:
                return device
    return None


async def test_setup_creates_devices_and_entities(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    assert init_integration.state is ConfigEntryState.LOADED
    web = _device(hass, f"server_{SERVER_ID}")
    assert (web.name, web.model, web.manufacturer, web.serial_number, web.sw_version) == (
        "web-01",
        "cx22",
        "Hetzner",
        "1001",
        "Ubuntu 24.04",
    )
    box = _device(hass, f"storage_box_{BOX_ID}")
    assert (box.name, box.model, box.serial_number) == ("backup-box", "bx11", "3001")
    entities = er.async_entries_for_config_entry(er.async_get(hass), init_integration.entry_id)
    # 2 servers x (18 sensors + 4 binary sensors + 4 buttons + 1 switch) + a box (12 + 5 + 1)
    assert len(entities) == 2 * 27 + 18
    # defaults: expensive or dangerous actions and noisy metrics start disabled
    disabled = {e.unique_id for e in entities if e.disabled_by}
    assert {
        "server_1001_reset",
        "server_1001_power_off",
        "server_1001_create_snapshot",
        "server_1001_disk_read_iops",
        "server_1001_network_out_packets",
    } <= disabled
    assert (
        "server_1001_reboot" not in disabled and "storage_box_3001_create_snapshot" not in disabled
    )


async def test_unload_and_reload(hass: HomeAssistant, init_integration: MockConfigEntry) -> None:
    status = entity_id(hass, "sensor", "server_1001_status")
    assert await hass.config_entries.async_unload(init_integration.entry_id)
    assert init_integration.state is ConfigEntryState.NOT_LOADED
    assert hass.states.get(status).state == "unavailable"
    assert await hass.config_entries.async_setup(init_integration.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(status).state == "running"


@pytest.mark.parametrize(
    ("status", "fixture", "state", "reauth"),
    [
        (401, "error_unauthorized", ConfigEntryState.SETUP_ERROR, True),
        (403, "error_forbidden", ConfigEntryState.SETUP_ERROR, True),
        (403, "error_maintenance", ConfigEntryState.SETUP_RETRY, False),
        (429, "error_rate_limit", ConfigEntryState.SETUP_RETRY, False),
        (500, "error_server", ConfigEntryState.SETUP_RETRY, False),
        (503, None, ConfigEntryState.SETUP_RETRY, False),
    ],
)
async def test_cloud_failures_during_setup(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    api: FakeHetzner,
    status: int,
    fixture: str | None,
    state: ConfigEntryState,
    reauth: bool,
) -> None:
    api.fail("GET", "/servers", status, fixture)
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is state
    assert reauth_started(hass) is reauth


@pytest.mark.parametrize(
    "reply",
    [Reply(text="<html/>"), Reply(body={}), Reply(exc=TimeoutError())],
    ids=["html", "no-key", "timeout"],
)
async def test_garbage_during_setup_retries(
    hass: HomeAssistant, config_entry: MockConfigEntry, api: FakeHetzner, reply: Reply
) -> None:
    api.add("GET", "/servers", reply)
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY


@pytest.mark.parametrize(
    ("status", "fixture"),
    [
        (401, "error_unauthorized"),
        (403, "error_forbidden"),
        (404, None),
        (400, "error_password"),
        (403, "error_maintenance"),
    ],
)
async def test_token_without_storage_box_access_sets_up_servers_only(
    hass: HomeAssistant, setup_entry: SetupEntry, api: FakeHetzner, status: int, fixture: str | None
) -> None:
    api.fail("GET", "/storage_boxes", status, fixture)
    entry = await setup_entry()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.storage is None
    assert entity_id(hass, "sensor", "server_1001_status")
    assert _device(hass, f"storage_box_{BOX_ID}") is None
    assert api.count("GET", "/storage_boxes") == 1  # one probe, not polled afterwards
    await advance(hass, 16 * 60)
    assert api.count("GET", "/storage_boxes") == 1
    assert not [
        e
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if e.unique_id.startswith("storage_box")
    ]


@pytest.mark.parametrize(
    "reply",
    [
        Reply(status=429, body=load_fixture("error_rate_limit")),
        Reply(status=500, body=load_fixture("error_server")),
        Reply(exc=TimeoutError()),
        Reply(text="<html/>"),
    ],
    ids=["429", "500", "timeout", "html"],
)
async def test_transient_storage_failures_retry_setup(
    hass: HomeAssistant, config_entry: MockConfigEntry, api: FakeHetzner, reply: Reply
) -> None:
    api.add("GET", "/storage_boxes", reply)
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_project_without_any_resources(
    hass: HomeAssistant, setup_entry: SetupEntry, api: FakeHetzner
) -> None:
    api.servers = []
    api.boxes = []
    entry = await setup_entry()
    assert entry.state is ConfigEntryState.LOADED
    assert er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id) == []


async def test_metric_entities_are_removed_when_metrics_are_off(
    hass: HomeAssistant, setup_entry: SetupEntry
) -> None:
    registry = er.async_get(hass)
    entry = await setup_entry(server_metrics=False)
    for key in ("cpu_usage", "network_in", "disk_write", "network_out_packets", "disk_read_iops"):
        assert registry.async_get_entity_id("sensor", DOMAIN, f"server_1001_{key}") is None
    assert registry.async_get_entity_id("sensor", DOMAIN, "server_1001_status")
    assert registry.async_get_entity_id("sensor", DOMAIN, "server_1001_included_traffic_usage")
    assert entry.runtime_data.cloud.data.metrics == {}


async def test_leftover_metric_entities_are_cleaned_on_setup(
    hass: HomeAssistant, config_entry: MockConfigEntry, api: FakeHetzner
) -> None:
    registry = er.async_get(hass)
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(config_entry, options={"server_metrics": False})
    leftover = registry.async_get_or_create(
        "sensor", DOMAIN, "server_1001_cpu_usage", config_entry=config_entry
    )
    keep = registry.async_get_or_create(
        "sensor", DOMAIN, "storage_box_3001_usage", config_entry=config_entry
    )
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert registry.async_get(leftover.entity_id) is None
    assert registry.async_get(keep.entity_id) is not None


# Device lifecycle


async def test_device_is_removed_only_after_two_consecutive_absences(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    full = list(api.servers)
    gone = f"server_{SERVER_OFF_ID}"
    sensor = "server_1002_status"
    api.servers = full[:1]
    await advance(hass, 61)
    assert _device(hass, gone) is not None, "one absence is not enough"
    assert hass.states.get(entity_id(hass, "sensor", sensor)).state == "unavailable"
    # it comes back: the counter starts again
    api.servers = full
    await advance(hass, 61)
    assert hass.states.get(entity_id(hass, "sensor", sensor)).state == "off"
    api.servers = full[:1]
    await advance(hass, 61)
    assert _device(hass, gone) is not None, "an absence after a presence is a first absence"
    await advance(hass, 61)
    assert _device(hass, gone) is None
    assert entity_id(hass, "sensor", sensor) is None
    assert entity_id(hass, "switch", "server_1002_power") is None
    assert _device(hass, f"server_{SERVER_ID}") is not None


async def test_failed_updates_do_not_count_as_absences(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    full = list(api.servers)
    api.servers = full[:1]
    await advance(hass, 61)
    api.add("GET", "/servers", Reply(status=500))
    for _ in range(3):
        await advance(hass, 400)
    assert _device(hass, f"server_{SERVER_OFF_ID}") is not None
    api.add("GET", "/servers", lambda req: page_of("servers", full[:1], req))
    await advance(hass, 400)
    assert _device(hass, f"server_{SERVER_OFF_ID}") is None


async def test_storage_box_device_removal_needs_two_absences(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    api.boxes = []
    await advance(hass, 16 * 60)
    assert _device(hass, f"storage_box_{BOX_ID}") is not None
    assert (
        hass.states.get(entity_id(hass, "sensor", "storage_box_3001_usage")).state == "unavailable"
    )
    await advance(hass, 16 * 60)
    assert _device(hass, f"storage_box_{BOX_ID}") is None
    assert entity_id(hass, "sensor", "storage_box_3001_usage") is None
    assert entity_id(hass, "button", "storage_box_3001_create_snapshot") is None


async def test_device_name_and_model_follow_hetzner(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    api.servers[0]["name"] = "web-renamed"
    api.servers[0]["server_type"] = {**api.servers[0]["server_type"], "name": "cx42"}
    api.boxes[0]["name"] = "box-renamed"
    api.boxes[0]["storage_box_type"] = {**api.boxes[0]["storage_box_type"], "name": "bx21"}
    await advance(hass, 61)
    await advance(hass, 16 * 60)
    web = _device(hass, f"server_{SERVER_ID}")
    box = _device(hass, f"storage_box_{BOX_ID}")
    assert (web.name, web.model) == ("web-renamed", "cx42")
    assert (box.name, box.model) == ("box-renamed", "bx21")


async def test_new_resources_get_entities(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    assert entity_id(hass, "sensor", "server_1010_status") is None
    api.servers = [*api.servers, make_server(1010, "new-01")]
    api.boxes = [*api.boxes, make_box(3010, "new-box")]
    await advance(hass, 61)
    await advance(hass, 16 * 60)
    assert hass.states.get(entity_id(hass, "sensor", "server_1010_status")).state == "running"
    assert entity_id(hass, "switch", "server_1010_power")
    assert entity_id(hass, "button", "server_1010_reboot")
    assert entity_id(hass, "binary_sensor", "server_1010_locked")
    assert hass.states.get(entity_id(hass, "sensor", "storage_box_3010_status")).state == "active"
    assert _device(hass, "server_1010") is not None


async def test_returning_resource_is_added_again_once(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    full = list(api.servers)
    api.servers = full[:1]
    await advance(hass, 61)
    await advance(hass, 61)
    assert entity_id(hass, "sensor", "server_1002_status") is None
    api.servers = full
    await advance(hass, 61)
    assert hass.states.get(entity_id(hass, "sensor", "server_1002_status")).state == "off"


async def test_remove_config_entry_device(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    registry = dr.async_get(hass)
    live_server = _device(hass, f"server_{SERVER_ID}")
    live_box = _device(hass, f"storage_box_{BOX_ID}")
    assert await async_remove_config_entry_device(hass, init_integration, live_server) is False
    assert await async_remove_config_entry_device(hass, init_integration, live_box) is False
    deleted = registry.async_get_or_create(
        config_entry_id=init_integration.entry_id, identifiers={(DOMAIN, "server_9999")}
    )
    assert await async_remove_config_entry_device(hass, init_integration, deleted) is True
    foreign = registry.async_get_or_create(
        config_entry_id=init_integration.entry_id, identifiers={("other", f"server_{SERVER_ID}")}
    )
    assert await async_remove_config_entry_device(hass, init_integration, foreign) is True


async def test_remove_device_without_storage(
    hass: HomeAssistant, setup_entry: SetupEntry, api: FakeHetzner
) -> None:
    api.fail("GET", "/storage_boxes", 403, "error_forbidden")
    entry = await setup_entry()
    stale = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"storage_box_{BOX_ID}")}
    )
    assert await async_remove_config_entry_device(hass, entry, stale) is True
    # devices with unrelated identifiers of this domain are never touched by the sync
    odd = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "server_notanumber")}
    )
    await advance(hass, 61)
    await advance(hass, 61)
    assert dr.async_get(hass).async_get(odd.id) is not None


# Backup target tracking


def _subentry(**data: object) -> ConfigSubentry:
    base = {
        "storage_box_id": BOX_ID,
        "method": "webdav",
        "managed": True,
        "subaccount_id": SUBACCOUNT_ID,
        "server": SUBACCOUNT_HOST,
        "username": SUBACCOUNT_USER,
        "password": "Zx-secret-Pass.1",
        "directory": "",
        "share": SUBACCOUNT_USER,
    }
    return ConfigSubentry(
        data=MappingProxyType({**base, **data}),
        subentry_type="backup_target",
        title="backup-box (WebDAV)",
        unique_id=f"storage_box_{BOX_ID}",
    )


async def test_backup_listeners_follow_entry_state_and_subentries(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    notified: list[int] = []
    remove = backup_platform.async_register_backup_agents_listener(
        hass, listener=lambda: notified.append(1)
    )
    sub = _subentry()
    hass.config_entries.async_add_subentry(init_integration, sub)
    await hass.async_block_till_done()
    assert len(notified) == 1
    assert (
        hass.states.get(entity_id(hass, "sensor", "storage_box_3001_backup_location")).state
        == "webdav"
    )

    hass.config_entries.async_update_subentry(
        init_integration, sub, data={**sub.data, "directory": "x"}
    )
    await hass.async_block_till_done()
    assert len(notified) == 2
    # unrelated changes of the entry do not notify
    hass.config_entries.async_update_entry(init_integration, title="Renamed")
    await hass.async_block_till_done()
    assert len(notified) == 2

    hass.config_entries.async_update_subentry(
        init_integration, sub, data={**sub.data, "method": "smb"}
    )
    await hass.async_block_till_done()
    assert (
        hass.states.get(entity_id(hass, "sensor", "storage_box_3001_backup_location")).state
        == "smb"
    )

    hass.config_entries.async_remove_subentry(init_integration, sub.subentry_id)
    await hass.async_block_till_done()
    assert (
        hass.states.get(entity_id(hass, "sensor", "storage_box_3001_backup_location")).state
        == "none"
    )
    count = len(notified)
    # unloading does not change the agents (they do not need the API) ...
    await hass.config_entries.async_unload(init_integration.entry_id)
    await hass.async_block_till_done()
    assert len(notified) == count
    remove()


async def test_agents_follow_disabling_and_removal_of_the_entry(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    notified: list[int] = []
    remove = backup_platform.async_register_backup_agents_listener(
        hass, listener=lambda: notified.append(1)
    )
    hass.config_entries.async_add_subentry(init_integration, _subentry())
    await hass.async_block_till_done()
    assert len(await backup_platform.async_get_backup_agents(hass)) == 1
    notified.clear()

    await hass.config_entries.async_set_disabled_by(
        init_integration.entry_id, ConfigEntryDisabler.USER
    )
    await hass.async_block_till_done()
    assert notified and await backup_platform.async_get_backup_agents(hass) == []
    notified.clear()
    await hass.config_entries.async_set_disabled_by(init_integration.entry_id, None)
    await hass.async_block_till_done()
    assert notified and len(await backup_platform.async_get_backup_agents(hass)) == 1
    notified.clear()

    await hass.config_entries.async_remove(init_integration.entry_id)
    await hass.async_block_till_done()
    assert notified and await backup_platform.async_get_backup_agents(hass) == []
    remove()


async def test_agents_stay_while_the_api_fails(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    """A Cloud API outage or an expired token must not stop WebDAV backups."""
    hass.config_entries.async_add_subentry(init_integration, _subentry())
    await hass.async_block_till_done()
    notified: list[int] = []
    remove = backup_platform.async_register_backup_agents_listener(
        hass, listener=lambda: notified.append(1)
    )
    api.fail("GET", "/servers", 401, "error_unauthorized")
    await hass.config_entries.async_reload(init_integration.entry_id)
    await hass.async_block_till_done()
    assert init_integration.state is ConfigEntryState.SETUP_ERROR
    api.fail("GET", "/servers", 500, "error_server")
    await hass.config_entries.async_reload(init_integration.entry_id)
    await hass.async_block_till_done()
    assert init_integration.state is ConfigEntryState.SETUP_RETRY
    assert notified == []
    (agent,) = await backup_platform.async_get_backup_agents(hass)
    assert agent.unique_id in init_integration.subentries
    remove()


async def test_auth_issues_are_cleared_with_their_target_or_entry(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    first, second = _subentry(), _subentry(storage_box_id=9)
    object.__setattr__(second, "unique_id", "storage_box_9")
    for sub in (first, second):
        hass.config_entries.async_add_subentry(init_integration, sub)
        async_create_auth_issue(hass, sub.subentry_id, sub.title)
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"storage_access_lost_{init_integration.entry_id}",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="storage_access_lost",
    )
    issues = ir.async_get(hass)
    # deleted from the entry's page, not through the integration's own flow
    hass.config_entries.async_remove_subentry(init_integration, first.subentry_id)
    await hass.async_block_till_done()
    assert issues.async_get_issue(DOMAIN, f"backup_auth_{first.subentry_id}") is None
    assert issues.async_get_issue(DOMAIN, f"backup_auth_{second.subentry_id}") is not None

    await hass.config_entries.async_remove(init_integration.entry_id)
    await hass.async_block_till_done()
    assert issues.async_get_issue(DOMAIN, f"backup_auth_{second.subentry_id}") is None
    assert (
        issues.async_get_issue(DOMAIN, f"storage_access_lost_{init_integration.entry_id}") is None
    )


async def test_issues_are_cleared_when_an_entry_is_removed_that_never_loaded(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    """``async_remove_entry`` also works without the tracking of a loaded integration."""
    config_entry.add_to_hass(hass)
    sub = _subentry()
    hass.config_entries.async_add_subentry(config_entry, sub)
    async_create_auth_issue(hass, sub.subentry_id, sub.title)
    await async_remove_entry(hass, config_entry)
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"backup_auth_{sub.subentry_id}") is None


async def test_unrelated_subentry_types_are_ignored(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    notified: list[int] = []
    remove = backup_platform.async_register_backup_agents_listener(
        hass, listener=lambda: notified.append(1)
    )
    other = ConfigSubentry(
        data=MappingProxyType({"a": 1}), subentry_type="something_else", title="x", unique_id="x"
    )
    hass.config_entries.async_add_subentry(init_integration, other)
    await hass.async_block_till_done()
    assert notified == []
    remove()


async def test_backup_target_changes_without_storage_access(
    hass: HomeAssistant, setup_entry: SetupEntry, api: FakeHetzner
) -> None:
    api.fail("GET", "/storage_boxes", 403, "error_forbidden")
    entry = await setup_entry()
    notified: list[int] = []
    remove = backup_platform.async_register_backup_agents_listener(
        hass, listener=lambda: notified.append(1)
    )
    hass.config_entries.async_add_subentry(entry, _subentry())
    await hass.async_block_till_done()
    assert notified == [1]
    remove()


async def test_remove_device_of_an_entry_that_is_not_loaded(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """The device registry websocket API does not require a loaded entry."""
    device = _device(hass, f"server_{SERVER_ID}")
    assert await hass.config_entries.async_unload(init_integration.entry_id)
    assert init_integration.state is ConfigEntryState.NOT_LOADED
    # Nothing is known about the resources: removal is allowed (the device
    # comes back on the next load if the server still exists)
    assert await async_remove_config_entry_device(hass, init_integration, device) is True
