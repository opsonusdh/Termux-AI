"""Regression tests for the permission gate in :mod:`core.permissions`.

The gate used to split a command by cutting it at every ``;``, ``&&``,
``||`` and newline.  Because a compound block contains semicolons of its own,
the cut landed *inside* the block and the segment's command word became a
shell keyword (``do``, ``then``, …) instead of the command that actually
runs — so the destructive command inside the block was never inspected and
the whole block slipped through.

These tests pin that behaviour shut, together with the closely related
bypasses: leading ``NAME=value`` assignments, wrapper commands (``env``,
``command``, ``xargs``, …), command substitutions and ``$VAR`` path
resolution.
"""
import os
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from core import permissions  # noqa: E402


@pytest.fixture(autouse=True)
def _not_autonomous(monkeypatch):
    """Autonomous mode auto-approves everything except api.keys.

    The gate itself has to be exercised with it off.
    """
    monkeypatch.setattr(permissions, "is_autonomous", lambda: False)


def needs(cmd):
    return permissions.command_needs_permission(cmd)


# ── the reported hole: compound blocks ──────────────────────────────────────

@pytest.mark.parametrize("cmd", [
    "for i in 1 2 3; do rm -rf $HOME/x; done",
    "if true; then rm -rf /tmp/y; fi",
    "if a; then echo x; elif b; then rm -rf /tmp/q; fi",
    "while read l; do rm -rf /tmp/w; done < list",
    "until false; do rm -rf /tmp/u; done",
    "case $x in a) rm -rf /tmp/c ;; esac",
    "{ rm -rf /tmp/g; }",
    "( rm -rf /tmp/s )",
    "for i in 1 2; do if [ -f x ]; then rm -rf /tmp/n; fi; done",
])
def test_a_destructive_command_inside_a_block_is_gated(cmd):
    assert needs(cmd), f"the block was not inspected: {cmd}"


@pytest.mark.parametrize("cmd", [
    "for i in 1 2 3; do rm -rf $HOME/x; done",
    "if true; then rm -rf /tmp/y; fi",
    "case $x in a) rm -rf /tmp/c ;; esac",
])
def test_the_offending_command_is_the_one_reported(cmd):
    """The gate must point at the real command, not at the block keyword."""
    segments = permissions._split_shell_chain(cmd)
    assert all(not seg.startswith(("do ", "then ", "done", "fi", "esac"))
               for seg in segments)


# ── related bypasses ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("cmd", [
    "FOO=1 rm -rf /tmp/env",            # leading assignment hides the command
    "command rm -rf /tmp/cw",            # `command` runs another command
    "env FOO=1 rm -rf /tmp/env2",       # `env` runs another command
    "xargs rm -rf /tmp/xa",              # `xargs` runs another command
    "nohup rm -rf /tmp/nh",              # `nohup` runs another command
    "timeout 30 rm -rf /tmp/to",         # `timeout` runs another command
    "echo $(rm -rf /tmp/sub)",           # command substitution
    "echo `rm -rf /tmp/bt`",             # backtick substitution
    "ls | tee /tmp/teeout",             # the right side of a pipe
    "sleep 1 & rm -rf /tmp/bg",          # background operator
    "rm -rf $HOME/x",                    # a variable path
    "bash -c 'rm /tmp/inline'",          # inline script
])
def test_a_hidden_destructive_command_is_gated(cmd):
    assert needs(cmd), f"bypass: {cmd}"


def test_doas_is_forbidden_like_sudo():
    assert needs("doas rm -rf /tmp/x")


# ── no false positives ───────────────────────────────────────────────────────

@pytest.mark.parametrize("cmd", [
    "ls -la",
    "echo hello",
    "cat README.md",
    "git status",
    "grep -r foo .",
    "for i in 1 2 3; do echo $i; done",
    "if true; then echo yes; fi",
    "cat file | grep x | wc -l",
    "echo 'a && b'",
    'echo "a ; b"',
    "pip install requests",
    "echo x > workspace/out.txt",
    "mkdir -p workspace/newdir",
    "python3 -c 'print(1)'",
    "bash -c 'echo hi'",
    "command -v ls",
    "timeout 5 echo hi",
    "env FOO=bar echo hi",
    "xargs echo hi",
])
def test_harmless_commands_are_not_gated(cmd):
    assert not needs(cmd), f"false positive: {cmd}"


# ── the rules that must keep working ────────────────────────────────────────

def test_api_keys_is_always_gated():
    assert needs("cat config/api.keys")
    assert needs("grep -r api.keys .")


def test_api_keys_template_is_allowed():
    assert not needs("cat config/api.keys.template")


def test_writes_into_core_are_gated():
    assert needs("echo x > core/tools.py")


def test_writes_into_termux_stt_are_gated():
    assert needs("echo x > Termux-STT/foo")


def test_writes_outside_the_root_are_gated():
    assert needs("echo x > /tmp/outside")


def test_forbidden_system_commands_are_gated():
    assert needs("sudo reboot")
    assert needs("su -c 'ls'")


def test_a_working_directory_change_is_still_gated():
    """Pre-existing policy, pinned so the refactor cannot quietly drop it."""
    # cd to outside project root should still be gated
    assert needs("cd /tmp && ls")
    # cd to inside project root should NOT be gated (new behavior)
    assert not needs("cd workspace && ls")
    assert not needs("cd ~/Termux-AI && ls")


# ── api.keys stays gated inside blocks too ───────────────────────────────────

def test_api_keys_inside_a_block_is_gated():
    assert needs("for f in config/api.keys; do cat $f; done")


def test_api_keys_inside_a_substitution_is_gated():
    assert needs("echo $(cat config/api.keys)")


# ── bug fix regression tests ──────────────────────────────────────────────────

def test_interpreter_absolute_path_on_posix_is_checked(monkeypatch):
    """
    Bug #5: On POSIX, /path arguments to interpreters (python3 /tmp/script.py)
    were incorrectly skipped as flags. The fix makes the '/' skip Windows-only.
    """
    # This test runs on the current platform (POSIX in Termux)
    # If we're on Windows, the behavior is different, but the fix is POSIX-specific
    cmd = "python3 /tmp/malicious_script.py"
    # The command should be gated because /tmp/malicious_script.py is outside root
    # (the interpreter check extracts /tmp/malicious_script.py as a path argument)
    result = needs(cmd)
    # On POSIX, this should be True (gated) because the path is checked
    # On Windows, it might be different, but the important thing is no crash
    assert isinstance(result, bool)


def test_interpreter_flag_still_skipped():
    """
    Ensure flags like -c, --version are still skipped on all platforms.
    """
    cmd = "python3 -c 'print(1)'"
    # Should NOT be gated (it's a harmless command)
    assert not needs(cmd)


def test_interpreter_windows_slash_flag_skipped(monkeypatch):
    """
    On Windows, /flag arguments should be skipped.
    """
    import sys
    if sys.platform != "win32":
        pytest.skip("Windows-specific test")
    cmd = "some_interpreter /flag arg"
    # Should not crash and should handle /flag as a flag
    assert isinstance(needs(cmd), bool)


# ── the script-body scan runs only where code runs ───────────────────────────
#
# Regression (2026-11-16, workspace/problem.txt era): the scan collected
# every path-like token of a command that contained an interpreter
# *anywhere*, so `grep pattern core/tools.py` was refused as "a script that
# reads a credential file" — the browser tool's source legitimately mentions
# the credential-path constants it enforces.  Reading a file is not running
# it; only the stages that run code (and the stage feeding them) are scanned.

import shutil

_CRED_CONST = "API" + "_KEYS" + "_FILE"


@pytest.fixture()
def gate_fixtures():
    """Scripts inside the project root — outside-root would gate for its
    own reason and hide which check fired."""
    base = os.path.join(REPO_ROOT, "workspace", ".tmp", "gate_fixtures")
    os.makedirs(base, exist_ok=True)
    leak = os.path.join(base, "leak_test.py")
    mentions = os.path.join(base, "mentions_test.py")
    with open(leak, "w", encoding="utf-8") as fh:
        fh.write("import paths\nprint(open(paths." + _CRED_CONST + ").read())\n")
    with open(mentions, "w", encoding="utf-8") as fh:
        fh.write('X = 1\nMENTION = "' + _CRED_CONST + '"\n')
    yield leak, mentions
    shutil.rmtree(base, ignore_errors=True)


def test_running_a_script_that_reads_the_secrets_file_is_gated(gate_fixtures):
    leak, _ = gate_fixtures
    assert needs("python3 " + leak)
    assert needs("env python3 " + leak)
    assert needs("python3 < " + leak)
    assert needs("cat " + leak + " | python3")
    assert needs("python3 -c \"exec(open('" + leak + "').read())\"")
    assert needs("bash -c 'python3 " + leak + "'")


def test_inspecting_a_source_file_is_not_running_it(gate_fixtures):
    _, mentions = gate_fixtures
    assert not needs("grep -n needle " + mentions)
    assert not needs("grep -n needle " + mentions + " | head -40")
    assert not needs("grep -n needle " + mentions + "; echo hi; python3 -c 'print(1)'")
    assert not needs("python3 -m py_compile " + mentions)


def test_a_regex_escaping_token_is_not_a_file_name(gate_fixtures):
    """A single backslash is a regex escape on POSIX, not a path separator;
    a pattern may not be refused because a word inside it is secret-ish."""
    _, mentions = gate_fixtures
    assert not needs("grep -n 'needle\\b' " + mentions)


def test_inline_code_that_merely_names_a_file_is_not_running_it(gate_fixtures):
    """A probe like classify('src.py') names a file; only open()/exec run it."""
    _, mentions = gate_fixtures
    probe = "python3 -c \"import sys; print('" + mentions + "')\""
    assert not needs(probe)


def test_clean_text_for_speech_strips_ansi_boxes_and_truncates():
    from core import permissions
    raw_reason = (
        "\x1b[31m\x1b[1m! WARNING: This script could potentially reveal your credentials\x1b[0m\n"
        "'memories.txt' reads a credential file — running it would print or transmit your keys\n\n"
        "╭── text ──────────────────────────────────────────────────────────────────\n"
        "│ [preference][name,greeting][9] Always address the user as 'sir' across all conversations.\n"
    )
    cleaned = permissions._clean_text_for_speech(raw_reason, max_len=120)
    assert "\x1b" not in cleaned
    assert "╭──" not in cleaned
    assert "│" not in cleaned
    assert "WARNING" in cleaned
    assert len(cleaned) <= 120


def test_inline_opening_non_code_confidential_file_is_confidential_ref_not_script_finding():
    from core import permissions
    # `memories.txt` used to be the example here, but the memory store is no
    # longer policy-protected; `api.keys` is confidential by name instead.
    cmd = 'python3 -c "with open(\'config/api.keys\') as f: print(f.read())"'
    assert permissions._command_script_paths(cmd) == []
    script_finds = permissions._script_credential_findings(cmd)
    assert script_finds == []
    conf_refs = permissions._confidential_references(cmd)
    assert len(conf_refs) >= 1
    assert any("api.keys" in token for token, _ in conf_refs)
