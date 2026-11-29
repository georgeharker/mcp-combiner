"""``skills/list`` and ``skills/get`` (SEP-2640) for 2026-revision clients,
filtered per chat — built only on fastmcp's public API.

fastmcp's own ``SkillsExtension`` (registered by ``ProxyProvider(skills=True)``)
lists each upstream's skills as the upstream reports them; its handlers are
registered as low-level request handlers, so they bypass the middleware where
the combiner applies per-chat availability (collections, per-chat disables).
This extension instead derives the entries from the combiner's OWN resource
listing — ``self.server.list_resources()`` / ``read_resource()``, which run the
middleware for the calling chat — so a chat lists exactly the skills of the
servers it can see:

- every ``skill://<server>/<name>/SKILL.md`` resource the chat can list is one
  skill; its ``_manifest`` gives the files (paths, sha256 digests, sizes) and
  ``SKILL.md``'s frontmatter its name and description;
- the entry's resources are ``skill://<server>/<name>/<path>``, readable through
  the same filtered resource path.

This works whatever era the upstream speaks (its skill is resources either way).
The combiner's upstream proxies keep ``skills=False``, so fastmcp's extension is
never registered alongside this one.

Public API used: ``ServerExtension``, ``MethodBinding``, ``FastMCP.add_extension``,
``FastMCP.list_resources`` / ``read_resource``, the ``fastmcp.skills`` models,
``paginate_request``, ``Skill.from_files`` (frontmatter).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from typing import Any

from fastmcp.server.extensions import MethodBinding, ServerExtension
from fastmcp.skills import GetSkillResult, ListSkillsResult, MCPSkill, Skill
from fastmcp.skills.models import GetSkillParams, ListSkillsParams, SkillResource
from fastmcp.utilities.pagination import paginate_request
from mcp.shared.exceptions import MCPError
from mcp_types import INVALID_PARAMS
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

from mcp_combiner.listpaging import list_page_size
from mcp_combiner.skills_sync import SKILL_SCHEME, skill_roots

logger = logging.getLogger("mcp-combiner")

#: The SEP-2640 extension identifier (advertised under capabilities.extensions).
SKILLS_EXTENSION_ID = "io.modelcontextprotocol/skills"


def _text(result: Any) -> str:
    """The text of a ``ResourceResult``'s first content item."""
    content = result.contents[0].content
    return content.decode("utf-8") if isinstance(content, bytes) else str(content)


def entry_from(server: str, name: str, manifest_text: str, skill_md: str) -> MCPSkill:
    """The SEP-2640 entry for *server*'s skill *name*, from its served
    ``_manifest`` and ``SKILL.md`` (frontmatter parsed by fastmcp's public
    ``Skill.from_files``). Raises ``ValueError`` on a malformed manifest or
    SKILL.md."""
    base = f"{SKILL_SCHEME}{server}/{name}"
    try:
        manifest = json.loads(manifest_text)
        files = manifest["files"]
        resources = [
            SkillResource(uri=f"{base}/{f['path']}", digest=f["hash"], size=f["size"])
            for f in files
        ]
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"malformed _manifest: {exc}") from exc
    frontmatter = Skill.from_files({"SKILL.md": skill_md}).frontmatter
    return MCPSkill(uri=f"{base}/SKILL.md", frontmatter=frontmatter, resources=resources)


class CombinerSkillsExtension(ServerExtension):
    """Serves ``skills/list`` / ``skills/get`` from the calling chat's view of
    the combiner's ``skill://`` resources."""

    identifier = SKILLS_EXTENSION_ID

    def methods(self) -> Sequence[MethodBinding]:
        versions = frozenset(MODERN_PROTOCOL_VERSIONS)
        return (
            MethodBinding(
                method="skills/list",
                params_type=ListSkillsParams,
                handler=self._handle_list,
                protocol_versions=versions,
            ),
            MethodBinding(
                method="skills/get",
                params_type=GetSkillParams,
                handler=self._handle_get,
                protocol_versions=versions,
            ),
        )

    async def _roots(self) -> list[tuple[str, str]]:
        resources = await self.server.list_resources()
        return skill_roots([str(r.uri) for r in resources])

    async def _entry(self, server: str, name: str) -> MCPSkill | None:
        base = f"{SKILL_SCHEME}{server}/{name}"
        try:
            manifest = _text(await self.server.read_resource(f"{base}/_manifest"))
            skill_md = _text(await self.server.read_resource(f"{base}/SKILL.md"))
            return entry_from(server, name, manifest, skill_md)
        except Exception as exc:
            logger.warning("skills: %s/%s left out of skills/list: %s", server, name, exc)
            return None

    async def _handle_list(self, context: Any, params: ListSkillsParams) -> ListSkillsResult:
        entries = [e for s, n in await self._roots() if (e := await self._entry(s, n)) is not None]
        page, next_cursor = paginate_request(entries, params.cursor, list_page_size())
        return ListSkillsResult(skills=page, next_cursor=next_cursor)

    async def _handle_get(self, context: Any, params: GetSkillParams) -> GetSkillResult:
        for server, name in await self._roots():
            if params.uri == f"{SKILL_SCHEME}{server}/{name}/SKILL.md":
                entry = await self._entry(server, name)
                if entry is not None:
                    return GetSkillResult(skill=entry)
        raise MCPError(code=INVALID_PARAMS, message=f"Unknown skill URI: {params.uri}")
