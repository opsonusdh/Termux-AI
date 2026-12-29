"""Headless one-shot mode (``python core -p ...``) — orchestration tests.

The tests stub ``ask_ai``/``ask_agent`` and the context-manager entry
points, because a real one-shot run would (a) hit the network and (b)
move the persisted conversation boundary of whatever session is active on
this device.  What is verified instead is the orchestration contract:

* a fresh chat turn resets the context boundary first, a ``--continue``
  turn never does;
* the chunk lifecycle (open → build → close → summarize) runs in order
  and the chunk history is handed to ``ask_ai``;
* an ``--agent`` turn calls ``ask_agent`` with no chunk lifecycle at all;
* ``TERMUX_AI_HEADLESS`` is set for the whole process (the permission
  gate denies gated actions instead of hanging on input());
* the reply is printed on stdout and the exit code says what happened;
* ``core.__main__._parse_argv`` maps the CLI flags correctly and keeps
  unknown arguments non-fatal.
"""
import io
import os
import sys
import contextlib

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
CORE = os.path.join(REPO_ROOT, "core")
if CORE not in sys.path:
    sys.path.insert(0, CORE)

import pytest

from core import headless
from core.__main__ import _parse_argv


class _StubCM:
    """Recording stub for the context-manager entry points."""

    def __init__(self):
        self.calls = []

    def reset_context(self):
        self.calls.append("reset")
        return {"dropped_chunks": 0, "active_from": 1, "persisted": True}

    def open_chunk(self, text):
        self.calls.append(("open", text))

    def build_history(self):
        self.calls.append("build")
        return [{"role": "user", "content": "earlier turn"}]

    def close_chunk(self, reply):
        self.calls.append(("close", reply))
        return 1

    def maybe_summarize_async(self):
        self.calls.append("summarize")


@pytest.fixture
def stub_cm(monkeypatch):
    stub = _StubCM()
    monkeypatch.setattr(headless, "_cm", stub)
    return stub


def _patch_model(monkeypatch, reply="MODEL REPLY", fail=None):
    calls = {}

    def fake_ask_ai(prompt, history=None, voice=False, on_delta=None,
                    should_cancel=None):
        calls["ask_ai"] = {"prompt": prompt, "history": history,
                           "voice": voice}
        if fail:
            raise fail
        return reply

    def fake_ask_agent(prompt, history=None, voice=False, on_delta=None,
                       should_cancel=None):
        calls["ask_agent"] = {"prompt": prompt, "history": history,
                              "voice": voice}
        if fail:
            raise fail
        return reply

    monkeypatch.setattr(headless, "ask_ai", fake_ask_ai)
    monkeypatch.setattr(headless, "ask_agent", fake_ask_agent)
    return calls


def test_fresh_turn_resets_context(stub_cm, monkeypatch, capsys):
    monkeypatch.delenv("TERMUX_AI_HEADLESS", raising=False)
    calls = {}

    real_patch = _patch_model(monkeypatch)

    def fake_ask_ai(prompt, history=None, voice=False, on_delta=None,
                    should_cancel=None):
        calls["ask_ai"] = {"prompt": prompt, "history": history,
                           "voice": voice}
        # The gate flag is set *during* the run — that is the whole point.
        calls["headless_during"] = os.environ.get("TERMUX_AI_HEADLESS")
        return "MODEL REPLY"

    monkeypatch.setattr(headless, "ask_ai", fake_ask_ai)
    assert real_patch is not None  # the recording stub stays installed

    code = headless.run_one_shot("hello")

    assert code == 0
    # Fresh run: the boundary moves BEFORE the chunk opens.
    assert stub_cm.calls[0] == "reset"
    assert ("open", "hello") in stub_cm.calls
    # Chunk history reached the model.
    assert calls["ask_ai"]["history"] == [{"role": "user",
                                           "content": "earlier turn"}]
    assert calls["headless_during"] == "1"
    # Close happens after the reply, then summarization is armed.
    assert stub_cm.calls.index(("close", "MODEL REPLY")) < \
        stub_cm.calls.index("summarize")
    out = capsys.readouterr().out
    assert "MODEL REPLY" in out
    # ... and the flag is gone once the run is over (no leak into the host).
    assert os.environ.get("TERMUX_AI_HEADLESS") is None


def test_continue_turn_never_resets(stub_cm, monkeypatch):
    _patch_model(monkeypatch)
    monkeypatch.delenv("TERMUX_AI_HEADLESS", raising=False)

    code = headless.run_one_shot("hello", continue_session=True)

    assert code == 0
    assert "reset" not in stub_cm.calls


def test_agent_turn_uses_ask_agent_without_chunks(stub_cm, monkeypatch):
    calls = _patch_model(monkeypatch)
    monkeypatch.delenv("TERMUX_AI_HEADLESS", raising=False)

    code = headless.run_one_shot("do the thing", agent=True)

    assert code == 0
    assert "ask_agent" in calls
    assert calls["ask_agent"]["history"] is None
    # The agent history is in-memory — no chunk lifecycle for agent turns.
    assert stub_cm.calls == []


def test_model_failure_is_exit_code_1(stub_cm, monkeypatch):
    _patch_model(monkeypatch, fail=RuntimeError("provider down"))
    code = headless.run_one_shot("hello")
    assert code == 1


def test_empty_prompt_is_exit_code_2(stub_cm, monkeypatch):
    _patch_model(monkeypatch)
    code = headless.run_one_shot("   ")
    assert code == 2


def test_interrupt_is_exit_code_130(stub_cm, monkeypatch):
    _patch_model(monkeypatch, fail=KeyboardInterrupt())
    code = headless.run_one_shot("hello")
    assert code == 130


def test_headless_env_flag_is_scoped_to_the_run(monkeypatch, stub_cm):
    """run_one_shot() must not leak TERMUX_AI_HEADLESS into the host.

    The permission gate fails closed whenever that flag is set, so a run
    that leaves it behind would silently deny every later gated action in
    the same process.  It must be set for the run and restored after.
    """
    monkeypatch.delenv("TERMUX_AI_HEADLESS", raising=False)
    _patch_model(monkeypatch)
    headless.run_one_shot("hello")
    assert "TERMUX_AI_HEADLESS" not in os.environ

    # A pre-existing value survives too, and even a failing run restores it.
    monkeypatch.setenv("TERMUX_AI_HEADLESS", "0")
    _patch_model(monkeypatch, fail=RuntimeError("provider down"))
    assert headless.run_one_shot("hello") == 1
    assert os.environ.get("TERMUX_AI_HEADLESS") == "0"


def test_parse_argv_flags():
    args = _parse_argv(["-p", "hello world", "--continue"])
    assert args == {"prompt": "hello world", "continue": True,
                    "agent": False, "unknown": []}
    args = _parse_argv(["--prompt", "x", "--agent"])
    assert args["prompt"] == "x" and args["agent"] is True
    args = _parse_argv(["--continue"])
    assert args["continue"] is True and args["prompt"] is None


def test_parse_argv_unknown_args_are_not_fatal():
    args = _parse_argv(["--whatever", "positional"])
    assert args["prompt"] is None
    assert args["unknown"] == ["--whatever", "positional"]


def test_parse_argv_dangling_prompt_flag():
    # `-p` with nothing after it must not crash and must not swallow the
    # rest of the run.
    args = _parse_argv(["--agent", "-p"])
    assert args["prompt"] is None
    assert args["unknown"] == ["-p"]


def test_permission_gate_fails_closed_when_headless(monkeypatch):
    """The gate denies instead of blocking on input() in headless mode."""
    monkeypatch.setenv("TERMUX_AI_HEADLESS", "1")
    from core import permissions
    # Neutralize the side channels: no prompter, so the raw input() path
    # would be the one taken without the headless guard.
    monkeypatch.setattr(permissions, "get_prompter", lambda: None)
    approved, reason = permissions._ask_permission([("rm -rf data/", "test")])
    assert approved is False
    assert "headless" in reason.lower()
