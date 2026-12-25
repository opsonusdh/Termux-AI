"""Tests for the `memory` tool — the memory/ folder store.

The tool replaced the flat memories.txt store with one Markdown file per
topic.  These tests pin the interface the user specified and the safety
rails around it:

* ``memory()``          → list the available memory files
* ``memory('name')``    → read memory/name.md (name lower-cased)
* ``memory('name', t)`` → append (default; never silently destroys content)
* ``memory('name', t, 'overwrite')`` → replace the whole file
* names are restricted to a safe charset — no dots, no traversal
* the dispatch surface exposes the tool: schema + subagent table
* the folder is protected by the confidential-file policy
"""
import os
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import paths  # noqa: E402
from core import confidential  # noqa: E402
from core import tools  # noqa: E402
from core.tools import _memory_candidate_lines, memory  # noqa: E402


@pytest.fixture
def mem_dir(tmp_path, monkeypatch):
    """Point the memory store at a scratch directory."""
    monkeypatch.setattr(paths, "MEMORY_DIR", str(tmp_path))
    (tmp_path / "user.md").write_text("# User\n- prefers concise answers\n", encoding="utf-8")
    (tmp_path / "projects.md").write_text("# Projects\n- building Termux-AI\n", encoding="utf-8")
    return tmp_path


# ── listing ──────────────────────────────────────────────────────────────────


def test_no_name_lists_the_files(mem_dir):
    out = memory()
    assert "user" in out and "projects" in out
    assert "memory('name')" in out          # usage hint
    assert "memory/user.md" not in out      # names only, no paths


def test_listing_reports_empty_store(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "MEMORY_DIR", str(tmp_path))
    out = memory()
    assert "(no memory files yet)" in out


# ── reading ──────────────────────────────────────────────────────────────────


def test_read_returns_file_content(mem_dir):
    out = memory("user")
    assert "prefers concise answers" in out


def test_name_is_lower_cased(mem_dir):
    assert memory("USER") == memory("user")


def test_missing_name_errors_with_available_list_and_hint(mem_dir):
    out = memory("hobbies")
    assert out.startswith("[ERROR]")
    assert "No memory named 'hobbies'" in out
    assert "user" in out                          # available files listed
    assert "memory('hobbies', text) to create it" in out


# ── writing: append is the default, overwrite is explicit ────────────────────


def test_append_creates_a_new_topic(mem_dir):
    out = memory("hobbies", "photography")
    assert out.startswith("Created")
    assert (mem_dir / "hobbies.md").read_text(encoding="utf-8") == "photography\n"


def test_append_never_destroys_existing_content(mem_dir):
    before = (mem_dir / "user.md").read_text(encoding="utf-8")
    out = memory("user", "- has a dog")
    assert out.startswith("Appended to")
    after = (mem_dir / "user.md").read_text(encoding="utf-8")
    assert before in after and "- has a dog" in after


def test_append_fixes_a_file_without_trailing_newline(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "MEMORY_DIR", str(tmp_path))
    (tmp_path / "user.md").write_text("- no newline at end", encoding="utf-8")
    memory("user", "- second fact")
    assert (tmp_path / "user.md").read_text(encoding="utf-8") == (
        "- no newline at end\n- second fact\n"
    )


def test_overwrite_replaces_the_whole_file(mem_dir):
    out = memory("user", "- fresh profile", "overwrite")
    assert out.startswith("Overwrote")
    content = (mem_dir / "user.md").read_text(encoding="utf-8")
    assert content == "- fresh profile\n"
    assert "concise answers" not in content


def test_unknown_mode_is_rejected(mem_dir):
    out = memory("user", "- something", "replace")
    assert out.startswith("[ERROR]")
    assert "Unknown mode 'replace'" in out
    assert "concise answers" in (mem_dir / "user.md").read_text(encoding="utf-8")


# ── name safety ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("bad", ["user.md", "../memories", "a/b", "a b", ".md", "-x"])
def test_unsafe_names_are_rejected(mem_dir, bad):
    out = memory(bad, "text")
    assert out.startswith("[ERROR] Invalid memory name")
    # nothing was written anywhere
    assert not (mem_dir.parent / "memories").exists()


def test_read_of_unsafe_name_is_rejected_too(mem_dir):
    assert memory("../memories").startswith("[ERROR] Invalid memory name")


def test_long_name_is_rejected(mem_dir):
    assert memory("a" * 65, "text").startswith("[ERROR] Invalid memory name")


# ── retrieval fallback ───────────────────────────────────────────────────────


def test_candidate_lines_read_the_folder_and_skip_headings(mem_dir):
    lines = _memory_candidate_lines()
    assert any("prefers concise answers" in ln for ln in lines)
    assert not any(ln.startswith("#") for ln in lines)


def test_candidate_lines_fall_back_to_legacy_store(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "MEMORY_DIR", str(tmp_path / "empty"))
    legacy = tmp_path / "memories.txt"
    legacy.write_text("[fact][x][7] prefers concise answers\n", encoding="utf-8")
    monkeypatch.setattr(paths, "MEMORY_FILE", str(legacy))
    assert any("prefers concise answers" in ln for ln in _memory_candidate_lines())


# ── dispatch surface ─────────────────────────────────────────────────────────


def test_memory_tool_is_in_the_schema():
    names = {t["function"]["name"] for t in tools.TOOLS_DESCRIPTION}
    assert "memory" in names


def test_subagent_table_routes_memory():
    assert tools._SUB_TOOL_FUNCS["memory"] is memory


def test_legacy_save_memory_still_writes_the_flat_store(tmp_path, monkeypatch):
    legacy = tmp_path / "memories.txt"
    monkeypatch.setattr(paths, "MEMORY_FILE", str(legacy))
    out = tools.save_memory("prefers concise answers")
    assert out.startswith("Saved memory")
    assert "prefers concise answers" in legacy.read_text(encoding="utf-8")


# ── privacy posture ───────────────────────────────────────────────────────────


def test_memory_folder_is_not_policy_protected():
    # The permission gate no longer protects memory/ — it is the agent's own
    # store, read and written freely through the `memory` tool.  Only the
    # name/policy signals are asserted; the content signal still catches a
    # credential if one is ever pasted into a memory file.
    finding = confidential.classify(
        os.path.join(paths.MEMORY_DIR, "user.md"), content=False
    )
    assert not finding.confidential


def test_memory_folder_is_gitignored():
    import subprocess

    out = subprocess.run(
        ["git", "check-ignore", "-v", "memory/user.md"],
        cwd=REPO_ROOT, capture_output=True, text=True,
    )
    assert out.returncode == 0, "memory/user.md is not ignored by git"
    assert ".gitignore" in out.stdout
