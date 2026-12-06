"""A held call is found by its own client call (inflight.Call.tag), not only by
(chat token, request id): a reconnected client reuses request ids, and every
tokenless 2026 chat shares the token None, so the pair alone could hand one
call's upstream question to another call (found by the 0.28.0 review)."""

from __future__ import annotations

import asyncio
from typing import Any

from mcp_combiner import heldcalls, inflight


def _call(token: str | None) -> inflight.Call:
    return inflight.Call(
        server="mock",
        session=Any,  # type: ignore[arg-type]  # not used here
        request_id="1",
        progress_token=None,
        token=token,
        era_2026=True,
    )


async def test_each_call_finds_its_own_held_call() -> None:
    gate = asyncio.Event()

    async def run() -> str:
        await gate.wait()
        return "done"

    first, second = _call("tok"), _call("tok")  # same token, same request id
    with inflight.record(first):
        a = asyncio.create_task(heldcalls.start(run, "tok", "1"))
    await asyncio.sleep(0)
    with inflight.record(second):
        b = asyncio.create_task(heldcalls.start(run, "tok", "1"))
    await asyncio.sleep(0)
    try:
        held_a = heldcalls.held_for("tok", "1", first.tag)
        held_b = heldcalls.held_for("tok", "1", second.tag)
        assert held_a is not None and held_b is not None and held_a is not held_b
        assert held_a.call_tag == first.tag and held_b.call_tag == second.tag
        # A call that isn't one of them never gets either.
        assert heldcalls.held_for("tok", "1", "someone-else") is None
    finally:
        gate.set()
        assert await a == "done" and await b == "done"
    assert heldcalls.held_for("tok", "1", first.tag) is None  # forgotten when done
    heldcalls.reset()
