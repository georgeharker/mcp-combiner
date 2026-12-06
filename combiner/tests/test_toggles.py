"""Global collection / server toggles and chats' collection choices survive a
config reload and a handover restart unless the file changes that
collection's ``enabled`` / that server's ``disabled`` (mcp_combiner.toggles)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from mcp_combiner import runtime, toggles
from mcp_combiner.config import CombinerConfig
from mcp_combiner.runtime import RUNTIME

CHAT = (True, "tok-a")


@pytest.fixture(autouse=True)
def _clean_runtime() -> Iterator[None]:
    runtime.reset()
    yield
    runtime.reset()


def _load(tmp_path: Path, collections: dict[str, Any], servers: dict[str, Any]) -> CombinerConfig:
    path = tmp_path / "servers.json"
    path.write_text(
        json.dumps(
            {
                "collections": collections,
                "mcpServers": {n: {"command": "true", **extra} for n, extra in servers.items()},
            }
        )
    )
    return CombinerConfig.load(str(path))


SERVERS = {"mock": {"collections": ["test"]}, "plain": {}}


def _toggled(tmp_path: Path) -> CombinerConfig:
    """The running config after: test turned on globally, plain turned off,
    and a chat turning test off for itself."""
    cfg = _load(tmp_path, {"test": {"enabled": False}}, SERVERS)
    toggles.record_collection(cfg, "test", True)
    cfg.collections["test"] = cfg.collections["test"].model_copy(update={"enabled": True})
    toggles.record_server(cfg, "plain", False)
    cfg.servers["plain"].disabled = True
    RUNTIME.sessions.set_collection(CHAT, "test", False)
    return cfg


def test_an_unchanged_file_keeps_every_toggle_and_chat_choice(tmp_path: Path) -> None:
    old = _toggled(tmp_path)
    new = _load(tmp_path, {"test": {"enabled": False}}, SERVERS)
    toggles.carry_over(toggles.file_collections(old), new)
    assert new.collections["test"].enabled is True
    assert new.servers["plain"].disabled is True
    assert RUNTIME.server_overrides == {"plain": False}
    assert RUNTIME.sessions.collections_of(CHAT) == {"test": False}


def test_a_changed_collection_follows_the_file_and_drops_chat_choices(tmp_path: Path) -> None:
    old = _toggled(tmp_path)
    new = _load(tmp_path, {"test": {"enabled": True}}, SERVERS)  # the file changed it
    notes = toggles.carry_over(toggles.file_collections(old), new)
    assert new.collections["test"].enabled is True  # the file's value, not the toggle
    assert "test" not in RUNTIME.collection_overrides
    assert RUNTIME.sessions.collections_of(CHAT) == {}
    assert any("follows the file" in n for n in notes)
    # Unrelated: the server toggle stays.
    assert RUNTIME.server_overrides == {"plain": False}


def test_a_changed_server_follows_the_file(tmp_path: Path) -> None:
    old = _toggled(tmp_path)
    new = _load(tmp_path, {"test": {"enabled": False}}, {**SERVERS, "plain": {"disabled": True}})
    toggles.carry_over(toggles.file_collections(old), new)
    assert "plain" not in RUNTIME.server_overrides
    assert new.collections["test"].enabled is True  # the collection toggle stays


def test_a_second_toggle_keeps_the_original_file_value(tmp_path: Path) -> None:
    cfg = _toggled(tmp_path)
    toggles.record_collection(cfg, "test", False)  # config now says on (toggled)
    assert RUNTIME.collection_overrides["test"] == (False, False)


def test_the_handover_carries_toggles_and_the_file_they_were_made_against(
    tmp_path: Path,
) -> None:
    old = _toggled(tmp_path)
    payload = json.loads(json.dumps(toggles.snapshot(old)))  # as written to disk
    runtime.reset()
    toggles.restore(payload)
    new = _load(tmp_path, {"test": {"enabled": False}}, SERVERS)
    toggles.carry_over(RUNTIME.handover_collections_file, new)
    assert new.collections["test"].enabled is True
    assert new.servers["plain"].disabled is True
