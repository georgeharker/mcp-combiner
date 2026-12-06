"""Which MCP protocol era the combiner offers its own clients.

mcp 2 serves both the ``initialize``-handshake era (stateful: a long-lived
session, server-initiated requests, unsolicited notifications) and the
2026-07-28 revision (stateless: per-request connections; elicitation becomes
``InputRequiredResult`` return-and-retry; notifications only on
``subscriptions/listen`` streams). A client probes ``server/discover`` and uses
the new revision when the server lists it.

The combiner translates between the eras for a new-revision client (design:
"Support both MCP eras downstream"): ``subscriptions/listen`` streams per chat
(:mod:`mcp_combiner.listen`), consent and restart prompts as
``InputRequiredResult``, and every kind of upstream input ask bridged both ways
(:mod:`mcp_combiner.asks`, :mod:`mcp_combiner.heldcalls`). By default
(``"clientProtocol": "auto"``) both revisions are offered. ``"stateful"`` (or
``MCP_COMBINER_CLIENT_PROTOCOL=stateful``) pins the HTTP app to the handshake:
``server/discover`` lists no supported versions, so a client that probes falls
back to ``initialize``. ``"stateless"`` offers only 2026-07-28 and refuses
``initialize``.

Only the HTTP app is pinned: on an in-memory transport one duplex stream would
carry both the probe and the session, and the probe opens a new-era connection
before the handshake fallback can happen.
"""

from __future__ import annotations

import logging
import os
from typing import Any

from fastmcp import FastMCP
from mcp.server.context import ServerRequestContext
from mcp.types import DiscoverResult, RequestParams, ServerCapabilities

logger = logging.getLogger("mcp-combiner")

#: What the combiner offers its clients, overriding the config's
#: ``clientProtocol``: ``auto``, ``stateful`` or ``stateless`` (or ``2026-07-28``).
CLIENT_PROTOCOL_ENV = "MCP_COMBINER_CLIENT_PROTOCOL"


def client_protocol() -> str:
    """What the combiner offers its clients: ``"auto"`` (both revisions),
    ``"stateful"`` (the initialize handshake only) or ``"stateless"`` (the
    2026-07-28 revision only). ``MCP_COMBINER_CLIENT_PROTOCOL`` wins, then the
    config's top-level ``clientProtocol``; the default is ``auto``."""
    from mcp_combiner.config import parse_protocol_mode

    env = os.environ.get(CLIENT_PROTOCOL_ENV, "").strip()
    if env:
        try:
            return parse_protocol_mode(env, CLIENT_PROTOCOL_ENV)
        except ValueError as exc:
            logger.warning("%s; ignored", exc)
    from mcp_combiner.runtime import RUNTIME

    if RUNTIME.config is not None:
        return RUNTIME.config.client_protocol
    return "auto"


def offers_2026_era() -> bool:
    """Whether the combiner offers the 2026-07-28 revision to its clients."""
    return client_protocol() != "stateful"


def refuses_handshake() -> bool:
    """Whether the combiner refuses the initialize handshake (``stateless``)."""
    return client_protocol() == "stateless"


async def _handshake_only_discover(
    ctx: ServerRequestContext[Any, Any], params: RequestParams
) -> DiscoverResult:
    return DiscoverResult(supported_versions=[], capabilities=ServerCapabilities())


def pin_handshake_era(combiner: FastMCP[Any], *, force: bool = False) -> None:
    """Make ``server/discover`` list no supported versions (see module docs).

    Uses the mcp lowlevel server's public ``add_request_handler``, reached via
    fastmcp's ``_mcp_server`` (fastmcp's own route into it). If a fastmcp
    upgrade moves it, the era e2e test fails loudly. ``force`` pins regardless
    of the client-protocol setting (the mock server's own handshake pin).
    """
    if offers_2026_era() and not force:
        logger.warning(
            "offering the 2026-07-28 revision to clients (clientProtocol: %s)",
            client_protocol(),
        )
        return
    combiner._mcp_server.add_request_handler(
        "server/discover", RequestParams, _handshake_only_discover
    )
