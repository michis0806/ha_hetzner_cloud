"""Tests for the cloud and storage coordinators (polling, failures, budget)."""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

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
from .const import BOX_ID, SERVER_ID, SERVER_OFF_ID

SetupEntry = Callable[..., Awaitable[MockConfigEntry]]


def _devices(hass: HomeAssistant, entry: MockConfigEntry) -> int:
    return len(dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id))


async def test_successful_update_populates_data(init_integration: MockConfigEntry) -> None:
    cloud = init_integration.runtime_data.cloud
    assert set(cloud.data.servers) == {SERVER_ID, SERVER_OFF_ID}
    # metrics only for running servers
    assert set(cloud.data.metrics) == {SERVER_ID}
    assert cloud.data.metrics[SERVER_ID].cpu == 150.0
    assert cloud.update_interval == timedelta(seconds=60)


async def test_metrics_are_only_requested_for_running_servers(
    init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    assert [r.path for r in api.calls("GET", r"/servers/\d+/metrics")] == [
        f"/servers/{SERVER_ID}/metrics"
    ]


async def test_metrics_disabled_makes_no_metric_requests(
    setup_entry: SetupEntry, api: FakeHetzner
) -> None:
    entry = await setup_entry(server_metrics=False)
    assert api.count("GET", r"/servers/\d+/metrics") == 0
    assert entry.runtime_data.cloud.data.metrics == {}


@pytest.mark.parametrize(
    ("status", "fixture"),
    [(401, "error_unauthorized"), (403, "error_forbidden")],
)
async def test_auth_problems_start_reauth(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    status: int,
    fixture: str,
) -> None:
    api.fail("GET", "/servers", status, fixture)
    await advance(hass, 61)
    assert reauth_started(hass)
    assert not init_integration.runtime_data.cloud.last_update_success
    assert init_integration.runtime_data.cloud.last_exception.translation_key == "invalid_auth"


@pytest.mark.parametrize(
    ("status", "fixture", "key"),
    [
        (403, "error_maintenance", "maintenance"),
        (403, "error_resource_limit", "update_failed"),
        (500, "error_server", "update_failed"),
        (502, None, "update_failed"),
        (400, "error_password", "update_failed"),
    ],
)
async def test_transient_failures_do_not_start_reauth(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    status: int,
    fixture: str | None,
    key: str,
) -> None:
    api.fail("GET", "/servers", status, fixture)
    await advance(hass, 61)
    cloud = init_integration.runtime_data.cloud
    assert not cloud.last_update_success
    assert cloud.last_exception.translation_key == key
    assert not reauth_started(hass)
    assert init_integration.state is ConfigEntryState.LOADED
    if key == "update_failed":
        assert cloud.last_exception.translation_placeholders["error"]


@pytest.mark.parametrize(
    "reply",
    [Reply(text="<html>captive portal</html>"), Reply(body={}), Reply(body={"servers": None})],
    ids=["html", "no-key", "null-list"],
)
async def test_malformed_body_fails_update_and_keeps_devices(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner, reply: Reply
) -> None:
    devices = _devices(hass, init_integration)
    for _ in range(3):  # also after repeated failures
        api.add("GET", "/servers", reply)
        await advance(hass, 400)
        assert not init_integration.runtime_data.cloud.last_update_success
    assert _devices(hass, init_integration) == devices
    assert entity_id(hass, "sensor", "server_1001_status")
    assert hass.states.get(entity_id(hass, "sensor", "server_1001_status")).state == "unavailable"
    # and everything comes back with the next good answer
    api.add("GET", "/servers", lambda req: page_of("servers", api.servers, req))
    await advance(hass, 400)
    assert hass.states.get(entity_id(hass, "sensor", "server_1001_status")).state == "running"


@pytest.mark.parametrize(
    ("reset_in", "expected"),
    [(3, 10.0), (300, 300.0), (100_000, 900.0)],
)
async def test_rate_limit_retry_after_is_clamped(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    reset_in: int,
    expected: float,
) -> None:
    api.fail(
        "GET",
        "/servers",
        429,
        "error_rate_limit",
        headers={"RateLimit-Reset": str(int(time.time()) + reset_in)},
    )
    await advance(hass, 61)
    cloud = init_integration.runtime_data.cloud
    assert not cloud.last_update_success
    assert cloud.last_exception.translation_key == "rate_limited"
    assert cloud.last_exception.retry_after == pytest.approx(expected, abs=2)


async def test_rate_limit_without_reset_header(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    api.fail("GET", "/servers", 429, "error_rate_limit")
    await advance(hass, 61)
    assert init_integration.runtime_data.cloud.last_exception.retry_after is None


# Metrics


async def test_metrics_failure_of_one_server_is_isolated_and_logged_once(
    hass: HomeAssistant, setup_entry: SetupEntry, api: FakeHetzner, caplog: pytest.LogCaptureFixture
) -> None:
    api.servers = [make_server(1, "a"), make_server(2, "b"), make_server(3, "c")]
    api.fail("GET", r"/servers/2/metrics", 500, "error_server")
    caplog.set_level(logging.INFO)
    entry = await setup_entry()
    cloud = entry.runtime_data.cloud
    assert set(cloud.data.metrics) == {1, 3} and cloud.last_update_success
    await advance(hass, 61)
    await advance(hass, 61)
    assert sum("Could not fetch metrics of server 2" in r.message for r in caplog.records) == 1
    assert hass.states.get(entity_id(hass, "sensor", "server_2_cpu_usage")).state == "unavailable"
    assert hass.states.get(entity_id(hass, "sensor", "server_3_cpu_usage")).state == "75.0"
    # recovery is announced once
    api.add("GET", r"/servers/2/metrics", lambda _: Reply(body=api.metrics))
    await advance(hass, 61)
    assert 2 in cloud.data.metrics
    assert sum("Metrics of server 2 are available again" in r.message for r in caplog.records) == 1


@pytest.mark.parametrize(
    "failure",
    [Reply(status=404), Reply(text="<html/>"), Reply(exc=TimeoutError()), Reply(status=500)],
    ids=["404", "html", "timeout", "500"],
)
async def test_metrics_failures_never_fail_the_update(
    setup_entry: SetupEntry, api: FakeHetzner, failure: Reply
) -> None:
    api.add("GET", r"/servers/\d+/metrics", failure)
    entry = await setup_entry()
    cloud = entry.runtime_data.cloud
    assert cloud.last_update_success
    assert cloud.data.metrics == {}
    assert set(cloud.data.servers) == {SERVER_ID, SERVER_OFF_ID}


async def test_metrics_object_without_series_gives_empty_sample(
    setup_entry: SetupEntry, api: FakeHetzner
) -> None:
    api.metrics = {"metrics": None}
    entry = await setup_entry()
    assert entry.runtime_data.cloud.data.metrics[SERVER_ID].cpu is None


async def test_metrics_rate_limit_fails_update_with_backoff(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    api.fail(
        "GET",
        r"/servers/\d+/metrics",
        429,
        "error_rate_limit",
        headers={"RateLimit-Reset": str(int(time.time()) + 300)},
    )
    await advance(hass, 61)
    cloud = init_integration.runtime_data.cloud
    assert not cloud.last_update_success
    assert cloud.last_exception.translation_key == "rate_limited"
    assert 290 <= cloud.last_exception.retry_after <= 300


# Request budget


@pytest.mark.parametrize(
    ("limit", "metrics", "servers", "expected"),
    [
        (None, True, 80, 164),  # 2 pages + 80 metric calls = 82 per cycle, half of 3600/h
        (7200, True, 80, 82),
        (3600, False, 80, 60),  # 2 requests per cycle: nothing to stretch
        (None, True, 2, 60),
        (600, True, 5, 72),  # 1 + 5 = 6 requests, half of 600/h -> 6 * 3600 / 300
    ],
)
async def test_interval_is_stretched_to_the_request_budget(
    setup_entry: SetupEntry,
    api: FakeHetzner,
    caplog: pytest.LogCaptureFixture,
    limit: int | None,
    metrics: bool,
    servers: int,
    expected: int,
) -> None:
    api.servers = [make_server(i, f"n{i}") for i in range(1, servers + 1)]

    def reply(request: Any) -> Reply:
        base = page_of("servers", api.servers, request)
        if limit:
            base.headers = {
                "RateLimit-Limit": str(limit),
                "RateLimit-Remaining": str(limit - 1),
                "RateLimit-Reset": str(int(time.time())),
            }
        return base

    api.add("GET", "/servers", reply)
    caplog.set_level(logging.WARNING)
    entry = await setup_entry(server_metrics=metrics)
    assert entry.runtime_data.cloud.update_interval == timedelta(seconds=expected)
    warned = sum("using an update interval" in r.message for r in caplog.records)
    assert warned == (1 if expected > 60 else 0)


async def test_stretch_warning_is_logged_once_and_interval_recovers(
    hass: HomeAssistant, setup_entry: SetupEntry, api: FakeHetzner, caplog: pytest.LogCaptureFixture
) -> None:
    api.servers = [make_server(i, f"n{i}") for i in range(1, 81)]
    caplog.set_level(logging.WARNING)
    entry = await setup_entry()
    cloud = entry.runtime_data.cloud
    assert cloud.update_interval == timedelta(seconds=164)
    await advance(hass, 170)
    await advance(hass, 170)
    assert sum("using an update interval" in r.message for r in caplog.records) == 1
    # servers disappear: back to the configured interval
    api.servers = [make_server(1, "n1")]
    await advance(hass, 170)
    assert cloud.update_interval == timedelta(seconds=60)


async def test_configured_interval_larger_than_budget_is_kept(
    setup_entry: SetupEntry, api: FakeHetzner
) -> None:
    api.servers = [make_server(i, f"n{i}") for i in range(1, 81)]
    entry = await setup_entry(
        cloud_scan_interval=600, server_metrics=True, storage_scan_interval=15
    )
    assert entry.runtime_data.cloud.update_interval == timedelta(seconds=600)


# Storage coordinator


async def test_storage_list_is_fetched_once_during_setup(
    init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    assert api.count("GET", "/storage_boxes") == 1
    storage = init_integration.runtime_data.storage
    box = storage.data.storage_boxes[BOX_ID]
    assert [s.id for s in box.snapshots] == [1, 2, 3]


async def test_storage_polls_again_after_its_interval(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    api.boxes[0]["stats"]["size"] = 500_000_000_000
    await advance(hass, 16 * 60)
    assert api.count("GET", "/storage_boxes") == 2
    assert init_integration.runtime_data.storage.data.storage_boxes[BOX_ID].size == 500_000_000_000


async def test_snapshot_failure_leaves_box_without_snapshot_data(
    hass: HomeAssistant, setup_entry: SetupEntry, api: FakeHetzner
) -> None:
    api.fail("GET", r"/storage_boxes/\d+/snapshots", 500, "error_server")
    entry = await setup_entry()
    storage = entry.runtime_data.storage
    assert storage.last_update_success
    assert storage.data.storage_boxes[BOX_ID].snapshots is None
    assert (
        hass.states.get(entity_id(hass, "sensor", "storage_box_3001_snapshot_count")).state
        == "unknown"
    )


@pytest.mark.parametrize(
    ("status", "fixture"), [(401, "error_unauthorized"), (403, "error_forbidden")]
)
async def test_storage_access_lost_creates_and_clears_issue(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    status: int,
    fixture: str,
) -> None:
    issue_id = f"storage_access_lost_{init_integration.entry_id}"
    api.fail("GET", "/storage_boxes", status, fixture)
    await advance(hass, 16 * 60)
    assert not init_integration.runtime_data.storage.last_update_success
    assert init_integration.runtime_data.cloud.last_update_success
    assert not reauth_started(hass)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None and issue.translation_key == "storage_access_lost"
    assert issue.translation_placeholders == {"name": init_integration.title}
    assert (
        init_integration.runtime_data.storage.last_exception.translation_key
        == "storage_access_lost"
    )
    # access returns
    api.add("GET", "/storage_boxes", lambda req: page_of("storage_boxes", api.boxes, req))
    await advance(hass, 16 * 60)
    assert init_integration.runtime_data.storage.last_update_success
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_storage_rate_limit_and_server_errors(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    storage = init_integration.runtime_data.storage
    api.fail(
        "GET",
        "/storage_boxes",
        429,
        "error_rate_limit",
        headers={"RateLimit-Reset": str(int(time.time()) + 100)},
    )
    await advance(hass, 16 * 60)
    assert storage.last_exception.translation_key == "rate_limited"
    assert 90 <= storage.last_exception.retry_after <= 100
    api.fail("GET", "/storage_boxes", 500, "error_server")
    await advance(hass, 16 * 60)
    assert storage.last_exception.translation_key == "update_failed"
    assert (
        ir.async_get(hass).async_get_issue(
            DOMAIN, f"storage_access_lost_{init_integration.entry_id}"
        )
        is None
    )
    api.add("GET", "/storage_boxes", Reply(text="<html/>"))
    await advance(hass, 16 * 60)
    assert not storage.last_update_success
    assert (
        hass.states.get(entity_id(hass, "sensor", "storage_box_3001_usage")).state == "unavailable"
    )


async def test_multi_page_storage_boxes(setup_entry: SetupEntry, api: FakeHetzner) -> None:
    api.boxes = [make_box(3000 + i, f"box-{i}") for i in range(1, 76)]
    entry = await setup_entry()
    assert len(entry.runtime_data.storage.data.storage_boxes) == 75
    assert api.count("GET", "/storage_boxes") == 2


async def test_subaccounts_are_fetched_with_the_snapshots(
    hass: HomeAssistant, setup_entry: SetupEntry, api: FakeHetzner
) -> None:
    api.subaccounts = load_fixture("storage_box_subaccounts")
    entry = await setup_entry()
    box = entry.runtime_data.storage.data.storage_boxes[BOX_ID]
    assert [s.username for s in box.subaccounts] == ["u900001-sub1", "u900001-sub2", "u900001-sub3"]
    assert api.count("GET", r"/storage_boxes/3001/subaccounts") == 1
    assert api.count("GET", r"/storage_boxes/3001/snapshots") == 1
    # one more request per box and cycle, without pagination parameters
    assert api.calls("GET", r"/storage_boxes/3001/subaccounts")[0].query == {}
    await advance(hass, 16 * 60)
    assert api.count("GET", r"/storage_boxes/3001/subaccounts") == 2
    assert api.count("GET", r"/storage_boxes/3001/snapshots") == 2


async def test_subaccount_failure_does_not_touch_snapshots(
    setup_entry: SetupEntry, api: FakeHetzner
) -> None:
    api.fail("GET", r"/storage_boxes/\d+/subaccounts", 500, "error_server")
    storage = (await setup_entry()).runtime_data.storage
    assert storage.last_update_success
    box = storage.data.storage_boxes[BOX_ID]
    assert box.subaccounts is None
    assert [s.id for s in box.snapshots] == [1, 2, 3]


async def test_snapshot_failure_does_not_touch_subaccounts(
    setup_entry: SetupEntry, api: FakeHetzner
) -> None:
    api.subaccounts = load_fixture("storage_box_subaccounts")
    api.fail("GET", r"/storage_boxes/\d+/snapshots", 500, "error_server")
    box = (await setup_entry()).runtime_data.storage.data.storage_boxes[BOX_ID]
    assert box.snapshots is None
    assert len(box.subaccounts) == 3
