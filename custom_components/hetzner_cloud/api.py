"""Minimal async client for the Hetzner Cloud API and the Hetzner (Storage Box) API.

The official ``hcloud`` library is synchronous and loads attributes lazily, so
this integration talks to the REST APIs directly using Home Assistant's shared
aiohttp session.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)

CLOUD_API_URL = "https://api.hetzner.cloud/v1"
HETZNER_API_URL = "https://api.hetzner.com/v1"

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)
PER_PAGE = 50
MAX_PAGES = 100

ACTION_POLL_INTERVAL = 2.0
ACTION_POLL_TIMEOUT = 60.0

METRICS_WINDOW = timedelta(minutes=5)
METRICS_STEP = 60


class HetznerError(Exception):
    """Base error for the Hetzner API client."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        """Initialize the error."""
        super().__init__(message)
        self.status = status
        self.code = code
        self.details = details or {}


class HetznerConnectionError(HetznerError):
    """The API could not be reached or answered with a server error."""


class HetznerAuthenticationError(HetznerError):
    """The token is invalid or was revoked (HTTP 401)."""


class HetznerForbiddenError(HetznerError):
    """The token is valid but lacks permission for the request (HTTP 403)."""


class HetznerNotFoundError(HetznerError):
    """The requested resource does not exist (HTTP 404)."""


class HetznerMaintenanceError(HetznerError):
    """The API is in maintenance (HTTP 403 with code ``maintenance``)."""


class HetznerResourceLimitError(HetznerError):
    """A project limit was reached (HTTP 403 with code ``resource_limit_exceeded``)."""


class HetznerProtocolError(HetznerConnectionError):
    """A successful response did not have the expected shape.

    Treated like a connection problem (e.g. a captive portal answering 200),
    never as "the resource list is empty".
    """


class HetznerRateLimitError(HetznerError):
    """The project's request budget is exhausted (HTTP 429)."""

    def __init__(self, message: str, *, retry_after: float | None) -> None:
        """Initialize the error."""
        super().__init__(message, status=429, code="rate_limit_exceeded")
        self.retry_after = retry_after


class HetznerActionError(HetznerError):
    """An asynchronous action finished with status ``error``."""


def _parse_datetime(value: Any) -> datetime | None:
    """Parse an ISO 8601 timestamp as returned by the APIs."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return int(value)


def _dict(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


@dataclass(frozen=True, slots=True)
class RateLimit:
    """Rate limit state reported by the last response."""

    limit: int | None
    remaining: int | None
    reset: datetime | None


@dataclass(frozen=True, slots=True)
class Action:
    """An asynchronous action (shared shape of both APIs)."""

    id: int
    command: str
    status: str
    progress: int
    error_code: str | None
    error_message: str | None

    @classmethod
    def from_api(cls, data: Mapping[str, Any]) -> Action:
        """Create from an ``action`` object."""
        error = _dict(data.get("error"))
        if not isinstance(data.get("id"), int):
            raise HetznerProtocolError("Response did not contain an action")
        return cls(
            id=int(data["id"]),
            command=str(data.get("command", "")),
            status=str(data.get("status", "running")),
            progress=_int_or_none(data.get("progress")) or 0,
            error_code=error.get("code"),
            error_message=error.get("message"),
        )


@dataclass(frozen=True, slots=True)
class Server:
    """A Hetzner Cloud server."""

    id: int
    name: str
    status: str
    server_type: str
    cores: int | None
    memory: float | None
    disk: int | None
    cpu_type: str | None
    architecture: str | None
    location: str | None
    city: str | None
    country: str | None
    ipv4: str | None
    ipv6: str | None
    image: str | None
    ingoing_traffic: int | None
    outgoing_traffic: int | None
    included_traffic: int | None
    backup_window: str | None
    rescue_enabled: bool
    locked: bool
    delete_protection: bool
    rebuild_protection: bool
    created: datetime | None

    @classmethod
    def from_api(cls, data: Mapping[str, Any]) -> Server:
        """Create from an item of ``GET /servers``."""
        server_type = _dict(data.get("server_type"))
        location = _dict(data.get("location"))
        public_net = _dict(data.get("public_net"))
        image = _dict(data.get("image"))
        protection = _dict(data.get("protection"))
        return cls(
            id=int(data["id"]),
            name=str(data.get("name", data["id"])),
            status=str(data.get("status", "unknown")),
            server_type=str(server_type.get("name", "unknown")),
            cores=_int_or_none(server_type.get("cores")),
            memory=server_type.get("memory"),
            disk=_int_or_none(server_type.get("disk")),
            cpu_type=server_type.get("cpu_type"),
            architecture=server_type.get("architecture"),
            location=location.get("name"),
            city=location.get("city"),
            country=location.get("country"),
            ipv4=_dict(public_net.get("ipv4")).get("ip"),
            ipv6=_dict(public_net.get("ipv6")).get("ip"),
            image=image.get("description") or image.get("name"),
            ingoing_traffic=_int_or_none(data.get("ingoing_traffic")),
            outgoing_traffic=_int_or_none(data.get("outgoing_traffic")),
            included_traffic=_int_or_none(data.get("included_traffic")),
            backup_window=data.get("backup_window"),
            rescue_enabled=bool(data.get("rescue_enabled")),
            locked=bool(data.get("locked")),
            delete_protection=bool(protection.get("delete")),
            rebuild_protection=bool(protection.get("rebuild")),
            created=_parse_datetime(data.get("created")),
        )


# Map of time series name -> ServerMetrics field
METRIC_SERIES: dict[str, str] = {
    "cpu": "cpu",
    "disk.0.iops.read": "disk_read_iops",
    "disk.0.iops.write": "disk_write_iops",
    "disk.0.bandwidth.read": "disk_read_bandwidth",
    "disk.0.bandwidth.write": "disk_write_bandwidth",
    "network.0.pps.in": "network_in_pps",
    "network.0.pps.out": "network_out_pps",
    "network.0.bandwidth.in": "network_in_bandwidth",
    "network.0.bandwidth.out": "network_out_bandwidth",
}


@dataclass(frozen=True, slots=True)
class ServerMetrics:
    """Latest sample of each metrics time series of a server.

    ``cpu`` is reported per vCPU by the API (100 means one full core).
    Bandwidth values are bytes per second.
    """

    timestamp: datetime | None = None
    cpu: float | None = None
    disk_read_iops: float | None = None
    disk_write_iops: float | None = None
    disk_read_bandwidth: float | None = None
    disk_write_bandwidth: float | None = None
    network_in_pps: float | None = None
    network_out_pps: float | None = None
    network_in_bandwidth: float | None = None
    network_out_bandwidth: float | None = None

    @classmethod
    def from_api(cls, data: Mapping[str, Any]) -> ServerMetrics:
        """Create from the ``metrics`` object, keeping the newest sample per series."""
        series = _dict(_dict(data).get("time_series"))
        values: dict[str, float] = {}
        newest: float | None = None
        for name, attr in METRIC_SERIES.items():
            sample = _latest_sample(_dict(series.get(name)).get("values"))
            if sample is None:
                continue
            ts, value = sample
            values[attr] = value
            newest = ts if newest is None else max(newest, ts)
        timestamp = datetime.fromtimestamp(newest, UTC) if newest is not None else None
        return cls(timestamp=timestamp, **values)


def _latest_sample(values: Any) -> tuple[float, float] | None:
    """Return the newest (timestamp, value) pair with a finite numeric value."""
    if not isinstance(values, list):
        return None
    best: tuple[float, float] | None = None
    for item in values:
        if not isinstance(item, list | tuple) or len(item) != 2:
            continue
        try:
            ts = float(item[0])
            value = float(item[1])
        except TypeError, ValueError:
            continue
        if not math.isfinite(value):
            continue
        if best is None or ts >= best[0]:
            best = (ts, value)
    return best


@dataclass(frozen=True, slots=True)
class StorageBoxSnapshot:
    """A snapshot of a Storage Box."""

    id: int
    name: str | None
    is_automatic: bool
    size: int | None
    created: datetime | None

    @classmethod
    def from_api(cls, data: Mapping[str, Any]) -> StorageBoxSnapshot:
        """Create from an item of ``GET /storage_boxes/{id}/snapshots``."""
        return cls(
            id=int(data["id"]),
            name=data.get("name"),
            is_automatic=bool(data.get("is_automatic")),
            size=_int_or_none(_dict(data.get("stats")).get("size")),
            created=_parse_datetime(data.get("created")),
        )


@dataclass(frozen=True, slots=True)
class StorageBox:
    """A Hetzner Storage Box."""

    id: int
    name: str
    username: str | None
    status: str
    box_type: str
    capacity: int | None
    snapshot_limit: int | None
    location: str | None
    city: str | None
    country: str | None
    server: str | None
    system: str | None
    size: int | None
    size_data: int | None
    size_snapshots: int | None
    reachable_externally: bool
    samba_enabled: bool
    ssh_enabled: bool
    webdav_enabled: bool
    zfs_enabled: bool
    snapshot_plan_enabled: bool
    delete_protection: bool
    created: datetime | None
    snapshots: tuple[StorageBoxSnapshot, ...] | None = field(default=None)
    subaccounts: tuple[Subaccount, ...] | None = field(default=None)

    @classmethod
    def from_api(cls, data: Mapping[str, Any]) -> StorageBox:
        """Create from an item of ``GET /storage_boxes``."""
        box_type = _dict(data.get("storage_box_type"))
        location = _dict(data.get("location"))
        stats = _dict(data.get("stats"))
        access = _dict(data.get("access_settings"))
        return cls(
            id=int(data["id"]),
            name=str(data.get("name") or data["id"]),
            username=data.get("username"),
            status=str(data.get("status", "unknown")),
            box_type=str(box_type.get("name", "unknown")),
            capacity=_int_or_none(box_type.get("size")),
            snapshot_limit=_int_or_none(box_type.get("snapshot_limit")),
            location=location.get("name"),
            city=location.get("city"),
            country=location.get("country"),
            server=data.get("server"),
            system=data.get("system"),
            size=_int_or_none(stats.get("size")),
            size_data=_int_or_none(stats.get("size_data")),
            size_snapshots=_int_or_none(stats.get("size_snapshots")),
            reachable_externally=bool(access.get("reachable_externally")),
            samba_enabled=bool(access.get("samba_enabled")),
            ssh_enabled=bool(access.get("ssh_enabled")),
            webdav_enabled=bool(access.get("webdav_enabled")),
            zfs_enabled=bool(access.get("zfs_enabled")),
            snapshot_plan_enabled=data.get("snapshot_plan") is not None,
            delete_protection=bool(_dict(data.get("protection")).get("delete")),
            created=_parse_datetime(data.get("created")),
        )


@dataclass(frozen=True, slots=True)
class Subaccount:
    """A Storage Box subaccount."""

    id: int
    storage_box: int
    name: str | None
    username: str
    server: str
    home_directory: str
    labels: Mapping[str, str]
    samba_enabled: bool
    webdav_enabled: bool
    reachable_externally: bool
    readonly: bool
    description: str = ""
    ssh_enabled: bool = False
    created: datetime | None = None

    @classmethod
    def from_api(cls, data: Mapping[str, Any]) -> Subaccount:
        """Create from a ``subaccount`` object."""
        subaccount_id = data.get("id")
        if not isinstance(subaccount_id, int) or isinstance(subaccount_id, bool):
            raise HetznerProtocolError("Response did not contain a subaccount")
        access = _dict(data.get("access_settings"))
        labels = _dict(data.get("labels"))
        return cls(
            id=subaccount_id,
            storage_box=int(data.get("storage_box", 0)),
            name=data.get("name"),
            username=str(data.get("username", "")),
            server=str(data.get("server", "")),
            home_directory=str(data.get("home_directory", "")),
            labels={str(k): str(v) for k, v in labels.items()},
            samba_enabled=bool(access.get("samba_enabled")),
            webdav_enabled=bool(access.get("webdav_enabled")),
            reachable_externally=bool(access.get("reachable_externally")),
            readonly=bool(access.get("readonly")),
            description=str(data.get("description") or ""),
            ssh_enabled=bool(access.get("ssh_enabled")),
            created=_parse_datetime(data.get("created")),
        )


def _retry_after(headers: Mapping[str, str]) -> float | None:
    """Seconds until the rate limit resets, from the ``RateLimit-Reset`` header."""
    reset = headers.get("RateLimit-Reset")
    if reset is None:
        return None
    try:
        return max(float(reset) - time.time(), 0.0)
    except ValueError:
        return None


class HetznerClient:
    """Client for both Hetzner APIs using a single API token."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        token: str,
        *,
        cloud_url: str = CLOUD_API_URL,
        hetzner_url: str = HETZNER_API_URL,
    ) -> None:
        """Initialize the client."""
        self._session = session
        self._token = token
        self._cloud_url = cloud_url
        self._hetzner_url = hetzner_url
        self.rate_limits: dict[str, RateLimit] = {}

    @property
    def cloud_url(self) -> str:
        """Return the Cloud API base URL (key of ``rate_limits``)."""
        return self._cloud_url

    async def _request(
        self,
        method: str,
        base_url: str,
        path: str,
        *,
        params: Mapping[str, str | int] | None = None,
        json: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Perform a request and return the decoded JSON body."""
        url = f"{base_url}{path}"
        headers = {"Authorization": f"Bearer {self._token}"}
        try:
            async with self._session.request(
                method,
                url,
                params=params,
                json=json,
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            ) as resp:
                self._record_rate_limit(base_url, resp.headers)
                if resp.status == 204:
                    return {}
                try:
                    body = await resp.json(content_type=None)
                except ValueError:
                    body = None
                if resp.status >= 400:
                    raise self._error_from_response(
                        resp.status, resp.headers, body if isinstance(body, dict) else {}
                    )
                if not isinstance(body, dict):
                    raise HetznerProtocolError(f"Unexpected response body for {path}")
                return body
        except TimeoutError as err:
            raise HetznerConnectionError(f"Timeout while requesting {path}") from err
        except aiohttp.ClientError as err:
            raise HetznerConnectionError(f"Error requesting {path}: {err}") from err

    def _record_rate_limit(self, base_url: str, headers: Mapping[str, str]) -> None:
        if "RateLimit-Limit" not in headers:
            # Keep the last known state rather than forgetting it
            return
        try:
            limit = headers.get("RateLimit-Limit")
            remaining = headers.get("RateLimit-Remaining")
            reset = headers.get("RateLimit-Reset")
            self.rate_limits[base_url] = RateLimit(
                limit=int(limit) if limit is not None else None,
                remaining=int(remaining) if remaining is not None else None,
                reset=datetime.fromtimestamp(int(reset), UTC) if reset is not None else None,
            )
        except ValueError, OverflowError, OSError:
            pass

    @staticmethod
    def _error_from_response(
        status: int, headers: Mapping[str, str], body: Mapping[str, Any]
    ) -> HetznerError:
        error = _dict(body.get("error"))
        code = error.get("code")
        message = str(error.get("message") or f"HTTP {status}")
        if status == 401:
            return HetznerAuthenticationError(message, status=status, code=code)
        if status == 403:
            # The Cloud API uses 403 for three different things
            if code == "maintenance":
                return HetznerMaintenanceError(message, status=status, code=code)
            if code == "resource_limit_exceeded":
                return HetznerResourceLimitError(message, status=status, code=code)
            return HetznerForbiddenError(message, status=status, code=code)
        if status == 404:
            return HetznerNotFoundError(message, status=status, code=code)
        if status == 429:
            return HetznerRateLimitError(message, retry_after=_retry_after(headers))
        if status >= 500:
            return HetznerConnectionError(message, status=status, code=code)
        return HetznerError(message, status=status, code=code, details=_dict(error.get("details")))

    async def _get_paginated(
        self,
        base_url: str,
        path: str,
        key: str,
        params: Mapping[str, str | int] | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch all pages of a list endpoint.

        Follows ``meta.pagination.next_page`` and stops when it is missing or
        null, when it does not advance, or after ``MAX_PAGES`` pages.
        """
        items: list[dict[str, Any]] = []
        page = 1
        for _ in range(MAX_PAGES):
            body = await self._request(
                "GET",
                base_url,
                path,
                params={**(params or {}), "page": page, "per_page": PER_PAGE},
            )
            page_items = body.get(key)
            if not isinstance(page_items, list):
                raise HetznerProtocolError(f"Response for {path} has no {key} list")
            items.extend(item for item in page_items if isinstance(item, dict))
            next_page = _int_or_none(
                _dict(_dict(body.get("meta")).get("pagination")).get("next_page")
            )
            if next_page is None or next_page <= page:
                break
            page = next_page
        else:
            _LOGGER.warning("Stopped following pagination of %s after %s pages", path, MAX_PAGES)
        return items

    # Cloud API

    async def async_get_servers(self) -> list[Server]:
        """Return all servers of the project."""
        items = await self._get_paginated(self._cloud_url, "/servers", "servers")
        return [Server.from_api(item) for item in items]

    async def async_get_server_metrics(
        self, server_id: int, *, now: datetime | None = None
    ) -> ServerMetrics:
        """Return the latest cpu, disk and network sample of a server."""
        end = (now or datetime.now(UTC)).replace(microsecond=0)
        start = end - METRICS_WINDOW
        body = await self._request(
            "GET",
            self._cloud_url,
            f"/servers/{server_id}/metrics",
            params={
                "type": "cpu,disk,network",
                "start": start.isoformat(),
                "end": end.isoformat(),
                "step": METRICS_STEP,
            },
        )
        return ServerMetrics.from_api(_dict(body.get("metrics")))

    async def async_server_action(
        self, server_id: int, action: str, payload: Mapping[str, Any] | None = None
    ) -> Action:
        """Start an action such as ``poweron`` or ``reboot`` on a server."""
        body = await self._request(
            "POST",
            self._cloud_url,
            f"/servers/{server_id}/actions/{action}",
            json=payload,
        )
        return Action.from_api(_dict(body.get("action")))

    async def async_get_server_action(self, server_id: int, action_id: int) -> Action:
        """Return the current state of a server action."""
        body = await self._request(
            "GET", self._cloud_url, f"/servers/{server_id}/actions/{action_id}"
        )
        return Action.from_api(_dict(body.get("action")))

    # Hetzner API (Storage Boxes)

    async def async_get_storage_boxes(self) -> list[StorageBox]:
        """Return all Storage Boxes of the project (without snapshots)."""
        items = await self._get_paginated(self._hetzner_url, "/storage_boxes", "storage_boxes")
        return [StorageBox.from_api(item) for item in items]

    async def async_get_storage_box_snapshots(self, box_id: int) -> list[StorageBoxSnapshot]:
        """Return all snapshots of a Storage Box (the endpoint is not paginated)."""
        body = await self._request("GET", self._hetzner_url, f"/storage_boxes/{box_id}/snapshots")
        items = body.get("snapshots")
        if not isinstance(items, list):
            raise HetznerProtocolError("Response has no snapshots list")
        return [StorageBoxSnapshot.from_api(item) for item in items if isinstance(item, dict)]

    async def async_create_storage_box_snapshot(
        self, box_id: int, description: str | None = None
    ) -> Action:
        """Create a manual snapshot of a Storage Box."""
        payload: dict[str, Any] = {}
        if description:
            payload["description"] = description
        body = await self._request(
            "POST", self._hetzner_url, f"/storage_boxes/{box_id}/snapshots", json=payload
        )
        return Action.from_api(_dict(body.get("action")))

    async def async_get_storage_box_action(self, box_id: int, action_id: int) -> Action:
        """Return the current state of a Storage Box action."""
        body = await self._request(
            "GET", self._hetzner_url, f"/storage_boxes/{box_id}/actions/{action_id}"
        )
        return Action.from_api(_dict(body.get("action")))

    async def async_list_subaccounts(
        self, box_id: int, *, label_selector: str | None = None
    ) -> list[Subaccount]:
        """Return the subaccounts of a Storage Box (the endpoint is not paginated)."""
        params = {"label_selector": label_selector} if label_selector else None
        body = await self._request(
            "GET", self._hetzner_url, f"/storage_boxes/{box_id}/subaccounts", params=params
        )
        items = body.get("subaccounts")
        if not isinstance(items, list):
            raise HetznerProtocolError("Response has no subaccounts list")
        return [Subaccount.from_api(item) for item in items if isinstance(item, dict)]

    async def async_get_subaccount(self, box_id: int, subaccount_id: int) -> Subaccount:
        """Return a single subaccount."""
        body = await self._request(
            "GET",
            self._hetzner_url,
            f"/storage_boxes/{box_id}/subaccounts/{subaccount_id}",
        )
        return Subaccount.from_api(_dict(body.get("subaccount")))

    async def async_create_subaccount(
        self,
        box_id: int,
        *,
        home_directory: str,
        password: str,
        name: str,
        labels: Mapping[str, str],
        access_settings: Mapping[str, bool],
    ) -> tuple[int, Action]:
        """Create a subaccount and return its id and the creation action."""
        body = await self._request(
            "POST",
            self._hetzner_url,
            f"/storage_boxes/{box_id}/subaccounts",
            json={
                "home_directory": home_directory,
                "password": password,
                "name": name,
                "labels": dict(labels),
                "access_settings": dict(access_settings),
            },
        )
        subaccount_id = _dict(body.get("subaccount")).get("id")
        if not isinstance(subaccount_id, int):
            raise HetznerProtocolError("Response did not contain the new subaccount")
        return subaccount_id, Action.from_api(_dict(body.get("action")))

    async def async_reset_subaccount_password(
        self, box_id: int, subaccount_id: int, password: str
    ) -> Action:
        """Set a new password for a subaccount."""
        body = await self._request(
            "POST",
            self._hetzner_url,
            f"/storage_boxes/{box_id}/subaccounts/{subaccount_id}/actions/reset_subaccount_password",
            json={"password": password},
        )
        return Action.from_api(_dict(body.get("action")))

    async def async_update_subaccount_access_settings(
        self, box_id: int, subaccount_id: int, access_settings: Mapping[str, bool]
    ) -> Action:
        """Change the access settings of a subaccount."""
        body = await self._request(
            "POST",
            self._hetzner_url,
            f"/storage_boxes/{box_id}/subaccounts/{subaccount_id}/actions/update_access_settings",
            json=dict(access_settings),
        )
        return Action.from_api(_dict(body.get("action")))

    async def async_delete_subaccount(self, box_id: int, subaccount_id: int) -> Action:
        """Delete a subaccount."""
        body = await self._request(
            "DELETE",
            self._hetzner_url,
            f"/storage_boxes/{box_id}/subaccounts/{subaccount_id}",
        )
        return Action.from_api(_dict(body.get("action")))

    # Shared

    async def async_wait_for_action(
        self,
        action: Action,
        poll: Callable[[int], Awaitable[Action]],
        *,
        max_wait: float = ACTION_POLL_TIMEOUT,
        interval: float = ACTION_POLL_INTERVAL,
    ) -> Action:
        """Poll an action until it is no longer running or the timeout passes.

        ``poll`` is an async callable taking the action id and returning the
        refreshed :class:`Action`. Raises :class:`HetznerActionError` when the
        action fails. Returns the last known state, which is still ``running``
        if ``max_wait`` passed first.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max_wait
        while action.status == "running" and loop.time() < deadline:
            await asyncio.sleep(interval)
            action = await poll(action.id)
        if action.status == "error":
            raise HetznerActionError(
                action.error_message or f"Action {action.command} failed",
                code=action.error_code,
            )
        return action
