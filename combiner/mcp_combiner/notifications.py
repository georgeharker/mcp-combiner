"""Forward-namespace upstream resource notifications to downstream clients.

FastMCP's proxy/mount forwards **neither** ``notifications/resources/updated`` nor
``notifications/resources/list_changed`` from an upstream server to the connected
client, and its ``Namespace`` transform would leave the URIs un-namespaced anyway.
So through a namespaced mount an MCP-Apps widget resolves (after the ``_meta`` fix)
but never repaints on edit.

This forwards those notifications, forward-namespacing the URI with the *same*
transform the mount applies to resources (``toolcache.namespace_uri``, pinned
equal to FastMCP's ``Namespace``) — so the pushed URI matches what the host
subscribed to and what ``resources/list`` / the tool ``_meta.ui.resourceUri``
advertise.

Composing with FastMCP's handler
--------------------------------
A ``Client``'s ``message_handler`` is a plain ``MessageHandler`` slot (fastmcp 4
moved task-status routing into a client *extension*, so nothing else lives in
the handler); we install a ``MessageHandler`` subclass with the resource hooks.

Where it is installed
---------------------
Every upstream client is built by ``upstream_clients.build`` with this handler
passed to the constructor (bound to the chat's connection on a per-chat
client), so nothing re-attaches it later and fastmcp has nothing to re-bind.

Routing: per-chat under ``isolate: true`` (the handler is bound to the owning
downstream session captured at factory time), else broadcast to all active
sessions (a shared upstream can't tell chats apart; the host ignores URIs it
didn't subscribe to).

Subscriptions travel the other way through ``upstream_listen`` (handshake
chats' ``resources/subscribe`` is passed on to the owning upstream).
"""

from __future__ import annotations

import asyncio
import logging
import weakref
from collections.abc import Awaitable, Callable
from typing import Any

import mcp.types
from fastmcp.client.messages import MessageHandler
from mcp.server.connection import Connection
from mcp.server.subscriptions import ServerEvent
from pydantic import AnyUrl

from mcp_combiner.listen import HUB, PromptsListChanged, ResourcesListChanged, ResourceUpdated
from mcp_combiner.runtime import RUNTIME
from mcp_combiner.toolcache import namespace_uri

logger = logging.getLogger("mcp-combiner")


class _ResourceNotifyHandler(MessageHandler):
    """Forwards upstream resource notifications downstream, forward-namespaced.

    ``target`` is the single downstream session to notify (per-chat under
    ``isolate: true``); ``None`` broadcasts to every active session.
    """

    def __init__(
        self,
        server_name: str,
        *,
        target: Connection | None = None,
        target_token: str | None = None,
        from_listen: bool = False,
    ) -> None:
        super().__init__()
        self._server = server_name
        # Plain notifications from a 2026 upstream may duplicate what its listen
        # stream delivers; the listen copy (from_listen) is the one forwarded.
        self._from_listen = from_listen
        # The per-chat target's chat token: its 2026-era listen streams (which
        # have no long-lived Connection) are reached through the event hub.
        self._target_token = target_token if target is not None or target_token else None
        # Weakref the per-chat target so the handler never pins the downstream
        # session alive (the session's own exit tears down the per-chat client;
        # a dead ref just means "chat gone → nothing to notify"). None = broadcast.
        self._target_ref: weakref.ref[Connection] | None = (
            weakref.ref(target) if target is not None else None
        )

    def targets(self, target: Connection | None, target_token: str | None = None) -> bool:
        """Whether this handler already delivers to *target* / *target_token*
        (both None = broadcast)."""
        if target_token != self._target_token:
            return False
        if self._target_ref is None:
            return target is None
        return target is not None and self._target_ref() is target

    def _duplicate(self, message: mcp.types.ServerNotification) -> bool:
        if self._from_listen:
            return False
        from mcp_combiner.upstream_listen import delivered_by_listen

        return delivered_by_listen(self._server, message)

    async def on_resource_updated(self, message: mcp.types.ResourceUpdatedNotification) -> None:
        if self._duplicate(message):
            return
        try:
            uri = AnyUrl(namespace_uri(str(message.params.uri), self._server))
        except Exception:
            # Namespacing must never raise into the client receive loop — if the
            # transform breaks (FastMCP internals changed), drop the notification
            # rather than disrupt the session.
            logger.debug(
                "Failed to namespace resources/updated URI for '%s'", self._server, exc_info=True
            )
            return
        await self._forward(
            lambda c: c.send_resource_updated(str(uri)),
            ResourceUpdated(uri=str(uri)),
            f"resources/updated {uri}",
        )

    async def on_resource_list_changed(
        self, message: mcp.types.ResourceListChangedNotification
    ) -> None:
        if self._duplicate(message):
            return
        from mcp_combiner.mounts import invalidate_listings

        invalidate_listings(self._server, ("list_resources", "list_resource_templates"))
        await self._forward(
            lambda c: c.send_resource_list_changed(),
            ResourcesListChanged(),
            f"resources/list_changed ({self._server})",
        )

    async def on_prompt_list_changed(
        self, message: mcp.types.PromptListChangedNotification
    ) -> None:
        if self._duplicate(message):
            return
        from mcp_combiner.mounts import invalidate_listings

        invalidate_listings(self._server, ("list_prompts",))
        await self._forward(
            lambda c: c.send_prompt_list_changed(),
            PromptsListChanged(),
            f"prompts/list_changed ({self._server})",
        )

    async def on_tool_list_changed(self, message: mcp.types.ToolListChangedNotification) -> None:
        """The upstream's own tool ready-edge: re-prime THIS server only.

        Not a blind downstream forward — that would invite clients to re-fetch
        into a cache whose slice for this server may still be stale. The shared
        prime path re-lists through the mounted provider, records the outcome
        in the confirmed-tools store, and publishes exactly once iff the slice
        was newly confirmed or replaced by different content (an upstream
        that warmed up from an empty boot answer converges here).

        ``self._server`` is closed over per handler instance, so server A's
        upstream session can only ever re-prime A. The per-chat ``target`` is
        deliberately ignored: tool slices are combiner-global, so any needed
        publication is a broadcast decided by the gated prime.
        """
        try:
            from mcp_combiner.toolcache import _on_upstream_tools_ready

            logger.info("tools/list_changed from upstream '%s' — re-priming", self._server)
            _on_upstream_tools_ready(self._server)
        except Exception:
            # Never raise into the client receive loop.
            logger.debug(
                "Failed to handle tools/list_changed for '%s'", self._server, exc_info=True
            )

    async def _forward(
        self, send: Callable[[Connection], Awaitable[None]], event: ServerEvent, desc: str
    ) -> None:
        # 2026-era listen streams: the chat's own, or all of them (broadcast).
        per_chat = self._target_ref is not None or self._target_token is not None
        if per_chat:
            if self._target_token is not None:
                await HUB.publish(event, token=self._target_token)
        else:
            await HUB.publish(event)
        if self._target_ref is not None:
            # Per-chat: notify only this chat's connection (skip if it's gone).
            target = self._target_ref()
            connections: list[Connection] = [] if target is None else [target]
        else:
            # Broadcast: shared upstream serves every chat.
            connections = RUNTIME.sessions.connections()
        for connection in connections:
            try:
                await send(connection)
            except Exception:
                logger.debug(
                    "Failed to forward %s (%s) to a session", desc, self._server, exc_info=True
                )


# ── resource-set changes from server lifecycle ─────────────────────
#
# An upstream that emits notifications/resources/list_changed is forwarded by
# _ResourceNotifyHandler. But a server's resources also appear and vanish with
# its lifecycle — it comes up, is enabled or authorized, is disabled or
# removed — and nothing upstream says so. Each prime (the same started->ready
# path tools take) records the server's resource set; a change publishes
# resources/list_changed, deduplicated like the tools slice.

_resource_sets: dict[str, frozenset[str]] = {}


async def record_resource_set(name: str, providers: list[Any]) -> None:
    """Record *name*'s resource and template URIs (as clients see them, via
    its mounted *providers*); publish ``resources/list_changed`` if they changed."""
    uris: set[str] = set()
    try:
        for provider in providers:
            uris.update(str(r.uri) for r in await provider.list_resources())
            uris.update(str(t.uri_template) for t in await provider.list_resource_templates())
    except Exception:
        logger.debug("Listing resources of '%s' failed; set unchanged", name, exc_info=True)
        return
    current = frozenset(uris)
    if _resource_sets.get(name, frozenset()) == current:
        _resource_sets[name] = current
        return
    _resource_sets[name] = current
    logger.info("Resources of '%s' changed (%d now) — notifying", name, len(current))
    await notify_resource_list_changed()


def forget_resource_set(name: str) -> None:
    """*name* was unmounted: its resources are gone from every listing."""
    if _resource_sets.pop(name, frozenset()):
        logger.info("Resources of '%s' removed — notifying", name)
        try:
            task = asyncio.get_running_loop().create_task(notify_resource_list_changed())
        except RuntimeError:
            return  # no loop (tests, shutdown)
        RUNTIME.notification_tasks.add(task)
        task.add_done_callback(RUNTIME.notification_tasks.discard)


async def notify_resource_list_changed() -> None:
    """``notifications/resources/list_changed`` to every client: listen
    streams (2026) and handshake-era connections."""
    await HUB.publish(ResourcesListChanged())
    for connection in RUNTIME.sessions.connections():
        try:
            await connection.send_resource_list_changed()
        except Exception:
            logger.debug("Failed to notify a session of a resource change", exc_info=True)


def reset_resource_sets() -> None:
    _resource_sets.clear()
