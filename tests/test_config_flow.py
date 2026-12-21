"""Tests for the config flow: user, duplicates, reauth, reconfigure and options."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
import voluptuous as vol
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.const import CONF_API_TOKEN, CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hetzner_cloud.const import (
    CONF_CLOUD_SCAN_INTERVAL,
    CONF_SERVER_METRICS,
    CONF_STORAGE_SCAN_INTERVAL,
    DOMAIN,
)

from .common import FakeHetzner, Reply, load_fixture
from .const import ENTRY_TITLE, OTHER_TOKEN, TOKEN


async def _start_user(hass: HomeAssistant) -> dict[str, Any]:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "user"
    return result


async def test_user_flow_creates_entry(hass: HomeAssistant, api: FakeHetzner) -> None:
    result = await _start_user(hass)
    assert not result["errors"]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_NAME: " Prod ", CONF_API_TOKEN: f"  {TOKEN}  "}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Prod"
    assert result["data"] == {CONF_API_TOKEN: TOKEN}
    await hass.async_block_till_done()
    (entry,) = hass.config_entries.async_entries(DOMAIN)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id is None


async def test_blank_name_falls_back_to_default(hass: HomeAssistant, api: FakeHetzner) -> None:
    result = await _start_user(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_NAME: "   ", CONF_API_TOKEN: TOKEN}
    )
    assert result["title"] == "Hetzner Cloud"


async def test_user_flow_without_storage_box_access(hass: HomeAssistant, api: FakeHetzner) -> None:
    api.fail("GET", "/storage_boxes", 403, "error_forbidden")
    result = await _start_user(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_NAME: "Servers only", CONF_API_TOKEN: TOKEN}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize(
    ("status", "fixture", "error"),
    [
        (401, "error_unauthorized", "invalid_auth"),
        (403, "error_forbidden", "invalid_auth"),
        (403, "error_maintenance", "maintenance"),
        (429, "error_rate_limit", "rate_limited"),
        (500, "error_server", "cannot_connect"),
        (502, None, "cannot_connect"),
        (400, "error_password", "unknown"),
        (403, "error_resource_limit", "unknown"),
    ],
)
async def test_user_flow_errors_and_recovery(
    hass: HomeAssistant, api: FakeHetzner, status: int, fixture: str | None, error: str
) -> None:
    api.fail("GET", "/servers", status, fixture)
    result = await _start_user(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_NAME: "Prod", CONF_API_TOKEN: "bad"}
    )
    assert result["type"] is FlowResultType.FORM and result["errors"] == {"base": error}
    # the form keeps what was typed
    assert result["data_schema"]({CONF_NAME: "Prod", CONF_API_TOKEN: "bad"})[CONF_NAME] == "Prod"
    api.add("GET", "/servers", Reply(body=load_fixture("servers")))
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_NAME: "Prod", CONF_API_TOKEN: TOKEN}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_user_flow_malformed_body_is_cannot_connect(
    hass: HomeAssistant, api: FakeHetzner
) -> None:
    api.add("GET", "/servers", Reply(text="<html>portal</html>"))
    result = await _start_user(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_NAME: "x", CONF_API_TOKEN: TOKEN}
    )
    assert result["errors"] == {"base": "cannot_connect"}


async def test_duplicate_token_aborts_before_any_request(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    before = len(api.requests)
    result = await _start_user(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_NAME: "Again", CONF_API_TOKEN: f" {TOKEN} "}
    )
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"
    assert len(api.requests) == before


async def test_duplicate_project_with_other_token_aborts(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    result = await _start_user(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_NAME: "Again", CONF_API_TOKEN: OTHER_TOKEN}
    )
    assert (
        result["type"] is FlowResultType.ABORT and result["reason"] == "project_already_configured"
    )
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_duplicate_project_recognised_by_storage_box_only(
    hass: HomeAssistant, api: FakeHetzner, config_entry: MockConfigEntry
) -> None:
    api.servers = []
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    result = await _start_user(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_NAME: "B", CONF_API_TOKEN: OTHER_TOKEN}
    )
    assert (
        result["type"] is FlowResultType.ABORT and result["reason"] == "project_already_configured"
    )


async def test_empty_projects_cannot_be_told_apart(
    hass: HomeAssistant, api: FakeHetzner, config_entry: MockConfigEntry
) -> None:
    """Without resources there is nothing to compare, so a second token is accepted."""
    api.servers = []
    api.boxes = []
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    result = await _start_user(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_NAME: "B", CONF_API_TOKEN: OTHER_TOKEN}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_ignored_entries_do_not_count_as_duplicates(
    hass: HomeAssistant, api: FakeHetzner
) -> None:
    MockConfigEntry(domain=DOMAIN, source="ignore", data={CONF_API_TOKEN: TOKEN}).add_to_hass(hass)
    result = await _start_user(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_NAME: "x", CONF_API_TOKEN: TOKEN}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


# Reauthentication


async def test_reauth_updates_token_and_reloads(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    result = await init_integration.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    assert result["description_placeholders"] == {"name": ENTRY_TITLE}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_TOKEN: f" {OTHER_TOKEN} "}
    )
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert init_integration.data[CONF_API_TOKEN] == OTHER_TOKEN
    assert init_integration.state is ConfigEntryState.LOADED


@pytest.mark.parametrize(
    ("status", "fixture", "error"),
    [
        (401, "error_unauthorized", "invalid_auth"),
        (403, "error_maintenance", "maintenance"),
        (500, None, "cannot_connect"),
        (429, None, "rate_limited"),
    ],
)
async def test_reauth_errors_keep_form_open(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    api: FakeHetzner,
    status: int,
    fixture: str | None,
    error: str,
) -> None:
    result = await init_integration.start_reauth_flow(hass)
    api.fail("GET", "/servers", status, fixture)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_TOKEN: "bad"}
    )
    assert result["type"] is FlowResultType.FORM and result["errors"] == {"base": error}
    assert init_integration.data[CONF_API_TOKEN] == TOKEN


async def test_reauth_token_used_by_other_entry(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    MockConfigEntry(domain=DOMAIN, title="Other", data={CONF_API_TOKEN: OTHER_TOKEN}).add_to_hass(
        hass
    )
    result = await init_integration.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_TOKEN: OTHER_TOKEN}
    )
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"


async def test_reauth_with_token_of_another_project(
    hass: HomeAssistant, api: FakeHetzner, config_entry: MockConfigEntry
) -> None:
    """A token that sees resources of a different, already configured entry is refused."""
    other = MockConfigEntry(domain=DOMAIN, title="Other", data={CONF_API_TOKEN: OTHER_TOKEN})
    other.add_to_hass(hass)
    await hass.config_entries.async_setup(other.entry_id)
    await hass.async_block_till_done()
    config_entry.add_to_hass(hass)  # not loaded, so it owns no devices
    result = await config_entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_TOKEN: "another-token"}
    )
    assert (
        result["type"] is FlowResultType.ABORT and result["reason"] == "project_already_configured"
    )


async def test_unrelated_devices_of_other_entries_do_not_block(
    hass: HomeAssistant, api: FakeHetzner
) -> None:
    other = MockConfigEntry(domain=DOMAIN, title="Other", data={CONF_API_TOKEN: OTHER_TOKEN})
    other.add_to_hass(hass)
    dr.async_get(hass).async_get_or_create(
        config_entry_id=other.entry_id, identifiers={(DOMAIN, "server_9999")}
    )
    result = await _start_user(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_NAME: "New", CONF_API_TOKEN: TOKEN}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


# Reconfigure


async def test_reconfigure_renames_and_keeps_token(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    result = await init_integration.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_NAME: " Renamed "}
    )
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert init_integration.title == "Renamed"
    assert init_integration.data[CONF_API_TOKEN] == TOKEN


async def test_reconfigure_blank_name_keeps_title(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    result = await init_integration.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_NAME: "  "})
    assert result["reason"] == "reconfigure_successful" and init_integration.title == ENTRY_TITLE


async def test_reconfigure_new_token(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    result = await init_integration.start_reconfigure_flow(hass)
    # the same project through the new token is not a different project: it is this entry
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_NAME: ENTRY_TITLE, CONF_API_TOKEN: OTHER_TOKEN}
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert init_integration.data[CONF_API_TOKEN] == OTHER_TOKEN
    assert init_integration.state is ConfigEntryState.LOADED


async def test_reconfigure_invalid_token_then_fix(
    hass: HomeAssistant, init_integration: MockConfigEntry, api: FakeHetzner
) -> None:
    result = await init_integration.start_reconfigure_flow(hass)
    api.fail("GET", "/servers", 401, "error_unauthorized")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_NAME: ENTRY_TITLE, CONF_API_TOKEN: "bad"}
    )
    assert result["type"] is FlowResultType.FORM and result["errors"] == {"base": "invalid_auth"}
    api.add("GET", "/servers", Reply(body=load_fixture("servers")))
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_NAME: ENTRY_TITLE, CONF_API_TOKEN: OTHER_TOKEN}
    )
    assert result["reason"] == "reconfigure_successful"


async def test_reconfigure_token_used_elsewhere(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    MockConfigEntry(domain=DOMAIN, title="Other", data={CONF_API_TOKEN: OTHER_TOKEN}).add_to_hass(
        hass
    )
    result = await init_integration.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_NAME: "x", CONF_API_TOKEN: OTHER_TOKEN}
    )
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"


async def test_reconfigure_with_token_of_another_project(
    hass: HomeAssistant, api: FakeHetzner, config_entry: MockConfigEntry
) -> None:
    other = MockConfigEntry(domain=DOMAIN, title="Other", data={CONF_API_TOKEN: "t-other"})
    other.add_to_hass(hass)
    await hass.config_entries.async_setup(other.entry_id)
    await hass.async_block_till_done()
    config_entry.add_to_hass(hass)  # not loaded, so it owns no devices
    result = await config_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_NAME: "x", CONF_API_TOKEN: "t-new"}
    )
    assert (
        result["type"] is FlowResultType.ABORT and result["reason"] == "project_already_configured"
    )


# Options


async def test_options_form_defaults(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    result = await hass.config_entries.options.async_init(init_integration.entry_id)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "init"
    defaults = result["data_schema"]({})
    assert defaults == {
        CONF_CLOUD_SCAN_INTERVAL: 60,
        CONF_STORAGE_SCAN_INTERVAL: 15,
        CONF_SERVER_METRICS: True,
    }


async def test_options_are_stored_and_applied(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("sensor", DOMAIN, "server_1001_cpu_usage")
    result = await hass.config_entries.options.async_init(init_integration.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_CLOUD_SCAN_INTERVAL: 120.0,
            CONF_STORAGE_SCAN_INTERVAL: 30.0,
            CONF_SERVER_METRICS: False,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {
        CONF_CLOUD_SCAN_INTERVAL: 120,
        CONF_STORAGE_SCAN_INTERVAL: 30,
        CONF_SERVER_METRICS: False,
    }
    assert all(
        isinstance(value, int)
        for key, value in result["data"].items()
        if key != CONF_SERVER_METRICS
    )
    await hass.async_block_till_done()  # the options flow reloads the entry
    runtime = init_integration.runtime_data
    assert runtime.cloud.update_interval == timedelta(seconds=120)
    assert runtime.storage.update_interval == timedelta(minutes=30)
    assert not runtime.cloud.metrics_enabled
    assert registry.async_get_entity_id("sensor", DOMAIN, "server_1001_cpu_usage") is None
    assert registry.async_get_entity_id("sensor", DOMAIN, "server_1001_status")


@pytest.mark.parametrize(
    "bad",
    [
        {CONF_CLOUD_SCAN_INTERVAL: 5},
        {CONF_STORAGE_SCAN_INTERVAL: 1},
        {CONF_CLOUD_SCAN_INTERVAL: 99999},
    ],
)
async def test_options_selector_ranges(
    hass: HomeAssistant, init_integration: MockConfigEntry, bad: dict[str, int]
) -> None:
    result = await hass.config_entries.options.async_init(init_integration.entry_id)
    with pytest.raises(vol.Invalid):
        result["data_schema"](bad)


async def test_options_show_stored_values(
    hass: HomeAssistant, api: FakeHetzner, config_entry: MockConfigEntry
) -> None:
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry,
        options={
            CONF_CLOUD_SCAN_INTERVAL: 90,
            CONF_STORAGE_SCAN_INTERVAL: 20,
            CONF_SERVER_METRICS: False,
        },
    )
    await hass.config_entries.async_setup(config_entry.entry_id)
    result = await hass.config_entries.options.async_init(config_entry.entry_id)
    assert result["data_schema"]({}) == {
        CONF_CLOUD_SCAN_INTERVAL: 90,
        CONF_STORAGE_SCAN_INTERVAL: 20,
        CONF_SERVER_METRICS: False,
    }
