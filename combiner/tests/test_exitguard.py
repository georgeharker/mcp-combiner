"""Shutdown deadline and a clear port-in-use error (issue #23)."""

from __future__ import annotations

import errno
import os
import signal
import socket
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from mcp_combiner.binding import _bind_one


def test_a_hung_shutdown_is_ended_after_the_deadline(tmp_path: Path) -> None:
    """A process whose SIGTERM handler never finishes (a starved loop) is
    ended by the watchdog thread, after running the cleanup."""
    marker = tmp_path / "cleaned"
    script = tmp_path / "hang.py"
    script.write_text(
        textwrap.dedent(
            f"""
            import signal, sys, time
            from mcp_combiner import exitguard

            def cleanup():
                open({str(marker)!r}, "w").write("yes")

            def busy(num, frame):  # stands in for uvicorn's handler + a busy loop
                while True:
                    time.sleep(0.05)

            signal.signal(signal.SIGTERM, busy)
            exitguard.SHUTDOWN_DEADLINE_S = 0.5
            exitguard.arm(cleanup)
            print("ready", flush=True)
            while True:
                time.sleep(0.05)
            """
        )
    )
    proc = subprocess.Popen(
        [sys.executable, str(script)], stdout=subprocess.PIPE, text=True, cwd=tmp_path
    )
    assert proc.stdout is not None
    assert proc.stdout.readline().strip() == "ready"
    started = time.monotonic()
    proc.send_signal(signal.SIGTERM)
    try:
        code = proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert code == 1
    assert time.monotonic() - started < 5
    assert marker.read_text() == "yes"


def test_a_port_in_use_names_the_holder() -> None:
    holder = socket.socket()
    holder.bind(("127.0.0.1", 0))
    holder.listen()
    port = holder.getsockname()[1]
    try:
        with pytest.raises(OSError) as err:
            _bind_one("127.0.0.1", port)
        assert err.value.errno == errno.EADDRINUSE
        assert "already in use" in str(err.value)
        if any(os.access(os.path.join(p, "lsof"), os.X_OK) for p in os.environ["PATH"].split(":")):
            assert f"PID {os.getpid()}" in str(err.value)
    finally:
        holder.close()
