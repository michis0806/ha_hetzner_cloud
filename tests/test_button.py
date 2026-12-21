"""Tests for the buttons, including every failure mode of an action."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hetzner_cloud.api import HetznerClient

from .common import FakeHetzner, Reply, action_body, advance, entity_id, reauth_started

SetupEntry = Callable[..., Awaitable[MockConfigEntry]]

ALL_SERVER_BUTTONS = tuple(
    f"button:server_1001_{key}" for key in ("reboot", "reset", "power_off", "create_snapshot")
)

# button, POST path, request body
SERVER_BUTTONS = [
    ("server_1001_reboot", "/servers/1001/actions/reboot", None),
    ("server_1001_reset", "/servers/1001/actions/reset", None),
    ("server_1001_power_off", "/servers/1001/actions/poweroff", None),
    (
        "server_1001_create_snapshot",
        "/servers/1001/actions/create_image",
        {"type": "snapshot", "description": "Created by Home Assistant"},
    ),
]
BOX_BUTTON = (
    "storage_box_3001_create_snapshot",
    "/storage_boxes/3001/snapshots",
    {"description": "Created by Home Assistant"},
)


async def _press(hass: HomeAssistant, unique_id: str) -> None:
    await hass.services.async_call(
        "button", "press", {"entity_id": entity_id(hass, "button", unique_id)}, blocking=True
    )


def _accept(api: FakeHetzner, post_path: str, poll_base: str) -> None:
    api.add("POST", post_path, Reply(status=201, body=action_body("action_running")))
    api.add("GET", rf"{poll_base}/actions/9001", Reply(body=action_body()))


def _list_path(unique_id: str) -> str:
    """The list endpoint of the coordinator that the button refreshes."""
    return "/storage_boxes" if unique_id.startswith("storage_box") else "/servers"


def _poll_base(post_path: str) -> str:
    return (
        post_path.split("/actions")[0]
        if "/actions" in post_path
        else post_path.rsplit("/snapshots", 1)[0]
    )


@pytest.mark.parametrize(("unique_id", "post_path", "body"), [*SERVER_BUTTONS, BOX_BUTTON])
async def test_button_runs_its_action_and_refreshes(
    hass: HomeAssistant,
    setup_entry: SetupEntry,
    api: FakeHetzner,
    unique_id: str,
    post_path: str,
    body: dict | None,
) -> None:
    await setup_entry(enabled=ALL_SERVER_BUTTONS)
    _accept(api, post_path, _poll_base(post_path))
    polls = api.count("GET", _list_path(unique_id))
    await _press(hass, unique_id)
    (post,) = api.calls("POST")
    assert post.path == post_path
    assert post.body == body or (body is None and not post.body)
    assert api.count("GET", rf"{_poll_base(post_path)}/actions/9001") == 1
    assert api.count("GET", _list_path(unique_id)) > polls, (
        "the coordinator is refreshed afterwards"
    )


async def test_button_defaults(hass: HomeAssistant, init_integration: MockConfigEntry) -> None:
    registry = er.async_get(hass)
    enabled = {
        uid: registry.async_get(entity_id(hass, "button", uid))
        for uid in ("server_1001_reboot", "storage_box_3001_create_snapshot")
    }
    assert all(entry.disabled_by is None for entry in enabled.values())
    for key in ("reset", "power_off", "create_snapshot"):
        entity = registry.async_get(
            registry.async_get_entity_id("button", "hetzner_cloud", f"server_1001_{key}")
        )
        assert entity.disabled_by is not None, key
    assert (
        registry.async_get(entity_id(hass, "button", "server_1001_reboot")).original_device_class
        == "restart"
    )


ERRORS = [
    (403, "error_forbidden", "permission_denied", False),
    (401, "error_unauthorized", "invalid_auth", True),
    (429, "error_rate_limit", "rate_limited", False),
    (403, "error_maintenance", "maintenance", False),
    (403, "error_resource_limit", "resource_limit_exceeded", False),
    (500, "error_server", "action_failed", False),
    (422, "error_password", "action_failed", False),
]


@pytest.mark.parametrize(("status", "fixture", "key", "reauth"), ERRORS)
@pytest.mark.parametrize(
    ("unique_id", "post_path"),
    [
        ("server_1001_reboot", "/servers/1001/actions/reboot"),
        ("storage_box_3001_create_snapshot", "/storage_boxes/3001/snapshots"),
    ],
)
async def test_failed_start_is_translated(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    unique_id: str,
    post_path: str,
    status: int,
    fixture: str,
    key: str,
    reauth: bool,
) -> None:
    api.fail("POST", post_path, status, fixture)
    with pytest.raises(HomeAssistantError) as err:
        await _press(hass, unique_id)
    assert err.value.translation_key == key
    assert reauth_started(hass) is reauth
    if key in {"action_failed", "resource_limit_exceeded"}:
        assert err.value.translation_placeholders["error"]


async def test_response_without_action_is_a_failure(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    api.add("POST", "/servers/1001/actions/reboot", Reply(status=201, body={}))
    with pytest.raises(HomeAssistantError) as err:
        await _press(hass, "server_1001_reboot")
    assert err.value.translation_key == "action_failed"


@pytest.mark.parametrize(
    ("unique_id", "post_path"),
    [
        ("server_1001_reboot", "/servers/1001/actions/reboot"),
        ("storage_box_3001_create_snapshot", "/storage_boxes/3001/snapshots"),
    ],
)
async def test_action_ending_in_error_raises_and_still_refreshes(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    unique_id: str,
    post_path: str,
) -> None:
    api.add("POST", post_path, Reply(status=201, body=action_body("action_running")))
    api.add(
        "GET", rf"{_poll_base(post_path)}/actions/9001", Reply(body=action_body("action_error"))
    )
    polls = api.count("GET", _list_path(unique_id))
    with pytest.raises(HomeAssistantError) as err:
        await _press(hass, unique_id)
    assert err.value.translation_key == "action_failed"
    assert "did not complete" in err.value.translation_placeholders["error"]
    await hass.async_block_till_done()
    assert api.count("GET", _list_path(unique_id)) > polls


@pytest.mark.parametrize(
    "failure",
    [
        Reply(status=503, body={"error": {"code": "unavailable", "message": "x"}}),
        Reply(status=404),
        Reply(text="<html/>"),
        Reply(exc=TimeoutError()),
        Reply(status=429, body={"error": {"code": "rate_limit_exceeded", "message": "x"}}),
        Reply(status=401, body={"error": {"code": "unauthorized", "message": "x"}}),
    ],
    ids=["503", "404", "html", "timeout", "429", "401"],
)
@pytest.mark.parametrize(
    ("unique_id", "post_path"),
    [
        ("server_1001_reboot", "/servers/1001/actions/reboot"),
        ("storage_box_3001_create_snapshot", "/storage_boxes/3001/snapshots"),
    ],
)
async def test_polling_failure_after_a_successful_start_does_not_raise(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    caplog: pytest.LogCaptureFixture,
    unique_id: str,
    post_path: str,
    failure: Reply,
) -> None:
    """Raising here would invite a second press: a second reboot or billed snapshot."""
    api.add("POST", post_path, Reply(status=201, body=action_body("action_running", id=9001)))
    api.add("GET", rf"{_poll_base(post_path)}/actions/9001", failure)
    polls = api.count("GET", _list_path(unique_id))
    caplog.set_level(logging.WARNING)
    await _press(hass, unique_id)
    await hass.async_block_till_done()
    assert "progress could not be checked" in caplog.text
    assert api.count("POST", post_path) == 1
    assert api.count("GET", _list_path(unique_id)) > polls
    assert not reauth_started(hass), "a 401 while polling must not trigger reauth either"


async def test_action_still_running_after_the_wait_is_not_an_error(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(HetznerClient.async_wait_for_action.__kwdefaults__, "max_wait", 0.05)
    monkeypatch.setitem(HetznerClient.async_wait_for_action.__kwdefaults__, "interval", 0.01)
    api.add(
        "POST",
        "/servers/1001/actions/reboot",
        Reply(status=201, body=action_body("action_running")),
    )
    api.add("GET", "/servers/1001/actions/9001", Reply(body=action_body("action_running")))
    await _press(hass, "server_1001_reboot")
    assert api.count("GET", "/servers/1001/actions/9001") >= 1


async def test_button_unavailable_when_server_disappears(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    api.servers = api.servers[1:]
    await advance(hass, 61)
    assert hass.states.get(entity_id(hass, "button", "server_1001_reboot")).state == "unavailable"
