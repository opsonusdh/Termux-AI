"""Live "Working… / Work done" blob: ordered activity timeline.

The browser used to receive thinking, working narration and tool calls in
separate buckets, so they could only render as three grouped blobs after
the turn finished.  These tests pin the replacement contract:

* ``core.llm_client._turn_activity_events`` rebuilds one chronological
  timeline (thinking/working/tool interleaved) from a turn's messages,
  without ever copying raw tool arguments.
* ``web.sessions`` persists ``activity_items`` on the assistant message,
  exposes them in the public message, keeps them out of model history,
  and can attach a partial trace to a status line on stop/error.
* ``web.server.ChatRunner`` classifies live deltas into the same ordered
  timeline and emits tool_call/tool_result deltas as tools run.
* The web components render exactly one ``work-blob`` per turn.
"""
import json
import pathlib
import re
import threading
import time
from types import SimpleNamespace

import pytest

import core.llm_client as lc
from core import permissions
from web.server import ChatRunner, create_app
from web.sessions import SessionStore


# --------------------------------------------------------------------------
# core.llm_client timeline builder
# --------------------------------------------------------------------------

def _turn_messages():
    return [
        {"role": "assistant", "content": "Let me look at the file first.",
         "_activity_reasoning": "First I should inspect the layout.",
         "_activity_model": "model-a",
         "tool_calls": [{"id": "c1", "type": "function", "function": {
             "name": "read_file",
             "arguments": json.dumps({"path": "web/static/app.js",
                                       "segment_start": 10,
                                       "segment_end": 20,
                                       "token": "must-not-leak"})}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "10| first line"},
        {"role": "assistant", "content": "Now checking the styles.",
         "_activity_reasoning": "Styles live next to the markup.",
         "_reasoning_model": "model-b",
         "tool_calls": [{"id": "c2", "type": "function", "function": {
             "name": "shell",
             "arguments": json.dumps({"bash": "grep -n work web/static/styles.css"})}}]},
        {"role": "tool", "tool_call_id": "c2", "content": "42 matches"},
        {"role": "assistant", "content": "The final answer.",
         "_activity_reasoning": "Ready to summarize."},
    ]


def test_turn_activity_events_are_chronological_and_interleaved():
    events = lc._turn_activity_events(_turn_messages())

    assert [event["kind"] for event in events] == [
        "thinking", "working", "tool",
        "thinking", "working", "tool",
        "thinking",
    ]
    assert events[0]["text"] == "First I should inspect the layout."
    assert events[0]["model"] == "model-a"
    assert events[1]["text"] == "Let me look at the file first."
    assert events[2]["name"] == "read_file"
    assert events[2]["summary"] == "web/static/app.js, lines 10–20"
    assert events[2]["output"] == "10| first line"
    assert events[2]["complete"] is True
    assert events[4]["text"] == "Now checking the styles."
    assert events[5]["name"] == "shell"
    assert events[5]["output"] == "42 matches"
    # The final assistant text is the answer, not narration.
    assert all("final answer" not in str(event.get("text", "")) for event in events)
    # Raw arguments (and any token inside them) never reach the timeline.
    assert "must-not-leak" not in json.dumps(events)
    assert "arguments" not in json.dumps(events)


def test_turn_activity_events_keep_incomplete_tools_visible():
    events = lc._turn_activity_events(_turn_messages()[:1])

    assert events[-1] == {
        "kind": "tool", "name": "read_file",
        "summary": "web/static/app.js, lines 10–20",
        "output": "", "complete": False,
    }


def test_turn_activity_events_use_native_reasoning_when_present():
    messages = [{
        "role": "assistant", "content": "Narration.",
        "reasoning_content": "Native chain of thought.",
        "_reasoning_model": "native-model",
        "tool_calls": [{"id": "c9", "type": "function", "function": {
            "name": "shell", "arguments": "{}"}}],
    }]
    events = lc._turn_activity_events(messages)

    assert events[0] == {
        "kind": "thinking", "text": "Native chain of thought.",
        "model": "native-model",
    }
    assert events[1] == {"kind": "working", "text": "Narration."}


def test_activity_snapshot_keys_never_reach_the_wire():
    messages = [{
        "role": "assistant", "content": "Hi",
        "_activity_reasoning": "private snapshot",
        "_activity_model": "model-a",
        "tool_calls": [{"id": "c1", "type": "function", "function": {
            "name": "shell", "arguments": "{}"}}],
    }]
    clean = lc._sanitize_messages_for_provider(messages, "openrouter")

    assert "_activity_reasoning" not in clean[0]
    assert "_activity_model" not in clean[0]
    assert "private snapshot" not in json.dumps(clean)


def test_completed_turn_metadata_carries_activity_items(monkeypatch):
    """A narration→tool→answer turn publishes the ordered timeline."""
    import tests.test_output_purity as purity

    purity._run_turn(monkeypatch, [
        purity._tool_call_turn(purity.NARRATION[0], "c0"),
        purity._final_turn(purity.ANSWER),
    ])
    metadata = lc.get_last_response_metadata()

    assert metadata["activity_items"] == [
        {"kind": "working", "text": purity.NARRATION[0]},
        {"kind": "tool", "name": "read_file", "summary": "",
         "output": "tool output", "complete": True},
    ]
    # Grouped buckets remain for compatibility with older consumers.
    assert metadata["working_trace"] == purity.NARRATION[0]
    assert metadata["working_events"][0]["name"] == "read_file"


# --------------------------------------------------------------------------
# web.sessions persistence
# --------------------------------------------------------------------------

def test_activity_items_persist_and_stay_out_of_history(tmp_path):
    store = SessionStore(str(tmp_path / "s.sqlite3"),
                         sessions_dir=str(tmp_path / "logs"))
    session = store.create_session()
    store.add_message(session["id"], "user", "Do the thing")
    items = [
        {"kind": "thinking", "text": "Plan first.", "model": "m1"},
        {"kind": "working", "text": "Looking now."},
        {"kind": "tool", "name": "shell", "summary": "timeout=30s",
         "command": "ls -la", "output": "done", "complete": True},
        {"kind": "tool", "name": "find_replace", "summary": "file.py (at lines 1-10)",
         "find": "old_text", "replace": "", "output": "replaced", "complete": True},
        {"kind": "bogus", "text": "drop me"},
        {"kind": "tool", "output": "nameless"},
    ]
    assistant = store.add_message(
        session["id"], "assistant", "All done.",
        reasoning="Plan first.", working_trace="Looking now.",
        working_events=[
            {"name": "shell", "summary": "timeout=30s", "command": "ls -la",
             "output": "done", "complete": True},
            {"name": "find_replace", "summary": "file.py (at lines 1-10)",
             "find": "old_text", "replace": "", "output": "replaced", "complete": True},
        ],
        activity_items=items, provider="p", model="m1",
    )

    expected = [
        {"kind": "thinking", "text": "Plan first.", "model": "m1"},
        {"kind": "working", "text": "Looking now.", "model": ""},
        {"kind": "tool", "name": "shell", "summary": "timeout=30s",
         "output": "done", "complete": True, "command": "ls -la"},
        {"kind": "tool", "name": "find_replace", "summary": "file.py (at lines 1-10)",
         "output": "replaced", "complete": True, "find": "old_text", "replace": ""},
    ]
    assert assistant["activity_items"] == expected

    reopened = SessionStore(str(tmp_path / "s.sqlite3"),
                            sessions_dir=str(tmp_path / "logs"))
    loaded = reopened.get_session(session["id"])["messages"][-1]
    assert loaded["activity_items"] == expected

    history = reopened.history(session["id"])
    assert "activity_items" not in history[-1]
    assert "working_events" not in history[-1]
    assert "working_trace" not in history[-1]
    assert "command" not in history[-1]
    assert "find" not in history[-1]
    assert "replace" not in history[-1]


def test_attach_activity_keeps_partial_trace_on_status_line(tmp_path):
    store = SessionStore(str(tmp_path / "s.sqlite3"),
                         sessions_dir=str(tmp_path / "logs"))
    session = store.create_session()
    store.add_message(session["id"], "user", "Long task")
    stopped = store.add_message(session["id"], "status", "Stopped by user")

    updated = store.attach_activity(
        session["id"], stopped["id"],
        [{"kind": "thinking", "text": "Halfway there.", "model": "m1"},
         {"kind": "tool", "name": "shell", "summary": "",
          "output": "", "complete": False}],
    )

    assert updated is not None
    assert updated["role"] == "status"
    assert updated["activity_items"][0]["text"] == "Halfway there."
    loaded = store.get_session(session["id"])["messages"][-1]
    assert loaded["activity_items"] == updated["activity_items"]
    # Nothing to attach / unknown message is a quiet no-op.
    assert store.attach_activity(session["id"], stopped["id"], []) is None
    assert store.attach_activity(session["id"], 99999,
                                 [{"kind": "working", "text": "x"}]) is None


# --------------------------------------------------------------------------
# web.server live classification
# --------------------------------------------------------------------------

def test_chat_runner_classifies_deltas_into_ordered_activity():
    def ask_ai(prompt, history=None, voice=False, on_delta=None):
        on_delta("reasoning_model", "model-x")
        on_delta("reasoning", "thinking aloud")
        on_delta("content", "Let me check that file.")
        on_delta("tool_call", json.dumps(
            {"name": "read_file", "summary": "app.js", "id": "c1"}))
        on_delta("tool_result", json.dumps(
            {"id": "c1", "output": "file contents"}))
        on_delta("content", "The final answer.")
        return "The final answer."

    client = SimpleNamespace(
        ask_ai=ask_ai,
        ask_agent=lambda *a, **k: "unused",
        get_last_response_metadata=lambda: {"state": "complete"},
    )
    runner = ChatRunner()
    runner._client = client
    sink = []
    runner.activity_sink = sink

    events = list(runner.stream("hi", [], "chat"))

    kinds = [event.get("kind") for event in events if event.get("type") == "delta"]
    assert "tool_call" in kinds and "tool_result" in kinds
    # The sink mirrors the ordered timeline the route persists on stop,
    # and the final reply event carries no stale classification.
    assert sink[0] == {"kind": "thinking", "text": "thinking aloud",
                       "model": "model-x"}
    assert sink[1] == {"kind": "working", "text": "Let me check that file."}
    assert sink[2]["kind"] == "tool"
    assert sink[2]["name"] == "read_file"
    assert sink[2]["output"] == "file contents"
    assert sink[2]["complete"] is True
    reply = [event for event in events if event.get("type") == "reply"][0]
    assert reply["content"] == "The final answer."


def test_chat_runner_flushes_pending_working_before_later_reasoning():
    """Narration buffered before a reasoning burst stays before it."""

    def ask_ai(prompt, history=None, voice=False, on_delta=None):
        on_delta("content", "First narration.")
        on_delta("reasoning_model", "model-x")
        on_delta("reasoning", "second thought")
        on_delta("content", "Second narration.")
        on_delta("tool_call", json.dumps(
            {"name": "shell", "summary": "", "id": "c1"}))
        on_delta("tool_result", json.dumps({"id": "c1", "output": "ok"}))
        return "Done."

    client = SimpleNamespace(
        ask_ai=ask_ai,
        ask_agent=lambda *a, **k: "unused",
        get_last_response_metadata=lambda: {"state": "complete"},
    )
    runner = ChatRunner()
    runner._client = client
    sink = []
    runner.activity_sink = sink

    list(runner.stream("hi", [], "chat"))

    assert [(item["kind"], item.get("text", "")) for item in sink[:4]] == [
        ("working", "First narration."),
        ("thinking", "second thought"),
        ("working", "Second narration."),
        ("tool", ""),
    ]


def test_chat_runner_snapshot_carries_only_newest_pending_segment():
    """Regression: content deltas stream as the pending (newest) segment only.

    The snapshot handed to attaching browsers must carry
    ``pending_working`` — never a ``live_text`` accumulator.  The old
    accumulator made the browser render every pre-tool narration twice:
    once as answer text under the blob, once as Working inside it.
    """

    def ask_ai(prompt, history=None, voice=False, on_delta=None):
        on_delta("content", "Checking browser speech")
        on_delta("content", " for permissions.")
        on_delta("tool_call", json.dumps(
            {"name": "shell", "summary": "", "id": "c1"}))
        on_delta("tool_result", json.dumps({"id": "c1", "output": "ok"}))
        on_delta("content", "Final answer text.")
        return "Final answer text."

    client = SimpleNamespace(
        ask_ai=ask_ai,
        ask_agent=lambda *a, **k: "unused",
        get_last_response_metadata=lambda: {"state": "complete"},
    )
    runner = ChatRunner()
    runner._client = client
    states = []

    list(runner.stream("hi", [], "chat", on_activity=states.append))

    assert states, "activity progress must be reported"
    assert all("live_text" not in state for state in states)
    # The newest unclassified segment is visible mid-flight...
    assert any(
        state.get("pending_working") == "Checking browser speech for permissions."
        for state in states
    )
    # The sticky live_note carries the newest trace across the tool
    # boundary (never cleared by classification)...
    assert any(
        state.get("live_note") == "Checking browser speech for permissions."
        for state in states
    )
    # ...and the final snapshot reports the answered segment as empty:
    # the authoritative reply replaces both the pending segment and the
    # note, so a reload cannot resurrect narration as a live answer.
    assert states[-1].get("pending_working") == ""
    assert states[-1].get("live_note") == ""
    # At the tool_call boundary the published snapshot must already carry
    # the flushed timeline WITH the sticky note intact — before this,
    # _progress() was skipped there, so a WS snapshot overwrote the origin
    # tab's sticky note with the pre-flush empty values.
    # The first snapshot carrying the flushed working item is the
    # tool_call-boundary publication: timeline flushed, sticky note intact,
    # pending empty.  (Later states legitimately clear the note once the
    # final answer text arrives — covered by the asserts above.)
    boundary = next(
        state for state in states
        if any(item.get("kind") == "working"
               and item.get("text") == "Checking browser speech for permissions."
               for item in state.get("activity_items") or [])
    )
    assert boundary.get("live_note") == "Checking browser speech for permissions."
    assert boundary.get("pending_working") == ""


def test_chat_runner_error_keeps_partial_activity():
    def ask_ai(prompt, history=None, voice=False, on_delta=None):
        on_delta("reasoning", "before the fall")
        on_delta("content", "Starting the work.")
        raise RuntimeError("provider exploded")

    client = SimpleNamespace(
        ask_ai=ask_ai,
        ask_agent=lambda *a, **k: "unused",
        get_last_response_metadata=lambda: {},
    )
    runner = ChatRunner()
    runner._client = client
    sink = []
    runner.activity_sink = sink

    events = list(runner.stream("hi", [], "chat"))
    error = [event for event in events if event.get("type") == "error"][0]

    assert error["error"] == "provider exploded"
    assert error["activity_items"][0]["text"] == "before the fall"
    assert error["activity_items"][1] == {
        "kind": "working", "text": "Starting the work."}
    assert sink == error["activity_items"]


# --------------------------------------------------------------------------
# Route-level persistence (real app, fake runner)
# --------------------------------------------------------------------------

class _ActivityRunner:
    """Runner emitting deltas then a reply with completed metadata."""

    def stream(self, prompt, history, mode):
        yield {"type": "status", "status": "thinking"}
        yield {"type": "delta", "kind": "reasoning_model", "text": "model-x"}
        yield {"type": "delta", "kind": "reasoning", "text": "Checking it."}
        yield {"type": "delta", "kind": "content", "text": "Looking now."}
        yield {
            "type": "delta", "kind": "tool_call",
            "text": json.dumps({"name": "read_file", "summary": "app.js",
                                "id": "c1"}),
        }
        yield {
            "type": "delta", "kind": "tool_result",
            "text": json.dumps({"id": "c1", "output": "contents"}),
        }
        yield {
            "type": "reply", "content": "Found it.",
            "metadata": {
                "reasoning": "Checking it.",
                "working_trace": "Looking now.",
                "working_events": [{"name": "read_file", "summary": "app.js",
                                    "output": "contents", "complete": True}],
                "activity_items": [
                    {"kind": "thinking", "text": "Checking it.",
                     "model": "model-x"},
                    {"kind": "working", "text": "Looking now."},
                    {"kind": "tool", "name": "read_file",
                     "summary": "app.js", "output": "contents",
                     "complete": True},
                ],
                "provider": "p", "model": "model-x", "state": "complete",
            },
        }


@pytest.fixture()
def blob_app(tmp_path, monkeypatch):
    monkeypatch.setattr("web.server.display_state.configure", lambda *a, **k: None)
    monkeypatch.setattr("web.server.display_state.is_expanded", lambda: False)
    monkeypatch.setattr("web.server.runtime_log.log_user_input", lambda *a, **k: None)
    monkeypatch.setattr("web.server.runtime_log.log_assistant_reply", lambda *a, **k: None)
    return create_app(
        {"TESTING": True},
        session_store=SessionStore(str(tmp_path / "s.sqlite3"),
                                   sessions_dir=str(tmp_path / "logs")),
        runner=_ActivityRunner(),
    )


def test_route_persists_activity_items_on_the_assistant_message(blob_app):
    client = blob_app.test_client()
    session = client.post("/api/sessions", json={}).get_json()["session"]
    response = client.post(f"/api/sessions/{session['id']}/messages",
                           json={"message": "Check app.js"})
    assert response.status_code == 200
    body = response.get_data(as_text=True)

    loaded = client.get(
        f"/api/sessions/{session['id']}").get_json()["session"]["messages"][-1]
    assert loaded["role"] == "assistant"
    assert loaded["activity_items"] == [
        {"kind": "thinking", "text": "Checking it.", "model": "model-x"},
        {"kind": "working", "text": "Looking now.", "model": ""},
        {"kind": "tool", "name": "read_file", "summary": "app.js",
         "output": "contents", "complete": True},
    ]
    # The persisted timeline survives reload exactly.
    reopened = blob_app.config["SESSION_STORE"].get_session(session["id"])
    assert reopened["messages"][-1]["activity_items"] == loaded["activity_items"]
    assert "activity_items" in body  # streamed in the message payload


def test_disconnect_leaves_producer_running_and_saves_reply(blob_app, monkeypatch):
    """Closing the SSE response must not cancel the independent turn."""
    started = threading.Event()
    release = threading.Event()

    def stream(prompt, history, mode):
        yield {"type": "status", "status": "thinking"}
        yield {"type": "delta", "kind": "reasoning", "text": "Still working."}
        started.set()
        assert release.wait(5)
        yield {
            "type": "reply", "content": "Saved after disconnect.",
            "metadata": {"activity_items": [
                {"kind": "thinking", "text": "Still working."},
            ], "state": "complete"},
        }

    monkeypatch.setattr(blob_app.config["CHAT_RUNNER"], "stream", stream)
    client = blob_app.test_client()
    session = client.post("/api/sessions", json={}).get_json()["session"]
    response = client.post(
        f"/api/sessions/{session['id']}/messages",
        json={"message": "Continue without a browser"}, buffered=False,
    )
    try:
        assert started.wait(2)
        response.close()  # The browser went away before the reply arrived.
        runs = client.get("/api/live").get_json()["activity"]["live"]["runs"]
        assert any(run["session_id"] == session["id"] for run in runs)
        release.set()
        deadline = time.time() + 5
        messages = []
        while time.time() < deadline:
            messages = blob_app.config["SESSION_STORE"].get_session(session["id"])["messages"]
            if messages[-1]["role"] == "assistant":
                break
            time.sleep(0.02)
        assert messages[-1]["role"] == "assistant"
        assert messages[-1]["content"] == "Saved after disconnect."
        assert messages[-1]["activity_items"][0]["text"] == "Still working."
    finally:
        release.set()
        response.close()


def test_cancelled_runner_event_carries_no_empty_activity_key():
    cancel = threading.Event()
    cancel.set()
    client = SimpleNamespace(
        ask_ai=lambda *a, **k: "late",
        ask_agent=lambda *a, **k: "unused",
        get_last_response_metadata=lambda: {},
    )
    runner = ChatRunner()
    runner._client = client
    events = list(runner.stream("hi", [], "chat", cancel_event=cancel))
    assert events == [{"type": "cancelled", "status": "stopped"}]
    assert permissions.get_prompter() is None


# --------------------------------------------------------------------------
# Frontend contract (string-level, like the existing web tests)
# --------------------------------------------------------------------------

def test_work_blob_frontend_contract(blob_app):
    client = blob_app.test_client()
    components = client.get("/static/js/components.js").get_data(as_text=True)
    app_js = client.get("/static/app.js").get_data(as_text=True)
    styles = client.get("/static/styles.css").get_data(as_text=True)

    for marker in (
        "work-blob", "Work done", "Working…", "Interrupted", "Show more",
        "WORK_OUTPUT_PREVIEW_CHARS", "activity_items", "work_state",
        "Waiting for output…",
    ):
        assert marker in components, marker

    for marker in (
        "#applyDelta", "tool_result", "tool_call",
        "activity_items: this.#liveBlobItems(run)", "work_state: \"working\"",
        "#workPlaceholder", "detailsOpen: wasOpen",
        "#liveBlobItems(run)", "snap.pending_working", "snap.live_note",
        "run.liveNote ||= \"\"",
        "live_working_note: this.#liveWorkingNote(run)", "#liveWorkingNote(run)",
    ):
        assert marker in app_js, marker

    # Regression guard (duplicated working traces): live content must never
    # be accumulated as answer text, server- or browser-side.  While
    # streaming, the newest pending segment renders ONLY as the
    # live_working_note inside .message-content.markdown; the blob carries
    # classified items only, and the final message flushes the note out.
    assert "liveText" not in app_js
    assert "live_text" not in app_js
    server_src = (pathlib.Path(__file__).resolve().parent.parent
                  / "web" / "server.py").read_text(encoding="utf-8")
    code_lines = [line for line in server_src.splitlines()
                  if not line.strip().startswith("#")]
    assert '"live_text":' not in "\n".join(code_lines)
    assert "live_text" not in app_js

    for marker in (
        ".work-blob {", ".work-item-thinking", ".work-item-tool",
        ".work-show-more", ".live-working-note",
        ".work-blob-body .trace-details", ".work-blob-body .trace-content",
        ".work-blob-body .trace-details[data-kind=\"tool\"]",
    ):
        assert marker in styles, marker

    # The live note renders inside .message-content while working.
    assert 'node("div", "live-working-note", liveNote)' in components
    assert 'message.work_state === "working"' in components

    # Sticky note: classifying the pending buffer into the blob must NOT
    # clear the note (the trace stays until a newer one or the final
    # answer replaces it); only a fresh content segment after a flush
    # boundary swaps it.  Regression: trace vanished at tool boundaries.
    assert "run.liveNote || run.liveWorking" in app_js
    assert 'if (!run.liveWorking && run.liveNote) run.liveNote = "";' in app_js
    assert 'run.liveNote = (run.liveNote || "") + delta;' in app_js
    assert '"live_note"' in server_src
    # Snapshot race (trace vanished at tool boundaries even after the
    # sticky-note fix): a snapshot must never overwrite a run this tab's
    # SSE owns, and an empty live_note must not clear the sticky note.
    # The server publishes _progress() at tool_call/tool_result boundaries
    # so the snapshot timeline+note are current when the delta lands.
    assert "if (run && !run.remote) {" in app_js
    assert "if (snapNote) target.liveNote = snapNote;" in app_js
    assert "target.liveNote ||= \"\";" in app_js
    assert "_progress()\n                emit({\"type\": \"delta\", \"kind\": kind" in server_src
    # Stopped status renders BELOW the work blob (blob first in DOM),
    # with the centered flex status styled in .stopped-status.
    assert "this.replaceChildren(blob, status)" in components
    # Error toast: red left-anchored, slides in from the left, auto-dismisses
    # via #appendError (never appended into the transcript), no double toast.
    for marker in (".error-message { position: fixed;", "left: 22px;",
                   "color: #b3261e;", "error-toast-enter", "error-toast-exit"):
        assert marker in styles, marker
    assert "region.append(error)" in app_js
    assert "transcript.append(error)" not in app_js
    # Chat-output typography: the note inherits .message-content
    # (16px/1.7, var(--text)) — no muted/smaller override of its own.
    assert ".live-working-note { margin: 0 0 14px;" in styles
    note_rule = re.search(r"\.live-working-note\s*\{([^}]*)\}", styles).group(1)
    assert "color:" not in note_rule and "font:" not in note_rule and "font-size" not in note_rule

    # Thinking/tool items render as nested expandable trace blocks inside
    # the blob; working narration stays plain text between them.
    for marker in (
        'node("details", `work-item work-item-${item.kind} trace-details`)',
        'details.dataset.kind = isTool ? "tool" : "thinking"',
        'node("div", "trace-content work-item-text")',
        "nestedOpen",
    ):
        assert marker in components, marker

    # /expand and /collapse drive the blob (incl. nested blocks) through
    # #applyDetails — scoped to the LATEST assistant response only: every
    # earlier blob (second-last response and older) stays collapsed even
    # in /expand mode, and a fresh render marks only the last own-role
    # message as latest.
    assert 'querySelectorAll(".work-blob")' in app_js
    assert 'querySelectorAll(".trace-details")' in app_js
    assert "latestOwnIndex" in app_js
    assert "owner === latestMessage" in app_js
    assert 'owner.hasAttribute("data-live")' in app_js
    assert "detailsOpen: detailsOpen ?? Boolean(latest && this.#state.settings.show_details)" in app_js
    # Repeated live snapshots must not reapply an unchanged global setting
    # over a user's manual open/collapse choice. The pre-delta placeholder
    # also hands its state to the first live render.
    assert "const wasExpanded = this.#state.settings.show_details;" in app_js
    assert "if (wasExpanded !== this.#state.settings.show_details)" in app_js
    assert 'const placeholderOpen = run.thinkingElement?.querySelector(".work-blob")?.open;' in app_js
    # Closing the browser leaves the server turn alive; the pending-reply
    # marker reopens its session even if generation finished while away.
    assert 'localStorage.setItem("orion-resume-reply", sessionId)' in app_js
    assert 'localStorage.getItem("orion-resume-reply")' in app_js
    assert 'await this.#selectSession(bootTarget, null, "replace");' in app_js
    assert "bootTarget = pendingReplySession;" in app_js
    # Stick-to-bottom: an explicit at-bottom state drives the follow —
    # while the user is at the bottom every content growth lands pinned
    # on the very bottom in the same frame (BottomPinner + ResizeObserver,
    # no smooth-scroll restarts, so streaming never jiggles); once they
    # scroll away the DOM stays exactly where they are until they return
    # or use jump-to-latest.
    assert "#maybeFollowLatest()" in app_js
    assert "const FOLLOW_LATEST_THRESHOLD = 420;" in app_js
    assert 'import { BottomPinner } from "./js/scroll.js";' in app_js
    assert 'new BottomPinner(el["conversation-scroll"], el.transcript)' in app_js
    assert "this.#pinner.handleScroll();" in app_js
    assert "this.#pinner.scrollToBottom({ behavior, reducedMotion: reduced })" in app_js
    assert "this.#pinner.distanceFromBottom >= FOLLOW_LATEST_THRESHOLD" in app_js
    assert "this.#distanceFromBottom() > FOLLOW_LATEST_THRESHOLD" not in app_js
    assert "this.#distanceFromBottom() < FOLLOW_LATEST_THRESHOLD" not in app_js
    assert "scroller.scrollTo({ top: scroller.scrollHeight, behavior: reduced ? \"auto\" : behavior })" not in app_js
    assert "forEach((details) => {\n      details.open = Boolean(open);" not in app_js
    # The old grouped live accumulators are gone.
    assert "liveReasoning" not in app_js
    assert "Calling ${event.text}" not in app_js


def test_tool_event_summary_and_details_selective_and_redacted():
    """Shell and find_replace expose allowlisted redacted fields; others don't."""
    # Built at runtime: a literal secret never reaches the test source file.
    fake_secret = "sk-" + "proj-" + "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6"

    messages = [
        {"role": "assistant", "content": "Running tools", "tool_calls": [
            {"id": "sh-1", "type": "function", "function": {
                "name": "shell",
                "arguments": json.dumps({
                    "bash": f"echo API_KEY={fake_secret}",
                    "secret_arg": "must-not-leak",
                }),
            }},
            {"id": "sh-2", "type": "function", "function": {
                "name": "shell",
                "arguments": json.dumps({
                    "bash": "run-tests", "timeout": 15, "total_timeout": 60,
                }),
            }},
            {"id": "fr-1", "type": "function", "function": {
                "name": "find_replace",
                "arguments": json.dumps({
                    "path": "core/app.py",
                    "find": f"API_KEY={fake_secret}",
                    "replace": "",
                    "segment_start": 10,
                    "segment_end": 25,
                    "unused_flag": "drop-me",
                }),
            }},
            {"id": "fr-2", "type": "function", "function": {
                "name": "find_replace",
                "arguments": json.dumps({
                    "path": "test.py",
                    "find": "before",
                    "replace": "after",
                    "segment_start": 5,
                }),
            }},
            {"id": "fr-3", "type": "function", "function": {
                "name": "find_replace",
                "arguments": json.dumps({
                    "path": "test.py",
                    "find": "before",
                    "replace": "after",
                    "segment_end": 40,
                }),
            }},
            {"id": "rf-1", "type": "function", "function": {
                "name": "read_file",
                "arguments": json.dumps({
                    "path": "readme.md", "segment_start": 1, "segment_end": 10,
                }),
            }},
        ]},
        {"role": "tool", "tool_call_id": "sh-1", "content": "echoed"},
        {"role": "tool", "tool_call_id": "sh-2", "content": "passed"},
        {"role": "tool", "tool_call_id": "fr-1", "content": "Successfully replaced 1 occurrence in core/app.py."},
        {"role": "tool", "tool_call_id": "fr-2", "content": "Successfully replaced 1 occurrence in test.py."},
        {"role": "tool", "tool_call_id": "fr-3", "content": "Successfully replaced 1 occurrence in test.py."},
        {"role": "tool", "tool_call_id": "rf-1", "content": "lines"},
    ]

    events = lc._turn_activity_events(messages)
    tools = [e for e in events if e.get("kind") == "tool"]
    assert len(tools) == 6

    # sh-1: default timeout 30s, command redacted, secret_arg absent
    assert tools[0]["name"] == "shell"
    assert tools[0]["summary"] == "timeout=30s"
    assert "sk-proj-" not in tools[0]["command"]
    assert "[REDACTED:" in tools[0]["command"]
    assert "secret_arg" not in json.dumps(tools[0])
    assert "must-not-leak" not in json.dumps(tools[0])

    # sh-2: explicit timeout and total_timeout
    assert tools[1]["name"] == "shell"
    assert tools[1]["summary"] == "timeout=15s, total_timeout=60s"
    assert tools[1]["command"] == "run-tests"

    # fr-1: path + line span, redacted find, empty replace preserved, unused_flag absent
    assert tools[2]["name"] == "find_replace"
    assert tools[2]["summary"] == "core/app.py (at lines 10-25)"
    assert "sk-proj-" not in tools[2]["find"]
    assert "[REDACTED:" in tools[2]["find"]
    assert tools[2]["replace"] == ""
    assert "unused_flag" not in json.dumps(tools[2])

    # fr-2 & fr-3: open-ended spans
    assert tools[3]["summary"] == "test.py (at lines 5-end)"
    assert tools[4]["summary"] == "test.py (at lines 1-40)"

    # rf-1: other tools keep existing shape, never carry command/find/replace
    assert tools[5]["name"] == "read_file"
    assert "command" not in tools[5]
    assert "find" not in tools[5]
    assert "replace" not in tools[5]


def test_chat_runner_live_delta_and_snapshot_tool_command_details():
    """Live tool_call deltas and activity snapshots carry allowlisted fields."""
    def ask_ai(prompt, history=None, voice=False, on_delta=None):
        on_delta("tool_call", json.dumps({
            "name": "shell",
            "summary": "timeout=30s",
            "command": "python test.py",
            "secret_extra": "drop",
            "id": "c1",
        }))
        on_delta("tool_result", json.dumps({"id": "c1", "output": "all good"}))
        on_delta("tool_call", json.dumps({
            "name": "find_replace",
            "summary": "a.py (at lines 1-5)",
            "find": "old",
            "replace": "",
            "id": "c2",
        }))
        return "Done."

    client = SimpleNamespace(
        ask_ai=ask_ai,
        ask_agent=lambda *a, **k: "unused",
        get_last_response_metadata=lambda: {"state": "complete"},
    )
    runner = ChatRunner()
    runner._client = client
    states = []
    events = list(runner.stream("hi", [], "chat", on_activity=states.append))

    tool_deltas = [
        json.loads(e["text"]) for e in events
        if e.get("type") == "delta" and e.get("kind") == "tool_call"
    ]
    assert len(tool_deltas) == 2
    assert tool_deltas[0]["name"] == "shell"
    assert tool_deltas[0]["command"] == "python test.py"
    assert "secret_extra" not in tool_deltas[0]

    assert tool_deltas[1]["name"] == "find_replace"
    assert tool_deltas[1]["find"] == "old"
    assert tool_deltas[1]["replace"] == ""

    # Snapshot activity items contain the fields as well
    last_state = states[-1]
    last_tools = [i for i in last_state["activity_items"] if i.get("kind") == "tool"]
    assert last_tools[0]["command"] == "python test.py"
    assert last_tools[1]["find"] == "old"
    assert last_tools[1]["replace"] == ""


def test_frontend_tool_body_text_contract(blob_app):
    """Verify toolBodyText rules and show-more behavior in components.js."""
    client = blob_app.test_client()
    components = client.get("/static/js/components.js").get_data(as_text=True)

    for marker in (
        "function toolBodyText(item)",
        'item.name === "shell" && item.command !== undefined',
        'item.complete === false ? "Working..." : String(item.output ?? "")',
        'COMMAND:\\n',
        '\\n\\nOUTPUT:\\n',
        'item.name === "find_replace"',
        'FIND:\\n',
        '\\n\\nREPLACE:\\n',
        "workTextBlock(toolBodyText(item))",
    ):
        assert marker in components, marker
