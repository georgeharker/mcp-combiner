"""The MCP client session every upstream connection uses.

mcp 2's ``ClientSession`` validates each result against the negotiated
protocol revision's wire models before returning it, and a ``tools/list`` with
one non-conformant tool schema (a property given as ``[]``, a non-object root)
fails as a whole — the server would show no tools at all. fastmcp 3 handed the
combiner the raw list and ``schemafix`` repaired it; this session keeps that
tolerance by repairing ``tools/list`` results *before* the SDK validates them,
with the same normalizer the combiner applies to what it publishes
(:func:`~mcp_combiner.schema.wire_conformant_schema`).

It extends fastmcp's proxy session (which relays results without enforcing the
backend's output schema — the end client validates what it consumes). A
per-server subclass (:func:`session_class_for`) also records the server's
instructions. It reaches every upstream connection through the combiner's own
transport subclasses (:class:`SessionClassTransport`), via the public
``connect_session(transport_options=...)`` interface.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import replace
from typing import Any, cast

from fastmcp.client.transports import SSETransport, StdioTransport, StreamableHttpTransport
from fastmcp.client.transports.base import ClientTransport, SessionKwargs, TransportOptions
from fastmcp.server.providers.proxy import _ForwardingClientSession
from mcp import ClientSession
from mcp.shared.dispatcher import CallOptions
from typing_extensions import Unpack

from mcp_combiner.schema import wire_conformant_schema

logger = logging.getLogger("mcp-combiner")

_SCHEMA_KEYS = ("inputSchema", "outputSchema")

# Tools already reported as repaired (one warning per tool, not per listing).
_reported: set[str] = set()


def repair_tool_listing(raw: dict[str, Any]) -> None:
    """Make every tool schema in a raw ``tools/list`` result wire-conformant, in place."""
    tools = raw.get("tools")
    if not isinstance(tools, list):
        return
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        name = str(tool.get("name"))
        if "inputSchema" not in tool:
            tool["inputSchema"] = {}
        for key in _SCHEMA_KEYS:
            if tool.get(key) is None:
                continue  # outputSchema is optional; inputSchema was defaulted above
            fixed = wire_conformant_schema(tool[key])
            if fixed is tool[key]:
                continue
            tool[key] = fixed
            report_key = f"{name}:{key}"
            if report_key not in _reported:
                _reported.add(report_key)
                logger.warning(
                    "Upstream tool '%s' published a non-conformant %s; repaired it", name, key
                )


_SendRaw = Callable[[str, Mapping[str, Any] | None, CallOptions | None], Awaitable[dict[str, Any]]]

#: Methods whose result carries the server's ``instructions``: the handshake's
#: initialize, and the 2026 revision's server/discover.
_INSTRUCTION_METHODS = ("initialize", "server/discover")


#: Requests never stamped with a call's stream tag (no mid-call traffic).
_UNTAGGED_METHODS = frozenset({"initialize", "ping", "server/discover"})


def _for_call(
    session: TolerantClientSession,
    method: str,
    params: Mapping[str, Any] | None,
    opts: CallOptions | None,
) -> tuple[Mapping[str, Any] | None, CallOptions | None]:
    """*params* / *opts* for a request made inside a client call
    (mcp_combiner.inflight): its progress callback bound to the call, and — when
    the transport tags streams — its params stamped with the call's tag."""
    from mcp_combiner import inflight

    call = inflight.active()
    if call is None or (session.server_name is not None and call.server != session.server_name):
        return params, opts
    on_progress = opts.get("on_progress") if opts is not None else None
    if opts is not None and on_progress is not None:
        opts = cast(CallOptions, {**opts, "on_progress": inflight.bind_progress(call, on_progress)})
    if session.tag_calls and method not in _UNTAGGED_METHODS:
        stamped = dict(params or {})
        meta = stamped.get("_meta")
        stamped["_meta"] = {**(meta if isinstance(meta, dict) else {}), inflight.TAG_KEY: call.tag}
        params = stamped
    return params, opts


def _repairing(
    inner: _SendRaw, server: str | None = None, session: TolerantClientSession | None = None
) -> _SendRaw:
    """Wrap a dispatcher's ``send_raw_request`` to repair ``tools/list`` results,
    and record *server*'s instructions as its initialize / discover result
    passes through (mcp_combiner.instructions); on *session*, requests made
    inside a client call are tied to it (:func:`_for_call`)."""

    async def send_raw_request(
        method: str, params: Mapping[str, Any] | None, opts: CallOptions | None = None
    ) -> dict[str, Any]:
        if session is not None:
            params, opts = _for_call(session, method, params, opts)
        raw = await inner(method, params, opts)
        if method == "tools/list":
            repair_tool_listing(raw)
        elif server is not None and method in _INSTRUCTION_METHODS:
            from mcp_combiner import instructions

            instructions.record(server, raw.get("instructions") if isinstance(raw, dict) else None)
            instructions.record_identity(
                server, raw.get("serverInfo") if isinstance(raw, dict) else None
            )
            instructions.record_capabilities(
                server, raw.get("capabilities") if isinstance(raw, dict) else None
            )
        return raw

    return send_raw_request


class TolerantClientSession(_ForwardingClientSession):
    """fastmcp's proxy session, with ``tools/list`` repaired before validation.
    A per-server subclass (:func:`session_class_for`) also records the server's
    instructions."""

    #: The upstream this session talks to (set on per-server subclasses).
    server_name: str | None = None
    #: Stamp requests made inside a client call with its stream tag; set by a
    #: transport that strips the stamp and tags the call's stream
    #: (mcp_combiner.resume_transport), never otherwise (it would reach the upstream).
    tag_calls: bool = False

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # The SDK validates inside send_request, between the dispatcher
        # returning the raw result and parsing it; the dispatcher is this
        # session's own (built in __init__), so wrapping its one entry point
        # is the narrowest place to repair.
        setattr(
            self._dispatcher,
            "send_raw_request",
            _repairing(self._dispatcher.send_raw_request, self.server_name, self),
        )


_session_classes: dict[str, type[TolerantClientSession]] = {}


def session_class_for(server: str | None) -> type[TolerantClientSession]:
    """The session class for an upstream *server* (one subclass per name, cached)."""
    if server is None:
        return TolerantClientSession
    cls = _session_classes.get(server)
    if cls is None:
        cls = type(
            f"TolerantClientSession[{server}]", (TolerantClientSession,), {"server_name": server}
        )
        _session_classes[server] = cls
    return cls


class SessionClassTransport(ClientTransport):
    """A transport that builds its session with :attr:`session_class` (set by
    :func:`mcp_combiner.upstream_clients.build` to the server's
    :func:`session_class_for`). The session class reaches the transport
    through ``connect_session(transport_options=...)`` — the public transport
    interface — so no client internals are touched."""

    session_class: type[ClientSession] | None = None

    def session_options(self, transport_options: TransportOptions | None) -> TransportOptions:
        """*transport_options* with this transport's session class applied."""
        options = transport_options or TransportOptions()
        if self.session_class is None:
            return options
        return replace(options, session_class=self.session_class)

    @contextlib.asynccontextmanager
    async def connect_session(
        self,
        *,
        transport_options: TransportOptions | None = None,
        **session_kwargs: Unpack[SessionKwargs],
    ) -> AsyncIterator[ClientSession]:
        async with super().connect_session(
            transport_options=self.session_options(transport_options), **session_kwargs
        ) as session:
            yield session


class UpstreamStdioTransport(SessionClassTransport, StdioTransport):
    """``StdioTransport`` for an upstream server (see :class:`SessionClassTransport`)."""


class UpstreamStreamableHttpTransport(SessionClassTransport, StreamableHttpTransport):
    """``StreamableHttpTransport`` for an upstream server."""


class UpstreamSSETransport(SessionClassTransport, SSETransport):
    """``SSETransport`` for an upstream server."""
