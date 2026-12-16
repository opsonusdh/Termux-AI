"""Web streaming + permission round-trip (web/server.py, core/permissions.py).

The runner streams ``delta`` events live, and a permission ask made during
inference blocks on the browser's answer instead of the terminal's stdin:
the prompter emits a ``permission`` event, the client POSTs to
``/permission``, and the gate proceeds.  Unanswered asks fail closed.
"""
import io
import json
import threading
import time
from contextlib import redirect_stdout
from types import SimpleNamespace

import pytest

from core import permissions
import core.llm_client as lc
from tests.test_streaming import _chunk, _tool_frag, _StreamCompletions, _FakeClient
from web.server import ChatRunner, WebPrompter, create_app
from web.sessions import SessionStore


def test_prompter_round_trip_and_fail_closed():
    emitted = []
    prompter = WebPrompter(emitted.append)
    result = {}

    def ask():
        result["value"] = prompter([("rm x", "dangerous")])

    thread = threading.Thread(target=ask, daemon=True)
    thread.start()
    for _ in range(100):
        if emitted:
            break
        thread.join(timeout=0.05)
    assert emitted and emitted[0]["type"] == "permission"
    assert emitted[0]["requests"] == [{"what": "rm x", "why": "dangerous"}]
    pid = emitted[0]["id"]
    assert prompter.answer("bogus", True) is False  # spurious answers ignored
    assert prompter.answer(pid, True) is True
    thread.join(timeout=2)
    assert result["value"] == (True, "OK")

    # Cancel denies instead of waiting forever.
    cancel = threading.Event()
    cancel.set()
    emitted2 = []
    prompter2 = WebPrompter(emitted2.append, cancel)
    assert prompter2([("x", "y")]) == (False, "Permission request aborted")


def test_terminal_gate_uses_installed_prompter(monkeypatch):
    seen = {}

    def fake(requests):
        seen["requests"] = requests
        return True, "OK"

    permissions.set_prompter(fake)
    try:
        approved, _reason = permissions._ask_permission(
            [("\x1b[31mrm x\x1b[0m", "why")])
    finally:
        permissions.set_prompter(None)
    assert approved is True
    assert seen["requests"] == [("rm x", "why")]  # ANSI stripped for the web


def test_chat_runner_streams_deltas_and_answers_permissions():
    runner = ChatRunner()

    def ask_ai(prompt, history=None, voice=False, on_delta=None):
        on_delta("reasoning", "hmm")
        on_delta("content", "Hel")
        approved, _ = permissions._ask_permission([("rm x", "dangerous")])
        on_delta("content", "lo" if approved else "!")
        return "Hello" if approved else "Hel!"

    client = SimpleNamespace(
        ask_ai=ask_ai,
        ask_agent=lambda *a, **k: "unused",
        get_last_response_metadata=lambda: {"state": "complete"},
    )
    runner._client = client

    cancel = threading.Event()
    gen = runner.stream("hi", [], "chat", cancel_event=cancel)
    events = [next(gen)]  # status: thinking
    assert events[0] == {"type": "status", "status": "thinking"}
    assert next(gen)["kind"] == "reasoning"
    assert next(gen)["text"] == "Hel"
    ask = next(gen)
    assert ask["type"] == "permission"
    assert runner.answer_permission(ask["id"], True) is True
    assert next(gen)["text"] == "lo"
    reply = next(gen)
    assert reply["type"] == "reply" and reply["content"] == "Hello"
    gen.close()
    assert permissions.get_prompter() is None  # cleared after the turn


def test_permission_endpoint_requires_a_pending_ask(tmp_path):
    application = create_app(
        {"TESTING": True},
        session_store=SessionStore(
            str(tmp_path / "s.sqlite3"), sessions_dir=str(tmp_path / "logs")),
        runner=ChatRunner(),
    )
    client = application.test_client()
    session = client.post("/api/sessions", json={"mode": "chat"}).get_json()["session"]

    bad = client.post(f"/api/sessions/{session['id']}/permission",
                      json={"id": "nope", "approved": True})
    assert bad.status_code == 404

    malformed = client.post(f"/api/sessions/{session['id']}/permission",
                            json={"id": "x"})
    assert malformed.status_code == 400


# ── Instant stop: TurnCancelled unwinds like Ctrl+C ─────────────────────────

def _cancel_run(monkeypatch, completions, on_delta, cancel):
    client = _FakeClient(completions)
    monkeypatch.setattr(lc, "_make_client", lambda pid, api_key: client)
    monkeypatch.setattr(lc, "API_KEYS", {"testprov": ["key-1"]})
    dispatched = []
    monkeypatch.setattr(
        lc, "_dispatch_tool",
        lambda tc, voice=False, should_cancel=None: dispatched.append(tc) or "tool output")
    slots = [{"provider_id": "testprov", "name": "fake-model", "max_tokens": 1024}]
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        cancelled = False
        try:
            lc._ask_with_slots(
                "do the thing", [], False, "system prompt", slots,
                on_delta=on_delta, should_cancel=cancel)
        except lc.TurnCancelled:
            cancelled = True
    return cancelled, dispatched


def test_stop_mid_stream_closes_and_never_falls_back(monkeypatch):
    """Ctrl+C in the terminal, snap stop in the browser: the stream closes
    at the next chunk, no buffered retry happens, no tool is dispatched."""
    cancel = threading.Event()
    events = []

    def on_delta(kind, text):
        events.append((kind, text))
        cancel.set()  # Stop pressed right after the first chunk

    completions = _StreamCompletions([[
        _chunk(content="Hel"),
        _chunk(content="lo", finish="stop"),
    ]])
    cancelled, dispatched = _cancel_run(monkeypatch, completions, on_delta, cancel)
    assert cancelled is True
    assert len(completions.calls) == 1  # no buffered fallback retry
    assert dispatched == []
    assert events == [("content", "Hel")]


def test_stop_before_dispatch_never_runs_the_tool(monkeypatch):
    cancel = threading.Event()
    cancel.set()
    completions = _StreamCompletions([
        [_chunk(tool_calls=[_tool_frag(tc_id="c1", name="read_file",
                                        arguments='{"path": "x.py"}')],
                finish="tool_calls")],
        [_chunk(content="Done.", finish="stop")],
    ])
    cancelled, dispatched = _cancel_run(
        monkeypatch, completions, lambda k, t: None, cancel)
    assert cancelled is True
    assert dispatched == []


def test_stop_during_tool_kills_the_shell_tree_at_once(tmp_path):
    """A running shell is torn down immediately on Stop, not at timeout."""
    import time as _time

    from core import shell_runner

    cancel = threading.Event()
    timer = threading.Timer(0.7, cancel.set)
    started = _time.monotonic()
    timer.start()
    try:
        result = shell_runner.run(
            "sleep 60", timeout=60, should_cancel=cancel)
    finally:
        timer.cancel()
    elapsed = _time.monotonic() - started
    assert result.cancelled is True
    assert result.killed >= 1
    assert elapsed < 10  # not the 60s budget, not a "pretty spot"
    assert "[STOPPED]" in shell_runner.describe(result, 60)


def test_chat_runner_stop_is_a_stop_not_an_error():
    runner = ChatRunner()
    cancel = threading.Event()

    # The fake honours the same contract as the real client: Stop raises
    # TurnCancelled out of the turn, after partial output was streamed.
    cancelled_cls = type("TurnCancelled", (Exception,), {})

    def ask_ai(prompt, history=None, voice=False, on_delta=None, should_cancel=None):
        cancel.set()
        if on_delta:
            on_delta("content", "partial")
        raise cancelled_cls("stop")

    runner._client = SimpleNamespace(
        ask_ai=ask_ai,
        ask_agent=lambda *a, **k: "unused",
        get_last_response_metadata=lambda: {"state": "complete"},
        TurnCancelled=cancelled_cls,
    )
    streamed = list(runner.stream("hi", [], "chat", cancel_event=cancel))
    assert streamed[-1]["type"] == "cancelled"
    assert not any(e.get("error") for e in streamed)


# ── Browser questions + spoken asks ─────────────────────────────────────────

def test_web_question_round_trip_and_speak_line():
    emitted = []
    prompter = WebPrompter(emitted.append)
    result = {}

    def ask():
        result["value"] = prompter.ask_question({
            "question": "Which file?", "options": ["a.py", "b.py"],
            "allow_custom": True, "confirm": False})

    thread = threading.Thread(target=ask, daemon=True)
    thread.start()
    for _ in range(100):
        if emitted:
            break
        thread.join(timeout=0.05)
    assert emitted and emitted[0]["type"] == "question"
    assert emitted[0]["options"] == ["a.py", "b.py"]
    assert emitted[0]["speak"] == "Question. Which file?"
    qid = emitted[0]["id"]
    assert prompter.answer_question("bogus", "x") is False
    assert prompter.answer_question(qid, "b.py") is True
    thread.join(timeout=2)
    assert result["value"] == "b.py"

    # Cancel returns None so callers keep their graceful fallback.
    cancel = threading.Event()
    cancel.set()
    prompter2 = WebPrompter([].append, cancel)
    assert prompter2.ask_question({
        "question": "Sure?", "options": [], "allow_custom": True,
        "confirm": True}) is None


def test_permission_event_carries_a_speakable_reason():
    emitted = []
    prompter = WebPrompter(emitted.append)
    cancel = threading.Event()
    cancel.set()
    prompter2 = WebPrompter(lambda e: emitted.append(e), cancel)
    assert prompter2([("rm -rf /tmp/x", "deleting files")]) == (
        False, "Permission request aborted")
    assert emitted[0]["speak"] == "Permission required. deleting files"
    assert "rm -rf" not in emitted[0]["speak"]  # reasons, never commands
    assert prompter is not None


def test_ask_user_uses_the_installed_question_prompter(monkeypatch):
    import builtins

    from core import tools

    seen = {}

    def fake(payload):
        seen.update(payload)
        return "2"

    tools.set_question_prompter(fake)
    try:
        answer = tools.ask_user(
            "Pick one", options=["alpha", "beta"], allow_custom=False)
        assert answer == "beta"  # same resolution as the terminal loop
        assert seen["question"] == "Pick one"
        assert tools.confirm("Proceed?") is False  # "2" is not y/yes
    finally:
        tools.set_question_prompter(None)


def test_question_endpoint_requires_a_pending_ask(tmp_path):
    application = create_app(
        {"TESTING": True},
        session_store=SessionStore(
            str(tmp_path / "s.sqlite3"), sessions_dir=str(tmp_path / "logs")),
        runner=ChatRunner(),
    )
    client = application.test_client()
    session = client.post("/api/sessions", json={"mode": "chat"}).get_json()["session"]

    bad = client.post(f"/api/sessions/{session['id']}/question",
                      json={"id": "nope", "text": "x"})
    assert bad.status_code == 404
    malformed = client.post(f"/api/sessions/{session['id']}/question",
                            json={"id": "x", "text": 3})
    assert malformed.status_code == 400


class _PausedAskRunner(ChatRunner):
    """Keep the run alive after its ask so the answered snapshot is observable."""

    def __init__(self, kind):
        super().__init__()
        self.release = threading.Event()
        self.seen = []

        def ask(prompt, history=None, voice=False, on_delta=None):
            if kind == "permission":
                approved, _reason = permissions._ask_permission(
                    [("shell: ls", "needs approval")])
                self.seen.append(approved)
            else:
                from core import tools
                self.seen.append(tools.ask_user(
                    "Pick one", ["alpha", "beta"], allow_custom=False))
            self.release.wait(timeout=5)
            return "Done."

        self._client = type("C", (), {
            "ask_ai": staticmethod(ask),
            "ask_agent": staticmethod(ask),
            "get_last_response_metadata": staticmethod(lambda: {}),
        })()


@pytest.mark.parametrize("kind,answer,expected", [
    ("permission", {"approved": True}, True),
    ("permission", {"approved": False}, False),
    ("question", {"text": "beta"}, "beta"),
], ids=["allow", "deny", "question"])
def test_http_answer_clears_only_the_matching_pending_ask(
        tmp_path, kind, answer, expected):
    """An answered ask must never be resurrected by a live snapshot.

    The runner is deliberately paused before another delta: clearing must be
    part of the answer transaction, not a side effect of later model output.
    """
    runner = _PausedAskRunner(kind)
    application = create_app(
        {"TESTING": True},
        session_store=SessionStore(
            str(tmp_path / "s.sqlite3"), sessions_dir=str(tmp_path / "logs")),
        runner=runner,
    )
    client = application.test_client()
    session_id = client.post(
        "/api/sessions", json={"mode": "chat"}).get_json()["session"]["id"]
    other_session_id = client.post(
        "/api/sessions", json={"mode": "chat"}).get_json()["session"]["id"]

    def live_run():
        return next((run for run in client.get("/api/live").get_json()
                     ["activity"]["live"]["runs"]
                     if run["session_id"] == session_id), None)

    def send():
        with application.test_client() as sender:
            sender.post(f"/api/sessions/{session_id}/messages",
                        json={"message": "go"}).get_data(as_text=True)

    thread = threading.Thread(target=send, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            run = live_run()
            if run and run.get(kind):
                break
            time.sleep(0.02)
        assert run and run[kind], "prompt never reached the live snapshot"
        pid = run[kind]["id"]

        wrong_session = client.post(
            f"/api/sessions/{other_session_id}/{kind}",
            json={"id": pid, **answer})
        answered = client.post(
            f"/api/sessions/{session_id}/{kind}", json={"id": pid, **answer})
        immediate = live_run()
        duplicate = client.post(
            f"/api/sessions/{session_id}/{kind}", json={"id": pid, **answer})
    finally:
        runner.release.set()
        with application.config["ACTIVE_SESSIONS_LOCK"]:
            active = application.config["ACTIVE_RUNS"].get(session_id)
            if active is not None:
                active["cancel"].set()
        thread.join(timeout=6)

    assert not thread.is_alive()
    assert wrong_session.status_code == 404
    assert answered.status_code == 200, answered.get_json()
    assert immediate[kind] is None
    assert immediate["label"] == "Working"
    assert duplicate.status_code == 404
    assert runner.seen == [expected]
