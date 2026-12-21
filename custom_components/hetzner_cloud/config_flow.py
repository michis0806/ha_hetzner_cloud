"""Config flow for the Hetzner Cloud integration."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_API_TOKEN, CONF_NAME
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import (
    HetznerAuthenticationError,
    HetznerClient,
    HetznerConnectionError,
    HetznerError,
    HetznerForbiddenError,
    HetznerMaintenanceError,
    HetznerRateLimitError,
)
from .backup_flow import BackupTargetSubentryFlow
from .const import (
    CONF_CLOUD_SCAN_INTERVAL,
    CONF_SERVER_METRICS,
    CONF_STORAGE_SCAN_INTERVAL,
    DEFAULT_CLOUD_SCAN_INTERVAL,
    DEFAULT_SERVER_METRICS,
    DEFAULT_STORAGE_SCAN_INTERVAL,
    DOMAIN,
    LOGGER,
    MAX_CLOUD_SCAN_INTERVAL,
    MAX_STORAGE_SCAN_INTERVAL,
    MIN_CLOUD_SCAN_INTERVAL,
    MIN_STORAGE_SCAN_INTERVAL,
    SERVER_DEVICE_PREFIX,
    STORAGE_BOX_DEVICE_PREFIX,
    SUBENTRY_TYPE_BACKUP,
)

DEFAULT_NAME = "Hetzner Cloud"

TOKEN_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))

USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_NAME, default=DEFAULT_NAME): TextSelector(),
        vol.Required(CONF_API_TOKEN): TOKEN_SELECTOR,
    }
)
REAUTH_SCHEMA = vol.Schema({vol.Required(CONF_API_TOKEN): TOKEN_SELECTOR})


class HetznerCloudConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Hetzner Cloud.

    The API offers no way to identify the project behind a token, so entries
    have no unique ID. Duplicates are detected by comparing tokens and by
    checking whether a server or Storage Box the token can see already
    belongs to another entry (a project without any resources cannot be
    recognised that way).
    """

    VERSION = 1
    MINOR_VERSION = 1

    _resource_identifiers: set[str]

    async def _async_validate(self, token: str) -> dict[str, str]:
        """Check the token against the Cloud API and return form errors."""
        client = HetznerClient(async_get_clientsession(self.hass), token)
        try:
            servers = await client.async_get_servers()
        except HetznerAuthenticationError, HetznerForbiddenError:
            return {"base": "invalid_auth"}
        except HetznerMaintenanceError:
            return {"base": "maintenance"}
        except HetznerConnectionError:
            return {"base": "cannot_connect"}
        except HetznerRateLimitError:
            return {"base": "rate_limited"}
        except HetznerError:
            LOGGER.exception("Unexpected API error while validating the token")
            return {"base": "unknown"}
        self._resource_identifiers = {f"{SERVER_DEVICE_PREFIX}_{server.id}" for server in servers}
        try:
            boxes = await client.async_get_storage_boxes()
        except HetznerError:
            boxes = []
        self._resource_identifiers |= {f"{STORAGE_BOX_DEVICE_PREFIX}_{box.id}" for box in boxes}
        return {}

    def _project_in_use(self, exclude: ConfigEntry | None = None) -> bool:
        """Return True if a resource of the validated token belongs to another entry."""
        dev_reg = dr.async_get(self.hass)
        wanted = {(DOMAIN, identifier) for identifier in self._resource_identifiers}
        for entry in self._async_current_entries(include_ignore=False):
            if exclude is not None and entry.entry_id == exclude.entry_id:
                continue
            for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
                if device.identifiers & wanted:
                    return True
        return False

    def _token_in_use(self, token: str, exclude: ConfigEntry | None = None) -> bool:
        return any(
            entry.data.get(CONF_API_TOKEN) == token
            for entry in self._async_current_entries(include_ignore=False)
            if exclude is None or entry.entry_id != exclude.entry_id
        )

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask for a name and an API token."""
        errors: dict[str, str] = {}
        if user_input is not None:
            token = user_input[CONF_API_TOKEN].strip()
            self._async_abort_entries_match({CONF_API_TOKEN: token})
            if not (errors := await self._async_validate(token)):
                if self._project_in_use():
                    return self.async_abort(reason="project_already_configured")
                return self.async_create_entry(
                    title=user_input[CONF_NAME].strip() or DEFAULT_NAME,
                    data={CONF_API_TOKEN: token},
                )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(USER_SCHEMA, user_input),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Start reauthentication after the token was rejected."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for a new API token."""
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        if user_input is not None:
            token = user_input[CONF_API_TOKEN].strip()
            if self._token_in_use(token, exclude=entry):
                return self.async_abort(reason="already_configured")
            if not (errors := await self._async_validate(token)):
                if self._project_in_use(exclude=entry):
                    return self.async_abort(reason="project_already_configured")
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_API_TOKEN: token}
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=REAUTH_SCHEMA,
            description_placeholders={"name": entry.title},
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the name or the API token of an entry."""
        errors: dict[str, str] = {}
        entry = self._get_reconfigure_entry()
        if user_input is not None:
            title = user_input[CONF_NAME].strip() or entry.title
            token = (user_input.get(CONF_API_TOKEN) or "").strip() or entry.data[CONF_API_TOKEN]
            if self._token_in_use(token, exclude=entry):
                return self.async_abort(reason="already_configured")
            if not (errors := await self._async_validate(token)):
                if self._project_in_use(exclude=entry):
                    return self.async_abort(reason="project_already_configured")
                return self.async_update_reload_and_abort(
                    entry, title=title, data_updates={CONF_API_TOKEN: token}
                )
        schema = vol.Schema(
            {
                vol.Required(CONF_NAME, default=entry.title): TextSelector(),
                vol.Optional(CONF_API_TOKEN): TOKEN_SELECTOR,
            }
        )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=schema,
            errors=errors,
        )

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Return the subentry types: Storage Box backup targets."""
        return {SUBENTRY_TYPE_BACKUP: BackupTargetSubentryFlow}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> HetznerCloudOptionsFlow:
        """Return the options flow."""
        return HetznerCloudOptionsFlow()


class HetznerCloudOptionsFlow(OptionsFlowWithReload):
    """Polling intervals and server metrics."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Manage the options."""
        if user_input is not None:
            return self.async_create_entry(
                data={
                    CONF_CLOUD_SCAN_INTERVAL: int(user_input[CONF_CLOUD_SCAN_INTERVAL]),
                    CONF_STORAGE_SCAN_INTERVAL: int(user_input[CONF_STORAGE_SCAN_INTERVAL]),
                    CONF_SERVER_METRICS: user_input[CONF_SERVER_METRICS],
                }
            )

        options = self.config_entry.options
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_CLOUD_SCAN_INTERVAL,
                    default=options.get(CONF_CLOUD_SCAN_INTERVAL, DEFAULT_CLOUD_SCAN_INTERVAL),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=MIN_CLOUD_SCAN_INTERVAL,
                        max=MAX_CLOUD_SCAN_INTERVAL,
                        step=1,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="s",
                    )
                ),
                vol.Required(
                    CONF_STORAGE_SCAN_INTERVAL,
                    default=options.get(CONF_STORAGE_SCAN_INTERVAL, DEFAULT_STORAGE_SCAN_INTERVAL),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=MIN_STORAGE_SCAN_INTERVAL,
                        max=MAX_STORAGE_SCAN_INTERVAL,
                        step=1,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="min",
                    )
                ),
                vol.Required(
                    CONF_SERVER_METRICS,
                    default=options.get(CONF_SERVER_METRICS, DEFAULT_SERVER_METRICS),
                ): BooleanSelector(),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
