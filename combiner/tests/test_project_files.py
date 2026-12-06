"""Client-side project files (design 01M94FE369TJT705K0TFEJJHRE): the merge
rules, and ``mcp-combiner project apply`` (what the Claude Code hook and the
OpenCode plugin run) against a real combiner."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import httpx2
import pytest
from conftest import ProcFactory, write_servers_config

from mcp_combiner.project_files import read_project_settings
from mcp_combiner.sampling_policy import DEFAULT_PROJECT_FILES, SamplingPolicy

NAMES = DEFAULT_PROJECT_FILES


def _write(path: Path, doc: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(doc if isinstance(doc, str) else json.dumps(doc))


def test_layers_merge_outermost_first(tmp_path: Path) -> None:
    inner = tmp_path / "a" / "b"
    _write(
        tmp_path / ".mcp-combiner.json",
        {
            "servers": {"jina": {"disabled": True}},
            "onlyServers": ["github", "jina", "todoist"],
            "sampling": {"mode": "ask", "context": True},
        },
    )
    _write(
        inner / ".mcp-combiner.json",
        {
            "servers": {"todoist": {"disabled": True}},
            "onlyServers": ["github", "todoist"],
            "sampling": "yes",  # can't widen past the outer "ask"
        },
    )
    s = read_project_settings(inner, NAMES, "claude-code")
    assert s.disable == ["jina", "todoist"]
    assert s.only == ["github", "todoist"]
    assert s.sampling == SamplingPolicy("ask", False)
    assert s.warnings == []
    # allowed AND not disabled
    assert s.filter_body() == {
        "sampling": {"mode": "ask", "context": False},
        "allowed_servers": ["github"],
    }


def test_client_section_and_legacy_file(tmp_path: Path) -> None:
    _write(tmp_path / ".mcp-companion.json", {"disabled_servers": ["jina"]})
    _write(
        tmp_path / "sub" / ".mcp-combiner.json",
        {"sampling": "yes", "clients": {"claude-code": {"sampling": "no"}, "pi": {}}},
    )
    s = read_project_settings(tmp_path / "sub", NAMES, "claude-code")
    assert s.disable == ["jina"]
    assert s.sampling is not None and s.sampling.mode == "no"
    assert any("retired" in w for w in s.warnings)


def test_no_files_clears_project_sampling(tmp_path: Path) -> None:
    s = read_project_settings(tmp_path, NAMES, "opencode")
    assert s.filter_body() == {"sampling": None}


def test_bad_values_are_reported_not_fatal(tmp_path: Path) -> None:
    _write(tmp_path / ".mcp-combiner.json", "{ nope")
    _write(
        tmp_path / "x" / ".mcp-combiner.json",
        {"sampling": "maybe", "servers": {"extra": {"command": "npx"}}},
    )
    s = read_project_settings(tmp_path / "x", NAMES, "")
    # An unreadable sampling value fails closed: it never widens.
    assert s.sampling == SamplingPolicy("no") and s.disable == []
    assert len(s.warnings) == 3


@pytest.mark.e2e
async def test_project_apply_sets_the_chats_filter(procs: ProcFactory, tmp_path: Path) -> None:
    config = write_servers_config(tmp_path / "servers.json", {})
    doc = json.loads(config.read_text())
    doc["sampling"] = "yes"
    doc["projectFiles"] = [".team.json"]
    config.write_text(json.dumps(doc))
    combiner = await procs.start_combiner(config)

    project = tmp_path / "repo" / "pkg"
    # The default name is NOT read: the combiner names ".team.json".
    _write(tmp_path / "repo" / ".mcp-combiner.json", {"sampling": "no"})
    _write(
        tmp_path / "repo" / ".team.json",
        {
            "servers": {"neovim": {"disabled": True}},
            "clients": {"claude-code": {"sampling": "ask"}},
        },
    )
    project.mkdir(parents=True)

    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "mcp_combiner",
        "project",
        "apply",
        "--port",
        str(combiner.port),
        "--token",
        "chat-proj-1",
        "--dir",
        str(project),
        "--client",
        "claude-code",
        "--json",
        env={**os.environ},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    assert proc.returncode == 0, err.decode()
    applied = json.loads(out)
    assert applied["sampling"] == {"mode": "ask", "context": False}
    assert applied["disabled_servers"] == ["neovim"]

    async with httpx2.AsyncClient() as http:
        got = (await http.get(f"{combiner.base_url}/sessions/token/chat-proj-1/filter")).json()
    assert got["sampling"]["mode"] == "ask"
    assert got["disabled_servers"] == ["neovim"]
