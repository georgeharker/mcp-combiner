"""Upstream clients the combiner builds itself (spike: option B).

Plain ``fastmcp.Client`` instances, with every handler passed to the
constructor, so nothing is patched after construction and fastmcp has nothing
to re-bind. They replace fastmcp's ``ProxyClient`` / ``StatefulProxyClient``
(and the private hooks the combiner used to steer them) behind a public
``ProxyProvider``. An upstream's mid-call traffic is routed to the client
request it belongs to through :mod:`mcp_combiner.inflight`:

- elicitation / sampling / roots: a 2026 client's request parks the question
  on its held call (:mod:`mcp_combiner.heldcalls`); a handshake client is
  asked live (:func:`mcp_combiner.asks.ask_live`);
- progress and log messages: forwarded to that request;
- resource notifications: :class:`mcp_combiner.notifications._ResourceNotifyHandler`.

:class:`PersistentClient` keeps one such client connected for a server and
hands it to ``ProxyProvider`` (fastmcp's ``Client`` is reentrant: a call's
``async with`` nests inside the connection held here).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, cast

import mcp.types as mt
from fastmcp import Client
from fastmcp.client.logging import LogMessage
from fastmcp.client.transports import ClientTransport

from mcp_combiner import inflight

logger = logging.getLogger("mcp-combiner")


def _call(server: str, token: str | None, meta: Any = None) -> inflight.Call | None:
    """The call *server*'s traffic belongs to (*meta*: the traffic's ``_meta``,
    carrying the call's stream tag when the transport tags streams)."""
    return inflight.current(server, token, inflight.tag_of(meta))


def _untagged(request: mt.InputRequest) -> mt.InputRequest:
    """*request* without the stream tag (it never reaches the chat)."""
    params = getattr(request, "params", None)
    if params is None or inflight.tag_of(params.meta) is None:
        return request
    return request.model_copy(
        update={"params": params.model_copy(update={"meta": inflight.without_tag(params.meta)})}
    )


async def _ask(
    server: str, token: str | None, kind: str, request: mt.InputRequest, meta: Any = None
) -> mt.InputResponse | None:
    """Put *request* to the client request in flight for *server*."""
    from mcp_combiner import asks, heldcalls

    call = _call(server, token, meta)
    request = asks.tag_server(_untagged(request), server)
    if call is None:
        if token is None and inflight.tag_of(meta) is None and inflight.ambiguous(server):
            # Say what fixes it: the upstream turns this into its tool's error,
            # which is what the user sees.
            raise RuntimeError(
                f"'{server}' asked a question while calls from several chats were in "
                f"flight on its shared connection, so the combiner can't tell which chat "
                f"it is for. Set \"isolate\": true on '{server}' in the combiner's "
                "config to give each chat its own connection."
            )
        logger.info("'%s' asked for input with no client request in flight; declining", server)
        return None
    from mcp_combiner import sampling_policy

    # The chat's sampling policy: refused here ("no") or context cut, before
    # the client hears of it.
    request = sampling_policy.gate(request, call.token)
    # Workaround for shared handshake upstreams (see inflight.awaiting_answer).
    with inflight.awaiting_answer(call):
        if call.era_2026:
            held = heldcalls.held_for(call.token, call.request_id, call.tag)
            if held is None:
                return None
            return await heldcalls.park(held, kind, request)
        return await asks.ask_live(call, request)


async def _roots_from_chat(connection: Any) -> mt.ListRootsResult | None:
    """Ask the chat behind *connection* for its roots over its standalone
    channel (handshake clients only; a 2026 client can't be sent requests)."""
    from mcp.server.connection import Connection

    if not isinstance(connection, Connection) or not connection.has_standalone_channel:
        return None
    caps = connection.client_capabilities
    if caps is None or caps.roots is None:
        return None
    try:
        return await connection.send_request(mt.ListRootsRequest())
    except Exception as exc:  # a 2026 connection refuses; a gone chat fails
        logger.debug("roots/list to the chat failed: %s", exc)
        return None


def handlers(server: str, *, token: str | None = None, target: Any = None) -> dict[str, Any]:
    """``fastmcp.Client`` keyword arguments routing *server*'s traffic to the
    client request in flight (for *token*'s chat, on a per-chat client, whose
    resource notifications go to *target* — the chat's connection)."""
    from mcp_combiner.notifications import _ResourceNotifyHandler

    async def elicitation(
        message: str, response_type: type, params: mt.ElicitRequestParams, context: Any
    ) -> mt.ElicitResult:
        answer = await _ask(server, token, "elicit", mt.ElicitRequest(params=params), params.meta)
        return answer if isinstance(answer, mt.ElicitResult) else mt.ElicitResult(action="cancel")

    async def sampling(
        messages: list[mt.SamplingMessage], params: mt.CreateMessageRequestParams, context: Any
    ) -> mt.CreateMessageResult | mt.CreateMessageResultWithTools:
        answer = await _ask(
            server, token, "sample", mt.CreateMessageRequest(params=params), params.meta
        )
        if isinstance(answer, mt.CreateMessageResult | mt.CreateMessageResultWithTools):
            return answer
        raise RuntimeError(
            "The sampling request reached no client: the chat's call ended or was "
            "abandoned, or it couldn't be told which chat asked (see the combiner log)"
        )

    async def roots(context: Any) -> list[mt.Root]:
        answer: mt.InputResponse | None
        meta = getattr(context, "meta", None)
        if _call(server, token, meta) is None and target is not None:
            # No call in flight (e.g. the upstream re-reads roots after the chat
            # said they changed): a per-chat client asks its own chat directly.
            answer = await _roots_from_chat(target)
        else:
            answer = await _ask(server, token, "roots", mt.ListRootsRequest(), meta)
        if isinstance(answer, mt.ListRootsResult):
            return list(answer.roots)
        raise RuntimeError("The client did not answer the roots request")

    async def progress(value: float, total: float | None, message: str | None) -> None:
        call = _call(server, token)
        if call is None or call.progress_token is None:
            return
        with contextlib.suppress(Exception):
            await call.session.send_progress_notification(
                progress_token=call.progress_token,
                progress=value,
                total=total,
                message=message,
                related_request_id=str(call.request_id),
            )

    async def log(message: LogMessage) -> None:
        call = _call(server, token, message.meta)
        if call is None:
            return
        data = message.data
        if isinstance(data, dict) and isinstance(data.get("msg"), str):
            text: Any = data["msg"]
        else:
            text = data if isinstance(data, str) else json.dumps(data)
        with contextlib.suppress(Exception):
            await call.session.send_log_message(
                level=message.level,
                data=text,
                logger=message.logger,
                related_request_id=call.request_id,
            )

    return {
        "elicitation_handler": elicitation,
        "sampling_handler": sampling,
        "roots": roots,
        "progress_handler": progress,
        "log_handler": log,
        "message_handler": _ResourceNotifyHandler(server, target=target, target_token=token),
    }


def build(
    server: str,
    transport: ClientTransport,
    *,
    mode: str,
    token: str | None = None,
    target: Any = None,
    **extra: Any,
) -> Client[Any]:
    """The one way the combiner makes an upstream client: a plain
    ``fastmcp.Client`` with every handler passed to the constructor.

    Questions (elicitation / sampling / roots) depend on the upstream's era:
    a 2026 upstream asks by returning ``InputRequiredResult``, which fastmcp's
    proxy answers through these callbacks inside the client's request, so they
    are :mod:`mcp_combiner.asks`' (which keep the URL re-poll and round-cap
    rules); a handshake upstream asks mid-call on the receive loop, so they
    route through :mod:`mcp_combiner.inflight`. Progress, logs and resource
    notifications route the same way for both; for a per-chat client, to
    *token*'s chat and its connection *target*.
    """
    from mcp_combiner import asks
    from mcp_combiner.upstream_session import SessionClassTransport, session_class_for

    if not isinstance(transport, SessionClassTransport):
        raise TypeError(
            f"upstream '{server}': build() needs one of the Upstream*Transport classes "
            f"(got {type(transport).__name__})"
        )
    transport.session_class = session_class_for(server)

    kwargs = handlers(server, token=token, target=target)
    if mode not in ("legacy", "auto"):  # an explicit 2026 revision
        kwargs.update(asks.client_kwargs(True))
    kwargs.update(extra)
    client: Client[Any] = Client(transport, mode=mode, **kwargs)
    return client


class PersistentClient:
    """One connected client for a server, (re)connected on demand.

    The factory to hand ``ProxyProvider``: it returns the connected client,
    connecting first when it isn't (first use, or after the process died).
    """

    def __init__(self, server: str, make: Any) -> None:
        self._server = server
        self._make = make
        self._client: Client[Any] | None = None
        self._stack: contextlib.AsyncExitStack | None = None
        self._lock = asyncio.Lock()

    async def __call__(self) -> Client[Any]:
        client = self._client
        if client is not None and client.is_connected():
            return client
        async with self._lock:
            client = self._client
            if client is not None and client.is_connected():
                return client
            await self._drop()
            client = self._make()
            if not isinstance(client, Client):
                raise TypeError(f"upstream client factory for '{self._server}' returned {client!r}")
            stack = contextlib.AsyncExitStack()
            await stack.enter_async_context(client)
            self._client, self._stack = client, stack
            logger.info("Upstream '%s': persistent client connected", self._server)
            return client

    async def _drop(self) -> None:
        stack, self._stack, self._client = self._stack, None, None
        if stack is not None:
            try:
                await stack.aclose()
            except Exception:  # noqa: BLE001 — closing never fails the caller
                logger.warning(
                    "Upstream '%s': closing the old client failed", self._server, exc_info=True
                )

    async def close(self) -> None:
        async with self._lock:
            await self._drop()


#: The persistent clients this process holds, by server (closed on stop/remount).
_persistent: dict[str, PersistentClient] = {}


def persistent(server: str, make: Callable[[], Client[Any]]) -> PersistentClient:
    """The persistent client for a server with one shared connection
    (``isolate: false``, or a tokenless chat), replacing — and closing — any
    earlier one. *make* builds a fresh client (via :func:`build`)."""
    close_server_soon(server)
    holder = PersistentClient(server, make)
    _persistent[server] = holder
    return holder


def persistent_stdio(
    server: str, command: str, args: list[str], env: dict[str, str] | None, mode: str
) -> PersistentClient:
    """:func:`persistent` for a stdio *server*."""
    from mcp_combiner.upstream_session import UpstreamStdioTransport

    def make() -> Client[Any]:
        # keep_alive off: the holder keeps this client entered for its whole
        # life, so leaving that context (close, remount, restart) must end the
        # process. With fastmcp's default (on) it only ended the session and
        # the old process ran on beside its replacement: each restart_server
        # leaked one.
        transport = UpstreamStdioTransport(command=command, args=args, env=env, keep_alive=False)
        return build(server, transport, mode=mode)

    return persistent(server, make)


def close_server_soon(server: str) -> None:
    """Close *server*'s persistent client, if it has one (stop / remount)."""
    holder = _persistent.pop(server, None)
    if holder is None:
        return
    try:
        asyncio.get_running_loop().create_task(holder.close(), name=f"close-{server}")
    except RuntimeError:
        pass


async def close_server(server: str) -> None:
    holder = _persistent.pop(server, None)
    if holder is not None:
        await holder.close()


def connection_closed(exc: BaseException) -> bool:
    """Whether *exc* (or anything it wraps) is the upstream's connection closing:
    the SDK's CONNECTION_CLOSED error, or a dead transport. A plain client keeps
    reporting is_connected() after its stdio process dies, so this is the signal."""
    from mcp.shared.exceptions import MCPError
    from mcp.types import CONNECTION_CLOSED

    from mcp_combiner.toolcache import _is_transport_dead

    return any(
        (isinstance(e, MCPError) and e.error.code == CONNECTION_CLOSED) or _is_transport_dead(e)
        for e in exception_chain(exc)
    )


def exception_chain(exc: BaseException) -> list[BaseException]:
    """*exc* and everything it wraps (``__cause__``, else ``__context__``),
    each once: a chain can loop back on itself, and walking it without this
    guard spins forever — synchronously, freezing the event loop."""
    chain: list[BaseException] = []
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        chain.append(cur)
        cur = cur.__cause__ or cur.__context__
    return chain


async def reset_server(server: str) -> bool:
    """Drop *server*'s connected persistent client (its process died) so the
    next call connects afresh. Returns whether there was one to drop."""
    holder = _persistent.get(server)
    if holder is None:
        return False
    async with holder._lock:
        await holder._drop()
    logger.warning("Upstream '%s': connection closed; reconnecting on the next call", server)
    return True


async def pin(client: Client[Any], timeout: float | None = None) -> None:
    """Keep *client* connected across the proxy's per-call contexts: enter it
    once and never exit (``Client.close()`` forces the disconnect). Bounded:
    an upstream that is down or mid-restart fails the connect (the caller
    drops the client; the next call tries again) instead of hanging it."""
    from mcp_combiner.connections import _CONNECT_TIMEOUT

    enter = cast(Callable[[], Awaitable[Any]], client.__aenter__)  # fastmcp: untyped
    await asyncio.wait_for(enter(), timeout=timeout or _CONNECT_TIMEOUT)


# ── the calling chat's client for a server (beyond calls) ───────────
#
# ProxyProvider only proxies tools, resources and prompts. Subscriptions,
# completions and roots changes go to the same upstream connection the chat's
# calls use, found through the server's own client factory (the one its
# FastMCPProxy holds), so a per-chat server resolves to the chat's client.

_factories: dict[str, Any] = {}


def record_factory(server: str, proxy: Any) -> None:
    """Remember *server*'s client factory (its proxy's public client_factory)."""
    factory = getattr(proxy, "client_factory", None)
    if factory is None:
        _factories.pop(server, None)
    else:
        _factories[server] = factory


def forget_factory(server: str) -> None:
    _factories.pop(server, None)


@contextlib.asynccontextmanager
async def chat_client(server: str) -> AsyncIterator[Client[Any]]:
    """The calling chat's connected client for *server* (inside a request)."""
    import inspect

    factory = _factories.get(server)
    if factory is None:
        raise LookupError(f"server '{server}' is not mounted")
    client = factory()
    if inspect.isawaitable(client):
        client = await client
    if not isinstance(client, Client):
        raise TypeError(f"client factory for '{server}' returned {client!r}")
    async with client:
        yield client
