"""A call whose question is still out to its client isn't a candidate for new
untagged upstream traffic: its upstream side is blocked on that answer. So an
abandoned 2026 question (the client walked away from the retry) no longer makes
every other chat's question on a shared stdio server ambiguous (found in the
0.28.1 sampling live test)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from mcp_combiner import inflight


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    inflight.reset()
    yield
    inflight.reset()


def _call(chat: str) -> inflight.Call:
    return inflight.Call(
        server="mock",
        session=Any,  # type: ignore[arg-type]  # not used here
        request_id="1",
        progress_token=None,
        token=chat,
        era_2026=True,
        chat=chat,
    )


def test_two_chats_in_flight_is_ambiguous() -> None:
    a, b = _call("a"), _call("b")
    with inflight.record(a), inflight.record(b):
        assert inflight.current("mock") is None


def test_a_call_waiting_on_its_client_is_skipped() -> None:
    a, b = _call("a"), _call("b")
    with inflight.record(a), inflight.awaiting_answer(a), inflight.record(b):
        assert inflight.current("mock") is b
    with inflight.record(a), inflight.record(b):
        assert inflight.current("mock") is None  # the mark ended with its block


def test_when_every_call_is_waiting_they_all_stay_candidates() -> None:
    a = _call("a")
    with inflight.record(a), inflight.awaiting_answer(a):
        assert inflight.current("mock") is a  # one call asking twice at once


def test_ambiguous_names_the_unroutable_case() -> None:
    a, b = _call("a"), _call("b")
    with inflight.record(a), inflight.record(b):
        assert inflight.ambiguous("mock")
        with inflight.awaiting_answer(a):
            assert not inflight.ambiguous("mock")  # only b is a candidate


async def test_an_unroutable_question_tells_the_user_to_isolate() -> None:
    import mcp.types as mt

    from mcp_combiner import upstream_clients

    a, b = _call("a"), _call("b")
    request = mt.CreateMessageRequest(
        params=mt.CreateMessageRequestParams(messages=[], max_tokens=1)
    )
    with inflight.record(a), inflight.record(b):
        with pytest.raises(RuntimeError, match='"isolate": true'):
            await upstream_clients._ask("mock", None, "sample", request)
