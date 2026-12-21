"""Data update coordinators for the Hetzner Cloud integration."""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass, field, replace
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    PER_PAGE,
    HetznerAuthenticationError,
    HetznerClient,
    HetznerError,
    HetznerForbiddenError,
    HetznerMaintenanceError,
    HetznerRateLimitError,
    Server,
    ServerMetrics,
    StorageBox,
)
from .const import (
    CONF_CLOUD_SCAN_INTERVAL,
    CONF_SERVER_METRICS,
    CONF_STORAGE_SCAN_INTERVAL,
    DEFAULT_CLOUD_SCAN_INTERVAL,
    DEFAULT_RATE_LIMIT,
    DEFAULT_SERVER_METRICS,
    DEFAULT_STORAGE_SCAN_INTERVAL,
    DOMAIN,
    LOGGER,
    MAX_RATE_LIMIT_BACKOFF,
    METRICS_CONCURRENCY,
    RATE_LIMIT_SHARE,
    SNAPSHOT_CONCURRENCY,
)

type HetznerConfigEntry = ConfigEntry[HetznerRuntimeData]


@dataclass(slots=True)
class HetznerRuntimeData:
    """Runtime data stored on the config entry."""

    client: HetznerClient
    cloud: HetznerCloudCoordinator
    storage: HetznerStorageCoordinator | None


@dataclass(slots=True)
class CloudData:
    """Data of the cloud coordinator."""

    servers: dict[int, Server] = field(default_factory=dict)
    metrics: dict[int, ServerMetrics] = field(default_factory=dict)


@dataclass(slots=True)
class StorageData:
    """Data of the storage coordinator."""

    storage_boxes: dict[int, StorageBox] = field(default_factory=dict)


def _rate_limit_failed(err: HetznerRateLimitError) -> UpdateFailed:
    retry_after = err.retry_after
    if retry_after is not None:
        retry_after = min(max(retry_after, 10.0), MAX_RATE_LIMIT_BACKOFF)
    return UpdateFailed(
        translation_domain=DOMAIN,
        translation_key="rate_limited",
        retry_after=retry_after,
    )


def _error_failed(err: HetznerError) -> UpdateFailed:
    return UpdateFailed(
        translation_domain=DOMAIN,
        translation_key="update_failed",
        translation_placeholders={"error": str(err)},
    )


def storage_issue_id(entry_id: str) -> str:
    """Return the repair issue id for lost Storage Box access."""
    return f"storage_access_lost_{entry_id}"


class HetznerCloudCoordinator(DataUpdateCoordinator[CloudData]):
    """Fetch servers and their latest metrics."""

    config_entry: HetznerConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: HetznerConfigEntry, client: HetznerClient
    ) -> None:
        """Initialize the coordinator."""
        self.configured_interval = timedelta(
            seconds=entry.options.get(CONF_CLOUD_SCAN_INTERVAL, DEFAULT_CLOUD_SCAN_INTERVAL)
        )
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} cloud",
            update_interval=self.configured_interval,
        )
        self.client = client
        self.metrics_enabled: bool = entry.options.get(CONF_SERVER_METRICS, DEFAULT_SERVER_METRICS)
        self._metrics_failing: set[int] = set()
        self._interval_stretched = False

    async def _async_update_data(self) -> CloudData:
        try:
            servers = await self.client.async_get_servers()
        except HetznerRateLimitError as err:
            raise _rate_limit_failed(err) from err
        except (HetznerAuthenticationError, HetznerForbiddenError) as err:
            # Only 401 and 403 "forbidden" mean the token is no good;
            # maintenance and resource limits are ordinary update failures.
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="invalid_auth"
            ) from err
        except HetznerMaintenanceError as err:
            raise UpdateFailed(translation_domain=DOMAIN, translation_key="maintenance") from err
        except HetznerError as err:
            raise _error_failed(err) from err

        data = CloudData(servers={server.id: server for server in servers})
        running = [server for server in servers if server.status == "running"]
        if self.metrics_enabled:
            data.metrics = await self._async_fetch_metrics(running)
        self._adjust_interval(len(servers), len(running) if self.metrics_enabled else 0)
        return data

    def _adjust_interval(self, server_count: int, metric_requests: int) -> None:
        """Stretch the polling interval so polling uses at most a share of the limit.

        The Cloud API allows a fixed number of requests per hour and project
        (reported in ``RateLimit-Limit``); other tools share that budget.
        """
        limit = self.client.rate_limits.get(self.client.cloud_url)
        per_hour = (limit.limit if limit and limit.limit else None) or DEFAULT_RATE_LIMIT
        requests_per_cycle = max(1, math.ceil(server_count / PER_PAGE)) + metric_requests
        budget = per_hour * RATE_LIMIT_SHARE
        minimum = timedelta(seconds=math.ceil(requests_per_cycle * 3600 / budget))
        interval = max(self.configured_interval, minimum)
        stretched = interval > self.configured_interval
        if stretched and not self._interval_stretched:
            LOGGER.warning(
                "Polling %s servers needs %s requests per update; using an update interval"
                " of %s s instead of %s s to stay within half of the API rate limit"
                " (%s requests per hour)",
                server_count,
                requests_per_cycle,
                int(interval.total_seconds()),
                int(self.configured_interval.total_seconds()),
                per_hour,
            )
        self._interval_stretched = stretched
        self.update_interval = interval

    async def _async_fetch_metrics(self, servers: list[Server]) -> dict[int, ServerMetrics]:
        """Fetch metrics of the given (running) servers.

        A failure for one server only leaves that server without metrics, but
        hitting the rate limit fails the update so polling backs off.
        """
        semaphore = asyncio.Semaphore(METRICS_CONCURRENCY)

        async def fetch(server: Server) -> tuple[int, ServerMetrics | None]:
            async with semaphore:
                try:
                    metrics = await self.client.async_get_server_metrics(server.id)
                except HetznerRateLimitError:
                    raise
                except HetznerError as err:
                    if server.id not in self._metrics_failing:
                        self._metrics_failing.add(server.id)
                        LOGGER.warning(
                            "Could not fetch metrics of server %s, will keep trying: %s",
                            server.id,
                            err,
                        )
                    return server.id, None
            if server.id in self._metrics_failing:
                self._metrics_failing.discard(server.id)
                LOGGER.info("Metrics of server %s are available again", server.id)
            return server.id, metrics

        try:
            results = await asyncio.gather(*(fetch(server) for server in servers))
        except HetznerRateLimitError as err:
            raise _rate_limit_failed(err) from err
        return {server_id: metrics for server_id, metrics in results if metrics is not None}


class HetznerStorageCoordinator(DataUpdateCoordinator[StorageData]):
    """Fetch Storage Boxes with their snapshots and subaccounts."""

    config_entry: HetznerConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: HetznerConfigEntry,
        client: HetznerClient,
        initial_boxes: list[StorageBox] | None = None,
    ) -> None:
        """Initialize the coordinator.

        ``initial_boxes`` is the list fetched by the access check during setup;
        the first refresh uses it instead of requesting it again.
        """
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} storage",
            update_interval=timedelta(
                minutes=entry.options.get(CONF_STORAGE_SCAN_INTERVAL, DEFAULT_STORAGE_SCAN_INTERVAL)
            ),
        )
        self.client = client
        self._prefetched = initial_boxes

    async def _async_update_data(self) -> StorageData:
        issue_id = storage_issue_id(self.config_entry.entry_id)
        if self._prefetched is not None:
            boxes, self._prefetched = self._prefetched, None
        else:
            try:
                boxes = await self.client.async_get_storage_boxes()
            except HetznerRateLimitError as err:
                raise _rate_limit_failed(err) from err
            except (HetznerAuthenticationError, HetznerForbiddenError) as err:
                # Access worked during setup. If the whole token were invalid the
                # cloud coordinator starts a reauth; here only Storage Box access
                # is gone, which entering the same token again cannot fix.
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    issue_id,
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key="storage_access_lost",
                    translation_placeholders={"name": self.config_entry.title},
                )
                raise UpdateFailed(
                    translation_domain=DOMAIN, translation_key="storage_access_lost"
                ) from err
            except HetznerError as err:
                raise _error_failed(err) from err
        ir.async_delete_issue(self.hass, DOMAIN, issue_id)

        semaphore = asyncio.Semaphore(SNAPSHOT_CONCURRENCY)

        async def with_details(box: StorageBox) -> StorageBox:
            # Snapshots and subaccounts fail independently of each other.
            async with semaphore:
                try:
                    snapshots = await self.client.async_get_storage_box_snapshots(box.id)
                except HetznerError as err:
                    LOGGER.debug("Could not fetch snapshots of storage box %s: %s", box.id, err)
                else:
                    box = replace(box, snapshots=tuple(snapshots))
                try:
                    subaccounts = await self.client.async_list_subaccounts(box.id)
                except HetznerError as err:
                    LOGGER.debug("Could not fetch subaccounts of storage box %s: %s", box.id, err)
                else:
                    box = replace(box, subaccounts=tuple(subaccounts))
            return box

        boxes = await asyncio.gather(*(with_details(box) for box in boxes))
        return StorageData(storage_boxes={box.id: box for box in boxes})
