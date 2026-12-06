"""The session_id -> chat token map stays bounded (found by the 0.28.0
review): on the 2026 revision every request is its own session id, so it grew
by one entry per request forever. A session that keeps making requests keeps
its entry."""

from __future__ import annotations

from collections.abc import Iterator

import fastmcp.server.dependencies as deps
import pytest

from mcp_combiner import nvim_proxy


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(nvim_proxy, "_session_tokens", type(nvim_proxy._session_tokens)())
    monkeypatch.setattr(nvim_proxy, "_SESSION_TOKENS_MAX", 50)
    monkeypatch.setattr(deps, "get_http_headers", lambda: {"x-mcp-combiner-session": "chat-a"})
    yield


def test_the_map_is_bounded_and_keeps_live_sessions() -> None:
    nvim_proxy.record_session_token("live")
    for i in range(500):
        nvim_proxy.record_session_token(f"req-{i}")  # 2026: one id per request
        if i % 10 == 0:
            nvim_proxy.record_session_token("live")  # a long-lived session's requests
    assert len(nvim_proxy._session_tokens) == 50
    assert nvim_proxy.token_for_session("live") == "chat-a"
    assert nvim_proxy.token_for_session("req-0") is None  # aged out
    assert nvim_proxy.token_for_session("req-499") == "chat-a"
    assert len(nvim_proxy.sessions_for_token("chat-a")) == 50
