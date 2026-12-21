"""Config subentry flow: use a Storage Box as backup location."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntryState,
    ConfigSubentryFlow,
    SubentryFlowResult,
)
from homeassistant.const import CONF_API_TOKEN
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.hassio import is_hassio
from homeassistant.helpers.selector import (
    BooleanSelector,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import HetznerClient, HetznerError, HetznerForbiddenError, StorageBox
from .backup_target import (
    VERIFY_ATTEMPTS,
    ProvisionError,
    async_delete_auth_issue,
    async_delete_managed_subaccount,
    async_provision_subaccount,
    async_remove_smb_mount,
    async_reset_password,
    async_setup_smb_mount,
    async_verify_webdav,
    mount_name_for,
)
from .const import (
    CONF_DIRECTORY,
    CONF_MANAGED,
    CONF_METHOD,
    CONF_MOUNT_NAME,
    CONF_PASSWORD,
    CONF_SERVER,
    CONF_SHARE,
    CONF_STORAGE_BOX_ID,
    CONF_SUBACCOUNT_ID,
    CONF_USERNAME,
    LOGGER,
    METHOD_SMB,
    METHOD_WEBDAV,
)
from .coordinator import HetznerConfigEntry
from .webdav import InvalidServerError, base_url_for

CONF_SETUP = "setup"
SETUP_AUTOMATIC = "automatic"
SETUP_MANUAL = "manual"
CONF_DELETE_SUBACCOUNT = "delete_subaccount"
CONF_DELETE_MOUNT = "delete_mount"

PASSWORD_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


def subentry_unique_id(box_id: int) -> str:
    """Return the subentry unique id; one backup target per Storage Box."""
    return f"storage_box_{box_id}"


def _valid_server(server: str) -> bool:
    try:
        base_url_for(server)
    except InvalidServerError:
        return False
    return True


def _title(box_name: str, method: str) -> str:
    return f"{box_name} ({'WebDAV' if method == METHOD_WEBDAV else 'SMB'})"


class BackupTargetSubentryFlow(ConfigSubentryFlow):
    """Add, change or remove a Storage Box backup target."""

    def __init__(self) -> None:
        """Initialize the flow."""
        self._box: StorageBox | None = None
        self._method = METHOD_WEBDAV
        self._manual_error: str | None = None
        # Credentials Hetzner already accepted in this flow (new subaccount or
        # new password): a retry only verifies them again.
        self._provisioned: dict[str, Any] | None = None

    @property
    def _entry(self) -> HetznerConfigEntry:
        return self._get_entry()

    @property
    def _loaded(self) -> bool:
        return self._entry.state is ConfigEntryState.LOADED

    def _boxes(self) -> dict[int, StorageBox]:
        if not self._loaded:
            return {}
        storage = self._entry.runtime_data.storage
        return dict(storage.data.storage_boxes) if storage is not None else {}

    def _client(self) -> HetznerClient:
        """Return the API client, also while the entry is not loaded."""
        if self._loaded:
            return self._entry.runtime_data.client
        return HetznerClient(async_get_clientsession(self.hass), self._entry.data[CONF_API_TOKEN])

    # Adding a target

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Choose the Storage Box, the method and how to get credentials."""
        if not self._loaded:
            return self.async_abort(reason="entry_not_loaded")
        if self._entry.runtime_data.storage is None:
            return self.async_abort(reason="storage_unavailable")
        used = {subentry.unique_id for subentry in self._entry.subentries.values()}
        boxes = {
            box_id: box
            for box_id, box in self._boxes().items()
            if subentry_unique_id(box_id) not in used
        }
        if not boxes:
            return self.async_abort(reason="no_storage_box_available")

        methods = [METHOD_WEBDAV]
        if is_hassio(self.hass):
            methods.append(METHOD_SMB)

        if user_input is not None:
            self._box = boxes[int(user_input[CONF_STORAGE_BOX_ID])]
            self._method = (
                user_input[CONF_METHOD] if user_input[CONF_METHOD] in methods else METHOD_WEBDAV
            )
            if user_input[CONF_SETUP] == SETUP_AUTOMATIC:
                return await self.async_step_automatic()
            return await self.async_step_manual()

        schema = vol.Schema(
            {
                vol.Required(CONF_STORAGE_BOX_ID): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=str(box_id), label=box.name)
                            for box_id, box in boxes.items()
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Required(CONF_METHOD, default=METHOD_WEBDAV): SelectSelector(
                    SelectSelectorConfig(
                        options=methods,
                        translation_key="backup_method",
                        mode=SelectSelectorMode.LIST,
                    )
                ),
                vol.Required(CONF_SETUP, default=SETUP_AUTOMATIC): SelectSelector(
                    SelectSelectorConfig(
                        options=[SETUP_AUTOMATIC, SETUP_MANUAL],
                        translation_key="backup_setup",
                        mode=SelectSelectorMode.LIST,
                    )
                ),
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema)

    async def async_step_automatic(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Create (or adopt) a subaccount and connect it."""
        assert self._box is not None
        step_id = "automatic_smb" if self._method == METHOD_SMB else "automatic"
        errors: dict[str, str] = {}
        placeholders = {"box": self._box.name, "error": ""}
        if user_input is not None and self._provisioned is None:
            try:
                subaccount, password = await async_provision_subaccount(
                    self.hass, self._client(), self._entry.entry_id, self._box.id, self._method
                )
            except HetznerForbiddenError:
                self._manual_error = "read_only_token"
                return await self.async_step_manual()
            except HetznerError as err:
                LOGGER.debug("Creating the subaccount failed: %s", err)
                errors["base"] = "provision_failed"
                placeholders["error"] = str(err)
            else:
                self._provisioned = {
                    CONF_STORAGE_BOX_ID: self._box.id,
                    CONF_METHOD: self._method,
                    CONF_MANAGED: True,
                    CONF_SUBACCOUNT_ID: subaccount.id,
                    CONF_SERVER: subaccount.server,
                    CONF_USERNAME: subaccount.username,
                    CONF_PASSWORD: password,
                    CONF_DIRECTORY: "",
                    CONF_SHARE: subaccount.username,
                }
        if user_input is not None and self._provisioned is not None:
            # On failure the subaccount stays: submitting again retries the
            # connection with the same credentials.
            data = dict(self._provisioned)
            if error := await self._async_connect(data, attempts=VERIFY_ATTEMPTS):
                errors["base"], placeholders["error"] = error
            else:
                return self._async_create(data)

        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema({}),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_automatic_smb(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Automatic setup for SMB (separate step for its own description)."""
        return await self.async_step_automatic(user_input)

    async def async_step_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Enter credentials of an existing subaccount or the main account."""
        assert self._box is not None
        step_id = "manual_smb" if self._method == METHOD_SMB else "manual"
        errors: dict[str, str] = {}
        if self._manual_error:
            errors["base"] = self._manual_error
            self._manual_error = None
            user_input = None
        placeholders = {"box": self._box.name, "error": ""}
        if user_input is not None:
            data = self._manual_data(user_input, managed=False)
            if not _valid_server(data[CONF_SERVER]):
                errors[CONF_SERVER] = "invalid_server"
            elif error := await self._async_connect(data, attempts=1):
                errors["base"], placeholders["error"] = error
            else:
                return self._async_create(data)

        return self.async_show_form(
            step_id=step_id,
            data_schema=self.add_suggested_values_to_schema(
                self._credentials_schema(), user_input or {CONF_SERVER: self._box.server or ""}
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_manual_smb(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Manual setup for SMB (separate step for its own description)."""
        return await self.async_step_manual(user_input)

    def _credentials_schema(self) -> vol.Schema:
        extra = (
            {vol.Optional(CONF_SHARE): TextSelector()}
            if self._method == METHOD_SMB
            else {vol.Optional(CONF_DIRECTORY): TextSelector()}
        )
        return vol.Schema(
            {
                vol.Required(CONF_SERVER): TextSelector(),
                vol.Required(CONF_USERNAME): TextSelector(),
                vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR,
                **extra,
            }
        )

    def _manual_data(self, user_input: dict[str, Any], *, managed: bool) -> dict[str, Any]:
        assert self._box is not None
        username = user_input[CONF_USERNAME].strip()
        return {
            CONF_STORAGE_BOX_ID: self._box.id,
            CONF_METHOD: self._method,
            CONF_MANAGED: managed,
            CONF_SUBACCOUNT_ID: None,
            CONF_SERVER: user_input[CONF_SERVER].strip(),
            CONF_USERNAME: username,
            CONF_PASSWORD: user_input[CONF_PASSWORD],
            CONF_DIRECTORY: (user_input.get(CONF_DIRECTORY) or "").strip().strip("/"),
            CONF_SHARE: (user_input.get(CONF_SHARE) or "").strip().strip("/") or username,
        }

    async def _async_connect(
        self, data: dict[str, Any], *, attempts: int
    ) -> tuple[str, str] | None:
        """Verify access (WebDAV) or create the mount (SMB); return an error."""
        try:
            if data[CONF_METHOD] == METHOD_SMB:
                data[CONF_MOUNT_NAME] = mount_name_for(data[CONF_STORAGE_BOX_ID])
                await async_setup_smb_mount(
                    self.hass,
                    data[CONF_MOUNT_NAME],
                    server=data[CONF_SERVER],
                    share=data[CONF_SHARE],
                    username=data[CONF_USERNAME],
                    password=data[CONF_PASSWORD],
                    attempts=attempts,
                )
            else:
                await async_verify_webdav(self.hass, data, attempts=attempts)
        except InvalidServerError as err:
            return "invalid_server", str(err)
        except ProvisionError as err:
            LOGGER.debug("Connecting the backup target failed: %s", err)
            return err.reason, err.detail
        return None

    def _async_create(self, data: dict[str, Any]) -> SubentryFlowResult:
        assert self._box is not None
        return self.async_create_entry(
            title=_title(self._box.name, self._method),
            data=data,
            unique_id=subentry_unique_id(self._box.id),
        )

    # Changing or removing a target

    def _load_reconfigure(self) -> dict[str, Any]:
        data = dict(self._get_reconfigure_subentry().data)
        self._method = data[CONF_METHOD]
        box_id = data[CONF_STORAGE_BOX_ID]
        self._box = self._boxes().get(box_id) or StorageBox.from_api(
            {"id": box_id, "name": str(box_id)}
        )
        return data

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Offer password reset, new credentials or removal."""
        data = self._load_reconfigure()
        options = ["credentials", "remove"]
        if data.get(CONF_MANAGED) and data.get(CONF_SUBACCOUNT_ID):
            options.insert(0, "reset_password")
        return self.async_show_menu(step_id="reconfigure", menu_options=options)

    async def async_step_reset_password(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Give the managed subaccount a new password through the API.

        The new password is stored as soon as Hetzner accepted it, before it
        is verified: the old one no longer works at that point.
        """
        data = self._load_reconfigure()
        errors: dict[str, str] = {}
        placeholders = {"error": ""}
        if user_input is not None and self._provisioned is None:
            try:
                data[CONF_PASSWORD] = await async_reset_password(
                    self._client(),
                    data[CONF_STORAGE_BOX_ID],
                    data[CONF_SUBACCOUNT_ID],
                )
            except HetznerForbiddenError:
                errors["base"] = "read_only_token"
            except HetznerError as err:
                errors["base"] = "provision_failed"
                placeholders["error"] = str(err)
            else:
                self.hass.config_entries.async_update_subentry(
                    self._entry, self._get_reconfigure_subentry(), data=data
                )
                self._provisioned = data
        if user_input is not None and self._provisioned is not None:
            if error := await self._async_connect(data, attempts=VERIFY_ATTEMPTS):
                errors["base"], placeholders["error"] = error
            else:
                return self._async_save(data)
        return self.async_show_form(
            step_id="reset_password",
            data_schema=vol.Schema({}),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_credentials(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Enter new credentials by hand."""
        data = self._load_reconfigure()
        errors: dict[str, str] = {}
        placeholders = {"error": ""}
        if user_input is not None:
            new = self._manual_data(user_input, managed=bool(data.get(CONF_MANAGED)))
            # Keep the subaccount link only if it is still the same account
            if new[CONF_USERNAME] == data[CONF_USERNAME]:
                new[CONF_SUBACCOUNT_ID] = data.get(CONF_SUBACCOUNT_ID)
            else:
                new[CONF_MANAGED] = False
            if not _valid_server(new[CONF_SERVER]):
                errors[CONF_SERVER] = "invalid_server"
            elif error := await self._async_connect(new, attempts=1):
                errors["base"], placeholders["error"] = error
            else:
                return self._async_save(new)
        suggested = {
            key: data.get(key) for key in (CONF_SERVER, CONF_USERNAME, CONF_DIRECTORY, CONF_SHARE)
        }
        return self.async_show_form(
            step_id="credentials",
            data_schema=self.add_suggested_values_to_schema(
                self._credentials_schema(), user_input or suggested
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    def _async_save(self, data: dict[str, Any]) -> SubentryFlowResult:
        subentry = self._get_reconfigure_subentry()
        async_delete_auth_issue(self.hass, subentry.subentry_id)
        return self.async_update_and_abort(self._entry, subentry, data=data)

    async def async_step_remove(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Remove the target; deleting anything on the box is opt-in."""
        data = self._load_reconfigure()
        subentry = self._get_reconfigure_subentry()
        managed = bool(data.get(CONF_MANAGED) and data.get(CONF_SUBACCOUNT_ID))
        smb = data[CONF_METHOD] == METHOD_SMB and bool(data.get(CONF_MOUNT_NAME))
        errors: dict[str, str] = {}
        placeholders = {"error": ""}
        if user_input is not None:
            try:
                if smb and user_input.get(CONF_DELETE_MOUNT):
                    await async_remove_smb_mount(self.hass, data[CONF_MOUNT_NAME])
                if managed and user_input.get(CONF_DELETE_SUBACCOUNT):
                    await async_delete_managed_subaccount(
                        self.hass,
                        self._client(),
                        self._entry.entry_id,
                        subentry.subentry_id,
                        data,
                    )
            except ProvisionError as err:
                errors["base"], placeholders["error"] = err.reason, err.detail
            except HetznerForbiddenError:
                errors["base"] = "read_only_token"
            except HetznerError as err:
                errors["base"] = "provision_failed"
                placeholders["error"] = str(err)
            else:
                async_delete_auth_issue(self.hass, subentry.subentry_id)
                self.hass.config_entries.async_remove_subentry(self._entry, subentry.subentry_id)
                return self.async_abort(reason="removed")

        fields: dict[Any, Any] = {}
        if smb:
            fields[vol.Required(CONF_DELETE_MOUNT, default=False)] = BooleanSelector()
        if managed:
            fields[vol.Required(CONF_DELETE_SUBACCOUNT, default=False)] = BooleanSelector()
        return self.async_show_form(
            step_id="remove",
            data_schema=vol.Schema(fields),
            errors=errors,
            description_placeholders=placeholders,
        )
