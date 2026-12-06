"""Spike (option B): non-isolated stdio upstreams through a persistent plain
client the combiner builds (mcp_combiner.upstream_clients), with mid-call
traffic routed by mcp_combiner.inflight — not fastmcp's ProxyClient."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from conftest import ProcFactory, http_mock_entry, mockserver_argv
from fakes import content_text
from fastmcp import Client
from fastmcp.client.elicitation import ElicitResult

from mcp_combiner.era import CLIENT_PROTOCOL_ENV
from mcp_combiner.inflight import TAG_KEY
from mcp_combiner.runtime import CLIENT_CONNECT_MODE

pytestmark = pytest.mark.e2e

ANSWER: dict[str, Any] = {"environment": "prod", "confirm": True, "ticket": "T-1", "replicas": 3}


async def _combiner(
    procs: ProcFactory, tmp_path: Path, *, offer_2026: bool = False, isolate: bool = False
) -> Any:
    argv = mockserver_argv("mockup", "stdio") + ["--era-asks"]
    config = tmp_path / "servers.json"
    entry: dict[str, Any] = {"command": argv[0], "args": argv[1:], "isolate": isolate}
    config.write_text(json.dumps({"mcpServers": {"mockup": entry}}))
    combiner = await procs.start_combiner(
        config,
        env={CLIENT_PROTOCOL_ENV: "auto"} if offer_2026 else None,
        extra_args=["--log-file", str(tmp_path / "combiner.log")],
    )
    await combiner.wait_server_state("mockup", ("ready",), timeout=60.0)
    return combiner


def _echo(result: Any) -> dict[str, Any]:
    text = content_text(result)
    assert text.startswith("elicit: "), text[:200]
    return dict(json.loads(text.removeprefix("elicit: ")))


async def test_a_handshake_client_is_asked_live(procs: ProcFactory, tmp_path: Path) -> None:
    combiner = await _combiner(procs, tmp_path)
    asked: list[str] = []

    async def answer(message: str, response_type: Any, params: Any, context: object) -> Any:
        asked.append(message)
        return ANSWER

    url = f"{combiner.mcp_url}/chat-uc-0001"
    async with Client(url, elicitation_handler=answer, mode=CLIENT_CONNECT_MODE) as c:
        payload = _echo(await c.call_tool("mockup_mock__elicit_form", {}))
    assert payload == {"action": "accept", "content": ANSWER}
    assert asked and "Deploy confirmation" in asked[0]
    assert "persistent client connected" in (tmp_path / "combiner.log").read_text()


async def test_a_2026_client_gets_a_held_call(procs: ProcFactory, tmp_path: Path) -> None:
    combiner = await _combiner(procs, tmp_path, offer_2026=True)

    async def decline(message: str, response_type: Any, params: Any, context: object) -> Any:
        return ElicitResult(action="decline")

    async with Client(f"{combiner.mcp_url}/chat-uc-0002", elicitation_handler=decline) as c:
        payload = _echo(await c.call_tool("mockup_mock__elicit_form", {}))
    assert payload["action"] == "decline"


async def test_progress_and_logs_reach_the_calling_client(
    procs: ProcFactory, tmp_path: Path
) -> None:
    combiner = await _combiner(procs, tmp_path)
    seen: list[float] = []
    logs: list[str] = []

    async def on_progress(progress: float, total: float | None, message: str | None) -> None:
        seen.append(progress)

    async def on_log(message: Any) -> None:
        logs.append(str(message.data))

    url = f"{combiner.mcp_url}/chat-uc-0003"
    async with Client(url, log_handler=on_log, mode=CLIENT_CONNECT_MODE) as c:
        result = await c.call_tool(
            "mockup_mock__progress", {"steps": 3}, progress_handler=on_progress
        )
    assert content_text(result) == "progress: 3 steps"
    assert seen == [1, 2, 3]
    assert any("mock progress step 3" in line for line in logs), logs


async def test_two_chats_at_once_never_get_each_others_question(
    procs: ProcFactory, tmp_path: Path
) -> None:
    """Two chats asking at once on one shared stdio client: nothing says which
    call a question belongs to, so it is refused rather than routed to the
    wrong chat, with an error naming the fix (isolate: true). Each chat sees
    either its own answer or that error, never the other chat's."""
    combiner = await _combiner(procs, tmp_path)

    def answerer(name: str) -> Any:
        async def answer(message: str, response_type: Any, params: Any, context: object) -> Any:
            await asyncio.sleep(0.3)  # overlap the two calls
            return {**ANSWER, "ticket": name}

        return answer

    a = Client(
        f"{combiner.mcp_url}/chat-uc-aaaa",
        elicitation_handler=answerer("a"),
        mode=CLIENT_CONNECT_MODE,
    )
    b = Client(
        f"{combiner.mcp_url}/chat-uc-bbbb",
        elicitation_handler=answerer("b"),
        mode=CLIENT_CONNECT_MODE,
    )
    async with a, b:
        ra, rb = await asyncio.gather(
            a.call_tool("mockup_mock__elicit_form", {}, raise_on_error=False),
            b.call_tool("mockup_mock__elicit_form", {}, raise_on_error=False),
        )
    for name, result in (("a", ra), ("b", rb)):
        if result.is_error:
            assert '"isolate": true' in content_text(result), result
            continue
        payload = _echo(result)
        assert payload["action"] == "cancel" or payload["content"]["ticket"] == name, payload
    assert "can't be routed" in (tmp_path / "combiner.log").read_text()


@pytest.mark.parametrize("tokened", [True, False], ids=["token", "tokenless"])
async def test_a_per_chat_client_routes_to_its_own_chat(
    procs: ProcFactory, tmp_path: Path, tokened: bool
) -> None:
    """Isolated (per-chat) stdio: a chat's question comes back to that chat,
    whether the chat is keyed by its token or, tokenless, by its wire session
    id (regression: routing compared the token alone, so a tokenless chat's
    question found no call in flight and was declined)."""
    combiner = await _combiner(procs, tmp_path, isolate=True)

    async def answer(message: str, response_type: Any, params: Any, context: object) -> Any:
        return ANSWER

    url = f"{combiner.mcp_url}/chat-uc-iso1" if tokened else combiner.mcp_url
    async with Client(url, elicitation_handler=answer, mode=CLIENT_CONNECT_MODE) as c:
        payload = _echo(await c.call_tool("mockup_mock__elicit_form", {}))
    assert payload == {"action": "accept", "content": ANSWER}


async def test_two_chats_progress_at_once_on_a_shared_client_is_exact(
    procs: ProcFactory, tmp_path: Path
) -> None:
    """Progress is bound per call (the SDK's per-call progress callback), so
    two chats on one shared stdio client each get exactly their own."""
    combiner = await _combiner(procs, tmp_path)
    seen: dict[str, list[float]] = {"a": [], "b": []}

    def recorder(name: str) -> Any:
        async def on_progress(progress: float, total: float | None, message: str | None) -> None:
            seen[name].append(progress)

        return on_progress

    a = Client(f"{combiner.mcp_url}/chat-uc-pa01", mode=CLIENT_CONNECT_MODE)
    b = Client(f"{combiner.mcp_url}/chat-uc-pb01", mode=CLIENT_CONNECT_MODE)
    async with a, b:
        await asyncio.gather(
            a.call_tool("mockup_mock__progress", {"steps": 5}, progress_handler=recorder("a")),
            b.call_tool("mockup_mock__progress", {"steps": 5}, progress_handler=recorder("b")),
        )
    assert seen == {"a": [1, 2, 3, 4, 5], "b": [1, 2, 3, 4, 5]}


async def test_two_chats_at_once_on_a_shared_http_client_each_get_their_own_question(
    procs: ProcFactory, tmp_path: Path
) -> None:
    """Over streamable HTTP a handshake upstream asks on the call's own POST
    stream; the combiner tags that stream with the call, so even a shared
    client (isolate: false) routes each question to the chat that made it."""
    mock = await procs.start_http_mock("mockup", era_asks=True)
    config = tmp_path / "servers.json"
    entry = {**http_mock_entry(mock.port), "isolate": False}
    config.write_text(json.dumps({"mcpServers": {"mockup": entry}}))
    combiner = await procs.start_combiner(
        config, extra_args=["--log-file", str(tmp_path / "combiner.log")]
    )
    await combiner.wait_server_state("mockup", ("ready",), timeout=60.0)
    metas: list[Any] = []

    def answerer(name: str) -> Any:
        async def answer(message: str, response_type: Any, params: Any, context: object) -> Any:
            metas.append(params.meta)
            await asyncio.sleep(0.3)  # overlap the two calls
            return {**ANSWER, "ticket": name}

        return answer

    a = Client(
        f"{combiner.mcp_url}/chat-uc-ha01",
        elicitation_handler=answerer("a"),
        mode=CLIENT_CONNECT_MODE,
    )
    b = Client(
        f"{combiner.mcp_url}/chat-uc-hb01",
        elicitation_handler=answerer("b"),
        mode=CLIENT_CONNECT_MODE,
    )
    async with a, b:
        ra, rb = await asyncio.gather(
            a.call_tool("mockup_mock__elicit_form", {}),
            b.call_tool("mockup_mock__elicit_form", {}),
        )
    assert _echo(ra) == {"action": "accept", "content": {**ANSWER, "ticket": "a"}}
    assert _echo(rb) == {"action": "accept", "content": {**ANSWER, "ticket": "b"}}
    assert "can't be routed" not in (tmp_path / "combiner.log").read_text()
    # The tag never reaches the chat.
    assert not any(isinstance(m, dict) and TAG_KEY in m for m in metas), metas
