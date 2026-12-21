"""Power switch for Hetzner Cloud servers."""

from __future__ import annotations

import asyncio
from functools import partial
from time import monotonic
from typing import Any

from homeassistant.components.switch import SwitchDeviceClass, SwitchEntity, SwitchEntityDescription
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import ACTION_POLL_TIMEOUT
from .const import SERVER_STATUS_OFF, SERVER_STATUS_ON
from .coordinator import HetznerConfigEntry
from .entity import HetznerServerEntity, async_add_dynamic_entities, async_run_action

# Actions are independent per server and mostly spent waiting for Hetzner,
# so they do not need to be serialised.
PARALLEL_UPDATES = 0

# Follow-up refreshes after a power action: at most this many, this far apart
FOLLOW_UP_REFRESHES = 5
FOLLOW_UP_INTERVAL = 15.0

POWER_SWITCH = SwitchEntityDescription(
    key="power",
    translation_key="power",
    device_class=SwitchDeviceClass.SWITCH,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HetznerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Hetzner Cloud switches."""
    cloud = entry.runtime_data.cloud
    async_add_dynamic_entities(
        entry,
        cloud,
        lambda coordinator: coordinator.data.servers,
        lambda server_id: [HetznerServerPowerSwitch(cloud, server_id, POWER_SWITCH)],
        async_add_entities,
    )


class HetznerServerPowerSwitch(HetznerServerEntity, SwitchEntity):
    """Power a server on, or shut it down gracefully (ACPI).

    Hetzner reports a power action as finished once the request reached the
    server, which can be well before the status changes (a guest may take a
    minute to shut down). The switch therefore keeps showing the requested
    state for a bounded time and refreshes a few times until the status
    catches up.
    """

    _target: bool | None = None
    _target_deadline = 0.0
    _follow_up: asyncio.Task[None] | None = None

    def _actual_state(self) -> bool | None:
        status = self.server.status
        if status in SERVER_STATUS_ON:
            return True
        if status in SERVER_STATUS_OFF:
            return False
        # Other transitional states (migrating, rebuilding, ...) are unknown
        return None

    @property
    def is_on(self) -> bool | None:
        """Return the requested state while it is pending, else the real one."""
        if self._target is not None:
            return self._target
        return self._actual_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        if self._target is not None and (
            not self.available
            or self._actual_state() == self._target
            or monotonic() > self._target_deadline
        ):
            self._target = None
        super()._handle_coordinator_update()

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Power the server on."""
        await self._async_power("poweron", target=True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Shut the server down via ACPI; the guest OS must handle the request."""
        await self._async_power("shutdown", target=False)

    async def _async_power(self, action: str, *, target: bool) -> None:
        client = self.coordinator.client
        self._target = target
        # Generous while the action itself is pending, see below for afterwards
        self._target_deadline = monotonic() + ACTION_POLL_TIMEOUT + self._follow_up_window()
        self.async_write_ha_state()
        try:
            await async_run_action(
                self,
                partial(client.async_server_action, self.server_id, action),
                partial(client.async_get_server_action, self.server_id),
            )
        except Exception:
            self._target = None
            self.async_write_ha_state()
            raise
        if self._target is None:
            return
        self._target_deadline = monotonic() + self._follow_up_window()
        if self._follow_up is not None:
            self._follow_up.cancel()
        self._follow_up = self.coordinator.config_entry.async_create_background_task(
            self.hass, self._async_follow_up(), f"{self.entity_id} power follow-up"
        )

    @staticmethod
    def _follow_up_window() -> float:
        return FOLLOW_UP_INTERVAL * (FOLLOW_UP_REFRESHES + 1)

    async def _async_follow_up(self) -> None:
        """Refresh a few times until the server reached the requested state."""
        for _ in range(FOLLOW_UP_REFRESHES):
            await asyncio.sleep(FOLLOW_UP_INTERVAL)
            if self._target is None:
                return
            await self.coordinator.async_refresh()
        if self._target is not None:
            self._target = None
            self.async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        """Stop pending follow-up refreshes."""
        if self._follow_up is not None:
            self._follow_up.cancel()
        await super().async_will_remove_from_hass()
