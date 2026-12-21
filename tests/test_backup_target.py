"""Tests for the provisioning helpers behind the backup target flow."""

from __future__ import annotations

import string
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohasupervisor import SupervisorError, SupervisorNotFoundError
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.hetzner_cloud import backup_target as bt
from custom_components.hetzner_cloud.api import (
    HetznerAuthenticationError,
    HetznerClient,
    HetznerConnectionError,
    HetznerError,
    HetznerForbiddenError,
    HetznerNotFoundError,
    HetznerProtocolError,
    HetznerRateLimitError,
)
from custom_components.hetzner_cloud.const import DOMAIN

from .common import FakeHetzner, Reply, action_body, load_fixture
from .const import BOX_ID, SUBACCOUNT_HOST, SUBACCOUNT_ID, TOKEN

BASE = f"/storage_boxes/{BOX_ID}"


@pytest.fixture
def client(hass: HomeAssistant, api: FakeHetzner) -> HetznerClient:
    return HetznerClient(async_get_clientsession(hass), TOKEN)


def test_generated_passwords_meet_the_policy() -> None:
    passwords = {bt.generate_password() for _ in range(200)}
    assert len(passwords) == 200
    allowed = set(string.ascii_letters + string.digits + bt.PASSWORD_SPECIALS)
    for password in passwords:
        assert len(password) == bt.PASSWORD_LENGTH and set(password) <= allowed
        assert any(c in string.ascii_uppercase for c in password)
        assert any(c in string.ascii_lowercase for c in password)
        assert any(c in string.digits for c in password)
        assert any(c in bt.PASSWORD_SPECIALS for c in password)
    # the required classes do not sit at fixed positions
    assert (
        len({tuple(i for i, c in enumerate(p[:4]) if c in bt.PASSWORD_SPECIALS) for p in passwords})
        > 1
    )


@pytest.mark.parametrize(
    ("method", "samba", "webdav"), [("webdav", False, True), ("smb", True, False)]
)
def test_access_settings_enable_only_what_is_needed(method: str, samba: bool, webdav: bool) -> None:
    assert bt.access_settings_for(method) == {
        "reachable_externally": True,
        "samba_enabled": samba,
        "ssh_enabled": False,
        "webdav_enabled": webdav,
        "readonly": False,
    }


def test_names() -> None:
    assert bt.mount_name_for(42) == "hetzner_storage_box_42"
    assert bt.backup_issue_id("abc") == "backup_auth_abc"


async def test_instance_tag_is_stable_and_short(hass: HomeAssistant) -> None:
    assert await bt.async_instance_tag(hass) == "abcdef12"


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (HetznerError("invalid input in field 'password'"), True),
        (
            HetznerError("bad", code="invalid_input", details={"fields": [{"name": "password"}]}),
            True,
        ),
        (HetznerError("invalid input in field 'name'"), False),
        (HetznerAuthenticationError("password rejected"), False),
        (HetznerForbiddenError("password"), False),
        (HetznerNotFoundError("password"), False),
        (HetznerRateLimitError("password", retry_after=None), False),
        (HetznerConnectionError("password"), False),
    ],
)
def test_password_rejection_detection(error: HetznerError, expected: bool) -> None:
    assert bt._is_password_rejection(error) is expected


async def test_issue_helpers(hass: HomeAssistant) -> None:
    bt.async_create_auth_issue(hass, "sub1", "My target")
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "backup_auth_sub1")
    assert issue.severity is ir.IssueSeverity.ERROR and not issue.is_fixable
    assert issue.translation_placeholders == {"name": "My target"}
    bt.async_delete_auth_issue(hass, "sub1")
    assert ir.async_get(hass).async_get_issue(DOMAIN, "backup_auth_sub1") is None


async def test_notify_listeners(hass: HomeAssistant) -> None:
    calls: list[int] = []
    bt.async_notify_backup_listeners(hass)  # nobody registered: fine
    hass.data[bt.DATA_BACKUP_AGENT_LISTENERS] = [lambda: calls.append(1), lambda: calls.append(2)]
    bt.async_notify_backup_listeners(hass)
    assert calls == [1, 2]


# Provisioning against the fake API


async def test_new_password_is_tried_again_only_for_password_rejections(
    client: HetznerClient, api: FakeHetzner
) -> None:
    attempts: list[str] = []

    async def attempt(password: str):  # type: ignore[no-untyped-def]
        attempts.append(password)
        raise HetznerError("invalid input in field 'name'")

    with pytest.raises(HetznerError):
        await bt._with_new_password(client, BOX_ID, attempt)
    assert len(attempts) == 1


async def test_new_password_retry_limit(client: HetznerClient) -> None:
    attempts: list[str] = []

    async def attempt(password: str):  # type: ignore[no-untyped-def]
        attempts.append(password)
        raise HetznerError("invalid input in field 'password'")

    with pytest.raises(HetznerError):
        await bt._with_new_password(client, BOX_ID, attempt)
    assert len(attempts) == bt.PASSWORD_ATTEMPTS and len(set(attempts)) == len(attempts)


async def test_password_rejected_by_the_action_is_retried(
    client: HetznerClient, api: FakeHetzner
) -> None:
    """The rejection can also arrive as a failed action instead of a 422."""
    api.add(
        "POST",
        rf"{BASE}/subaccounts/{SUBACCOUNT_ID}/actions/reset_subaccount_password",
        Reply(status=201, body=action_body("action_running")),
    )
    failing = action_body("action_error")
    failing["action"]["error"]["message"] = "password was found in a breach"
    api.add("GET", rf"{BASE}/actions/9001", [Reply(body=failing), Reply(body=action_body())])
    password = await bt.async_reset_password(client, BOX_ID, SUBACCOUNT_ID)
    assert password == api.calls("POST")[-1].body["password"]
    assert (
        api.count("POST", rf"{BASE}/subaccounts/{SUBACCOUNT_ID}/actions/reset_subaccount_password")
        == 2
    )


ENTRY_ID = "01TESTENTRY0000000000000001"
OUR_LABELS = {"managed-by": "ha-hetzner-cloud", "ha-instance": "abcdef12", "ha-entry": ENTRY_ID}
TARGET = {
    "storage_box_id": BOX_ID,
    "method": "webdav",
    "managed": True,
    "subaccount_id": SUBACCOUNT_ID,
    "server": SUBACCOUNT_HOST,
    "username": "u900001-sub1",
    "password": "pw",
    "directory": "",
    "share": "u900001-sub1",
}


def add_entry(hass: HomeAssistant, *targets: dict[str, Any]) -> MockConfigEntry:
    """Add a config entry of this integration with backup targets."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"api_token": TOKEN},
        subentries_data=[
            {
                "data": target,
                "subentry_type": "backup_target",
                "title": f"t{index}",
                "unique_id": f"storage_box_{target['storage_box_id']}_{index}",
            }
            for index, target in enumerate(targets)
        ],
    )
    entry.add_to_hass(hass)
    return entry


def serve_subaccount(api: FakeHetzner, **changes: Any) -> None:
    sub = load_fixture("subaccount")
    sub["subaccount"].update({"labels": OUR_LABELS, **changes})
    api.add("GET", rf"{BASE}/subaccounts/{SUBACCOUNT_ID}", Reply(body=sub))
    api.add(
        "DELETE",
        rf"{BASE}/subaccounts/{SUBACCOUNT_ID}",
        Reply(status=201, body=action_body("action_running")),
    )
    api.add("GET", rf"{BASE}/actions/9001", Reply(body=action_body()))


async def test_delete_managed_subaccount(
    hass: HomeAssistant, client: HetznerClient, api: FakeHetzner
) -> None:
    serve_subaccount(api)
    entry = add_entry(hass, TARGET)
    (subentry_id,) = entry.subentries
    assert await bt.async_delete_managed_subaccount(hass, client, ENTRY_ID, subentry_id, TARGET)
    assert api.count("DELETE", rf"{BASE}/subaccounts/{SUBACCOUNT_ID}") == 1


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"labels": {}}, "not created by this integration"),
        ({"labels": {"managed-by": "someone-else"}}, "not created by this integration"),
        (
            {"labels": {**OUR_LABELS, "ha-entry": "01OTHERENTRY00000000000000"}},
            "another config entry",
        ),
        ({"labels": {k: v for k, v in OUR_LABELS.items() if k != "ha-entry"}}, "another config"),
        ({"username": "u900001-sub9"}, "username differs"),
    ],
)
async def test_foreign_subaccounts_are_not_deleted(
    hass: HomeAssistant,
    client: HetznerClient,
    api: FakeHetzner,
    changes: dict[str, Any],
    reason: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    serve_subaccount(api, **changes)
    assert not await bt.async_delete_managed_subaccount(hass, client, ENTRY_ID, "sub", TARGET)
    assert api.count("DELETE", rf"{BASE}/subaccounts/\d+") == 0
    assert "Not deleting subaccount" in caplog.text and reason in caplog.text


async def test_subaccount_used_by_another_target_is_not_deleted(
    hass: HomeAssistant, client: HetznerClient, api: FakeHetzner, caplog: pytest.LogCaptureFixture
) -> None:
    """Two entries (or a restored copy of this instance) point at the same account."""
    serve_subaccount(api)
    mine = add_entry(hass, TARGET)
    add_entry(hass, {**TARGET, "subaccount_id": None, "managed": False})
    (subentry_id,) = mine.subentries
    assert not await bt.async_delete_managed_subaccount(hass, client, ENTRY_ID, subentry_id, TARGET)
    assert api.count("DELETE", rf"{BASE}/subaccounts/\d+") == 0
    assert "another backup location uses it" in caplog.text


async def test_missing_subaccount_counts_as_done(
    hass: HomeAssistant, client: HetznerClient, api: FakeHetzner
) -> None:
    api.fail("GET", rf"{BASE}/subaccounts/{SUBACCOUNT_ID}", 404)
    assert not await bt.async_delete_managed_subaccount(hass, client, ENTRY_ID, "sub", TARGET)


async def test_referenced_subaccounts_cover_all_entries_and_boxes(hass: HomeAssistant) -> None:
    add_entry(hass, TARGET, {**TARGET, "storage_box_id": 9, "subaccount_id": 7, "username": "x"})
    add_entry(hass, {**TARGET, "subaccount_id": None, "username": "u900001"})
    assert bt.async_referenced_subaccounts(hass, BOX_ID) == (
        {SUBACCOUNT_ID},
        {"u900001-sub1", "u900001"},
    )
    assert bt.async_referenced_subaccounts(hass, 9) == ({7}, {"x"})


# Provisioning: adoption only of our own, unused subaccounts


def subaccount_item(sub_id: int, username: str, labels: dict[str, str], home: str) -> dict:
    item = load_fixture("subaccount")["subaccount"]
    item.update(id=sub_id, username=username, labels=labels, home_directory=home)
    return item


def provisioning_api(api: FakeHetzner, items: list[dict[str, Any]]) -> None:
    api.add("GET", rf"{BASE}/subaccounts", Reply(body={"subaccounts": items}))
    api.add(
        "POST",
        rf"{BASE}/subaccounts",
        Reply(
            status=201,
            body={
                "subaccount": {"id": 4999, "storage_box": BOX_ID},
                **action_body("action_running"),
            },
        ),
    )
    for item in [*items, subaccount_item(4999, "u900001-sub9", OUR_LABELS, "x")]:
        api.add(
            "GET",
            rf"{BASE}/subaccounts/{item['id']}",
            Reply(body={"subaccount": item}),
        )
        for action in ("reset_subaccount_password", "update_access_settings"):
            api.add(
                "POST",
                rf"{BASE}/subaccounts/{item['id']}/actions/{action}",
                Reply(status=201, body=action_body("action_running")),
            )
    api.add("GET", rf"{BASE}/actions/9001", Reply(body=action_body()))


async def test_provision_adopts_our_unused_subaccount(
    hass: HomeAssistant, client: HetznerClient, api: FakeHetzner
) -> None:
    provisioning_api(
        api, [subaccount_item(SUBACCOUNT_ID, "u900001-sub1", OUR_LABELS, "homeassistant/abcdef12")]
    )
    sub, password = await bt.async_provision_subaccount(hass, client, ENTRY_ID, BOX_ID, "webdav")
    assert sub.id == SUBACCOUNT_ID
    assert api.count("POST", rf"{BASE}/subaccounts") == 0
    (reset,) = api.calls(
        "POST", rf"{BASE}/subaccounts/{SUBACCOUNT_ID}/actions/reset_subaccount_password"
    )
    assert reset.body["password"] == password


@pytest.mark.parametrize(
    ("labels", "referenced"),
    [
        ({**OUR_LABELS, "ha-entry": "01OTHERENTRY00000000000000"}, False),
        ({**OUR_LABELS, "ha-instance": "99999999"}, False),
        ({k: v for k, v in OUR_LABELS.items() if k != "ha-entry"}, False),
        (OUR_LABELS, True),
    ],
    ids=["other-entry", "other-instance", "old-labels", "in-use"],
)
async def test_provision_never_takes_over_a_subaccount_it_cannot_prove_is_free(
    hass: HomeAssistant,
    client: HetznerClient,
    api: FakeHetzner,
    labels: dict[str, str],
    referenced: bool,
) -> None:
    if referenced:
        add_entry(hass, {**TARGET, "subaccount_id": None, "managed": False})
    provisioning_api(
        api,
        [
            subaccount_item(SUBACCOUNT_ID, "u900001-sub1", labels, "homeassistant/abcdef12"),
            subaccount_item(4002, "u900001-sub2", {}, "homeassistant/abcdef12-2"),
        ],
    )
    sub, password = await bt.async_provision_subaccount(hass, client, ENTRY_ID, BOX_ID, "webdav")
    assert sub.id == 4999
    assert api.count("POST", rf"{BASE}/subaccounts/\d+/actions/.*") == 0, "nothing reset"
    (create,) = api.calls("POST", rf"{BASE}/subaccounts")
    assert create.body["labels"] == OUR_LABELS and create.body["password"] == password
    # a folder of its own, not the one of the existing accounts
    assert create.body["home_directory"] == "homeassistant/abcdef12-3"


async def test_create_is_not_repeated_when_its_action_fails(
    hass: HomeAssistant, client: HetznerClient, api: FakeHetzner
) -> None:
    provisioning_api(api, [])
    failing = action_body("action_error")
    failing["action"]["error"]["message"] = "password was found in a breach"
    api.add("GET", rf"{BASE}/actions/9001", Reply(body=failing))
    with pytest.raises(HetznerError):
        await bt.async_provision_subaccount(hass, client, ENTRY_ID, BOX_ID, "webdav")
    assert api.count("POST", rf"{BASE}/subaccounts") == 1


async def test_create_is_retried_only_when_the_request_rejects_the_password(
    hass: HomeAssistant, client: HetznerClient, api: FakeHetzner
) -> None:
    provisioning_api(api, [])
    api.add(
        "POST",
        rf"{BASE}/subaccounts",
        [
            Reply(status=422, body=load_fixture("error_password")),
            Reply(
                status=201,
                body={"subaccount": {"id": 4999}, **action_body("action_running")},
            ),
        ],
    )
    sub, password = await bt.async_provision_subaccount(hass, client, ENTRY_ID, BOX_ID, "smb")
    first, second = api.calls("POST", rf"{BASE}/subaccounts")
    assert sub.id == 4999 and second.body["password"] == password != first.body["password"]


async def test_create_without_a_subaccount_object_is_an_api_error(
    hass: HomeAssistant, client: HetznerClient, api: FakeHetzner
) -> None:
    provisioning_api(api, [])
    api.add("POST", rf"{BASE}/subaccounts", Reply(status=201, body=action_body("action_running")))
    with pytest.raises(HetznerProtocolError):
        await bt.async_provision_subaccount(hass, client, ENTRY_ID, BOX_ID, "webdav")
    assert api.count("POST", rf"{BASE}/subaccounts") == 1


async def test_subaccount_answer_without_an_id_is_an_api_error(
    client: HetznerClient, api: FakeHetzner
) -> None:
    api.add("GET", rf"{BASE}/subaccounts/{SUBACCOUNT_ID}", Reply(body={"subaccount": {}}))
    with pytest.raises(HetznerProtocolError):
        await client.async_get_subaccount(BOX_ID, SUBACCOUNT_ID)
    api.add("GET", rf"{BASE}/subaccounts/{SUBACCOUNT_ID}", Reply(body={}))
    with pytest.raises(HetznerProtocolError):
        await client.async_get_subaccount(BOX_ID, SUBACCOUNT_ID)


# WebDAV verification


async def test_verify_webdav_creates_the_directory(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.request("mkcol", f"https://{SUBACCOUNT_HOST}/ha/", status=201)
    aioclient_mock.request("mkcol", f"https://{SUBACCOUNT_HOST}/ha/backups/", status=201)
    aioclient_mock.request(
        "propfind", f"https://{SUBACCOUNT_HOST}/ha/backups/", status=207, text="<d/>"
    )
    data = {"server": SUBACCOUNT_HOST, "username": "u", "password": "p", "directory": "ha/backups"}
    await bt.async_verify_webdav(hass, data)
    assert [c[0] for c in aioclient_mock.mock_calls] == ["MKCOL", "MKCOL", "PROPFIND"]
    assert aioclient_mock.mock_calls[0][3]["Authorization"].startswith("Basic ")


async def test_verify_webdav_retries_until_the_account_works(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    from .common import sequence

    aioclient_mock.request(
        "propfind", f"https://{SUBACCOUNT_HOST}/", side_effect=sequence([401, 500, 207])
    )
    await bt.async_verify_webdav(
        hass, {"server": SUBACCOUNT_HOST, "username": "u", "password": "p"}, attempts=3
    )
    assert len(aioclient_mock.mock_calls) == 3


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (401, "invalid_backup_auth"),
        (403, "invalid_backup_auth"),
        (500, "cannot_connect_backup"),
        (404, "cannot_connect_backup"),
    ],
)
async def test_verify_webdav_reports_the_last_failure(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, status: int, reason: str
) -> None:
    aioclient_mock.request("propfind", f"https://{SUBACCOUNT_HOST}/", status=status, text="")
    with pytest.raises(bt.ProvisionError) as err:
        await bt.async_verify_webdav(
            hass, {"server": SUBACCOUNT_HOST, "username": "u", "password": "p"}, attempts=2
        )
    assert err.value.reason == reason and str(status) in err.value.detail
    assert len(aioclient_mock.mock_calls) == 2


async def test_provision_error_message() -> None:
    assert str(bt.ProvisionError("mount_failed", "boom")) == "mount_failed: boom"
    assert str(bt.ProvisionError("mount_failed")) == "mount_failed"


# SMB mounts


async def test_setup_smb_mount_creates_or_updates(hass: HomeAssistant) -> None:
    client = MagicMock()
    client.mounts.info = AsyncMock(return_value=MagicMock(mounts=[]))
    client.mounts.create_mount = AsyncMock()
    client.mounts.update_mount = AsyncMock()
    with patch("homeassistant.components.hassio.get_supervisor_client", return_value=client):
        await bt.async_setup_smb_mount(
            hass, "m1", server="s", share="sh", username="u", password="p"
        )
        existing = MagicMock()
        existing.name = "m1"
        client.mounts.info.return_value = MagicMock(mounts=[existing])
        await bt.async_setup_smb_mount(
            hass, "m1", server="s", share="sh", username="u", password="p"
        )
    client.mounts.create_mount.assert_awaited_once()
    client.mounts.update_mount.assert_awaited_once()


async def test_setup_smb_mount_error(hass: HomeAssistant) -> None:
    client = MagicMock()
    client.mounts.info = AsyncMock(side_effect=SupervisorError("no supervisor"))
    with (
        patch("homeassistant.components.hassio.get_supervisor_client", return_value=client),
        pytest.raises(bt.ProvisionError) as err,
    ):
        await bt.async_setup_smb_mount(
            hass, "m1", server="s", share="sh", username="u", password="p"
        )
    assert err.value.reason == "mount_failed"


@pytest.mark.parametrize(
    ("side_effect", "raises"),
    [(None, False), (SupervisorNotFoundError("gone"), False), (SupervisorError("busy"), True)],
)
async def test_remove_smb_mount(
    hass: HomeAssistant, side_effect: Exception | None, raises: bool
) -> None:
    client = MagicMock()
    client.mounts.delete_mount = AsyncMock(side_effect=side_effect)
    with patch("homeassistant.components.hassio.get_supervisor_client", return_value=client):
        if raises:
            with pytest.raises(bt.ProvisionError):
                await bt.async_remove_smb_mount(hass, "m1")
        else:
            await bt.async_remove_smb_mount(hass, "m1")


async def test_setup_smb_mount_retries_with_the_same_credentials(hass: HomeAssistant) -> None:
    client = MagicMock()
    client.mounts.info = AsyncMock(return_value=MagicMock(mounts=[]))
    client.mounts.create_mount = AsyncMock(
        side_effect=[SupervisorError("auth"), SupervisorError("auth"), None]
    )
    with patch("homeassistant.components.hassio.get_supervisor_client", return_value=client):
        await bt.async_setup_smb_mount(
            hass, "m1", server="s", share="sh", username="u", password="p", attempts=4
        )
    assert client.mounts.create_mount.await_count == 3
    requests = {call.args[1] for call in client.mounts.create_mount.await_args_list}
    assert len({(r.username, r.password) for r in requests}) == 1


async def test_setup_smb_mount_gives_up_after_the_attempts(hass: HomeAssistant) -> None:
    client = MagicMock()
    client.mounts.info = AsyncMock(return_value=MagicMock(mounts=[]))
    client.mounts.create_mount = AsyncMock(side_effect=SupervisorError("auth"))
    with (
        patch("homeassistant.components.hassio.get_supervisor_client", return_value=client),
        pytest.raises(bt.ProvisionError) as err,
    ):
        await bt.async_setup_smb_mount(
            hass, "m1", server="s", share="sh", username="u", password="p", attempts=3
        )
    assert err.value.reason == "mount_failed" and client.mounts.create_mount.await_count == 3
