"""The client calls in flight to each upstream, and which one an upstream's
mid-call traffic belongs to (option B).

An upstream on the handshake era can send requests and notifications while a
call is in flight: an elicitation, a sampling or roots request, progress,
log messages. They arrive on the upstream client's receive loop, which knows
nothing about the client request that caused them (the SDK hands a client-side
handler only its own session, request id and meta). fastmcp's ``ProxyClient``
answers "which request?" by stashing the last call's request context on the
client and restoring it in the handler; that is private machinery the
combiner had to keep patching.

Here the middleware records each client request *in flight* per upstream
server instead, capturing only plain values inside the request (the client's
``ServerSession``, the request id, the progress token, the chat token, the
era), never a ``Context``, whose properties read context variables that are
stale on a receive loop. An upstream client built by
:mod:`mcp_combiner.upstream_clients` routes its handlers through
:func:`current`:

- one request in flight for the server (the usual case): exact;
- several from one chat: the most recent one (fastmcp's stash makes the
  same choice);
- several from different chats on a shared client: ambiguous, so the
  traffic is dropped (a question is declined) rather than sent to the wrong
  chat; a per-chat client only ever sees its own chat's calls.

Two things make even a shared client exact, where the wire allows it:

- **Stream tags** (streamable HTTP): a handshake upstream sends a call's
  mid-call traffic on that call's own POST response stream. Each call carries
  a random :attr:`Call.tag`; the session stamps it on the outgoing request,
  and the transport (:mod:`mcp_combiner.resume_transport`) strips it before
  posting and writes it into the ``_meta`` of every request and notification
  arriving on that call's stream. A handler reads it back with :func:`tag_of`.
  The tag is random, so an upstream can't name another chat's call.
- **Progress** is bound per call: the SDK delivers a call's progress to the
  callback registered with that call, which the session wraps to carry the
  call (:func:`bind_progress`) — exact on every transport.

Untagged traffic (stdio, the standalone GET stream) falls back to the rules
above.
"""

from __future__ import annotations

import contextlib
import logging
import secrets
from collections.abc import Awaitable, Callable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from itertools import count
from typing import Any

from mcp.server.session import ServerSession

logger = logging.getLogger("mcp-combiner")

_seq = count()


@dataclass(frozen=True)
class Call:
    """One client request in flight to an upstream server."""

    server: str
    session: ServerSession
    request_id: Any
    progress_token: str | int | None
    token: str | None  # the chat token (held calls are keyed by it)
    era_2026: bool
    #: The chat's group key: its token, or "sid:<Mcp-Session-Id>" for a
    #: tokenless chat. Per-chat upstream clients are keyed by it.
    chat: str | None = None
    seq: int = field(default_factory=lambda: next(_seq))
    #: Unguessable id of this call, carried on its upstream stream (stream tags).
    tag: str = field(default_factory=lambda: secrets.token_hex(12))


#: The ``_meta`` key a call's stream tag travels under (namespaced; stripped
#: before anything reaches the upstream or the chat).
TAG_KEY = "com.georgeharker.mcp-combiner/call"

_inflight: dict[str, list[Call]] = {}
#: The call this task is making (set by :func:`record`).
_active: ContextVar[Call | None] = ContextVar("combiner_call_active", default=None)
#: The call a per-call progress callback is running for (see :func:`bind_progress`).
_bound: ContextVar[Call | None] = ContextVar("combiner_call_bound", default=None)


#: Calls whose own question is out to their client (by tag -> how many): the
#: upstream side of such a call is blocked awaiting that answer, so it can't be
#: the source of a new question (see :func:`current`).
#:
#: WORKAROUND, not the fix. A shared handshake upstream's questions carry
#: nothing naming their chat (stdio has no per-call stream), so routing them is
#: inference. This only narrows the candidates, which matters most when a 2026
#: client abandons a held question (it then lingers until the hold expires). The
#: real fix is per-chat connections, ``"isolate": true`` on the server; exact
#: routing comes from stream tags (HTTP) or a 2026 upstream, whose questions
#: travel inside the call's own response.
_awaiting: dict[str, int] = {}


@contextlib.contextmanager
def awaiting_answer(call: Call) -> Iterator[None]:
    """Mark *call* as waiting for its client to answer a question."""
    _awaiting[call.tag] = _awaiting.get(call.tag, 0) + 1
    try:
        yield
    finally:
        left = _awaiting.get(call.tag, 1) - 1
        if left > 0:
            _awaiting[call.tag] = left
        else:
            _awaiting.pop(call.tag, None)


def active() -> Call | None:
    """The call being made from this context, if any."""
    return _active.get()


def bind_progress(
    call: Call, callback: Callable[..., Awaitable[None]]
) -> Callable[..., Awaitable[None]]:
    """*callback* (the SDK's per-call progress callback), running with *call*
    as :func:`current`'s answer."""

    async def bound_callback(*args: Any, **kwargs: Any) -> None:
        token = _bound.set(call)
        try:
            await callback(*args, **kwargs)
        finally:
            _bound.reset(token)

    return bound_callback


def tag_of(meta: Any) -> str | None:
    """The stream tag in an incoming message's ``_meta`` (None if untagged)."""
    if isinstance(meta, dict):
        tag = meta.get(TAG_KEY)
        if isinstance(tag, str):
            return tag
    return None


def without_tag(meta: dict[str, Any] | None) -> dict[str, Any] | None:
    """*meta* minus the stream tag (None if nothing else is left)."""
    if not isinstance(meta, dict) or TAG_KEY not in meta:
        return meta
    rest = {k: v for k, v in meta.items() if k != TAG_KEY}
    return rest or None


def capture(
    server: str, fctx: Any, token: str | None, era_2026: bool, chat: str | None = None
) -> Call | None:
    """A :class:`Call` for the request *fctx* is serving (inside the request)."""
    try:
        rc = fctx.request_context
        # fastmcp's public ``meta`` is the request's raw ``_meta`` block.
        meta = rc.meta if rc is not None else None
        progress = meta.get("progressToken") if isinstance(meta, dict) else None
        return Call(
            server=server,
            session=fctx.session,
            request_id=fctx.request_id,
            progress_token=progress,
            token=token,
            era_2026=era_2026,
            chat=chat if chat is not None else token,
        )
    except (RuntimeError, AttributeError):
        return None


@contextlib.contextmanager
def record(call: Call | None) -> Iterator[None]:
    """Record *call* as in flight for the duration of the block."""
    if call is None:
        yield
        return
    stack = _inflight.setdefault(call.server, [])
    stack.append(call)
    active_token = _active.set(call)
    try:
        yield
    finally:
        _active.reset(active_token)
        try:
            stack.remove(call)
        except ValueError:
            pass
        if not stack:
            _inflight.pop(call.server, None)


def current(server: str, chat: str | None = None, tag: str | None = None) -> Call | None:
    """The request *server*'s traffic belongs to: the call bound to a progress
    callback, else the call *tag* names, else the most recent in flight (for
    *chat*'s group key when given — a per-chat client's own chat)."""
    bound = _bound.get()
    if bound is not None and bound.server == server:
        return bound
    stack = _inflight.get(server, [])
    if tag is not None:
        for f in stack:
            if f.tag == tag:
                return f
        # The call has ended (or the tag isn't ours): nothing to route to.
        logger.debug("inflight: '%s' traffic tagged for a call no longer in flight", server)
        return None
    # A call whose question is still out is blocked on it upstream, so new
    # untagged traffic comes from another call (unless every call is waiting:
    # then keep them all, e.g. one call asking twice at once). A workaround for
    # shared connections; isolate: true is the fix (see _awaiting).
    free = [f for f in stack if f.tag not in _awaiting]
    if free:
        stack = free
    if chat is not None:
        stack = [f for f in stack if f.chat == chat]
    elif len({f.chat for f in stack}) > 1:
        # A shared client with calls from several chats in flight: nothing says
        # which one this traffic belongs to, and a wrong guess crosses chats.
        logger.warning(
            "'%s': traffic during calls from %d chats on a shared connection can't be "
            "routed to one of them; dropped (set isolate: true for this server)",
            server,
            len({f.chat for f in stack}),
        )
        return None
    if len(stack) > 1:
        logger.debug(
            "inflight: %d requests in flight to '%s'; routing to the most recent",
            len(stack),
            server,
        )
    return stack[-1] if stack else None


def ambiguous(server: str) -> bool:
    """Whether untagged traffic from *server* (a shared connection) can't be
    routed right now: calls from more than one chat are candidates. Used to
    tell the user the fix (isolate: true) instead of a bare refusal."""
    stack = _inflight.get(server, [])
    free = [f for f in stack if f.tag not in _awaiting]
    return len({f.chat for f in (free or stack)}) > 1


def reset() -> None:
    _inflight.clear()
    _awaiting.clear()
