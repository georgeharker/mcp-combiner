"""Client traffic beyond calls, forwarded to the chat's own upstream connection
(design 01M8G4TV65): what fastmcp's ProxyProvider doesn't proxy.

- ``completion/complete``: to the server owning the prompt / resource
  template, with its name or URI un-namespaced; the completion comes back as is.
- ``notifications/roots/list_changed``: to each of the chat's own per-chat
  upstream connections on the handshake (a 2026 upstream asks for roots per
  call instead).
- ``resources/subscribe`` / ``unsubscribe``: see
  :mod:`mcp_combiner.upstream_listen`, which also records 2026 interest.

Calls themselves, and their cancellation, go through ProxyProvider.
"""

from __future__ import annotations

import logging
from typing import Any

import mcp.types as mt
from fastmcp import FastMCP

logger = logging.getLogger("mcp-combiner")


def _owner_of(ref: mt.PromptReference | mt.ResourceTemplateReference) -> tuple[str, Any] | None:
    """The server owning *ref*, and *ref* as that server names it."""
    from mcp_combiner.middleware import _server_of_tool, _server_of_uri
    from mcp_combiner.toolcache import un_namespace_uri

    if isinstance(ref, mt.PromptReference):
        server = _server_of_tool(ref.name)
        if server is None:
            return None
        return server, ref.model_copy(update={"name": ref.name[len(server) + 1 :]})
    server = _server_of_uri(str(ref.uri))
    if server is None:
        return None
    uri = un_namespace_uri(str(ref.uri), server)
    return (server, ref.model_copy(update={"uri": uri})) if uri else None


async def _complete(
    ref: mt.PromptReference | mt.ResourceTemplateReference,
    argument: mt.CompletionArgument,
    context: mt.CompletionContext | None,
) -> mt.Completion | None:
    from mcp_combiner import upstream_clients

    owner = _owner_of(ref)
    if owner is None:
        return None
    server, upstream_ref = owner
    try:
        async with upstream_clients.chat_client(server) as client:
            return await client.complete(
                upstream_ref,
                {"name": argument.name, "value": argument.value},
                context.arguments if context is not None else None,
            )
    except Exception as exc:  # a server without completions: no suggestions
        logger.debug("completion for '%s' failed: %s", server, exc)
        return None


async def _roots_changed(ctx: Any, params: Any) -> None:
    """Tell the chat's own handshake upstream connections its roots changed."""
    from mcp_combiner.isolated import REGISTRY, _request_group_key
    from mcp_combiner.upstream_era import era_of

    chat = _request_group_key()
    if chat is None:
        return
    for (server, key), entry in list(REGISTRY.live.items()):
        if key != chat or era_of(server) == "2026":
            continue
        try:
            # Re-entering reuses the chat's session (a pinned HTTP client is
            # connected; a stdio one's keep-alive transport holds its process).
            async with entry.client:
                await entry.client.send_roots_list_changed()
        except Exception as exc:
            logger.debug("roots/list_changed to '%s' failed: %s", server, exc)


def register(combiner: FastMCP[Any]) -> None:
    combiner.add_completion_handler(_complete)
    combiner._mcp_server.add_notification_handler(
        "notifications/roots/list_changed", mt.NotificationParams, _roots_changed
    )
