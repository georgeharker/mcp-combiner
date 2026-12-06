"""Combiner runtime state.

One object owning the mutable state that previously lived as ~15 module
globals in server.py. Introduced incrementally: server.py aliases its
historical global names to these containers (same object identity, so every
existing cross-module import keeps observing the same state) and modules
extracted from server.py take the runtime directly.

Layout mirrors the state's two concerns:

- ``SessionRegistry`` — everything keyed by/about downstream client sessions.
  ``token_sessions`` values are the wire ``mcp-session-id``; since fastmcp 4
  that is also what ``Context.session_id`` (the ``disabled`` keys) reports for
  HTTP sessions, so the two namespaces of QUESTIONS.md Q1 coincide.
- ``ToolCacheState`` — the tools/list cache, per-server last-known-good
  hysteresis slices, started→ready tracking for local (stdio/sharedserver)
  servers, and lazy failure bookkeeping.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
import uuid
import weakref
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from mcp.server.connection import Connection

from mcp_combiner.sampling_policy import SamplingPolicy

if TYPE_CHECKING:
    from fastmcp import FastMCP
    from fastmcp.tools import Tool
    from mcp.server.session import ServerSession

    from mcp_combiner.backing import BackingProcessManager
    from mcp_combiner.config import CombinerConfig
    from mcp_combiner.connections import ConnectionManager
    from mcp_combiner.ui_host import UiHost
    from mcp_combiner.webauth import Signer


#: Protocol era every client the combiner opens speaks (fastmcp 4 ``Client(mode=)``):
#: the initialize handshake. Persistent connections, isolation, resume and
#: handover all depend on a stateful upstream session (``Mcp-Session-Id``);
#: fastmcp's default ``"auto"`` would negotiate the stateless 2026-07-28 era
#: with any upstream that offers it.
CLIENT_CONNECT_MODE = "legacy"

#: Largest single server-sent event the combiner's HTTP clients accept. fastmcp
#: 4 defaults to 1 MiB, which a combined tools/list across many servers (or a
#: large upstream's own list) exceeds — the whole response then fails. Still a
#: bound, so a runaway stream can't exhaust memory.
MAX_SSE_EVENT_BYTES = 64 * 1024 * 1024


def downstream_connection(session: ServerSession) -> Connection | None:
    """The per-client ``Connection`` behind a request's ``ServerSession``.

    mcp 2 builds a fresh ``ServerSession`` for every inbound request; the
    object that lives as long as the client's session (and carries its
    ``exit_stack``, capabilities and standalone notification channel) is the
    ``Connection``. fastmcp's request context only exposes the session, and
    fastmcp itself reaches the connection the same way (``Context.session_id``)
    — this is the single place the combiner does so.
    """
    connection = getattr(session, "_connection", None)
    return connection if isinstance(connection, Connection) else None


def connection_session_id(connection: Connection) -> str | None:
    """The id fastmcp's ``Context.session_id`` reports for *connection*."""
    cached = connection.state.get("_fastmcp_state_prefix")
    if isinstance(cached, str):
        return cached
    return connection.session_id


@dataclass
class SessionRegistry:
    """Downstream (client ↔ combiner) session state.

    All WRITES go through the methods below — the containers stay public for
    reads (and for the server.py compatibility aliases), but nothing outside
    this class should mutate them directly.
    """

    # Weak refs to every live downstream Connection (one per client session;
    # see downstream_connection); populated per request by
    # ToolProcessingMiddleware, auto-pruned on GC.
    active: weakref.WeakSet[Connection] = field(default_factory=weakref.WeakSet)
    _sightings: OrderedDict[str, None] = field(default_factory=OrderedDict)
    # Per-session server blocklist: session id -> disabled server names.
    disabled: dict[str, set[str]] = field(default_factory=dict)
    # Per-session elicitation grants ("Allow for session"): session id ->
    # set of "<server>/<local_tool>" keys the user approved for the session.
    granted: dict[str, set[str]] = field(default_factory=dict)
    # Chat token -> the chat's wire mcp-session-id (== Context.session_id).
    token_sessions: dict[str, str] = field(default_factory=dict)
    # Filters stored for a token before its client has connected.
    pending_token_filters: dict[str, set[str]] = field(default_factory=dict)
    # Per-chat hidden TOOLS: glob patterns over namespaced tool names
    # ("svg-mcp_add_*"), on top of the server blocklist. Token-keyed for
    # tokened chats (canonical, carried by the handover), session-keyed for
    # tokenless ones — resolved like the server filters (effective_hidden).
    token_hidden_tools: dict[str, set[str]] = field(default_factory=dict)
    hidden_tools: dict[str, set[str]] = field(default_factory=dict)
    # Per-chat sampling policy sent by the chat's client (its project's
    # setting; sampling_policy narrows the root with it). Token-keyed.
    token_sampling: dict[str, SamplingPolicy] = field(default_factory=dict)
    # Per-chat collection state (design 01M84GRGJ6): chat -> {collection: on?};
    # a collection the chat hasn't set follows its global state. And the
    # servers a chat turned on explicitly (a per-chat server toggle wins over
    # the chat's collections). Token- and session-keyed, like the filters.
    token_collections: dict[str, dict[str, bool]] = field(default_factory=dict)
    sid_collections: dict[str, dict[str, bool]] = field(default_factory=dict)
    token_forced: dict[str, set[str]] = field(default_factory=dict)
    sid_forced: dict[str, set[str]] = field(default_factory=dict)
    # When each chat with collection state last made a request (monotonic):
    # the idle clock chatcollections.sweep_once expires abandoned state by.
    chat_seen: dict[ChatRef, float] = field(default_factory=dict)

    # -- active sessions --------------------------------------------------

    def first_sighting(self, key: str) -> bool:
        """True the first time *key* is seen (bounded memory): one INFO line per
        chat, not per request, on stateless (2026) connections where every
        request is its own short-lived session."""
        seen = self._sightings
        if key in seen:
            seen.move_to_end(key)
            return False
        seen[key] = None
        if len(seen) > 4096:
            seen.popitem(last=False)
        return True

    def track(self, connection: Connection) -> bool:
        """Record a live connection; returns True the first time it is seen."""
        is_new = connection not in self.active
        self.active.add(connection)
        return is_new

    def connections(self) -> list[Connection]:
        """Snapshot of the live downstream connections (safe to iterate)."""
        return list(self.active)

    # -- per-session blocklist ---------------------------------------------

    def disabled_for(self, session_id: str) -> set[str] | None:
        """The raw disabled set for a session, or None if it has no filter."""
        return self.disabled.get(session_id)

    def disabled_snapshot(self, session_id: str) -> list[str]:
        """Sorted disabled-server names for a session (empty when unfiltered)."""
        return sorted(self.disabled.get(session_id, set()))

    def disable(self, session_id: str, server: str) -> None:
        self.disabled.setdefault(session_id, set()).add(server)

    def enable(self, session_id: str, server: str) -> None:
        """Remove one server from a session's blocklist; drops empty entries."""
        blocked = self.disabled.get(session_id)
        if blocked is None:
            return
        blocked.discard(server)
        if not blocked:
            self.disabled.pop(session_id, None)

    def set_disabled(self, session_id: str, servers: set[str] | None) -> None:
        """Replace a session's blocklist; None/empty clears it."""
        if servers:
            self.disabled[session_id] = servers
        else:
            self.disabled.pop(session_id, None)

    def clear_disabled(self, session_id: str) -> set[str] | None:
        """Drop a session's blocklist entirely; returns what was removed."""
        return self.disabled.pop(session_id, None)

    # -- per-session elicitation grants ------------------------------------

    def grant(self, session_id: str, key: str) -> None:
        """Record an "Allow for session" grant for ``<server>/<local_tool>``."""
        self.granted.setdefault(session_id, set()).add(key)

    def is_granted(self, session_id: str, key: str) -> bool:
        """True if this session already approved ``key`` for the session."""
        return key in self.granted.get(session_id, ())

    def clear_granted(self, session_id: str) -> None:
        """Drop a session's elicitation grants (e.g. on disconnect)."""
        self.granted.pop(session_id, None)

    # -- grant carry-over (the sanctioned-restart handover) ------------------

    def grants_snapshot(self) -> dict[str, list[str]]:
        """Snapshot all grants (token-or-sid keyed → tool keys) for the handover."""
        return {k: sorted(v) for k, v in self.granted.items()}

    def restore_grants(self, snapshot: dict[str, list[str]]) -> int:
        """Restore grants from a handover payload; returns the count restored."""
        n = 0
        for ident, keys in dict(snapshot or {}).items():
            for key in keys:
                self.granted.setdefault(str(ident), set()).add(str(key))
                n += 1
        return n

    # -- read-through enforcement (the Q1 fix) -------------------------------

    def effective_disabled(self, session_id: str | None) -> set[str]:
        """The blocklist ENFORCEMENT reads — resolved lazily at use time.

        A TOKENED session's filters live in the token-keyed store (canonical:
        written directly by the token REST route and the session meta-tools,
        carried by the sanctioned-restart handover, stable across reconnects
        because the token is externally maintained). The session-keyed store
        remains only for tokenless sessions (the editor control session,
        self-scoped toggles on unsupervised clients) and dies with them.

        This replaces the old one-shot pending-filter copy at connect time —
        there is no join between the two id namespaces anywhere, which is what
        made token-route filters inert (QUESTIONS.md Q1).
        """
        if not session_id:
            return set()
        from mcp_combiner import chatcollections

        ref = self.chat_ref(session_id)
        blocked = self.blocked_of(ref)
        if RUNTIME.config is None:
            return blocked
        hidden = chatcollections.hidden_for(
            RUNTIME.config, self.collections_of(ref), self.forced_of(ref)
        )
        return blocked | hidden if hidden else blocked

    # -- per-chat collections ------------------------------------------------

    def chat_ref(self, session_id: str | None, chat_id: str | None = None) -> ChatRef | None:
        """Which chat a request's per-chat state belongs to: its token (an
        explicit *chat_id* is one) when it has one, else its session id."""
        if chat_id:
            return (True, chat_id)
        if not session_id:
            return None
        from mcp_combiner import nvim_proxy

        token = nvim_proxy.token_for_session(session_id)
        return (True, token) if token is not None else (False, session_id)

    def collections_of(self, ref: ChatRef | None) -> dict[str, bool]:
        if ref is None:
            return {}
        store = self.token_collections if ref[0] else self.sid_collections
        return store.get(ref[1], {})

    def set_collection(self, ref: ChatRef, name: str, on: bool | None) -> None:
        """Turn *name* on/off for the chat, or back to following the global
        state (``None``)."""
        self.chat_seen[ref] = time.monotonic()
        store = self.token_collections if ref[0] else self.sid_collections
        state = dict(store.get(ref[1], {}))
        if on is None:
            state.pop(name, None)
        else:
            state[name] = on
        if state:
            store[ref[1]] = state
        else:
            store.pop(ref[1], None)

    def forced_of(self, ref: ChatRef | None) -> set[str]:
        if ref is None:
            return set()
        store = self.token_forced if ref[0] else self.sid_forced
        return store.get(ref[1], set())

    def set_forced(self, ref: ChatRef, server: str, on: bool) -> None:
        self.chat_seen[ref] = time.monotonic()
        store = self.token_forced if ref[0] else self.sid_forced
        forced = set(store.get(ref[1], set()))
        (forced.add if on else forced.discard)(server)
        if forced:
            store[ref[1]] = forced
        else:
            store.pop(ref[1], None)

    def blocked_of(self, ref: ChatRef | None) -> set[str]:
        """The chat's own server blocklist."""
        if ref is None:
            return set()
        return (self.pending_token_filters if ref[0] else self.disabled).get(ref[1], set())

    def chats_with_collection_state(self) -> list[ChatRef]:
        """Every chat that has turned a collection or a server on or off."""
        refs: set[ChatRef] = set()
        for tokened, stores in (
            (True, (self.token_collections, self.token_forced)),
            (False, (self.sid_collections, self.sid_forced)),
        ):
            for store in stores:
                refs.update((tokened, key) for key in store)
        return sorted(refs)

    def forget_chat_collections(self, ref: ChatRef) -> bool:
        """Drop a chat's collection state and explicit server-on set (its
        session ended); returns whether there was any."""
        a = (self.token_collections if ref[0] else self.sid_collections).pop(ref[1], None)
        b = (self.token_forced if ref[0] else self.sid_forced).pop(ref[1], None)
        self.chat_seen.pop(ref, None)
        return bool(a or b)

    def has_collection_state(self, ref: ChatRef) -> bool:
        store_c = self.token_collections if ref[0] else self.sid_collections
        store_f = self.token_forced if ref[0] else self.sid_forced
        return ref[1] in store_c or ref[1] in store_f

    def touch_chat(self, ref: ChatRef | None) -> None:
        """A request from chat *ref*: restart its idle clock (only chats with
        collection state are tracked)."""
        if ref is not None and self.has_collection_state(ref):
            self.chat_seen[ref] = time.monotonic()

    def chat_connected(self, ref: ChatRef) -> bool:
        """Whether chat *ref* has a live downstream connection right now."""
        if ref[0]:
            from mcp_combiner import nvim_proxy

            sids = set(nvim_proxy.sessions_for_token(ref[1]))
        else:
            sids = {ref[1]}
        if not sids:
            return False
        return any(connection_session_id(c) in sids for c in self.connections())

    # -- per-chat hidden tools ---------------------------------------------

    def effective_hidden(self, session_id: str | None) -> set[str]:
        """The tool patterns hidden for *session_id*'s chat (read-through, as
        :meth:`effective_disabled`)."""
        if not session_id:
            return set()
        from mcp_combiner import nvim_proxy

        token = nvim_proxy.token_for_session(session_id)
        if token is not None:
            return self.token_hidden_tools.get(token, set())
        return self.hidden_tools.get(session_id, set())

    def set_hidden(self, store: dict[str, set[str]], key: str, patterns: set[str]) -> None:
        """Replace *key*'s hidden patterns in *store*; empty clears."""
        if patterns:
            store[key] = set(patterns)
        else:
            store.pop(key, None)

    # -- token-keyed filter store (canonical for tokened sessions) -----------

    def disable_token(self, token: str, server: str) -> None:
        self.pending_token_filters.setdefault(token, set()).add(server)

    def enable_token(self, token: str, server: str) -> None:
        blocked = self.pending_token_filters.get(token)
        if blocked is None:
            return
        blocked.discard(server)
        if not blocked:
            self.pending_token_filters.pop(token, None)

    def token_snapshot(self, token: str) -> list[str]:
        return sorted(self.pending_token_filters.get(token, set()))

    # -- token correlation (Q1 caveat: values are wire mcp-session-ids) -----

    def session_for_token(self, token: str) -> str | None:
        return self.token_sessions.get(token)

    def map_token(self, token: str, session_id: str) -> None:
        self.token_sessions[token] = session_id

    # -- pending token filters ----------------------------------------------

    def pending_for(self, token: str) -> set[str]:
        return self.pending_token_filters.get(token, set())

    def set_pending(self, token: str, servers: set[str] | None) -> None:
        """Replace a token's pending filter; None/empty clears it."""
        if servers:
            self.pending_token_filters[token] = servers
        else:
            self.pending_token_filters.pop(token, None)

    def pop_pending(self, token: str) -> set[str] | None:
        return self.pending_token_filters.pop(token, None)


#: A chat's per-chat state key: (tokened?, token or session id).
ChatRef = tuple[bool, str]


def tool_hidden(name: str, patterns: set[str]) -> bool:
    """Whether tool *name* matches any per-chat hidden pattern (fnmatch)."""
    from fnmatch import fnmatchcase

    return any(fnmatchcase(name, pattern) for pattern in patterns)


def _tool_fingerprint(tool: "Tool") -> str:
    """Stable content digest of one tool definition.

    Covers everything a downstream client caches from tools/list — name,
    description, input/output schema — so a schema-only change counts as "a
    new tool list came back from the MCP" (a publication) even when no name
    changed. ``default=str`` keeps exotic field values from breaking the dump.
    """
    import json

    return json.dumps(
        {
            "name": str(tool.name),
            "description": getattr(tool, "description", None),
            "parameters": getattr(tool, "parameters", None),
            "output_schema": getattr(tool, "output_schema", None),
        },
        sort_keys=True,
        default=str,
    )


@dataclass
class ToolCacheState:
    """tools/list cache + per-server hysteresis + confirmed-tools store.

    All WRITES go through the methods below; the containers stay public for
    reads (and for the server.py compatibility aliases).
    """

    # The combined tools/list cache and when it was filled.
    cache: list[Tool] | None = None
    cache_time: float = 0.0
    # Name index over ``cache`` (rebuilt when the cache list is replaced).
    _index: dict[str, Tool] = field(default_factory=dict, repr=False)
    _indexed: list[Tool] | None = field(default=None, repr=False)
    # Per-server last-known-good slices + when each was last seen live
    # (the stale-tool hysteresis that stops cross-server flapping).
    # Presence in server_tools is the validity bit: an entry exists iff a REAL
    # tool list came back from that MCP ("confirmed"). An empty/unanswered
    # prime stores nothing, so the store only ever holds publishable lists —
    # last-known-good survives a warming restart by construction. Mirrors
    # _ManagedConnection._tools_ready for servers WITHOUT a ConnectionManager
    # entry.
    server_tools: dict[str, list[Tool]] = field(default_factory=dict)
    server_seen: dict[str, float] = field(default_factory=dict)
    # How long a reconnecting server's last-known tools stay advertised after
    # it stops appearing in fresh fetches (the hysteresis window). Overridable
    # via create_combiner(stale_tool_grace=…) / --stale-tool-grace.
    stale_grace: float = 30.0
    # Lazy liveness: server name -> last error message from a failed call.
    failed_servers: dict[str, str] = field(default_factory=dict)
    # Bumped on every clear. A fetch that started before a clear must not
    # re-validate the cache with its (pre-clear) result — see
    # ``set_cache_if_current``.
    generation: int = 0

    # -- aggregate cache -----------------------------------------------------

    def set_cache(self, tools: list[Tool], now: float) -> None:
        self.cache = tools
        self.cache_time = now

    def set_cache_if_current(self, tools: list[Tool], now: float, generation: int) -> bool:
        """Fill the cache only if no clear happened since *generation* was read.

        Closes the invalidate-vs-inflight-fetch race: a prime (or config
        event) that clears + notifies mid-fetch must win — the stale fetch
        result is still returned to its caller, but the cache stays cleared so
        the notified sessions' re-fetch lists live instead of hitting a
        freshly-stamped pre-clear list. Returns False when the fill was
        skipped.
        """
        if generation != self.generation:
            return False
        self.set_cache(tools, now)
        return True

    def published(self, name: str) -> Tool | None:
        """The tool *name* as last published to clients (post schema fixes),
        or ``None`` when it isn't in the current cache."""
        cache = self.cache
        if cache is None:
            return None
        if self._indexed is not cache:
            self._index = {tool.name: tool for tool in cache}
            self._indexed = cache
        return self._index.get(name)

    def clear_cache(self) -> None:
        self.cache = None
        self.cache_time = 0.0
        self.generation += 1

    # -- per-server slices (hysteresis + confirmed store) ---------------------

    def store_slice(self, server: str, tools: list[Tool], now: float) -> bool:
        """Record a confirmed tool list for *server*.

        Returns True iff this is a publication event: the server had no
        confirmed slice before (a ready-transition), or its confirmed list
        differs in CONTENT — name, description, or schema — from the new one
        (a replacement: "a new tool list came back from the MCP"). An
        unchanged list only refreshes ``server_seen`` and returns False, so
        repeated fetches/primes are broadcast-silent. Comparison is
        order-insensitive.
        """
        was_confirmed = server in self.server_tools
        old = sorted(_tool_fingerprint(t) for t in self.server_tools.get(server, []))
        new = sorted(_tool_fingerprint(t) for t in tools)
        self.server_tools[server] = tools
        self.server_seen[server] = now
        return not was_confirmed or old != new

    def evict_slice(self, server: str) -> None:
        """Forget a server's confirmed slice (removed/disabled/expired)."""
        self.server_tools.pop(server, None)
        self.server_seen.pop(server, None)

    # -- lazy failure bookkeeping ---------------------------------------------

    def record_failure(self, server: str, message: str) -> None:
        self.failed_servers[server] = message

    def clear_failure(self, server: str) -> bool:
        """Clear a server's failure mark; returns True if one was present."""
        return self.failed_servers.pop(server, None) is not None


@dataclass
class CombinerRuntime:
    """All mutable combiner state plus late-bound references to the config,
    the FastMCP instance, and the managers. One instance per process today
    (the historical module-global arrangement); handed explicitly to the
    modules split out of server.py."""

    sessions: SessionRegistry = field(default_factory=SessionRegistry)
    tools: ToolCacheState = field(default_factory=ToolCacheState)

    # Late-bound in create_combiner.
    config: CombinerConfig | None = None
    combiner: FastMCP | None = None
    # The interactive resource host (attached in asgi.create_app); its relay
    # sub-app is fetched from here by __main__'s second loopback bind.
    ui_host: "UiHost | None" = None
    # Resolved inbound bearer (None = open endpoint). The UI host's loopback
    # clients must present it on every call to /mcp/<token> — the middleware
    # treats loopback traffic exactly like any other client.
    inbound_auth_token: str | None = None
    # The combiner's own loopback base URL (http://127.0.0.1:<port>), set by
    # create_app — where locally-opened links (OAuth short links) point.
    local_origin: str | None = None
    # The port the combiner serves on, set by create_app before the config is
    # loaded (oauth.public_url "auto" without a port defaults to it).
    serve_port: int | None = None
    # web_auth (mcp_combiner.webauth): signs session cookies and widget-URL
    # tickets; None when web_auth is off.
    web_signer: Signer | None = None
    conn_manager: ConnectionManager | None = None
    proc_manager: BackingProcessManager | None = None

    # Enabled schema fixes (frozen at server creation).
    schema_fixes: frozenset[str] = frozenset()
    # Schema gates for proxied tool calls (see fastvalidate; set at server
    # creation from --input-validation / the "validation" block).
    input_validation: bool = True
    output_validation: bool = False

    # Unique per-process id surfaced via /health; a change signals a combiner
    # restart so clients re-register instances and token bindings.
    boot_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    #: The combiner__restart_server routine (registered with the meta tools);
    #: the connection monitor's automatic restarts run it too.
    restart_server: Callable[[str], Awaitable[str]] | None = None
    #: Start / stop one server (registered with the meta tools), without
    #: recording an explicit intent: what collection reconciling drives.
    start_server: Callable[[str], Awaitable[str]] | None = None
    stop_server: Callable[[str], Awaitable[str]] | None = None
    #: Explicit global server toggles since the config was (re)loaded
    #: (combiner__enable_server -> True, combiner__disable_server -> False):
    #: they win over collections, and a chat's demand never overrides an off.
    server_overrides: dict[str, bool] = field(default_factory=dict)
    #: Each server override's file ``disabled`` when it was made: a reload or
    #: handover keeps the override while the file still says the same
    #: (mcp_combiner.toggles).
    server_override_file: dict[str, bool] = field(default_factory=dict)
    #: Explicit global collection toggles: name -> (on, the file's ``enabled``
    #: when it was made). Kept on reload / handover while the file agrees.
    collection_overrides: dict[str, tuple[bool, bool]] = field(default_factory=dict)
    #: The collections' file values the handover's chats and toggles were made
    #: against (None: no handover), consumed at startup.
    handover_collections_file: dict[str, bool] | None = None
    #: wall-clock start, for the /status page's uptime.
    started_at: float = field(default_factory=time.time)
    # What the last boot's handover restored (or why it was refused) — the LLM's
    # post-restart re-orientation receipt, surfaced by /health and combiner__status.
    handover_recovery: dict[str, Any] | None = None

    # Sanctioned-handover flag: set by POST /handover/prepare (ctl restart);
    # the lifespan shutdown writes the handover payload here iff non-None.
    # No crash path can produce the file — only the flagged shutdown does.
    handover_path: str | None = None

    # Strong refs to background tasks (asyncio only keeps weak ones).
    prime_tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    notification_tasks: set[asyncio.Task[None]] = field(default_factory=set)


def stale_install_note(exc: BaseException) -> str:
    """Suffix for lazy ImportErrors in a combiner whose install vanished.

    An in-place reinstall (e.g. ``uv pip install`` replacing a copied install
    with an editable one) deletes the module directory a running combiner was
    launched from. The process keeps working — every already-imported module
    stays in memory — but its cached package still carries the dead path, so
    the first *lazy* submodule import (``from mcp_combiner import resetnotice``,
    on the first restart call) fails with "cannot import name" citing a file
    that no longer exists on disk. That reads exactly like a release bug; the
    suffix says what it actually is and names the real fix. "" when *exc* is
    not an ImportError or the package directory is still present.
    """
    if not isinstance(exc, ImportError):
        return ""
    module = sys.modules.get("mcp_combiner")
    file = getattr(module, "__file__", None)
    if not file:
        return ""
    pkg_dir = os.path.dirname(os.path.abspath(file))
    if os.path.isdir(pkg_dir):
        return ""
    return (
        f" — this combiner process is stale: the module directory it was loaded"
        f" from ({pkg_dir}) no longer exists on disk, almost certainly deleted by"
        f" an in-place reinstall. Restart the combiner itself:"
        f" `mcp-combiner restart --force` (`restart-server <name>` cannot help —"
        f" that tool call runs inside this stale process)."
    )


# The process-wide runtime. server.py and the modules extracted from it share
# this instance; tests may reset() it for isolation.
RUNTIME = CombinerRuntime()


def reset() -> None:
    """Clear all mutable state IN PLACE (test isolation).

    Container identities are preserved — server.py's historical global names
    alias these exact objects, so replacing them would silently fork state.
    """
    r = RUNTIME
    # WeakSet has no .clear() guarantee across versions of interest; rebuildable
    # only by discarding members.
    for sess in list(r.sessions.active):
        r.sessions.active.discard(sess)
    r.sessions.disabled.clear()
    r.sessions.token_sessions.clear()
    r.sessions.pending_token_filters.clear()
    r.sessions.token_hidden_tools.clear()
    r.sessions.hidden_tools.clear()
    r.sessions.token_sampling.clear()
    r.sessions.token_collections.clear()
    r.sessions.sid_collections.clear()
    r.sessions.token_forced.clear()
    r.sessions.sid_forced.clear()
    r.sessions.chat_seen.clear()
    r.server_overrides.clear()
    r.server_override_file.clear()
    r.collection_overrides.clear()
    r.handover_collections_file = None
    r.tools.cache = None
    r.tools.cache_time = 0.0
    r.tools.server_tools.clear()
    r.tools.server_seen.clear()
    r.tools.generation = 0
    r.tools.stale_grace = 30.0
    r.tools.failed_servers.clear()
    r.handover_path = None
    r.handover_recovery = None
    r.prime_tasks.clear()
    r.notification_tasks.clear()
    # Token-keyed isolated-session registry (module-level, nvim_proxy pattern).
    from mcp_combiner.isolated import REGISTRY as _isolated_registry

    _isolated_registry.reset()
