"""Combiner-served skills: an upstream's skill (fastmcp SkillsDirectoryProvider)
comes through the combiner as resources under skill://<server>/<name>/...,
and `mcp-combiner skills sync` installs it (docs/designs/skills-distribution.md)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from conftest import ProcFactory, mockserver_argv
from fastmcp import Client
from mcp.types import TextResourceContents

from mcp_combiner.runtime import CLIENT_CONNECT_MODE
from mcp_combiner.skills_sync import FetchedSkill, ServerStates, apply, plan, skill_roots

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


# ── sync: ownership rules (pure) ─────────────────────────────────────────


def _fetched(server: str = "mockup", name: str = "demo-skill", body: str = "v1") -> FetchedSkill:
    files = {"SKILL.md": body.encode()}
    manifest = json.dumps({"skill": name, "files": [{"path": "SKILL.md"}], "v": body})
    return FetchedSkill(server, name, manifest, files)


def _marked(root: Path, name: str, **marker: Any) -> Path:
    d = root / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("old")
    if marker:
        (d / ".installed-by").write_text(json.dumps(marker))
    return d


READY = ServerStates(states={"mockup": "ready", "other": "ready"})


def _kinds(actions: list[Any]) -> dict[str, str]:
    return {a.skill: a.kind for a in actions}


def test_sync_installs_then_is_current_then_updates(tmp_path: Path) -> None:
    s = _fetched()
    assert _kinds(plan(tmp_path, [s], READY)) == {"demo-skill": "install"}
    assert apply(tmp_path, plan(tmp_path, [s], READY)) == []
    marker = json.loads((tmp_path / "demo-skill" / ".installed-by").read_text())
    assert marker["owner"] == "mcp-combiner" and marker["source"] == "mockup"
    assert marker["digest"] == s.digest
    assert _kinds(plan(tmp_path, [s], READY)) == {"demo-skill": "current"}
    changed = _fetched(body="v2")
    assert _kinds(plan(tmp_path, [changed], READY)) == {"demo-skill": "update"}
    apply(tmp_path, plan(tmp_path, [changed], READY))
    assert (tmp_path / "demo-skill" / "SKILL.md").read_text() == "v2"
    # Nothing staged is left behind.
    assert [p.name for p in tmp_path.iterdir()] == ["demo-skill"]


def test_sync_replaces_a_standalone_copy_of_the_same_server(tmp_path: Path) -> None:
    _marked(tmp_path, "demo-skill", owner="standalone", source="mockup", digest="x")
    actions = plan(tmp_path, [_fetched()], READY)
    assert _kinds(actions) == {"demo-skill": "update"}
    apply(tmp_path, actions)
    marker = json.loads((tmp_path / "demo-skill" / ".installed-by").read_text())
    assert marker["owner"] == "mcp-combiner"


def test_sync_never_touches_user_skills_or_other_sources(tmp_path: Path) -> None:
    _marked(tmp_path, "demo-skill")  # unmarked: the user's
    _marked(tmp_path, "theirs", owner="standalone", source="elsewhere", digest="x")
    actions = plan(tmp_path, [_fetched(), _fetched(name="theirs")], READY)
    assert _kinds(actions) == {"demo-skill": "skip", "theirs": "skip"}
    apply(tmp_path, actions)
    assert (tmp_path / "demo-skill" / "SKILL.md").read_text() == "old"


def test_sync_skips_a_name_two_servers_publish(tmp_path: Path) -> None:
    actions = plan(tmp_path, [_fetched(), _fetched(server="other")], READY)
    assert {a.kind for a in actions} == {"skip"}


def test_sync_removes_only_when_the_server_is_gone_or_dropped_it(tmp_path: Path) -> None:
    ours = {"owner": "mcp-combiner", "digest": "x"}
    _marked(tmp_path, "gone-skill", source="removed", **ours)
    _marked(tmp_path, "off-skill", source="disabled", **ours)
    _marked(tmp_path, "down-skill", source="down", **ours)
    _marked(tmp_path, "dropped-skill", source="mockup", **ours)
    _marked(tmp_path, "standalone-skill", owner="standalone", source="removed", digest="x")
    states = ServerStates(
        states={"disabled": "disabled", "down": "disconnected", "mockup": "ready"},
        disabled={"disabled"},
    )
    actions = plan(tmp_path, [], states)
    assert _kinds(actions) == {
        "gone-skill": "remove",
        "off-skill": "remove",
        "dropped-skill": "remove",
    }
    apply(tmp_path, actions)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["down-skill", "standalone-skill"]


def test_skill_roots_parses_only_skill_md_entries() -> None:
    assert skill_roots(
        [
            "skill://svg-mcp/svg-authoring/SKILL.md",
            "skill://svg-mcp/svg-authoring/_manifest",
            "skill://svg-authoring/SKILL.md",  # unprefixed: not behind a mount
            "skill://x/Bad_Name/SKILL.md",
            "resource://x/y/SKILL.md",
        ]
    ) == [("svg-mcp", "svg-authoring")]


# ── sync: end to end through the CLI ─────────────────────────────────────


async def _sync(combiner: Any, *args: str) -> dict[str, Any]:
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "mcp_combiner",
        "skills",
        *args,
        "--url",
        combiner.base_url,
        "--json",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    assert proc.returncode == 0, err.decode()
    return dict(json.loads(out))


async def test_skills_sync_installs_an_upstream_skill(procs: ProcFactory, tmp_path: Path) -> None:
    write_skill(tmp_path / "skills")
    combiner = await start(procs, tmp_path, {"mockup": tmp_path / "skills", "plain": None})
    dest = tmp_path / "dest"
    dry = await _sync(combiner, "sync", "--dir", str(dest), "--dry-run")
    assert [(a["action"], a["skill"]) for a in dry["actions"]] == [("install", "demo-skill")]
    assert not dest.exists()

    report = await _sync(combiner, "sync", "--dir", str(dest))
    assert report["warnings"] == []
    installed = dest / "demo-skill"
    assert (installed / "SKILL.md").read_text() == SKILL_MD
    assert (installed / "refs" / "deep.md").read_text() == "deep\n"
    marker = json.loads((installed / ".installed-by").read_text())
    async with Client(f"{combiner.mcp_url}", mode=CLIENT_CONNECT_MODE) as c:
        served = await _text(c, "skill://mockup/demo-skill/_manifest")
    assert marker["digest"] == "sha256:" + hashlib.sha256(served.encode()).hexdigest()
    assert marker["source"] == "mockup" and marker["owner"] == "mcp-combiner"

    again = await _sync(combiner, "status", "--dir", str(dest))
    assert [a["action"] for a in again["actions"]] == ["current"]
