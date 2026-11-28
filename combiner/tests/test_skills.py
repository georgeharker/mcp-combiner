"""Combiner-served skills: an upstream's skill (fastmcp SkillsDirectoryProvider)
comes through the combiner as resources under skill://<server>/<name>/...,
and `mcp-combiner skills sync` installs it (docs/designs/skills-distribution.md)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from conftest import ProcFactory, mockserver_argv
from fastmcp import Client
from mcp.types import TextResourceContents

from mcp_combiner.runtime import CLIENT_CONNECT_MODE

pytestmark = pytest.mark.e2e

SKILL_MD = """---
name: demo-skill
description: How to use the mock server well.
---
# Demo skill

See [the reference](ref.md).
"""


def write_skill(root: Path, name: str = "demo-skill", body: str = SKILL_MD) -> Path:
    d = root / name
    (d / "refs").mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(body.replace("demo-skill", name))
    (d / "ref.md").write_text(f"reference for {name}\n")
    (d / "refs" / "deep.md").write_text("deep\n")
    return d


async def start(procs: ProcFactory, tmp_path: Path, servers: dict[str, Path | None]) -> Any:
    entries: dict[str, Any] = {}
    for name, skills in servers.items():
        argv = mockserver_argv(name, "stdio")
        entry: dict[str, Any] = {"command": argv[0], "args": argv[1:]}
        if skills is not None:
            entry["env"] = {"MOCK_SKILLS_DIR": str(skills)}
        entries[name] = entry
    config = tmp_path / "servers.json"
    config.write_text(json.dumps({"mcpServers": entries}))
    combiner = await procs.start_combiner(
        config, extra_args=["--log-file", str(tmp_path / "combiner.log")]
    )
    for name in servers:
        await combiner.wait_server_state(name, ("ready",), timeout=60.0)
    return combiner


async def _text(c: Client[Any], uri: str) -> str:
    content = (await c.read_resource(uri))[0]
    assert isinstance(content, TextResourceContents), content
    return content.text


async def test_an_upstream_skill_comes_through_under_the_server_prefix(
    procs: ProcFactory, tmp_path: Path
) -> None:
    write_skill(tmp_path / "skills")
    combiner = await start(procs, tmp_path, {"mockup": tmp_path / "skills", "plain": None})
    async with Client(f"{combiner.mcp_url}", mode=CLIENT_CONNECT_MODE) as c:
        uris = sorted(
            str(r.uri) for r in await c.list_resources() if str(r.uri).startswith("skill:")
        )
        manifest = json.loads(await _text(c, "skill://mockup/demo-skill/_manifest"))
        deep = await _text(c, "skill://mockup/demo-skill/refs/deep.md")
    assert "skill://mockup/demo-skill/SKILL.md" in uris
    assert "skill://mockup/demo-skill/_manifest" in uris
    assert all(u.startswith("skill://mockup/") for u in uris), uris
    assert manifest["skill"] == "demo-skill"
    assert {f["path"] for f in manifest["files"]} == {"SKILL.md", "ref.md", "refs/deep.md"}
    assert deep == "deep\n"
