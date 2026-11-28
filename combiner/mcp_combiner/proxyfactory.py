"""Upstream proxy construction.

How a configured server becomes a mounted FastMCP provider — moved verbatim
from server.py:

- ``_create_server_proxy``: persistent-connection factory (HTTP/SSE via the
  ConnectionManager), auth-injected Client, or the config-dict path (stdio).
- ``_create_isolated_proxy``: per-chat upstream sessions for ``isolate: true``
  servers (StatefulProxyClient), incl. the OAuth-primer sharing/gating — and
  per-chat SUBPROCESSS isolation for stdio servers (``_create_isolated_stdio_proxy``).
- ``_effective_isolate`` / ``_needs_oauth``: the tri-state isolate resolution
  and auth-mode probe.
"""

from __future__ import annotations

import logging
from typing import Any, Literal

import httpx2
from fastmcp import Client, FastMCP
from fastmcp.server.providers.proxy import (
    ClientFactoryT,
    FastMCPProxy,
    ProxyMetadataMiddleware,
    ProxyProvider,
    _create_client_factory,
)

from mcp_combiner.auth import build_auth
from mcp_combiner.config import CombinerConfig, ServerConfig, Transport
from mcp_combiner.connections import (
    AuthenticationError,
    ConnectionManager,
    build_http_transport,
)
from mcp_combiner.notifications import forwarding_factory
from mcp_combiner.runtime import RUNTIME
from mcp_combiner.upstream_era import client_mode, era_of

logger = logging.getLogger("mcp-combiner")

#: How each per-server proxy reports a failed upstream listing: RAISE, not
#: fastmcp's default "warn" (log it and answer an EMPTY list). The combiner's
#: own per-server listings (the tools prime, resource-set recording) must tell
#: "failed" from "has none"; an empty answer made a failing server look
#: toolless. Chats list through the combiner's top-level server, which keeps
#: "warn": one failing server is skipped there (and its last-known-good tools
#: re-served), never the whole list.
PROXY_ERRORS: Literal["raise"] = "raise"


def _effective_isolate(srv: ServerConfig, name: str | None = None) -> bool:
    """Resolve the tri-state ``isolate`` into the actual per-chat isolation decision.

    ``isolate`` is ``None`` (absent → on for handshake upstreams), ``True``
    (forced on) or ``False`` (forced off: one shared connection). HTTP/SSE
    servers isolate per-chat **sessions** over one shared server instance;
    stdio servers isolate per-chat **subprocesses**
    (one ``command`` child per chat — a stdio subprocess IS a session).
    A 2026-era upstream handles its own sessions, so it is never isolated
    (see mcp_combiner.upstream_era).
    """
    if name is not None and era_of(name) == "2026":
        return False
    # Handshake upstreams default to one connection per chat (design
    # 01M8G4TV65): their mid-call traffic can only be routed by the connection
    # it arrives on. isolate: false opts a server out (one shared connection).
    return srv.isolate is not False


def _create_server_proxy(config: CombinerConfig, name: str, srv: ServerConfig) -> FastMCP:
    """Create a proxy for a single upstream MCP server.

    When a persistent connection is available (HTTP/SSE servers), the proxy
    uses the connection manager's factory which returns the *already-connected*
    client — avoiding a connect/disconnect cycle per tool call.

    When the server has auth configured but no persistent connection, we
    create a ``Client`` with ``auth=`` set so the proxy's upstream HTTP
    requests carry the right credentials.

    For servers without auth and without a persistent connection we fall
    back to the simpler dict-based ``create_proxy(config_dict)`` path.

    Per-chat isolation (``isolate: true``, HTTP/SSE only): instead of one shared
    upstream session, a ``StatefulProxyClient`` opens a distinct upstream session
    per downstream chat (one server instance, shared transport), so a stateful
    server is handed a unique ``Mcp-Session-Id`` per chat. See ``_create_isolated_proxy``.
    """
    if _effective_isolate(srv, name):
        return _create_isolated_proxy(config, name, srv)

    # Prefer persistent connection if available
    if RUNTIME.conn_manager and RUNTIME.conn_manager.has_connection(name):
        factory = RUNTIME.conn_manager.get_client_factory(name)

        return FastMCPProxy(client_factory=factory, name=name, provider_error_strategy=PROXY_ERRORS)

    auth: httpx2.Auth | None = build_auth(
        name,
        auth_config=srv.auth,
        server_url=srv.url,
        token_dir=config.oauth.token_dir_path,
        cache_tokens=config.oauth.cache_tokens,
        public_url=config.oauth.public_url,
        prompt=config.oauth.prompt,
    )

    if auth is not None and srv.url:
        # Auth requires a Client so we can inject httpx2.Auth into the transport.
        # _create_client_factory(client) is what create_proxy builds internally: a
        # per-request client.new() factory (which downgrades our handler), so we
        # wrap it to re-attach point-of-use, then pass it via the PUBLIC
        # FastMCPProxy(client_factory=…) — no reach into the built proxy.
        # Broadcast (shared upstream, no per-chat).
        from mcp_combiner import asks, upstream_era

        client = Client(
            build_http_transport(srv),
            auth=auth,
            mode=client_mode(name),
            **asks.client_kwargs(upstream_era.era_of(name) == "2026"),
        )
        factory = forwarding_factory(_create_client_factory(client), name, per_chat=False)
        return FastMCPProxy(client_factory=factory, name=name, provider_error_strategy=PROXY_ERRORS)

    if srv.transport == Transport.STDIO and srv.command:
        # Spike (option B): one persistent plain client the combiner builds,
        # handlers passed in, instead of fastmcp's per-request ProxyClient clone.
        from mcp_combiner import upstream_clients
        from mcp_combiner.config import _interpolate_dict, _interpolate_list, _interpolate_str

        holder = upstream_clients.persistent_stdio(
            name,
            _interpolate_str(srv.command),
            _interpolate_list(srv.args),
            _interpolate_dict(srv.env) if srv.env else None,
            client_mode(name),
        )
        return FastMCPProxy(client_factory=holder, name=name, provider_error_strategy=PROXY_ERRORS)

    # No auth — the config-dict path (stdio, and any HTTP/SSE without a persistent
    # connection). _create_client_factory(dict) builds a ProxyClient factory with a
    # per-request clone, so — like the auth path — wrap it point-of-use and pass
    # via the public constructor. This is what makes non-isolate stdio servers
    # (which DO emit resources/updated, e.g. svg-mcp) forward correctly.
    proxy_config = config.to_fastmcp_config(name)
    base = _create_client_factory(
        proxy_config.model_dump(exclude_none=True), mode=client_mode(name)
    )
    factory = forwarding_factory(base, name, per_chat=False)
    return FastMCPProxy(client_factory=factory, name=name, provider_error_strategy=PROXY_ERRORS)


def _create_isolated_proxy(config: CombinerConfig, name: str, srv: ServerConfig) -> FastMCP:
    """Build a per-chat-isolated proxy for *srv* (``isolate: true``).

    HTTP/SSE: per-chat upstream sessions over one shared server instance
    (``TokenKeyedStatefulClient``). stdio: per-chat SUBPROCESSSes
    (``_create_isolated_stdio_proxy``).

    HTTP/SSE semantics (unchanged from when this function was HTTP-only):
    Uses FastMCP's ``StatefulProxyClient``: a single base client (one transport,
    one server instance) whose ``new_stateful`` factory opens — and caches — a
    *separate upstream session per downstream chat*. The upstream server thus
    assigns a distinct, stable ``Mcp-Session-Id`` per chat, so a stateful server
    (e.g. svg-mcp's current document) partitions its state per chat with no
    clash between concurrent chats. The per-chat session is force-disconnected
    when the downstream session ends; an abandoned one is just an idle upstream
    HTTP session the server can expire — never a leaked process.

    OAuth servers (``isolate: true`` + ``auth: oauth``): the per-chat sessions
    share the auth object owned by the ``ConnectionManager`` "primer" connection
    (see ``_lifespan``), so the OAuth flow runs *once* on the primer (one browser
    window), the primer keeps the token refreshed, and per-chat sessions reuse it
    — distinct ``Mcp-Session-Id`` per chat, single credential. The per-chat
    factory gates on the primer's readiness so concurrent first-use chats never
    race into parallel auth flows, and surfaces the primer's auth failure as a
    retryable ``AuthenticationError``.
    """
    if not ConnectionManager.is_http_server(srv):
        return _create_isolated_stdio_proxy(config, name, srv)

    from fastmcp.client.transports import StreamableHttpTransport

    from mcp_combiner.isolated import TokenKeyedStatefulClient
    from mcp_combiner.resume_transport import ResumableStreamableHttpTransport

    transport = build_http_transport(srv)
    # Streamable-HTTP isolated servers ride the resumable transport so their
    # per-chat sessions can be parked (disconnected without termination) and
    # resumed by token. SSE has no session-id semantics — keep it plain.
    if isinstance(transport, StreamableHttpTransport) and not isinstance(
        transport, ResumableStreamableHttpTransport
    ):
        transport = ResumableStreamableHttpTransport(
            url=transport.url,
            headers=transport.headers,
            max_sse_event_size=transport.max_sse_event_size,
        )

    # OAuth-isolated: borrow the primer connection's shared, refreshed auth and
    # gate per-chat session creation on the primer's eager auth completing.
    if (
        _needs_oauth(srv)
        and RUNTIME.conn_manager is not None
        and RUNTIME.conn_manager.has_connection(name)
    ):
        mgr = RUNTIME.conn_manager
        shared_auth = mgr.get_auth(name)
        oauth_stateful: TokenKeyedStatefulClient = (
            TokenKeyedStatefulClient(transport, auth=shared_auth, server_name=name)
            if shared_auth is not None
            else TokenKeyedStatefulClient(transport, server_name=name)
        )

        async def _gated_factory() -> Any:
            if mgr.is_auth_failed(name):
                raise AuthenticationError(
                    f"Server '{name}' is disabled due to an authentication error: "
                    f"{mgr.auth_error(name)}. Use combiner__enable_server to retry."
                )
            # Wait for the primer's first connect (and thus its OAuth flow) to
            # finish before opening this chat's session, so the token already
            # exists and concurrent first-use chats don't trigger parallel flows.
            await mgr.wait_ready(name)
            if mgr.is_auth_failed(name):
                raise AuthenticationError(
                    f"Server '{name}' is disabled due to an authentication error: "
                    f"{mgr.auth_error(name)}. Use combiner__enable_server to retry."
                )
            return await oauth_stateful.acquire_stateful()

        logger.info(
            "Server '%s': per-chat session isolation enabled "
            "(isolate=true, OAuth shared via primer connection)",
            name,
        )
        # Wrap the factory so each per-chat clone gets our handler re-attached
        # (undoing Client.new()'s downgrade), bound to the requesting chat's
        # session (per_chat=True). Passed via the public client_factory= param.
        return IsolatedProxy(
            client_factory=forwarding_factory(_gated_factory, name, per_chat=True), name=name
        )

    # Non-OAuth (or static-header/bearer auth): self-contained. The auth, if any,
    # is held on the shared base client so per-chat sessions reuse it.
    auth: httpx2.Auth | None = build_auth(
        name,
        auth_config=srv.auth,
        server_url=srv.url,
        token_dir=config.oauth.token_dir_path,
        cache_tokens=config.oauth.cache_tokens,
        public_url=config.oauth.public_url,
        prompt=config.oauth.prompt,
    )
    stateful: TokenKeyedStatefulClient = (
        TokenKeyedStatefulClient(transport, auth=auth, server_name=name)
        if auth is not None
        else TokenKeyedStatefulClient(transport, server_name=name)
    )
    logger.info("Server '%s': per-chat session isolation enabled (isolate=true)", name)

    # Wrap the (async) acquire so each per-chat clone gets our handler
    # re-attached, bound to the requesting chat's session (per_chat=True).
    # Passed via the public param.
    return IsolatedProxy(
        client_factory=forwarding_factory(stateful.acquire_stateful, name, per_chat=True),
        name=name,
    )


def _create_isolated_stdio_proxy(config: CombinerConfig, name: str, srv: ServerConfig) -> FastMCP:
    """Build a per-chat SUBPROCESSS-isolated proxy for a stdio server
    (``isolate: true``).

    Each chat (token-keyed via the same ``x-mcp-combiner-session`` identity
    the HTTP layer uses) gets its OWN ``command`` subprocess — a stdio
    subprocess IS a session, so state partitioning is total. The lifecycle in
    ``mcp_combiner.isolated`` keeps a chat's child running through its grace
    window (in-memory state preserved) and terminates it at the park-ttl
    forget; a token re-appearing inside the window reattaches to the same
    child. No OAuth plumbing: stdio auth is the child's own environment.

    Cost warning: N chats spawn N subprocesses of the server — sized like
    running N copies of the server's runtime.
    """
    from mcp_combiner.isolated import TokenKeyedStdioClient

    # Same interpolation path stdio always uses (command/args/env ${VAR}).
    entry = config.to_fastmcp_config(name).mcpServers["default"]
    if entry.command is None:  # pragma: no cover — stdio servers always have one
        raise ValueError(f"Server '{name}' has stdio transport but no command")

    stateful: TokenKeyedStdioClient = TokenKeyedStdioClient(
        server_name=name,
        command=entry.command,
        args=list(entry.args or []),
        env=dict(entry.env or {}),
    )
    logger.info("Server '%s': per-chat SUBPROCESSS isolation enabled (isolate=true, stdio)", name)
    return FastMCPProxy(
        provider_error_strategy=PROXY_ERRORS,
        client_factory=forwarding_factory(stateful.acquire_stateful, name, per_chat=True),
        name=name,
    )


def _needs_oauth(srv: ServerConfig) -> bool:
    """Check if a server requires OAuth authentication."""
    if srv.auth == "oauth":
        return True
    if isinstance(srv.auth, dict) and "oauth" in srv.auth:
        return True
    return False


class CatalogProxyProvider(ProxyProvider):
    """A ``ProxyProvider`` that LISTS through the server's shared connection
    and CALLS through the per-chat factory (design decision 01M70BRB5N).

    An isolated server's catalog (tools, resources, templates, prompts) is the
    same for every chat; only calls and reads touch a chat's state. Listing
    through a chat's session made the catalog depend on that session: a dead
    one read as "no tools", and outside any chat there was no session at all.
    ``ProxyProvider`` uses ``_get_client`` only for its four ``_list_*``
    methods, and builds each listed component with ``client_factory``, so
    overriding ``_get_client`` moves listing alone.
    """

    def __init__(self, client_factory: ClientFactoryT, server_name: str) -> None:
        super().__init__(client_factory)
        self._server_name = server_name

    async def _get_client(self) -> Client[Any]:
        manager = RUNTIME.conn_manager
        if manager is not None and manager.has_connection(self._server_name):
            client: Client[Any] = manager.get_client_factory(self._server_name)()
            return client
        # No shared connection registered (not expected for HTTP servers):
        # list as before, through the per-chat factory.
        return await super()._get_client()


class IsolatedProxy(FastMCPProxy):
    """``FastMCPProxy`` for an ``isolate: true`` HTTP/SSE server, with a
    :class:`CatalogProxyProvider` in place of the plain ``ProxyProvider``.
    Set up exactly as ``FastMCPProxy.__init__`` does otherwise."""

    def __init__(self, *, client_factory: ClientFactoryT, name: str) -> None:
        FastMCP.__init__(self, name=name)
        self.provider_error_strategy = PROXY_ERRORS
        self.client_factory = client_factory
        provider = CatalogProxyProvider(client_factory, name)
        self.add_provider(provider)
        self.middleware.append(ProxyMetadataMiddleware(provider, identity="proxy"))
        self._setup_proxy_ping_handler()
