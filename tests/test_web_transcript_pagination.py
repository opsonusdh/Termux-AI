"""Browser transcript pagination; the shared JSON session store stays complete."""
from __future__ import annotations

import json

import pytest

from web.server import create_app
from web.sessions import SessionStore


class _Runner:
    def stream(self, prompt, history, mode):
        yield {"type": "reply", "content": "reply", "metadata": {}}


@pytest.fixture()
def app(tmp_path, monkeypatch):
    data = {
        "tts_enabled": False,
        "autolisten": False,
        "notify": False,
        "show_details": False,
        "autonomous": False,
    }
    monkeypatch.setattr("web.server.display_state.configure", lambda *a, **k: None)
    monkeypatch.setattr("web.server.display_state.is_expanded", lambda: False)
    monkeypatch.setattr("web.server.app_config.load_config", lambda: dict(data))
    monkeypatch.setattr("web.server.runtime_log.log_user_input", lambda *a, **k: None)
    monkeypatch.setattr("web.server.runtime_log.log_assistant_reply", lambda *a, **k: None)
    store = SessionStore(sessions_dir=str(tmp_path / "logs"))
    application = create_app({"TESTING": True}, session_store=store, runner=_Runner())
    application.config["TEST_STORE"] = store
    return application


@pytest.fixture()
def client(app):
    return app.test_client()


def _seed(store, count=12):
    session = store.create_session()
    for index in range(1, count + 1):
        store.add_message(
            session["id"], "user" if index % 2 else "assistant", f"message-{index}",
        )
    return session


def _events(response):
    return [
        json.loads(line[5:].strip())
        for line in response.get_data(as_text=True).splitlines()
        if line.startswith("data:")
    ]


def test_session_pages_move_backwards_without_touching_stored_messages(app, client):
    store = app.config["TEST_STORE"]
    session = _seed(store)

    first = client.get(f"/api/sessions/{session['id']}").get_json()["session"]
    assert [message["id"] for message in first["messages"]] == [8, 9, 10, 11, 12]
    assert first["message_count"] == 12
    assert first["last_message_id"] == 12
    assert first["has_older"] is True
    assert first["next_before"] == 8

    second = client.get(f"/api/sessions/{session['id']}?before=8").get_json()["session"]
    assert [message["id"] for message in second["messages"]] == [3, 4, 5, 6, 7]
    assert second["has_older"] is True
    assert second["next_before"] == 3

    third = client.get(f"/api/sessions/{session['id']}?before=3").get_json()["session"]
    assert [message["id"] for message in third["messages"]] == [1, 2]
    assert third["has_older"] is False
    assert third["next_before"] is None

    stored = store.get_session(session["id"])
    assert [message["content"] for message in stored["messages"]] == [
        f"message-{index}" for index in range(1, 13)
    ]


def test_exact_page_and_cursor_validation(app, client):
    store = app.config["TEST_STORE"]
    session = _seed(store, 5)
    page = client.get(f"/api/sessions/{session['id']}").get_json()["session"]
    assert len(page["messages"]) == 5
    assert page["has_older"] is False
    assert page["next_before"] is None

    empty = client.get(f"/api/sessions/{session['id']}?before=1").get_json()["session"]
    assert empty["messages"] == []
    assert empty["has_older"] is False
    assert client.get(f"/api/sessions/{session['id']}?before=missing").status_code == 400


def test_reply_and_command_payloads_are_also_bounded(app, client):
    store = app.config["TEST_STORE"]
    session = _seed(store, 7)
    response = client.post(
        f"/api/sessions/{session['id']}/messages", json={"message": "new question"},
    )
    message_event = next(event for event in _events(response) if event["type"] == "message")
    assert len(message_event["session"]["messages"]) == 5
    assert message_event["session"]["messages"][-1]["content"] == "reply"
    assert message_event["session"]["has_older"] is True

    command = client.post(
        f"/api/sessions/{session['id']}/command", json={"command": "/help"},
    ).get_json()
    assert len(command["command_messages"]) == 2
    assert len(command["command_session"]["messages"]) == 5
    assert len(store.get_session(session["id"])["messages"]) == 11


def test_frontend_prepends_pages_and_preserves_scroll_anchor(client):
    app_js = client.get("/static/app.js").get_data(as_text=True)
    assert "async #loadOlderMessages()" in app_js
    assert "?before=${encodeURIComponent(before)}" in app_js
    assert "session.messages = [...older, ...messages];" in app_js
    assert "scroller.scrollTop = previousTop + (scroller.scrollHeight - previousHeight);" in app_js
    assert 'this.#historyReady && scroller.scrollTop <= 80' in app_js
    assert "Number(activeSummary.message_count || 0) !== (this.#state.active?.messages || []).length" not in app_js
    assert "String(this.#state.active?.messages?.at(-1)?.id ?? \"\")" in app_js
