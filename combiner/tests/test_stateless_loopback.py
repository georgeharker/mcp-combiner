"""``clientProtocol: "stateless"`` refuses the initialize handshake. The
combiner's own connections to itself (the widget host's tool calls and
resource reads, and the ``mcp-combiner`` control CLI) must still work: they
used to connect with the handshake and were refused, so a widget never loaded
and ``mcp-combiner tools`` / ``reload`` failed (found by the 0.28.0 review)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from pathlib import Path

import httpx2
import pytest
from conftest import ProcFactory, stdio_mock_entry, write_servers_config

from mcp_combiner.era import CLIENT_PROTOCOL_ENV

pytestmark = pytest.mark.e2e


async def test_widget_and_ctl_work_on_a_stateless_combiner(
    procs: ProcFactory, tmp_path: Path
) -> None:
    config = write_servers_config(tmp_path / "servers.json", {"mock": stdio_mock_entry("mock")})
    combiner = await procs.start_combiner(config, env={CLIENT_PROTOCOL_ENV: "stateless"})
    await combiner.wait_server_state("mock", ("ready",))
    token = str(uuid.uuid4())

    async with httpx2.AsyncClient(timeout=30.0) as http:
        # The host page reads the widget resource through the combiner's own /mcp.
        page = await http.get(
            f"{combiner.base_url}/ui/{token}/", params={"resource": "ui://mock/widget"}
        )
        assert page.status_code == 200, page.text[:300]
        session_token = page.headers.get("X-MCP-UI-Session", "")
        assert session_token
        # A widget's tool call runs through the combiner's own /mcp/<token>.
        r = await http.post(
            f"{combiner.base_url}/ui/{token}/proxy/tools/call",
            json={
                "token": session_token,
                "params": {"name": "mock_mock__widget_ping", "arguments": {"msg": "hi"}},
            },
        )
    body = r.json()
    assert body["ok"] is True, body
    assert "widget said: hi" in json.dumps(body["result"]), body

    # The control CLI connects to the combiner's /mcp too.
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "mcp_combiner",
        "tools",
        "--port",
        str(combiner.port),
        "--json",
        env={**os.environ},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    assert proc.returncode == 0, err.decode()[-500:]
    names = {t["name"] for t in json.loads(out)}
    assert "mock_mock__widget_ping" in names
