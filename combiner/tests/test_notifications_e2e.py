"""In-memory delivery test for resource-notification forwarding (pass 1).

Complements ``test_notifications.py`` (handler + factory unit tests) by driving
the REAL chain end to end, in-process:

    real upstream emits notifications/resources/updated
      → FastMCPProxy(client_factory=…) handing out a plain Client built with
        our _ResourceNotifyHandler as its message_handler — the shape
        upstream_clients.build gives every upstream client (handler at
        construction, bound to the chat's connection on a per-chat client)
      → the upstream session's message_handler
      → forward-namespaced push to a downstream session

Two things only a live chain proves:

* **wiring** — the wrapped factory really is the one the proxy (and its
  ProxyProvider) hand out per request; a FastMCP change here yields empty
  delivery, not a silently-passing fake.
* **request-scoped delivery** — this is exactly the concern-#1 boundary: the
  emit happens *inside* a tool call, so the per-request upstream session is open
  when it lands. If a proxy path stopped opening a session that hears the
  notification, ``captured`` stays empty and this test localises it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from typing import Any

import mcp.types
import pytest
from fakes import RecordingOutbound, recording_connection
from fastmcp import Client, Context, FastMCP
from fastmcp.client.messages import MessageHandler
from fastmcp.server.providers.proxy import FastMCPProxy
from fastmcp.server.transforms.namespace import Namespace
from pydantic import AnyUrl

from mcp_combiner.notifications import _ResourceNotifyHandler
from mcp_combiner.runtime import CLIENT_CONNECT_MODE, RUNTIME, downstream_connection


def _forwarding_proxy(upstream: FastMCP, *, per_chat: bool) -> FastMCPProxy:
    """A proxy whose client factory builds, per request, a plain Client with the
    notify handler passed at construction — bound to the requesting chat's
    connection when *per_chat*, else broadcasting."""
    from fastmcp.server.dependencies import get_context

    def factory() -> Client[Any]:
        target = downstream_connection(get_context().session) if per_chat else None
        return Client(
            upstream,
            mode=CLIENT_CONNECT_MODE,
            message_handler=_ResourceNotifyHandler("svg-mcp", target=target),
        )

    return FastMCPProxy(client_factory=factory, name="svg-mcp")


WIDGET_URI = "ui://svg-mcp/preview"
# What the mount's Namespace applies to resources — the handler must push the
# SAME transform so the pushed URI matches resources/list and the tool _meta.
NAMESPACED = str(AnyUrl(Namespace("svg-mcp")._transform_uri(WIDGET_URI)))


def _make_upstream() -> FastMCP:
    """A real upstream that emits resources/updated from a tool (like svg-mcp's
    _emit_change fires after a mutating edit)."""
    up: FastMCP = FastMCP("svg-mcp-upstream")

    @up.resource(WIDGET_URI)
    def widget() -> str:
        return "<html>snapshot</html>"

    @up.tool
    async def edit(ctx: Context) -> str:
        await ctx.session.send_resource_updated(AnyUrl(WIDGET_URI))
        return "edited"

    @up.tool
    async def add_widget(ctx: Context) -> str:
        await ctx.session.send_resource_list_changed()
        return "added"

    return up


class _CaptureHandler(MessageHandler):
    """A downstream client's message handler — records the resource notifications
    the proxy forwards to *this* client (the faithful way to observe per-chat
    routing, since the target is the real ServerSession facing this client)."""

    def __init__(self) -> None:
        super().__init__()
        self.updated: list[str] = []
        self.list_changed = 0

    async def on_resource_updated(self, message: mcp.types.ResourceUpdatedNotification) -> None:
        self.updated.append(str(message.params.uri))

    async def on_resource_list_changed(
        self, message: mcp.types.ResourceListChangedNotification
    ) -> None:
        self.list_changed += 1


@pytest.fixture
def capture() -> Iterator[RecordingOutbound]:
    """A bystander downstream connection registered for broadcasts; yields what
    was sent to it. RUNTIME.sessions.active is a WeakSet — the fixture holds the
    strong ref so the broadcast target isn't GC'd out from under the test."""
    connection, outbound = recording_connection()
    RUNTIME.sessions.active.add(connection)
    try:
        yield outbound
    finally:
        RUNTIME.sessions.active.discard(connection)


def _updated_uris(outbound: RecordingOutbound) -> list[str]:
    return [str(p["uri"]) for p in outbound.sent("notifications/resources/updated")]


async def _settle(pred: Callable[[], bool]) -> None:
    """The notification is emitted before the tool result on the wire, so it is
    usually dispatched by the time call_tool returns; poll briefly to absorb a
    read-loop scheduling race."""
    for _ in range(50):
        if pred():
            return
        await asyncio.sleep(0.02)


async def test_resource_updated_delivered_namespaced(capture: RecordingOutbound) -> None:
    """Full chain: an upstream edit's resources/updated reaches the downstream
    session, forward-namespaced."""
    proxy = _forwarding_proxy(_make_upstream(), per_chat=False)

    async with Client(proxy, mode=CLIENT_CONNECT_MODE) as client:
        await client.call_tool("edit")
        await _settle(lambda: bool(_updated_uris(capture)))

    assert _updated_uris(capture) == [NAMESPACED], capture.notifications


async def test_per_chat_routes_to_requesting_session_only(capture: RecordingOutbound) -> None:
    """per_chat=True: the update goes to the requesting chat's own session
    (observed by that client's message handler), and NOT to a bystander session
    in RUNTIME.sessions — proving it's targeted, not broadcast."""
    proxy = _forwarding_proxy(_make_upstream(), per_chat=True)

    handler = _CaptureHandler()
    async with Client(proxy, message_handler=handler, mode=CLIENT_CONNECT_MODE) as client:
        await client.call_tool("edit")
        await _settle(lambda: bool(handler.updated))

    assert handler.updated == [NAMESPACED], handler.updated  # this chat got it
    assert _updated_uris(capture) == []  # the bystander (broadcast target) did NOT


async def test_list_changed_forwarded_through_proxy() -> None:
    """resources/list_changed forwards through a real proxy to the requesting
    chat's client (no URI to namespace — just the signal)."""
    proxy = _forwarding_proxy(_make_upstream(), per_chat=True)

    handler = _CaptureHandler()
    async with Client(proxy, message_handler=handler, mode=CLIENT_CONNECT_MODE) as client:
        await client.call_tool("add_widget")
        await _settle(lambda: handler.list_changed > 0)

    assert handler.list_changed == 1
