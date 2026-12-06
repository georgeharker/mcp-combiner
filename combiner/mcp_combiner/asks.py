"""Era-neutral asks: what the combiner does when one side asks for input and
the other side speaks the other protocol era.

The handshake era asks with a server-initiated request (``elicitation/create``,
``sampling/createMessage``, ``roots/list``) and blocks until it is answered.
The 2026-07-28 revision asks by *returning* an ``InputRequiredResult``; the
client answers by retrying the request with ``inputResponses`` and the echoed
``requestState``. Same era on both sides needs nothing: fastmcp's proxy relays
the asks unchanged. This module holds the parts that cross eras:

- **A handshake client, a 2026 upstream** (:func:`drive_upstream_asks`): each
  request in the upstream's ``InputRequiredResult`` is put to the client live
  (:func:`ask_live`), and the request is repeated upstream with the answers
  until it returns a real result. A URL-mode ask the user accepted is not asked
  again while the browser step runs: the combiner re-polls the upstream for up
  to :func:`url_ask_wait` seconds, then hands the client ``-32042``.
- **Continuation state for 2026 clients** (:func:`wrap_state`, :func:`classify`):
  an upstream's ``requestState`` goes downstream as ``up:<server>:<state>`` so
  it can't collide with the combiner's own continuations (``held:``,
  ``consent:``, ``restart:``, ``redo:``) or be replayed against another server.
- **The wire params** a retry's answers ride on (:func:`set_continuation`).

The other direction (a 2026 client, a handshake upstream) is
:mod:`mcp_combiner.heldcalls`.
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal, TypeVar

import mcp.types as mt
from fastmcp.exceptions import ToolError
from fastmcp.prompts.base import InputRequiredPromptResult
from fastmcp.resources.base import InputRequiredResourceResult
from fastmcp.server.context import Context
from fastmcp.tools.base import InputRequiredToolResult
from mcp.server.validation import (
    validate_sampling_tools,
    validate_tool_use_result_messages,
    wants_sampling_tools,
)
from mcp.shared.exceptions import UrlElicitationRequiredError
from mcp.shared.message import ServerMessageMetadata

logger = logging.getLogger("mcp-combiner")

#: Bound on ask rounds for one request (an upstream that keeps asking). A URL
#: ask re-polled while its browser step runs doesn't count: time bounds that.
MAX_INPUT_ROUNDS = 8

UP_PREFIX = "up:"
REDO_PREFIX = "redo:"
HELD_PREFIX = "held:"

#: Any of fastmcp's "this leg asks for input" results.
InputRequiredAny = (InputRequiredToolResult, InputRequiredResourceResult, InputRequiredPromptResult)

R = TypeVar("R")


def url_ask_wait() -> float:
    """How long an accepted URL ask is re-polled before falling back to -32042
    (``MCP_COMBINER_URL_ASK_WAIT`` seconds, default 300)."""
    try:
        return max(0.0, float(os.environ["MCP_COMBINER_URL_ASK_WAIT"]))
    except (KeyError, ValueError):
        return 300.0


# ── continuation state (2026 clients) ─────────────────────────────


def wrap_state(server: str, state: str | None) -> str:
    """The ``requestState`` a 2026 client gets for *server*'s own *state*.
    Always a string, so the retry is recognised as a continuation even when
    the upstream sent no state of its own."""
    return f"{UP_PREFIX}{server}" if state is None else f"{UP_PREFIX}{server}:{state}"


def redo_state(server: str) -> str:
    """A continuation that re-runs the request fresh (after a URL step)."""
    return f"{REDO_PREFIX}{server}"


Kind = Literal["first", "held", "up", "redo", "own"]


@dataclass(frozen=True)
class Continuation:
    """What a 2026-era request's ``requestState`` says it continues."""

    kind: Kind
    rest: str = ""  # after the prefix: "<server>[:<state>]" for up/redo

    def owned_by(self, server: str | None) -> bool:
        """Whether this up:/redo: continuation belongs to *server*."""
        return server is not None and (self.rest == server or self.rest.startswith(server + ":"))

    def inner(self, server: str) -> str | None:
        """The upstream's own state inside an ``up:`` continuation."""
        tail = self.rest[len(server) :]
        return tail[1:] if tail.startswith(":") else None

    @property
    def skips_gates(self) -> bool:
        """The first leg already passed consent and input validation."""
        return self.kind in ("held", "up", "redo")


def classify(state: str | None) -> Continuation:
    if state is None:
        return Continuation("first")
    for prefix, kind in ((HELD_PREFIX, "held"), (UP_PREFIX, "up"), (REDO_PREFIX, "redo")):
        if state.startswith(prefix):
            return Continuation(kind, state[len(prefix) :])  # type: ignore[arg-type]
    return Continuation("own")  # consent:, restart:, or nothing we recognise


def input_required_of(result: object) -> mt.InputRequiredResult | None:
    """The ``InputRequiredResult`` a leg's result carries, if it asks."""
    if isinstance(result, InputRequiredAny):
        return result.input_required
    return None


def rewrap(result: object, ask: mt.InputRequiredResult) -> Any:
    """*ask* in the same fastmcp wrapper as *result*."""
    if isinstance(result, InputRequiredResourceResult):
        return InputRequiredResourceResult(ask)
    if isinstance(result, InputRequiredPromptResult):
        return InputRequiredPromptResult(ask)
    return InputRequiredToolResult(ask)


#: ``_meta`` key naming the upstream server an input request came from, on the
#: live requests the combiner puts to handshake clients: the client can say who
#: is asking (a sampling approval, say) instead of "a server". The 2026 wire
#: schema has no ``_meta`` on input requests (the SDK's serializer drops it), so
#: a 2026 client learns the asker from the tool call the ask arrived in.
SERVER_META_KEY = "com.georgeharker.mcp-combiner/server"


def tag_server(request: mt.InputRequest, server: str) -> mt.InputRequest:
    """*request* with ``_meta`` naming *server* (other ``_meta`` kept)."""
    params = request.params
    if params is None:  # roots/list may come without params
        params = mt.RequestParams()
    meta = dict(params.meta or {})
    meta[SERVER_META_KEY] = server
    return request.model_copy(update={"params": params.model_copy(update={"meta": meta})})


def wrap_upstream(result: R, server: str) -> R:
    """Namespace an upstream ask's ``requestState`` for a 2026 client, its
    sampling asks under the chat's sampling policy."""
    from mcp_combiner import sampling_policy

    ask = input_required_of(result)
    if ask is None:
        return result
    token = sampling_policy.chat_token_of_request()
    wrapped = mt.InputRequiredResult(
        input_requests={
            key: sampling_policy.gate(request, token)
            for key, request in (ask.input_requests or {}).items()
        },
        request_state=wrap_state(server, ask.request_state),
    )
    return rewrap(result, wrapped)  # type: ignore[no-any-return]


def url_asks(error: UrlElicitationRequiredError, server: str) -> mt.InputRequiredResult:
    """A ``-32042`` as a 2026-era ask: the URL elicitations as input requests;
    the retry (``redo:``) runs the request again once the user has been."""
    requests: dict[str, mt.InputRequest] = {}
    for i, el in enumerate(error.elicitations):
        requests[f"url-{i}"] = mt.ElicitRequest(
            params=mt.ElicitRequestURLParams(message=el.message, url=el.url)
        )
    return mt.InputRequiredResult(input_requests=requests, request_state=redo_state(server))


# ── the wire request a retry's answers ride on ─────────────────────


def wire_params(fctx: Context | None) -> dict[str, Any] | None:
    """The current wire request's raw params dict, shared by every fastmcp
    ``Context`` of this request (the mounted proxy's included): it is where
    ``input_responses`` / ``request_state`` are parsed from."""
    if fctx is None:
        return None
    rc = fctx.request_context
    params = rc._srctx.params if rc is not None else None
    return params if isinstance(params, dict) else None


def set_continuation(
    params: dict[str, Any] | None, responses: dict[str, Any] | None, state: str | None
) -> None:
    """Make the request carry *responses* / *state* (``None`` removes them)."""
    if params is None:
        return
    if responses is None:
        params.pop("inputResponses", None)
    else:
        params["inputResponses"] = responses
    if state is None:
        params.pop("requestState", None)
    else:
        params["requestState"] = state


def _dump(response: mt.InputResponse) -> dict[str, Any]:
    return response.model_dump(by_alias=True, mode="json", exclude_none=True)


# ── a handshake client: ask live ──────────────────────────────────


def _gate_sampling(request: mt.InputRequest) -> mt.InputRequest:
    """The chat's sampling policy on a live ask (sampling_policy.gate)."""
    from mcp_combiner import sampling_policy

    return sampling_policy.gate(request, sampling_policy.chat_token_of_request())


def _unsupported(what: str) -> ToolError:
    return ToolError(f"The upstream asked for {what}, which this client doesn't support")


async def ask_live(
    fctx: Context | Any, request: mt.InputRequest, *, elicitation_id: str | None = None
) -> mt.InputResponse:
    """Put one upstream input request to the handshake-era client. *fctx* is
    the request's ``Context``, or anything with its ``session`` and
    ``request_id`` (a :class:`mcp_combiner.inflight.Call`)."""
    session = fctx.session
    caps = session.client_capabilities
    if isinstance(request, mt.ElicitRequest):
        params = request.params
        if isinstance(params, mt.ElicitRequestURLParams):
            if caps is None or caps.elicitation is None or caps.elicitation.url is None:
                raise _unsupported("a URL to be opened (URL-mode elicitation)")
            answer = await session.elicit_url(
                message=params.message,
                url=params.url,
                elicitation_id=elicitation_id or params.elicitation_id or uuid.uuid4().hex,
                related_request_id=fctx.request_id,
            )
        else:
            # Sent whole (not via session.elicit) so its _meta, naming the
            # upstream (tag_server), reaches the client.
            answer = await session.send_request(
                request,
                mt.ElicitResult,
                metadata=ServerMessageMetadata(related_request_id=fctx.request_id),
            )
        return mt.ElicitResult(action=answer.action, content=answer.content)
    if isinstance(request, mt.CreateMessageRequest):
        if caps is None or caps.sampling is None:
            raise _unsupported("sampling")
        p = request.params
        # session.create_message's checks, then the request sent whole so its
        # _meta (naming the upstream, see tag_server) reaches the client.
        validate_sampling_tools(caps, p.tools, p.tool_choice)
        validate_tool_use_result_messages(list(p.messages))
        metadata = ServerMessageMetadata(related_request_id=fctx.request_id)
        sampled: mt.CreateMessageResult | mt.CreateMessageResultWithTools
        if wants_sampling_tools(p.tools, p.tool_choice):
            sampled = await session.send_request(
                request, mt.CreateMessageResultWithTools, metadata=metadata
            )
        else:
            sampled = await session.send_request(request, mt.CreateMessageResult, metadata=metadata)
        return sampled
    if isinstance(request, mt.ListRootsRequest):
        if caps is None or caps.roots is None:
            raise _unsupported("its roots")
        return await session.list_roots()
    raise _unsupported(type(request).__name__)


def _url_of(request: mt.InputRequest) -> str | None:
    if isinstance(request, mt.ElicitRequest) and isinstance(
        request.params, mt.ElicitRequestURLParams
    ):
        return request.params.url
    return None


async def _note_waiting(fctx: Context, waited: float, url: str) -> None:
    """Progress while a URL step runs (keeps progress-aware clients patient)."""
    try:
        await fctx.report_progress(waited, None, f"Waiting for the browser step at {url}")
    except Exception:  # noqa: BLE001 — progress is best effort
        pass


async def drive_upstream_asks(
    fctx: Context | None,
    result: R,
    rerun: Callable[[], Awaitable[R]],
    server: str | None = None,
) -> R:
    """The reverse bridge: a handshake-era client, a 2026-era upstream.

    While *result* asks for input, answer it live and *rerun* the request with
    the answers (riding the wire params, restored afterwards). URL asks the
    user accepted are re-polled with backoff instead of asked again, for up to
    :func:`url_ask_wait`; then ``UrlElicitationRequiredError`` (-32042) goes to
    the client, which calls again later.
    """
    params = wire_params(fctx)
    if fctx is None or params is None:
        return result  # no wire request to carry answers on: the ask stands
    loop = asyncio.get_running_loop()
    rounds = 0
    accepted: dict[str, str] = {}  # url -> the elicitation id the client saw
    messages: dict[str, str] = {}
    deadline: float | None = None
    delay = 0.5
    state_only_delay = 0.05
    try:
        while (ask := input_required_of(result)) is not None:
            requests = ask.input_requests or {}
            urls = [_url_of(r) for r in requests.values()]
            answers: dict[str, Any] | None
            if requests and all(u is not None and u in accepted for u in urls):
                # Every ask is a URL the user already agreed to open: the
                # browser step is still running. Poll, don't ask again.
                now = loop.time()
                if deadline is None:
                    deadline = now + url_ask_wait()
                if now >= deadline:
                    raise UrlElicitationRequiredError(
                        [
                            mt.ElicitRequestURLParams(
                                message=messages[u], url=u, elicitation_id=accepted[u]
                            )
                            for u in dict.fromkeys(u for u in urls if u is not None)
                        ],
                        message="Complete the step in the browser, then call again",
                    )
                await _note_waiting(fctx, url_ask_wait() - (deadline - now), urls[0] or "")
                await asyncio.sleep(min(delay, max(0.0, deadline - now)))
                delay = min(delay * 2, 10.0)
                answers = {k: _dump(mt.ElicitResult(action="accept")) for k in requests}
            elif not requests:
                # State only: the upstream is working; retry with backoff.
                rounds += 1
                if rounds > MAX_INPUT_ROUNDS:
                    raise ToolError(
                        f"The upstream asked for input more than {MAX_INPUT_ROUNDS} times"
                    )
                await asyncio.sleep(state_only_delay)
                state_only_delay = min(state_only_delay * 2, 0.25)
                answers = None
            else:
                rounds += 1
                if rounds > MAX_INPUT_ROUNDS:
                    raise ToolError(
                        f"The upstream asked for input more than {MAX_INPUT_ROUNDS} times"
                    )
                deadline, delay = None, 0.5
                answers = {}
                for key, request in requests.items():
                    url = _url_of(request)
                    eid = accepted.get(url) if url else None
                    if url and eid is None:
                        eid = uuid.uuid4().hex
                    shown = tag_server(request, server) if server else request
                    shown = _gate_sampling(shown)
                    response = await ask_live(fctx, shown, elicitation_id=eid)
                    if url and eid and isinstance(response, mt.ElicitResult):
                        if response.action == "accept":
                            accepted[url] = eid
                            assert isinstance(request, mt.ElicitRequest)
                            messages[url] = request.params.message
                    answers[key] = _dump(response)
            set_continuation(params, answers, ask.request_state)
            result = await rerun()
    finally:
        set_continuation(params, None, None)
    return result


# ── fastmcp's driver: callbacks on the upstream client ─────────────
#
# fastmcp >= 4.2.6 answers a 2026 upstream's InputRequiredResult inside the
# proxy when the client is handshake-era: it runs each embedded question
# through the upstream client's elicitation / sampling / roots callbacks and
# repeats the request with the answers (design 01M8FM27AJ). The callbacks below
# run inside the client's request (fastmcp calls them in the calling task),
# put the question to that client live, and keep the combiner's rules:
# an accepted URL asked again in the same request is re-polled rather than
# re-asked, for up to url_ask_wait(), then -32042; at most MAX_INPUT_ROUNDS
# questions per request.

#: fastmcp's own round cap on the upstream clients: high, so URL re-polling
#: isn't cut short (the combiner's own limits apply in front_ask).
CLIENT_MAX_ROUNDS = 10_000


@dataclass
class _FrontAsks:
    """What one client request has been asked so far."""

    accepted: dict[str, str] = field(default_factory=dict)  # url -> elicitation id
    messages: dict[str, str] = field(default_factory=dict)
    rounds: int = 0
    deadline: float | None = None
    delay: float = 0.5
    timed_out: UrlElicitationRequiredError | None = None


_front: dict[tuple[str, str], _FrontAsks] = {}


def _front_key(fctx: Context) -> tuple[str, str]:
    return (str(fctx.session_id), str(fctx.request_id))


def _front_state(fctx: Context) -> _FrontAsks:
    key = _front_key(fctx)
    st = _front.get(key)
    if st is None:
        if len(_front) > 1000:  # requests that never reached end_front
            _front.pop(next(iter(_front)))
        st = _FrontAsks()
        _front[key] = st
    return st


def end_front(fctx: Context | None) -> None:
    """The client request finished: forget what it was asked."""
    if fctx is not None:
        try:
            _front.pop(_front_key(fctx), None)
        except Exception:  # noqa: BLE001 — no request context
            pass


def take_url_timeout(fctx: Context | None) -> UrlElicitationRequiredError | None:
    """The -32042 to hand the client when a URL step ran out of time in this
    request (the callback can only fail the upstream round; the middleware
    turns this into the client's error)."""
    if fctx is None:
        return None
    try:
        st = _front.get(_front_key(fctx))
    except Exception:  # noqa: BLE001
        return None
    return st.timed_out if st is not None else None


def _current_front() -> Context:
    from fastmcp.server.dependencies import get_context

    try:
        return get_context()
    except RuntimeError as e:
        raise ToolError("The upstream asked for input outside any client request") from e


async def front_ask(request: mt.InputRequest) -> mt.InputResponse:
    """Put one upstream question to the client of the current request."""
    fctx = _current_front()
    st = _front_state(fctx)
    url = _url_of(request)
    if url is not None and url in st.accepted:
        # The user agreed to open it and the step isn't done: poll, don't re-ask.
        loop = asyncio.get_running_loop()
        now = loop.time()
        if st.deadline is None:
            st.deadline = now + url_ask_wait()
        if now >= st.deadline:
            st.timed_out = UrlElicitationRequiredError(
                [
                    mt.ElicitRequestURLParams(
                        message=st.messages.get(url, ""), url=url, elicitation_id=st.accepted[url]
                    )
                ],
                message="Complete the step in the browser, then call again",
            )
            raise ToolError("Still waiting for the step in the browser")
        await _note_waiting(fctx, url_ask_wait() - (st.deadline - now), url)
        await asyncio.sleep(min(st.delay, max(0.0, st.deadline - now)))
        st.delay = min(st.delay * 2, 10.0)
        return mt.ElicitResult(action="accept")
    st.rounds += 1
    if st.rounds > MAX_INPUT_ROUNDS:
        raise ToolError(f"The upstream asked for input more than {MAX_INPUT_ROUNDS} times")
    st.deadline, st.delay = None, 0.5
    eid = uuid.uuid4().hex if url is not None else None
    # The upstream asking is the call in flight in this request (inflight.record
    # wraps every upstream call): name it to the client.
    from mcp_combiner import inflight

    call = inflight.active()
    shown = tag_server(request, call.server) if call is not None else request
    shown = _gate_sampling(shown)
    response = await ask_live(fctx, shown, elicitation_id=eid)
    if url is not None and eid is not None and isinstance(response, mt.ElicitResult):
        if response.action == "accept" and isinstance(request, mt.ElicitRequest):
            st.accepted[url] = eid
            st.messages[url] = request.params.message
    return response


async def front_elicitation_handler(
    message: str, response_type: type, params: mt.ElicitRequestParams, context: Any
) -> mt.ElicitResult:
    answer = await front_ask(mt.ElicitRequest(params=params))
    if not isinstance(answer, mt.ElicitResult):
        raise ToolError("The client answered an elicitation with something else")
    return answer


async def front_sampling_handler(
    messages: list[mt.SamplingMessage], params: mt.CreateMessageRequestParams, context: Any
) -> mt.CreateMessageResult | mt.CreateMessageResultWithTools:
    answer = await front_ask(mt.CreateMessageRequest(params=params))
    if not isinstance(answer, mt.CreateMessageResult | mt.CreateMessageResultWithTools):
        raise ToolError("The client answered a sampling request with something else")
    return answer


async def front_roots_handler(context: Any) -> list[mt.Root]:
    answer = await front_ask(mt.ListRootsRequest())
    if not isinstance(answer, mt.ListRootsResult):
        raise ToolError("The client answered a roots request with something else")
    return list(answer.roots)


def client_kwargs(modern: bool) -> dict[str, Any]:
    """Extra ``fastmcp.Client`` arguments for a plain upstream client: the
    callbacks above for a 2026 upstream (fastmcp only calls them inside a
    client's request, so they reach the right chat). A handshake upstream on a
    shared client gets none: a server-initiated request there can't be matched
    to a chat, so elicitation isn't advertised to it."""
    if not modern:
        return {}
    return {
        "elicitation_handler": front_elicitation_handler,
        "sampling_handler": front_sampling_handler,
        "roots": front_roots_handler,
        "input_required_max_rounds": CLIENT_MAX_ROUNDS,
    }
