"""The shared project-file cases (tests/fixtures/project-files.json), run
against the Python reader. The Pi and Neovim suites run the same file, so the
three readers can't drift apart (found by the dev review)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from mcp_combiner.project_files import read_project_settings
from mcp_combiner.sampling_policy import DEFAULT_PROJECT_FILES

FIXTURE = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "project-files.json"
CASES: list[dict[str, Any]] = json.loads(FIXTURE.read_text())["cases"]


def _build(root: Path, files: dict[str, Any]) -> None:
    for rel, content in files.items():
        path = root / rel
        if isinstance(content, dict) and content.get("$dir"):
            path.mkdir(parents=True, exist_ok=True)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if isinstance(content, str) else json.dumps(content))


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_shared_case(tmp_path: Path, case: dict[str, Any]) -> None:
    _build(tmp_path, case["files"])
    start = (tmp_path / case["start"]).resolve()
    start.mkdir(parents=True, exist_ok=True)
    got = read_project_settings(start, DEFAULT_PROJECT_FILES, case["client"])
    expect = case["expect"]
    assert sorted(got.disable) == expect["disable"]
    assert got.only == expect["only"]
    assert (got.sampling.to_dict() if got.sampling else None) == expect["sampling"]
