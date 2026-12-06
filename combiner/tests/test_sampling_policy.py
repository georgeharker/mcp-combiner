"""The sampling policy (design 01M94FE369TJT705K0TFEJJHRE): the root in
servers.json, a chat's project narrowing it on the per-chat filter call, and
the gate every forwarded sampling request passes."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import mcp.types as mt
import pytest
from fastmcp.exceptions import ToolError
from starlette.testclient import TestClient

from mcp_combiner import sampling_policy
from mcp_combiner.config import CombinerConfig
from mcp_combiner.runtime import RUNTIME, reset
from mcp_combiner.sampling_policy import SamplingPolicy, narrower, parse_sampling

FIXTURES = Path(__file__).parent / "fixtures"


def _config(tmp_path: Path, **top: Any) -> Path:
    doc = json.loads((FIXTURES / "servers.json").read_text())
    doc.update(top)
    path = tmp_path / "servers.json"
    path.write_text(json.dumps(doc))
    return path


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    reset()
    yield
    reset()


class TestParse:
    def test_defaults(self, tmp_path: Path) -> None:
        config = CombinerConfig.load(str(_config(tmp_path)))
        assert config.sampling == SamplingPolicy(mode="ask", context=False)
        assert config.project_files == (".mcp-combiner.json",)

    def test_shorthand_and_object(self) -> None:
        assert parse_sampling("no") == SamplingPolicy(mode="no")
        assert parse_sampling({"mode": "yes", "context": True}) == SamplingPolicy("yes", True)
        assert parse_sampling({"context": True}) == SamplingPolicy("ask", True)

    @pytest.mark.parametrize("bad", ["maybe", {"mode": "auto"}, {"context": "yes"}, 3])
    def test_bad_values_fail_the_load(self, tmp_path: Path, bad: Any) -> None:
        with pytest.raises(ValueError, match="sampling"):
            CombinerConfig.load(str(_config(tmp_path, sampling=bad)))

    def test_project_files(self, tmp_path: Path) -> None:
        names = [".mcp-combiner.json", ".combiner.json"]
        config = CombinerConfig.load(str(_config(tmp_path, projectFiles=names)))
        assert config.project_files == tuple(names)

    @pytest.mark.parametrize("bad", [[], "x.json", ["a/b.json"], [".."], [""]])
    def test_project_files_are_names(self, tmp_path: Path, bad: Any) -> None:
        with pytest.raises(ValueError, match="projectFiles"):
            CombinerConfig.load(str(_config(tmp_path, projectFiles=bad)))


class TestNarrowing:
    @pytest.mark.parametrize(
        ("root", "project", "mode"),
        [
            ("yes", "ask", "ask"),
            ("yes", "no", "no"),
            ("ask", "yes", "ask"),  # a project can't widen
            ("no", "yes", "no"),
            ("ask", "ask", "ask"),
        ],
    )
    def test_the_narrower_mode_wins(self, root: str, project: str, mode: str) -> None:
        got = narrower(parse_sampling(root), parse_sampling(project))
        assert got.mode == mode

    def test_context_needs_both(self) -> None:
        root = SamplingPolicy("yes", True)
        assert narrower(root, SamplingPolicy("yes", False)).context is False
        assert narrower(root, SamplingPolicy("yes", True)).context is True
        assert narrower(SamplingPolicy("yes", False), SamplingPolicy("yes", True)).context is False

    def test_no_project_is_the_root(self) -> None:
        root = SamplingPolicy("yes", True)
        assert narrower(root, None) is root


def _sampling(include_context: str | None = None) -> mt.CreateMessageRequest:
    return mt.CreateMessageRequest(
        params=mt.CreateMessageRequestParams(
            messages=[
                mt.SamplingMessage(role="user", content=mt.TextContent(type="text", text="hi"))
            ],
            max_tokens=10,
            include_context=include_context,  # type: ignore[arg-type]
        )
    )


class TestGate:
    def _root(self, tmp_path: Path, sampling: Any) -> None:
        RUNTIME.config = CombinerConfig.load(str(_config(tmp_path, sampling=sampling)))

    def test_no_refuses(self, tmp_path: Path) -> None:
        self._root(tmp_path, "no")
        with pytest.raises(ToolError, match="isn't allowed"):
            sampling_policy.gate(_sampling(), "chat-1")

    def test_a_project_no_refuses_only_its_chat(self, tmp_path: Path) -> None:
        self._root(tmp_path, "yes")
        RUNTIME.sessions.token_sampling["chat-1"] = SamplingPolicy("no")
        with pytest.raises(ToolError):
            sampling_policy.gate(_sampling(), "chat-1")
        assert sampling_policy.gate(_sampling(), "chat-2") is not None

    def test_context_is_cut_unless_allowed(self, tmp_path: Path) -> None:
        self._root(tmp_path, {"mode": "ask", "context": False})
        gated = sampling_policy.gate(_sampling("allServers"), "chat-1")
        assert isinstance(gated, mt.CreateMessageRequest)
        assert gated.params.include_context == "none"
        # The client is told it was asked for and cut (handshake _meta).
        assert gated.params.meta is not None
        assert gated.params.meta[sampling_policy.CONTEXT_CUT_META_KEY] == "allServers"

        self._root(tmp_path, {"mode": "ask", "context": True})
        gated = sampling_policy.gate(_sampling("thisServer"), "chat-1")
        assert isinstance(gated, mt.CreateMessageRequest)
        assert gated.params.include_context == "thisServer"

    def test_other_asks_pass(self, tmp_path: Path) -> None:
        self._root(tmp_path, "no")
        roots = mt.ListRootsRequest()
        assert sampling_policy.gate(roots, "chat-1") is roots


class TestRoutes:
    @pytest.fixture
    def client(self, tmp_path: Path) -> TestClient:
        from mcp_combiner.server import create_combiner

        path = _config(
            tmp_path, sampling={"mode": "yes", "context": True}, projectFiles=[".p.json"]
        )
        combiner = create_combiner(str(path))
        return TestClient(combiner.http_app(), raise_server_exceptions=False)

    def test_project_config_is_published(self, client: TestClient) -> None:
        resp = client.get("/sessions/project-config")
        assert resp.status_code == 200
        assert resp.json() == {
            "projectFiles": [".p.json"],
            "sampling": {"mode": "yes", "context": True},
        }

    def test_a_project_narrows_its_chat(self, client: TestClient) -> None:
        resp = client.post(
            "/sessions/token/chat-p/filter", json={"sampling": {"mode": "ask", "context": False}}
        )
        assert resp.status_code == 200
        assert resp.json()["sampling"] == {"mode": "ask", "context": False}
        # Another chat keeps the root; GET reports the effective policy.
        other = client.get("/sessions/token/chat-q/filter").json()
        assert other["sampling"] == {"mode": "yes", "context": True}
        # A project can't widen past the root.
        resp = client.post("/sessions/token/chat-p/filter", json={"sampling": "yes"})
        assert resp.json()["sampling"]["mode"] == "yes"
        client.post("/sessions/token/chat-r/filter", json={"sampling": "no"})
        assert client.get("/sessions/token/chat-r/filter").json()["sampling"]["mode"] == "no"

    def test_bad_sampling_is_a_400_and_changes_nothing(self, client: TestClient) -> None:
        resp = client.post(
            "/sessions/token/chat-p/filter",
            json={"sampling": "maybe", "disabled_servers": ["everything"]},
        )
        assert resp.status_code == 400
        # The request's other fields weren't applied either.
        assert client.get("/sessions/token/chat-p/filter").json()["disabled_servers"] == []

    @pytest.mark.parametrize(
        "bad",
        [
            {"collection_on": "no-such-collection"},
            {"collections": {"x": "on"}},
            {"enabled_servers": "everything"},
            {"allowed_servers": "abc"},
        ],
    )
    def test_any_bad_field_is_a_400_and_changes_nothing(
        self, client: TestClient, bad: dict[str, Any]
    ) -> None:
        resp = client.post(
            "/sessions/token/chat-p/filter",
            json={"sampling": "no", "disabled_servers": ["everything"], **bad},
        )
        assert resp.status_code == 400
        state = client.get("/sessions/token/chat-p/filter").json()
        assert state["disabled_servers"] == []
        assert state["sampling"]["mode"] == "yes"

    def test_delete_clears_it(self, client: TestClient) -> None:
        client.post("/sessions/token/chat-p/filter", json={"sampling": "no"})
        client.delete("/sessions/token/chat-p/filter")
        assert client.get("/sessions/token/chat-p/filter").json()["sampling"]["mode"] == "yes"
