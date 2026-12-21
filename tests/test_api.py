"""Tests for the Hetzner API client (parsing, errors, pagination, actions)."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import aiohttp
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.hetzner_cloud import api as api_module
from custom_components.hetzner_cloud.api import (
    Action,
    HetznerActionError,
    HetznerAuthenticationError,
    HetznerClient,
    HetznerConnectionError,
    HetznerError,
    HetznerForbiddenError,
    HetznerMaintenanceError,
    HetznerNotFoundError,
    HetznerProtocolError,
    HetznerRateLimitError,
    HetznerResourceLimitError,
    Server,
    ServerMetrics,
    StorageBox,
    Subaccount,
    _latest_sample,
)

from .common import FakeHetzner, Reply, action_body, load_fixture, make_server, page_of
from .const import BOX_ID, CLOUD, HETZNER, SERVER_ID, SUBACCOUNT_ID, TOKEN


@pytest.fixture
def client(hass: HomeAssistant, api: FakeHetzner) -> HetznerClient:
    """A client using the mocked session."""
    return HetznerClient(async_get_clientsession(hass), TOKEN)


async def test_servers_are_parsed(client: HetznerClient) -> None:
    servers = await client.async_get_servers()
    web, db = servers
    assert (web.id, web.name, web.status, web.server_type) == (
        SERVER_ID,
        "web-01",
        "running",
        "cx22",
    )
    assert (web.cores, web.memory, web.disk, web.cpu_type, web.architecture) == (
        2,
        4.0,
        40,
        "shared",
        "x86",
    )
    assert (web.location, web.city, web.country) == ("fsn1", "Falkenstein", "DE")
    assert (web.ipv4, web.ipv6) == ("203.0.113.10", "2001:db8:1::/64")
    assert web.image == "Ubuntu 24.04"
    assert (web.ingoing_traffic, web.outgoing_traffic, web.included_traffic) == (
        5368709120,
        2199023255552,
        10995116277760,
    )
    assert web.backup_window is None and not web.rescue_enabled and not web.locked
    assert web.delete_protection and not web.rebuild_protection
    assert web.created == datetime(2025, 3, 14, 9, 26, 53, tzinfo=UTC)
    # null and missing fields
    assert db.image == "debian-12"  # no description: falls back to the name
    assert db.ingoing_traffic is None and db.included_traffic == 0
    assert db.backup_window == "22-02" and db.rescue_enabled and db.locked and db.rebuild_protection


async def test_sparse_server_does_not_raise() -> None:
    server = Server.from_api(load_fixture("server_sparse"))
    assert server.name == "sparse-01" and server.status == "migrating"
    assert server.cores is None and server.memory is None
    assert server.ipv4 is None and server.ipv6 is None and server.image is None
    assert server.location is None and server.created is None
    assert not server.delete_protection and not server.rescue_enabled
    minimal = Server.from_api({"id": 7})
    assert (minimal.name, minimal.status, minimal.server_type) == ("7", "unknown", "unknown")


async def test_naive_timestamp_is_utc() -> None:
    server = Server.from_api({**load_fixture("server_sparse"), "created": "2026-01-02T03:04:05"})
    assert server.created == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


async def test_storage_boxes_are_parsed(client: HetznerClient) -> None:
    (box,) = await client.async_get_storage_boxes()
    assert (box.id, box.name, box.username, box.status) == (
        BOX_ID,
        "backup-box",
        "u900001",
        "active",
    )
    assert (box.box_type, box.capacity, box.snapshot_limit) == ("bx11", 1_000_000_000_000, 10)
    assert (box.size, box.size_data, box.size_snapshots) == (
        400_000_000_000,
        300_000_000_000,
        100_000_000_000,
    )
    assert box.server == "u900001.your-storagebox.de" and box.system == "FSN1-BX999"
    assert box.samba_enabled and box.ssh_enabled and not box.webdav_enabled and not box.zfs_enabled
    assert not box.reachable_externally and not box.snapshot_plan_enabled
    assert box.snapshots is None


async def test_sparse_storage_box() -> None:
    box = StorageBox.from_api(load_fixture("storage_box_sparse"))
    assert box.name == "3002" and box.status == "restoring" and box.box_type == "unknown"
    assert box.capacity is None and box.size is None and box.location is None
    assert box.snapshot_plan_enabled and not box.samba_enabled and not box.delete_protection


async def test_snapshots(client: HetznerClient) -> None:
    snapshots = await client.async_get_storage_box_snapshots(BOX_ID)
    assert [s.id for s in snapshots] == [1, 2, 3]
    assert snapshots[0].is_automatic and snapshots[0].size == 1024
    assert snapshots[1].created == datetime(2026, 3, 1, 10, 30, tzinfo=UTC)
    assert (
        snapshots[2].size is None and snapshots[2].created is None and snapshots[2].name == "snap-c"
    )


async def test_requests_carry_token_and_paging(
    client: HetznerClient, api: FakeHetzner, aioclient_mock: AiohttpClientMocker
) -> None:
    await client.async_get_servers()
    (request,) = api.calls("GET", "/servers")
    assert request.query == {"page": "1", "per_page": "50"}
    headers = aioclient_mock.mock_calls[0][3]
    assert headers["Authorization"] == f"Bearer {TOKEN}"


async def test_pagination_follows_pages(client: HetznerClient, api: FakeHetzner) -> None:
    api.servers = [make_server(i, f"node-{i}") for i in range(1, 121)]
    servers = await client.async_get_servers()
    assert [s.id for s in servers] == list(range(1, 121))
    assert [r.query["page"] for r in api.calls("GET", "/servers")] == ["1", "2", "3"]


async def test_pagination_empty_and_single(client: HetznerClient, api: FakeHetzner) -> None:
    api.servers = []
    assert await client.async_get_servers() == []
    assert api.count("GET", "/servers") == 1


async def test_pagination_stops_when_next_page_does_not_advance(
    client: HetznerClient, api: FakeHetzner
) -> None:
    def reply(_: Any) -> Reply:
        return Reply(
            body={"servers": [make_server(1, "a")], "meta": {"pagination": {"next_page": 1}}}
        )

    api.add("GET", "/servers", reply)
    assert len(await client.async_get_servers()) == 1
    assert api.count("GET", "/servers") == 1


async def test_pagination_stops_without_meta(client: HetznerClient, api: FakeHetzner) -> None:
    api.add("GET", "/servers", Reply(body={"servers": [make_server(1, "a")]}))
    assert len(await client.async_get_servers()) == 1


async def test_pagination_is_bounded(
    client: HetznerClient,
    api: FakeHetzner,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(api_module, "MAX_PAGES", 3)

    def reply(request: Any) -> Reply:
        page = int(request.query["page"])
        return Reply(
            body={
                "servers": [make_server(page, f"n{page}")],
                "meta": {"pagination": {"next_page": page + 1}},
            }
        )

    api.add("GET", "/servers", reply)
    caplog.set_level(logging.WARNING, logger=api_module.__name__)
    assert len(await client.async_get_servers()) == 3
    assert "Stopped following pagination" in caplog.text


async def test_non_dict_items_are_skipped(client: HetznerClient, api: FakeHetzner) -> None:
    api.add("GET", "/servers", Reply(body={"servers": [make_server(1, "a"), "junk", None, 5]}))
    assert [s.id for s in await client.async_get_servers()] == [1]


@pytest.mark.parametrize(
    "reply",
    [
        Reply(body={}),
        Reply(body={"servers": None}),
        Reply(body={"servers": {"a": 1}}),
        Reply(text="<html>captive portal</html>"),
        Reply(body=["servers"]),
        Reply(text=""),
    ],
    ids=["no-key", "null", "dict", "html", "list-body", "empty"],
)
async def test_malformed_list_bodies_are_protocol_errors(
    client: HetznerClient, api: FakeHetzner, reply: Reply
) -> None:
    api.add("GET", "/servers", reply)
    with pytest.raises(HetznerProtocolError) as err:
        await client.async_get_servers()
    # a protocol problem is a connection problem, never "no servers"
    assert isinstance(err.value, HetznerConnectionError)


@pytest.mark.parametrize(
    ("status", "fixture", "expected"),
    [
        (401, "error_unauthorized", HetznerAuthenticationError),
        (403, "error_forbidden", HetznerForbiddenError),
        (403, "error_maintenance", HetznerMaintenanceError),
        (403, "error_resource_limit", HetznerResourceLimitError),
        (403, None, HetznerForbiddenError),
        (404, None, HetznerNotFoundError),
        (429, "error_rate_limit", HetznerRateLimitError),
        (500, "error_server", HetznerConnectionError),
        (503, None, HetznerConnectionError),
        (422, "error_password", HetznerError),
        (409, None, HetznerError),
    ],
)
async def test_error_mapping(
    client: HetznerClient,
    api: FakeHetzner,
    status: int,
    fixture: str | None,
    expected: type[HetznerError],
) -> None:
    api.fail("GET", "/servers", status, fixture)
    with pytest.raises(expected) as err:
        await client.async_get_servers()
    assert err.value.status == status
    if expected is HetznerError:
        assert type(err.value) is HetznerError
    if fixture:
        assert err.value.code == load_fixture(fixture)["error"]["code"]
        assert str(err.value) == load_fixture(fixture)["error"]["message"]
    else:
        assert str(err.value) == f"HTTP {status}"


async def test_error_details_are_kept(client: HetznerClient, api: FakeHetzner) -> None:
    api.fail("GET", "/servers", 422, "error_password")
    with pytest.raises(HetznerError) as err:
        await client.async_get_servers()
    assert err.value.details["fields"][0]["name"] == "password"


async def test_rate_limit_retry_after(client: HetznerClient, api: FakeHetzner) -> None:
    reset = int(time.time()) + 120
    api.fail("GET", "/servers", 429, "error_rate_limit", headers={"RateLimit-Reset": str(reset)})
    with pytest.raises(HetznerRateLimitError) as err:
        await client.async_get_servers()
    assert err.value.retry_after is not None and 110 <= err.value.retry_after <= 120
    # reset in the past: no negative wait
    api.fail("GET", "/servers", 429, "error_rate_limit", headers={"RateLimit-Reset": "1"})
    with pytest.raises(HetznerRateLimitError) as err:
        await client.async_get_servers()
    assert err.value.retry_after == 0.0


@pytest.mark.parametrize("headers", [{}, {"RateLimit-Reset": "soon"}])
async def test_rate_limit_without_usable_reset(
    client: HetznerClient, api: FakeHetzner, headers: dict[str, str]
) -> None:
    api.fail("GET", "/servers", 429, "error_rate_limit", headers=headers)
    with pytest.raises(HetznerRateLimitError) as err:
        await client.async_get_servers()
    assert err.value.retry_after is None


async def test_rate_limit_headers_are_recorded(client: HetznerClient, api: FakeHetzner) -> None:
    api.add(
        "GET",
        "/servers",
        lambda req: Reply(
            body=page_of("servers", api.servers, req).body,
            headers={
                "RateLimit-Limit": "3600",
                "RateLimit-Remaining": "3599",
                "RateLimit-Reset": "1767225600",
            },
        ),
    )
    await client.async_get_servers()
    limit = client.rate_limits[CLOUD]
    assert (limit.limit, limit.remaining) == (3600, 3599)
    assert limit.reset == datetime(2026, 1, 1, tzinfo=UTC)
    # a later response without headers keeps the last known state
    api.add("GET", "/servers", lambda req: page_of("servers", api.servers, req))
    await client.async_get_servers()
    assert client.rate_limits[CLOUD].limit == 3600
    assert client.cloud_url == CLOUD


async def test_garbage_rate_limit_headers_are_ignored(
    client: HetznerClient, api: FakeHetzner
) -> None:
    api.add(
        "GET",
        "/servers",
        lambda req: Reply(
            body=page_of("servers", api.servers, req).body, headers={"RateLimit-Limit": "lots"}
        ),
    )
    await client.async_get_servers()
    assert client.rate_limits == {}


async def test_no_content_is_empty_object(client: HetznerClient, api: FakeHetzner) -> None:
    api.add("POST", r"/servers/1/actions/poweron", 204)
    assert await client._request("POST", CLOUD, "/servers/1/actions/poweron") == {}


@pytest.mark.parametrize(
    "exc",
    [TimeoutError(), aiohttp.ClientConnectionError("boom"), aiohttp.ServerDisconnectedError()],
)
async def test_transport_errors_become_connection_errors(
    client: HetznerClient, api: FakeHetzner, exc: Exception
) -> None:
    api.add("GET", "/servers", Reply(exc=exc))
    with pytest.raises(HetznerConnectionError):
        await client.async_get_servers()


async def test_metrics_request_window_and_parsing(client: HetznerClient, api: FakeHetzner) -> None:
    now = datetime(2026, 1, 1, 0, 5, 0, 500, tzinfo=UTC)
    metrics = await client.async_get_server_metrics(SERVER_ID, now=now)
    (request,) = api.calls("GET", r"/servers/1001/metrics")
    assert request.query == {
        "type": "cpu,disk,network",
        "start": "2026-01-01T00:00:00+00:00",
        "end": "2026-01-01T00:05:00+00:00",
        "step": "60",
    }
    assert metrics.timestamp == datetime.fromtimestamp(1767225660, UTC)
    assert metrics.cpu == 150.0  # the newest of the samples
    assert (metrics.disk_read_iops, metrics.disk_write_iops) == (12.5, 7.0)
    assert (metrics.disk_read_bandwidth, metrics.disk_write_bandwidth) == (2_000_000.0, 500_000.0)
    assert (metrics.network_in_pps, metrics.network_out_pps) == (100.0, 200.0)
    assert (metrics.network_in_bandwidth, metrics.network_out_bandwidth) == (125_000.0, 250_000.0)


async def test_metrics_default_window_is_five_minutes(
    client: HetznerClient, api: FakeHetzner
) -> None:
    await client.async_get_server_metrics(SERVER_ID)
    (request,) = api.calls("GET", r"/servers/1001/metrics")
    start = datetime.fromisoformat(request.query["start"])
    end = datetime.fromisoformat(request.query["end"])
    assert end - start == timedelta(minutes=5) and abs(datetime.now(UTC) - end) < timedelta(
        minutes=1
    )


async def test_sparse_metrics_skip_empty_nan_and_null_series() -> None:
    metrics = ServerMetrics.from_api(load_fixture("metrics_sparse")["metrics"])
    assert metrics.cpu is None and metrics.disk_read_bandwidth is None
    assert metrics.network_in_bandwidth == 125_000.0 and metrics.network_out_bandwidth is None
    assert ServerMetrics.from_api({}) == ServerMetrics()
    assert ServerMetrics.from_api({"time_series": "x"}).timestamp is None


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        (None, None),
        ("x", None),
        ([], None),
        ([[1, "2"]], (1.0, 2.0)),
        ([[1, "2"], [3, "4"], [2, "9"]], (3.0, 4.0)),
        ([[1, "2"], [1, "3"]], (1.0, 3.0)),  # ties: the later entry wins
        ([[1, "nope"], [2, "5"]], (2.0, 5.0)),
        ([[1, "inf"], [2, "-inf"], [3, "NaN"]], None),
        ([[1], [1, 2, 3], "ab", None, [None, "1"]], None),
        ([(5, 6.5)], (5.0, 6.5)),
    ],
)
def test_latest_sample(values: Any, expected: Any) -> None:
    assert _latest_sample(values) == expected


async def test_server_actions(client: HetznerClient, api: FakeHetzner) -> None:
    api.add(
        "POST",
        r"/servers/1001/actions/create_image",
        Reply(status=201, body=action_body("action_running")),
    )
    api.add("GET", r"/servers/1001/actions/9001", Reply(body=action_body()))
    started = await client.async_server_action(SERVER_ID, "create_image", {"type": "snapshot"})
    assert (started.id, started.status, started.command, started.progress) == (
        9001,
        "running",
        "reboot_server",
        0,
    )
    assert api.calls("POST")[0].body == {"type": "snapshot"}
    done = await client.async_get_server_action(SERVER_ID, 9001)
    assert done.status == "success" and done.progress == 100 and done.error_code is None


async def test_action_without_id_is_protocol_error(client: HetznerClient, api: FakeHetzner) -> None:
    api.add("POST", r"/servers/1001/actions/reboot", Reply(status=201, body={}))
    with pytest.raises(HetznerProtocolError):
        await client.async_server_action(SERVER_ID, "reboot")


def test_action_from_api_with_error() -> None:
    action = Action.from_api(action_body("action_error")["action"])
    assert (action.status, action.error_code, action.error_message) == (
        "error",
        "action_failed",
        "The action did not complete",
    )
    assert Action.from_api({"id": 1, "progress": True}).progress == 0


async def test_wait_for_action_succeeds_after_polling(client: HetznerClient) -> None:
    states = iter(["running", "running", "success"])
    polled: list[int] = []

    async def poll(action_id: int) -> Action:
        polled.append(action_id)
        return Action.from_api(action_body(status=next(states))["action"])

    result = await client.async_wait_for_action(
        Action.from_api(action_body("action_running")["action"]), poll, interval=0
    )
    assert result.status == "success" and polled == [9001] * 3


async def test_wait_for_action_returns_finished_action_without_polling(
    client: HetznerClient,
) -> None:
    async def poll(action_id: int) -> Action:
        raise AssertionError("not needed")

    action = Action.from_api(action_body()["action"])
    assert await client.async_wait_for_action(action, poll) is action


async def test_wait_for_action_error(client: HetznerClient) -> None:
    async def poll(action_id: int) -> Action:
        return Action.from_api(action_body("action_error")["action"])

    with pytest.raises(HetznerActionError) as err:
        await client.async_wait_for_action(
            Action.from_api(action_body("action_running")["action"]), poll, interval=0
        )
    assert err.value.code == "action_failed" and "did not complete" in str(err.value)
    # without message the command is named
    failed = Action(1, "reboot_server", "error", 0, None, None)
    with pytest.raises(HetznerActionError, match="reboot_server"):
        await client.async_wait_for_action(failed, poll)


async def test_wait_for_action_gives_up_when_still_running(client: HetznerClient) -> None:
    calls = 0

    async def poll(action_id: int) -> Action:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        return Action.from_api(action_body("action_running")["action"])

    result = await client.async_wait_for_action(
        Action.from_api(action_body("action_running")["action"]), poll, max_wait=0.05, interval=0.01
    )
    assert result.status == "running" and 1 <= calls < 20


async def test_storage_box_snapshot_creation(client: HetznerClient, api: FakeHetzner) -> None:
    api.add(
        "POST",
        r"/storage_boxes/3001/snapshots",
        Reply(status=201, body=action_body("action_running", id=77)),
    )
    await client.async_create_storage_box_snapshot(BOX_ID, "hello")
    await client.async_create_storage_box_snapshot(BOX_ID)
    assert [r.body for r in api.calls("POST")] == [{"description": "hello"}, {}]


async def test_storage_box_action(client: HetznerClient, api: FakeHetzner) -> None:
    api.add("GET", r"/storage_boxes/3001/actions/9001", Reply(body=action_body()))
    assert (await client.async_get_storage_box_action(BOX_ID, 9001)).status == "success"


async def test_subaccount_api(client: HetznerClient, api: FakeHetzner) -> None:
    sub = load_fixture("subaccount")
    api.add(
        "GET",
        r"/storage_boxes/3001/subaccounts",
        Reply(body={"subaccounts": [sub["subaccount"], "junk"]}),
    )
    api.add("GET", r"/storage_boxes/3001/subaccounts/4001", Reply(body=sub))
    api.add(
        "POST",
        r"/storage_boxes/3001/subaccounts",
        Reply(status=201, body={**sub, **action_body("action_running", id=11)}),
    )
    api.add(
        "POST",
        r"/storage_boxes/3001/subaccounts/4001/actions/reset_subaccount_password",
        Reply(status=201, body=action_body("action_running", id=12)),
    )
    api.add(
        "POST",
        r"/storage_boxes/3001/subaccounts/4001/actions/update_access_settings",
        Reply(status=201, body=action_body("action_running", id=13)),
    )
    api.add(
        "DELETE",
        r"/storage_boxes/3001/subaccounts/4001",
        Reply(status=201, body=action_body("action_running", id=14)),
    )

    (listed,) = await client.async_list_subaccounts(BOX_ID, label_selector="a=b")
    assert api.calls("GET", r"/storage_boxes/3001/subaccounts")[0].query == {
        "label_selector": "a=b"
    }
    assert isinstance(listed, Subaccount) and listed.labels == {
        "managed-by": "ha-hetzner-cloud",
        "ha-instance": "abcdef12",
    }
    assert (
        listed.webdav_enabled
        and not listed.samba_enabled
        and listed.reachable_externally
        and not listed.readonly
    )
    assert (listed.username, listed.server, listed.home_directory) == (
        "u900001-sub1",
        "u900001-sub1.your-storagebox.de",
        "homeassistant/abcdef12",
    )
    await client.async_list_subaccounts(BOX_ID)
    assert api.calls("GET", r"/storage_boxes/3001/subaccounts")[1].query == {}

    assert (await client.async_get_subaccount(BOX_ID, SUBACCOUNT_ID)).id == SUBACCOUNT_ID
    new_id, action = await client.async_create_subaccount(
        BOX_ID,
        home_directory="h",
        password="p",
        name="n",
        labels={"a": "b"},
        access_settings={"webdav_enabled": True},
    )
    assert (new_id, action.id) == (SUBACCOUNT_ID, 11)
    assert api.calls("POST", r"/storage_boxes/3001/subaccounts")[0].body == {
        "home_directory": "h",
        "password": "p",
        "name": "n",
        "labels": {"a": "b"},
        "access_settings": {"webdav_enabled": True},
    }
    assert (await client.async_reset_subaccount_password(BOX_ID, SUBACCOUNT_ID, "pw")).id == 12
    assert (
        await client.async_update_subaccount_access_settings(
            BOX_ID, SUBACCOUNT_ID, {"readonly": True}
        )
    ).id == 13
    assert (await client.async_delete_subaccount(BOX_ID, SUBACCOUNT_ID)).id == 14


@pytest.mark.parametrize(
    ("path", "call"),
    [
        (r"/storage_boxes/3001/snapshots", lambda c: c.async_get_storage_box_snapshots(BOX_ID)),
        (r"/storage_boxes/3001/subaccounts", lambda c: c.async_list_subaccounts(BOX_ID)),
    ],
)
async def test_unpaginated_lists_reject_bad_bodies(
    client: HetznerClient, api: FakeHetzner, path: str, call: Any
) -> None:
    api.add("GET", path, Reply(body={"unexpected": []}))
    with pytest.raises(HetznerProtocolError):
        await call(client)


async def test_create_subaccount_requires_an_id(client: HetznerClient, api: FakeHetzner) -> None:
    api.add(
        "POST",
        r"/storage_boxes/3001/subaccounts",
        Reply(status=201, body=action_body("action_running")),
    )
    with pytest.raises(HetznerProtocolError):
        await client.async_create_subaccount(
            BOX_ID, home_directory="h", password="p", name="n", labels={}, access_settings={}
        )


async def test_hetzner_urls_are_used_for_storage_boxes(
    client: HetznerClient, api: FakeHetzner
) -> None:
    await client.async_get_storage_boxes()
    assert api.calls("GET", "/storage_boxes")[0].url.startswith(HETZNER)
