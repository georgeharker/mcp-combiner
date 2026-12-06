"""Meta-tools for the combiner — status, enable/disable servers, UI-widget retrieval."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any, cast

import mcp.types
from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.tools import ToolResult

from mcp_combiner.backing import BackingProcessLike
from mcp_combiner.config import CombinerConfig, ServerConfig
from mcp_combiner.connections import ConnectionManager
from mcp_combiner.mounts import drop_server_providers, mount_server_provider
from mcp_combiner.runtime import RUNTIME, stale_install_note

logger = logging.getLogger("mcp-combiner")


def _uri_text(resource_result: Any) -> str:
    """Summarize a ResourceResult for the model. Layered for the shape zoo:
    - fastmcp-internal ResourceContent: content in ``.content`` (str | bytes),
      ``.mime_type`` alongside; bytes decode when the mime is text/*
    - mcp wire shapes: ``.text`` / ``.blob`` on Text/BlobResourceContents
    - anything else: a size/mime note."""
    import base64

    parts: list[str] = []
    for item in getattr(resource_result, "contents", None) or []:
        mime = str(getattr(item, "mime_type", None) or getattr(item, "mimeType", None) or "unknown")
        content = getattr(item, "content", None)
        if isinstance(content, str):
            parts.append(content)
            continue
        if isinstance(content, bytes):
            if mime.startswith("text/"):
                try:
                    parts.append(content.decode("utf-8"))
                    continue
                except UnicodeDecodeError:
                    logger.debug("non-utf8 %s content — showing binary note instead", mime)
            parts.append(f"[binary {mime}, {len(content)} bytes]")
            continue
        text = getattr(item, "text", None)
        if isinstance(text, str):
            parts.append(text)
            continue
        blob = getattr(item, "blob", None)
        if isinstance(blob, str) and mime.startswith("text/"):
            try:
                parts.append(base64.b64decode(blob).decode("utf-8"))
                continue
            except Exception:  # noqa: BLE001 — fall through to the size note
                logger.debug("failed to decode %s blob — showing size note", mime)
        if isinstance(blob, str):
            parts.append(f"[binary {mime}, ~{len(blob) * 3 // 4} bytes]")
            continue
        parts.append(f"[{mime} content]")
    return "\n\n".join(parts) or "(empty resource)"


def _unnamespace_failed(exc: Any) -> bool:
    """True when read failed in a way that namespacing might fix (not-found-ish)."""
    low = str(exc).lower()
    return "not found" in low or "no such" in low or "unknown" in low or "does not exist" in low


def went_wrong(result: str) -> bool:
    """Whether enable_server / disable_server reported a failure: their
    errors start "Error" or say "... but failed to ..." (e.g. "enabled but
    failed to mount"), so success can't be read from "enabled" alone."""
    return result.startswith("Error") or " but failed to " in result


def register_meta_tools(
    combiner: FastMCP,
    config: CombinerConfig,
    conn_manager: ConnectionManager,
    proc_manager: BackingProcessLike,
) -> None:
    """Register combiner management tools on the FastMCP server.

    *proc_manager* is the backing-process handle (sharedserver-owned, external
    non-owned, or the facade combining them — see
    ``backing.BackingProcessManager``). The protocol contract is exactly
    the three methods meta-tools drive: ``ensure_started``, ``ensure_stopped``,
    ``restart``.
    """

    @combiner.tool()
    async def open_widget(
        ctx: Context,
        uri: str | None = None,
        hold: bool = True,
        hold_timeout_s: float | None = None,
    ) -> ToolResult:
        """Open an interactive widget by its ``ui://`` URI — call with
        ``{"uri": "ui://svg-mcp/widget"}``; ``uri`` is the one argument you need.
        Called without it, this lists the widgets available.

        Opens the widget (an mcp-app ``ui://`` resource, hosted by the combiner's
        UI host) in the browser for the user, and -- with the default
        ``hold=True`` -- keeps THIS call in flight while the user interacts,
        folding their recorded widget actions into this result
        (combiner__ui_messages retrieves the detail).

        Args:
            uri: the widget resource URI, either the namespaced form from
                ``resources/list`` (e.g. ``ui://mock/mock/widget``) or the
                upstream-local form (e.g. ``ui://svg-mcp/widget`` -- the server
                namespace is resolved automatically when the plain form fails).
            hold: keep the call in flight for interaction folding (default
                true). Pass ``false`` to just fetch markup + return the widget
                URL for the model without waiting for the user.
            hold_timeout_s: optional per-call hold budget override in seconds
                (the host default is 50s; must fit the client's request timeout).
        """
        import urllib.parse

        from mcp_combiner import nvim_proxy
        from mcp_combiner.ui_host.holder import hold_for_widget

        if not uri:
            widgets = sorted(
                str(r.uri) for r in await ctx.list_resources() if str(r.uri).startswith("ui://")
            )
            if not widgets:
                raise ToolError(
                    "open_widget needs a widget URI (uri), and no ui:// widgets are "
                    "available right now."
                )
            raise ToolError(
                "open_widget needs a widget URI, e.g. "
                f'{{"uri": "{widgets[0]}"}}. Available: {", ".join(widgets)}'
            )

        def _url_for(namespaced: str) -> str:
            host = RUNTIME.ui_host
            if host is None:
                return ""
            token = nvim_proxy.token_for_session(ctx.session_id)
            if not token:
                return ""
            from mcp_combiner.webgate import ticket_query

            return (
                f"{host.config.base_origin}/ui/{token}/?resource="
                + urllib.parse.quote(namespaced, safe="")
                + ticket_query(token)
            )

        target = uri
        try:
            read = await ctx.read_resource(target)
        except Exception as first_exc:
            # Insert the URI's own first path segment as the namespace (the
            # upstream-local form: ui://svg-mcp/widget -> ui://svg-mcp/svg-mcp/widget).
            rest = str(uri).split("://", 1)
            inserted: str | None = None
            if len(rest) == 2 and "/" in rest[1]:
                scheme, tail = rest
                head, _, inner = tail.partition("/")
                inserted = f"{scheme}://{head}/{head}/{inner}"
            if inserted and _unnamespace_failed(first_exc):
                try:
                    read = await ctx.read_resource(inserted)
                    target = inserted
                except Exception as retry_exc:
                    raise ToolError(
                        f"open_widget: cannot read '{uri}' ({retry_exc}; tried {inserted})"
                    ) from retry_exc
            else:
                raise ToolError(f"open_widget: cannot read '{uri}' ({first_exc})") from first_exc

        text = _uri_text(read)
        namespaced = str(target)
        if not hold:
            url = _url_for(namespaced)
            suffix = f"\n\ninteractive: {url}" if url else ""
            return ToolResult(content=[mcp.types.TextContent(type="text", text=text + suffix)])

        # Hold path: stamping the result with the widget binding hands the call to
        # the middleware's Stage 2 machinery (browser announce + fold-in) — with
        # the LLM-supplied per-call budget override.
        hold_override: float | None = None
        try:
            hold_override = float(hold_timeout_s) if hold_timeout_s is not None else None
        except (TypeError, ValueError):
            hold_override = None
        token = nvim_proxy.token_for_session(ctx.session_id)
        if token:
            from mcp.types import TextContent

            held = await hold_for_widget(
                ctx,
                ToolResult(content=[TextContent(type="text", text=text)]),
                "open_widget",
                token,
                namespaced,
                hold_timeout_s=hold_override,
            )
            # _fold_text preserves the ToolResult shape (same type in, folded out).
            return cast(ToolResult, held)
        # No token (tokenless chat): return markup + URL without the hold.
        url = _url_for(namespaced)
        suffix = f"\n\ninteractive: {url}" if url else ""
        return ToolResult(content=[mcp.types.TextContent(type="text", text=text + suffix)])

    @combiner.tool()
    def combiner__status() -> dict[str, Any]:
        """Get status of all configured MCP servers, plus the handover receipt.

        Returns a dict of server names to their configuration and runtime
        ``state`` (ready / connected / starting / disconnected / unreachable /
        auth_failed / disabled) — the same lifecycle state the Neovim MCPStatus
        panel shows, via the shared status builder. ``starting`` means wait
        (spawn/probe/connect still in flight); ``unreachable`` means the backing
        process did not come up within its health timeout.

        The extra ``_handover`` key carries this boot's restart receipt (what a
        prior boot's sanctioned-restart handover restored — grants / parked
        sessions / filters / binds — or why one was refused; it reads
        ``{"note": "no handover this boot"}`` on a truly fresh boot). Read it
        to re-orient after a restart without re-asking humans.
        """
        from mcp_combiner.status import build_server_status

        result: dict[str, Any] = {
            name: build_server_status(config, conn_manager, name) for name in config.servers
        }
        # Post-restart receipt for agent self-reporting: what this boot restored
        # (or why a handover existed but was refused). "_"-prefixed so it can never
        # collide with a server name.
        result["_handover"] = RUNTIME.handover_recovery or {"note": "no handover this boot"}
        return result

    @combiner.tool()
    async def combiner__authorize_server(ctx: Context, server_name: str) -> str:
        """Start (or restart) OAuth authorization for an upstream server and
        hand the authorization link to the user.

        For a server that needs authorization — never authorized, token
        revoked, link expired — this call FAILS with the link: as MCP's
        URL-elicitation error (-32042) for clients that support it (the client
        shows it to the user), else as a tool error naming the link. That is
        the expected result, not a failure: open the link, authorize, and the
        server connects. Use it when a server shows ``auth_failed`` and has no
        tools to call. A server already connected answers that it is.

        Args:
            server_name: A configured server that uses OAuth.
        """
        from mcp_combiner import authprompt
        from mcp_combiner.auth import authorizes_out_of_band
        from mcp_combiner.config import oauth_options
        from mcp_combiner.middleware import _connection_of

        srv = config.servers.get(server_name)
        if srv is None:
            raise ToolError(
                f"No server '{server_name}'; configured: {', '.join(sorted(config.servers))}"
            )
        if oauth_options(srv.auth) is None:
            raise ToolError(f"Server '{server_name}' doesn't use OAuth; nothing to authorize")
        if srv.disabled:
            raise ToolError(
                f"Server '{server_name}' is disabled — combiner__enable_server it first"
            )
        if not conn_manager.has_connection(server_name):
            conn_manager.register(config, server_name, srv)
        pending = authprompt.pending_for(server_name)
        if pending is None:
            if conn_manager.is_connected(server_name):
                return f"Server '{server_name}' is already authorized and connected."
            if not authorizes_out_of_band(conn_manager.get_auth(server_name)):
                raise ToolError(
                    f"Server '{server_name}' authorizes in a browser on the combiner host "
                    "(oauth prompt 'browser'); combiner__enable_server starts that flow"
                )
            # Auth-failed (or never connected): run the flow so it publishes a
            # fresh pending authorization — the same flow a routed call runs.
            if conn_manager.is_auth_failed(server_name):
                await conn_manager.reauthorize(server_name)
            else:
                await conn_manager.connect(config, server_name, srv)
            pending = authprompt.pending_for(server_name)
        if pending is None:
            if conn_manager.is_connected(server_name):
                return f"Server '{server_name}' is already authorized and connected."
            raise ToolError(
                f"Couldn't start authorization for '{server_name}' "
                f"(state: {conn_manager.lifecycle_state(server_name)}); see the combiner log"
            )
        from mcp_combiner import nvim_proxy

        raise authprompt.prompt_error(
            pending, _connection_of(ctx), nvim_proxy.token_for_session(ctx.session_id)
        )

    @combiner.tool()
    async def combiner__enable_server(server_name: str) -> str:
        """Enable a disabled MCP server and mount it on the combiner.

        This is also the manual retry path for servers that failed
        authentication at startup.  It resets any auth-failure flag
        and attempts a fresh connection.

        Args:
            server_name: Name of the server to enable.

        Returns:
            Status message.
        """
        if server_name not in config.servers:
            return f"Error: Server '{server_name}' not found"
        # An explicit global toggle: wins over the server's collections, and
        # outlives a reload / restart while the file's setting is unchanged.
        from mcp_combiner import toggles

        toggles.record_server(config, server_name, True)
        return await _start_server(server_name)

    async def _start_server(server_name: str) -> str:
        """Start and mount one server (combiner__enable_server without the
        explicit intent; what collection reconciling drives)."""
        if server_name not in config.servers:
            return f"Error: Server '{server_name}' not found"
        srv = config.servers[server_name]

        # Allow re-enable even if not disabled (manual retry for auth-failed).
        srv.disabled = False

        # Reset auth-failure so ConnectionManager will attempt reconnect.
        if conn_manager.is_auth_failed(server_name):
            conn_manager.reset_auth_failure(server_name)

        try:
            from mcp_combiner.proxyfactory import _create_server_proxy
            from mcp_combiner.toolcache import (
                invalidate_tool_cache,
                prime_server_tools,
            )

            # Start the backing sharedserver first (use + health-poll), so the
            # connection below has something to reach. No-op for non-sharedserver
            # servers or ones already up. "Enabled" is the start trigger.
            await proc_manager.ensure_started(server_name)

            from mcp_combiner import upstream_era

            await upstream_era.resolve(server_name, srv)
            # Open persistent connection for HTTP/SSE servers
            if conn_manager.is_http_server(srv):
                if conn_manager.has_connection(server_name):
                    # Already registered — just reconnect
                    await conn_manager.connect(config, server_name, srv)
                else:
                    conn_manager.register(config, server_name, srv)
                    await conn_manager.connect(config, server_name, srv)

            proxy = _create_server_proxy(config, server_name, srv)
            mount_server_provider(combiner, proxy, server_name)
            # Announce only once the server can list tools — never proactively.
            # HTTP: connect() above already fired on_tools_ready (or the monitor
            # will once it reconnects). Stdio/sharedserver: invoke the server's
            # tools/list; the prime stores the slice and broadcasts on answer.
            if conn_manager.is_http_server(srv):
                invalidate_tool_cache()
            else:
                await prime_server_tools(combiner, server_name)
            logger.info("Dynamically mounted server: %s", server_name)
            return f"Server '{server_name}' enabled and mounted"
        except Exception as e:
            logger.exception("Failed to mount server '%s' on enable", server_name)
            return f"Server '{server_name}' enabled but failed to mount: {e}"

    @combiner.tool()
    async def combiner__disable_server(server_name: str) -> str:
        """Disable an MCP server and unmount it from the combiner.

        Args:
            server_name: Name of the server to disable.

        Returns:
            Status message.
        """
        if server_name not in config.servers:
            return f"Error: Server '{server_name}' not found"
        # An explicit global toggle: no chat's collections bring it back.
        from mcp_combiner import toggles

        toggles.record_server(config, server_name, False)
        return await _stop_server(server_name)

    async def _stop_server(server_name: str) -> str:
        """Stop and unmount one server (combiner__disable_server without the
        explicit intent)."""
        if server_name not in config.servers:
            return f"Error: Server '{server_name}' not found"
        srv = config.servers[server_name]
        if srv.disabled:
            return f"Server '{server_name}' is already disabled"

        srv.disabled = True

        # Close persistent connection first (before removing providers)
        if conn_manager.has_connection(server_name):
            await conn_manager.disconnect(server_name)

        # Drop our reference on the backing sharedserver (unuse). It stops after
        # its grace period if no other client still references it. No-op for
        # non-sharedserver servers.
        await proc_manager.ensure_stopped(server_name)
        from mcp_combiner import upstream_clients

        await upstream_clients.close_server(server_name)

        # Remove the providers this server's mount added (tracked by identity
        # in the mount registry — see mcp_combiner.mounts).
        from mcp_combiner.isolated import REGISTRY as isolated_registry

        removed = 0
        unmount_error: str | None = None
        try:
            from mcp_combiner.toolcache import invalidate_tool_cache

            removed = drop_server_providers(combiner, server_name)
            invalidate_tool_cache()
        except Exception as e:
            logger.exception("Failed to unmount server '%s' on disable", server_name)
            unmount_error = str(e)
        finally:
            # Evict ALWAYS runs — even when provider dropping failed — so
            # per-chat children never outlive a disabled server. Sits AFTER
            # the provider drop (ordering parity with restart_server/_unmount: a
            # call in flight through the old proxy cannot re-register a stale
            # entry after evict).
            evicted_sessions = await isolated_registry.evict_server(server_name)
            logger.info("Removed %d provider(s) for server '%s'", removed, server_name)
            if evicted_sessions:
                logger.info(
                    "disable: dropped %d isolated session(s)/process(es) for '%s'",
                    evicted_sessions,
                    server_name,
                )

        if unmount_error:
            return f"Server '{server_name}' disabled but failed to unmount: {unmount_error}"
        if removed > 0:
            return f"Server '{server_name}' disabled and unmounted ({removed} provider(s) removed)"
        else:
            return (
                f"Server '{server_name}' disabled (no active providers found to remove — "
                "it may not have been mounted)"
            )

    async def _unmount_server(server_name: str) -> None:
        """Tear down a server's connection, backing process, and providers.

        Mirrors combiner__disable_server's teardown order (providers dropped
        first, isolated state evicted after) but does not touch the
        ``disabled`` flag — the caller decides whether the server stays gone
        (removed) or is re-mounted with a fresh definition (changed).
        """
        if conn_manager.has_connection(server_name):
            await conn_manager.disconnect(server_name)
        await proc_manager.ensure_stopped(server_name)
        from mcp_combiner import upstream_clients

        await upstream_clients.close_server(server_name)
        drop_server_providers(combiner, server_name)
        # Per-chat isolated sessions/processes die AFTER the provider drop
        # (same ordering rationale as disable/restart: a call still in flight
        # through the old proxy cannot re-register a stale entry after evict).
        # Applies to both disable and reload: a re-enabled or remounted server
        # must hand chats FRESH children, never an old definition's.
        from mcp_combiner.isolated import REGISTRY as isolated_registry

        evicted = await isolated_registry.evict_server(server_name)
        if evicted:
            logger.info(
                "unmount: dropped %d isolated session(s)/process(es) for '%s'",
                evicted,
                server_name,
            )

    async def _mount_server(server_name: str, srv: ServerConfig) -> FastMCP:
        """Start, connect, and mount a server. Mirrors combiner__enable_server.

        Priming (tools/list → ready) is the caller's job, via
        prime_server_tools — see combiner__restart_server's tools-ready gate.
        """
        from mcp_combiner.proxyfactory import _create_server_proxy

        await proc_manager.ensure_started(server_name)
        from mcp_combiner import upstream_era

        await upstream_era.resolve(server_name, srv)
        if conn_manager.is_http_server(srv):
            if conn_manager.is_auth_failed(server_name):
                conn_manager.reset_auth_failure(server_name)
            if not conn_manager.has_connection(server_name):
                conn_manager.register(config, server_name, srv)
            await conn_manager.connect(config, server_name, srv)
        proxy = _create_server_proxy(config, server_name, srv)
        mount_server_provider(combiner, proxy, server_name)
        return proxy

    async def restart_server(server_name: str) -> str:
        """The restart routine: combiner__restart_server, and the connection
        monitor's automatic restarts (RUNTIME.restart_server) — one path, so a
        manual and an automatic restart can't drift apart."""
        if server_name not in config.servers:
            return f"Error: Server '{server_name}' not found"
        srv = config.servers[server_name]
        if srv.disabled:
            return (
                f"Server '{server_name}' is disabled — use combiner__enable_server "
                "to bring it up instead of restarting"
            )

        from mcp_combiner.toolcache import (
            PrimeOutcome,
            clear_tool_cache,
            invalidate_tool_cache,
            prime_server_tools,
        )

        # 1. Tear down the combiner-side connection + mounted providers. We do NOT
        #    call proc_manager.ensure_stopped here — that decrements the refcount
        #    (grace-period reattach). The hard process stop happens in step 2.
        if conn_manager.is_http_server(srv) and conn_manager.has_connection(server_name):
            try:
                await conn_manager.disconnect(server_name)
            except Exception:
                logger.exception("restart: failed to disconnect '%s'", server_name)
        removed = drop_server_providers(combiner, server_name)
        if removed == 0:
            # An enabled server should have been mounted; removing nothing means
            # the mount bookkeeping diverged from reality — exactly the asymmetry
            # that let stale providers shadow the remount unnoticed.
            logger.warning(
                "restart: dropped 0 providers for enabled server '%s' — "
                "mount bookkeeping may have diverged",
                server_name,
            )
        # Evict this server's isolated per-chat sessions (live and parked):
        # their upstream session ids die with the process, and a cached client
        # bound to a dead id would error on every call instead of opening a
        # clean fresh session. A server restart is an intentional state reset.
        try:
            from mcp_combiner import resetnotice
        except ImportError as e:
            raise ToolError(f"restart '{server_name}': {e}{stale_install_note(e)}") from e
        from mcp_combiner.isolated import REGISTRY as isolated_registry

        resetnotice.record_all(server_name, isolated_registry.tokens_for(server_name))
        evicted_chats = await isolated_registry.evict_server(server_name)
        if evicted_chats:
            logger.info(
                "restart: reset %d isolated per-chat session(s) for '%s'",
                evicted_chats,
                server_name,
            )

        # 2. Hard-restart the backing process (no-op for non-sharedserver servers).
        restarted_proc = False
        try:
            restarted_proc = await proc_manager.restart(server_name)
        except Exception as e:
            logger.exception("restart: failed to restart backing process for '%s'", server_name)
            return f"Server '{server_name}': failed to restart backing process: {e}"

        # 3. Re-establish the connection and remount the proxy. A restart is
        #    unified with any reconnect: we do NOT evict the pre-restart slice.
        #    The grace window keeps serving the last-known tools during the
        #    re-prime (no mid-restart flicker); the fresh set is published only
        #    once the server is tools-ready (below), which swaps it in. If the
        #    tool set changed, tools-ready carries the new set.
        srv_now = config.servers.get(server_name)
        if srv_now is None or srv_now.disabled:
            # A disable raced the restart: the caller's LAST intent is
            # "disabled" — remounting now would resurrect a disabled server.
            # The backing teardown already happened in step 1, and the
            # restart above honoured the disable too (see
            # BackingManagerBase.restart's stop-after-launch handling).
            logger.info(
                "restart: '%s' disabled or removed mid-restart — remount skipped", server_name
            )
            return f"Server '{server_name}' disabled or removed mid-restart — remount skipped."
        try:
            await _mount_server(server_name, srv_now)
        except Exception as e:
            # The remount itself blew up — make sure no half-mounted, dead proxy
            # is left advertising tools, then notify clients to drop them.
            drop_server_providers(combiner, server_name)
            invalidate_tool_cache()
            logger.exception("restart: failed to remount '%s'", server_name)
            return f"Server '{server_name}': backing process restarted but remount failed: {e}"

        # 4. Announce the refreshed tool list — but ONLY once the restarted server
        #    can actually list its (possibly changed) tools. We never assume a
        #    freshly mounted proxy is "ready".
        if conn_manager.is_http_server(srv_now):
            # HTTP has a connection lifecycle + health-check monitor, so we NEVER
            # proactively broadcast on mere is_connected (connected != tools-ready).
            # _mount_server's connect() re-primed tools/list and fired
            # on_tools_ready → invalidate the moment the session came up ready; the
            # monitor re-primes a still-warming or reconnecting upstream until it
            # reaches ready and fires it. Here we only clear the local cache.
            clear_tool_cache()
            ready_note = (
                ""
                if conn_manager.is_connected(server_name)
                else "; upstream still reconnecting — tools appear once it is live"
            )
        else:
            # Stdio/sharedserver has NO connection monitor, so there is no
            # corrective re-notification. Do not assume it is ready: clear
            # silently, then invoke the remounted server's tools/list — the prime
            # stores the slice and broadcasts (invalidate) ONLY once it answers,
            # the started → ready gate. A proactive invalidate here would race
            # the respawn and re-list the stale/empty set (issue: restart not
            # surfacing new tools).
            clear_tool_cache()
            outcome = await prime_server_tools(combiner, server_name)
            if outcome is PrimeOutcome.READY:
                ready_note = ""
            elif outcome is PrimeOutcome.EMPTY:
                ready_note = (
                    "; server answers but lists no tools yet — they appear "
                    "(and are announced) once its registry is live"
                )
            else:
                ready_note = "; server not yet listable — tools appear once it is live"

        proc_note = "process restarted" if restarted_proc else "connection re-opened"
        # Make the state reset legible: the LLM may hold references (document
        # ids, kernels) into per-chat sessions that just died with the server.
        reset_note = (
            f"; {evicted_chats} isolated per-chat session(s) were reset — "
            "server-side per-chat state is gone, fresh sessions open on next use"
            if evicted_chats
            else ""
        )
        summary = (
            f"Server '{server_name}' restarted ({proc_note}; "
            f"{removed} provider(s) replaced){reset_note}{ready_note}"
        )
        logger.info(summary)
        return summary

    RUNTIME.restart_server = restart_server
    RUNTIME.start_server = _start_server
    RUNTIME.stop_server = _stop_server

    async def _set_collection(name: str, on: bool) -> str:
        """Turn collection *name* on or off for the whole combiner, then start
        or stop servers to match (chatcollections.reconcile: on-wins across
        collections, and chats that turned it on keep theirs). Resets its
        servers' explicit global toggles. Kept across a reload or a restart
        unless the file changes this collection's ``enabled`` (toggles)."""
        from mcp_combiner import chatcollections, toggles

        collection = config.collections.get(name)
        if collection is None:
            known = ", ".join(sorted(config.collections)) or "none"
            return f"Error: collection '{name}' isn't loaded here (loaded: {known})"
        toggles.record_collection(config, name, on)
        config.collections[name] = collection.model_copy(update={"enabled": on})
        for srv_name, srv in config.servers.items():
            if name in srv.collections:
                toggles.forget_server(srv_name)
        outcome = await chatcollections.reconcile()
        summary = f"Collection '{name}' {'on' if on else 'off'}; {outcome.describe()}."
        logger.info(summary)
        return summary

    @combiner.tool()
    async def combiner__enable_collection(collection: str) -> str:
        """Turn a server collection on for every chat: start its servers.

        A collection is a named group of servers from the config's ``collections``.
        A server runs while ANY of its collections is on. The change outlives a
        config reload and a restart unless the config file changes this
        collection's ``enabled``. To turn one on for the current chat only,
        use combiner__session_enable_collection.

        Args:
            collection: the collection's name (see combiner__collections).
        """
        return await _set_collection(collection, True)

    @combiner.tool()
    async def combiner__disable_collection(collection: str) -> str:
        """Turn a server collection off for every chat: stop its servers,
        except those another collection that's on (or a chat that turned this
        one on for itself) still needs.

        Args:
            collection: the collection's name (see combiner__collections).
        """
        return await _set_collection(collection, False)

    @combiner.tool()
    async def combiner__server_instructions(
        server_name: str, ctx: Context, chat_id: str | None = None
    ) -> str:
        """Read an upstream server's own instructions: the guidance it sends MCP
        clients when they connect (how to use its tools, required call order,
        conventions). The combiner doesn't load these into every chat — fetch
        them for a server you're about to use when its tools need context.

        Args:
            server_name: the server (the `<server>` prefix of its tools).
            chat_id: Optional chat identifier when the calling session has no
                     token binding of its own.
        """
        from mcp_combiner import instructions

        if server_name not in config.servers:
            known = ", ".join(sorted(config.servers)) or "none"
            return f"Error: server '{server_name}' isn't configured (configured: {known})"
        from mcp_combiner import chatcollections

        sessions = RUNTIME.sessions
        ref = sessions.chat_ref(ctx.session_id, chat_id)
        off = sessions.blocked_of(ref) | chatcollections.hidden_for(
            config, sessions.collections_of(ref), sessions.forced_of(ref)
        )
        if server_name in off:
            return (
                f"Server '{server_name}' is off for this chat; turn it on "
                "(combiner__session_enable_server) to use it."
            )
        if config.servers[server_name].disabled:
            return f"Server '{server_name}' is disabled; combiner__enable_server turns it on."
        text = instructions.get(server_name)
        if text is None:
            return (
                f"Server '{server_name}' hasn't connected yet, so its instructions "
                "aren't known; try again once it is ready (combiner__status)."
            )
        if not text:
            return (
                f"Server '{server_name}' sends no instructions; "
                "its tool descriptions are all it provides."
            )
        return f"Instructions from '{server_name}':\n\n{text}"

    @combiner.tool()
    async def combiner__collections(ctx: Context, chat_id: str | None = None) -> str:
        """List the server collections loaded on this machine: whether each is
        on for the combiner and for this chat, and its servers (whether each is
        running, and whether this chat sees it).

        Args:
            chat_id: Optional chat identifier when the calling session has no
                     token binding of its own.
        """
        import json

        from mcp_combiner import chatcollections

        ref = RUNTIME.sessions.chat_ref(ctx.session_id, chat_id)
        state = RUNTIME.sessions.collections_of(ref)
        visible = chatcollections.visibility(config, ref)
        return json.dumps(
            {
                name: {
                    "enabled": collection.enabled,
                    "this_chat": state.get(name, collection.enabled),
                    "this_chat_set": name in state,
                    "servers": {
                        srv_name: {
                            "running": not srv.disabled,
                            "this_chat": visible.get(srv_name, False),
                        }
                        for srv_name, srv in sorted(config.servers.items())
                        if name in srv.collections
                    },
                }
                for name, collection in sorted(config.collections.items())
            }
        )

    async def _set_chat_collection(
        ctx: Context, chat_id: str | None, name: str, on: bool | None
    ) -> str:
        """Turn collection *name* on/off for one chat (``None``: follow the
        global state again), start/stop servers to match, refresh the chat."""
        import json

        from mcp_combiner import chatcollections

        if name not in config.collections:
            known = ", ".join(sorted(config.collections)) or "none"
            return f"Error: collection '{name}' isn't loaded here (loaded: {known})"
        ref = RUNTIME.sessions.chat_ref(ctx.session_id, chat_id)
        if ref is None:
            return "Error: no chat to apply this to (no session or chat_id)"
        RUNTIME.sessions.set_collection(ref, name, on)
        outcome = await chatcollections.reconcile()
        await _refresh_chat(ctx, chat_id, ref)
        state = RUNTIME.sessions.collections_of(ref)
        action = {True: "on", False: "off", None: "follows the combiner"}[on]
        logger.info("Chat %s: collection '%s' %s; %s", ref[1], name, action, outcome.describe())
        return json.dumps(
            {
                "chat": ref[1],
                "collection": name,
                "this_chat": state.get(name, config.collections[name].enabled),
                "this_chat_set": name in state,
                "servers": {
                    srv: seen
                    for srv, seen in chatcollections.visibility(config, ref).items()
                    if name in config.servers[srv].collections
                },
                "started": outcome.started,
                "stopped": outcome.stopped,
                "failed": outcome.failed,
            }
        )

    async def _refresh_chat(ctx: Context, chat_id: str | None, ref: Any) -> None:
        """Tell a chat its tool list changed (its own session directly; a
        token's 2026 listen streams through the hub)."""
        from mcp_combiner import nvim_proxy
        from mcp_combiner.toolcache import notify_chat_tools_changed

        if not chat_id or chat_id == nvim_proxy.token_for_session(ctx.session_id):
            try:
                await ctx.session.send_tool_list_changed()
            except Exception:
                logger.debug("Failed to notify session of tool list change", exc_info=True)
        if ref is not None and ref[0]:
            await notify_chat_tools_changed(ref[1])

    @combiner.tool()
    async def combiner__session_enable_collection(
        collection: str, ctx: Context, chat_id: str | None = None
    ) -> str:
        """Turn a server collection on for the current chat only.

        Its servers appear in this chat; ones that weren't running start, and
        other chats don't see them unless the collection is on for them too.
        Lasts for the chat (a tokened chat keeps it across reconnects and
        combiner restarts). See combiner__collections.

        Args:
            collection: the collection's name.
            chat_id: Optional chat identifier when the calling session has no
                     token binding of its own.
        """
        return await _set_chat_collection(ctx, chat_id, collection, True)

    @combiner.tool()
    async def combiner__session_disable_collection(
        collection: str, ctx: Context, chat_id: str | None = None
    ) -> str:
        """Turn a server collection off for the current chat only: its servers
        disappear from this chat (unless another collection that's on for it
        includes them, or the chat turned the server on itself).

        Args:
            collection: the collection's name.
            chat_id: Optional chat identifier when the calling session has no
                     token binding of its own.
        """
        return await _set_chat_collection(ctx, chat_id, collection, False)

    @combiner.tool()
    async def combiner__session_reset_collection(
        collection: str, ctx: Context, chat_id: str | None = None
    ) -> str:
        """Make a collection follow the combiner's setting again in the current
        chat (undo session_enable/disable_collection).

        Args:
            collection: the collection's name.
            chat_id: Optional chat identifier when the calling session has no
                     token binding of its own.
        """
        return await _set_chat_collection(ctx, chat_id, collection, None)

    @combiner.tool()
    async def combiner__restart_server(server_name: str) -> str:
        """Restart a single MCP server in place — ditch it and bring it back fresh.

        This is a true restart, not a refcount bounce: for sharedserver-backed
        servers the backing process is stopped (``sharedserver admin stop
        --force``: graceful SIGTERM, SIGKILL fallback) and respawned, rather than
        merely re-attaching to the same still-running process within its grace
        period. For HTTP/SSE servers the persistent upstream connection is torn
        down and re-opened; for plain stdio servers the FastMCP proxy is dropped
        and recreated. Other servers are left untouched.

        Use this when one server is wedged (hung, stale auth, crashed subprocess)
        and you want to kick just that one without restarting the whole combiner.

        Note: stopping a sharedserver-backed process clears its shared state, so
        any *other* clients attached to the same shared server will also see it
        bounce — that is inherent to a real restart.

        Args:
            server_name: Name of the server to restart.

        Returns:
            Status message.
        """
        return await restart_server(server_name)

    @combiner.tool()
    async def combiner__reload_config() -> str:
        """Re-read the config file and apply server changes without a restart.

        Diffs the on-disk config against the running config and applies the
        minimum work: servers added to the file are mounted (if enabled),
        removed servers are unmounted, and servers whose definition changed
        (including a toggled ``disabled`` flag) are remounted. Servers that are
        byte-for-byte unchanged keep their existing connection untouched.

        Reloads ``servers``, ``sharedServers``, ``externalServers``, ``oauth``,
        ``collections``, ``sampling`` and ``projectFiles`` from disk by mutating
        the live config object in place, so all holders (tool filter, health
        endpoint, meta-tools, the sampling gate) see the new values.
        ``clientProtocol`` needs a restart; a change is reported.

        Returns:
            A summary of what changed.
        """
        from mcp_combiner.toolcache import invalidate_tool_cache, prime_server_tools

        try:
            new_cfg = CombinerConfig.load(config.config_path)
        except Exception as e:
            logger.exception("reload_config: failed to read %s", config.config_path)
            return f"Error: failed to read config '{config.config_path}': {e}"

        # Global toggles and chats' own collection choices carry over unless
        # the file changed that collection's / server's own setting (toggles);
        # a server only chats want is then "unchanged" rather than torn down
        # and brought back.
        from mcp_combiner import chatcollections, toggles

        toggle_notes = toggles.carry_over(toggles.file_collections(config), new_cfg)
        chatcollections.apply(new_cfg)

        old_servers = dict(config.servers)
        new_servers = new_cfg.servers

        added = set(new_servers) - set(old_servers)
        removed = set(old_servers) - set(new_servers)
        changed = {
            name
            for name in set(old_servers) & set(new_servers)
            if old_servers[name] != new_servers[name]
        }

        # Backing-entry diffs count as server changes too: rewriting the
        # sharedServers/externalServers entry a server references changes how
        # its backend runs (new launch argv, new stop) even though the server
        # block is byte-identical. Affected servers get the teardown/remount
        # treatment — _unmount_server stops the backing, _mount_server's
        # ensure_started relaunches with the new entry.
        for section, ref_field in (
            ("shared_servers", "shared_server"),
            ("external_servers", "external_server"),
        ):
            old_section = getattr(config, section)
            new_section = getattr(new_cfg, section)
            for entry_name in set(old_section) | set(new_section):
                if old_section.get(entry_name) == new_section.get(entry_name):
                    continue
                # Only servers present in BOTH configs can be "changed" —
                # removed/added servers are already covered by removed/added,
                # and scanning the union raised KeyError in the remount step
                # when a server and its backing entry were removed together.
                for srv_name in set(old_servers) & set(new_servers):
                    refs = (
                        getattr(old_servers[srv_name], ref_field),
                        getattr(new_servers[srv_name], ref_field),
                    )
                    if entry_name in refs:
                        changed.add(srv_name)

        # Combiner-wide settings read per request: applied in place now.
        # clientProtocol is wired into the protocol setup at startup, so a
        # change there is reported, not half-applied.
        # A toggle the file now overrides is a change worth reporting; a kept
        # one is only logged (toggles.carry_over).
        settings: list[str] = [n for n in toggle_notes if not n.startswith("kept ")]
        if new_cfg.sampling != config.sampling:
            config.sampling = new_cfg.sampling
            settings.append(f"sampling={new_cfg.sampling.to_dict()}")
        if new_cfg.project_files != config.project_files:
            config.project_files = new_cfg.project_files
            settings.append(f"projectFiles={list(new_cfg.project_files)}")
        if new_cfg.collections != config.collections:
            # Read per request (which chats see which servers): applied now,
            # even when no server starts or stops because of it.
            config.collections = new_cfg.collections
            settings.append(f"collections={sorted(new_cfg.collections)}")
        if new_cfg.client_protocol != config.client_protocol:
            settings.append(
                f"clientProtocol {new_cfg.client_protocol!r} needs a restart "
                f"(mcp-combiner restart); still {config.client_protocol!r}"
            )
        if settings:
            logger.info("reload_config: %s", "; ".join(settings))

        if not (added or removed or changed):
            if settings:
                from mcp_combiner import toolcache

                toolcache.notify_tool_list_changed()
                return "Config reloaded: " + "; ".join(settings)
            return "No config changes detected."

        # 1) Tear down removed + changed servers while the OLD config is still
        #    live, so sharedServer / connection lookups resolve correctly.
        for name in removed | changed:
            try:
                await _unmount_server(name)
            except Exception:
                logger.exception("reload_config: failed to unmount '%s'", name)

        # 2) Swap in the new config in place (same object — preserves all the
        #    references handed to meta-tools, the lifespan, /health, and the
        #    _combiner_config global used for tool filtering).
        config.servers = new_cfg.servers
        config.shared_servers = new_cfg.shared_servers
        config.external_servers = new_cfg.external_servers
        config.oauth = new_cfg.oauth
        config.collections = new_cfg.collections

        # 3) Mount added + changed servers that are enabled, now reading the
        #    fresh definitions from the swapped-in config.
        mounted: list[str] = []
        failed: list[str] = []
        for name in added | changed:
            srv = new_servers[name]
            if srv.disabled:
                continue
            try:
                await _mount_server(name, srv)
                # Announce only once the server can list tools, mirroring
                # combiner__enable_server. An HTTP server's connect() (inside
                # _mount_server) already fired on_tools_ready, but a stdio/
                # sharedserver upstream sits at "started" until it is primed —
                # without this its tools never transition to ready, so the
                # invalidate_tool_cache() broadcast below reaches clients before
                # the new tools exist and they never appear on reload.
                if not conn_manager.is_http_server(srv):
                    await prime_server_tools(combiner, name)
                mounted.append(name)
            except Exception as e:
                failed.append(f"{name} ({e})")
                logger.exception("reload_config: failed to mount '%s'", name)

        invalidate_tool_cache()

        parts = [
            f"added={sorted(added)}",
            f"removed={sorted(removed)}",
            f"changed={sorted(changed)}",
            f"mounted={sorted(mounted)}",
        ]
        if failed:
            parts.append(f"failed={failed}")
        parts.extend(settings)
        summary = "Config reloaded: " + ", ".join(parts)
        logger.info(summary)
        return summary

    @combiner.tool()
    async def combiner__session_disable_server(
        server_name: str, ctx: Context, chat_id: str | None = None
    ) -> str:
        """Disable an MCP server for the current session only.

        Unlike combiner__disable_server (which affects all sessions globally),
        this only hides the server's tools from the calling MCP client session.
        Other sessions are unaffected.  The change is automatically reverted
        when the session ends.

        Args:
            server_name: Name of the server to disable for this session.
            chat_id: Optional chat identifier for per-chat filtering when multiple
                     chats share a single MCP connection (e.g., HTTP adapter).

        Returns:
            JSON with session_id/chat_id and updated disabled_servers list.
        """
        if server_name not in config.servers:
            return f"Error: Server '{server_name}' not found"

        from mcp_combiner import nvim_proxy
        from mcp_combiner.runtime import RUNTIME

        # Storage resolves by identity strength: an explicit chat_id IS a
        # token (per the token-canonical decision), else the calling session's
        # own token (durable — survives reconnects and sanctioned restarts),
        # else the tokenless session-keyed store (dies with the session).
        token = chat_id or nvim_proxy.token_for_session(ctx.session_id)
        if token:
            RUNTIME.sessions.disable_token(token, server_name)
            snapshot = RUNTIME.sessions.token_snapshot(token)
        else:
            RUNTIME.sessions.disable(ctx.session_id, server_name)
            snapshot = RUNTIME.sessions.disabled_snapshot(ctx.session_id)
        # Off for this chat wins over an earlier explicit on; a server only
        # this chat wanted running stops.
        from mcp_combiner import chatcollections

        ref = RUNTIME.sessions.chat_ref(ctx.session_id, chat_id)
        if ref is not None:
            RUNTIME.sessions.set_forced(ref, server_name, False)
        await chatcollections.reconcile()

        # Notify the calling session so its tool list refreshes immediately
        # (a chat_id naming ANOTHER chat is enforced read-through on that
        # chat's next request; its refresh nudge is best-effort via REST).
        if not chat_id or token == nvim_proxy.token_for_session(ctx.session_id):
            try:
                await ctx.session.send_tool_list_changed()
            except Exception:
                logger.debug("Failed to notify session of tool list change", exc_info=True)
        if token:
            # 2026-era clients hear it on their listen streams (the named chat's
            # too, when chat_id names another one).
            from mcp_combiner.toolcache import notify_chat_tools_changed

            await notify_chat_tools_changed(token)

        logger.info(
            "Session %s (token %s): disabled server '%s'", ctx.session_id, token, server_name
        )

        import json

        return json.dumps(
            {
                "session_id": ctx.session_id,
                "token": token,
                "action": "disabled",
                "server": server_name,
                "disabled_servers": snapshot,
            }
        )

    @combiner.tool()
    async def combiner__session_enable_server(
        server_name: str, ctx: Context, chat_id: str | None = None
    ) -> str:
        """Re-enable an MCP server that was disabled for the current session.

        Reverses the effect of combiner__session_disable_server for the
        calling session.  Has no effect if the server was not session-disabled.

        Args:
            server_name: Name of the server to re-enable for this session.
            chat_id: Optional chat identifier for per-chat filtering when multiple
                     chats share a single MCP connection (e.g., HTTP adapter).

        Returns:
            JSON with session_id/chat_id and updated disabled_servers list.
        """
        if server_name not in config.servers:
            return f"Error: Server '{server_name}' not found"

        from mcp_combiner import nvim_proxy
        from mcp_combiner.runtime import RUNTIME

        # Same storage resolution as combiner__session_disable_server.
        token = chat_id or nvim_proxy.token_for_session(ctx.session_id)
        if token:
            blocked = RUNTIME.sessions.pending_token_filters.get(token, set())
        else:
            blocked = RUNTIME.sessions.disabled_for(ctx.session_id) or set()

        import json

        from mcp_combiner import chatcollections

        # A server the chat's collections hide is turned on for it explicitly
        # (a per-chat server toggle wins over the chat's collections).
        ref = RUNTIME.sessions.chat_ref(ctx.session_id, chat_id)
        hidden_by_collections = ref is not None and server_name in chatcollections.hidden_for(
            config, RUNTIME.sessions.collections_of(ref), RUNTIME.sessions.forced_of(ref)
        )
        if hidden_by_collections and ref is not None:
            RUNTIME.sessions.set_forced(ref, server_name, True)
            await chatcollections.reconcile()

        if server_name not in blocked and not hidden_by_collections:
            return json.dumps(
                {
                    "session_id": ctx.session_id,
                    "token": token,
                    "action": "no_change",
                    "server": server_name,
                    "message": f"Server '{server_name}' is not session-disabled",
                    "disabled_servers": sorted(blocked),
                }
            )

        if token:
            RUNTIME.sessions.enable_token(token, server_name)
            snapshot = RUNTIME.sessions.token_snapshot(token)
        else:
            RUNTIME.sessions.enable(ctx.session_id, server_name)
            snapshot = RUNTIME.sessions.disabled_snapshot(ctx.session_id)
        if server_name in blocked:
            await chatcollections.reconcile()

        # Notify the calling session so its tool list refreshes immediately.
        if not chat_id or token == nvim_proxy.token_for_session(ctx.session_id):
            try:
                await ctx.session.send_tool_list_changed()
            except Exception:
                logger.debug("Failed to notify session of tool list change", exc_info=True)
        if token:
            # 2026-era clients hear it on their listen streams (the named chat's
            # too, when chat_id names another one).
            from mcp_combiner.toolcache import notify_chat_tools_changed

            await notify_chat_tools_changed(token)

        logger.info(
            "Session %s (token %s): re-enabled server '%s'", ctx.session_id, token, server_name
        )

        return json.dumps(
            {
                "session_id": ctx.session_id,
                "token": token,
                "action": "enabled",
                "server": server_name,
                "disabled_servers": snapshot,
            }
        )

    @combiner.tool()
    async def combiner__session_status(ctx: Context, chat_id: str | None = None) -> str:
        """Get the session-disabled server list for the current MCP session.

        Args:
            chat_id: Optional chat identifier for per-chat filtering when multiple
                     chats share a single MCP connection (e.g., HTTP adapter).

        Returns a JSON object with:
          - session_id: the MCP session identifier (or chat_id if provided)
          - disabled_servers: list of server names disabled for this session

        Returns:
            JSON string with session status.
        """
        from mcp_combiner import nvim_proxy
        from mcp_combiner.runtime import RUNTIME

        # Same read-through as enforcement: token store when the caller (or
        # the named chat_id) is tokened, session store otherwise.
        token = chat_id or nvim_proxy.token_for_session(ctx.session_id)
        if token:
            blocked = RUNTIME.sessions.token_snapshot(token)
            hidden = RUNTIME.sessions.token_hidden_tools.get(token, set())
        else:
            blocked = RUNTIME.sessions.disabled_snapshot(ctx.session_id)
            hidden = RUNTIME.sessions.hidden_tools.get(ctx.session_id, set())

        import json

        from mcp_combiner import chatcollections

        ref = RUNTIME.sessions.chat_ref(ctx.session_id, chat_id)
        collections = RUNTIME.sessions.collections_of(ref)
        forced = RUNTIME.sessions.forced_of(ref)
        return json.dumps(
            {
                "session_id": ctx.session_id,
                "token": token,
                "disabled_servers": blocked,
                "hidden_tools": sorted(hidden),
                "collections": dict(sorted(collections.items())),
                "enabled_servers": sorted(forced),
                "hidden_by_collections": sorted(
                    chatcollections.hidden_for(config, collections, forced)
                ),
            }
        )

    async def _change_hidden(
        ctx: Context, chat_id: str | None, change: Callable[[set[str]], set[str]], action: str
    ) -> str:
        """Apply *change* to this chat's hidden-tool patterns (token store when
        tokened, else the session store), refresh its tool list, report."""
        from mcp_combiner import nvim_proxy
        from mcp_combiner.toolcache import notify_chat_tools_changed

        token = chat_id or nvim_proxy.token_for_session(ctx.session_id)
        sessions = RUNTIME.sessions
        store, key = (
            (sessions.token_hidden_tools, token)
            if token
            else (sessions.hidden_tools, ctx.session_id)
        )
        updated = change(set(store.get(key, set())))
        sessions.set_hidden(store, key, updated)
        if not chat_id or token == nvim_proxy.token_for_session(ctx.session_id):
            try:
                await ctx.session.send_tool_list_changed()
            except Exception:
                logger.debug("Failed to notify session of tool list change", exc_info=True)
        if token:
            await notify_chat_tools_changed(token)
        logger.info("Session %s (token %s): %s tools %s", ctx.session_id, token, action, updated)
        import json

        return json.dumps(
            {
                "session_id": ctx.session_id,
                "token": token,
                "action": action,
                "hidden_tools": sorted(updated),
            }
        )

    @combiner.tool()
    async def combiner__session_hide_tools(
        patterns: list[str], ctx: Context, chat_id: str | None = None
    ) -> str:
        """Hide tools from the current chat only, by name or glob pattern over
        the namespaced names (e.g. ``"svg-mcp_add_*"``, ``"github_delete_*"``).

        Hidden tools disappear from this chat's tool list and can't be called
        from it; other chats are unaffected. To hide a whole server, use
        combiner__session_disable_server instead.

        Args:
            patterns: tool names or fnmatch patterns to hide.
            chat_id: Optional chat identifier when the calling session has no
                     token binding of its own.

        Returns:
            JSON with the chat's hidden_tools patterns.
        """
        cleaned = {p.strip() for p in patterns if p.strip()}
        return await _change_hidden(ctx, chat_id, lambda cur: cur | cleaned, "hid")

    @combiner.tool()
    async def combiner__session_show_tools(
        ctx: Context, patterns: list[str] | None = None, chat_id: str | None = None
    ) -> str:
        """Show tools hidden from the current chat again.

        Args:
            patterns: the exact patterns to remove (as listed by
                      combiner__session_status); omit to show everything again.
            chat_id: Optional chat identifier when the calling session has no
                     token binding of its own.

        Returns:
            JSON with the chat's remaining hidden_tools patterns.
        """
        if patterns is None:
            return await _change_hidden(ctx, chat_id, lambda cur: set(), "showed all")
        removed = {p.strip() for p in patterns}
        return await _change_hidden(ctx, chat_id, lambda cur: cur - removed, "showed")

    @combiner.tool()
    async def combiner__ui_sessions(ctx: Context, chat_id: str | None = None) -> str:
        """List interactive-widget (mcp-app) sessions recorded for this chat.

        Args:
            chat_id: Optional chat identifier (grouping token) when the calling
                     session has no token binding of its own.

        Returns JSON with one entry per open widget session: the resource URI,
        idle seconds, whether the widget signalled complete, and per-bucket
        counts (messages / contexts / intents). Pair with combiner__ui_messages
        to read what the user actually did inside a widget.
        """
        from mcp_combiner import nvim_proxy
        from mcp_combiner.runtime import RUNTIME

        token = chat_id or nvim_proxy.token_for_session(ctx.session_id)
        host = RUNTIME.ui_host
        if host is None or not token:
            return json.dumps({"token": token, "open": 0, "sessions": []})
        return json.dumps({"token": token, **host.registry.summary(token)})

    @combiner.tool()
    async def combiner__ui_messages(
        ctx: Context, chat_id: str | None = None, resource: str | None = None
    ) -> str:
        """Read what the user did inside interactive widgets (mcp-app resources).

        Returns the facts widgets recorded for this chat, oldest first:
          - messages: widget prompts (questions asked) and notifications
          - contexts: update-model-context payloads the widget pushed
          - intents:  tool calls the widget made, with their results

        Args:
            chat_id: Optional chat identifier (grouping token) when the calling
                     session has no token binding of its own.
            resource: Optional resource URI filter — only sessions for that
                      widget (e.g. "ui://mock/widget").
        """
        from mcp_combiner import nvim_proxy
        from mcp_combiner.runtime import RUNTIME

        token = chat_id or nvim_proxy.token_for_session(ctx.session_id)
        host = RUNTIME.ui_host
        empty: dict[str, Any] = {"token": token, "messages": [], "contexts": [], "intents": []}
        if host is None or not token:
            return json.dumps(empty)
        sessions = host.registry.for_token(token)
        if resource is not None:
            sessions = [s for s in sessions if s.resource_uri == resource]
        out: dict[str, Any] = {"token": token, "messages": [], "contexts": [], "intents": []}
        for s in sessions:
            buckets = (
                ("messages", s.messages),
                ("contexts", s.contexts),
                ("intents", s.intents),
            )
            for bucket, entries in buckets:
                for entry in entries:
                    out[bucket].append({"resource": s.resource_uri, **entry})
        return json.dumps(out)
