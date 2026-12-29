"""Session-scoped prompt queues, canonical chat links, and web token startup."""
from __future__ import annotations

import threading
import time

import pytest

from web.server import ChatRunner, create_app
from web.sessions import SessionStore


class _AnswerRunner(ChatRunner):
    def __init__(self, accept=True):
        super().__init__()
        self.accept = accept
        self.calls = []

    def answer_permission(self, pid, approved, session_id=None):
        self.calls.append(("permission", pid, approved))
        return bool(self.accept)

    def answer_question(self, pid, text, session_id=None):
        self.calls.append(("question", pid, text))
        return bool(self.accept)


class _DeltaPromptRunner(ChatRunner):
    """Publish interleaved prompts and deltas without invoking an LLM."""

    def __init__(self):
        super().__init__()
        self.release = threading.Event()

    def stream(self, prompt, history, mode, cancel_event=None, *, publish=None,
               on_activity=None, session_id=None):
        del prompt, history, mode, cancel_event, on_activity, session_id
        events = [
            {"type": "permission", "id": "p1",
             "requests": [{"what": "ls", "why": "inspect files"}], "speak": "Permission."},
            {"type": "delta", "kind": "content", "text": "still working"},
            {"type": "question", "id": "q1", "question": "Continue?",
             "options": ["yes", "no"], "allow_custom": False,
             "confirm": True, "speak": "Continue?"},
            {"type": "delta", "kind": "tool_call", "text": '{"name":"shell"}'},
            {"type": "delta", "kind": "reasoning", "text": "checking"},
        ]
        for event in events:
            if publish is not None:
                publish(event)
            yield event
        self.release.wait(timeout=5)
        yield {"type": "reply", "content": "Done", "metadata": {}}


def _make_app(tmp_path, runner=None, **kwargs):
    return create_app(
        {"TESTING": True},
        session_store=SessionStore(
            str(tmp_path / "sessions.sqlite3"), sessions_dir=str(tmp_path / "logs"),
        ),
        runner=runner or _AnswerRunner(),
        **kwargs,
    )


def _new_session(app):
    client = app.test_client()
    session = client.post("/api/sessions", json={"mode": "chat"}).get_json()["session"]
    return client, session["id"]


def _prompts():
    return [
        {"type": "question", "id": "q1", "question": "First?",
         "options": ["a", "b"], "allow_custom": False, "confirm": False,
         "speak": "First?"},
        {"type": "permission", "id": "p1",
         "requests": [{"what": "ls", "why": "inspect"}], "speak": "Permission."},
        {"type": "question", "id": "q2", "question": "Second?",
         "options": [], "allow_custom": True, "confirm": False, "speak": "Second?"},
        {"type": "permission", "id": "p2",
         "requests": [{"what": "pwd", "why": "locate"}], "speak": "Permission again."},
    ]


def _seed_run(app, session_id, prompts=None):
    run = {
        "id": f"run-{session_id}",
        "cancel": threading.Event(),
        "started_at": time.time(),
        "prompt": "go",
        "activity_items": [],
        "state_lock": threading.Lock(),
        "seq": 0,
        "label": "Working",
        "live_model": "",
        "pending_working": "",
        "live_note": "",
        "user_message": None,
        "prompts": list(prompts or []),
        "permission": None,
        "question": None,
    }
    with app.config["ACTIVE_SESSIONS_LOCK"]:
        app.config["ACTIVE_RUNS"][session_id] = run
        app.config["ACTIVE_SESSIONS"].add(session_id)
    return run


def _live_run(client, session_id):
    runs = client.get("/api/live").get_json()["activity"]["live"]["runs"]
    return next(run for run in runs if run["session_id"] == session_id)


def test_live_snapshot_exposes_full_fifo_and_legacy_first_of_each_kind(tmp_path):
    app = _make_app(tmp_path)
    client, session_id = _new_session(app)
    _seed_run(app, session_id, _prompts())

    snapshot = _live_run(client, session_id)
    assert [item["id"] for item in snapshot["prompts"]] == ["q1", "p1", "q2", "p2"]
    assert snapshot["prompts"][0]["options"] == ["a", "b"]
    assert snapshot["question"]["id"] == "q1"
    assert snapshot["permission"]["id"] == "p1"

    # JSON serialization and the server snapshot must both be isolated from
    # subsequent caller mutation of nested prompt content.
    snapshot["prompts"][0]["question"] = "mutated"
    snapshot["prompts"][0]["options"].append("injected")
    snapshot["permission"]["requests"][0]["what"] = "rm"
    fresh = _live_run(client, session_id)
    assert fresh["prompts"][0]["question"] == "First?"
    assert fresh["prompts"][0]["options"] == ["a", "b"]
    assert fresh["permission"]["requests"][0]["what"] == "ls"


def test_only_accepted_answers_remove_the_matching_prompt(tmp_path):
    runner = _AnswerRunner(accept=False)
    app = _make_app(tmp_path, runner=runner)
    client, session_id = _new_session(app)
    _seed_run(app, session_id, _prompts())

    rejected = client.post(
        f"/api/sessions/{session_id}/question", json={"id": "q1", "text": "a"},
    )
    assert rejected.status_code == 404
    assert [item["id"] for item in _live_run(client, session_id)["prompts"]] == [
        "q1", "p1", "q2", "p2",
    ]

    runner.accept = True
    answered = client.post(
        f"/api/sessions/{session_id}/question", json={"id": "q1", "text": "a"},
    )
    assert answered.status_code == 200
    advanced = _live_run(client, session_id)
    assert [item["id"] for item in advanced["prompts"]] == ["p1", "q2", "p2"]
    assert advanced["question"]["id"] == "q2"
    assert advanced["permission"]["id"] == "p1"
    assert advanced["label"] == "Waiting for permission"

    duplicate = client.post(
        f"/api/sessions/{session_id}/question", json={"id": "q1", "text": "a"},
    )
    assert duplicate.status_code == 404
    assert runner.calls == [("question", "q1", "1"), ("question", "q1", "1")]


def test_answer_is_scoped_to_its_session_and_can_remove_a_later_matching_item(tmp_path):
    runner = _AnswerRunner()
    app = _make_app(tmp_path, runner=runner)
    client, session_id = _new_session(app)
    _other_client, other_id = _new_session(app)
    _seed_run(app, session_id, _prompts())
    _seed_run(app, other_id, [])

    wrong = client.post(
        f"/api/sessions/{other_id}/permission", json={"id": "p1", "approved": True},
    )
    assert wrong.status_code == 404
    assert runner.calls == []

    answered = client.post(
        f"/api/sessions/{session_id}/permission", json={"id": "p2", "approved": False},
    )
    assert answered.status_code == 200
    snapshot = _live_run(client, session_id)
    assert [item["id"] for item in snapshot["prompts"]] == ["q1", "p1", "q2"]
    assert snapshot["permission"]["id"] == "p1"


def test_cancellation_clears_prompts_and_legacy_fields(tmp_path):
    app = _make_app(tmp_path)
    client, session_id = _new_session(app)
    run = _seed_run(app, session_id, _prompts())

    response = client.post(f"/api/sessions/{session_id}/cancel", json={})
    assert response.status_code == 202
    assert run["prompts"] == []
    assert run["permission"] is None
    assert run["question"] is None
    assert _live_run(client, session_id)["prompts"] == []


def test_content_tool_and_reasoning_deltas_never_clear_prompts(tmp_path):
    runner = _DeltaPromptRunner()
    app = _make_app(tmp_path, runner=runner)
    client, session_id = _new_session(app)

    def send():
        with app.test_client() as sender:
            sender.post(f"/api/sessions/{session_id}/messages",
                        json={"message": "go"}).get_data(as_text=True)

    thread = threading.Thread(target=send, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            snapshot = next((run for run in client.get("/api/live").get_json()
                             ["activity"]["live"]["runs"]
                             if run["session_id"] == session_id), None)
            if snapshot and len(snapshot.get("prompts", [])) == 2 and snapshot["seq"] >= 5:
                break
            time.sleep(0.02)
        assert snapshot["seq"] >= 5  # all three delta kinds have arrived
        assert [item["id"] for item in snapshot["prompts"]] == ["p1", "q1"]
        assert snapshot["permission"]["id"] == "p1"
        assert snapshot["question"]["id"] == "q1"
        assert snapshot["label"] == "Waiting for permission"
    finally:
        runner.release.set()
        thread.join(timeout=6)
    assert not thread.is_alive()


def test_canonical_saved_chat_deep_links_and_no_store(tmp_path):
    app = _make_app(tmp_path)
    client, session_id = _new_session(app)

    canonical = client.get(f"/sessions/{session_id}/")
    assert canonical.status_code == 200
    assert 'id="orion-app"' in canonical.get_data(as_text=True) or "<orion-app" in canonical.get_data(as_text=True)
    assert canonical.headers["Cache-Control"] == "no-store"

    redirect = client.get(f"/sessions/{session_id}", follow_redirects=False)
    assert redirect.status_code == 308
    assert redirect.headers["Location"].endswith(f"/sessions/{session_id}/")

    library = client.get("/sessions")
    assert library.status_code == 200
    assert library.headers["Cache-Control"] == "no-store"
    assert client.get("/sessions/not-a-real-session/").status_code == 404


def _capture_main(monkeypatch, capsys, argv, token):
    captured = {}

    class FakeApp:
        def run(self, **kwargs):
            captured["run"] = kwargs

    def fake_create_app(**kwargs):
        captured.update(kwargs)
        return FakeApp()

    monkeypatch.setattr("web.server.create_app", fake_create_app)
    monkeypatch.setattr("web.server.secrets.token_urlsafe", lambda _size: "generated-token")
    if token is None:
        monkeypatch.delenv("ORION_WEB_TOKEN", raising=False)
    else:
        monkeypatch.setenv("ORION_WEB_TOKEN", token)
    from web.server import main
    main(argv)
    return captured, capsys.readouterr().out


def test_custom_token_enables_loopback_auth_without_leaking(monkeypatch, capsys):
    captured, output = _capture_main(
        monkeypatch, capsys, ["--host", "127.0.0.1"], "  user-secret  ",
    )
    assert captured["access_token"] == "user-secret"
    assert captured["loopback_only"] is True
    assert "user-secret" not in output
    assert "?token=" not in output
    assert "generated-token" not in output


def test_custom_remote_token_is_not_added_to_launch_url(monkeypatch, capsys):
    captured, output = _capture_main(
        monkeypatch, capsys,
        ["--host", "0.0.0.0", "--allow-remote"], "user-secret",
    )
    assert captured["access_token"] == "user-secret"
    assert "user-secret" not in output
    assert "?token=" not in output
    assert "token-protected" in output


def test_cli_token_overrides_environment_and_is_added_to_launch_url(monkeypatch, capsys):
    captured, output = _capture_main(
        monkeypatch, capsys,
        ["--host", "0.0.0.0", "--allow-remote", "--token", "1234abcd"],
        "environment-secret",
    )
    assert captured["access_token"] == "1234abcd"
    assert "Orion browser interface: http://127.0.0.1:5000/?token=1234abcd" in output
    assert "environment-secret" not in output
    assert "generated-token" not in output
    assert "ORION_WEB_TOKEN value" not in output


def test_generated_remote_token_fallback_is_preserved(monkeypatch, capsys):
    captured, output = _capture_main(
        monkeypatch, capsys, ["--host", "0.0.0.0", "--allow-remote"], None,
    )
    assert captured["access_token"] == "generated-token"
    assert "?token=generated-token" in output
    assert "Token: generated-token" in output


def test_loopback_fallback_remains_unauthenticated(monkeypatch, capsys):
    captured, output = _capture_main(monkeypatch, capsys, ["--host", "127.0.0.1"], None)
    assert captured["access_token"] is None
    assert "Token:" not in output
    assert "?token=" not in output


def test_remote_binding_without_allow_remote_is_independent(monkeypatch, capsys):
    captured, output = _capture_main(
        monkeypatch, capsys, ["--host", "0.0.0.0"], None,
    )
    assert captured["access_token"] == "generated-token"
    assert captured["loopback_only"] is False
    assert "?token=generated-token" in output
    assert "Token: generated-token" in output
    assert "token-protected" in output


def test_no_token_disables_auth_even_remotely(monkeypatch, capsys):
    captured, output = _capture_main(
        monkeypatch, capsys, ["--host", "0.0.0.0", "--no-token"], None,
    )
    assert captured["access_token"] is None
    assert "?token=" not in output
    assert "Token:" not in output
    assert "token-protected" not in output
    assert "unauthenticated" in output


def test_no_token_overrides_environment_token(monkeypatch, capsys):
    captured, output = _capture_main(
        monkeypatch, capsys, ["--host", "127.0.0.1", "--no-token"], "env-secret",
    )
    assert captured["access_token"] is None
    assert captured["loopback_only"] is True
    assert "env-secret" not in output
    assert "ORION_WEB_TOKEN ignored" in output
    assert "Custom web token configured" not in output


def test_token_and_no_token_are_mutually_exclusive(monkeypatch, capsys):
    import pytest
    with pytest.raises(SystemExit) as excinfo:
        _capture_main(
            monkeypatch, capsys, ["--host", "0.0.0.0", "--token", "abc", "--no-token"], None,
        )
    assert excinfo.value.code == 2
    assert "--no-token" in capsys.readouterr().err


def test_flags_combine_independently(monkeypatch, capsys):
    captured, output = _capture_main(
        monkeypatch, capsys,
        ["--host", "0.0.0.0", "--allow-remote", "--trust-proxy", "--token", "1234abcd"],
        "environment-secret",
    )
    assert captured["access_token"] == "1234abcd"
    assert captured["trust_proxy"] is True
    assert "?token=1234abcd" in output
    captured, output = _capture_main(monkeypatch, capsys, ["--host", "127.0.0.1"], None)
    assert captured["access_token"] is None
    assert "Token:" not in output
    assert "?token=" not in output


def test_stale_answers_are_rejected_and_scoped_to_their_session():
    from web.server import WebPrompter

    runner = ChatRunner()
    prompter = WebPrompter(lambda _event: None)
    runner._prompters["session-a"] = prompter
    result = []
    worker = threading.Thread(
        target=lambda: result.append(prompter.ask_question({"question": "Continue?"})),
        daemon=True,
    )
    worker.start()
    deadline = time.monotonic() + 2
    while not prompter._pending and time.monotonic() < deadline:
        time.sleep(0.01)
    pid = next(iter(prompter._pending))

    assert runner.answer_question(pid, "yes", "session-b") is False
    prompter.reject_all()
    assert runner.answer_question(pid, "yes", "session-a") is False
    worker.join(timeout=2)
    assert not worker.is_alive()
    assert result == [None]
    assert not prompter._pending and not prompter._answers


def test_error_status_preserves_partial_activity(tmp_path):
    from web.server import _record_error_message

    app = _make_app(tmp_path)
    _client, session_id = _new_session(app)
    partial = [{"kind": "thinking", "text": "partial reasoning"},
               {"kind": "tool", "name": "shell", "complete": False}]
    run = _seed_run(app, session_id)
    run["activity_items"] = partial

    saved = _record_error_message(app, session_id, RuntimeError("provider failed"))
    assert saved is not None
    assert saved["role"] == "status"
    assert saved["content"] == "Error: provider failed"
    assert saved["activity_items"][0]["text"] == "partial reasoning"
    assert saved["activity_items"][1]["name"] == "shell"
    assert saved["activity_items"][1]["complete"] is False
    assert _record_error_message(app, session_id, RuntimeError("duplicate"))["id"] == saved["id"]


def test_custom_token_startup_offers_guidance_without_printing_secret(monkeypatch, capsys):
    _captured, output = _capture_main(
        monkeypatch, capsys, ["--host", "127.0.0.1"], "user-secret",
    )
    assert "ORION_WEB_TOKEN" in output
    assert "sign-in" in output
    assert "user-secret" not in output



def test_todo_import_decode_error_is_not_cached_as_success(monkeypatch):
    import json
    from core import todo_store

    todo_store._LOADED = False
    todo_store._LISTS.clear()
    todo_store._NEXT_LIST_ID = 1
    todo_store._LEGACY_TODO_FILE = "/tmp/legacy-tasks.json"
    todo_store._TODO_DIR = "/tmp/no-todo-directory"
    monkeypatch.setattr(todo_store.os.path, "isfile", lambda path: True)
    monkeypatch.setattr(todo_store.os.path, "isdir", lambda path: False)
    monkeypatch.setattr(todo_store.os.path, "getmtime", lambda path: 1.0)
    calls = []
    monkeypatch.setattr(todo_store, "open", lambda *args, **kwargs: calls.append(1) or (_ for _ in ()).throw(
        json.JSONDecodeError("broken", "x", 0,
    )), raising=False)

    todo_store._import_disk_lists()
    todo_store._import_disk_lists()
    assert len(calls) == 2
    assert todo_store._LOADED is True


class _FailingRunner(ChatRunner):
    def stream(self, prompt, history, mode, cancel_event=None, *, publish=None,
               on_activity=None, session_id=None):
        del prompt, history, mode, cancel_event, on_activity
        from web.server import _record_error_message
        partial = [{"kind": "thinking", "text": "before the crash"}]
        saved = _record_error_message(self._app, session_id, RuntimeError("boom"))
        yield {"type": "delta", "kind": "content", "text": "Starting work"}
        yield {"type": "error", "error": "boom", "message": saved,
               "activity_items": partial}


def test_provider_failure_persists_one_error_status_not_a_duplicate_stop(tmp_path):
    app = _make_app(tmp_path, runner=_FailingRunner())
    client, session_id = _new_session(app)
    with app.test_client() as sender:
        response = sender.post(f"/api/sessions/{session_id}/messages",
                               json={"message": "go"})
        assert response.status_code == 200
        response.get_data(as_text=True)

    messages = app.config["SESSION_STORE"].get_session(session_id)["messages"]
    statuses = [message for message in messages if message["role"] == "status"]
    assert len(statuses) == 1
    assert statuses[0]["content"] == "Error: boom"
    assert statuses[0]["activity_items"][0]["text"] == "before the crash"
