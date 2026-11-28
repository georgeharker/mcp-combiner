"""Which client request an upstream's mid-call traffic belongs to (spike: option B).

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
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Iterator
from dataclasses import dataclass, field
from itertools import count
from typing import Any

from mcp.server.session import ServerSession

logger = logging.getLogger("mcp-combiner")

_seq = count()


@dataclass(frozen=True)
class Front:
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


_inflight: dict[str, list[Front]] = {}


def capture(
    server: str, fctx: Any, token: str | None, era_2026: bool, chat: str | None = None
) -> Front | None:
    """A :class:`Front` for the request *fctx* is serving (inside the request)."""
    try:
        rc = fctx.request_context
        # fastmcp's public ``meta`` is the request's raw ``_meta`` block.
        meta = rc.meta if rc is not None else None
        progress = meta.get("progressToken") if isinstance(meta, dict) else None
        return Front(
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
def in_flight(front: Front | None) -> Iterator[None]:
    """Record *front* as in flight for the duration of the block."""
    if front is None:
        yield
        return
    stack = _inflight.setdefault(front.server, [])
    stack.append(front)
    try:
        yield
    finally:
        try:
            stack.remove(front)
        except ValueError:
            pass
        if not stack:
            _inflight.pop(front.server, None)


def current(server: str, chat: str | None = None) -> Front | None:
    """The request *server*'s traffic belongs to: the most recent in flight
    (for *chat*'s group key when given — a per-chat client's own chat)."""
    stack = _inflight.get(server, [])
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
            "fronts: %d requests in flight to '%s'; routing to the most recent", len(stack), server
        )
    return stack[-1] if stack else None


def reset() -> None:
    _inflight.clear()
