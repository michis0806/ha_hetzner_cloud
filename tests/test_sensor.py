"""Tests for the sensors: value and unit for a realistic and a sparse project."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import pytest
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hetzner_cloud.const import DOMAIN

from .common import FakeHetzner, Reply, advance, entity_id, load_fixture, make_box, make_server

SetupEntry = Callable[..., Awaitable[MockConfigEntry]]

DISABLED_BY_DEFAULT = (
    "sensor:server_1001_disk_read_iops",
    "sensor:server_1001_disk_write_iops",
    "sensor:server_1001_network_in_packets",
    "sensor:server_1001_network_out_packets",
    "sensor:server_1002_disk_read_iops",
)

# unique id suffix, state, unit of measurement
SERVER_1001 = [
    ("status", "running", None),
    ("ingoing_traffic", 5.0, "GiB"),
    ("outgoing_traffic", 2048.0, "GiB"),
    ("included_traffic_usage", 20.0, "%"),
    ("cpu_usage", 75.0, "%"),  # 150 % of one core on 2 cores
    ("network_in", 1.0, "Mbit/s"),  # 125000 B/s
    ("network_out", 2.0, "Mbit/s"),
    ("disk_read", 2.0, "MB/s"),
    ("disk_write", 0.5, "MB/s"),
    ("disk_read_iops", 12.5, "IOPS"),
    ("disk_write_iops", 7.0, "IOPS"),
    ("network_in_packets", 100.0, "packets/s"),
    ("network_out_packets", 200.0, "packets/s"),
    ("ipv4_address", "203.0.113.10", None),
    ("ipv6_network", "2001:db8:1::/64", None),
    ("server_type", "cx22", None),
    ("location", "fsn1", None),
    ("created", "2025-03-14T09:26:53+00:00", None),
]

SERVER_1002 = [
    ("status", "off", None),
    ("ingoing_traffic", STATE_UNKNOWN, "GiB"),  # null in the API
    ("outgoing_traffic", 1.0, "GiB"),
    ("included_traffic_usage", STATE_UNKNOWN, "%"),  # included traffic of 0: no division
    ("cpu_usage", STATE_UNAVAILABLE, "%"),  # not running: no metrics
    ("network_in", STATE_UNAVAILABLE, "Mbit/s"),
    ("disk_read_iops", STATE_UNAVAILABLE, "IOPS"),
    ("server_type", "cx32", None),
    ("location", "nbg1", None),
]

BOX_3001 = [
    ("used_space", 400e9 / 2**30, "GiB"),
    ("used_space_data", 300e9 / 2**30, "GiB"),
    ("used_space_snapshots", 100e9 / 2**30, "GiB"),
    ("capacity", 1e12 / 2**30, "GiB"),
    ("free_space", 600e9 / 2**30, "GiB"),
    ("usage", 40.0, "%"),
    ("status", "active", None),
    ("snapshot_count", 3, None),
    ("last_snapshot", "2026-03-01T10:30:00+00:00", None),
    ("subaccount_count", 0, None),
    ("location", "fsn1", None),
    ("hostname", "u900001.your-storagebox.de", None),
    ("backup_location", "none", None),
]


def _check(hass: HomeAssistant, prefix: str, rows: list[tuple[str, object, str | None]]) -> None:
    for key, expected, unit in rows:
        eid = entity_id(hass, "sensor", f"{prefix}_{key}")
        assert eid, f"no entity for {prefix}_{key}"
        state = hass.states.get(eid)
        assert state is not None, key
        if isinstance(expected, float):
            assert float(state.state) == pytest.approx(expected, rel=1e-6), key
        else:
            assert state.state == str(expected), key
        if state.state not in (STATE_UNAVAILABLE,) or unit:
            assert state.attributes.get("unit_of_measurement") == unit, key


async def test_realistic_server_sensors(hass: HomeAssistant, setup_entry: SetupEntry) -> None:
    await setup_entry(enabled=DISABLED_BY_DEFAULT)
    _check(hass, "server_1001", SERVER_1001)


async def test_stopped_server_sensors(hass: HomeAssistant, setup_entry: SetupEntry) -> None:
    await setup_entry(enabled=DISABLED_BY_DEFAULT)
    _check(hass, "server_1002", SERVER_1002)


async def test_realistic_storage_box_sensors(hass: HomeAssistant, setup_entry: SetupEntry) -> None:
    await setup_entry()
    _check(hass, "storage_box_3001", BOX_3001)


async def test_enum_sensors_offer_known_options(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    server = hass.states.get(entity_id(hass, "sensor", "server_1001_status"))
    assert {"running", "off", "migrating", "unknown"} <= set(server.attributes["options"])
    assert server.attributes["device_class"] == "enum"
    box = hass.states.get(entity_id(hass, "sensor", "storage_box_3001_status"))
    assert box.attributes["options"] == ["active", "initializing", "locked"]
    method = hass.states.get(entity_id(hass, "sensor", "storage_box_3001_backup_location"))
    assert method.attributes["options"] == ["none", "webdav", "smb"]


async def test_sensor_categories_and_defaults(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    registry = er.async_get(hass)
    for key in ("ipv4_address", "ipv6_network", "server_type", "location", "created"):
        assert (
            registry.async_get(entity_id(hass, "sensor", f"server_1001_{key}")).entity_category
            == "diagnostic"
        )
    for key in ("location", "hostname", "backup_location"):
        assert (
            registry.async_get(entity_id(hass, "sensor", f"storage_box_3001_{key}")).entity_category
            == "diagnostic"
        )
    for key in ("status", "cpu_usage", "network_in", "ingoing_traffic"):
        entry = registry.async_get(entity_id(hass, "sensor", f"server_1001_{key}"))
        assert entry.entity_category is None and entry.disabled_by is None
    for key in ("disk_read_iops", "disk_write_iops", "network_in_packets", "network_out_packets"):
        assert (
            registry.async_get(
                registry.async_get_entity_id("sensor", DOMAIN, f"server_1001_{key}")
            ).disabled_by
            is not None
        )


async def test_cpu_usage_is_capped_and_normalised(
    hass: HomeAssistant, setup_entry: SetupEntry, api: FakeHetzner
) -> None:
    api.servers = [
        make_server(1, "one-core", server_type={"name": "cx11", "cores": 1}),
        make_server(2, "no-cores", server_type={"name": "cx11", "cores": None}),
        make_server(3, "busy"),
    ]
    api.metrics["metrics"]["time_series"]["cpu"]["values"] = [[1767225660, "350.0"]]
    await setup_entry()
    assert (
        hass.states.get(entity_id(hass, "sensor", "server_1_cpu_usage")).state == "100.0"
    )  # capped
    assert (
        hass.states.get(entity_id(hass, "sensor", "server_2_cpu_usage")).state == "100.0"
    )  # unknown cores count as one
    assert (
        hass.states.get(entity_id(hass, "sensor", "server_3_cpu_usage")).state == "100.0"
    )  # 350 / 2 -> 175 -> capped


async def test_sparse_server_has_unknown_values_not_errors(
    hass: HomeAssistant, setup_entry: SetupEntry, api: FakeHetzner
) -> None:
    sparse = load_fixture("server_sparse")
    sparse["status"] = "running"  # a running server whose metrics came back sparse
    api.servers = [sparse]
    api.metrics = load_fixture("metrics_sparse")
    await setup_entry(enabled=("sensor:server_1003_disk_read_iops",))
    for key in (
        "ingoing_traffic",
        "outgoing_traffic",
        "included_traffic_usage",
        "ipv4_address",
        "ipv6_network",
        "location",
        "created",
        "cpu_usage",
        "disk_read",
        "network_out",
        "disk_read_iops",
    ):
        eid = entity_id(hass, "sensor", f"server_1003_{key}")
        assert hass.states.get(eid).state in (STATE_UNKNOWN, STATE_UNAVAILABLE), key
    # only series with data show a value; cores are unknown, but the cpu series is empty here
    assert (
        hass.states.get(entity_id(hass, "sensor", "server_1003_cpu_usage")).state == STATE_UNKNOWN
    )
    assert float(
        hass.states.get(entity_id(hass, "sensor", "server_1003_network_in")).state
    ) == pytest.approx(1.0)
    assert hass.states.get(entity_id(hass, "sensor", "server_1003_server_type")).state == "cx22"
    assert hass.states.get(entity_id(hass, "sensor", "server_1003_status")).state == "running"


async def test_unknown_server_status_is_unknown(
    hass: HomeAssistant, setup_entry: SetupEntry, api: FakeHetzner
) -> None:
    api.servers = [make_server(1, "odd", status="brand_new_status")]
    await setup_entry()
    assert hass.states.get(entity_id(hass, "sensor", "server_1_status")).state == STATE_UNKNOWN


async def test_sparse_storage_box(
    hass: HomeAssistant, setup_entry: SetupEntry, api: FakeHetzner
) -> None:
    api.boxes = [load_fixture("storage_box_sparse")]
    api.add("GET", r"/storage_boxes/\d+/snapshots", Reply(status=500))
    api.add("GET", r"/storage_boxes/\d+/subaccounts", Reply(status=500))
    await setup_entry()
    for key in (
        "used_space",
        "used_space_data",
        "used_space_snapshots",
        "capacity",
        "free_space",
        "usage",
        "status",
        "snapshot_count",
        "last_snapshot",
        "subaccount_count",
        "location",
        "hostname",
    ):
        eid = entity_id(hass, "sensor", f"storage_box_3002_{key}")
        assert hass.states.get(eid).state == STATE_UNKNOWN, key
    assert (
        hass.states.get(entity_id(hass, "sensor", "storage_box_3002_backup_location")).state
        == "none"
    )


async def test_box_without_snapshots(
    hass: HomeAssistant, setup_entry: SetupEntry, api: FakeHetzner
) -> None:
    api.snapshots = {"snapshots": []}
    await setup_entry()
    assert (
        hass.states.get(entity_id(hass, "sensor", "storage_box_3001_snapshot_count")).state == "0"
    )
    assert (
        hass.states.get(entity_id(hass, "sensor", "storage_box_3001_last_snapshot")).state
        == STATE_UNKNOWN
    )


async def test_usage_and_free_space_when_full(
    hass: HomeAssistant, setup_entry: SetupEntry, api: FakeHetzner
) -> None:
    api.boxes = [
        make_box(
            3001,
            "backup-box",
            stats={"size": 2_000_000_000_000, "size_data": 1, "size_snapshots": 1},
        )
    ]
    await setup_entry()
    assert (
        hass.states.get(entity_id(hass, "sensor", "storage_box_3001_free_space")).state == "0.0"
    )  # never negative
    assert hass.states.get(entity_id(hass, "sensor", "storage_box_3001_usage")).state == "200.0"


async def test_values_follow_updates(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    api.servers[0]["status"] = "off"
    api.servers[0]["outgoing_traffic"] = 4398046511104
    await advance(hass, 61)
    assert hass.states.get(entity_id(hass, "sensor", "server_1001_status")).state == "off"
    assert (
        float(hass.states.get(entity_id(hass, "sensor", "server_1001_outgoing_traffic")).state)
        == 4096.0
    )
    assert (
        hass.states.get(entity_id(hass, "sensor", "server_1001_cpu_usage")).state
        == STATE_UNAVAILABLE
    )


async def test_metric_sensors_unavailable_while_metrics_missing(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    api.fail("GET", r"/servers/1001/metrics", 500, "error_server")
    await advance(hass, 61)
    assert (
        hass.states.get(entity_id(hass, "sensor", "server_1001_cpu_usage")).state
        == STATE_UNAVAILABLE
    )
    assert hass.states.get(entity_id(hass, "sensor", "server_1001_status")).state == "running"
    assert (
        hass.states.get(entity_id(hass, "sensor", "server_1001_ingoing_traffic")).state
        != STATE_UNAVAILABLE
    )


def test_metric_value_functions_tolerate_missing_metrics() -> None:
    """Unreachable through the entities (they are unavailable then), kept as a safety net."""
    from custom_components.hetzner_cloud.api import Server
    from custom_components.hetzner_cloud.sensor import SERVER_SENSORS

    server = Server.from_api(load_fixture("server_sparse"))
    metric_sensors = [
        d for d in SERVER_SENSORS if d.key in {"network_in", "disk_write_iops", "cpu_usage"}
    ]
    assert len(metric_sensors) == 3
    assert all(description.value_fn(server, None) is None for description in metric_sensors)


# Subaccounts

SUBACCOUNTS_3001 = [
    {
        "username": "u900001-sub1",
        "name": "Home Assistant abcdef12",
        "description": "",
        "home_directory": "homeassistant/abcdef12",
        "ssh": False,
        "samba": False,
        "webdav": True,
        "reachable_externally": True,
        "readonly": False,
        "created": "2026-01-10T10:00:00+00:00",
        "managed": True,
    },
    {
        "username": "u900001-sub2",
        "name": "Camera upload",
        "description": "Garage camera, read only",
        "home_directory": "cameras/garage",
        "ssh": True,
        "samba": True,
        "webdav": False,
        "reachable_externally": False,
        "readonly": True,
        "created": "2026-02-05T08:30:00+00:00",
        "managed": False,
    },
    {
        "username": "u900001-sub3",
        "name": None,
        "description": "",
        "home_directory": "scratch",
        "ssh": False,
        "samba": False,
        "webdav": False,
        "reachable_externally": False,
        "readonly": False,
        "created": None,
        "managed": False,
    },
]


async def test_subaccount_sensor_lists_subaccounts(
    hass: HomeAssistant, setup_entry: SetupEntry, api: FakeHetzner
) -> None:
    api.subaccounts = load_fixture("storage_box_subaccounts")
    await setup_entry()
    eid = entity_id(hass, "sensor", "storage_box_3001_subaccount_count")
    state = hass.states.get(eid)
    assert state.state == "3"
    assert state.attributes["subaccounts"] == SUBACCOUNTS_3001
    assert er.async_get(hass).async_get(eid).entity_category == EntityCategory.DIAGNOSTIC
    # no hostnames or labels in the attribute
    assert all(
        "server" not in sub and "labels" not in sub for sub in state.attributes["subaccounts"]
    )


async def test_subaccount_sensor_without_subaccounts(
    hass: HomeAssistant, setup_entry: SetupEntry
) -> None:
    await setup_entry()
    state = hass.states.get(entity_id(hass, "sensor", "storage_box_3001_subaccount_count"))
    assert state.state == "0"
    assert state.attributes["subaccounts"] == []


async def test_subaccount_failure_keeps_box_and_snapshots(
    hass: HomeAssistant, setup_entry: SetupEntry, api: FakeHetzner
) -> None:
    api.fail("GET", r"/storage_boxes/\d+/subaccounts", 500, "error_server")
    entry = await setup_entry()
    assert entry.runtime_data.storage.last_update_success
    state = hass.states.get(entity_id(hass, "sensor", "storage_box_3001_subaccount_count"))
    assert state.state == STATE_UNKNOWN
    assert "subaccounts" not in state.attributes
    assert (
        hass.states.get(entity_id(hass, "sensor", "storage_box_3001_snapshot_count")).state == "3"
    )
    assert hass.states.get(entity_id(hass, "sensor", "storage_box_3001_used_space")).state != (
        STATE_UNKNOWN
    )


async def test_subaccount_list_is_not_recorded(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    eid = entity_id(hass, "sensor", "storage_box_3001_subaccount_count")
    entity = hass.data["entity_components"]["sensor"].get_entity(eid)
    assert "subaccounts" in entity._Entity__combined_unrecorded_attributes
    other = hass.data["entity_components"]["sensor"].get_entity(
        entity_id(hass, "sensor", "storage_box_3001_snapshot_count")
    )
    assert not other.extra_state_attributes
