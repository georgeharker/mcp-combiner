"""Sampling policy: whether an upstream may ask a chat's client to run its model.

The root policy is ``servers.json``'s top-level ``"sampling"``; a chat's client
may send its project's setting (walked up from the chat's folder, the files
named by ``"projectFiles"``) on the per-chat filter call. The chat gets the
narrower of the two. A project can only narrow, never widen, so a repo can't
switch a chat to answering without asking, or open the conversation to a server.

Modes: ``yes`` (forward; the client answers without asking), ``ask`` (forward;
the client asks the user), ``no`` (refused here, before the client hears of
it). ``context``: whether an ``includeContext`` request may reach the client;
otherwise it is forwarded as ``"none"``.

Design 01M94FE369TJT705K0TFEJJHRE.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Literal

import mcp.types as mt
from fastmcp.exceptions import ToolError

logger = logging.getLogger("mcp-combiner")

#: ``_meta`` key on a sampling request whose ``includeContext`` the policy cut
#: to ``"none"``: the value the upstream asked for (handshake clients only).
CONTEXT_CUT_META_KEY = "com.georgeharker.mcp-combiner/contextCut"

SamplingMode = Literal["yes", "ask", "no"]
SAMPLING_MODES: tuple[SamplingMode, ...] = ("no", "ask", "yes")  # narrow -> wide
DEFAULT_PROJECT_FILES: tuple[str, ...] = (".mcp-combiner.json",)


@dataclass(frozen=True)
class SamplingPolicy:
    mode: SamplingMode = "ask"
    context: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"mode": self.mode, "context": self.context}


def parse_sampling(raw: Any, where: str = "sampling") -> SamplingPolicy:
    """``"ask"`` or ``{"mode": "ask", "context": false}``; missing keys default."""
    if raw is None:
        return SamplingPolicy()
    if isinstance(raw, str):
        raw = {"mode": raw}
    if not isinstance(raw, dict):
        raise ValueError(f'{where} must be "yes", "ask", "no" or an object; got {raw!r}')
    mode = raw.get("mode", "ask")
    if mode not in SAMPLING_MODES:
        raise ValueError(f'{where}.mode must be "yes", "ask" or "no"; got {mode!r}')
    context = raw.get("context", False)
    if not isinstance(context, bool):
        raise ValueError(f"{where}.context must be true or false; got {context!r}")
    return SamplingPolicy(mode=mode, context=context)


def parse_project_files(raw: Any) -> tuple[str, ...]:
    """``"projectFiles"``: the file names a client looks for walking up from a
    chat's folder. Bare names only (no paths)."""
    if raw is None:
        return DEFAULT_PROJECT_FILES
    if not isinstance(raw, list) or not raw or not all(isinstance(n, str) and n for n in raw):
        raise ValueError(f"projectFiles must be a non-empty list of file names; got {raw!r}")
    for name in raw:
        if "/" in name or "\\" in name or name in (".", ".."):
            raise ValueError(f"projectFiles entries are file names, not paths; got {name!r}")
    return tuple(raw)


def narrower(root: SamplingPolicy, project: SamplingPolicy | None) -> SamplingPolicy:
    """The chat's policy: the project can only narrow the root."""
    if project is None:
        return root
    mode = SAMPLING_MODES[min(SAMPLING_MODES.index(root.mode), SAMPLING_MODES.index(project.mode))]
    return SamplingPolicy(mode=mode, context=root.context and project.context)


def root_policy() -> SamplingPolicy:
    from mcp_combiner.runtime import RUNTIME

    config = RUNTIME.config
    return config.sampling if config is not None else SamplingPolicy()


def effective(token: str | None) -> SamplingPolicy:
    """The policy for the chat *token* (root alone for a tokenless chat)."""
    from mcp_combiner.runtime import RUNTIME

    project = RUNTIME.sessions.token_sampling.get(token) if token else None
    return narrower(root_policy(), project)


def gate(request: mt.InputRequest, token: str | None) -> mt.InputRequest:
    """Apply the chat's policy to an input request about to reach its client:
    a sampling request is refused (``no``) or has ``includeContext`` cut to
    ``"none"`` (context not allowed). Other requests pass unchanged."""
    if not isinstance(request, mt.CreateMessageRequest):
        return request
    policy = effective(token)
    if policy.mode == "no":
        raise ToolError(
            "Sampling isn't allowed for this chat (the combiner's sampling policy is "
            "\"no\"), so the upstream can't ask the client's model"
        )
    params = request.params
    if not policy.context and params.include_context not in (None, "none"):
        logger.info(
            "sampling: a request asked for the conversation (%s); context isn't allowed "
            "for this chat, so it goes to the client as 'none'",
            params.include_context,
        )
        # Tell a handshake client it was asked for and cut, so its dialog can
        # say so (the 2026 wire carries no _meta on input requests).
        meta = {**(params.meta or {}), CONTEXT_CUT_META_KEY: params.include_context}
        params = params.model_copy(update={"include_context": "none", "meta": meta})
        return request.model_copy(update={"params": params})
    return request


def chat_token_of_request() -> str | None:
    """The chat token of the downstream request being handled, if any."""
    from fastmcp.server.dependencies import get_http_headers

    from mcp_combiner.isolated import TOKEN_HEADER

    try:
        return get_http_headers().get(TOKEN_HEADER) or None
    except Exception:  # noqa: BLE001 — no request context
        return None
