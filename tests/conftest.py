"""Shared fixtures."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Generator
from unittest.mock import patch

import aiohttp
import pytest
from homeassistant.const import CONF_API_TOKEN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.hetzner_cloud import backup, backup_target, webdav
from custom_components.hetzner_cloud.api import HetznerClient
from custom_components.hetzner_cloud.const import DOMAIN

from .common import FakeHetzner
from .const import ENTRY_TITLE, INSTANCE_ID, TOKEN
from .webdav_server import FakeWebDavServer


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Allow Home Assistant to load the integration from custom_components."""


@pytest.fixture
def mock_bluetooth_adapters() -> Generator[None]:
    """Skip the bluetooth patches of the plugin.

    The plugin patches ``habluetooth.util.recover_adapter``, which newer
    releases of habluetooth (installed unpinned next to Home Assistant) no
    longer have. This integration does not use Bluetooth.
    """
    yield


@pytest.fixture(autouse=True)
def fast_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Do not really sleep while polling actions or verifying new subaccounts."""
    # The defaults are keyword-only arguments, bound when the function was defined
    monkeypatch.setitem(HetznerClient.async_wait_for_action.__kwdefaults__, "interval", 0)
    monkeypatch.setitem(HetznerClient.async_wait_for_action.__kwdefaults__, "max_wait", 5.0)
    monkeypatch.setattr(backup_target, "VERIFY_DELAY", 0)


@pytest.fixture(autouse=True)
def fixed_instance_id() -> Generator[None]:
    """Use a stable Home Assistant instance id (it is part of subaccount labels)."""
    with patch("homeassistant.helpers.instance_id.async_get", return_value=INSTANCE_ID):
        yield


@pytest.fixture(autouse=True)
def reset_move_memory() -> Generator[None]:
    """The agent remembers servers without MOVE in module state; start clean."""
    backup._MOVE_UNSUPPORTED_SERVERS.clear()
    yield
    backup._MOVE_UNSUPPORTED_SERVERS.clear()


@pytest.fixture
def api(aioclient_mock: AiohttpClientMocker) -> FakeHetzner:
    """Fake of both Hetzner APIs with a healthy default project."""
    return FakeHetzner(aioclient_mock)


@pytest.fixture
def config_entry() -> MockConfigEntry:
    """A config entry with a token only."""
    return MockConfigEntry(domain=DOMAIN, title=ENTRY_TITLE, data={CONF_API_TOKEN: TOKEN})


@pytest.fixture
async def init_integration(
    hass: HomeAssistant, config_entry: MockConfigEntry, api: FakeHetzner
) -> MockConfigEntry:
    """Set up the integration against the healthy fake API."""
    config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    return config_entry


@pytest.fixture
def setup_entry(
    hass: HomeAssistant, config_entry: MockConfigEntry, api: FakeHetzner
) -> Callable[..., Awaitable[MockConfigEntry]]:
    """Return a coroutine function that sets up the entry (api already tuned)."""

    async def _setup(enabled: tuple[str, ...] = (), **options: object) -> MockConfigEntry:
        config_entry.add_to_hass(hass)
        if options:
            hass.config_entries.async_update_entry(config_entry, options=options)
        registry = er.async_get(hass)
        for platform, unique_id in (item.split(":", 1) for item in enabled):
            registry.async_get_or_create(
                platform, DOMAIN, unique_id, config_entry=config_entry, disabled_by=None
            )
        await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
        return config_entry

    return _setup


@pytest.fixture
def short_transfer_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail a stalled transfer after 3 s instead of 5 minutes.

    When the fake server (aiohttp's own web server) aborts a request while the
    body is still arriving, the aiohttp 3.13 server used with Home Assistant
    2026.6 can stop reading before the abort takes effect, so the client only
    notices through the read timeout. The client itself fails at once against a
    server that resets the connection (both aiohttp versions); the outcome is a
    WebDavConnectionError either way.
    """
    monkeypatch.setattr(webdav, "TRANSFER_TIMEOUT", aiohttp.ClientTimeout(total=60, sock_read=3))


@pytest.fixture
async def dav(
    socket_enabled: None, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[FakeWebDavServer]:
    """An in-process WebDAV server on 127.0.0.1 and a free port.

    It speaks plain HTTP, which the integration otherwise refuses.
    """
    monkeypatch.setattr(webdav, "ALLOWED_SCHEMES", frozenset({"https", "http"}))
    server = FakeWebDavServer()
    await server.start()
    try:
        yield server
    finally:
        await server.stop()
