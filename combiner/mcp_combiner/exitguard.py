"""A hard deadline on shutdown (issue #23).

uvicorn handles SIGTERM / SIGINT while it serves, and drives a graceful
shutdown on the event loop. If that loop is saturated, or a lifespan teardown
step never returns (an upstream child that won't close its stdout, say), the
process stays alive holding its port, outside sharedserver's bookkeeping, and
the next start fails with "address already in use".

:func:`arm` wraps whatever SIGTERM / SIGINT handlers are installed when it
runs (call it once the server is up, i.e. uvicorn's). The first signal starts
a watchdog *thread*: Python runs signal handlers on the main thread between
bytecodes even while the loop is busy, and a thread doesn't need the loop. If
the process is still alive after the deadline, the watchdog runs the
sharedserver cleanup and ends the process.
"""

from __future__ import annotations

import logging
import os
import signal
import threading
import types
from collections.abc import Callable
from typing import Any

logger = logging.getLogger("mcp-combiner")

#: Seconds a signalled shutdown may take before the process is ended.
SHUTDOWN_DEADLINE_S = float(os.environ.get("MCP_COMBINER_SHUTDOWN_DEADLINE", "10"))

_started = threading.Event()


def _watchdog(deadline: float, cleanup: Callable[[], None], exit_fn: Callable[[int], Any]) -> None:
    # A daemon thread: a shutdown that finishes in time ends the process, and it.
    threading.Event().wait(deadline)
    logger.error(
        "shutdown did not finish within %.0fs (event loop busy or a teardown step "
        "hung); ending the process so it releases its port",
        deadline,
    )
    try:
        cleanup()
    except Exception:
        logger.debug("cleanup during forced exit failed", exc_info=True)
    for handler in logging.getLogger().handlers + logger.handlers:
        try:
            handler.flush()
        except Exception as exc:  # a broken handler mustn't stop the exit
            logger.debug("flush failed: %s", exc)
    exit_fn(1)


def start_watchdog(
    cleanup: Callable[[], None],
    deadline: float | None = None,
    exit_fn: Callable[[int], Any] = os._exit,
) -> None:
    """Start the shutdown watchdog (once)."""
    if _started.is_set():
        return
    _started.set()
    thread = threading.Thread(
        target=_watchdog,
        args=(SHUTDOWN_DEADLINE_S if deadline is None else deadline, cleanup, exit_fn),
        name="mcp-combiner-exitguard",
        daemon=True,
    )
    thread.start()


def arm(cleanup: Callable[[], None]) -> None:
    """Wrap the installed SIGTERM / SIGINT handlers so a signal also starts
    the watchdog. Main thread only (``signal.signal`` requires it)."""
    if threading.current_thread() is not threading.main_thread():
        return
    for signum in (signal.SIGTERM, signal.SIGINT):
        previous = signal.getsignal(signum)
        if getattr(previous, "_exitguard", False):
            continue

        def handler(
            num: int,
            frame: types.FrameType | None,
            previous: Any = previous,
        ) -> None:
            start_watchdog(cleanup)
            if callable(previous):
                previous(num, frame)
            elif previous == signal.SIG_DFL:
                signal.signal(num, signal.SIG_DFL)
                os.kill(os.getpid(), num)

        handler._exitguard = True  # type: ignore[attr-defined]
        signal.signal(signum, handler)
