"""Per-server listings (issue #23): one shared fetch, the last good result kept
until the upstream announces a change, refreshed without blocking callers."""

from __future__ import annotations

import asyncio

import pytest

from mcp_combiner import instructions
from mcp_combiner.mounts import BoundedListProvider, invalidate_listings


class FakeInner:
    def __init__(self) -> None:
        self.calls = 0
        self.items: list[str] = ["a"]
        self.delay = 0.0
        self.fail = False
        self.gate: asyncio.Event | None = None

    async def list_resources(self) -> list[str]:
        self.calls += 1
        if self.gate is not None:
            await self.gate.wait()
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("upstream broke")
        return list(self.items)

    async def list_tools(self) -> list[str]:
        self.calls += 1
        if self.gate is not None:
            await self.gate.wait()
        return list(self.items)


def provider(inner: FakeInner, name: str = "srv", timeout: float = 1.0) -> BoundedListProvider:
    return BoundedListProvider(inner, timeout=timeout, server_name=name)


@pytest.fixture(autouse=True)
def _reset() -> None:
    instructions.reset()


async def test_concurrent_callers_share_one_fetch() -> None:
    inner = FakeInner()
    inner.gate = asyncio.Event()
    p = provider(inner)
    calls = [asyncio.create_task(p.list_resources()) for _ in range(10)]
    await asyncio.sleep(0)
    inner.gate.set()
    results = await asyncio.gather(*calls)
    assert inner.calls == 1
    assert all(r == ["a"] for r in results)


async def test_a_listing_is_kept_until_a_change_is_announced() -> None:
    inner = FakeInner()
    p = provider(inner)
    assert await p.list_resources() == ["a"]
    inner.items = ["a", "b"]
    for _ in range(5):
        assert await p.list_resources() == ["a"]
    assert inner.calls == 1
    invalidate_listings("srv", ("list_resources",))
    # A caller after the announcement gets the new listing.
    assert await p.list_resources() == ["a", "b"]
    assert inner.calls == 2


async def test_a_failed_refresh_keeps_the_previous_listing() -> None:
    inner = FakeInner()
    p = provider(inner)
    assert await p.list_resources() == ["a"]
    inner.fail = True
    invalidate_listings("srv")
    assert await p.list_resources() == ["a"]
    inner.fail = False
    inner.items = ["c"]
    # Still dirty: the next caller retries.
    assert await p.list_resources() == ["c"]


async def test_a_caller_timeout_does_not_cancel_the_shared_fetch() -> None:
    inner = FakeInner()
    inner.delay = 0.3
    p = provider(inner, timeout=0.1)
    with pytest.raises(TimeoutError):
        await p.list_resources()
    await asyncio.sleep(0.4)  # the fetch finished in the background
    assert await p.list_resources() == ["a"]
    assert inner.calls == 1


async def test_a_change_during_a_fetch_starts_another() -> None:
    inner = FakeInner()
    p = provider(inner)
    assert await p.list_resources() == ["a"]
    inner.gate = asyncio.Event()
    invalidate_listings("srv")  # fetch #2 starts, held at the gate
    await asyncio.sleep(0)
    inner.items = ["new"]
    invalidate_listings("srv")  # announced again while #2 is in flight
    inner.gate.set()
    assert await p.list_resources() == ["new"]
    await asyncio.sleep(0.05)
    assert inner.calls == 3


async def test_tools_are_coalesced_but_not_kept() -> None:
    inner = FakeInner()
    p = provider(inner)
    await p.list_tools()
    await p.list_tools()
    assert inner.calls == 2


async def test_unannounced_lists_refresh_in_the_background_when_old(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import mcp_combiner.mounts as mounts

    inner = FakeInner()
    p = provider(inner)
    assert await p.list_resources() == ["a"]
    monkeypatch.setattr(mounts, "UNANNOUNCED_REFRESH_S", 0.0)
    inner.items = ["b"]
    # Served the kept listing immediately; a refresh runs behind it.
    assert await p.list_resources() == ["a"]
    await asyncio.sleep(0.05)
    assert await p.list_resources() == ["b"]
    # An upstream that announces changes is never refreshed on age alone.
    await asyncio.sleep(0.05)  # let that read's own background refresh settle
    instructions.record_capabilities("srv", {"resources": {"listChanged": True}})
    inner.items = ["c"]
    calls = inner.calls
    assert await p.list_resources() == ["b"]
    await asyncio.sleep(0.05)
    assert inner.calls == calls
