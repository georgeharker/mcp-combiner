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

import httpx2
import mcp.types as mt
import pytest
from conftest import ProcFactory, mockserver_argv
from fastmcp import Client
from fastmcp.skills import ListSkillsResult, SkillsClientExtension
from fastmcp.skills.models import ListSkillsParams, ListSkillsRequest
from mcp.shared.exceptions import MCPError
from mcp.types import TextResourceContents
from mcp_types import METHOD_NOT_FOUND
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

from mcp_combiner.era import CLIENT_PROTOCOL_ENV
from mcp_combiner.middleware import URI_PREFIX_META
from mcp_combiner.runtime import CLIENT_CONNECT_MODE
from mcp_combiner.skills_extension import entry_from
from mcp_combiner.skills_sync import (
    FetchedSkill,
    ServerStates,
    apply,
    plan,
    shared_dir_warnings,
    skill_roots,
    skill_uris,
)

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


async def start(
    procs: ProcFactory,
    tmp_path: Path,
    servers: dict[str, Path | None],
    env: dict[str, str] | None = None,
) -> Any:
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
        config, env=env, extra_args=["--log-file", str(tmp_path / "combiner.log")]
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


async def test_a_server_off_for_a_chat_hides_its_skill_resources(
    procs: ProcFactory, tmp_path: Path
) -> None:
    """Per-chat availability covers resources and templates (skill:// included),
    not only tools: chat A turns the server off and no longer sees or reads them;
    chat B is unaffected."""
    write_skill(tmp_path / "skills")
    combiner = await start(procs, tmp_path, {"mockup": tmp_path / "skills"})
    a = Client(f"{combiner.mcp_url}/chat-skills-aaaa", mode=CLIENT_CONNECT_MODE)
    b = Client(f"{combiner.mcp_url}/chat-skills-bbbb", mode=CLIENT_CONNECT_MODE)
    async with a, b:
        await a.call_tool("combiner__session_disable_server", {"server_name": "mockup"})
        a_uris = [str(r.uri) for r in await a.list_resources()]
        a_templates = [t.uri_template for t in await a.list_resource_templates()]
        b_uris = [str(r.uri) for r in await b.list_resources()]
        with pytest.raises(Exception, match="unavailable"):
            await a.read_resource("skill://mockup/demo-skill/SKILL.md")
        assert await _text(b, "skill://mockup/demo-skill/SKILL.md") == SKILL_MD
    assert not any(u.startswith("skill://mockup/") for u in a_uris), a_uris
    assert not any(t.startswith("skill://mockup/") for t in a_templates), a_templates
    assert "skill://mockup/demo-skill/SKILL.md" in b_uris


# ── skills/list + skills/get (2026 clients) ──────────────────────────────


async def test_skills_list_and_get_follow_the_chats_view(
    procs: ProcFactory, tmp_path: Path
) -> None:
    """A 2026 client's skills/list|get come from its own view of the skill://
    resources: per-chat availability applies, and the entry's digests match
    the served manifest."""
    write_skill(tmp_path / "skills")
    combiner = await start(
        procs, tmp_path, {"mockup": tmp_path / "skills"}, env={CLIENT_PROTOCOL_ENV: "auto"}
    )
    uri = "skill://mockup/demo-skill/SKILL.md"
    a = Client(f"{combiner.mcp_url}/chat-sk26-aaaa", extensions=[SkillsClientExtension()])
    b = Client(f"{combiner.mcp_url}/chat-sk26-bbbb", extensions=[SkillsClientExtension()])
    async with a, b:
        listed = await a.list_skills_mcp()
        assert [s.uri for s in listed.skills] == [uri]
        entry = listed.skills[0]
        assert entry.frontmatter.name == "demo-skill"
        manifest = json.loads(await _text(a, "skill://mockup/demo-skill/_manifest"))
        assert isinstance(entry.resources, list)
        assert {(r.uri, r.digest, r.size) for r in entry.resources} == {
            (f"skill://mockup/demo-skill/{f['path']}", f["hash"], f["size"])
            for f in manifest["files"]
        }
        assert (await a.get_skill_mcp(uri)).skill.uri == uri

        await a.call_tool("combiner__session_disable_server", {"server_name": "mockup"})
        assert (await a.list_skills_mcp()).skills == []
        with pytest.raises(Exception, match="Unknown skill"):
            await a.get_skill_mcp(uri)
        assert [s.uri for s in (await b.list_skills_mcp()).skills] == [uri]


def test_sync_replaces_a_standalone_copy_named_by_the_servers_own_identity(
    tmp_path: Path,
) -> None:
    """A standalone installer writes the package's identity (serverInfo.name),
    which can differ from the combiner's config key for that server."""
    _marked(tmp_path, "demo-skill", owner="standalone", source="svg-mcp", digest="x")
    s = _fetched(server="svg")  # configured as "svg"
    plain = ServerStates(states={"svg": "ready"})
    assert _kinds(plan(tmp_path, [s], plain)) == {"demo-skill": "skip"}
    known = ServerStates(states={"svg": "ready"}, identities={"svg": "svg-mcp"})
    assert _kinds(plan(tmp_path, [s], known)) == {"demo-skill": "update"}
    other = ServerStates(states={"svg": "ready"}, identities={"svg": "something-else"})
    assert _kinds(plan(tmp_path, [s], other)) == {"demo-skill": "skip"}


async def test_health_reports_each_servers_own_name(procs: ProcFactory, tmp_path: Path) -> None:
    """A config key that differs from the server's serverInfo.name: /health
    carries both, and sync replaces a standalone copy keyed by the latter."""
    write_skill(tmp_path / "skills")
    argv = mockserver_argv("mockup", "stdio")
    entry = {
        "command": argv[0],
        "args": argv[1:],
        "env": {"MOCK_SKILLS_DIR": str(tmp_path / "skills")},
    }
    config = tmp_path / "servers.json"
    config.write_text(json.dumps({"mcpServers": {"alias": entry}}))
    combiner = await procs.start_combiner(config)
    await combiner.wait_server_state("alias", ("ready",), timeout=60.0)
    async with httpx2.AsyncClient() as http:
        health = (await http.get(f"{combiner.base_url}/health", timeout=5.0)).json()
    assert health["servers"]["alias"]["server_info_name"] == "mockup"

    dest = tmp_path / "dest"
    _marked(dest, "demo-skill", owner="standalone", source="mockup", digest="x")
    report = await _sync(combiner, "sync", "--dir", str(dest))
    assert [(a["action"], a["skill"]) for a in report["actions"]] == [("update", "demo-skill")]
    marker = json.loads((dest / "demo-skill" / ".installed-by").read_text())
    assert marker["owner"] == "mcp-combiner" and marker["source"] == "alias"


# ── review follow-ups ────────────────────────────────────────────────────


def test_an_entry_whose_name_disagrees_with_its_uri_is_refused() -> None:
    manifest = json.dumps(
        {"skill": "bar", "files": [{"path": "SKILL.md", "hash": "sha256:" + "0" * 64, "size": 1}]}
    )
    skill_md = "---\nname: foo\ndescription: d\n---\n# x\n"
    with pytest.raises(ValueError, match="names the skill 'foo'"):
        entry_from("srv", "bar", manifest, skill_md)
    with pytest.raises(ValueError, match="malformed _manifest"):
        entry_from("srv", "foo", "{not json", skill_md)


async def test_a_pre_2026_client_gets_method_not_found_for_skills_list(
    procs: ProcFactory, tmp_path: Path
) -> None:
    write_skill(tmp_path / "skills")
    combiner = await start(procs, tmp_path, {"mockup": tmp_path / "skills"})
    async with Client(f"{combiner.mcp_url}/chat-sk-old", mode=CLIENT_CONNECT_MODE) as c:
        assert c.protocol_version not in MODERN_PROTOCOL_VERSIONS
        with pytest.raises(MCPError) as err:
            await c.session.send_request(
                ListSkillsRequest(params=ListSkillsParams()), ListSkillsResult
            )
    assert err.value.error.code == METHOD_NOT_FOUND


async def test_a_collection_that_is_off_hides_prompts_and_resources(
    procs: ProcFactory, tmp_path: Path
) -> None:
    """A server in a collection that is off for this chat (another chat turned
    it on, so the server runs): its prompts and resources are hidden and
    refused here until this chat turns the collection on too."""
    write_skill(tmp_path / "skills")
    argv = mockserver_argv("mockup", "stdio", era_asks=True)
    entry = {
        "command": argv[0],
        "args": argv[1:],
        "env": {"MOCK_SKILLS_DIR": str(tmp_path / "skills")},
        "collections": ["extra"],
    }
    config = tmp_path / "servers.json"
    config.write_text(
        json.dumps({"collections": {"extra": {"enabled": False}}, "mcpServers": {"mockup": entry}})
    )
    combiner = await procs.start_combiner(config)
    other = Client(f"{combiner.mcp_url}/chat-sk-coll-on", mode=CLIENT_CONNECT_MODE)
    c = Client(f"{combiner.mcp_url}/chat-sk-coll-off", mode=CLIENT_CONNECT_MODE)
    async with other, c:
        await other.call_tool("combiner__session_enable_collection", {"collection": "extra"})
        await combiner.wait_server_state("mockup", ("ready",), timeout=60.0)

        prompts = [p.name for p in await c.list_prompts()]
        uris = [str(r.uri) for r in await c.list_resources()]
        assert not any(n.startswith("mockup_") for n in prompts), prompts
        assert not any(u.startswith("skill://mockup/") for u in uris), uris
        with pytest.raises(Exception, match="collection"):
            await c.get_prompt("mockup_pick_color", {"color": "red"})
        with pytest.raises(Exception, match="collection"):
            await c.read_resource("skill://mockup/demo-skill/SKILL.md")

        await c.call_tool("combiner__session_enable_collection", {"collection": "extra"})
        assert "mockup_pick_color" in [p.name for p in await c.list_prompts()]
        assert await _text(c, "skill://mockup/demo-skill/SKILL.md") == SKILL_MD


async def _ctl(combiner: Any, *args: str) -> str:
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "mcp_combiner",
        *args,
        "--url",
        combiner.base_url,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    assert proc.returncode == 0, err.decode()
    return out.decode()


async def test_skills_list_and_status_show_the_served_skills(
    procs: ProcFactory, tmp_path: Path
) -> None:
    write_skill(tmp_path / "skills")
    combiner = await start(procs, tmp_path, {"mockup": tmp_path / "skills", "plain": None})
    dest = tmp_path / "dest"

    listed = json.loads(await _ctl(combiner, "skills", "list", "--dir", str(dest), "--json"))
    assert [(r["server"], r["skill"], r["files"]) for r in listed["skills"]] == [
        ("mockup", "demo-skill", 3)
    ]
    assert listed["skills"][0]["description"] == "How to use the mock server well."
    assert listed["skills"][0]["installed"] == {"dir": "not installed"}

    await _sync(combiner, "sync", "--dir", str(dest))
    text = await _ctl(combiner, "skills", "list", "--dir", str(dest))
    assert "demo-skill  [mockup]  3 file(s)" in text
    assert "How to use the mock server well." in text
    assert "dir: current" in text

    status = json.loads(await _ctl(combiner, "status", "--json"))
    assert status["skills"] == {"mockup": ["demo-skill"]}
    plain = await _ctl(combiner, "status")
    assert "skill: demo-skill" in plain
    assert "plain" in plain and "skill:" not in next(
        line for line in plain.splitlines() if " plain " in line
    )


def test_shared_dir_warnings_only_for_symlinked_or_populated_agents_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    agents = tmp_path / ".agents" / "skills"
    agents.mkdir(parents=True)
    separate = tmp_path / "claude-skills"
    separate.mkdir()
    # A plain separate directory: silent.
    assert shared_dir_warnings([("claude", separate), ("opencode", tmp_path / "oc")]) == []
    # Claude's dir symlinked to ~/.agents/skills: warned.
    link = tmp_path / "linked-skills"
    link.symlink_to(agents)
    warns = shared_dir_warnings([("claude", link)])
    assert len(warns) == 1 and "shared with Pi" in warns[0]
    # Two targets resolving to one directory: warned, synced once.
    warns = shared_dir_warnings([("claude", link), ("opencode", agents)])
    assert any("same directory" in w for w in warns)
    # Asking for "agents" explicitly: silent.
    assert shared_dir_warnings([("agents", agents)]) == []


# ── resource filters (issue #23) ─────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "include", "exclude"),
    [
        (None, [], []),
        (["ui://*"], ["ui://*"], []),
        ({"include": ["ui://*"]}, ["ui://*"], []),
        ({"exclude": ["docs://*"]}, [], ["docs://*"]),
    ],
    ids=["none", "list", "include", "exclude"],
)
def test_resource_filter_takes_an_include_or_an_exclude_list(
    raw: Any, include: list[str], exclude: list[str]
) -> None:
    from mcp_combiner.config import ServerConfig

    entry: dict[str, Any] = {"command": "x"}
    if raw is not None:
        entry["resourceFilter"] = raw
    srv = ServerConfig.from_dict("s", entry)
    assert (srv.resource_filter, srv.resource_exclude) == (include, exclude)


@pytest.mark.parametrize(
    "raw",
    [{"include": ["a"], "exclude": ["b"]}, {"only": ["a"]}, "ui://*", {"exclude": "docs://*"}],
    ids=["both", "unknown-key", "string", "exclude-not-list"],
)
def test_resource_filter_rejects_bad_shapes(raw: Any) -> None:
    from mcp_combiner.config import ServerConfig

    with pytest.raises(ValueError, match="resourceFilter"):
        ServerConfig.from_dict("s", {"command": "x", "resourceFilter": raw})


async def test_a_uri_prefix_filter_returns_only_matching_resources(
    procs: ProcFactory, tmp_path: Path
) -> None:
    """Our clients ask the combiner to filter its side (_meta uriPrefix): only
    skill:// entries come back; an unfiltered listing still has everything."""
    write_skill(tmp_path / "skills")
    combiner = await start(procs, tmp_path, {"mockup": tmp_path / "skills"})
    async with Client(f"{combiner.mcp_url}/chat-sk-prefix", mode=CLIENT_CONNECT_MODE) as c:
        everything = [str(r.uri) for r in await c.list_resources()]
        assert any(not u.startswith("skill://") for u in everything), everything
        assert await skill_uris(c) == [u for u in everything if u.startswith("skill://")]
        params = mt.PaginatedRequestParams.model_validate(
            {"_meta": {URI_PREFIX_META: ["skill://"]}}
        )
        page = await c.session.list_resources(params=params)
        assert page.resources and all(str(r.uri).startswith("skill://") for r in page.resources)


async def test_resource_filter_exclude_hides_matching_resources(
    procs: ProcFactory, tmp_path: Path
) -> None:
    write_skill(tmp_path / "skills")
    argv = mockserver_argv("mockup", "stdio")
    entry = {
        "command": argv[0],
        "args": argv[1:],
        "env": {"MOCK_SKILLS_DIR": str(tmp_path / "skills")},
        "resourceFilter": {"exclude": ["skill://*"]},
    }
    config = tmp_path / "servers.json"
    config.write_text(json.dumps({"mcpServers": {"mockup": entry}}))
    combiner = await procs.start_combiner(config)
    await combiner.wait_server_state("mockup", ("ready",), timeout=60.0)
    async with Client(f"{combiner.mcp_url}/chat-sk-excl", mode=CLIENT_CONNECT_MODE) as c:
        uris = [str(r.uri) for r in await c.list_resources()]
    assert uris and not any(u.startswith("skill://") for u in uris), uris
