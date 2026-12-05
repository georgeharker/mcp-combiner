"""The Claude Code SessionStart hook (plugins/claude/hooks/start.sh) always
exits 0 with exactly one JSON object, even when the script aborts: Claude Code
documents SessionStart hook JSON as processed on exit 0. Runs the hook's
prelude (its functions and EXIT trap) in isolation, with no claude or
sharedserver on PATH."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[2] / "plugins" / "claude" / "hooks" / "start.sh"
TRAP_LINE = "trap _on_exit EXIT"

# The hook lives in the repository's plugins/, outside the combiner package: a build
# that has only the combiner (the Nix flake's sandbox) has nothing to test here.
pytestmark = pytest.mark.skipif(
    not HOOK.exists(), reason="plugins/claude/hooks/start.sh isn't in this tree"
)


def _prelude() -> str:
    text = HOOK.read_text()
    end = text.index(TRAP_LINE) + len(TRAP_LINE)
    return text[:end] + "\n"


def _run(tmp_path: Path, body: str) -> subprocess.CompletedProcess[str]:
    root = tmp_path / "plugin"
    root.mkdir()
    (root / "instructions.txt").write_text("# Combined MCP servers\nuse the combiner\n")
    script = tmp_path / "hook.sh"
    script.write_text(_prelude() + body)
    return subprocess.run(
        ["/bin/bash", str(script)],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "CLAUDE_PLUGIN_ROOT": str(root), "HOME": str(tmp_path)},
        timeout=30,
    )


@pytest.mark.parametrize(
    "body",
    ['echo "$NOT_SET_ANYWHERE"\n', "exit 3\n"],
    ids=["unbound-variable", "explicit-nonzero"],
)
def test_an_aborted_hook_exits_0_and_says_so(tmp_path: Path, body: str) -> None:
    result = _run(tmp_path, body)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)  # exactly one JSON object
    assert "use the combiner" in payload["hookSpecificOutput"]["additionalContext"]
    assert "session-start aborted (exit" in payload["systemMessage"]


def test_a_normal_run_exits_0_without_a_system_message(tmp_path: Path) -> None:
    result = _run(tmp_path, "exit 0\n")
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert "use the combiner" in payload["hookSpecificOutput"]["additionalContext"]
    assert "systemMessage" not in payload
