"""Tests for the backup target subentry flow (add, reconfigure, remove)."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import MappingProxyType
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohasupervisor import SupervisorError, SupervisorNotFoundError
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.hetzner_cloud import backup as backup_platform
from custom_components.hetzner_cloud.backup_target import VERIFY_ATTEMPTS, backup_issue_id
from custom_components.hetzner_cloud.const import DOMAIN

from .common import FakeHetzner, Reply, action_body, entity_id, load_fixture, sequence
from .const import BOX_ID, SUBACCOUNT_HOST, SUBACCOUNT_ID, SUBACCOUNT_USER

SetupEntry = Callable[..., Awaitable[MockConfigEntry]]
SUBENTRY = (None, "backup_target")
BASE = f"/storage_boxes/{BOX_ID}"
DAV_URL = f"https://{SUBACCOUNT_HOST}/"
DAV_REGEX = f"https://{SUBACCOUNT_HOST}/.*"


def subaccount(**changes: Any) -> dict[str, Any]:
    body = load_fixture("subaccount")["subaccount"]
    body.update(changes)
    return body


def our_labels(entry: MockConfigEntry) -> dict[str, str]:
    return {"managed-by": "ha-hetzner-cloud", "ha-instance": "abcdef12", "ha-entry": entry.entry_id}


def provisioning(
    api: FakeHetzner,
    entry: MockConfigEntry | None = None,
    *,
    existing: bool = False,
    labels: dict[str, str] | None = None,
) -> None:
    """Make the Storage Box API accept subaccount calls.

    The subaccount carries the labels of ``entry`` unless ``labels`` are given.
    """
    if labels is None and entry is not None:
        labels = our_labels(entry)
    sub = subaccount() if labels is None else subaccount(labels=labels)
    api.add("GET", rf"{BASE}/subaccounts", Reply(body={"subaccounts": [sub] if existing else []}))
    api.add(
        "POST",
        rf"{BASE}/subaccounts",
        Reply(
            status=201,
            body={
                "subaccount": {"id": SUBACCOUNT_ID, "storage_box": BOX_ID},
                **action_body("action_running"),
            },
        ),
    )
    api.add("GET", rf"{BASE}/subaccounts/{SUBACCOUNT_ID}", Reply(body={"subaccount": sub}))
    api.add("GET", rf"{BASE}/actions/9001", Reply(body=action_body()))
    for action in ("reset_subaccount_password", "update_access_settings"):
        api.add(
            "POST",
            rf"{BASE}/subaccounts/{SUBACCOUNT_ID}/actions/{action}",
            Reply(status=201, body=action_body("action_running")),
        )
    api.add(
        "DELETE",
        rf"{BASE}/subaccounts/{SUBACCOUNT_ID}",
        Reply(status=201, body=action_body("action_running")),
    )


def dav_ok(
    aioclient_mock: AiohttpClientMocker, host: str = SUBACCOUNT_HOST, directory: str = ""
) -> None:
    path = f"/{directory}/" if directory else "/"
    if directory:
        aioclient_mock.request("mkcol", f"https://{host}{path}", status=201)
    aioclient_mock.request("propfind", f"https://{host}{path}", status=207, text="<d/>")


async def start(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    return await hass.config_entries.subentries.async_init(
        (entry.entry_id, "backup_target"), context={"source": "user"}
    )


async def choose(
    hass: HomeAssistant, flow_id: str, method: str = "webdav", setup: str = "automatic"
) -> dict[str, Any]:
    return await hass.config_entries.subentries.async_configure(
        flow_id, {"storage_box_id": str(BOX_ID), "method": method, "setup": setup}
    )


async def reconfigure(
    hass: HomeAssistant, entry: MockConfigEntry, subentry: ConfigSubentry
) -> dict[str, Any]:
    return await hass.config_entries.subentries.async_init(
        (entry.entry_id, "backup_target"),
        context={"source": "reconfigure", "subentry_id": subentry.subentry_id},
    )


def add_target(hass: HomeAssistant, entry: MockConfigEntry, **data: Any) -> ConfigSubentry:
    base = {
        "storage_box_id": BOX_ID,
        "method": "webdav",
        "managed": True,
        "subaccount_id": SUBACCOUNT_ID,
        "server": SUBACCOUNT_HOST,
        "username": SUBACCOUNT_USER,
        "password": "Old-pass.123",
        "directory": "",
        "share": SUBACCOUNT_USER,
    }
    subentry = ConfigSubentry(
        data=MappingProxyType({**base, **data}),
        subentry_type="backup_target",
        title="backup-box (WebDAV)",
        unique_id=f"storage_box_{BOX_ID}",
    )
    hass.config_entries.async_add_subentry(entry, subentry)
    return subentry


def supervisor(mounts: list[str] | None = None) -> MagicMock:
    client = MagicMock()
    client.mounts.info = AsyncMock(
        return_value=MagicMock(mounts=[MagicMock(**{"name": n}) for n in (mounts or [])])
    )
    for method in ("create_mount", "update_mount", "delete_mount"):
        setattr(client.mounts, method, AsyncMock())
    # MagicMock(name=...) sets the mock's name, not an attribute
    for mount, name in zip(client.mounts.info.return_value.mounts, mounts or [], strict=True):
        mount.name = name
    return client


# Starting the flow


async def test_flow_aborts_when_entry_is_not_loaded(
    hass: HomeAssistant, config_entry: MockConfigEntry, api: FakeHetzner
) -> None:
    config_entry.add_to_hass(hass)
    result = await start(hass, config_entry)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "entry_not_loaded"


async def test_flow_aborts_without_storage_box_access(
    hass: HomeAssistant, setup_entry: SetupEntry, api: FakeHetzner
) -> None:
    api.fail("GET", "/storage_boxes", 403, "error_forbidden")
    entry = await setup_entry()
    result = await start(hass, entry)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "storage_unavailable"


async def test_flow_aborts_without_a_free_storage_box(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    add_target(hass, init_integration)
    result = await start(hass, init_integration)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "no_storage_box_available"


async def test_flow_aborts_without_any_storage_box(
    hass: HomeAssistant, setup_entry: SetupEntry, api: FakeHetzner
) -> None:
    api.boxes = []
    entry = await setup_entry()
    result = await start(hass, entry)
    assert result["reason"] == "no_storage_box_available"


async def test_form_offers_boxes_and_methods(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    result = await start(hass, init_integration)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "user"
    schema = result["data_schema"].schema
    assert schema["storage_box_id"].config["options"] == [{"value": "3001", "label": "backup-box"}]
    assert schema["method"].config["options"] == ["webdav"], "SMB needs a Supervisor"
    assert result["data_schema"]({"storage_box_id": "3001"}) == {
        "storage_box_id": "3001",
        "method": "webdav",
        "setup": "automatic",
    }


async def test_form_offers_smb_with_a_supervisor(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    with patch("custom_components.hetzner_cloud.backup_flow.is_hassio", return_value=True):
        result = await start(hass, init_integration)
    assert result["data_schema"].schema["method"].config["options"] == ["webdav", "smb"]


async def test_smb_choice_falls_back_to_webdav_if_the_supervisor_disappeared(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    with patch("custom_components.hetzner_cloud.backup_flow.is_hassio", return_value=True):
        result = await start(hass, init_integration)
    with patch("custom_components.hetzner_cloud.backup_flow.is_hassio", return_value=False):
        result = await choose(hass, result["flow_id"], "smb", "manual")
    assert result["step_id"] == "manual"


# Automatic setup (WebDAV)


async def test_automatic_webdav_creates_a_subaccount_and_the_agent(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    provisioning(api)
    aioclient_mock.request(
        "propfind", DAV_URL, side_effect=sequence([401, 401, 207])
    )  # the new account needs a moment
    notified: list[int] = []
    remove = backup_platform.async_register_backup_agents_listener(
        hass, listener=lambda: notified.append(1)
    )

    result = await choose(hass, (await start(hass, init_integration))["flow_id"])
    assert result["step_id"] == "automatic" and not result["errors"]
    assert result["description_placeholders"] == {"box": "backup-box", "error": ""}
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {})
    assert (
        result["type"] is FlowResultType.CREATE_ENTRY and result["title"] == "backup-box (WebDAV)"
    )
    await hass.async_block_till_done()

    (subentry,) = init_integration.subentries.values()
    assert (
        subentry.unique_id == f"storage_box_{BOX_ID}" and subentry.subentry_type == "backup_target"
    )
    data = dict(subentry.data)
    password = data.pop("password")
    assert data == {
        "storage_box_id": BOX_ID,
        "method": "webdav",
        "managed": True,
        "subaccount_id": SUBACCOUNT_ID,
        "server": SUBACCOUNT_HOST,
        "username": SUBACCOUNT_USER,
        "directory": "",
        "share": SUBACCOUNT_USER,
    }
    # created exactly once, with our labels, a per-instance directory and only WebDAV enabled
    (create,) = api.calls("POST", rf"{BASE}/subaccounts")
    assert create.body["password"] == password and len(password) == 32
    assert create.body["labels"] == our_labels(init_integration)
    assert (
        create.body["home_directory"] == "homeassistant/abcdef12"
        and create.body["name"] == "Home Assistant abcdef12"
    )
    assert create.body["access_settings"] == {
        "reachable_externally": True,
        "samba_enabled": False,
        "ssh_enabled": False,
        "webdav_enabled": True,
        "readonly": False,
    }
    # all subaccounts are read: candidates are checked here, home directories must not clash
    assert api.calls("GET", rf"{BASE}/subaccounts")[0].query == {}
    # the credentials were verified before the target was saved
    assert len([c for c in aioclient_mock.mock_calls if c[0] == "PROPFIND"]) == 3

    agents = await backup_platform.async_get_backup_agents(hass)
    assert [a.agent_id for a in agents] == [f"{DOMAIN}.{subentry.subentry_id}"]
    assert notified
    assert (
        hass.states.get(entity_id(hass, "sensor", "storage_box_3001_backup_location")).state
        == "webdav"
    )
    assert (await start(hass, init_integration))["reason"] == "no_storage_box_available"
    remove()


async def test_automatic_retries_with_a_new_password_when_rejected(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    provisioning(api)
    api.add(
        "POST",
        rf"{BASE}/subaccounts",
        [
            Reply(status=422, body=load_fixture("error_password")),
            Reply(
                status=201,
                body={"subaccount": {"id": SUBACCOUNT_ID}, **action_body("action_running")},
            ),
        ],
    )
    dav_ok(aioclient_mock)
    result = await choose(hass, (await start(hass, init_integration))["flow_id"])
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    first, second = api.calls("POST", rf"{BASE}/subaccounts")
    assert first.body["password"] != second.body["password"]
    assert (
        next(iter(init_integration.subentries.values())).data["password"] == second.body["password"]
    )


async def test_automatic_gives_up_after_three_rejected_passwords(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    provisioning(api)
    api.add("POST", rf"{BASE}/subaccounts", Reply(status=422, body=load_fixture("error_password")))
    result = await choose(hass, (await start(hass, init_integration))["flow_id"])
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.FORM and result["errors"] == {
        "base": "provision_failed"
    }
    assert "password" in result["description_placeholders"]["error"]
    assert api.count("POST", rf"{BASE}/subaccounts") == 3
    assert not init_integration.subentries


async def test_automatic_adopts_the_existing_subaccount(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    provisioning(api, init_integration, existing=True)
    dav_ok(aioclient_mock)
    result = await choose(hass, (await start(hass, init_integration))["flow_id"])
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert api.count("POST", rf"{BASE}/subaccounts") == 0, "no second subaccount"
    (reset,) = api.calls(
        "POST", rf"{BASE}/subaccounts/{SUBACCOUNT_ID}/actions/reset_subaccount_password"
    )
    (access,) = api.calls(
        "POST", rf"{BASE}/subaccounts/{SUBACCOUNT_ID}/actions/update_access_settings"
    )
    assert access.body["webdav_enabled"] is True and access.body["samba_enabled"] is False
    assert (
        next(iter(init_integration.subentries.values())).data["password"] == reset.body["password"]
    )


async def test_automatic_failure_to_connect_keeps_the_subaccount_for_the_next_try(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    provisioning(api)
    aioclient_mock.request(
        "propfind", DAV_URL, side_effect=sequence([401] * VERIFY_ATTEMPTS + [207])
    )
    result = await choose(hass, (await start(hass, init_integration))["flow_id"])
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.FORM and result["errors"] == {
        "base": "invalid_backup_auth"
    }
    assert len([c for c in aioclient_mock.mock_calls if c[0] == "PROPFIND"]) == VERIFY_ATTEMPTS
    assert api.count("DELETE", rf"{BASE}/subaccounts/\d+") == 0
    assert not init_integration.subentries
    # submitting again only repeats the check with the same account and password
    password = api.calls("POST", rf"{BASE}/subaccounts")[0].body["password"]
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert api.count("POST", rf"{BASE}/subaccounts") == 1
    assert api.count("POST", rf"{BASE}/subaccounts/\d+/actions/.*") == 0
    assert next(iter(init_integration.subentries.values())).data["password"] == password


@pytest.mark.parametrize("failure", [Reply(status=500), Reply(exc=TimeoutError())])
async def test_automatic_unreachable_storage_box(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    aioclient_mock: AiohttpClientMocker,
    failure: Reply,
) -> None:
    provisioning(api)
    aioclient_mock.request("propfind", DAV_URL, status=failure.status, exc=failure.exc, text="")
    result = await choose(hass, (await start(hass, init_integration))["flow_id"])
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {})
    assert result["errors"] == {"base": "cannot_connect_backup"}


@pytest.mark.parametrize(
    ("status", "fixture"),
    [
        (500, "error_server"),
        (401, "error_unauthorized"),
        (403, "error_resource_limit"),
        (429, "error_rate_limit"),
    ],
)
async def test_automatic_api_failures_show_the_error(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    status: int,
    fixture: str,
) -> None:
    api.fail("GET", rf"{BASE}/subaccounts", status, fixture)
    result = await choose(hass, (await start(hass, init_integration))["flow_id"])
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.FORM and result["errors"] == {
        "base": "provision_failed"
    }
    assert result["description_placeholders"]["error"]


async def test_read_only_token_leads_to_manual_entry(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    api.add("GET", rf"{BASE}/subaccounts", Reply(body={"subaccounts": []}))
    api.fail("POST", rf"{BASE}/subaccounts", 403, "error_forbidden")
    result = await choose(hass, (await start(hass, init_integration))["flow_id"])
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {})
    assert result["step_id"] == "manual" and result["errors"] == {"base": "read_only_token"}
    # the server is prefilled from the Storage Box
    assert result["data_schema"].schema and "u900001.your-storagebox.de" in str(
        result["data_schema"](
            {"server": "u900001.your-storagebox.de", "username": "u", "password": "p"}
        )
    )
    dav_ok(aioclient_mock, "manual.example.net", "backups")
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {
            "server": " manual.example.net ",
            "username": " u900001-sub9 ",
            "password": "secret-Value1",
            "directory": " /backups/ ",
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    data = dict(next(iter(init_integration.subentries.values())).data)
    assert data == {
        "storage_box_id": BOX_ID,
        "method": "webdav",
        "managed": False,
        "subaccount_id": None,
        "server": "manual.example.net",
        "username": "u900001-sub9",
        "password": "secret-Value1",
        "directory": "backups",
        "share": "u900001-sub9",
    }


# Manual setup


async def test_manual_setup_errors_then_success(
    hass: HomeAssistant, init_integration: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.request("mkcol", "https://dav.example.net/", status=405)
    aioclient_mock.request(
        "propfind", "https://dav.example.net/", side_effect=sequence([401, 500, 207])
    )
    result = await choose(hass, (await start(hass, init_integration))["flow_id"], setup="manual")
    assert result["step_id"] == "manual" and not result["errors"]
    form = {"server": "dav.example.net", "username": "u1", "password": "pw-1"}
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], form)
    assert result["errors"] == {"base": "invalid_backup_auth"}
    assert result["description_placeholders"]["error"]
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], form)
    assert result["errors"] == {"base": "cannot_connect_backup"}
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], form)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert len([c for c in aioclient_mock.mock_calls if c[0] == "PROPFIND"]) == 3, (
        "manual entry verifies once per attempt"
    )


async def test_manual_setup_accepts_a_full_url(
    hass: HomeAssistant, init_integration: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.request("propfind", "https://dav.example.net:8443/", status=207, text="<d/>")
    result = await choose(hass, (await start(hass, init_integration))["flow_id"], setup="manual")
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {"server": "https://dav.example.net:8443/", "username": "u1", "password": "pw-1"},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


# SMB


async def test_smb_automatic_creates_a_mount_and_no_agent(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    provisioning(api)
    client = supervisor()
    with (
        patch("custom_components.hetzner_cloud.backup_flow.is_hassio", return_value=True),
        patch("homeassistant.components.hassio.get_supervisor_client", return_value=client),
    ):
        result = await choose(hass, (await start(hass, init_integration))["flow_id"], "smb")
        assert result["step_id"] == "automatic_smb"
        result = await hass.config_entries.subentries.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY and result["title"] == "backup-box (SMB)"
    name, request = client.mounts.create_mount.await_args.args
    assert name == "hetzner_storage_box_3001"
    assert (str(request.usage), request.server, request.share, request.username) == (
        "backup",
        SUBACCOUNT_HOST,
        SUBACCOUNT_USER,
        SUBACCOUNT_USER,
    )
    (create,) = api.calls("POST", rf"{BASE}/subaccounts")
    assert (
        create.body["access_settings"]["samba_enabled"]
        and not create.body["access_settings"]["webdav_enabled"]
    )
    assert request.password == create.body["password"]
    (subentry,) = init_integration.subentries.values()
    assert (
        subentry.data["method"] == "smb"
        and subentry.data["mount_name"] == "hetzner_storage_box_3001"
    )
    assert await backup_platform.async_get_backup_agents(hass) == []
    assert (
        hass.states.get(entity_id(hass, "sensor", "storage_box_3001_backup_location")).state
        == "smb"
    )


async def test_smb_manual_updates_an_existing_mount(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    client = supervisor(mounts=["hetzner_storage_box_3001"])
    with (
        patch("custom_components.hetzner_cloud.backup_flow.is_hassio", return_value=True),
        patch("homeassistant.components.hassio.get_supervisor_client", return_value=client),
    ):
        result = await choose(
            hass, (await start(hass, init_integration))["flow_id"], "smb", "manual"
        )
        assert result["step_id"] == "manual_smb"
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"],
            {
                "server": "u900001.your-storagebox.de",
                "username": "u900001-sub2",
                "password": "pw-1",
                "share": "/custom/",
            },
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    client.mounts.create_mount.assert_not_awaited()
    name, request = client.mounts.update_mount.await_args.args
    assert name == "hetzner_storage_box_3001" and request.share == "custom"
    # without a share the user name is used
    data = dict(next(iter(init_integration.subentries.values())).data)
    assert data["share"] == "custom" and data["directory"] == ""


async def test_smb_manual_defaults_share_to_username(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    client = supervisor()
    with (
        patch("custom_components.hetzner_cloud.backup_flow.is_hassio", return_value=True),
        patch("homeassistant.components.hassio.get_supervisor_client", return_value=client),
    ):
        result = await choose(
            hass, (await start(hass, init_integration))["flow_id"], "smb", "manual"
        )
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], {"server": "h", "username": "u900001-sub2", "password": "pw-1"}
        )
    assert client.mounts.create_mount.await_args.args[1].share == "u900001-sub2"
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_smb_mount_failure_is_reported(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    client = supervisor()
    client.mounts.create_mount.side_effect = SupervisorError("cannot mount share")
    with (
        patch("custom_components.hetzner_cloud.backup_flow.is_hassio", return_value=True),
        patch("homeassistant.components.hassio.get_supervisor_client", return_value=client),
    ):
        result = await choose(
            hass, (await start(hass, init_integration))["flow_id"], "smb", "manual"
        )
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], {"server": "h", "username": "u", "password": "pw-1"}
        )
    assert result["type"] is FlowResultType.FORM and result["errors"] == {"base": "mount_failed"}
    assert "cannot mount share" in result["description_placeholders"]["error"]
    assert not init_integration.subentries


# Reconfigure menu


async def test_reconfigure_menu_depends_on_who_manages_the_account(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    managed = add_target(hass, init_integration)
    result = await reconfigure(hass, init_integration, managed)
    assert result["type"] is FlowResultType.MENU and result["menu_options"] == [
        "reset_password",
        "credentials",
        "remove",
    ]
    hass.config_entries.async_update_subentry(
        init_integration, managed, data={**managed.data, "managed": False}
    )
    result = await reconfigure(hass, init_integration, managed)
    assert result["menu_options"] == ["credentials", "remove"]


async def test_reset_password(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    provisioning(api)
    dav_ok(aioclient_mock)
    subentry = add_target(hass, init_integration)
    ir.async_create_issue(
        hass,
        DOMAIN,
        backup_issue_id(subentry.subentry_id),
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key="backup_auth_failed",
    )
    result = await reconfigure(hass, init_integration, subentry)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": "reset_password"}
    )
    assert result["step_id"] == "reset_password" and not result["errors"]
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    (reset,) = api.calls(
        "POST", rf"{BASE}/subaccounts/{SUBACCOUNT_ID}/actions/reset_subaccount_password"
    )
    assert (
        init_integration.subentries[subentry.subentry_id].data["password"]
        == reset.body["password"]
        != "Old-pass.123"
    )
    assert ir.async_get(hass).async_get_issue(DOMAIN, backup_issue_id(subentry.subentry_id)) is None


@pytest.mark.parametrize(
    ("status", "fixture", "error"),
    [(403, "error_forbidden", "read_only_token"), (500, "error_server", "provision_failed")],
)
async def test_reset_password_api_errors(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    status: int,
    fixture: str,
    error: str,
) -> None:
    provisioning(api)
    api.fail(
        "POST",
        rf"{BASE}/subaccounts/{SUBACCOUNT_ID}/actions/reset_subaccount_password",
        status,
        fixture,
    )
    subentry = add_target(hass, init_integration)
    result = await reconfigure(hass, init_integration, subentry)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": "reset_password"}
    )
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.FORM and result["errors"] == {"base": error}
    assert init_integration.subentries[subentry.subentry_id].data["password"] == "Old-pass.123"


async def test_reset_password_verification_failure(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    provisioning(api)
    aioclient_mock.request("propfind", DAV_URL, status=401, text="")
    subentry = add_target(hass, init_integration)
    result = await reconfigure(hass, init_integration, subentry)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": "reset_password"}
    )
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {})
    assert result["errors"] == {"base": "invalid_backup_auth"}
    # the old password no longer works: the new one is kept although the check failed
    (reset,) = api.calls(
        "POST", rf"{BASE}/subaccounts/{SUBACCOUNT_ID}/actions/reset_subaccount_password"
    )
    stored = init_integration.subentries[subentry.subentry_id].data
    assert stored["password"] == reset.body["password"] != "Old-pass.123"
    # submitting again repeats only the check
    aioclient_mock.clear_requests()
    dav_ok(aioclient_mock)
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    assert (
        api.count("POST", rf"{BASE}/subaccounts/{SUBACCOUNT_ID}/actions/reset_subaccount_password")
        == 1
    )
    assert init_integration.subentries[subentry.subentry_id].data["password"] == stored["password"]


async def test_credentials_for_the_same_account_keep_the_link(
    hass: HomeAssistant, init_integration: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> None:
    dav_ok(aioclient_mock, directory="newdir")
    subentry = add_target(hass, init_integration)
    result = await reconfigure(hass, init_integration, subentry)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": "credentials"}
    )
    assert result["step_id"] == "credentials"
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {
            "server": SUBACCOUNT_HOST,
            "username": SUBACCOUNT_USER,
            "password": "New-pass.1",
            "directory": "/newdir",
        },
    )
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    data = init_integration.subentries[subentry.subentry_id].data
    assert (data["password"], data["directory"], data["managed"], data["subaccount_id"]) == (
        "New-pass.1",
        "newdir",
        True,
        SUBACCOUNT_ID,
    )


async def test_credentials_of_another_account_unlink_the_subaccount(
    hass: HomeAssistant, init_integration: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> None:
    dav_ok(aioclient_mock, "other.example.net")
    subentry = add_target(hass, init_integration)
    result = await reconfigure(hass, init_integration, subentry)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": "credentials"}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {"server": "other.example.net", "username": "u900001-sub7", "password": "New-pass.1"},
    )
    assert result["reason"] == "reconfigure_successful"
    data = init_integration.subentries[subentry.subentry_id].data
    assert (data["username"], data["managed"], data["subaccount_id"]) == (
        "u900001-sub7",
        False,
        None,
    )


async def test_credentials_failure_keeps_the_old_ones(
    hass: HomeAssistant, init_integration: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.request("propfind", DAV_URL, status=401, text="")
    subentry = add_target(hass, init_integration)
    result = await reconfigure(hass, init_integration, subentry)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": "credentials"}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {"server": SUBACCOUNT_HOST, "username": SUBACCOUNT_USER, "password": "wrong"},
    )
    assert result["type"] is FlowResultType.FORM and result["errors"] == {
        "base": "invalid_backup_auth"
    }
    assert init_integration.subentries[subentry.subentry_id].data["password"] == "Old-pass.123"


async def test_smb_credentials_update_the_mount(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    subentry = add_target(
        hass,
        init_integration,
        method="smb",
        managed=False,
        subaccount_id=None,
        mount_name="hetzner_storage_box_3001",
    )
    client = supervisor(mounts=["hetzner_storage_box_3001"])
    with patch("homeassistant.components.hassio.get_supervisor_client", return_value=client):
        result = await reconfigure(hass, init_integration, subentry)
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], {"next_step_id": "credentials"}
        )
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"],
            {
                "server": SUBACCOUNT_HOST,
                "username": SUBACCOUNT_USER,
                "password": "New-pass.1",
                "share": "other",
            },
        )
    assert result["reason"] == "reconfigure_successful"
    assert client.mounts.update_mount.await_args.args[1].share == "other"


async def test_reconfigure_works_when_the_box_is_gone(
    hass: HomeAssistant,
    setup_entry: SetupEntry,
    api: FakeHetzner,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    api.boxes = []
    entry = await setup_entry()
    subentry = add_target(hass, entry)
    result = await reconfigure(hass, entry, subentry)
    assert result["type"] is FlowResultType.MENU


# Remove


async def test_remove_keeps_everything_by_default(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    subentry = add_target(hass, init_integration)
    result = await reconfigure(hass, init_integration, subentry)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": "remove"}
    )
    assert result["step_id"] == "remove" and set(result["data_schema"].schema) == {
        "delete_subaccount"
    }
    requests = len(api.requests)
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "removed"
    assert not init_integration.subentries
    assert len(api.requests) == requests, "nothing is deleted unless asked for"


async def test_remove_can_delete_the_managed_subaccount(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    provisioning(api, init_integration)
    subentry = add_target(hass, init_integration)
    ir.async_create_issue(
        hass,
        DOMAIN,
        backup_issue_id(subentry.subentry_id),
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key="backup_auth_failed",
    )
    result = await reconfigure(hass, init_integration, subentry)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": "remove"}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"delete_subaccount": True}
    )
    assert result["reason"] == "removed" and not init_integration.subentries
    assert api.count("DELETE", rf"{BASE}/subaccounts/{SUBACCOUNT_ID}") == 1
    assert ir.async_get(hass).async_get_issue(DOMAIN, backup_issue_id(subentry.subentry_id)) is None
    await hass.async_block_till_done()
    assert (
        hass.states.get(entity_id(hass, "sensor", "storage_box_3001_backup_location")).state
        == "none"
    )


async def test_remove_never_deletes_a_foreign_subaccount(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    provisioning(api, labels={})
    subentry = add_target(hass, init_integration)
    result = await reconfigure(hass, init_integration, subentry)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": "remove"}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"delete_subaccount": True}
    )
    assert result["reason"] == "removed"
    assert api.count("DELETE", rf"{BASE}/subaccounts/\d+") == 0


async def test_remove_of_an_unmanaged_target_has_no_delete_option(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    subentry = add_target(hass, init_integration, managed=False, subaccount_id=None)
    result = await reconfigure(hass, init_integration, subentry)
    assert result["menu_options"] == ["credentials", "remove"]
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": "remove"}
    )
    assert result["data_schema"].schema == {}


@pytest.mark.parametrize(
    ("status", "fixture", "error"),
    [(403, "error_forbidden", "read_only_token"), (500, "error_server", "provision_failed")],
)
async def test_remove_subaccount_api_errors_keep_the_target(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    status: int,
    fixture: str,
    error: str,
) -> None:
    provisioning(api, init_integration)
    api.fail("DELETE", rf"{BASE}/subaccounts/{SUBACCOUNT_ID}", status, fixture)
    subentry = add_target(hass, init_integration)
    result = await reconfigure(hass, init_integration, subentry)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": "remove"}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"delete_subaccount": True}
    )
    assert result["type"] is FlowResultType.FORM and result["errors"] == {"base": error}
    assert subentry.subentry_id in init_integration.subentries


async def test_remove_smb_mount_and_subaccount(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    provisioning(api, init_integration)
    subentry = add_target(
        hass, init_integration, method="smb", mount_name="hetzner_storage_box_3001"
    )
    client = supervisor()
    with patch("homeassistant.components.hassio.get_supervisor_client", return_value=client):
        result = await reconfigure(hass, init_integration, subentry)
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], {"next_step_id": "remove"}
        )
        assert set(result["data_schema"].schema) == {"delete_mount", "delete_subaccount"}
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], {"delete_mount": True, "delete_subaccount": True}
        )
    assert result["reason"] == "removed" and not init_integration.subentries
    client.mounts.delete_mount.assert_awaited_once_with("hetzner_storage_box_3001")
    assert api.count("DELETE", rf"{BASE}/subaccounts/{SUBACCOUNT_ID}") == 1


async def test_remove_smb_keeps_the_mount_by_default(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    subentry = add_target(
        hass,
        init_integration,
        method="smb",
        managed=False,
        subaccount_id=None,
        mount_name="hetzner_storage_box_3001",
    )
    client = supervisor()
    with patch("homeassistant.components.hassio.get_supervisor_client", return_value=client):
        result = await reconfigure(hass, init_integration, subentry)
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], {"next_step_id": "remove"}
        )
        assert set(result["data_schema"].schema) == {"delete_mount"}
        result = await hass.config_entries.subentries.async_configure(result["flow_id"], {})
    assert result["reason"] == "removed"
    client.mounts.delete_mount.assert_not_awaited()


@pytest.mark.parametrize(
    ("error", "expected"),
    [(SupervisorNotFoundError("gone"), "removed"), (SupervisorError("busy"), "mount_failed")],
)
async def test_remove_smb_mount_errors(
    hass: HomeAssistant, init_integration: MockConfigEntry, error: Exception, expected: str
) -> None:
    subentry = add_target(
        hass,
        init_integration,
        method="smb",
        managed=False,
        subaccount_id=None,
        mount_name="hetzner_storage_box_3001",
    )
    client = supervisor()
    client.mounts.delete_mount.side_effect = error
    with patch("homeassistant.components.hassio.get_supervisor_client", return_value=client):
        result = await reconfigure(hass, init_integration, subentry)
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], {"next_step_id": "remove"}
        )
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], {"delete_mount": True}
        )
    if expected == "removed":
        assert result["type"] is FlowResultType.ABORT and not init_integration.subentries
    else:
        assert (
            result["errors"] == {"base": "mount_failed"}
            and subentry.subentry_id in init_integration.subentries
        )


# Changing a target while the entry is not loaded (API outage, expired token)


async def unload(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_reconfigure_menu_works_while_the_entry_is_not_loaded(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    subentry = add_target(hass, init_integration)
    await unload(hass, init_integration)
    result = await reconfigure(hass, init_integration, subentry)
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["reset_password", "credentials", "remove"]


async def test_reset_password_while_the_entry_is_not_loaded(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    provisioning(api, init_integration)
    dav_ok(aioclient_mock)
    subentry = add_target(hass, init_integration)
    await unload(hass, init_integration)
    result = await reconfigure(hass, init_integration, subentry)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": "reset_password"}
    )
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {})
    assert result["reason"] == "reconfigure_successful"
    (reset,) = api.calls(
        "POST", rf"{BASE}/subaccounts/{SUBACCOUNT_ID}/actions/reset_subaccount_password"
    )
    assert (
        init_integration.subentries[subentry.subentry_id].data["password"]
        == (reset.body["password"])
    )


async def test_reset_password_with_an_expired_token_shows_the_error(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    subentry = add_target(hass, init_integration)
    await unload(hass, init_integration)
    api.fail(
        "POST",
        rf"{BASE}/subaccounts/{SUBACCOUNT_ID}/actions/reset_subaccount_password",
        401,
        "error_unauthorized",
    )
    result = await reconfigure(hass, init_integration, subentry)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": "reset_password"}
    )
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.FORM and result["errors"] == {
        "base": "provision_failed"
    }
    assert init_integration.subentries[subentry.subentry_id].data["password"] == "Old-pass.123"


async def test_remove_with_subaccount_while_the_entry_is_not_loaded(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    provisioning(api, init_integration)
    subentry = add_target(hass, init_integration)
    await unload(hass, init_integration)
    result = await reconfigure(hass, init_integration, subentry)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": "remove"}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"delete_subaccount": True}
    )
    assert result["reason"] == "removed" and not init_integration.subentries
    assert api.count("DELETE", rf"{BASE}/subaccounts/{SUBACCOUNT_ID}") == 1


async def test_credentials_while_the_entry_is_not_loaded(
    hass: HomeAssistant, init_integration: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> None:
    dav_ok(aioclient_mock)
    subentry = add_target(hass, init_integration)
    await unload(hass, init_integration)
    result = await reconfigure(hass, init_integration, subentry)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": "credentials"}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {"server": SUBACCOUNT_HOST, "username": SUBACCOUNT_USER, "password": "New-pass.1"},
    )
    assert result["reason"] == "reconfigure_successful"
    assert init_integration.subentries[subentry.subentry_id].data["password"] == "New-pass.1"


# Server address validation


@pytest.mark.parametrize(
    "server",
    ["http://dav.example.net", "https://u:p@dav.example.net", "https://dav.example.net/?a=b"],
)
async def test_manual_setup_rejects_unsafe_server_addresses(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    aioclient_mock: AiohttpClientMocker,
    server: str,
) -> None:
    result = await choose(hass, (await start(hass, init_integration))["flow_id"], setup="manual")
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"server": server, "username": "u1", "password": "pw-1"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"server": "invalid_server"}
    assert not [c for c in aioclient_mock.mock_calls if "dav.example.net" in str(c[1])], (
        "nothing is sent to such an address"
    )


async def test_credentials_step_rejects_unsafe_server_addresses(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    subentry = add_target(hass, init_integration)
    result = await reconfigure(hass, init_integration, subentry)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": "credentials"}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {"server": "http://dav.example.net", "username": "u", "password": "New-pass.1"},
    )
    assert result["errors"] == {"server": "invalid_server"}
    assert init_integration.subentries[subentry.subentry_id].data["server"] == SUBACCOUNT_HOST


async def test_invalid_stored_server_is_reported_when_connecting(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    """A stored address from an older version is checked before it is used."""
    provisioning(api, init_integration)
    subentry = add_target(hass, init_integration, server="http://dav.example.net")
    result = await reconfigure(hass, init_integration, subentry)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"next_step_id": "reset_password"}
    )
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {})
    assert result["errors"] == {"base": "invalid_server"}


# SMB: patience with a new subaccount


async def test_smb_automatic_retries_the_mount_without_a_new_password(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    provisioning(api)
    client = supervisor()
    client.mounts.create_mount.side_effect = [SupervisorError("auth")] * (VERIFY_ATTEMPTS - 1) + [
        None
    ]
    with (
        patch("custom_components.hetzner_cloud.backup_flow.is_hassio", return_value=True),
        patch("homeassistant.components.hassio.get_supervisor_client", return_value=client),
    ):
        result = await choose(hass, (await start(hass, init_integration))["flow_id"], "smb")
        result = await hass.config_entries.subentries.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert client.mounts.create_mount.await_count == VERIFY_ATTEMPTS
    assert len({c.args[1].password for c in client.mounts.create_mount.await_args_list}) == 1
    assert api.count("POST", rf"{BASE}/subaccounts") == 1
    assert api.count("POST", rf"{BASE}/subaccounts/\d+/actions/.*") == 0


async def test_smb_automatic_failure_keeps_the_account_for_the_next_try(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    provisioning(api)
    client = supervisor()
    client.mounts.create_mount.side_effect = SupervisorError("auth")
    with (
        patch("custom_components.hetzner_cloud.backup_flow.is_hassio", return_value=True),
        patch("homeassistant.components.hassio.get_supervisor_client", return_value=client),
    ):
        result = await choose(hass, (await start(hass, init_integration))["flow_id"], "smb")
        result = await hass.config_entries.subentries.async_configure(result["flow_id"], {})
        assert result["errors"] == {"base": "mount_failed"}
        assert client.mounts.create_mount.await_count == VERIFY_ATTEMPTS
        client.mounts.create_mount.side_effect = None
        result = await hass.config_entries.subentries.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert api.count("POST", rf"{BASE}/subaccounts") == 1
    assert api.count("POST", rf"{BASE}/subaccounts/\d+/actions/.*") == 0


# Creating the subaccount


async def test_failed_create_action_is_reported_and_adopted_next_time(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    provisioning(api)
    api.add("GET", rf"{BASE}/actions/9001", Reply(body=action_body("action_error")))
    result = await choose(hass, (await start(hass, init_integration))["flow_id"])
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {})
    assert result["errors"] == {"base": "provision_failed"}
    assert api.count("POST", rf"{BASE}/subaccounts") == 1, "never a second create"
    # the account exists after all: the next attempt adopts it
    provisioning(api, init_integration, existing=True)
    dav_ok(aioclient_mock)
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert api.count("POST", rf"{BASE}/subaccounts") == 1
    (reset,) = api.calls(
        "POST", rf"{BASE}/subaccounts/{SUBACCOUNT_ID}/actions/reset_subaccount_password"
    )
    assert (
        next(iter(init_integration.subentries.values())).data["password"]
        == (reset.body["password"])
    )


async def test_create_answer_without_subaccount_is_reported(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    provisioning(api)
    api.add("POST", rf"{BASE}/subaccounts", Reply(status=201, body=action_body("action_running")))
    result = await choose(hass, (await start(hass, init_integration))["flow_id"])
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {})
    assert result["errors"] == {"base": "provision_failed"}
    assert "subaccount" in result["description_placeholders"]["error"]


async def test_subaccount_of_another_entry_is_not_adopted(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    provisioning(api, existing=True, labels={**our_labels(init_integration), "ha-entry": "other"})
    dav_ok(aioclient_mock)
    result = await choose(hass, (await start(hass, init_integration))["flow_id"])
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert api.count("POST", rf"{BASE}/subaccounts") == 1
    assert api.count("POST", rf"{BASE}/subaccounts/\d+/actions/.*") == 0
    (create,) = api.calls("POST", rf"{BASE}/subaccounts")
    assert create.body["home_directory"] == "homeassistant/abcdef12-2"


# Texts


def test_manual_smb_texts_explain_the_share() -> None:
    strings = json.loads(
        (Path(__file__).parents[1] / "custom_components/hetzner_cloud/strings.json").read_text()
    )
    step = strings["config_subentries"]["backup_target"]["step"]["manual_smb"]
    assert "backup" in step["data_description"]["share"]
    assert "user name" in step["data_description"]["share"]
    assert "second backup location" in step["description"]
    errors = strings["config_subentries"]["backup_target"]["error"]
    assert "https://" in errors["invalid_server"]
