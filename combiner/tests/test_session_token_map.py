"""The session_id -> chat token maps (found by the 0.28.0 review and its
follow-up): on the 2026 revision every request is its own session id, so those
are bounded; a handshake session is kept as long as it is connected, however
idle, while 2026 traffic flows past it."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import fastmcp.server.dependencies as deps
import pytest

from mcp_combiner import nvim_proxy, runtime


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(nvim_proxy, "_session_tokens", {})
    monkeypatch.setattr(nvim_proxy, "_request_tokens", type(nvim_proxy._request_tokens)())
    monkeypatch.setattr(nvim_proxy, "_SESSION_TOKENS_MAX", 50)
    monkeypatch.setattr(deps, "get_http_headers", lambda: {"x-mcp-combiner-session": "chat-a"})
    yield


def test_2026_requests_are_bounded_and_an_idle_handshake_session_stays() -> None:
    nvim_proxy.record_session_token("idle-handshake")  # never makes another request
    for i in range(500):
        nvim_proxy.record_session_token(f"req-{i}", per_request=True)
    assert len(nvim_proxy._request_tokens) == 50
    assert nvim_proxy.token_for_session("idle-handshake") == "chat-a"
    assert nvim_proxy.token_for_session("req-0") is None  # aged out
    assert nvim_proxy.token_for_session("req-499") == "chat-a"
    assert "idle-handshake" in nvim_proxy.sessions_for_token("chat-a")
    assert len(nvim_proxy.sessions_for_token("chat-a")) == 51


def test_handshake_sessions_are_pruned_to_the_connected_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conns: list[Any] = [SimpleNamespace(sid="live")]
    monkeypatch.setattr(runtime.RUNTIME.sessions, "connections", lambda: conns)
    monkeypatch.setattr(runtime, "connection_session_id", lambda c: c.sid)
    nvim_proxy.record_session_token("live")
    for i in range(60):
        nvim_proxy.record_session_token(f"gone-{i}")
    assert nvim_proxy.token_for_session("live") == "chat-a"
    assert len(nvim_proxy._session_tokens) < 50
