"""Explicit bookkeeping of the providers each server mount adds.

fastmcp's ``mount()`` returns nothing and the wrapper it appends to
``combiner.providers`` has no stable public marker carrying the namespace —
its repr/attributes have already drifted across fastmcp versions (the old
repr-sniffing matcher silently matched nothing on fastmcp 3.4, leaving stale
providers mounted after every restart; see COMBINER-RESTART-BUG.md). So we
record exactly which provider objects each mount added, and unmount removes
those same objects by identity.

The registry lives on the combiner instance itself so every holder of the
combiner (startup lifespan, meta-tools) shares one source of truth.
"""

from __future__ import annotations

import asyncio
import logging
import time
import weakref
from typing import TYPE_CHECKING, Any

from fastmcp.server.providers.base import Provider

if TYPE_CHECKING:
    from fastmcp import FastMCP

logger = logging.getLogger("mcp-combiner")

#: Listing ops that share one in-flight fetch per upstream (issue #23).
_LIST_OPS = frozenset({"list_tools", "list_resources", "list_resource_templates", "list_prompts"})
#: Of those, the ones whose last good result is KEPT and served until a change
#: is announced. Tools aren't: the combiner's tool cache and priming own them.
_KEPT_OPS = frozenset({"list_resources", "list_resource_templates", "list_prompts"})
#: The list_changed capability that announces changes to each kept op.
_CHANGE_KIND = {
    "list_resources": "resources",
    "list_resource_templates": "resources",
    "list_prompts": "prompts",
}
#: An upstream that doesn't declare listChanged for a kind never tells us its
#: list changed; its kept listing is refreshed in the background (callers keep
#: getting it meanwhile) when it's older than this.
UNANNOUNCED_REFRESH_S = 30 * 60
#: A shared fetch running longer than this many deadlines is presumed wedged
#: and replaced by the next caller.
_WEDGED_DEADLINES = 2
#: A listing slower or larger than these is logged once per server and op, so
#: an upstream with a huge catalog is easy to name.
SLOW_LISTING_S = 2.0
LARGE_LISTING_ITEMS = 5000
_reported_listings: set[tuple[str, str]] = set()
#: Startup lists every server at once while they come up, so listings are slow
#: for a while; slowness alone isn't reported until this long after start.
STARTUP_GRACE_S = 120.0
_started_at = time.monotonic()

#: server name -> its live BoundedListProviders (for invalidation).
_by_server: dict[str, weakref.WeakSet[BoundedListProvider]] = {}


def invalidate_listings(server: str, ops: tuple[str, ...] | None = None) -> None:
    """*server*'s list changed (or it reconnected): refresh its kept listings
    (all ops, or *ops*) now. Callers that arrive meanwhile wait for the
    refresh (they're typically re-listing because of this change); if it fails
    or times out they get the previous listing."""
    for provider in list(_by_server.get(server, ())):
        provider.invalidate(ops)


class _Listing:
    """One kept listing: the last good result, whether a change has been
    announced since, and the single fetch in flight."""

    __slots__ = ("result", "fetched_at", "dirty", "generation", "flight", "flight_started")

    def __init__(self) -> None:
        self.result: Any = None
        self.fetched_at = 0.0
        self.dirty = False
        self.generation = 0
        self.flight: asyncio.Task[Any] | None = None
        self.flight_started = 0.0


class BoundedListProvider(Provider):
    """Wrap one RAW upstream provider so its LISTING calls can't hang.

    The downstream ``tools/list`` path aggregates every mounted provider with
    no timeout of its own (fastmcp ``AggregateProvider``), and a persistent
    upstream that went half-dead (external combiner reset, wedged POST) can
    make ``provider.list_tools()`` await forever. One wedged provider then
    wedges tools/list for EVERY downstream session. The per-call
    ``asyncio.wait_for`` here turns that into a logged, skipped error — a
    wedged server is simply absent from the aggregate listing until its
    health monitor reconnects it, and the log names the culprit.

    The namespace transform (added by ``add_provider(namespace=…)``) is applied
    OUTSIDE this wrapper, so every method below delegates the RAW name to the
    raw provider exactly as fastmcp's own ``_WrappedProvider`` does. Only the
    listing (and ``get``-style metadata) ops are bounded: resolution must not
    hang either, while the tool RUN stays unbounded — legitimate tool calls
    take minutes.

    Mirroring ``_WrappedProvider``, the ``_list_*``/``_get_*`` surface is
    explicitly overridden: the base ``Provider`` implements ALL of them with
    default (None/empty) bodies, so a generic ``__getattr__`` fallback never
    fires for them and call routing would silently break ("Unknown tool").
    """

    def __init__(
        self, inner: Any, timeout: float | None = None, server_name: str | None = None
    ) -> None:
        super().__init__()
        if timeout is None:
            from mcp_combiner.toolcache import UPSTREAM_TOOL_LIST_TIMEOUT

            timeout = UPSTREAM_TOOL_LIST_TIMEOUT
        self._inner = inner
        self._timeout = timeout
        self._server_name = server_name
        # Per listing op: one shared fetch, and (for kept ops) the last good
        # result, served until the upstream announces a change. Many chats
        # listing at once, or a caller that timed out and retried, mustn't each
        # re-fetch a large catalog (issue #23).
        self._listings: dict[str, _Listing] = {}
        if server_name:
            _by_server.setdefault(server_name, weakref.WeakSet()).add(self)

    def invalidate(self, ops: tuple[str, ...] | None = None) -> None:
        for op in ops if ops is not None else tuple(self._listings):
            listing = self._listings.get(op)
            if listing is None or op not in _KEPT_OPS:
                continue
            listing.dirty = True
            listing.generation += 1
            inner_op = getattr(self._inner, op, None)
            if inner_op is not None:
                self._fetch(op, listing, inner_op)

    def __getattr__(self, name: str) -> Any:
        # Only reached for names not found locally or on Provider — delegate
        # everything else (wrap_transform, lifespan, ...) to the raw provider.
        return getattr(self.__dict__["_inner"], name)

    def __repr__(self) -> str:
        return f"BoundedListProvider({self._inner!r}, timeout={self._timeout!r})"

    # -- bounded listing / metadata resolution ------------------------------

    def _fetch(self, op: str, listing: _Listing, inner_op: Any) -> asyncio.Task[Any]:
        """The fetch in flight for *op*, starting one if none is. A finished
        fetch swaps its result in (kept ops); one that started before a later
        change was announced leaves the listing dirty and starts another."""
        now = time.monotonic()
        if listing.flight is not None and not listing.flight.done():
            if now - listing.flight_started <= self._timeout * _WEDGED_DEADLINES:
                return listing.flight
            listing.flight.cancel()  # presumed wedged: replace it
        started = listing.generation
        task = asyncio.get_running_loop().create_task(inner_op())

        def finished(t: asyncio.Task[Any]) -> None:
            if listing.flight is t:
                listing.flight = None
            if t.cancelled() or t.exception() is not None:
                return  # keep the previous listing; the next caller retries
            self._report_if_heavy(op, time.monotonic() - now, t.result())
            if op not in _KEPT_OPS:
                return
            listing.result = t.result()
            listing.fetched_at = time.monotonic()
            if listing.generation == started:
                listing.dirty = False
            else:
                self._fetch(op, listing, inner_op)  # changed again meanwhile

        task.add_done_callback(finished)
        listing.flight = task
        listing.flight_started = now
        return task

    def _report_if_heavy(self, op: str, seconds: float, result: Any) -> None:
        try:
            count = len(result)
        except TypeError:
            count = 0
        large = count >= LARGE_LISTING_ITEMS
        slow = seconds >= SLOW_LISTING_S and time.monotonic() - _started_at > STARTUP_GRACE_S
        if not (large or slow):
            return
        key = (self._server_name or "?", op)
        if key in _reported_listings:
            return
        _reported_listings.add(key)
        logger.warning(
            "Upstream '%s': %s took %.1fs and returned %d items; it is kept and "
            "re-read only when the server announces a change",
            key[0],
            op,
            seconds,
            count,
        )

    async def _listed(self, op: str, inner_op: Any) -> Any:
        """*op*'s listing for a caller, within the deadline."""
        listing = self._listings.setdefault(op, _Listing())
        kept = op in _KEPT_OPS
        if kept and listing.fetched_at and not listing.dirty:
            if (
                time.monotonic() - listing.fetched_at > UNANNOUNCED_REFRESH_S
                and not self._announces(op)
            ):
                self._fetch(op, listing, inner_op)  # background; serve what we have
            return listing.result
        task = self._fetch(op, listing, inner_op)
        try:
            # Shielded: a caller's deadline stops it waiting, not the shared fetch.
            return await asyncio.wait_for(asyncio.shield(task), timeout=self._timeout)
        except Exception as exc:
            if kept and listing.fetched_at:
                # The refresh failed or is slow: serve the previous listing.
                logger.debug("listing %s of '%s' kept (%s)", op, self._server_name, exc)
                return listing.result
            raise

    def _announces(self, op: str) -> bool:
        from mcp_combiner import instructions

        return bool(
            self._server_name
            and instructions.announces_list_changed(self._server_name, _CHANGE_KIND[op])
        )

    def _bounded(self, op: str, *args: Any) -> Any:
        inner_op = getattr(self._inner, op, None)
        if inner_op is None:
            return None

        async def bounded() -> Any:
            try:
                if op in _LIST_OPS and not args:
                    return await self._listed(op, inner_op)
                return await asyncio.wait_for(inner_op(*args), timeout=self._timeout)
            except asyncio.TimeoutError as exc:
                logger.warning(
                    "Provider listing '%s' did not answer within %.0fs — "
                    "skipped from the aggregate fetch (upstream wedged or "
                    "still reconnecting; its health monitor will recover it)",
                    op,
                    self._timeout,
                )
                raise TimeoutError(
                    f"{op} from {self._inner!r} did not answer within {self._timeout:.0f}s"
                ) from exc

        return bounded()

    async def list_tools(self) -> Any:
        return await self._bounded("list_tools") or []

    async def _list_tools(self) -> Any:
        return await self._bounded("list_tools") or []

    async def get_tool(self, name: str, version: Any = None) -> Any:
        return await self._bounded("get_tool", name, version)

    async def _get_tool(self, name: str, version: Any = None) -> Any:
        return await self._bounded("get_tool", name, version)

    async def get_tool_by_hash(self, tool_hash: str, tool_name: str) -> Any:
        return await self._bounded("get_tool_by_hash", tool_hash, tool_name)

    async def _get_tool_by_hash(self, tool_hash: str, tool_name: str) -> Any:
        return await self._bounded("get_tool_by_hash", tool_hash, tool_name)

    async def get_app_tool(self, app_name: str, tool_name: str) -> Any:
        return await self._bounded("get_app_tool", app_name, tool_name)

    async def list_resources(self) -> Any:
        return self._filtered(await self._bounded("list_resources") or [], "uri")

    async def _list_resources(self) -> Any:
        return self._filtered(await self._bounded("list_resources") or [], "uri")

    async def get_resource(self, uri: str, version: Any = None) -> Any:
        return await self._bounded("get_resource", uri, version)

    async def _get_resource(self, uri: str, version: Any = None) -> Any:
        return await self._bounded("get_resource", uri, version)

    async def list_resource_templates(self) -> Any:
        return self._filtered(await self._bounded("list_resource_templates") or [], "uri_template")

    async def _list_resource_templates(self) -> Any:
        return self._filtered(await self._bounded("list_resource_templates") or [], "uri_template")

    def _filtered(self, items: Any, attr: str) -> Any:
        """*items* narrowed by the server's ``resourceFilter`` include or exclude
        list (read per listing, so a config reload applies without a remount)."""
        from mcp_combiner.runtime import RUNTIME

        config = RUNTIME.config
        srv = config.servers.get(self._server_name) if config and self._server_name else None
        if srv is None or not (srv.resource_filter or srv.resource_exclude):
            return items
        import fnmatch

        def matches(item: Any, patterns: list[str]) -> bool:
            uri = str(getattr(item, attr, ""))
            return any(fnmatch.fnmatchcase(uri, p) for p in patterns)

        if srv.resource_filter:
            return [item for item in items if matches(item, srv.resource_filter)]
        return [item for item in items if not matches(item, srv.resource_exclude)]

    async def get_resource_template(self, uri: str, version: Any = None) -> Any:
        return await self._bounded("get_resource_template", uri, version)

    async def _get_resource_template(self, uri: str, version: Any = None) -> Any:
        return await self._bounded("get_resource_template", uri, version)

    async def list_prompts(self) -> Any:
        return await self._bounded("list_prompts") or []

    async def _list_prompts(self) -> Any:
        return await self._bounded("list_prompts") or []

    async def get_prompt(self, name: str, version: Any = None) -> Any:
        return await self._bounded("get_prompt", name, version)

    async def _get_prompt(self, name: str, version: Any = None) -> Any:
        return await self._bounded("get_prompt", name, version)

    # -- unbounded, forwarded verbatim --------------------------------------

    async def get_tasks(self) -> Any:
        return await self._inner.get_tasks()


_REGISTRY_ATTR = "_mounted_provider_registry"


def _registry(combiner: Any) -> dict[str, list[object]]:
    reg = getattr(combiner, _REGISTRY_ATTR, None)
    if reg is None:
        reg = {}
        setattr(combiner, _REGISTRY_ATTR, reg)
    return reg


def _sniff_namespace(provider: object, server_name: str) -> bool:
    """Best-effort fallback match for providers mounted outside the registry.

    fastmcp wraps namespaced mounts as ``_WrappedProvider(...,
    transforms=[Namespace(name)])`` where the name lives in the transform's
    private ``_prefix``. Private-attr sniffing has the same drift risk that
    caused the original bug, so this is only a safety net — anything it
    catches means a mount bypassed ``mount_server_provider`` and gets logged.
    """
    for transform in getattr(provider, "transforms", None) or []:
        if getattr(transform, "_prefix", None) == server_name:
            return True
    return False


def mount_server_provider(combiner: FastMCP, proxy: Any, server_name: str) -> None:
    """Mount *proxy* under *server_name* and record the providers it added.

    Equivalent to ``combiner.mount(proxy, namespace=server_name)`` — the mount's
    FastMCPProvider + Namespace wrapping — except the FastMCPProvider is
    wrapped in ``BoundedListProvider`` FIRST, so the namespace transform sits
    OUTSIDE the bound and every lookup stays fastmcp-shaped on raw names (a
    ``Bounded`` around the already-wrapped provider breaks transform
    composition: base-class ``transforms`` reads the wrapper's own state and
    get_tool routing goes dead).

    Any providers already registered for the namespace are dropped first, so
    a re-mount (enable while mounted, restart) can never leave two providers
    resolving the same tool names.
    """
    stale = drop_server_providers(combiner, server_name)
    if stale:
        logger.warning(
            "Server '%s': dropped %d stale provider(s) before remount",
            server_name,
            stale,
        )
    from fastmcp import FastMCP
    from fastmcp.server.providers.fastmcp_provider import FastMCPProvider

    raw = FastMCPProvider(proxy) if isinstance(proxy, FastMCP) else proxy
    before = list(combiner.providers)
    combiner.add_provider(BoundedListProvider(raw, server_name=server_name), namespace=server_name)
    added = [p for p in combiner.providers if not any(p is q for q in before)]
    if not added:
        logger.warning(
            "Server '%s': add_provider() added no providers — unmount "
            "bookkeeping will have nothing to remove",
            server_name,
        )
        return
    from mcp_combiner import upstream_clients

    upstream_clients.record_factory(server_name, proxy)
    # The registry records exactly the objects add_provider appended (the
    # namespaced wrappers around our bounded provider); dropping stays
    # identity-based.
    _registry(combiner).setdefault(server_name, []).extend(added)


def mounted_server_names(combiner: FastMCP) -> set[str]:
    """Servers with providers currently recorded in the mount registry
    (read-only view; the per-server providers come from
    ``get_server_providers``)."""
    return {name for name, providers in _registry(combiner).items() if providers}


def get_server_providers(combiner: FastMCP, server_name: str) -> list[Any]:
    """The providers currently mounted for *server_name* (read-only view).

    A provider's ``list_tools()`` yields tools exactly as an aggregate fetch
    sees them — namespaced by fastmcp's own transform — which makes it the
    right handle for priming/storing a server's tool slice without
    reimplementing the namespacing.
    """
    return list(_registry(combiner).get(server_name, []))


def drop_server_providers(combiner: FastMCP, server_name: str) -> int:
    """Remove all providers mounted for *server_name*, by object identity.

    Returns the number actually removed from ``combiner.providers``.
    """
    recorded = _registry(combiner).pop(server_name, [])
    from mcp_combiner import upstream_clients

    upstream_clients.forget_factory(server_name)
    from mcp_combiner.notifications import forget_resource_set

    forget_resource_set(server_name)
    unrecorded = [
        p
        for p in combiner.providers
        if _sniff_namespace(p, server_name) and not any(p is r for r in recorded)
    ]
    if unrecorded:
        logger.warning(
            "Server '%s': found %d mounted provider(s) missing from the mount "
            "registry — some mount path bypassed mount_server_provider()",
            server_name,
            len(unrecorded),
        )
    stale = recorded + unrecorded
    if not stale:
        return 0
    before = len(combiner.providers)
    combiner.providers = [p for p in combiner.providers if not any(p is s for s in stale)]
    removed = before - len(combiner.providers)
    if removed < len(recorded):
        logger.warning(
            "Server '%s': mount registry recorded %d provider(s) but only %d "
            "were present in combiner.providers",
            server_name,
            len(recorded),
            removed,
        )
    return removed
