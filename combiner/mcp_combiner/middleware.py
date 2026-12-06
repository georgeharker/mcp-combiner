"""ToolProcessingMiddleware — the combiner's request-path middleware.

Moved verbatim from server.py during the decomposition. Handles: active
session tracking (on_request), the cached/single-flight tools/list pipeline
with per-session filtering and the schema egress pass (on_list_tools), and
tool-call routing/error strategy incl. neovim virtual tools and lazy upstream
liveness bookkeeping (on_call_tool).
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Sequence
from typing import Any, ClassVar, TypeGuard, cast

import mcp.types as mt
from fastmcp.exceptions import FastMCPError, NotFoundError, PromptError, ResourceError, ToolError
from fastmcp.prompts.base import InputRequiredPromptResult, Prompt, PromptResult
from fastmcp.resources.base import InputRequiredResourceResult, Resource, ResourceResult
from fastmcp.resources.template import ResourceTemplate
from fastmcp.server.context import Context
from fastmcp.server.dependencies import get_http_headers
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.server.middleware.error_handling import ErrorHandlingMiddleware
from fastmcp.tools import Tool, ToolResult
from fastmcp.tools.base import InputRequiredToolResult
from mcp.server.connection import Connection
from mcp.shared.exceptions import MCPError, UrlElicitationRequiredError
from mcp.types import URL_ELICITATION_REQUIRED
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

from mcp_combiner import (
    asks,
    authprompt,
    fastvalidate,
    heldcalls,
    inflight,
    nvim_proxy,
    permissions,
)
from mcp_combiner.auth import clear_oauth_cache, is_stale_client_error
from mcp_combiner.connections import AuthenticationError
from mcp_combiner.isolated import TOKEN_HEADER
from mcp_combiner.runtime import (
    RUNTIME,
    downstream_connection,
    stale_install_note,
    tool_hidden,
)
from mcp_combiner.schemafix import _finalize_schemas, _sanitize_tools
from mcp_combiner.toolcache import (
    _filter_tools,
    _find_server_for_tool,
    _is_transport_dead,
    _merge_stale_server_tools,
    namespace_uri,
    un_namespace_uri,
)

logger = logging.getLogger("mcp-combiner")

# Whole-fetch bound for the single-flight owner (see ToolProcessingMiddleware.
# FETCH_TIMEOUT). Tunable via env.
try:
    _FETCH_TIMEOUT = float(os.environ["MCP_COMBINER_FETCH_TIMEOUT"])
except (KeyError, ValueError):
    _FETCH_TIMEOUT = 60.0  # seconds


def _is_uri(value: Any) -> TypeGuard[str]:
    """A protocol://… string that FastMCP's Namespace transform would rewrite."""
    return isinstance(value, str) and "://" in value


def _rewrite_app_meta(meta: dict[str, Any], server: str) -> dict[str, Any]:
    """Namespace the MCP-Apps UI-resource pointers inside a tool's ``_meta``.

    Returns a shallow-copied meta with the pointer(s) forward-namespaced, or the
    original object unchanged when there is nothing to rewrite.  Only rewrites
    ``protocol://``-shaped strings, via the same transform the mount applies to
    the resources themselves (``namespace_uri``), so the pointer and its target
    stay aligned.  Leaves ``_meta.ui.csp`` and everything else untouched.
    """
    new_meta: dict[str, Any] | None = None

    # MCP-Apps spec field: _meta.ui.resourceUri → the ui:// widget resource.
    ui = meta.get("ui")
    resource_uri = ui.get("resourceUri") if isinstance(ui, dict) else None
    if isinstance(ui, dict) and _is_uri(resource_uri):
        new_ui = dict(ui)
        new_ui["resourceUri"] = namespace_uri(resource_uri, server)
        new_meta = dict(meta)
        new_meta["ui"] = new_ui

    # OpenAI Apps SDK variant: _meta["openai/outputTemplate"].
    output_template = meta.get("openai/outputTemplate")
    if _is_uri(output_template):
        new_meta = new_meta if new_meta is not None else dict(meta)
        new_meta["openai/outputTemplate"] = namespace_uri(output_template, server)

    return new_meta if new_meta is not None else meta


def _namespace_app_meta(tools: Sequence[Tool]) -> list[Tool]:
    """Forward-namespace MCP-Apps UI-resource pointers in tool ``_meta``.

    FastMCP's ``Namespace`` transform rewrites resource URIs
    (``ui://svg-mcp/preview`` → ``ui://svg-mcp/svg-mcp/preview``) and tool
    *names*, but **not** the ``resourceUri`` string inside a tool's ``_meta.ui``
    — so the pointer and its target diverge and the host cannot resolve the
    widget.  This one-way rewrite realigns them.

    Applied at the ``on_list_tools`` egress over the cached (un-rewritten) base,
    so it lands exactly once per request — never write the rewritten meta back to
    the cache.  It must be one-shot rather than idempotent-by-detection: servers
    commonly self-namespace as ``ui://<server>/…``, so a rewritten pointer is
    indistinguishable from a raw one by inspection.

    Tools with no owning server (combiner meta-tools, virtual ``neovim_*``) or no
    dict ``_meta`` pass through untouched.
    """
    if RUNTIME.config is None:
        return list(tools)
    out: list[Tool] = []
    for t in tools:
        server, _ = _find_server_for_tool(str(t.name) if t.name else "")
        if server is None or not isinstance(t.meta, dict):
            out.append(t)
            continue
        new_meta = _rewrite_app_meta(t.meta, server)
        out.append(t if new_meta is t.meta else t.model_copy(update={"meta": new_meta}))
    return out


class ToolErrorPassthroughMiddleware(ErrorHandlingMiddleware):
    """fastmcp's ``ErrorHandlingMiddleware``, except fastmcp's own errors pass
    through untransformed.

    The base maps every non-MCP exception to an ``MCPError`` — including
    ``FastMCPError`` (``ToolError``, ``NotFoundError``). fastmcp 4's
    ``tools/call`` handler renders a ``FastMCPError`` as an ``isError`` tool
    result the model reads, but an ``MCPError`` goes out as a ``-32603`` wire
    error. So every tool-call failure ToolProcessingMiddleware reports (auth,
    rate limit, transport, validation, permission) must reach the handler as
    itself. (fastmcp 3's SDK rendered the transformed error as ``isError``
    anyway, with an "Internal error:" prefix.)
    """

    def _transform_error(self, error: Exception, context: MiddlewareContext[Any]) -> Exception:
        if isinstance(error, FastMCPError):
            return error
        return super()._transform_error(error, context)


class ToolProcessingMiddleware(Middleware):
    """Intercept tools/list with caching and sanitization.

    Caching: Tool lists are cached globally and only refreshed when:
    - Cache is empty (first request)
    - Cache was explicitly invalidated (server enable/disable)
    - Cache is older than 5 minutes (safety refresh)

    This dramatically improves tools/list performance by avoiding
    re-querying all upstream servers on every request.

    Sanitization: FastMCP ProxyTool objects can carry circular Python
    object references (especially from servers with $ref schemas like
    Todoist). Pydantic's ``model_dump()`` crashes with 'Circular
    reference detected (id repeated)'. We catch these and rebuild as
    clean FunctionTools.
    """

    CACHE_TTL = 300  # 5 minutes max cache age

    FETCH_TIMEOUT = _FETCH_TIMEOUT

    # Single-flight coalescing for concurrent cache misses.
    # When the cache is empty/stale and many sessions request tools/list at
    # once (e.g. after a tools_list_changed broadcast), only the first caller
    # issues the upstream fetch — every other caller awaits the same result.
    # Without this, N concurrent flows hit the same OAuth-backed Client and
    # race the SDK's auth-context lock.
    _inflight: ClassVar[asyncio.Future[list[Tool]] | None] = None
    _inflight_lock: ClassVar[asyncio.Lock] = asyncio.Lock()

    async def on_request(
        self,
        context: MiddlewareContext[mt.Request[Any, Any]],
        call_next: CallNext[mt.Request[Any, Any], Any],
    ) -> Any:
        """Track active sessions and notify session watches of new connections."""
        if context.fastmcp_context is not None:
            try:
                session = context.fastmcp_context.session
                sid = context.fastmcp_context.session_id
                connection = downstream_connection(session)
                is_new = connection is not None and RUNTIME.sessions.track(connection)

                # Build the session_id -> token reverse map used to route
                # neovim_* calls back to the editor that owns this chat.
                nvim_proxy.record_session_token(
                    sid, per_request=_is_2026_request(context.fastmcp_context)
                )
                # A chat that turned collections on is still here.
                RUNTIME.sessions.touch_chat(RUNTIME.sessions.chat_ref(sid))

                if is_new and connection is not None:
                    cp = connection.client_params
                    ci = cp.client_info if cp is not None else None
                    if _is_2026_request(context.fastmcp_context):
                        # Stateless: every request is its own session. Log the
                        # chat once (by its token, else its client), not each one.
                        key = _chat_token() or f"{ci.name if ci else '?'}"
                        if RUNTIME.sessions.first_sighting(f"chat2026:{key}"):
                            logger.info(
                                "New 2026-07-28 chat: token=%s client=%s version=%s",
                                _chat_token(),
                                ci.name if ci else None,
                                ci.version if ci else None,
                            )
                    else:
                        logger.info(
                            "New MCP session: id=%s client=%s version=%s",
                            sid,
                            ci.name if ci else None,
                            ci.version if ci else None,
                        )

            except (RuntimeError, AttributeError):
                pass  # Session not yet established
        return await call_next(context)

    async def on_initialize(
        self,
        context: MiddlewareContext[mt.InitializeRequest],
        call_next: CallNext[mt.InitializeRequest, mt.InitializeResult | None],
    ) -> mt.InitializeResult | None:
        """``clientProtocol: stateless``: the initialize handshake is refused."""
        from mcp_combiner.era import CLIENT_PROTOCOL_ENV, refuses_handshake

        if refuses_handshake():
            from mcp.shared.exceptions import MCPError
            from mcp_types import INVALID_REQUEST

            raise MCPError(
                code=INVALID_REQUEST,
                message=(
                    "this combiner speaks only the stateless MCP revision (2026-07-28); "
                    f"initialize is refused (clientProtocol / {CLIENT_PROTOCOL_ENV}: stateless)"
                ),
            )
        return await call_next(context)

    async def on_list_tools(
        self,
        context: MiddlewareContext[mt.ListToolsRequest],
        call_next: CallNext[mt.ListToolsRequest, Sequence[Tool]],
    ) -> Sequence[Tool]:
        now = time.time()
        cache_age = now - RUNTIME.tools.cache_time

        if RUNTIME.tools.cache is not None and cache_age < self.CACHE_TTL:
            logger.warning(
                "tools/list: CACHE HIT (%d tools, %.1fs old)",
                len(RUNTIME.tools.cache),
                cache_age,
            )
            base = self._apply_session_filter(context, RUNTIME.tools.cache)
            full = await nvim_proxy.append_nvim_tools(context, base, RUNTIME.sessions.disabled)
            return _finalize_schemas(_namespace_app_meta(_hide_for_chat(context, full)))

        tools = await self._fetch_or_join(context, call_next, cache_age)
        base = self._apply_session_filter(context, tools)
        full = await nvim_proxy.append_nvim_tools(context, base, RUNTIME.sessions.disabled)
        return _finalize_schemas(_namespace_app_meta(_hide_for_chat(context, full)))

    async def _fetch_or_join(
        self,
        context: MiddlewareContext[mt.ListToolsRequest],
        call_next: CallNext[mt.ListToolsRequest, Sequence[Tool]],
        cache_age: float,
    ) -> list[Tool]:
        """Single-flight cache fill. First caller fetches; others await its result.

        Both waits are bounded (FETCH_TIMEOUT):

        - The owner's aggregate fetch wraps fastmcp's no-timeout aggregation
          over every mounted provider. A wedged upstream (external combiner
          reset, half-dead persistent session) must not hold ONE session
          open forever; on timeout the owner falls back to the
          last-known-good cache exactly like _do_fetch's upstream-error path.
        - A joiner awaiting the owner's future gets the same bound; if the
          future is wedged (pre-bounded owner, or the owner's task was
          cancelled between fetch start and result) the joiner clears the
          slot and falls back to the stale cache, so the next fetch starts
          fresh instead of piling onto a dead future.
        """
        cls = type(self)

        async with cls._inflight_lock:
            fut = cls._inflight
            if fut is None or fut.done():
                fut = asyncio.get_running_loop().create_future()
                cls._inflight = fut
                is_owner = True
            else:
                is_owner = False

        if not is_owner:
            logger.debug("tools/list: joining in-flight fetch")
            return await self._join(cls, fut)

        if RUNTIME.tools.cache is None:
            # No prior cache (first fetch, or just invalidated). cache_age would
            # be a meaningless now-minus-epoch value here, so don't log it.
            logger.warning("tools/list: CACHE MISS - fetching fresh (no prior cache)")
        else:
            logger.warning("tools/list: CACHE MISS - fetching fresh (cache_age=%.1fs)", cache_age)
        try:
            try:
                tools = await asyncio.wait_for(
                    self._do_fetch(context, call_next), timeout=cls.FETCH_TIMEOUT
                )
            except asyncio.TimeoutError:
                logger.error(
                    "tools/list: aggregate fetch did not complete within %.0fs — servicing from "
                    "last-known-good tools; one upstream provider's listing is wedged or slow "
                    "(see the per-provider bound warnings above/below for the culprit)",
                    cls.FETCH_TIMEOUT,
                )
                # Same shape as _do_fetch's upstream-error path: serve the
                # last-known-good cache, or nothing if none exists.
                stale = RUNTIME.tools.cache
                tools = list(stale) if stale is not None else []
            fut.set_result(tools)
            return tools
        except BaseException as exc:
            # Owner died otherwise (cancellation, unexpected error): release
            # the joiners. Without this, joiners awaiting a future that will
            # never complete hang for as long as the process lives — the
            # downstream-tools/list-wedged-forever failure seen after the
            # 2026-10-20 combiner reset (see COMBINER-RESTART-BUG.md).
            if not fut.done():
                fut.set_exception(exc if isinstance(exc, Exception) else RuntimeError(exc))
            raise
        finally:
            async with cls._inflight_lock:
                if cls._inflight is fut:
                    cls._inflight = None

    async def _join(
        self, cls: type["ToolProcessingMiddleware"], fut: asyncio.Future[list[Tool]]
    ) -> list[Tool]:
        """Await another session's in-flight fetch, bounded, with a stale fallback."""
        try:
            return await asyncio.wait_for(asyncio.shield(fut), timeout=cls.FETCH_TIMEOUT)
        except (asyncio.TimeoutError, TimeoutError):
            # The owner is wedged or slow and the bound expired. Drop the
            # dead future from the slot (a still-running owner keeps ITS
            # result; whoever resolves first wins) and serve last-known-good.
            async with cls._inflight_lock:
                if cls._inflight is fut and not fut.done():
                    cls._inflight = None
            stale = RUNTIME.tools.cache
            if stale is not None:
                logger.warning(
                    "tools/list: joiner gave up on the in-flight fetch after %.0fs — "
                    "serving %d last-known-good tool(s)",
                    cls.FETCH_TIMEOUT,
                    len(stale),
                )
                return list(stale)
            raise TimeoutError(
                f"tools/list fetch did not complete within {cls.FETCH_TIMEOUT:.0f}s and no "
                "last-known-good list is available — retry shortly; the fetch path is "
                "bounded so this cannot persist"
            )

    async def _do_fetch(
        self,
        context: MiddlewareContext[mt.ListToolsRequest],
        call_next: CallNext[mt.ListToolsRequest, Sequence[Tool]],
    ) -> list[Tool]:
        """Fetch upstream, sanitize, filter, populate the global cache."""

        # Snapshot before listing: if anything clears the cache while we're
        # fetching (a prime confirming a just-warmed server, a config event),
        # this fetch's result predates that change and must not re-validate
        # the cache — see set_cache_if_current.
        generation = RUNTIME.tools.generation
        try:
            raw = list(await call_next(context))
        except Exception as e:
            logger.error("tools/list: upstream error, returning stale cache: %s", e)
            if RUNTIME.tools.cache is not None:
                return RUNTIME.tools.cache
            return []

        sanitized = _sanitize_tools(raw)

        # NB: schema_fixes + object-shape coercion are NOT applied here. They run
        # once at the on_list_tools egress (_finalize_schemas) over the COMPLETE
        # assembled list — upstream AND the appended neovim virtual tools — so no
        # tool source can bypass them. Only the circular-$ref rebuild (above) is
        # fetch-local, because it must guard what enters the cache.
        filtered = _filter_tools(sanitized)
        if len(filtered) < len(sanitized):
            logger.info(
                "tools/list: filtered %d -> %d tools based on tool_filter",
                len(sanitized),
                len(filtered),
            )

        # Re-inject last-known-good tools for servers that are only transiently
        # absent (mid-reconnect), so a peer server's reconnect can't blank them.
        # The reinjected slices were already sanitized + filtered when cached, so
        # they are appended after _filter_tools rather than run through it again.
        merged = _merge_stale_server_tools(filtered, time.time())

        if RUNTIME.tools.set_cache_if_current(merged, time.time(), generation):
            logger.info("tools/list: cached %d tools", len(merged))
        else:
            # Invalidated mid-fetch: serve this (pre-clear) result to our
            # caller but leave the cache cleared, so the sessions notified by
            # the invalidation re-fetch live truth instead of this snapshot.
            logger.info(
                "tools/list: cache invalidated mid-fetch — serving %d tools uncached",
                len(merged),
            )
        return merged

    @staticmethod
    def _apply_session_filter(
        context: MiddlewareContext[mt.ListToolsRequest],
        tools: list[Tool],
    ) -> list[Tool]:
        """Apply the per-session server blocklist."""
        if context.fastmcp_context is None:
            return tools
        try:
            sid = context.fastmcp_context.session_id
        except (RuntimeError, AttributeError):
            return tools

        blocked = RUNTIME.sessions.effective_disabled(sid)
        if not blocked:
            return tools

        out: list[Tool] = [
            t
            for t in tools
            if _find_server_for_tool(str(t.name) if t.name else "")[0] not in blocked
        ]
        if len(out) < len(tools):
            logger.debug(
                "tools/list: session filter removed %d tool(s) for blocked servers %s",
                len(tools) - len(out),
                blocked,
            )
        return out

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        """Route a tool call (:meth:`_call_tool`), translating for 2026 clients.

        A 2026-era request's ``requestState`` says which leg it continues
        (:func:`asks.classify`), decided once here. A ``-32042`` (a URL the
        user must open: an upstream's, or the combiner's own OAuth prompt) has
        no 2026 form, so it goes back as an ``InputRequiredResult`` with the
        URL; the retry (``redo:``) runs the call again, re-polling for up to
        :func:`asks.url_ask_wait` while the browser step is still running.
        """
        fctx = context.fastmcp_context
        if not _is_2026_request(fctx) or fctx is None:
            # fastmcp answers a 2026 upstream's questions inside the proxy via
            # the asks.front_* callbacks; a URL step that ran out of time there
            # reaches this client as -32042.
            try:
                return await self._call_tool(context, call_next, asks.Continuation("first"))
            except Exception:
                timed_out = asks.take_url_timeout(fctx)
                if timed_out is not None:
                    raise _for_client(timed_out, fctx) from None
                raise
            finally:
                asks.end_front(fctx)
        cont = asks.classify(fctx.request_state)
        server = _server_of_tool(str(context.message.name if context.message else ""))
        if cont.kind in ("up", "redo") and not cont.owned_by(server):
            raise ToolError(
                "This answer belongs to a different call and can't be used here. "
                "Call the tool again."
            )
        accepted = cont.kind == "redo" and _all_accepted(fctx.input_responses)
        if cont.kind == "redo" and not accepted:
            raise ToolError("The link wasn't opened. Call the tool again to be asked again.")
        loop = asyncio.get_running_loop()
        deadline: float | None = None
        delay = 0.5
        while True:
            try:
                return await self._call_tool(context, call_next, cont)
            except UrlElicitationRequiredError as e:
                if server is None:
                    raise
                if not accepted:
                    return InputRequiredToolResult(asks.url_asks(e, server))
                # The user opened the link; the step it starts isn't done yet.
                now = loop.time()
                if deadline is None:
                    deadline = now + asks.url_ask_wait()
                if now >= deadline:
                    raise ToolError(
                        "Still waiting for the step in the browser to finish. "
                        "Call the tool again once it is done."
                    ) from e
                await asyncio.sleep(min(delay, deadline - now))
                delay = min(delay * 2, 10.0)

    # -- per-chat availability beyond tools --------------------------------
    # A server off for a chat (per-chat disable, or a collection that is off)
    # hides its resources, templates and prompts too, and refuses reads/gets,
    # as for its tools. skill:// resources are resources, so a chat's skills
    # follow the same rule (and the skills extension, which lists through
    # here: mcp_combiner.skills_extension).
    # Known gap: a resource whose URI has no "scheme://" (e.g. "urn:x") isn't
    # namespaced by fastmcp, so it can't be traced to its server and stays
    # visible and readable in a chat where that server is off.

    async def on_list_resources(
        self,
        context: MiddlewareContext[mt.ListResourcesRequest],
        call_next: CallNext[mt.ListResourcesRequest, Sequence[Resource]],
    ) -> Sequence[Resource]:
        resources = await call_next(context)
        prefixes = requested_uri_prefixes(context.fastmcp_context)
        if prefixes:
            resources = [r for r in resources if str(r.uri).startswith(prefixes)]
        blocked = _blocked_servers(context)
        if not blocked:
            return resources
        return [r for r in resources if _server_of_uri(str(r.uri)) not in blocked]

    async def on_list_resource_templates(
        self,
        context: MiddlewareContext[mt.ListResourceTemplatesRequest],
        call_next: CallNext[mt.ListResourceTemplatesRequest, Sequence[ResourceTemplate]],
    ) -> Sequence[ResourceTemplate]:
        templates = await call_next(context)
        prefixes = requested_uri_prefixes(context.fastmcp_context)
        if prefixes:
            templates = [t for t in templates if str(t.uri_template).startswith(prefixes)]
        blocked = _blocked_servers(context)
        if not blocked:
            return templates
        return [t for t in templates if _server_of_uri(str(t.uri_template)) not in blocked]

    async def on_list_prompts(
        self,
        context: MiddlewareContext[mt.ListPromptsRequest],
        call_next: CallNext[mt.ListPromptsRequest, Sequence[Prompt]],
    ) -> Sequence[Prompt]:
        prompts = await call_next(context)
        blocked = _blocked_servers(context)
        if not blocked:
            return prompts
        return [p for p in prompts if _server_of_tool(str(p.name)) not in blocked]

    async def on_read_resource(
        self,
        context: MiddlewareContext[mt.ReadResourceRequestParams],
        call_next: CallNext[mt.ReadResourceRequestParams, ResourceResult],
    ) -> ResourceResult:
        """Bridge input asks across eras on resource reads (as for tools)."""
        uri = str(context.message.uri) if context.message else ""
        server = _server_of_uri(uri)
        if server is not None and server in _blocked_servers(context):
            raise NotFoundError(_unavailable_message(f"Resource '{uri}'", server, context))
        try:
            result: ResourceResult = await _bridge_asks(
                context, call_next, _server_of_uri(uri), InputRequiredResourceResult
            )
        except ToolError as e:
            raise ResourceError(str(e)) from e
        return result

    async def on_get_prompt(
        self,
        context: MiddlewareContext[mt.GetPromptRequestParams],
        call_next: CallNext[mt.GetPromptRequestParams, PromptResult],
    ) -> PromptResult:
        """Bridge input asks across eras on prompts (as for tools)."""
        name = str(context.message.name) if context.message else ""
        server = _server_of_tool(name)
        if server is not None and server in _blocked_servers(context):
            raise NotFoundError(_unavailable_message(f"Prompt '{name}'", server, context))
        try:
            result: PromptResult = await _bridge_asks(
                context, call_next, _server_of_tool(name), InputRequiredPromptResult
            )
        except ToolError as e:
            raise PromptError(str(e)) from e
        return result

    async def _call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
        cont: asks.Continuation,
    ) -> ToolResult:
        """Wrap tool calls with error handling for resilience.

        Error strategy:
        - NotFoundError (unknown/disabled tool): re-raised as a protocol error
          (-32002). This is a client mistake — the tool name is wrong or the
          server is disabled. The AI should not retry with the same name.
        - ToolError already raised upstream: re-raised unchanged so FastMCP
          converts it to CallToolResult(isError=True) correctly.
        - All other exceptions (connection, auth, rate-limit, etc.): wrapped
          as ToolError so FastMCP sets isError=True in the response. This is
          the correct MCP semantics: "the tool ran but something went wrong".
        """
        tool_name = context.message.name if context.message else "unknown"

        # Per-chat hidden tools: a tool hidden for this chat can't be called by
        # name either (it isn't listed to it).
        if context.fastmcp_context is not None:
            try:
                hidden = RUNTIME.sessions.effective_hidden(context.fastmcp_context.session_id)
            except (RuntimeError, AttributeError):
                hidden = set()
            if hidden and tool_hidden(str(tool_name), hidden):
                raise NotFoundError(
                    f"Tool '{tool_name}' is hidden for this chat. Use "
                    "combiner__session_show_tools to show it again."
                )

        # Virtual native server: intercept `neovim_*` and route over the
        # back-channel instead of the upstream proxy. These tools are never in
        # FastMCP's registry, so we must handle them before call_next.
        if nvim_proxy.is_nvim_tool(tool_name):
            return await nvim_proxy.call_nvim_tool(context, tool_name, RUNTIME.sessions.disabled)

        # Per-session blocklist check: if the calling session has disabled
        # the server that owns this tool, reject immediately.
        if context.fastmcp_context is not None:
            try:
                sid = context.fastmcp_context.session_id
                blocked = RUNTIME.sessions.effective_disabled(sid)
                if blocked:
                    sess_server, _ = _find_server_for_tool(str(tool_name))
                    if sess_server in blocked:
                        raise NotFoundError(_blocked_message(str(tool_name), sess_server, sid))
            except NotFoundError:
                raise
            except (RuntimeError, AttributeError):
                pass
        # Resolve the owning server once (longest prefix wins — disambiguates
        # names that are prefixes of each other) for failure/recovery bookkeeping
        # around the call result.
        call_server: str | None = None
        if RUNTIME.config:
            for sname in sorted(RUNTIME.config.servers, key=len, reverse=True):
                if tool_name.startswith(sname + "_"):
                    call_server = sname
                    break

        # A 2026-era retry continuing an earlier leg (cont, see on_call_tool):
        # a held call's retry resumes the upstream call already in flight; an
        # upstream ask's (up:) or a URL step's (redo:) runs the call again. The
        # first leg already passed the consent and validation gates; only a
        # redo re-checks a pending authorization (that is what it waits on).
        fctx = context.fastmcp_context
        era_2026 = _is_2026_request(fctx)
        request_state = fctx.request_state if fctx is not None and era_2026 else None
        resuming = cont.kind == "held"
        skip_gates = cont.skips_gates

        # A server waiting on an out-of-band OAuth authorization can't serve the
        # call: hand the caller the authorization link (-32042) before the
        # upstream is touched. An auth-failed one whose link expired re-runs its
        # flow first (a no-op for inline OAuth) — this has to happen here, not
        # on the call's failure: a server that never authorized has no listed
        # tools, so the call itself would fail as an unknown tool.
        if call_server and cont.kind not in ("held", "up"):
            pending = authprompt.pending_for(call_server)
            conns = RUNTIME.conn_manager
            if pending is None and conns is not None and conns.is_auth_failed(call_server):
                await conns.reauthorize(call_server)
                pending = authprompt.pending_for(call_server)
            if pending is not None:
                raise authprompt.prompt_error(
                    pending, _connection_of(context.fastmcp_context), _chat_token()
                )
            # A server that's running but not answering is never restarted
            # automatically: ask the user (restartprompt, decision 01M70HS1Q6).
            if conns is not None and conns.is_unresponsive(call_server):
                from mcp_combiner import restartprompt

                question = await restartprompt.gate(context.fastmcp_context, call_server)
                return InputRequiredToolResult(question)

        # Input schema gate: a call whose arguments don't match the schema the
        # client was shown fails here, before any permission prompt or
        # upstream round trip (validation.input, on by default).
        published = RUNTIME.tools.published(str(tool_name)) if call_server else None
        if published is not None and RUNTIME.input_validation and not skip_gates:
            arguments = context.message.arguments if context.message else None
            problem = fastvalidate.first_error(arguments or {}, published.parameters)
            if problem is not None:
                raise ToolError(f"Input validation error: {problem}")

        # Permission policy gate (tool CALLS only — never publication). Resolve
        # the effective allow/deny/elicit policy for the owning server; deny or a
        # declined elicitation short-circuits before the upstream ever runs.
        if (
            call_server
            and not skip_gates
            and RUNTIME.config is not None
            and context.fastmcp_context is not None
        ):
            policy = RUNTIME.config.effective_policy(call_server)
            if policy.is_active():
                local_name = str(tool_name)[len(call_server) + 1 :]
                ask = await permissions.enforce(
                    context.fastmcp_context, call_server, local_name, policy
                )
                if ask is not None:
                    # 2026-era consent ask: the call's result is the question;
                    # the client retries with the answer (upstream not called).
                    return InputRequiredToolResult(ask)

        if era_2026 and not resuming and call_server:
            # Only the upstream's own state goes upstream (never consent:/redo:).
            _forward_continuation(fctx, cont, call_server)
        try:
            if resuming and request_state is not None and fctx is not None:
                result = await heldcalls.resume(request_state, _chat_token(), fctx.input_responses)
            elif era_2026 and call_server and fctx is not None:
                # A handshake-era upstream may ask for input mid-call; hold the
                # call so the question can go back to this 2026-era client. A
                # 2026-era upstream's own ask passes through, its state wrapped.
                server = call_server
                # The call is recorded inside the held task, so build it here:
                # the held call is keyed by its tag (not just the request id).
                call = _call_of(context, server)

                async def _run_upstream() -> ToolResult:
                    return asks.wrap_upstream(
                        await _call_healing(context, call_next, server, call=call), server
                    )

                result = await heldcalls.start(
                    _run_upstream,
                    _chat_token(),
                    str(fctx.request_id),
                    call_tag=call.tag if call is not None else None,
                )
            else:
                result = await _call_healing(context, call_next, call_server)
                if fctx is not None and not era_2026:
                    # A 2026-era upstream asks by returning InputRequiredResult,
                    # which this handshake-era client can't take: ask it live.
                    result = await asks.drive_upstream_asks(
                        fctx, result, lambda: call_next(context), call_server
                    )
        except NotFoundError:
            # Protocol error — wrong tool name or server disabled. Re-raise
            # so the MCP layer returns a -32002 JSON-RPC error, not a tool result.
            raise
        except UrlElicitationRequiredError:
            raise  # a URL the user must open: -32042 (on_call_tool translates for 2026)
        except ToolError as e:
            # fastmcp masks an MCPError raised inside a tool as a ToolError; a
            # URL elicitation (combiner__authorize_server) must reach the client
            # as itself (-32042 + its elicitations), as the gate above sends it.
            url_required = _url_required_in(e)
            if url_required is not None:
                raise _for_client(url_required, context.fastmcp_context) from None
            # Already a proper tool error — re-raise unchanged, unless the
            # call's own 401 sent the server out-of-band: fastmcp's proxy wraps
            # the resulting closed upstream session as a ToolError, and the
            # caller needs the authorization link, not "Connection closed".
            pending = authprompt.pending_for(call_server) if call_server else None
            if pending is not None:
                raise authprompt.prompt_error(
                    pending, _connection_of(context.fastmcp_context), _chat_token()
                ) from e
            raise
        except AuthenticationError as e:
            # Auth-failed servers: convert to ToolError immediately.
            # This must NOT propagate as a generic exception — RetryMiddleware
            # would catch it and retry (creating new OAuth instances).
            # The server went out-of-band mid-call: hand over the link.
            pending = authprompt.pending_for(call_server) if call_server else None
            if pending is not None:
                raise authprompt.prompt_error(
                    pending, _connection_of(context.fastmcp_context), _chat_token()
                ) from e
            logger.warning("Tool '%s' blocked by auth failure: %s", tool_name, e)
            raise ToolError(
                f"Tool '{tool_name}' is unavailable — the server's authentication "
                f"failed. Use combiner__enable_server to retry authentication."
            ) from e
        except Exception as e:
            # An upstream's own -32042 arrives as a plain MCPError (code only).
            url_required = _url_required_in(e)
            if url_required is not None:
                raise _for_client(url_required, context.fastmcp_context) from None
            server_name = call_server
            error_str = str(e)

            # The call's own request hit an expired/revoked credential and the
            # OAuth flow went out-of-band: the upstream never ran it, so hand
            # the caller the authorization link rather than an opaque error.
            pending = authprompt.pending_for(server_name) if server_name else None
            if pending is not None:
                raise authprompt.prompt_error(
                    pending, _connection_of(context.fastmcp_context), _chat_token()
                ) from e

            # Check for rate limiting (429) — transient, caller should retry
            if (
                "429" in error_str
                or "too many requests" in error_str.lower()
                or "rate limit" in error_str.lower()
            ):
                logger.warning("Tool '%s' rate-limited (429): %s", tool_name, e)
                raise ToolError(
                    f"Tool '{tool_name}' is temporarily unavailable due to rate limiting "
                    f"(HTTP 429). Please wait a moment and retry."
                ) from e

            # Lazy liveness: a transport/process death (crashed stdio subprocess,
            # broken pipe, dropped connection) means the upstream isn't serving.
            # Record it (RUNTIME.tools.failed_servers) so /health and combiner__status show
            # the server as down — for stdio there is no connection lifecycle, so
            # this mark is the ONLY down signal; for HTTP we also downgrade out of
            # "ready". 429s are transient (handled above) and skipped here. The
            # mark is cleared on the next successful call (see the else branch).
            if server_name and (_is_transport_dead(e) or is_stale_client_error(e)):
                RUNTIME.tools.record_failure(server_name, f"{type(e).__name__}: {e}")
                if RUNTIME.conn_manager is not None:
                    RUNTIME.conn_manager.mark_tools_unready(server_name)

            # Check if this is a stale OAuth error — clear cache so next
            # attempt triggers fresh authentication
            if server_name and is_stale_client_error(e):
                logger.warning(
                    "Tool '%s' failed with stale OAuth error, clearing cache for '%s': %s",
                    tool_name,
                    server_name,
                    e,
                )
                from mcp_combiner.config import OAuthConfig

                token_dir = OAuthConfig().token_dir_path
                clear_oauth_cache(server_name, token_dir)
                RUNTIME.tools.record_failure(server_name, f"OAuth error: {e}")

            logger.error("Tool '%s' failed: %s", tool_name, e)
            raise ToolError(f"Error calling tool '{tool_name}': {e}") from e
        else:
            if isinstance(result, InputRequiredToolResult):
                # The held upstream asked for input: the question is this
                # leg's result; post-processing runs on the leg that completes.
                return result

            # Output schema gate (validation.output, off by default — fastmcp
            # relays results and the end client validates what it consumes).
            if published is not None and RUNTIME.output_validation:
                _check_output(published, result)

            # Success proves the server is alive again — clear any stale failure
            # mark so /health and combiner__status flip it back to ready. For a
            # crashed stdio server this is the recovery signal (a fresh subprocess
            # answered); for HTTP the reconnect monitor already restored it.
            if call_server and RUNTIME.tools.clear_failure(call_server):
                logger.info("Server '%s' recovered on a successful call", call_server)

            # Stage 2 — interactive resource hold: a result referencing a ui://
            # resource means the upstream wants its output rendered as a widget.
            # The holder keeps the call in flight while the user interacts,
            # then folds the recorded widget state into the returned result.
            # Meta-tools and nvim tools never reference widgets — skip them.
            if (
                RUNTIME.ui_host is not None
                and RUNTIME.combiner is not None
                and context.fastmcp_context is not None
                and not str(tool_name).startswith("combiner__")
            ):
                from mcp_combiner.ui_host.holder import extract_ui_uri, hold_for_widget

                token = nvim_proxy.token_for_session(context.fastmcp_context.session_id)
                if token:
                    # Widget association: the result's own meta first, then the
                    # TOOL-DEFINITION binding (meta.ui.resourceUri on the tool —
                    # the mcp-app contract: every result of a widget-bound tool
                    # renders into its widget).
                    uri = extract_ui_uri(result)
                    if not uri:
                        try:
                            tool = await RUNTIME.combiner.get_tool(str(tool_name))
                            tmeta = getattr(tool, "meta", None) or {}
                            tui = tmeta.get("ui") if isinstance(tmeta, dict) else None
                            if isinstance(tui, dict) and isinstance(tui.get("resourceUri"), str):
                                uri = tui["resourceUri"]
                        except Exception:  # noqa: BLE001 — lookup failures never fail the call
                            pass
                    # Normalize to the NAMESPACED form the browser uses: the
                    # stored tool meta carries the upstream uri, but resources/
                    # list (and therefore every widget URL) serves the
                    # server-namespaced one. A form mismatch silently splits the
                    # session in two — the hold publishes to one, the widget
                    # listens on the other, and the widget spins forever.
                    if (
                        uri
                        and call_server
                        and not uri.startswith(f"ui://{call_server}/{call_server}/")
                    ):
                        from mcp_combiner.toolcache import namespace_uri

                        uri = namespace_uri(uri, call_server)
                    # Per-call hold budget: the LLM may override the host default via a
                    # ``hold_timeout_s`` arg (open_widget's contract; honored for ANY
                    # held call). Must fit the client's own request timeout.
                    hold_override: float | None = None
                    try:
                        raw = (getattr(context.message, "arguments", None) or {}).get(
                            "hold_timeout_s"
                        )
                        hold_override = float(raw) if raw is not None else None
                    except (TypeError, ValueError):
                        hold_override = None
                    call_args = getattr(context.message, "arguments", None)
                    held = await hold_for_widget(
                        context,
                        result,
                        str(tool_name),
                        token,
                        uri,
                        hold_timeout_s=hold_override,
                        arguments=call_args if isinstance(call_args, dict) else None,
                    )
                    # hold_for_widget folds (and returns) a ToolResult — same type in/out.
                    result = cast(ToolResult, held)
            return _with_reset_notice(result, call_server)


def _connection_of(ctx: Context | None) -> Connection | None:
    """The downstream connection behind *ctx*, if a request is active."""
    if ctx is None:
        return None
    try:
        return downstream_connection(ctx.session)
    except RuntimeError:
        return None


def _check_output(tool: Tool, result: ToolResult) -> None:
    """Refuse a result whose structured content contradicts *tool*'s declared
    ``outputSchema`` (the check the SDK made before mcp 2)."""
    schema = tool.output_schema
    if schema is None:
        return
    if result.structured_content is None:
        raise ToolError(
            "Output validation error: outputSchema defined but no structured output returned"
        )
    problem = fastvalidate.first_error(result.structured_content, schema)
    if problem is not None:
        raise ToolError(f"Output validation error: {problem}")


def _is_2026_request(ctx: Context | None) -> bool:
    """Whether *ctx*'s request speaks the 2026-07-28 revision."""
    rc = ctx.request_context if ctx is not None else None
    return rc is not None and rc.protocol_version in MODERN_PROTOCOL_VERSIONS


async def _call_healing(
    context: MiddlewareContext[mt.CallToolRequestParams],
    call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    server: str | None,
    *,
    call: inflight.Call | None = None,
) -> ToolResult:
    """Run the call; if the chat's isolated upstream session turns out to be
    dead (the server restarted outside the combiner and rejects it), drop it
    and run the call once more on a fresh session. Safe to retry: a rejected
    session never reached the tool. *call* is the in-flight record to use
    (default: one captured now)."""
    with inflight.record(call if call is not None else _call_of(context, server)):
        return await _call_healing_inner(context, call_next, server)


def _call_of(context: MiddlewareContext[Any], server: str | None) -> inflight.Call | None:
    """This request, as the in-flight call its upstream's traffic routes to."""
    if server is None or context.fastmcp_context is None:
        return None
    fctx = context.fastmcp_context
    from mcp_combiner.isolated import _request_group_key

    return inflight.capture(
        server, fctx, _chat_token(), _is_2026_request(fctx), chat=_request_group_key()
    )


async def _call_healing_inner(
    context: MiddlewareContext[mt.CallToolRequestParams],
    call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    server: str | None,
) -> ToolResult:
    try:
        return await call_next(context)
    except Exception as exc:
        from mcp_combiner import upstream_clients

        token = _chat_token()
        if server and upstream_clients.connection_closed(exc):
            # The upstream's process or connection died (a plain client keeps
            # reporting connected). Drop it — the chat's own per-chat client,
            # else the shared one — so the next call connects afresh; the
            # call in flight fails (its work may or may not have run).
            from mcp_combiner.isolated import REGISTRY as isolated_registry

            if not (token and await isolated_registry.drop_dead(server, token)):
                await upstream_clients.reset_server(server)
        if not (server and token and _session_gone(exc)):
            raise
        from mcp_combiner.isolated import REGISTRY as isolated_registry

        if not await isolated_registry.drop_dead(server, token):
            raise
        logger.warning(
            "'%s' no longer knows chat %s…'s session (restarted?) — retrying on a fresh one",
            server,
            token[:8],
        )
        try:
            from mcp_combiner import resetnotice
        except ImportError as e:
            raise ToolError(f"{e}{stale_install_note(e)}") from e

        resetnotice.record(server, token)
        return await call_next(context)


def _hide_for_chat(
    context: MiddlewareContext[mt.ListToolsRequest], tools: list[Tool]
) -> list[Tool]:
    """Drop the tools this chat has hidden (glob patterns; per-chat filter)."""
    if context.fastmcp_context is None:
        return tools
    try:
        hidden = RUNTIME.sessions.effective_hidden(context.fastmcp_context.session_id)
    except (RuntimeError, AttributeError):
        return tools
    if not hidden:
        return tools
    return [t for t in tools if not tool_hidden(str(t.name), hidden)]


def _with_reset_notice(result: ToolResult, server: str | None) -> ToolResult:
    """Append the chat's pending state-reset note for *server*, if any. After
    the result, not before it: a client or model that reads the first block as
    the tool's payload (often JSON) must still find the payload there."""
    token = _chat_token()
    if not server or not token:
        return result
    try:
        from mcp_combiner import resetnotice
    except ImportError as e:
        raise ToolError(f"{e}{stale_install_note(e)}") from e

    note = resetnotice.consume(server, token)
    if note is None:
        return result
    result.content = [*result.content, mt.TextContent(type="text", text=note)]
    return result


def _session_gone(exc: BaseException) -> bool:
    """Whether *exc* is the upstream rejecting an unknown session (HTTP 404 →
    ``Session not found``), at the transport level. A tool's own error text
    that happens to say so isn't: only an ``MCPError`` in the chain counts."""
    from mcp_combiner.upstream_clients import exception_chain

    return any(
        isinstance(e, MCPError) and "session not found" in str(e).lower()
        for e in exception_chain(exc)
    )


def _chat_token() -> str | None:
    """The current request's chat token (``/mcp/<token>`` or the header)."""
    try:
        return get_http_headers().get(TOKEN_HEADER) or None
    except Exception:
        return None


def _url_required_in(exc: BaseException) -> UrlElicitationRequiredError | None:
    """A ``-32042`` (URL elicitation required) anywhere in *exc*'s chain: the
    combiner's own, or an upstream's as it arrived over the wire."""
    from mcp_combiner.upstream_clients import exception_chain

    for e in exception_chain(exc):
        if isinstance(e, UrlElicitationRequiredError):
            return e
        if isinstance(e, MCPError) and e.error.code == URL_ELICITATION_REQUIRED:
            try:
                return UrlElicitationRequiredError.from_error(e.error)
            except (ValueError, TypeError, KeyError):
                return None
    return None


def _blocked_message(
    tool_name: str, server: str, session_id: str | None, subject: str | None = None
) -> str:
    """Why *server* is unavailable to this chat, and what turns it back on.
    *subject* names what was asked for (default: the tool)."""
    what = subject or f"Tool '{tool_name}'"
    config = RUNTIME.config
    sessions = RUNTIME.sessions
    ref = sessions.chat_ref(session_id)
    if config is not None and server not in sessions.blocked_of(ref):
        srv = config.servers.get(server)
        names = ", ".join(c for c in (srv.collections if srv else []) if c in config.collections)
        return (
            f"{what} is unavailable — server '{server}' is in collection(s) "
            f"{names}, which are off for this chat. Use combiner__session_enable_collection "
            "or combiner__session_enable_server to turn it on here."
        )
    return (
        f"{what} is unavailable — server '{server}' is disabled for this "
        "session. Use combiner__session_enable_server to re-enable it."
    )


def _url_supported(fctx: Context | None) -> bool:
    """Whether the requesting client declared URL-mode elicitation (on the
    handshake at initialize; on 2026 in each request's envelope)."""
    if fctx is None:
        return False
    try:
        caps = fctx.session.client_capabilities
    except (RuntimeError, AttributeError):
        return False
    return caps is not None and caps.elicitation is not None and caps.elicitation.url is not None


def _for_client(error: UrlElicitationRequiredError, fctx: Context | None) -> Exception:
    """*error* for a client that can take it (``-32042``); for one that can't
    open URLs on request, a tool error carrying the link(s) instead, since the
    text is the only channel such a client has to the user."""
    if _url_supported(fctx):
        return error
    steps = "; ".join(f"{e.message}: {e.url}" for e in error.elicitations) or str(error)
    return ToolError(f"A step in the browser is needed first ({steps}). Open it, then retry.")


#: ``_meta`` key a client puts on ``resources/list`` (or templates) to get only
#: the entries whose URI starts with one of the given prefixes, e.g.
#: ``["skill://"]``. The combiner's own clients use it for internal passes
#: (skills, widgets) so they never pull a server's whole catalog; any other
#: client, or a request without it, gets the full list (issue #23).
URI_PREFIX_META = "com.georgeharker.mcp-combiner/uriPrefix"


def requested_uri_prefixes(fctx: Any) -> tuple[str, ...]:
    """The URI prefixes this request's ``_meta`` asks the listing to keep
    (empty: no filter). Read through fastmcp's public ``request_context.meta``."""
    try:
        meta = fctx.request_context.meta if fctx is not None else None
    except (RuntimeError, AttributeError):
        return ()
    value = meta.get(URI_PREFIX_META) if isinstance(meta, dict) else None
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return ()
    return tuple(p for p in value if isinstance(p, str) and p)


def _blocked_servers(context: MiddlewareContext[Any]) -> set[str]:
    """The servers off for the chat making this request (per-chat disables and
    collections that are off); empty outside a chat."""
    if context.fastmcp_context is None:
        return set()
    try:
        return set(RUNTIME.sessions.effective_disabled(context.fastmcp_context.session_id))
    except (RuntimeError, AttributeError):
        return set()


def _unavailable_message(what: str, server: str, context: MiddlewareContext[Any]) -> str:
    """Why *what* (a resource or prompt of *server*) is unavailable to this chat."""
    try:
        sid = context.fastmcp_context.session_id if context.fastmcp_context else None
    except (RuntimeError, AttributeError):
        sid = None
    return _blocked_message("", server, sid, subject=what)


_servers_by_length: tuple[tuple[str, ...], tuple[str, ...]] = ((), ())


def _longest_first() -> tuple[str, ...]:
    """The configured server names, longest first (cached per server set: the
    per-chat list filters call this once per listed item)."""
    global _servers_by_length
    if RUNTIME.config is None:
        return ()
    names = tuple(RUNTIME.config.servers)
    if _servers_by_length[0] != names:
        _servers_by_length = (names, tuple(sorted(names, key=len, reverse=True)))
    return _servers_by_length[1]


def _server_of_tool(name: str) -> str | None:
    """The upstream owning tool or prompt *name* (longest prefix wins)."""
    if RUNTIME.config is None:
        return None
    for sname in _longest_first():
        if name.startswith(sname + "_"):
            return sname
    return None


def _server_of_uri(uri: str) -> str | None:
    """The upstream owning namespaced resource *uri* (longest prefix wins)."""
    if RUNTIME.config is None:
        return None
    for sname in _longest_first():
        if un_namespace_uri(uri, sname) is not None:
            return sname
    return None


def _all_accepted(responses: mt.InputResponses | None) -> bool:
    """Whether every answer in a retry accepted its ask."""
    return bool(responses) and all(
        isinstance(r, mt.ElicitResult) and r.action == "accept" for r in (responses or {}).values()
    )


def _forward_continuation(fctx: Context | None, cont: asks.Continuation, server: str) -> None:
    """Leave only what *server* should see on the wire request: its own state
    unwrapped (and its answers) for an ``up:`` retry; nothing otherwise — the
    combiner's own continuations (consent:, restart:, redo:) never go upstream."""
    params = asks.wire_params(fctx)
    if params is None:
        return
    if cont.kind == "up":
        inner = cont.inner(server)
        if inner is None:
            params.pop("requestState", None)
        else:
            params["requestState"] = inner
    else:
        asks.set_continuation(params, None, None)


async def _bridge_asks(
    context: MiddlewareContext[Any],
    call_next: CallNext[Any, Any],
    server: str | None,
    wrap: heldcalls.Wrap,
) -> Any:
    """Input asks across eras for a request other than ``tools/call``
    (resources/read, prompts/get): a handshake client is asked live; a 2026
    client's request is held while a handshake upstream asks, and a 2026
    upstream's own ask passes through with its state wrapped."""
    fctx = context.fastmcp_context
    if server is None or fctx is None:
        return await call_next(context)
    with inflight.record(_call_of(context, server)):
        return await _bridge_asks_inner(context, call_next, server, wrap, fctx)


async def _bridge_asks_inner(
    context: MiddlewareContext[Any],
    call_next: CallNext[Any, Any],
    server: str,
    wrap: heldcalls.Wrap,
    fctx: Context,
) -> Any:
    if not _is_2026_request(fctx):
        try:
            result = await call_next(context)
            return await asks.drive_upstream_asks(fctx, result, lambda: call_next(context), server)
        except Exception:
            timed_out = asks.take_url_timeout(fctx)
            if timed_out is not None:
                raise _for_client(timed_out, fctx) from None
            raise
        finally:
            asks.end_front(fctx)
    cont = asks.classify(fctx.request_state)
    if cont.kind in ("up", "redo") and not cont.owned_by(server):
        raise ToolError("This answer belongs to a different request. Make the request again.")
    if cont.kind == "held":
        return await heldcalls.resume(fctx.request_state or "", _chat_token(), fctx.input_responses)
    _forward_continuation(fctx, cont, server)

    async def _run_upstream() -> Any:
        return asks.wrap_upstream(await call_next(context), server)

    try:
        return await heldcalls.start(_run_upstream, _chat_token(), str(fctx.request_id), wrap)
    except UrlElicitationRequiredError as e:
        if not _url_supported(fctx):
            raise _for_client(e, fctx) from None
        return wrap(asks.url_asks(e, server))
