"""Lifecycle hooks — behavior tests for core/hooks.py and its wiring.

Covers: no-config no-op, allow (exit 0), veto (exit 2, stdout reason),
non-blocking failure exits, fail-open on timeout, malformed config,
string and dict entries, the stdin payload contract, and the real
``_dispatch_tool`` integration (a hook veto actually stops the call; a
post hook actually sees the result).

Hook scripts are real subprocesses (``sys.executable script.py``) so the
exit-code and stdin behavior is tested end to end.  The config is
pointed at a temp file, so the device's real ``config/hooks.json`` is
never touched.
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

import paths
import pytest

from core import hooks


@pytest.fixture()
def isolated_config(tmp_path, monkeypatch):
    """Point hooks at a temp config and reset the module cache."""
    cfg = tmp_path / "hooks.json"
    monkeypatch.setattr(hooks, "HOOKS_FILE", str(cfg))
    monkeypatch.setattr(hooks, "_cache", {"stamp": None, "hooks": {}})
    return cfg


def _write_config(cfg, data):
    cfg.write_text(json.dumps(data), encoding="utf-8")
    hooks.load_hooks(force=True)


def _hook_script(tmp_path, body):
    """Write a hook script; return a command line that runs it."""
    script = tmp_path / f"hook_{abs(hash(body)) % 10**8}.py"
    script.write_text(body, encoding="utf-8")
    return f'"{sys.executable}" "{script}"'


# ── no config / malformed config ──────────────────────────────────────────────

def test_no_config_allows_everything(isolated_config):
    assert not isolated_config.exists()
    assert hooks.pre_tool_use("read_file", {}) is None
    hooks.post_tool_use("read_file", {}, "result")  # must not raise


def test_malformed_config_allows_everything(isolated_config):
    isolated_config.write_text("{not json", encoding="utf-8")
    hooks.load_hooks(force=True)
    assert hooks.pre_tool_use("shell", {"bash": "ls"}) is None


def test_unknown_events_and_junk_entries_are_dropped(isolated_config, tmp_path):
    _write_config(isolated_config, {
        "not_an_event": [_hook_script(tmp_path, "raise SystemExit(2)")],
        "pre_tool_use": [42, {"command": ""}, {"timeout": 5}, ""],
    })
    assert hooks.load_hooks().get("pre_tool_use") is None


# ── pre_tool_use exit-code contract ───────────────────────────────────────────

def test_exit_zero_allows(isolated_config, tmp_path):
    _write_config(isolated_config, {
        "pre_tool_use": [_hook_script(tmp_path, "raise SystemExit(0)")]})
    assert hooks.pre_tool_use("shell", {}) is None


def test_exit_two_blocks_with_stdout_reason(isolated_config, tmp_path):
    cmd = _hook_script(tmp_path, (
        "import sys; sys.stdin.read();"
        "print('no shell for you'); raise SystemExit(2)"))
    _write_config(isolated_config, {"pre_tool_use": [cmd]})
    deny = hooks.pre_tool_use("shell", {"bash": "ls"})
    assert deny == "no shell for you"


def test_exit_two_without_stdout_names_the_command(isolated_config, tmp_path):
    cmd = _hook_script(tmp_path, "raise SystemExit(2)")
    _write_config(isolated_config, {"pre_tool_use": [cmd]})
    deny = hooks.pre_tool_use("shell", {})
    assert "blocked by hook" in deny and sys.executable in deny


def test_other_nonzero_exit_allows(isolated_config, tmp_path):
    _write_config(isolated_config, {
        "pre_tool_use": [_hook_script(tmp_path, "raise SystemExit(1)")]})
    assert hooks.pre_tool_use("shell", {}) is None


def test_timed_out_hook_fails_open(isolated_config, tmp_path):
    sleeper = _hook_script(tmp_path, "import time; time.sleep(30)")
    _write_config(isolated_config, {
        "pre_tool_use": [{"command": sleeper, "timeout": 1}]})
    assert hooks.pre_tool_use("shell", {}) is None


def test_first_blocking_hook_wins(isolated_config, tmp_path):
    body_a = "import sys; sys.stdin.read(); print('first'); raise SystemExit(2)"
    body_b = "import sys; sys.stdin.read(); print('second'); raise SystemExit(2)"
    _write_config(isolated_config, {"pre_tool_use": [
        _hook_script(tmp_path, body_a), _hook_script(tmp_path, body_b)]})
    assert hooks.pre_tool_use("shell", {}) == "first"


# ── payload contract ──────────────────────────────────────────────────────────

def test_pre_hook_receives_event_tool_args_on_stdin(isolated_config, tmp_path):
    seen = tmp_path / "seen.json"
    body = (
        "import sys, json\n"
        f"open({str(seen)!r}, 'w').write(sys.stdin.read())\n"
        "raise SystemExit(0)\n"
    )
    _write_config(isolated_config, {"pre_tool_use": [_hook_script(tmp_path, body)]})
    hooks.pre_tool_use("write_file", {"path": "a.txt", "mode": "append"})
    payload = json.loads(seen.read_text(encoding="utf-8"))
    assert payload["event"] == "pre_tool_use"
    assert payload["tool"] == "write_file"
    assert payload["args"] == {"path": "a.txt", "mode": "append"}


def test_post_hook_receives_result(isolated_config, tmp_path):
    seen = tmp_path / "seen.json"
    body = (
        "import sys, json\n"
        f"open({str(seen)!r}, 'w').write(sys.stdin.read())\n"
        "raise SystemExit(0)\n"
    )
    _write_config(isolated_config, {"post_tool_use": [_hook_script(tmp_path, body)]})
    hooks.post_tool_use("read_file", {"path": "a.txt"}, "file body here")
    payload = json.loads(seen.read_text(encoding="utf-8"))
    assert payload["event"] == "post_tool_use"
    assert payload["tool"] == "read_file"
    assert payload["result"] == "file body here"


def test_post_hook_nonzero_exit_never_raises(isolated_config, tmp_path):
    _write_config(isolated_config, {
        "post_tool_use": [_hook_script(tmp_path, "raise SystemExit(3)")]})
    hooks.post_tool_use("shell", {}, "anything")  # must not raise


def test_string_entry_gets_default_timeout(isolated_config, tmp_path):
    _write_config(isolated_config, {
        "pre_tool_use": [_hook_script(tmp_path, "raise SystemExit(0)")]})
    entry = hooks.load_hooks()["pre_tool_use"][0]
    assert entry["timeout"] == hooks.DEFAULT_TIMEOUT


# ── dispatch integration ──────────────────────────────────────────────────────

def _tool_call(name, **args):
    return {"function": {"name": name,
                         "arguments": json.dumps(args or {})}}


def test_dispatch_vetoed_by_pre_hook(monkeypatch, capsys):
    import core.llm_client as llm
    monkeypatch.setattr(llm._hooks, "pre_tool_use",
                        lambda name, args: "no writes today")
    result = llm._dispatch_tool(_tool_call("read_file", path="x"))
    assert result.startswith("[PERMISSION DENIED]")
    assert "no writes today" in result
    out = capsys.readouterr().out
    assert "blocked by pre_tool_use hook" in out


def test_dispatch_post_hook_sees_result(monkeypatch, tmp_path, capsys):
    import core.llm_client as llm
    target = tmp_path / "seen.txt"
    target.write_text("hello export", encoding="utf-8")
    seen = {}
    monkeypatch.setattr(llm._hooks, "pre_tool_use", lambda name, args: None)
    monkeypatch.setattr(llm._hooks, "post_tool_use",
                        lambda name, args, result: seen.setdefault(
                            "call", (name, result)))
    result = llm._dispatch_tool(_tool_call("read_file", path=str(target)))
    # read_file returns the body with line numbers; the hook sees the same text.
    assert result == "1| hello export"
    name, seen_result = seen["call"]
    assert name == "read_file"
    assert seen_result == "1| hello export"


def test_config_edit_is_picked_up_without_restart(isolated_config, tmp_path):
    assert hooks.pre_tool_use("shell", {}) is None
    _write_config(isolated_config, {
        "pre_tool_use": [_hook_script(tmp_path, "print('stop'); raise SystemExit(2)")]})
    assert hooks.pre_tool_use("shell", {}) == "stop"
    _write_config(isolated_config, {})
    assert hooks.pre_tool_use("shell", {}) is None
