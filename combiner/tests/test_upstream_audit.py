"""Audit: traffic beyond calls between a chat and its own upstream connection
(design 01M8G4TV65) — cancellation, roots changes, resource subscriptions,
completions. A handshake stdio upstream, per-chat (isolate: true; stdio is
shared by default)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from conftest import ProcFactory, mockserver_argv
from fakes import content_text
from fastmcp import Client
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

from mcp_combiner.era import CLIENT_PROTOCOL_ENV
from mcp_combiner.runtime import CLIENT_CONNECT_MODE

pytestmark = pytest.mark.e2e


async def _combiner(procs: ProcFactory, tmp_path: Path, *, offer_2026: bool = False) -> Any:
    argv = mockserver_argv("mockup", "stdio") + ["--era-asks"]
    config = tmp_path / "servers.json"
    config.write_text(
        json.dumps(
            {"mcpServers": {"mockup": {"command": argv[0], "args": argv[1:], "isolate": True}}}
        )
    )
    combiner = await procs.start_combiner(
        config,
        extra_args=["--log-file", str(tmp_path / "combiner.log")],
        env={CLIENT_PROTOCOL_ENV: "auto"} if offer_2026 else None,
    )
    await combiner.wait_server_state("mockup", ("ready",), timeout=60.0)
    return combiner


async def _observed(c: Client[Any]) -> dict[str, Any]:
    return dict(json.loads(content_text(await c.call_tool("mockup_mock__observed", {}))))


def _chat(combiner: Any, name: str, *, modern: bool = False, **kw: Any) -> Client[Any]:
    mode = {} if modern else {"mode": CLIENT_CONNECT_MODE}  # default "auto": 2026
    return Client(f"{combiner.mcp_url}/chat-audit-{name}", **mode, **kw)


@pytest.mark.parametrize("modern", [False, True], ids=["handshake", "2026"])
async def test_a_cancelled_call_is_cancelled_upstream(
    procs: ProcFactory, tmp_path: Path, modern: bool
) -> None:
    """A client's cancel reaches the upstream, on both revisions. On 2026 the
    upstream call runs as its own (held) task; the client's cancel must cancel
    it, not leave it running until the hold expires."""
    combiner = await _combiner(procs, tmp_path, offer_2026=modern)
    async with _chat(combiner, "cancel", modern=modern) as c:
        assert (c.protocol_version in MODERN_PROTOCOL_VERSIONS) == modern
        # Open the chat's upstream first: it is per-chat (isolate), so the first
        # call spawns the mock. On a slow runner that alone outlasts the 0.5 s
        # timeout below, which then fires before the call reaches the mock and
        # leaves nothing upstream to cancel.
        assert (await _observed(c))["cancelled"] == 0
        with pytest.raises(Exception):
            await c.call_tool("mockup_mock__wait", {"ms": 5000}, timeout=0.5)
        cancelled = 0
        for _ in range(40):
            cancelled = (await _observed(c))["cancelled"]
            if cancelled:
                break
            await asyncio.sleep(0.25)
        assert cancelled == 1


async def test_a_roots_change_reaches_the_chats_upstream(
    procs: ProcFactory, tmp_path: Path
) -> None:
    combiner = await _combiner(procs, tmp_path)
    async with _chat(combiner, "roots", roots=["file:///tmp/a"]) as c:
        await c.call_tool("mockup_mock__observed", {})  # opens the chat's upstream
        await c.send_roots_list_changed()
        await asyncio.sleep(0.5)
        seen = await _observed(c)
        assert seen["roots_changed"] == 1
        # The upstream re-read the roots outside any call: answered by the chat.
        assert seen["roots"] == ["file:///tmp/a"]


async def test_a_subscription_reaches_the_chats_upstream(
    procs: ProcFactory, tmp_path: Path
) -> None:
    combiner = await _combiner(procs, tmp_path)
    uri = "data://mockup/mock/readme"
    async with _chat(combiner, "sub") as c:
        await c.session.subscribe_resource(uri)
        await c.session.unsubscribe_resource(uri)
        seen = await _observed(c)
    assert seen["subscribed"] == ["data://mock/readme"]
    assert seen["unsubscribed"] == ["data://mock/readme"]


async def test_completions_reach_the_upstream(procs: ProcFactory, tmp_path: Path) -> None:
    import mcp.types as mt

    combiner = await _combiner(procs, tmp_path)
    async with _chat(combiner, "complete") as c:
        result = await c.complete(
            mt.PromptReference(type="ref/prompt", name="mockup_pick_color"),
            {"name": "color", "value": "g"},
        )
        seen = await _observed(c)
    assert result.values == ["green"]
    assert seen["completions"] == ["color=g"]
