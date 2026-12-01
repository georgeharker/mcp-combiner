"""Install the skills of the combiner's enabled servers into clients' skill
directories (docs/designs/skills-distribution.md).

An upstream serves one skill with fastmcp's ``SkillsDirectoryProvider``; behind
the combiner its files are resources ``skill://<server>/<name>/SKILL.md``,
``…/_manifest`` (paths, sizes, sha256 digests) and ``…/<path>``. ``fetch`` reads
them through the combiner as a plain MCP client (a bare session sees every
enabled server), verifying each file against the manifest. ``plan`` decides,
from what is on disk, what to install, update, remove or skip, honouring the
``.installed-by`` ownership markers shared with the servers' own standalone
installers; ``apply`` carries it out, staging each skill in a temporary sibling
and renaming it into place.

The marker digest is ``sha256:`` + sha256 of the ``_manifest`` text exactly as
served (UTF-8) — the definition svg-mcp's and cribsheet's installers use, so
"current" checks agree across owners.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import logging
import os
import re
import shutil
import uuid
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Literal

logger = logging.getLogger("mcp-combiner")

OWNER = "mcp-combiner"
STANDALONE = "standalone"
MARKER = ".installed-by"
SKILL_SCHEME = "skill://"

#: Agent Skills names: lowercase letters, digits, single hyphens (also a safe dir name).
_NAME = re.compile(r"^(?!-)(?!.*--)[a-z0-9-]{1,64}(?<!-)$")

TargetName = Literal["claude", "opencode", "agents"]
#: What "--target all" covers. "agents" (~/.agents/skills, read by Pi AND
#: OpenCode) stays available on request but isn't in "all": Pi loads the
#: combiner's skills live, and a copy there would shadow them.
TARGETS: tuple[TargetName, ...] = ("claude", "opencode")


def target_dir(target: TargetName) -> Path:
    """The user-level skills directory a target's clients read."""
    if target == "claude":
        base = os.environ.get("CLAUDE_CONFIG_DIR")
        return (Path(base).expanduser() if base else Path.home() / ".claude") / "skills"
    if target == "opencode":
        base = os.environ.get("XDG_CONFIG_HOME")
        return (
            (Path(base).expanduser() if base else Path.home() / ".config") / "opencode" / "skills"
        )
    return Path.home() / ".agents" / "skills"


def shared_dir_warnings(roots: list[tuple[str, Path]]) -> list[str]:
    """Warnings for targets that land in another client's skills directory:
    two targets resolving to one directory, or a non-"agents" target that IS
    ~/.agents/skills (a symlink, typically Claude Code's skills dir) where Pi
    loads the combiner's skills live. Silent for plain separate directories,
    and for the shared one unless it is a symlink or holds combiner skills."""
    out: list[str] = []
    agents = target_dir("agents")
    try:
        agents_real = agents.resolve()
    except OSError:
        agents_real = agents
    seen: dict[Path, str] = {}
    for target, root in roots:
        try:
            real = root.resolve()
        except OSError:
            continue
        if real in seen:
            out.append(f"{target} and {seen[real]} are the same directory ({real}); synced once")
            continue
        seen[real] = target
        if target in ("agents", "dir") or real != agents_real:
            continue
        linked = root.is_symlink() or any(p.is_symlink() for p in root.parents)
        holds = real.is_dir() and any(
            (read_marker(d) or {}).get("owner") == OWNER for d in real.iterdir() if d.is_dir()
        )
        if linked or holds:
            out.append(
                f"{target} ({root}) is {agents} (shared with Pi and OpenCode's Agent Skills "
                "path). Pi loads the combiner's skills live and prefers them over copies "
                "there, but lists /skill:<name> twice; a separate directory avoids that"
            )
    return out


def digest(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class FetchedSkill:
    """One server's skill, read and verified through the combiner."""

    server: str
    name: str
    manifest: str  # the _manifest text as served
    files: dict[str, bytes]  # relative POSIX path -> bytes

    @property
    def digest(self) -> str:
        return digest(self.manifest)


@dataclass(frozen=True)
class Action:
    kind: Literal["install", "update", "current", "remove", "skip"]
    skill: str
    server: str | None
    reason: str = ""
    fetched: FetchedSkill | None = None

    def as_json(self) -> dict[str, Any]:
        return {
            "action": self.kind,
            "skill": self.skill,
            "server": self.server,
            "reason": self.reason,
        }


@dataclass
class ServerStates:
    """What the combiner reports per configured server (its /health)."""

    states: dict[str, str] = field(default_factory=dict)  # name -> state
    disabled: set[str] = field(default_factory=set)
    #: config key -> the name the server reports for itself (serverInfo.name).
    identities: dict[str, str] = field(default_factory=dict)

    def sources(self, server: str) -> set[str]:
        """The ``source`` values that mean *server*: its config key and the name
        it reports for itself (a standalone installer writes the latter)."""
        names = {server}
        if server in self.identities:
            names.add(self.identities[server])
        return names

    def gone(self, server: str) -> bool:
        """The server is removed from the config or disabled: its skill goes."""
        return server not in self.states or server in self.disabled

    def ready(self, server: str) -> bool:
        return self.states.get(server) == "ready"


def _safe_path(rel: str) -> PurePosixPath:
    p = PurePosixPath(rel)
    if p.is_absolute() or not p.parts or any(part in ("", ".", "..") for part in p.parts):
        raise ValueError(f"unsafe path in skill manifest: {rel!r}")
    return p


def read_marker(skill_dir: Path) -> dict[str, Any] | None:
    try:
        data = json.loads((skill_dir / MARKER).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# ── fetch ─────────────────────────────────────────────────────────────────


def _content_bytes(content: Any) -> bytes:
    text = getattr(content, "text", None)
    if isinstance(text, str):
        return text.encode("utf-8")
    blob = getattr(content, "blob", None)
    if isinstance(blob, str):
        return base64.b64decode(blob)
    raise ValueError("resource has neither text nor blob content")


async def skill_uris(client: Any) -> list[str]:
    """The URIs of the ``skill://`` resources the combiner serves *client*,
    asking it to filter its side (``com.georgeharker.mcp-combiner/uriPrefix``), so a server
    with a huge catalog doesn't ship it all just to find its skills. A server
    that ignores the filter still works: the result is filtered here too."""
    import mcp.types as mt

    from mcp_combiner.middleware import URI_PREFIX_META

    uris: list[str] = []
    cursor: str | None = None
    seen: set[str] = set()
    while True:
        params = mt.PaginatedRequestParams.model_validate(
            {"_meta": {URI_PREFIX_META: [SKILL_SCHEME]}, "cursor": cursor}
        )
        page = await client.session.list_resources(params=params)
        uris.extend(str(r.uri) for r in page.resources if str(r.uri).startswith(SKILL_SCHEME))
        cursor = page.next_cursor
        if not cursor or cursor in seen:
            return uris
        seen.add(cursor)


def skill_roots(uris: list[str]) -> list[tuple[str, str]]:
    """``(server, name)`` for every ``skill://<server>/<name>/SKILL.md`` listed."""
    roots = []
    for uri in uris:
        if not uri.startswith(SKILL_SCHEME):
            continue
        parts = uri[len(SKILL_SCHEME) :].split("/")
        if len(parts) == 3 and parts[2] == "SKILL.md" and parts[0] and _NAME.match(parts[1]):
            roots.append((parts[0], parts[1]))
    return sorted(set(roots))


async def fetch(client: Any) -> tuple[list[FetchedSkill], list[str]]:
    """Every skill the combiner serves to *client* (a connected
    ``fastmcp.Client``), verified against its manifest; plus warnings for
    skills that couldn't be read or didn't verify (they are left out)."""
    uris = await skill_uris(client)
    skills: list[FetchedSkill] = []
    warnings: list[str] = []
    for server, name in skill_roots(uris):
        base = f"{SKILL_SCHEME}{server}/{name}"
        try:
            manifest_text = _content_bytes(
                (await client.read_resource(f"{base}/_manifest"))[0]
            ).decode("utf-8")
            manifest = json.loads(manifest_text)
            if manifest.get("skill") != name:
                raise ValueError(f"manifest names skill {manifest.get('skill')!r}")
            files: dict[str, bytes] = {}
            for entry in manifest["files"]:
                rel = str(_safe_path(str(entry["path"])))
                data = _content_bytes((await client.read_resource(f"{base}/{rel}"))[0])
                got = "sha256:" + hashlib.sha256(data).hexdigest()
                if got != entry["hash"] or len(data) != entry["size"]:
                    raise ValueError(f"{rel} does not match the manifest")
                files[rel] = data
            if "SKILL.md" not in files:
                raise ValueError("manifest lists no SKILL.md")
        except Exception as exc:
            warnings.append(f"{server}/{name}: not installed ({exc})")
            continue
        skills.append(FetchedSkill(server, name, manifest_text, files))
    return skills, warnings


# ── describe (list) ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class SkillInfo:
    """What the combiner serves for one skill, without its files' contents."""

    server: str
    name: str
    description: str
    files: int
    digest: str  # of the served _manifest, as in .installed-by


def _description(skill_md: str) -> str:
    """The ``description`` in a SKILL.md's frontmatter ("" if absent)."""
    try:
        from fastmcp.skills import Skill

        return str(Skill.from_files({"SKILL.md": skill_md}).frontmatter.description)
    except Exception:
        return ""


async def describe(client: Any) -> tuple[list[SkillInfo], list[str]]:
    """Every skill the combiner serves to *client*: its name, description,
    file count and manifest digest (reads SKILL.md and _manifest only); plus
    warnings for skills that couldn't be read."""
    uris = await skill_uris(client)
    infos: list[SkillInfo] = []
    warnings: list[str] = []
    for server, name in skill_roots(uris):
        base = f"{SKILL_SCHEME}{server}/{name}"
        try:
            manifest_text = _content_bytes(
                (await client.read_resource(f"{base}/_manifest"))[0]
            ).decode("utf-8")
            skill_md = _content_bytes((await client.read_resource(f"{base}/SKILL.md"))[0]).decode(
                "utf-8"
            )
            files = len(json.loads(manifest_text).get("files", []))
        except Exception as exc:
            warnings.append(f"{server}/{name}: could not be read ({exc})")
            continue
        infos.append(SkillInfo(server, name, _description(skill_md), files, digest(manifest_text)))
    return infos, warnings


def install_state(root: Path, info: SkillInfo, servers: ServerStates | None = None) -> str:
    """How *info*'s skill is installed under *root*: "not installed",
    "current", "out of date" (ours), "standalone (svg-mcp)", "yours" (no
    marker), or "other (<source>)"."""
    d = root / info.name
    if not d.exists():
        return "not installed"
    marker = read_marker(d)
    if marker is None:
        return "yours"
    owner, source = marker.get("owner"), marker.get("source")
    sources = servers.sources(info.server) if servers is not None else {info.server}
    if owner == OWNER and source == info.server:
        return "current" if marker.get("digest") == info.digest else "out of date"
    if owner == STANDALONE and source in sources:
        current = " current" if marker.get("digest") == info.digest else " out of date"
        return f"standalone{current}"
    return f"other ({owner}/{source})"


# ── plan ──────────────────────────────────────────────────────────────────


def plan(root: Path, skills: list[FetchedSkill], servers: ServerStates) -> list[Action]:
    """What a sync into *root* does. Rules (skills-distribution.md §4):

    - absent → install (owner mcp-combiner);
    - ours → update when the digest changed, else current; remove when its
      server is gone/disabled, or is ready and no longer publishes it (a
      server that is merely down keeps its skill);
    - a standalone copy from the same server (its config key or the name it
      reports for itself) → replaced (the combiner wins);
    - unmarked (user-authored) or from another source → skipped, warned;
    - two servers publishing one name → both skipped, warned.
    """
    actions: list[Action] = []
    names = Counter(s.name for s in skills)
    wanted: dict[str, FetchedSkill] = {}
    for s in skills:
        if names[s.name] > 1:
            actions.append(
                Action("skip", s.name, s.server, "more than one server publishes this name")
            )
        else:
            wanted[s.name] = s

    for name, s in sorted(wanted.items()):
        d = root / name
        if not d.exists():
            actions.append(Action("install", name, s.server, fetched=s))
            continue
        marker = read_marker(d)
        if marker is None:
            actions.append(Action("skip", name, s.server, "exists and isn't installed by us"))
        elif marker.get("owner") == OWNER and marker.get("source") != s.server:
            actions.append(
                Action("skip", name, s.server, f"installed from {marker.get('source')!r}")
            )
        elif marker.get("owner") != OWNER and marker.get("source") not in servers.sources(s.server):
            actions.append(
                Action("skip", name, s.server, f"installed from {marker.get('source')!r}")
            )
        elif marker.get("owner") == OWNER:
            if marker.get("digest") == s.digest:
                actions.append(Action("current", name, s.server))
            else:
                actions.append(Action("update", name, s.server, "changed", fetched=s))
        elif marker.get("owner") == STANDALONE:
            actions.append(
                Action("update", name, s.server, "replacing the standalone copy", fetched=s)
            )
        else:
            actions.append(Action("skip", name, s.server, f"owned by {marker.get('owner')!r}"))

    if root.is_dir():
        for d in sorted(root.iterdir()):
            if d.name.startswith(".") or d.name in wanted or not d.is_dir():
                continue
            marker = read_marker(d)
            if marker is None or marker.get("owner") != OWNER:
                continue
            server = str(marker.get("source") or "")
            if any(a.skill == d.name for a in actions):
                continue  # a name collision this run: leave the existing copy
            if servers.gone(server):
                actions.append(Action("remove", d.name, server, "server gone or disabled"))
            elif servers.ready(server):
                actions.append(Action("remove", d.name, server, "server no longer publishes it"))
    return actions


# ── apply ─────────────────────────────────────────────────────────────────


def _marker(s: FetchedSkill) -> dict[str, Any]:
    return {
        "owner": OWNER,
        "source": s.server,
        "skill": s.name,
        "version": None,
        "digest": s.digest,
        "installed_at": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _install(root: Path, s: FetchedSkill) -> None:
    root.mkdir(parents=True, exist_ok=True)
    tag = uuid.uuid4().hex[:8]
    staging = root / f".{s.name}.tmp-{tag}"
    staging.mkdir()
    try:
        for rel, data in s.files.items():
            path = staging / _safe_path(rel)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        (staging / MARKER).write_text(json.dumps(_marker(s), indent=2) + "\n")
        final = root / s.name
        old = root / f".{s.name}.old-{tag}"
        if final.exists():
            final.rename(old)
        staging.rename(final)
        shutil.rmtree(old, ignore_errors=True)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def apply(root: Path, actions: list[Action]) -> list[Action]:
    """Carry out *actions*; returns those that failed, as skips."""
    failed: list[Action] = []
    for a in actions:
        try:
            if a.kind in ("install", "update") and a.fetched is not None:
                _install(root, a.fetched)
            elif a.kind == "remove":
                tag = uuid.uuid4().hex[:8]
                gone = root / f".{a.skill}.old-{tag}"
                (root / a.skill).rename(gone)
                shutil.rmtree(gone, ignore_errors=True)
        except OSError as exc:
            failed.append(Action("skip", a.skill, a.server, f"{a.kind} failed: {exc}"))
    return failed
