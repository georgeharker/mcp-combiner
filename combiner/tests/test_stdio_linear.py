"""The linear stdio reader (issue #23; python-sdk#3699)."""

from __future__ import annotations

import hashlib
import inspect
import json
import sys
import textwrap
import time
from pathlib import Path

import fastmcp.client.transports.stdio as fastmcp_stdio
import mcp.client.stdio as sdk_stdio
import mcp.types as mt
from mcp.client.stdio import StdioServerParameters

from mcp_combiner import stdio_linear


def test_the_copy_matches_the_sdk_it_was_made_from() -> None:
    """Fails when the SDK's stdio_client changes: re-sync our copy, or delete
    it if python-sdk#3699 is fixed."""
    src = inspect.getsource(sdk_stdio.stdio_client)
    assert hashlib.sha256(src.encode()).hexdigest() == stdio_linear.SDK_STDIO_CLIENT_SHA256, (
        "mcp.client.stdio.stdio_client changed: re-sync mcp_combiner/stdio_linear.py "
        "(or remove it if the quadratic reader, python-sdk#3699, is fixed)"
    )


def test_fastmcp_spawns_upstreams_through_the_swapped_name() -> None:
    """Fails when fastmcp stops calling stdio_client through its module global,
    which would make install() a silent no-op."""
    connect_task = inspect.getsource(fastmcp_stdio._stdio_transport_connect_task)
    assert "stdio_client(" in connect_task
    stdio_linear.install()
    assert getattr(fastmcp_stdio, "stdio_client") is stdio_linear.linear_stdio_client


def _server(tmp_path: Path, size: int, chunk: int) -> Path:
    """A fake server: answers every request with one ~size-byte JSON line,
    written in chunk-byte writes (as a pipe would deliver it)."""
    script = tmp_path / "big_server.py"
    script.write_text(
        textwrap.dedent(
            f"""
            import json, sys
            for raw in sys.stdin:
                req = json.loads(raw)
                if "id" not in req:
                    continue
                payload = json.dumps({{"jsonrpc": "2.0", "id": req["id"],
                                       "result": {{"blob": "x" * {size}}}}}) + "\\n"
                out = sys.stdout.buffer
                for i in range(0, len(payload), {chunk}):
                    out.write(payload[i:i + {chunk}].encode())
                    out.flush()
            """
        )
    )
    return script


async def test_a_large_single_line_is_read_in_linear_time(tmp_path: Path) -> None:
    size = 32 * 1024 * 1024
    params = StdioServerParameters(
        command=sys.executable, args=["-I", str(_server(tmp_path, size, 4096))]
    )
    request = mt.JSONRPCRequest(jsonrpc="2.0", id=1, method="ping")
    from mcp.shared.message import SessionMessage

    async with stdio_linear.linear_stdio_client(params) as (read, write):
        started = time.perf_counter()
        await write.send(SessionMessage(request))
        message = await read.receive()
        elapsed = time.perf_counter() - started
    assert isinstance(message, SessionMessage), message
    result = json.loads(message.message.model_dump_json(by_alias=True))["result"]
    assert len(result["blob"]) == size
    # Measured on one machine: the SDK's reader takes ~3.2 s for a 32 MB line
    # (quadratic: 0.8 s at 16 MB), the linear one ~0.1 s.
    assert elapsed < 1.0, f"{elapsed:.1f}s for a 32 MB line"


async def test_several_lines_in_one_chunk_and_a_line_split_across_chunks(tmp_path: Path) -> None:
    script = tmp_path / "multi.py"
    script.write_text(
        textwrap.dedent(
            """
            import sys
            sys.stdin.readline()
            note = '{"jsonrpc":"2.0","method":"notifications/message",'
            a = note + '"params":{"level":"info","data":"a"}}'
            b = note + '"params":{"level":"info","data":"b"}}'
            c = '{"jsonrpc":"2.0","id":1,"result":{}}'
            out = sys.stdout
            out.write(a + "\\n" + b + "\\n" + c[:10]); out.flush()
            out.write(c[10:] + "\\n"); out.flush()
            sys.stdin.readline()
            """
        )
    )
    params = StdioServerParameters(command=sys.executable, args=["-I", str(script)])
    from mcp.shared.message import SessionMessage

    async with stdio_linear.linear_stdio_client(params) as (read, write):
        await write.send(SessionMessage(mt.JSONRPCRequest(jsonrpc="2.0", id=1, method="ping")))
        got = [await read.receive() for _ in range(3)]
    kinds = [type(m.message).__name__ for m in got if isinstance(m, SessionMessage)]
    assert kinds == ["JSONRPCNotification", "JSONRPCNotification", "JSONRPCResponse"]
