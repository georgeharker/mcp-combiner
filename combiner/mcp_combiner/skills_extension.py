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

import asyncio
import json
import logging
from collections.abc import Sequence
from typing import Any

from fastmcp.exceptions import NotFoundError
from fastmcp.server.extensions import MethodBinding, ServerExtension
from fastmcp.skills import GetSkillResult, ListSkillsResult, MCPSkill, Skill
from fastmcp.skills.models import GetSkillParams, ListSkillsParams, SkillResource
from fastmcp.utilities.pagination import paginate_request
from mcp.shared.exceptions import MCPError
from mcp_types import INTERNAL_ERROR, INVALID_PARAMS
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

from mcp_combiner.listpaging import list_page_size
from mcp_combiner.skills_sync import SKILL_SCHEME, skill_roots

logger = logging.getLogger("mcp-combiner")

#: The SEP-2640 extension identifier (advertised under capabilities.extensions).
SKILLS_EXTENSION_ID = "io.modelcontextprotocol/skills"

#: JSON-RPC "resource not found": what the combiner's outermost middleware
#: (fastmcp's ErrorHandlingMiddleware) turns a NotFoundError into.
RESOURCE_NOT_FOUND = -32002

#: Skills read at once while building a listing (two upstream reads each).
_READ_CONCURRENCY = 8

#: Failures already logged (server, skill, reason): a broken skill is logged
#: once, not on every skills/list.
_reported: set[tuple[str, str, str]] = set()


class SkillLoadError(Exception):
    """A skill that is listed but couldn't be read or parsed."""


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
    if frontmatter.name != name:
        raise ValueError(f"SKILL.md names the skill {frontmatter.name!r}, its URI {name!r}")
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

    async def _load(self, server: str, name: str) -> MCPSkill:
        """*server*'s skill *name*, read through the calling chat's view.

        Raises ``NotFoundError`` when the chat can't see it (server off for the
        chat, or no such skill) and :class:`SkillLoadError` when it exists but
        can't be read or parsed."""
        base = f"{SKILL_SCHEME}{server}/{name}"
        try:
            manifest_result, skill_md_result = await asyncio.gather(
                self.server.read_resource(f"{base}/_manifest"),
                self.server.read_resource(f"{base}/SKILL.md"),
            )
        except NotFoundError:
            raise
        except MCPError as exc:
            if exc.error.code == RESOURCE_NOT_FOUND:
                raise NotFoundError(str(exc)) from exc
            raise SkillLoadError(f"could not be read: {exc}") from exc
        except Exception as exc:
            raise SkillLoadError(f"could not be read: {exc}") from exc
        try:
            return entry_from(server, name, _text(manifest_result), _text(skill_md_result))
        except Exception as exc:
            raise SkillLoadError(str(exc)) from exc

    async def _entry(self, server: str, name: str, limit: asyncio.Semaphore) -> MCPSkill | None:
        """For a listing: the entry, or None (logged once per distinct reason)."""
        async with limit:
            try:
                return await self._load(server, name)
            except (NotFoundError, SkillLoadError) as exc:
                key = (server, name, str(exc))
                if key not in _reported:
                    _reported.add(key)
                    logger.warning("skills: %s/%s left out of skills/list: %s", server, name, exc)
                return None

    async def _handle_list(self, context: Any, params: ListSkillsParams) -> ListSkillsResult:
        limit = asyncio.Semaphore(_READ_CONCURRENCY)
        loaded = await asyncio.gather(*(self._entry(s, n, limit) for s, n in await self._roots()))
        entries = [e for e in loaded if e is not None]
        page, next_cursor = paginate_request(entries, params.cursor, list_page_size())
        return ListSkillsResult(skills=page, next_cursor=next_cursor)

    async def _handle_get(self, context: Any, params: GetSkillParams) -> GetSkillResult:
        # Read the one skill directly: the resource path refuses a server that
        # is off for the chat, so no listing is needed to check visibility.
        roots = skill_roots([params.uri])
        if not roots:
            raise MCPError(code=INVALID_PARAMS, message=f"Unknown skill URI: {params.uri}")
        server, name = roots[0]
        try:
            return GetSkillResult(skill=await self._load(server, name))
        except NotFoundError:
            raise MCPError(
                code=INVALID_PARAMS, message=f"Unknown skill URI: {params.uri}"
            ) from None
        except SkillLoadError as exc:
            raise MCPError(
                code=INTERNAL_ERROR, message=f"Skill {params.uri} could not be loaded: {exc}"
            ) from exc
