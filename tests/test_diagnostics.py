"""Tests for diagnostics: useful content, but nothing that identifies the user."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from types import MappingProxyType
from typing import Any

from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.json import json_dumps
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hetzner_cloud.diagnostics import async_get_config_entry_diagnostics

from .common import FakeHetzner, Reply, load_fixture, page_of
from .const import BOX_ID, CLOUD, SECRETS, SUBACCOUNT_HOST, SUBACCOUNT_ID, SUBACCOUNT_USER
from .webdav_server import PASSWORD

SetupEntry = Callable[..., Awaitable[MockConfigEntry]]


def _add_target(hass: HomeAssistant, entry: MockConfigEntry, **data: object) -> None:
    base = {
        "storage_box_id": BOX_ID,
        "method": "webdav",
        "managed": True,
        "subaccount_id": SUBACCOUNT_ID,
        "server": SUBACCOUNT_HOST,
        "username": SUBACCOUNT_USER,
        "password": PASSWORD,
        "directory": "private-folder/ha",
        "share": SUBACCOUNT_USER,
        "mount_name": "hetzner_storage_box_3001",
    }
    subentry = ConfigSubentry(
        data=MappingProxyType({**base, **data}),
        subentry_type="backup_target",
        title="backup-box (WebDAV)",
        unique_id=f"storage_box_{BOX_ID}",
    )
    hass.config_entries.async_add_subentry(entry, subentry)


async def test_diagnostics_redact_everything_identifying(
    hass: HomeAssistant, setup_entry: SetupEntry, api: FakeHetzner
) -> None:
    def reply(request: Any) -> Reply:
        base = page_of("servers", api.servers, request)
        base.headers = {
            "RateLimit-Limit": "3600",
            "RateLimit-Remaining": "3000",
            "RateLimit-Reset": "1767225600",
        }
        return base

    api.add("GET", "/servers", reply)
    entry = await setup_entry()
    _add_target(hass, entry)
    await hass.async_block_till_done()
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    text = json_dumps(diagnostics)
    for secret in (*SECRETS, SUBACCOUNT_USER, SUBACCOUNT_HOST):
        assert secret not in text, secret


async def test_diagnostics_keep_the_technical_content(
    hass: HomeAssistant, setup_entry: SetupEntry, api: FakeHetzner
) -> None:
    entry = await setup_entry(cloud_scan_interval=90, storage_scan_interval=20, server_metrics=True)
    _add_target(hass, entry)
    await hass.async_block_till_done()
    diagnostics = json.loads(json_dumps(await async_get_config_entry_diagnostics(hass, entry)))
    assert diagnostics["entry"]["data"] == {"api_token": "**REDACTED**"}
    assert diagnostics["entry"]["title"] == "**REDACTED**"
    assert diagnostics["entry"]["options"] == {
        "cloud_scan_interval": 90,
        "storage_scan_interval": 20,
        "server_metrics": True,
    }
    (target,) = diagnostics["entry"]["subentries"]
    assert target["subentry_type"] == "backup_target" and target["title"] == "**REDACTED**"
    assert (
        target["data"]["password"] == "**REDACTED**"
        and target["data"]["username"] == "**REDACTED**"
    )
    assert target["data"]["server"] == "**REDACTED**" and target["data"]["share"] == "**REDACTED**"
    assert target["data"]["directory"] == "**REDACTED**"
    assert target["data"]["method"] == "webdav" and target["data"]["managed"] is True
    cloud = diagnostics["cloud"]
    assert cloud["last_update_success"] is True and cloud["metrics_enabled"] is True
    assert cloud["update_interval"] == "0:01:30"
    web, db = cloud["servers"]
    assert (web["id"], web["status"], web["server_type"], web["location"]) == (
        1001,
        "running",
        "cx22",
        "fsn1",
    )
    assert (
        web["name"] == "**REDACTED**"
        and web["ipv4"] == "**REDACTED**"
        and web["ipv6"] == "**REDACTED**"
    )
    assert db["status"] == "off" and db["backup_window"] == "22-02"
    assert cloud["metrics"]["1001"]["cpu"] == 150.0
    storage = diagnostics["storage"]
    (box,) = storage["storage_boxes"]
    assert box["id"] == BOX_ID and box["box_type"] == "bx11" and box["size"] == 400_000_000_000
    for key in ("name", "username", "server", "system"):
        assert box[key] == "**REDACTED**", key
    assert len(box["snapshots"]) == 3


async def test_diagnostics_redact_subaccount_data(
    hass: HomeAssistant, setup_entry: SetupEntry, api: FakeHetzner
) -> None:
    api.subaccounts = load_fixture("storage_box_subaccounts")
    entry = await setup_entry()
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    text = json_dumps(diagnostics)
    for value in (
        "u900001-sub1",
        "u900001-sub2",
        "u900001-sub3",
        "u900001-sub2.your-storagebox.de",
        "Camera upload",
        "Garage camera, read only",
        "homeassistant/abcdef12",
        "cameras/garage",
        "scratch",
    ):
        assert value not in text, value
    (box,) = json.loads(text)["storage"]["storage_boxes"]
    assert len(box["subaccounts"]) == 3
    second = box["subaccounts"][1]
    for key in ("username", "name", "description", "server", "home_directory"):
        assert second[key] == "**REDACTED**", key
    # empty values stay as they are, they identify nothing
    assert box["subaccounts"][0]["description"] == "" and box["subaccounts"][2]["name"] is None
    assert second["id"] == 4002 and second["ssh_enabled"] and second["readonly"]


async def test_diagnostics_show_rate_limits_by_endpoint(
    hass: HomeAssistant, setup_entry: SetupEntry, api: FakeHetzner
) -> None:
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
    entry = await setup_entry()
    diagnostics = json.loads(json_dumps(await async_get_config_entry_diagnostics(hass, entry)))
    assert diagnostics["rate_limits"][CLOUD]["limit"] == 3600
    assert diagnostics["rate_limits"][CLOUD]["remaining"] == 3599


async def test_diagnostics_without_storage_access(
    hass: HomeAssistant, setup_entry: SetupEntry, api: FakeHetzner
) -> None:
    api.fail("GET", "/storage_boxes", 403)
    entry = await setup_entry()
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["storage"] is None
    assert diagnostics["entry"]["subentries"] == []
    text = json_dumps(diagnostics)
    for secret in SECRETS:
        assert secret not in text, secret


async def test_diagnostics_redact_smb_target(hass: HomeAssistant, setup_entry: SetupEntry) -> None:
    entry = await setup_entry()
    _add_target(hass, entry, method="smb")
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    text = json_dumps(diagnostics)
    for secret in (*SECRETS, SUBACCOUNT_USER, SUBACCOUNT_HOST):
        assert secret not in text, secret
    assert diagnostics["entry"]["subentries"][0]["data"]["method"] == "smb"


async def test_diagnostics_without_snapshot_and_subaccount_data(
    hass: HomeAssistant, setup_entry: SetupEntry, api: FakeHetzner
) -> None:
    api.fail("GET", r"/storage_boxes/\d+/snapshots", 500, "error_server")
    api.fail("GET", r"/storage_boxes/\d+/subaccounts", 500, "error_server")
    entry = await setup_entry()
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    (box,) = diagnostics["storage"]["storage_boxes"]
    assert box["snapshots"] is None and box["subaccounts"] is None
