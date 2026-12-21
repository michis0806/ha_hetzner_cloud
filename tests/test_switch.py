"""Tests for the power switch: assumed state, follow-up refreshes and failures."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hetzner_cloud import switch as switch_platform

from .common import (
    FakeHetzner,
    Reply,
    action_body,
    advance,
    entity_id,
    make_server,
    page_of,
    reauth_started,
)

SetupEntry = Callable[..., Awaitable[MockConfigEntry]]

ON = "server_1001_power"
OFF = "server_1002_power"


@pytest.fixture(autouse=True)
def quick_follow_ups(monkeypatch: pytest.MonkeyPatch) -> None:
    """Follow-up refreshes every 10 ms instead of every 15 s."""
    monkeypatch.setattr(switch_platform, "FOLLOW_UP_INTERVAL", 0.01)


def _state(hass: HomeAssistant, unique_id: str = ON) -> str:
    return hass.states.get(entity_id(hass, "switch", unique_id)).state


async def _call(hass: HomeAssistant, service: str, unique_id: str = ON) -> None:
    await hass.services.async_call(
        "switch", service, {"entity_id": entity_id(hass, "switch", unique_id)}, blocking=True
    )


def _accept(api: FakeHetzner, action: str, server_id: int = 1001) -> None:
    api.add(
        "POST",
        rf"/servers/{server_id}/actions/{action}",
        Reply(status=201, body=action_body("action_running")),
    )
    api.add("GET", rf"/servers/{server_id}/actions/9001", Reply(body=action_body()))


def _server_polls(api: FakeHetzner) -> int:
    return api.count("GET", "/servers")


async def test_state_follows_status(hass: HomeAssistant, init_integration: MockConfigEntry) -> None:
    assert _state(hass, ON) == STATE_ON
    assert _state(hass, OFF) == STATE_OFF


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("running", STATE_ON),
        ("starting", STATE_ON),
        ("off", STATE_OFF),
        ("stopping", STATE_OFF),
        ("migrating", STATE_UNKNOWN),
        ("rebuilding", STATE_UNKNOWN),
        ("initializing", STATE_UNKNOWN),
        ("brand_new", STATE_UNKNOWN),
    ],
)
async def test_status_mapping(
    hass: HomeAssistant, setup_entry: SetupEntry, api: FakeHetzner, status: str, expected: str
) -> None:
    api.servers = [make_server(1001, "web-01", status=status)]
    await setup_entry()
    assert _state(hass) == expected


async def test_turn_off_holds_the_requested_state_until_status_catches_up(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(switch_platform, "monotonic", lambda: 1000.0)  # the deadline never passes
    _accept(api, "shutdown")
    baseline = _server_polls(api)

    def reply(request: Any) -> Reply:
        # the guest needs three more refreshes to actually shut down
        if _server_polls(api) - baseline >= 4:
            api.servers[0]["status"] = "off"
        return page_of("servers", api.servers, request)

    api.add("GET", "/servers", reply)
    await _call(hass, "turn_off")
    assert _state(hass) == STATE_OFF, "assumed state right after the action, API still says running"
    assert api.servers[0]["status"] == "running"
    await hass.async_block_till_done(wait_background_tasks=True)
    assert api.servers[0]["status"] == "off"
    assert _state(hass) == STATE_OFF
    entity = hass.data["entity_components"]["switch"].get_entity(entity_id(hass, "switch", ON))
    assert entity._target is None  # reached, no longer assumed
    # one refresh after the action plus follow-ups only until it was reached
    assert _server_polls(api) - baseline == 4
    assert [r.method + " " + r.path for r in api.calls() if "actions" in r.path] == [
        "POST /servers/1001/actions/shutdown",
        "GET /servers/1001/actions/9001",
    ]


async def test_turn_on_uses_poweron(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    _accept(api, "poweron", 1002)
    api.add(
        "POST",
        r"/servers/1002/actions/poweron",
        Reply(status=201, body=action_body("action_running", id=9002)),
    )
    api.add("GET", r"/servers/1002/actions/9002", Reply(body=action_body(id=9002)))
    await _call(hass, "turn_on", OFF)
    assert _state(hass, OFF) == STATE_ON
    assert api.count("POST", r"/servers/1002/actions/poweron") == 1
    assert api.calls("POST")[0].body is None or api.calls("POST")[0].body == {}


async def test_assumed_state_is_dropped_after_the_follow_up_window(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    """A guest that ignores ACPI shutdown: after the follow-ups the real state shows again."""
    _accept(api, "shutdown")
    baseline = _server_polls(api)
    await _call(hass, "turn_off")
    assert _state(hass) == STATE_OFF
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _state(hass) == STATE_ON
    # the follow-ups stop as soon as the (short) deadline passed, at the latest after all of them
    assert 2 <= _server_polls(api) - baseline <= 1 + switch_platform.FOLLOW_UP_REFRESHES


async def test_assumed_state_is_dropped_when_the_follow_ups_run_out(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deadline does not pass, so only the end of the follow-ups can drop the assumption."""
    monkeypatch.setattr(switch_platform, "monotonic", lambda: 1000.0)
    _accept(api, "shutdown")
    baseline = _server_polls(api)
    await _call(hass, "turn_off")
    assert _state(hass) == STATE_OFF
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _server_polls(api) - baseline == 1 + switch_platform.FOLLOW_UP_REFRESHES
    assert _state(hass) == STATE_ON


async def test_follow_ups_continue_through_failed_refreshes(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    _accept(api, "shutdown")
    api.add("GET", "/servers", Reply(status=500))
    await _call(hass, "turn_off")
    await hass.async_block_till_done(wait_background_tasks=True)
    # nothing new was learned, so after the window the (unavailable) entity no longer pretends
    entity = hass.data["entity_components"]["switch"].get_entity(entity_id(hass, "switch", ON))
    assert entity._target is None


@pytest.mark.parametrize(
    ("status", "fixture", "key", "reauth"),
    [
        (403, "error_forbidden", "permission_denied", False),
        (401, "error_unauthorized", "invalid_auth", True),
        (429, "error_rate_limit", "rate_limited", False),
        (403, "error_maintenance", "maintenance", False),
        (500, "error_server", "action_failed", False),
    ],
)
async def test_failed_start_restores_the_real_state(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    status: int,
    fixture: str,
    key: str,
    reauth: bool,
) -> None:
    api.fail("POST", r"/servers/1001/actions/shutdown", status, fixture)
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "turn_off")
    assert err.value.translation_key == key
    assert _state(hass) == STATE_ON
    assert reauth_started(hass) is reauth
    entity = hass.data["entity_components"]["switch"].get_entity(entity_id(hass, "switch", ON))
    assert entity._follow_up is None


async def test_action_that_ends_in_error_restores_the_real_state(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    api.add(
        "POST",
        r"/servers/1001/actions/shutdown",
        Reply(status=201, body=action_body("action_running")),
    )
    api.add("GET", r"/servers/1001/actions/9001", Reply(body=action_body("action_error")))
    polls = _server_polls(api)
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "turn_off")
    assert err.value.translation_key == "action_failed"
    assert "did not complete" in err.value.translation_placeholders["error"]
    assert _state(hass) == STATE_ON
    assert _server_polls(api) > polls, "a refresh was requested anyway"


async def test_polling_failure_after_start_keeps_assumed_state(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    caplog: pytest.LogCaptureFixture,
) -> None:
    api.add(
        "POST",
        r"/servers/1001/actions/shutdown",
        Reply(status=201, body=action_body("action_running")),
    )
    api.fail("GET", r"/servers/1001/actions/9001", 503)
    caplog.set_level(logging.WARNING)
    await _call(hass, "turn_off")  # does not raise: the action was accepted
    assert "progress could not be checked" in caplog.text
    assert _state(hass) == STATE_OFF


async def test_second_command_replaces_the_follow_up(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(switch_platform, "FOLLOW_UP_INTERVAL", 30.0)
    _accept(api, "shutdown")
    _accept(api, "poweron")
    await _call(hass, "turn_off")
    entity = hass.data["entity_components"]["switch"].get_entity(entity_id(hass, "switch", ON))
    first = entity._follow_up
    assert first is not None and not first.done()
    await _call(hass, "turn_on")
    await hass.async_block_till_done()
    assert first.cancelled()
    assert entity._follow_up is not first
    assert _state(hass) == STATE_ON
    entity._follow_up.cancel()


async def test_unloading_cancels_the_pending_follow_up(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(switch_platform, "FOLLOW_UP_INTERVAL", 30.0)
    _accept(api, "shutdown")
    await _call(hass, "turn_off")
    entity = hass.data["entity_components"]["switch"].get_entity(entity_id(hass, "switch", ON))
    task = entity._follow_up
    assert await hass.config_entries.async_unload(init_integration.entry_id)
    await hass.async_block_till_done()
    assert task.done()


async def test_switch_unavailable_when_server_disappears(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    api.servers = api.servers[:1]
    await advance(hass, 61)
    assert _state(hass, OFF) == STATE_UNAVAILABLE
    assert _state(hass, ON) == STATE_ON
