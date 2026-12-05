"""An OAuth upstream that is down when the combiner starts recovers when it
comes up.

The SDK's OAuth provider holds a lock across its auth flow; a connect that
fails mid-flow closes the flow from another task and leaves the lock held
(python-sdk#2847). Every later attempt through the same (shared) provider then
waited forever: the server stayed "disconnected" until the combiner restarted.
The combiner now checks such a server is reachable before starting the flow.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx2
import pytest
import uvicorn
from conftest import (
    FAST_TIMING_ENV,
    NoSignalServer,
    ProcFactory,
    free_port,
    poll_until,
    write_servers_config,
)

from mcp_combiner.mockserver import MockOAuthProvider, build_server

pytestmark = pytest.mark.e2e


async def test_an_oauth_server_down_at_start_recovers(procs: ProcFactory, tmp_path: Path) -> None:
    from sse_starlette.sse import AppStatus

    AppStatus.should_exit = False
    port = free_port()
    issuer = f"http://127.0.0.1:{port}"
    cfg = write_servers_config(
        tmp_path / "servers.json",
        {
            "mock": {
                "url": f"{issuer}/mcp",
                "transport": "http",
                "auth": {"oauth": {"prompt": "elicit"}},
            }
        },
        oauth={"token_dir": str(tmp_path / "tokens")},
    )
    combiner = await procs.start_combiner(cfg, env=FAST_TIMING_ENV)
    log = combiner.log_path
    assert log is not None

    async def _first_attempt_failed() -> bool:
        return "Failed to open persistent connection for 'mock'" in log.read_text()

    await poll_until(_first_attempt_failed, timeout=30.0, desc="the first connect to fail")

    provider = MockOAuthProvider(resource_url=f"{issuer}/mcp", issuer_url=issuer)
    mcp_srv, _state = build_server("mock", "http", oauth=provider)
    server = NoSignalServer(
        uvicorn.Config(
            provider.guard(mcp_srv.http_app()), host="127.0.0.1", port=port, log_level="warning"
        )
    )
    task = asyncio.create_task(server.serve())
    try:

        async def _up() -> bool:
            async with httpx2.AsyncClient() as http:
                return (await http.get(f"{issuer}/health", timeout=1.0)).status_code == 200

        await poll_until(_up, timeout=15.0, desc="the OAuth mock to come up")
        # No tokens yet, so "recovered" means it now asks for authorization.
        await combiner.wait_server_state("mock", ("auth_failed",), timeout=30.0)
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=5.0)
    assert "not holding this lock" not in log.read_text()
