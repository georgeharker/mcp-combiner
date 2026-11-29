# Option B: the combiner owns its upstream clients

Status: **spike, for go/no-go review** (branch `spike/own-upstream-clients`, on top of `fastmcp-4.2.6`).

![ownership](../assets/upstream-clients-option-b.png)

## The shape

fastmcp stays in charge of everything a server does: `FastMCPProxy` / `ProxyProvider`, mounting and
prefixing, listing, the skills provider (`skills=True`), middleware. The combiner replaces one layer:
**the upstream client**. Each one is a plain public `fastmcp.Client`, built in a single place
(`upstream_clients.build()`), with its handlers (sampling, elicitation, roots, log, progress,
messages) passed **at construction**. Before, we subclassed fastmcp's `ProxyClient` /
`StatefulProxyClient` and rewired handlers after the fact through private hooks.

| | fastmcp as is | combiner |
|---|---|---|
| serving, mounting, listing, skills | ✓ | |
| per-chat client factory, park/resume/expire | | `isolated.py` |
| building the client, its handlers | `Client` (public) | `upstream_clients.py` |
| which call a mid-call request belongs to | | `fronts.py` |
| asking the chat / holding the call | | `asks.py`, `heldcalls.py` |
| session class (tolerant, per-server) | via public `transport_options` | `upstream_session.SessionClassTransport` |

## Handshake upstreams: one connection per chat (behaviour change)

![connections](../assets/flow-connections.png)

A handshake-era upstream's mid-call request (elicitation, sampling, roots) says nothing about which
call it belongs to. It does arrive on a connection, though. If every chat has its own connection,
routing is exact. So handshake **HTTP** upstreams are now **isolated by default**:

- HTTP: N chats → N upstream sessions (one process). Cheap.
- stdio: **shared by default** (revised 2026-11-28). `isolate: true` opts a stdio server into
  N chats → N connections → N processes. Per-chat processes break servers that hold something
  exclusive: an embedded database lock (cribsheet in `--no-daemon` mode), a fixed port
  (ableton-osc), a single app instance. Testing skills against cribsheet hit exactly this.
- `isolate: false` opts out: one shared client. How a call is found then depends on the transport
  (see below). Anything that still can't be attributed is **declined with a warning**, never
  guessed.
- 2026 upstreams are never isolated. They ask inside the call's own response and own their sessions.

### Shared clients: stream tags and per-call progress

Two mechanisms make most traffic on a shared client exact:

- **Stream tags (streamable HTTP).** A handshake upstream sends a call's questions, logs and
  progress on that call's own POST response stream. Each call gets a random tag. The session
  stamps it into the outgoing request's `_meta`. Our SDK transport subclass (`CallTaggingTransport`)
  strips it before posting, so the upstream never sees it, and writes it into the `_meta` of
  everything that arrives on that stream. Handlers look the call up by tag; the tag is removed
  before a question is forwarded to the chat. The tag is random, so an upstream can't name another
  chat's call.
- **Per-call progress (every transport).** The SDK delivers progress to the callback registered
  with that call. The session wraps that callback with the call's front, so progress is exact even
  on stdio.

What's left ambiguous: questions and logs on a **shared stdio** client (one pipe, nothing to tag),
and anything an HTTP upstream sends on its standalone GET stream instead of the call's stream.

## A mid-call question

![question](../assets/flow-question.png)

`fronts` records each call in flight per server, keyed by chat (`token`, or `sid:<Mcp-Session-Id>`).
When a question arrives, the client's handler looks up the call and `asks` answers it:

- live, for a handshake chat;
- as `InputRequiredResult`, holding the upstream call, for a 2026 chat.

**New since the last review:** when there is *no* call in flight (an upstream re-reading roots after
`roots/list_changed`), a per-chat client asks its own chat directly over the chat's standalone
channel (public `Connection.send_request`). A shared client still declines.

## What else changed on the branch

- Forwarded to the chat's own upstream: completion/complete, roots/list_changed, resource
  subscribe/unsubscribe.
- Notification forwarding fixed (a fastmcp 4.2.6 regression; handled on `fastmcp-4.2.6`).
- Removed: `forwarding_factory`, `attach_*_forwarding`, `_prepare_session`, `use_tolerant_session`,
  the `DOWNSTREAM_REQUEST` ctxvar, bridged handlers, `bind_bridged_asks`, about 250 lines of
  post-hoc rewiring.
- `exception_chain` is cycle-safe. A cyclic `__context__` used to freeze the event loop.

## Private fastmcp surface: before → after

Gone: `ProxyClient` / `StatefulProxyClient` subclassing, `_create_client_factory`, handler
re-binding on cloned clients, `client._disconnect(force=True)` (now `Client.close()`),
`_transport_options` writes, `_merge_forwardable_http_headers`, `rc._srctx.meta` (now public `rc.meta`).

Left, all small and read-only or registration-only:

| use | where | why it's still there | risk |
|---|---|---|---|
| `rc._srctx.params` | `asks.wire_params`, `listpaging` | raw request params (`input_responses`, `request_state`, cursor) have no public accessor; fastmcp documents `_srctx` as the "escape hatch" and uses it itself | low |
| `combiner._mcp_server.add_request_handler` / `add_notification_handler` | `era`, `listen`, `passthrough`, `upstream_listen` | register methods fastmcp doesn't route (subscribe, completion, roots changed, era probe) | medium: the attribute is stable across 3.x–4.x, but private |
| `CatalogProxyProvider._get_client` override | `proxyfactory` | list through the shared connection instead of opening a per-chat client to list | medium: protected method on a public class |
| `_ForwardingClientSession` subclass | `upstream_session.TolerantClientSession` | tolerate upstreams' malformed notifications; keep fastmcp's forwarding | medium |
| SDK `StreamableHTTPTransport._handle_post_request` override | `resume_transport.CallTaggingTransport` | stream tags: the only place a POST's response stream and its request meet | medium: wraps the method and calls super; the shared-HTTP tests break loudly if it moves |

Suggested follow-up: contract tests that fail loudly on a fastmcp/SDK upgrade if any of these
move, plus upstream PRs for the first two (see `upstream-pr-drafts.md`).

## Cost

About 630 lines of ours (`upstream_clients` 365, `fronts` 128, session/transport classes) replace
about 270 lines of fastmcp `ProxyClient` we used to inherit. The rest of the diff against `main` is
the 4.2.6 upgrade and the forwarding additions.

## Risks / things to watch

1. **stdio process count** (only with `isolate: true`). Each chat gets its own process. Parked
   clients expire on TTL, but a burst of chats means a burst of processes.
2. **Stateful HTTP upstreams that assumed one session** now see one per chat. That's correct for
   per-chat state, but servers that cache per session will warm N times.
3. Shared **stdio** clients still decline questions when two chats' calls overlap (warning, never a
   silent misroute). Shared HTTP clients route exactly via stream tags; progress is exact everywhere.
4. Not yet run: the opt-in Claude Code live tests (need George's session).

## Verification

Full suite: 909 passed, 1 skipped (11 tests of removed helpers deleted). ruff and mypy clean.
`test_upstream_audit.py` exercises every upstream→chat path against the mock (`--era-asks`):
progress, logging, elicitation, sampling, roots (in-call and out-of-call), completion,
subscriptions.

## Decision needed

- **Go:** merge `fastmcp-4.2.6` + this spike, then build combiner-served skills on
  `ProxyProvider(skills=True)`.
- **No-go:** keep `fastmcp-4.2.6` alone (option A: private hooks updated for 4.2.6); skills still
  possible but the rewiring hooks stay.
