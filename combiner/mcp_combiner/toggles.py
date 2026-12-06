"""Global collection and server toggles that outlive a reload and a restart.

``combiner__enable_collection`` / ``combiner__disable_collection`` and
``combiner__enable_server`` / ``combiner__disable_server`` change what runs for
every chat. Each toggle is recorded with the file's own setting at the time
(a collection's ``enabled``, a server's ``disabled``). A config reload, or a
restart through the handover, keeps the toggle while the file's setting for
that collection or server is unchanged; when the file's setting changes, the
file wins and the toggle is dropped. The same rule holds for chats: a chat's
own on/off for a collection survives unless the file changes that
collection's ``enabled``. A cold start reads the file only.
"""

from __future__ import annotations

import logging
from typing import Any

from mcp_combiner.config import CombinerConfig
from mcp_combiner.runtime import RUNTIME

logger = logging.getLogger("mcp-combiner")


def record_collection(config: CombinerConfig, name: str, on: bool) -> None:
    """A global toggle of collection *name* (it must be loaded)."""
    previous = RUNTIME.collection_overrides.get(name)
    file_value = previous[1] if previous else config.collections[name].enabled
    RUNTIME.collection_overrides[name] = (on, file_value)


def record_server(config: CombinerConfig, name: str, on: bool) -> None:
    """A global toggle of server *name* (it must be configured)."""
    RUNTIME.server_overrides[name] = on
    RUNTIME.server_override_file[name] = config.servers[name].disabled_in_file


def forget_server(name: str) -> None:
    RUNTIME.server_overrides.pop(name, None)
    RUNTIME.server_override_file.pop(name, None)


def file_collections(config: CombinerConfig) -> dict[str, bool]:
    """Each loaded collection's ``enabled`` as the file has it (a toggled one's
    value from before its toggle)."""
    return {
        name: RUNTIME.collection_overrides[name][1]
        if name in RUNTIME.collection_overrides
        else collection.enabled
        for name, collection in config.collections.items()
    }


def carry_over(old_file: dict[str, bool] | None, new_cfg: CombinerConfig) -> list[str]:
    """Apply the kept toggles to a freshly loaded *new_cfg* and drop the rest.

    *old_file*: the collections' file values the toggles and chats were made
    against (None: unknown, so no chat state is dropped). Returns a short
    description of what was kept and dropped, for the reload summary."""
    notes: list[str] = []
    new_file = {name: c.enabled for name, c in new_cfg.collections.items()}

    for name, (on, file_value) in list(RUNTIME.collection_overrides.items()):
        collection = new_cfg.collections.get(name)
        if collection is not None and collection.enabled == file_value:
            new_cfg.collections[name] = collection.model_copy(update={"enabled": on})
            notes.append(f"kept collection {name} {'on' if on else 'off'}")
        else:
            del RUNTIME.collection_overrides[name]
            notes.append(f"collection {name} follows the file again")

    for name, on in list(RUNTIME.server_overrides.items()):
        srv = new_cfg.servers.get(name)
        if srv is not None and srv.disabled_in_file == RUNTIME.server_override_file.get(name):
            if not any(c in new_cfg.collections for c in srv.collections):
                # Collection-governed servers read the override in
                # chatcollections.should_run; the others carry it here.
                srv.disabled = not on
            notes.append(f"kept server {name} {'on' if on else 'off'}")
        else:
            forget_server(name)
            notes.append(f"server {name} follows the file again")

    if old_file is not None:
        changed = sorted(
            name
            for name in set(old_file) | set(new_file)
            if old_file.get(name) != new_file.get(name)
        )
        for name in changed:
            dropped = _drop_chat_choices(name)
            if dropped:
                notes.append(
                    f"{dropped} chat choice(s) for collection {name} dropped (file changed)"
                )

    if notes:
        logger.info("toggles: %s", "; ".join(notes))
    return notes


def _drop_chat_choices(name: str) -> int:
    """Every chat's own on/off for collection *name*; returns how many."""
    sessions = RUNTIME.sessions
    count = 0
    for store in (sessions.token_collections, sessions.sid_collections):
        for key in list(store):
            state = store[key]
            if name in state:
                count += 1
                rest = {k: v for k, v in state.items() if k != name}
                if rest:
                    store[key] = rest
                else:
                    del store[key]
    return count


def snapshot(config: CombinerConfig) -> dict[str, Any]:
    """The handover's record of the toggles and the file they were made against."""
    return {
        "collection_overrides": {
            name: [on, file_value]
            for name, (on, file_value) in RUNTIME.collection_overrides.items()
        },
        "server_overrides": {
            name: [on, RUNTIME.server_override_file.get(name, False)]
            for name, on in RUNTIME.server_overrides.items()
        },
        "collections_file": file_collections(config),
    }


def restore(payload: dict[str, Any]) -> None:
    """Take the predecessor's toggles; :func:`carry_over` applies them to the
    config at startup (RUNTIME.handover_collections_file is what it compares)."""
    for name, pair in dict(payload.get("collection_overrides", {})).items():
        on, file_value = pair
        RUNTIME.collection_overrides[str(name)] = (bool(on), bool(file_value))
    for name, pair in dict(payload.get("server_overrides", {})).items():
        on, file_value = pair
        RUNTIME.server_overrides[str(name)] = bool(on)
        RUNTIME.server_override_file[str(name)] = bool(file_value)
    raw = payload.get("collections_file")
    RUNTIME.handover_collections_file = (
        {str(k): bool(v) for k, v in dict(raw).items()} if isinstance(raw, dict) else None
    )
