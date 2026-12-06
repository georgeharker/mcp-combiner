"""A chat's project settings, read on the client side (design 01M94FE369TJT705K0TFEJJHRE).

The combiner can't walk a chat's project tree (it doesn't know the folder), so
a client does: it finds the files the combiner's ``projectFiles`` names
(default ``.mcp-combiner.json``) walking up from the chat's folder, merges
them outermost first, and sends the result on the per-chat filter call. Pi and
Neovim do this in-process; the Claude Code hook and the OpenCode plugin call
``mcp-combiner project apply``, which runs this module.

A project file is shaped like servers.json::

    {
      "servers": { "jina": { "disabled": true } },  # disables add up
      "onlyServers": ["github", "cribsheet"],        # allow list: replaces an inherited one
      "sampling": "no",                              # yes | ask | no, or {mode, context}: narrows
      "clients": { "claude-code": { ... } }          # per-client overrides, applied after
    }

A project can only narrow. ``.mcp-companion.json`` (the Neovim plugin's old
name and keys) is still read, with a warning.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp_combiner.sampling_policy import (
    DEFAULT_PROJECT_FILES,
    SamplingPolicy,
    narrower,
)

LEGACY_PROJECT_FILE = ".mcp-companion.json"


@dataclass
class ProjectSettings:
    disable: list[str] = field(default_factory=list)
    only: list[str] | None = None
    sampling: SamplingPolicy | None = None
    sources: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def filter_body(self) -> dict[str, Any]:
        """The per-chat filter call's body: servers, and the project's sampling
        (``None`` clears it, leaving the combiner's root policy)."""
        body: dict[str, Any] = {
            "sampling": self.sampling.to_dict() if self.sampling is not None else None
        }
        if self.only is not None:
            body["allowed_servers"] = [s for s in self.only if s not in self.disable]
        elif self.disable:
            body["disabled_servers"] = list(self.disable)
        return body

    def to_dict(self) -> dict[str, Any]:
        return {
            "disable": self.disable,
            "only": self.only,
            "sampling": self.sampling.to_dict() if self.sampling is not None else None,
            "sources": self.sources,
            "warnings": self.warnings,
        }


def find_project_files(start: Path, names: tuple[str, ...]) -> list[tuple[Path, bool]]:
    """Every project file for *start*, outermost first, as (path, legacy)."""
    dirs = [start, *start.parents]
    found: list[tuple[Path, bool]] = []
    for directory in reversed(dirs):
        for name in names:
            path = directory / name
            if path.is_file():
                found.append((path, False))
        if LEGACY_PROJECT_FILE not in names:
            legacy = directory / LEGACY_PROJECT_FILE
            if legacy.is_file():
                found.append((legacy, True))
    return found


def _names(value: Any) -> list[str] | None:
    if isinstance(value, list) and all(isinstance(v, str) and v for v in value):
        return list(value)
    return None


def _project_sampling(value: Any) -> SamplingPolicy | None:
    """A project layer's sampling value, strictly: ``"yes"|"ask"|"no"`` or
    ``{"mode": ..., "context": <bool>}``; ``None`` when it can't be read (the
    caller then fails closed: an unreadable value must never widen)."""
    if isinstance(value, str):
        value = {"mode": value}
    if not isinstance(value, dict) or value.get("mode") not in ("yes", "ask", "no"):
        return None
    context = value.get("context", False)
    if not isinstance(context, bool):
        return None
    return SamplingPolicy(mode=value["mode"], context=context)


def _apply(out: ProjectSettings, doc: dict[str, Any], where: str, legacy: bool) -> None:
    servers = doc.get("servers")
    if not isinstance(servers, dict):
        servers = doc.get("mcpServers")
    if isinstance(servers, dict):
        for name, entry in servers.items():
            if not isinstance(entry, dict):
                continue
            if entry.get("disabled") is True and name not in out.disable:
                out.disable.append(name)
            if "command" in entry or "url" in entry:
                out.warnings.append(
                    f"{where}: server '{name}' is a full definition; extra upstreams "
                    "per project aren't supported yet (ignored)"
                )
    only = _names(doc.get("onlyServers"))
    if "onlyServers" in doc and only is None:
        out.warnings.append(f"{where}: onlyServers must be a list of server names; ignored")
    if legacy and only is None:
        only = _names(doc.get("allowed_servers"))
        for name in _names(doc.get("disabled_servers")) or []:
            if name not in out.disable:
                out.disable.append(name)
    if only is not None:
        out.only = only
    if "sampling" in doc:
        layer = _project_sampling(doc["sampling"])
        if layer is None:
            out.warnings.append(
                f'{where}: sampling must be "yes", "ask", "no" or {{"mode", "context"}}; '
                'treated as "no"'
            )
            layer = SamplingPolicy(mode="no")
        out.sampling = layer if out.sampling is None else narrower(out.sampling, layer)


def read_project_settings(start: Path, names: tuple[str, ...], client: str) -> ProjectSettings:
    """Merge the project files for *start*: each file's top level, then its
    ``clients.<client>`` section (``adapters.<client>`` in a legacy file)."""
    out = ProjectSettings()
    for path, legacy in find_project_files(start, names):
        try:
            doc = json.loads(path.read_text())
        except (OSError, ValueError) as e:
            out.warnings.append(f"{path}: not valid JSON ({e}); ignored")
            continue
        if not isinstance(doc, dict):
            continue
        out.sources.append(str(path))
        if legacy:
            out.warnings.append(
                f"{path}: {LEGACY_PROJECT_FILE} is retired; rename it to {names[0]}"
            )
        _apply(out, doc, str(path), legacy)
        sections = doc.get("adapters" if legacy else "clients")
        if isinstance(sections, dict) and isinstance(sections.get(client), dict):
            _apply(out, sections[client], f"{path} ({client})", legacy)
    return out


__all__ = [
    "DEFAULT_PROJECT_FILES",
    "LEGACY_PROJECT_FILE",
    "ProjectSettings",
    "find_project_files",
    "read_project_settings",
]
