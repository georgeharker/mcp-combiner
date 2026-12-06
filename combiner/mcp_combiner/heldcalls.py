"""Held calls: a 2026-era client in front of a handshake-era upstream.

A handshake-era upstream asks for input mid-call (``elicitation/create``) and
blocks until it is answered. A 2026-07-28 client cannot receive a
server-initiated request: it is asked by returning an ``InputRequiredResult``
and answers by retrying the call with ``inputResponses``. The combiner bridges
the two by *holding* the upstream call open across the client's requests:

1. ``ToolProcessingMiddleware`` runs the upstream call as a task, under a
   :class:`HeldCall` registered for the chat token and the request id.
2. The upstream's elicitation reaches :func:`bridged_elicitation_handler` (the
   proxy client's handler, with the original request's context restored). For
   a 2026-era request it parks the question on the held call and waits.
3. The middleware sees the question before the task finishes and returns it to
   the client as an ``InputRequiredResult`` whose ``request_state`` names the
   held call (fastmcp seals ``request_state`` on the wire).
4. The client's retry carries the answer; the middleware hands it to the
   waiting handler and waits again — for the result, or another question.

A held call belongs to the chat token that started it: a retry from another
token cannot resume it. It is cancelled after :data:`HOLD_TIMEOUT_S` (60 min by
default, ``MCP_COMBINER_HOLD_TIMEOUT``) or when its client never comes back. Held
calls do not survive a combiner restart; a retry then gets a clear "call the
tool again". Handshake-era requests never touch this module.
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from fastmcp.exceptions import ToolError
from fastmcp.tools.base import InputRequiredToolResult
from mcp.types import (
    InputRequest,
    InputRequiredResult,
    InputResponse,
    InputResponses,
)

logger = logging.getLogger("mcp-combiner")


def _hold_timeout() -> float:
    try:
        return float(os.environ["MCP_COMBINER_HOLD_TIMEOUT"])
    except (KeyError, ValueError):
        return 3600.0


#: How long a held call waits for its client to come back with an answer.
HOLD_TIMEOUT_S = _hold_timeout()

STATE_PREFIX = "held:"
_TOKEN_HEADER = "x-mcp-combiner-session"


@dataclass
class _Ask:
    """One question the upstream is blocked on (elicitation, sampling or roots)."""

    key: str
    request: InputRequest
    answer: asyncio.Future[InputResponse | None]


#: Wraps a held call's question in the fastmcp result type of its request
#: (tools/call, resources/read or prompts/get).
Wrap = Callable[[InputRequiredResult], Any]


@dataclass
class HeldCall:
    """An upstream call kept running across a 2026-era client's requests."""

    token: str | None
    origin_request_id: str
    wrap: Wrap = InputRequiredToolResult
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    task: asyncio.Task[Any] | None = None
    asks: asyncio.Queue[_Ask] = field(default_factory=asyncio.Queue)
    pending: dict[str, _Ask] = field(default_factory=dict)
    expiry: asyncio.TimerHandle | None = None
    #: The tag of the client call this is held for (inflight.Call.tag): unique
    #: per call, unlike (token, request id), which a reconnected client or two
    #: tokenless chats can repeat.
    call_tag: str | None = None


_by_id: dict[str, HeldCall] = {}
_by_origin: dict[tuple[str | None, str], HeldCall] = {}
_by_call: dict[str, HeldCall] = {}


def _register(held: HeldCall) -> None:
    _by_id[held.id] = held
    _by_origin[(held.token, held.origin_request_id)] = held
    if held.call_tag is not None:
        _by_call[held.call_tag] = held
    held.expiry = asyncio.get_running_loop().call_later(HOLD_TIMEOUT_S, _expire, held.id)


def _forget(held: HeldCall) -> None:
    _by_id.pop(held.id, None)
    if _by_origin.get((held.token, held.origin_request_id)) is held:
        del _by_origin[(held.token, held.origin_request_id)]
    if held.call_tag is not None and _by_call.get(held.call_tag) is held:
        del _by_call[held.call_tag]
    if held.expiry is not None:
        held.expiry.cancel()
    for ask in held.pending.values():
        if not ask.answer.done():
            ask.answer.cancel()


def _expire(held_id: str) -> None:
    held = _by_id.get(held_id)
    if held is None:
        return
    logger.info("held call %s expired waiting for its client; cancelling", held_id[:8])
    _forget(held)
    if held.task is not None and not held.task.done():
        held.task.cancel()


def reset() -> None:
    """Cancel every held call (tests; combiner shutdown)."""
    for held in list(_by_id.values()):
        _forget(held)
        if held.task is not None and not held.task.done():
            held.task.cancel()


def resumes(request_state: str | None) -> bool:
    """Whether a request is the retry of a held call (skip the first-leg gates)."""
    return request_state is not None and request_state.startswith(STATE_PREFIX)


async def start(
    run: Callable[[], Awaitable[Any]],
    token: str | None,
    request_id: str,
    wrap: Wrap = InputRequiredToolResult,
    call_tag: str | None = None,
) -> Any:
    """Run an upstream request for a 2026-era client, holding it if it asks.
    *wrap* puts a question in the request's own fastmcp result type. *call_tag*
    names the in-flight call the upstream's questions arrive under (default:
    the active one, for callers that record it before starting)."""
    from mcp_combiner import inflight

    if call_tag is None:
        active = inflight.active()
        call_tag = active.tag if active is not None else None
    held = HeldCall(
        token=token,
        origin_request_id=request_id,
        wrap=wrap,
        call_tag=call_tag,
    )
    _register(held)

    async def _run() -> Any:
        return await run()

    held.task = asyncio.create_task(_run(), name=f"held-call-{held.id[:8]}")
    return await _await_outcome(held)


async def resume(request_state: str, token: str | None, responses: InputResponses | None) -> Any:
    """Continue a held call from its client's retry."""
    held = _by_id.get(request_state.removeprefix(STATE_PREFIX))
    if held is None or held.token != token:
        raise ToolError(
            "This call was paused waiting for input and is no longer available "
            "(it expired, or the combiner restarted). Call the tool again."
        )
    answered = responses or {}
    logger.debug(
        "held call %s resumed: pending=%s answered=%s",
        held.id[:8],
        sorted(held.pending),
        {k: (type(v).__name__, getattr(v, "action", None)) for k, v in answered.items()},
    )
    for key, ask in list(held.pending.items()):
        if not ask.answer.done():
            ask.answer.set_result(answered.get(key))
        del held.pending[key]
    return await _await_outcome(held)


async def _await_outcome(held: HeldCall) -> Any:
    """The call's result, or an InputRequiredResult for its next question."""
    task = held.task
    if task is None:
        raise RuntimeError("held call has no task (start() sets it before waiting)")
    next_ask = asyncio.ensure_future(held.asks.get())
    try:
        done, _ = await asyncio.wait({task, next_ask}, return_when=asyncio.FIRST_COMPLETED)
    except asyncio.CancelledError:
        # The client cancelled its request (or went away) while the upstream
        # call was running: cancel that too, and forget the held call. Only
        # this wait is ever cancelled -- a question returns instead -- so this
        # is never a call the client still means to answer.
        task.cancel()
        _forget(held)
        raise
    finally:
        if not next_ask.done():
            next_ask.cancel()
    if next_ask in done and not task.done():
        ask = next_ask.result()
        held.pending[ask.key] = ask
        return held.wrap(
            InputRequiredResult(
                input_requests={ask.key: ask.request},
                request_state=STATE_PREFIX + held.id,
            )
        )
    if next_ask in done:  # both finished: the question is moot
        ask = next_ask.result()
        if not ask.answer.done():
            ask.answer.cancel()
    _forget(held)
    return task.result()  # re-raises the upstream call's own exception


async def _park(held: HeldCall, kind: str, request: InputRequest) -> InputResponse | None:
    """Hand *request* to the held call's client; its answer, or ``None`` when
    it never came (expired, abandoned, or the retry didn't answer it)."""
    ask = _Ask(
        key=f"{kind}-{uuid.uuid4().hex[:8]}",
        request=request,
        answer=asyncio.get_running_loop().create_future(),
    )
    await held.asks.put(ask)
    try:
        return await ask.answer
    except asyncio.CancelledError:
        return None


def held_for(token: str | None, request_id: object, call_tag: str | None = None) -> HeldCall | None:
    """The held call for a 2026 client's request: by the call's own tag when
    given (unique), else by chat token and request id. A held call made for a
    different call never matches, even under the same token and request id
    (a reconnected client reusing ids, or two tokenless chats)."""
    if call_tag is not None and call_tag in _by_call:
        return _by_call[call_tag]
    held = _by_origin.get((token or None, str(request_id)))
    if held is not None and call_tag is not None and held.call_tag not in (None, call_tag):
        return None
    return held


async def park(held: HeldCall, kind: str, request: InputRequest) -> InputResponse | None:
    """Hand *request* to *held*'s client (see :func:`_park`)."""
    return await _park(held, kind, request)
