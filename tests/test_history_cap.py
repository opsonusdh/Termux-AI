"""The CLI-history cap: config helpers, file trimming, /histcap wiring.

``data/cli_history`` is capped at ``cli_history_max_entries`` (default
1000, 0 = unlimited).  The cap is applied when an interactive session
starts, and /histcap changes it in config.json for both interfaces and
trims the file immediately.
"""
import json
import os
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
if os.path.join(REPO_ROOT, "core") not in sys.path:
    sys.path.insert(0, os.path.join(REPO_ROOT, "core"))

from core import app_config  # noqa: E402
from core import input_handler  # noqa: E402


# ── config helpers ────────────────────────────────────────────────────────────

def test_history_limit_defaults_to_1000():
    config = dict(app_config.DEFAULT_CONFIG)
    assert app_config.history_limit_entries(config) == 1000


def test_history_limit_reads_and_cleans_the_config():
    assert app_config.history_limit_entries({"cli_history_max_entries": 50}) == 50
    # Garbage falls back to the default; the ceiling and the floor hold.
    assert app_config.history_limit_entries(
        {"cli_history_max_entries": "wat"}) == 1000
    assert app_config.history_limit_entries({"cli_history_max_entries": -5}) == 0
    assert app_config.history_limit_entries({"cli_history_max_entries": True}) == 1000
    assert app_config.history_limit_entries({"cli_history_max_entries": False}) == 1000
    assert app_config.history_limit_entries({"cli_history_max_entries": 50.5}) == 1000
    assert app_config.history_limit_entries(
        {"cli_history_max_entries": 10 ** 9}) == app_config._MAX_HISTORY_ENTRIES


def test_parse_history_limit():
    assert app_config.parse_history_limit("100") == 100
    assert app_config.parse_history_limit(" 0 ") == 0
    with pytest.raises(ValueError):
        app_config.parse_history_limit("abc")
    with pytest.raises(ValueError):
        app_config.parse_history_limit("-5")
    with pytest.raises(ValueError):
        app_config.parse_history_limit("10MB")
    with pytest.raises(ValueError):
        app_config.parse_history_limit(str(app_config._MAX_HISTORY_ENTRIES + 1))


def test_format_and_configure_history_limit(monkeypatch, tmp_path):
    monkeypatch.setattr(app_config.paths, "CONFIG_FILE", str(tmp_path / "c.json"))
    stored, message = app_config.configure_history_limit("status")
    assert "1000 entries" in message

    stored, message = app_config.configure_history_limit("250")
    assert "250 entries" in message
    assert stored["cli_history_max_entries"] == 250

    _stored, message = app_config.configure_history_limit("0")
    assert "unlimited" in message

    with pytest.raises(ValueError):
        app_config.configure_history_limit("soon")


# ── the file trimmer ──────────────────────────────────────────────────────────

def _pt_history(entries):
    """A history file in prompt_toolkit FileHistory format."""
    lines = []
    for entry in entries:
        lines.append("")
        lines.append("# 2026-12-13 10:00:00")
        for line in entry.split("\n"):
            lines.append("+" + line)
    return "\n".join(lines) + "\n"


def _readline_history(entries):
    """A history file in readline format (backslash continuations)."""
    return "".join(entry.replace("\n", "\\\n") + "\n" for entry in entries)


def _entries_from_file(path):
    with open(path, "r", encoding="utf-8") as handle:
        text = handle.read()
    if any(line.startswith("#") for line in text.splitlines()):
        entries = []
        for block in text.split("\n#"):
            if not block.strip():
                continue
            entry_lines = [line[1:] for line in block.splitlines()
                           if line.startswith("+")]
            if entry_lines:
                entries.append("\n".join(entry_lines))
        return entries
    entries, current = [], []
    for line in text.splitlines():
        if not line:
            continue
        if line.endswith("\\"):
            current.append(line[:-1])
        else:
            entries.append("\n".join(current + [line]))
            current = []
    return entries


def test_trim_keeps_the_newest_filehistory_entries(tmp_path):
    path = tmp_path / "cli_history"
    path.write_text(_pt_history([f"command {n}" for n in range(1, 6)]),
                    encoding="utf-8")
    original = path.read_text(encoding="utf-8")

    kept, removed = input_handler.trim_history_file(str(path), limit=2)

    assert (kept, removed) == (2, 3)
    assert _entries_from_file(path) == ["command 4", "command 5"]
    # The surviving blocks are untouched: byte for byte the file's tail.
    assert original.endswith(path.read_text(encoding="utf-8"))
    assert not os.path.exists(f"{path}.tmp")


def test_trim_handles_multiline_and_readline_entries(tmp_path):
    path = tmp_path / "cli_history"
    path.write_text(_readline_history(
        ["one", "multi\nline", "three"]), encoding="utf-8")
    kept, removed = input_handler.trim_history_file(str(path), limit=2)
    assert (kept, removed) == (2, 1)
    assert _entries_from_file(path) == ["multi\nline", "three"]

    path_pt = tmp_path / "cli_history_pt"
    path_pt.write_text(_pt_history(["one", "multi\nline", "three"]),
                       encoding="utf-8")
    kept, removed = input_handler.trim_history_file(str(path_pt), limit=2)
    assert (kept, removed) == (2, 1)
    assert _entries_from_file(path_pt) == ["multi\nline", "three"]


def test_trim_no_ops(tmp_path):
    # Missing file.
    assert input_handler.trim_history_file(str(tmp_path / "absent")) == (0, 0)
    # Unlimited cap.
    path = tmp_path / "cli_history"
    path.write_text(_pt_history(["a", "b"]), encoding="utf-8")
    assert input_handler.trim_history_file(str(path), limit=0) == (0, 0)
    assert _entries_from_file(path) == ["a", "b"]
    # Already under the cap.
    assert input_handler.trim_history_file(str(path), limit=10) == (2, 0)


def test_the_cap_is_wired_into_both_input_paths():
    source = open(input_handler.__file__, encoding="utf-8").read()
    assert source.count("trim_history_file()") >= 2
    assert "trim_history_file(limit=limit)" in source
    assert "set_history_length" in source


# ── /histcap execution ────────────────────────────────────────────────────────

@pytest.fixture
def cap_environment(monkeypatch, tmp_path):
    """Isolated config and history file for the shared command."""
    config = {"cli_history_max_entries": 1000}
    monkeypatch.setattr(app_config, "load_config", lambda: dict(config))
    monkeypatch.setattr(
        app_config, "save_config",
        lambda **updates: config.update(updates) or dict(config))
    history = tmp_path / "cli_history"
    history.write_text(
        _pt_history([f"command {n}" for n in range(200)]), encoding="utf-8")
    monkeypatch.setattr(input_handler, "HISTORY_FILE", str(history))
    return {"config": config, "history": history}


def test_histcap_saves_and_trims_immediately(cap_environment):
    from web import commands as web_commands

    result = web_commands.execute_command(None, None, "/histcap 50")
    assert "50 entries" in result["message"]
    assert "150" in result["message"]  # the trim is reported
    assert cap_environment["config"]["cli_history_max_entries"] == 50
    assert len(_entries_from_file(str(cap_environment["history"]))) == 50


def test_histcap_status_and_alias_use_the_same_setting(cap_environment):
    from web import commands as web_commands

    web_commands.execute_command(None, None, "/histcap 30")
    result = web_commands.execute_command(None, None, "/hcap status")
    assert "30 entries" in result["message"]


def test_histcap_rejects_garbage(cap_environment):
    from web import commands as web_commands

    with pytest.raises(ValueError):
        web_commands.execute_command(None, None, "/histcap lots")


def test_histcap_is_in_the_shared_catalogue():
    from core.slash_commands import SLASH_COMMANDS
    entry = next(item for item in SLASH_COMMANDS if item["name"] == "histcap")
    assert "hcap" in entry["aliases"]
    assert "[number|status]" in entry["usage"]


def test_readline_comment_commands_do_not_break_entry_counting(tmp_path):
    path = tmp_path / "cli_history"
    path.write_text("ls\n# this is a comment command\necho a\necho b\n",
                    encoding="utf-8")
    kept, removed = input_handler.trim_history_file(str(path), limit=2)
    assert (kept, removed) == (2, 2)
    assert path.read_text(encoding="utf-8").splitlines() == ["echo a", "echo b"]


def test_prompt_submission_retrims_long_running_history(monkeypatch, tmp_path):
    history = tmp_path / "cli_history"
    history.write_text(_pt_history(["old one", "old two"]), encoding="utf-8")
    monkeypatch.setattr(input_handler, "HISTORY_FILE", str(history))
    monkeypatch.setattr(input_handler, "_history_limit", lambda: 2)
    monkeypatch.setattr(input_handler, "_HAS_PROMPT_TOOLKIT", True)
    monkeypatch.setattr(input_handler, "_HAS_READLINE", False)

    class FakeSession:
        def prompt(self, *_args, **_kwargs):
            # FileHistory appends the accepted entry before prompt() returns.
            with open(history, "a", encoding="utf-8") as handle:
                handle.write(_pt_history(["newest"]))
            return "newest"

    monkeypatch.setattr(input_handler, "_pt_session", FakeSession())
    monkeypatch.setattr(input_handler, "ANSI", lambda value: value, raising=False)
    assert input_handler.get_interactive_input() == "newest"
    assert _entries_from_file(str(history)) == ["old two", "newest"]


def test_shared_command_updates_readline_length(cap_environment, monkeypatch):
    calls = []

    class FakeReadline:
        @staticmethod
        def set_history_length(value):
            calls.append(value)

    monkeypatch.setattr(input_handler, "_HAS_READLINE", True)
    monkeypatch.setattr(input_handler, "readline", FakeReadline, raising=False)
    input_handler.apply_history_limit_command("5")
    input_handler.apply_history_limit_command("0")
    assert calls == [5, -1]


def test_terminal_histcap_handler_uses_the_shared_command(monkeypatch, capsys):
    from core import interface
    seen = []
    monkeypatch.setattr(
        input_handler, "apply_history_limit_command",
        lambda argument: seen.append(argument) or ({}, "History limited."),
    )
    assert interface._handle_history_limit_command("/hcap 25") is True
    assert seen == ["25"]
    assert "History limited" in capsys.readouterr().out
    assert interface._handle_history_limit_command("/histcapx 25") is False
