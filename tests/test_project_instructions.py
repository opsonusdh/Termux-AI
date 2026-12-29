"""Project instruction pickup (AGENTS.md / CLAUDE.md) — behavior tests.

Verifies the pickup contract of core/project_instructions.py:

* file priority inside one root (AGENTS.md > CLAUDE.md > .cursorrules >
  .github/copilot-instructions.md);
* root priority (explicit path > active project state > repo root);
* the active project's ``project_path`` in data/state.json is honored
  (initialize_project now stores it);
* truncation at the cap, with the truncation note in the block;
* the block carries the precedence statement and the fenced content;
* nothing is injected when no instruction file exists.

The state-store tests monkeypatch STATE_FILE so the user's real
data/state.json is never touched.
"""
import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
CORE = os.path.join(REPO_ROOT, "core")
if CORE not in sys.path:
    sys.path.insert(0, CORE)

import paths
import pytest

from core import project_instructions as pi
from core.project_instructions import (
    INSTRUCTION_FILES,
    pick_project_instructions,
    project_instructions_block,
)


@pytest.fixture
def repo_root(monkeypatch, tmp_path):
    """Point the module's repo-root fallback at a temp dir."""
    monkeypatch.setattr(paths, "ROOT", str(tmp_path))
    return tmp_path


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path


def test_file_priority_inside_one_root(repo_root):
    for name in INSTRUCTION_FILES:
        _write(os.path.join(str(repo_root), name), f"content of {name}")
    found = pick_project_instructions()
    assert found["path"].endswith("AGENTS.md")
    assert found["content"] == "content of AGENTS.md"


def test_claude_md_used_when_no_agents_md(repo_root):
    _write(os.path.join(str(repo_root), "CLAUDE.md"), "claude rules")
    found = pick_project_instructions()
    assert found["path"].endswith("CLAUDE.md")
    assert found["content"] == "claude rules"


def test_cursorrules_and_copilot_fallback(repo_root):
    _write(os.path.join(str(repo_root), ".cursorrules"), "cursor rules")
    assert pick_project_instructions()["content"] == "cursor rules"
    # Higher-priority file wins even when it was created later.
    _write(os.path.join(str(repo_root), "AGENTS.md"), "agents rules")
    assert pick_project_instructions()["content"] == "agents rules"


def test_no_file_means_no_block(repo_root):
    (repo_root / "unrelated.txt").write_text("nothing")
    assert pick_project_instructions() == {}
    assert project_instructions_block() == ""


def test_explicit_path_beats_state_and_root(repo_root, tmp_path):
    other = tmp_path / "external-repo"
    other.mkdir()
    _write(str(other / "AGENTS.md"), "external repo rules")
    _write(os.path.join(str(repo_root), "AGENTS.md"), "root rules")
    found = pick_project_instructions(project_path=str(other))
    assert found["content"] == "external repo rules"
    assert "external-repo" in found["root"]


def test_active_project_path_is_honored(repo_root, tmp_path, monkeypatch):
    other = tmp_path / "project-repo"
    other.mkdir()
    _write(str(other / "AGENTS.md"), "state-project rules")
    _write(os.path.join(str(repo_root), "AGENTS.md"), "root rules")

    state_file = tmp_path / "state.json"
    state_file.write_text(
        '{"project_name": "p", "goal": "g", "project_path": "%s", '
        '"status": "active"}' % str(other).replace("\\", "\\\\")
    )
    import agent.state_manager as state_manager
    monkeypatch.setattr(state_manager, "STATE_FILE", str(state_file))

    found = pick_project_instructions()
    assert found["content"] == "state-project rules"


def test_truncation_caps_content_and_notes_the_block(repo_root):
    _write(os.path.join(str(repo_root), "AGENTS.md"), "x" * (pi.MAX_CHARS + 500))
    found = pick_project_instructions()
    assert found["truncated"] is True
    assert len(found["content"]) == pi.MAX_CHARS
    block = project_instructions_block()
    assert "truncated" in block
    assert found["path"] in block


def test_block_carries_precedence_statement(repo_root):
    _write(os.path.join(str(repo_root), "AGENTS.md"), "use 4-space indent")
    block = project_instructions_block()
    assert "[PROJECT INSTRUCTIONS — AGENTS.md" in block
    assert "never override runtime safety" in block
    assert "use 4-space indent" in block


def test_initialize_project_stores_normalized_path(tmp_path, monkeypatch):
    import agent.state_manager as state_manager
    state_file = tmp_path / "state.json"
    monkeypatch.setattr(state_manager, "STATE_FILE", str(state_file))
    state_manager.initialize_project("p", "g", project_path=str(tmp_path))
    state = state_manager.load_state()
    assert state["project_path"] == os.path.abspath(str(tmp_path))


def test_initialize_project_without_path_stores_none(tmp_path, monkeypatch):
    import agent.state_manager as state_manager
    state_file = tmp_path / "state.json"
    monkeypatch.setattr(state_manager, "STATE_FILE", str(state_file))
    state_manager.initialize_project("p", "g")
    assert state_manager.load_state().get("project_path") is None
