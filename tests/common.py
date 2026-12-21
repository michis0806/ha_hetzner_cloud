"""Helpers: JSON fixtures and a stateful fake of both Hetzner APIs."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from custom_components.hetzner_cloud.const import DOMAIN

from .const import CLOUD, HETZNER

FIXTURES = Path(__file__).parent / "fixtures"


def load_fixture(name: str) -> Any:
    """Return a deep copy of a JSON fixture (``fixtures/<name>.json``)."""
    return json.loads((FIXTURES / f"{name}.json").read_text())


def make_server(server_id: int, name: str, **changes: Any) -> dict[str, Any]:
    """Return a server item based on the first fixture server."""
    server = load_fixture("servers")["servers"][0]
    server.update(id=server_id, name=name, **changes)
    return server


def make_box(box_id: int, name: str, **changes: Any) -> dict[str, Any]:
    """Return a Storage Box item based on the fixture box."""
    box = load_fixture("storage_boxes")["storage_boxes"][0]
    box.update(id=box_id, name=name, **changes)
    return box


def action_body(name: str = "action_success", **changes: Any) -> dict[str, Any]:
    """Return an action response based on a fixture."""
    body = load_fixture(name)
    body["action"].update(changes)
    return body


@dataclass(slots=True)
class Reply:
    """What the fake API answers."""

    status: int = 200
    body: Any = None
    headers: dict[str, str] | None = None
    text: str | None = None
    exc: Exception | None = None


@dataclass(slots=True)
class Request:
    """A request seen by the fake API."""

    method: str
    url: str
    path: str
    query: dict[str, str]
    body: Any


@dataclass(slots=True)
class Route:
    """A route: method, path pattern and what to answer."""

    method: str
    pattern: re.Pattern[str]
    reply: Reply | list[Reply] | Callable[[Request], Reply]
    used: int = field(default=0)


def page_of(key: str, items: list[Any], request: Request) -> Reply:
    """Answer with the requested page of ``items`` like the real list endpoints."""
    per_page = int(request.query.get("per_page", 25))
    page = int(request.query.get("page", 1))
    chunk = items[(page - 1) * per_page : page * per_page]
    last = max(1, -(-len(items) // per_page))
    return Reply(
        body={
            key: chunk,
            "meta": {
                "pagination": {
                    "page": page,
                    "per_page": per_page,
                    "previous_page": page - 1 if page > 1 else None,
                    "next_page": page + 1 if page < last else None,
                    "last_page": last,
                    "total_entries": len(items),
                }
            },
        }
    )


class FakeHetzner:
    """A stateful stand-in for ``api.hetzner.cloud`` and ``api.hetzner.com``.

    Routes registered later win. Replies can be a single :class:`Reply`, a list
    (answered in order, the last one repeats) or a callable.
    """

    def __init__(self, aioclient_mock: AiohttpClientMocker) -> None:
        """Register catch-all handlers and the default (healthy) routes."""
        self.requests: list[Request] = []
        self.routes: list[Route] = []
        self.servers: list[dict[str, Any]] = load_fixture("servers")["servers"]
        self.boxes: list[dict[str, Any]] = load_fixture("storage_boxes")["storage_boxes"]
        self.metrics: dict[str, Any] = load_fixture("metrics")
        self.snapshots: dict[str, Any] = load_fixture("storage_box_snapshots")
        self.subaccounts: dict[str, Any] = {"subaccounts": []}
        for base in (CLOUD, HETZNER):
            pattern = re.compile(f"^{re.escape(base)}/")
            for method in ("get", "post", "delete", "put"):
                aioclient_mock.request(method, pattern, side_effect=self._handle)
        self.add("GET", r"/servers", lambda req: page_of("servers", self.servers, req))
        self.add("GET", r"/servers/\d+/metrics", lambda _: Reply(body=self.metrics))
        self.add("GET", r"/storage_boxes", lambda req: page_of("storage_boxes", self.boxes, req))
        self.add("GET", r"/storage_boxes/\d+/snapshots", lambda _: Reply(body=self.snapshots))
        self.add("GET", r"/storage_boxes/\d+/subaccounts", lambda _: Reply(body=self.subaccounts))

    def add(
        self,
        method: str,
        path: str,
        reply: Reply | list[Reply] | Callable[[Request], Reply] | int,
        *,
        body: Any = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        """Answer ``method`` requests whose path (without query) matches ``path``.

        ``reply`` can also be a status code, optionally with ``body``/``headers``.
        """
        if isinstance(reply, int):
            reply = Reply(status=reply, body=body, headers=headers)
        self.routes.insert(0, Route(method.upper(), re.compile(f"^{path}$"), reply))

    def fail(
        self, method: str, path: str, status: int, fixture: str | None = None, **kw: Any
    ) -> None:
        """Answer with an error status and (optionally) an error fixture body."""
        self.add(method, path, status, body=load_fixture(fixture) if fixture else None, **kw)

    def calls(self, method: str | None = None, path: str | None = None) -> list[Request]:
        """Return the requests seen, optionally filtered by method and path regex."""
        return [
            req
            for req in self.requests
            if (method is None or req.method == method.upper())
            and (path is None or re.fullmatch(path, req.path))
        ]

    def count(self, method: str, path: str) -> int:
        """Return how many requests matched."""
        return len(self.calls(method, path))

    async def _handle(self, method: str, url: Any, data: Any) -> AiohttpClientMockResponse:
        full = str(url)
        path = "/" + unquote(url.path).removeprefix("/v1/")
        request = Request(method.upper(), full, path, dict(url.query), data)
        self.requests.append(request)
        for route in self.routes:
            if route.method == request.method and route.pattern.match(path):
                reply = route.reply
                if isinstance(reply, list):
                    reply = reply[min(route.used, len(reply) - 1)]
                elif callable(reply):
                    reply = reply(request)
                route.used += 1
                return self._response(method, url, reply)
        raise AssertionError(f"No fake route for {method} {path}")

    @staticmethod
    def _response(method: str, url: Any, reply: Reply) -> AiohttpClientMockResponse:
        return AiohttpClientMockResponse(
            method,
            url,
            status=reply.status,
            json=reply.body,
            text=reply.text,
            headers=reply.headers,
            exc=reply.exc,
        )


def sequence(statuses: list[int], text: str = "<d/>") -> Callable[..., Any]:
    """Return an ``aioclient_mock`` side effect answering statuses in order."""
    remaining = list(statuses)

    async def side_effect(method: str, url: Any, data: Any) -> AiohttpClientMockResponse:
        status = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        return AiohttpClientMockResponse(method, url, status=status, text=text)

    return side_effect


async def advance(hass: HomeAssistant, seconds: float) -> None:
    """Move time forward, fire the due timers and wait for the resulting work."""
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done(wait_background_tasks=True)


def entity_id(hass: HomeAssistant, platform: str, unique_id: str) -> str | None:
    """Return the entity id registered for a unique id of this integration."""
    return er.async_get(hass).async_get_entity_id(platform, DOMAIN, unique_id)


def reauth_started(hass: HomeAssistant) -> bool:
    """Return True if a reauth flow is in progress."""
    return any(
        flow["context"]["source"] == "reauth" for flow in hass.config_entries.flow.async_progress()
    )
