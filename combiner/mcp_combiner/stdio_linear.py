"""A linear-time stdio reader for upstream servers (issue #23).

The MCP SDK's ``stdio_client`` re-copies the whole partial line for every
chunk it reads from the server's stdout, so receiving one N-byte message (a
large ``resources/list`` is one JSON line) takes O(N^2/chunk) on the event
loop: modelcontextprotocol/python-sdk#3699, open and confirmed, fix PRs
auto-closed. :func:`linear_stdio_client` is the SDK's ``stdio_client`` with
only that loop changed; everything else (spawning, shutdown, parsing) is the
SDK's own, called by reference.

:func:`install` points fastmcp's stdio transport at it (fastmcp's connect task
calls the module-level name ``fastmcp.client.transports.stdio.stdio_client``).

DELETE this module and the ``install()`` call once the SDK fixes #3699.
tests/test_stdio_linear.py pins both halves: it fails when the SDK's
``stdio_client`` changes (re-sync this copy, or drop it if fixed) or when
fastmcp stops calling ``stdio_client`` through that name.
"""

from __future__ import annotations

import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import TextIO

import anyio
import anyio.lowlevel
from anyio.streams.text import TextReceiveStream
from mcp.client import stdio as _sdk
from mcp.client._transport import TransportStreams
from mcp.client.stdio import StdioServerParameters
from mcp.shared.message import SessionMessage

logger = _sdk.logger

#: sha256 of the SDK ``stdio_client`` source this copy was made from (mcp 2.3.0).
SDK_STDIO_CLIENT_SHA256 = "ee669cfe97d99a4623058992b0a40a7a5ad5de8e04c778eb75c7542af1f0af9b"


@asynccontextmanager
async def linear_stdio_client(
    server: StdioServerParameters, errlog: TextIO = sys.stderr
) -> AsyncGenerator[TransportStreams, None]:
    """Spawns an MCP server subprocess and connects to it over stdin/stdout.

    Raises:
        OSError: If the server process cannot be spawned.
        ValueError: If the spawn parameters are invalid (embedded NUL bytes).
    """
    command = await _sdk._get_executable_command(server.command)

    process = await _sdk._create_platform_compatible_process(
        command=command,
        args=server.args,
        env=_sdk.get_default_environment() | (server.env or {}),
        errlog=errlog,
        cwd=server.cwd,
    )

    # The spawn succeeded; no awaits until the task group is entered, or a
    # cancellation delivered in the gap would leak the live process.
    read_stream_writer, read_stream = anyio.create_memory_object_stream[SessionMessage | Exception](
        0
    )
    write_stream, write_stream_reader = anyio.create_memory_object_stream[SessionMessage](0)

    shutting_down = False
    writer_done = anyio.Event()

    async def stdout_reader() -> None:
        assert process.stdout, "Opened process is missing stdout"

        stdout = TextReceiveStream(
            process.stdout, encoding=server.encoding, errors=server.encoding_error_handler
        )
        try:
            async with read_stream_writer:
                try:
                    # One line at a time; no read-ahead while a delivery is blocked.
                    # Linear: each chunk is scanned once, and a line's pieces are
                    # joined once, when its newline arrives (the SDK re-copies the
                    # whole partial line for every chunk: python-sdk#3699).
                    pending: list[str] = []
                    async for chunk in stdout:
                        lines: list[str] = []
                        start = 0
                        while (end := chunk.find("\n", start)) >= 0:
                            pending.append(chunk[start:end])
                            lines.append("".join(pending))
                            pending.clear()
                            start = end + 1
                        if start < len(chunk):
                            pending.append(chunk[start:])
                        for line in lines:
                            try:
                                await read_stream_writer.send(_sdk._parse_line(line))
                            except (anyio.ClosedResourceError, anyio.BrokenResourceError):
                                return  # the session is gone; only the drain below remains
                finally:
                    await _sdk._drain_stdout(process)
        except anyio.ClosedResourceError:
            pass  # our own shutdown closed the stdout stream under the read
        except (anyio.BrokenResourceError, ConnectionError):
            # Teardown noise during shutdown, a real failure otherwise; either way
            # the session sees clean closure when the read stream closes.
            if not shutting_down:
                logger.exception("Reading from the MCP server's stdout failed mid-session")

    async def stdin_writer() -> None:
        assert process.stdin, "Opened process is missing stdin"

        try:
            async with write_stream_reader:
                async for session_message in write_stream_reader:
                    json = session_message.message.model_dump_json(
                        by_alias=True, exclude_unset=True
                    )
                    data = (json + "\n").encode(
                        encoding=server.encoding, errors=server.encoding_error_handler
                    )
                    await process.stdin.send(data)
        except (anyio.ClosedResourceError, anyio.BrokenResourceError, OSError):
            # The server may still be alive: close the read stream so the session
            # sees the connection end instead of a request hanging forever.
            await read_stream_writer.aclose()
        finally:
            writer_done.set()

    async def shutdown() -> None:
        """Winds the transport down: stop traffic, flush, stop the server, release the streams."""
        # Unblock the reader into its drain: a server stuck writing stdout cannot
        # read its stdin, so draining is what lets the flush below complete.
        read_stream.close()
        # Bounded window for the writer to flush already-accepted messages.
        write_stream.close()
        with anyio.move_on_after(_sdk._WRITER_FLUSH_TIMEOUT) as flush_scope:
            await writer_done.wait()
        if flush_scope.cancelled_caught:
            await anyio.lowlevel.cancel_shielded_checkpoint()  # resync coverage on 3.11 (gh-106749)
        await _sdk._stop_server_process(process)
        await _sdk._aclose_all(read_stream, write_stream, read_stream_writer, write_stream_reader)
        # One pass so unblocked tasks exit via their except paths before the cancel.
        await anyio.lowlevel.checkpoint()

    async with anyio.create_task_group() as tg:
        tg.start_soon(stdout_reader)
        tg.start_soon(stdin_writer)
        try:
            yield read_stream, write_stream
        finally:
            shutting_down = True
            # Shutdown must finish even under caller cancellation, or the server
            # process would leak; every wait inside is bounded. (Native
            # task.cancel() and the fallback's worker threads can still defeat it.)
            with anyio.CancelScope(shield=True):
                await shutdown()
            # Unstick pipe tasks a kill survivor's open pipe end could still block.
            tg.cancel_scope.cancel()
    # The cancel lands via throw(); one yield resyncs 3.11 coverage (gh-106749).
    await anyio.lowlevel.cancel_shielded_checkpoint()


def install() -> None:
    """Make fastmcp's stdio transport spawn upstreams through
    :func:`linear_stdio_client` (idempotent)."""
    import fastmcp.client.transports.stdio as fastmcp_stdio

    setattr(fastmcp_stdio, "stdio_client", linear_stdio_client)
