"""User-defined delegate profiles — behavior tests.

Verifies core/delegate_profiles.py end to end:

* a Markdown file with a header fence parses into a profile (name,
  description, intelligence, tools, iterations, prompt body);
* name falls back to the filename stem; missing keys stay None;
* tools accept comma-separated and JSON list forms;
* malformed intelligence/iterations values degrade instead of failing;
* the cache invalidates on file changes;
* ``apply_profile`` merges a profile into explicit arguments (explicit
  wins) and an unknown name returns an error listing what exists;
* ``delegate_subtask(profile=...)`` with an unknown profile surfaces the
  same error instead of running.

The tests point PROFILES_DIR at a temp directory, so the device's real
config/delegate_profiles is never touched.
"""
import json
import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
CORE = os.path.join(REPO_ROOT, "core")
if CORE not in sys.path:
    sys.path.insert(0, CORE)

import pytest

import core.delegate_profiles as dp


PROFILE_MD = """---
name: reviewer
description: Read-only code review that loads the verification skill.
intelligence: medium
tools: read_file, search_in_files, browse_web, skill
iterations: 8
---
You are a meticulous, skeptical code reviewer.
Report defects with evidence, never opinions.
"""


@pytest.fixture(autouse=True)
def profiles_dir(tmp_path, monkeypatch):
    directory = tmp_path / "delegate_profiles"
    directory.mkdir()
    monkeypatch.setattr(dp, "PROFILES_DIR", str(directory))
    # Reset the cache so every test starts from the temp directory.
    monkeypatch.setattr(dp, "_cache", {"stamp": None, "profiles": {}})
    return directory


def _write(directory, filename, text):
    (directory / filename).write_text(text, encoding="utf-8")


def test_full_profile_parses(profiles_dir):
    _write(profiles_dir, "reviewer.md", PROFILE_MD)
    profiles = dp.load_profiles()
    assert "reviewer" in profiles
    p = profiles["reviewer"]
    assert p["description"].startswith("Read-only code review")
    assert p["intelligence"] == "medium"
    assert p["tools"] == ["read_file", "search_in_files", "browse_web", "skill"]
    assert p["iterations"] == 8
    assert p["prompt"].startswith("You are a meticulous")
    assert "Report defects" in p["prompt"]


def test_name_defaults_to_filename(profiles_dir):
    _write(profiles_dir, "summarizer.md", "Summarize everything briefly.")
    p = dp.get_profile("summarizer")
    assert p is not None
    assert p["name"] == "summarizer"
    assert p["prompt"] == "Summarize everything briefly."
    assert p["intelligence"] is None and p["tools"] is None


def test_tools_json_array_form(profiles_dir):
    _write(profiles_dir, "a.md",
           "---\nname: a\ntools: [\"shell\", \"read_file\"]\n---\nprompt")
    assert dp.get_profile("a")["tools"] == ["shell", "read_file"]


def test_invalid_values_degrade(profiles_dir):
    _write(profiles_dir, "b.md",
           "---\nname: b\nintelligence: turbo\niterations: many\n---\np")
    p = dp.get_profile("b")
    assert p["intelligence"] is None
    assert p["iterations"] is None


def test_cache_invalidates_on_change(profiles_dir):
    _write(profiles_dir, "reviewer.md", PROFILE_MD)
    assert "reviewer" in dp.load_profiles()
    _write(profiles_dir, "reviewer.md", PROFILE_MD + "More prompt.\n")
    # Ensure a different mtime than the first write.
    os.utime(profiles_dir / "reviewer.md", (1, 2))
    assert dp.load_profiles()["reviewer"]["prompt"].endswith("More prompt.")


def test_apply_profile_fills_defaults(profiles_dir):
    _write(profiles_dir, "reviewer.md", PROFILE_MD)
    # Call with the signature defaults — the profile must fill them.
    merged, error = dp.apply_profile("reviewer", "medium", None, 5, None)
    assert error is None
    assert merged["intelligence"] == "medium"
    assert merged["available_tools"] == ["read_file", "search_in_files",
                                         "browse_web", "skill"]
    assert merged["tool_call_iterations"] == 8
    assert merged["system_prompt"].startswith("You are a meticulous")


def test_explicit_arguments_win(profiles_dir):
    _write(profiles_dir, "reviewer.md", PROFILE_MD)
    merged, error = dp.apply_profile(
        "reviewer", "high", ["shell"], 2, "custom persona")
    assert error is None
    assert merged["intelligence"] == "high"
    assert merged["available_tools"] == ["shell"]
    assert merged["tool_call_iterations"] == 2
    assert merged["system_prompt"] == "custom persona"


def test_unknown_profile_lists_available(profiles_dir):
    _write(profiles_dir, "reviewer.md", PROFILE_MD)
    merged, error = dp.apply_profile("nonexistent", "medium", None, 5, None)
    assert merged is None
    assert "Unknown delegate profile 'nonexistent'" in error
    assert "reviewer" in error


def test_delegate_subtask_unknown_profile_errors(profiles_dir):
    from core.tools import delegate_subtask
    result = delegate_subtask(task="do something", profile="nonexistent")
    assert result.startswith("[ERROR] Unknown delegate profile")
    assert "No delegate profiles defined" in result or "Available" in result
