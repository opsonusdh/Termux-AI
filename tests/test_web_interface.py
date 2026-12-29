"""Integration tests for the Flask browser interface and transcript store."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

from web.sessions import SessionNotFoundError, SessionStore
from web.server import ChatRunner, _is_loopback, _request_hostname, create_app


class FakeRunner:
    def __init__(self):
        self.calls = []

    def stream(self, prompt, history, mode):
        self.calls.append({"prompt": prompt, "history": history, "mode": mode})
        yield {"type": "status", "status": "thinking"}
        yield {
            "type": "reply",
            "content": "## Reply\n\nUse `python -m web`.\n\n```python\nprint('ok')\n```",
            "metadata": {
                "reasoning": "Compare the existing contracts.",
                "reasoning_details": [
                    {"type": "reasoning.text", "text": "Compare the existing contracts."},
                    {"type": "reasoning.encrypted", "data": "provider-private-state"},
                ],
                "working_trace": "I inspected the request and formed the reply.",
                "working_events": [{
                    "name": "read_file",
                    "summary": "web/templates/index.html, lines 42–68",
                    "output": "42| <orion-app>",
                    "complete": True,
                }],
                "provider": "test-provider",
                "model": "test-model",
                "state": "complete",
            },
        }


@pytest.fixture()
def config_state(monkeypatch):
    data = {
        "tts_enabled": False,
        "autolisten": False,
        "notify": True,
        "show_details": False,
        "autonomous": False,
        "browser_upload_max_bytes": 10 * 1024 * 1024,
    }
    monkeypatch.setattr("web.server.display_state.configure", lambda *a, **k: None)
    monkeypatch.setattr("web.server.display_state.is_expanded", lambda: bool(data["show_details"]))
    def set_expanded(value, persist=True):
        data["show_details"] = bool(value)
    monkeypatch.setattr("web.server.display_state.set_expanded", set_expanded)
    monkeypatch.setattr("web.server.app_config.load_config", lambda: dict(data))

    def save(**updates):
        data.update(updates)
        return dict(data)

    monkeypatch.setattr("web.server.app_config.save_config", save)
    return data


@pytest.fixture()
def app(tmp_path, monkeypatch, config_state):
    monkeypatch.setattr("web.speech.paths.SPEECH_ASSET_DIR", str(tmp_path / "speech-assets"))
    monkeypatch.setattr("web.attachments.paths.BROWSER_UPLOAD_DIR", str(tmp_path / "remote-uploads"))
    monkeypatch.setattr("web.server.runtime_log.log_user_input", lambda *a, **k: None)
    monkeypatch.setattr("web.server.runtime_log.log_assistant_reply", lambda *a, **k: None)
    monkeypatch.setattr("web.server.notifier.push", lambda *a, **k: True)
    runner = FakeRunner()
    application = create_app(
        {"TESTING": True},
        session_store=SessionStore(str(tmp_path / "browser.sqlite3"), sessions_dir=str(tmp_path / "logs")),
        runner=runner,
    )
    application.config["FAKE_RUNNER"] = runner
    device_root = tmp_path / "device"
    device_root.mkdir()
    application.config["DEVICE_FILE_ROOTS"] = [{
        "id": "home", "name": "Test device", "path": str(device_root),
    }]
    application.config["DEVICE_ROOT"] = str(device_root)
    return application


@pytest.fixture()
def client(app):
    return app.test_client()


def events(response):
    result = []
    for block in response.get_data(as_text=True).strip().split("\n\n"):
        lines = [line for line in block.splitlines() if line.startswith("data:")]
        if lines:
            result.append(json.loads("\n".join(line[5:].strip() for line in lines)))
    return result


def new_session(client, mode="chat"):
    response = client.post("/api/sessions", json={"mode": mode})
    assert response.status_code == 201
    return response.get_json()["session"]


def test_store_persists_resumable_sessions_and_hides_provider_state(tmp_path):
    database = str(tmp_path / "sessions.sqlite3")
    store = SessionStore(database, sessions_dir=str(tmp_path / "logs"))
    first = store.create_session()
    second = store.create_session(mode="agent")
    store.add_message(first["id"], "user", "  Explain   sessions  ")
    store.add_message(
        first["id"],
        "assistant",
        "First answer",
        reasoning="Readable reasoning",
        reasoning_details=[{"text": "Readable reasoning", "data": "native-state"}],
        working_trace="Working",
        working_events=[{"name": "read_file", "summary": "demo.txt, lines 1–2",
                         "output": "1| one\n2| two", "complete": True}],
        provider="provider",
        model="model",
    )
    store.add_message(second["id"], "user", "Other conversation")

    reopened = SessionStore(database, sessions_dir=str(tmp_path / "logs"))
    sessions = reopened.list_sessions()
    assert len(sessions) == 2
    loaded = reopened.get_session(first["id"])
    assert loaded["title"] == "Explain sessions"
    assert loaded["message_count"] == 2
    assert loaded["preview"] == "First answer"
    assert "reasoning_details" not in loaded["messages"][1]
    assert loaded["messages"][1]["working_events"] == [{
        "name": "read_file", "summary": "demo.txt, lines 1–2",
        "output": "1| one\n2| two", "complete": True,
    }]

    history = reopened.history(first["id"])
    assert [message["content"] for message in history] == ["  Explain   sessions  ", "First answer"]
    assert history[1]["reasoning_details"][0]["data"] == "native-state"
    assert history[1]["reasoning_content"] == "Readable reasoning"
    assert history[1]["_reasoning_provider"] == "provider"
    assert "working_events" not in history[1]
    assert "working_trace" not in history[1]
    assert reopened.history(second["id"]) == [{"role": "user", "content": "Other conversation"}]

    renamed = reopened.update_session(first["id"], title="Renamed", mode="agent")
    assert renamed["title"] == "Renamed"
    assert renamed["mode"] == "agent"
    reopened.delete_session(first["id"])
    with pytest.raises(SessionNotFoundError):
        reopened.get_session(first["id"])
    assert len(reopened.list_sessions()) == 1


def test_index_and_static_assets_use_no_build_modern_browser_contract(client):
    response = client.get("/")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "<orion-app" in html
    assert 'popovertarget="settings-panel"' in html
    assert "<dialog" in html
    assert "marked" not in html.lower()
    assert "dompurify" not in html.lower()
    assert "sidebar-resizer" in html
    assert "motion-toggle" not in html
    assert '<span class="atom-orbit atom-orbit-a"></span>' in html
    assert "react" not in html.lower()
    assert "npm install" not in html.lower()
    assert "Content-Security-Policy" in response.headers
    assert response.headers["X-Frame-Options"] == "DENY"

    app_js = client.get("/static/app.js").get_data(as_text=True)
    assert "customElements.define" in app_js
    assert "TextDecoderStream" in app_js
    assert "structuredClone" in client.get("/static/js/components.js").get_data(as_text=True)
    speech_js = client.get("/static/js/speech.js").get_data(as_text=True)
    assert "SpeechRecognition" in speech_js
    assert "speechSynthesis" not in speech_js
    assert "AudioContext" not in speech_js
    assert 'transport: "asset"' in speech_js
    assert "#playBlob" in speech_js
    assert "caches.open" in speech_js
    assert "indexedDB.open" in speech_js
    assert "MediaSource" not in speech_js
    assert "/api/speech" in speech_js
    components_js = client.get("/static/js/components.js").get_data(as_text=True)
    assert "session-source" not in components_js
    assert "content_html" in components_js
    assert "working_events" in components_js
    assert 'details.dataset.kind = tool ? "tool" : "thinking"' in components_js


def test_expand_route_and_steel_moss_static_contract(client):
    expanded = client.get("/expand")
    assert expanded.status_code == 200
    assert 'data-expand-details=' not in expanded.get_data(as_text=True)
    assert expanded.headers["Cache-Control"] == "no-store"
    assert 'data-expand-details=' not in client.get("/").get_data(as_text=True)

    styles = client.get("/static/styles.css").get_data(as_text=True)
    for color in ("#2b5b84", "#4a6b46", "#639cd9", "#7fa67a", "#f1f3f4", "#0f1114"):
        assert color in styles
    for old_color in ("#d9a441", "#67420f", "#2c7462"):
        assert old_color not in styles
    assert "transition: all" not in styles
    assert "100vw" not in styles
    assert "overflow-x: clip" in styles
    assert "text-overflow: ellipsis" in styles
    assert '.trace-details[data-kind="tool"][open] .trace-content' in styles
    assert ".transcript { display: block;" in styles
    assert ".message { display: block;" in styles
    assert "--on-primary-dark: #ffffff;" in styles


def test_bootstrap_settings_are_allowlisted_and_merge_updates(client, config_state):
    response = client.get("/api/bootstrap")
    assert response.status_code == 200
    payload = response.get_json()
    assert {key: value for key, value in payload["settings"].items() if key != "speech"} == {
        "speak": False,
        "autolisten": False,
        "notify": True,
        "show_details": False,
        "autonomous": "off",
        "upload_cap_bytes": 10 * 1024 * 1024,
        "history_max_entries": 1000,
    }
    assert payload["settings"]["speech"]["mode"] == "auto"
    assert payload["settings"]["speech"]["label"] == "HeyGen Voice 1 Turbo"
    assert payload["settings"]["speech"]["voice"] == "nadine"
    assert payload["settings"]["speech"]["selected"] == "openrouter/heygen/heygen-voice-1-turbo:free"
    assert payload["settings"]["speech"]["choices"]

    response = client.patch("/api/settings", json={"speak": True})
    assert response.status_code == 200
    assert response.get_json()["settings"]["speak"] is True
    assert config_state["tts_enabled"] is True
    assert config_state["autolisten"] is False

    response = client.patch(
        "/api/settings",
        json={"autolisten": True, "show_details": True, "autonomous": "semi"},
    )
    assert response.get_json()["settings"]["autonomous"] == "semi"
    assert config_state["autonomous"] == "semi"
    assert config_state["notify"] is True

    assert client.patch("/api/settings", json={"speak": "yes"}).status_code == 400
    assert client.patch("/api/settings", json={"autonomous": "everything"}).status_code == 400
    assert client.patch("/api/settings", json={"stt_path": "/elsewhere"}).status_code == 400
    assert client.patch("/api/settings", data="{}", content_type="application/json",
                        headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403


def test_message_stream_persists_markdown_reasoning_and_followup_history(client, app):
    session = new_session(client)
    response = client.post(
        f"/api/sessions/{session['id']}/messages",
        json={"message": "Show me the browser interface"},
    )
    assert response.status_code == 200
    assert response.mimetype == "text/event-stream"
    assert response.headers["X-Accel-Buffering"] == "no"
    stream = events(response)
    assert [event["type"] for event in stream] == ["status", "status", "message", "done"]
    assistant = stream[2]["message"]
    assert assistant["content"].startswith("## Reply")
    assert "<h2>Reply</h2>" in assistant["content_html"]
    assert '<code class="language-python">' in assistant["content_html"]
    assert assistant["reasoning"] == "Compare the existing contracts."
    assert assistant["working_trace"] == "I inspected the request and formed the reply."
    assert assistant["working_events"][0]["name"] == "read_file"
    assert assistant["working_events"][0]["summary"] == "web/templates/index.html, lines 42–68"
    assert "arguments" not in assistant["working_events"][0]
    assert "provider-private-state" not in response.get_data(as_text=True)
    assert stream[2]["session"]["title"] == "Show me the browser interface"
    assert app.config["FAKE_RUNNER"].calls[0]["history"] == []

    second = client.post(
        f"/api/sessions/{session['id']}/messages", json={"message": "Continue"}
    )
    assert second.status_code == 200
    second.get_data()
    followup = app.config["FAKE_RUNNER"].calls[1]
    assert followup["prompt"] == "Continue"
    assert [message["role"] for message in followup["history"]] == ["user", "assistant"]
    assert followup["history"][1]["reasoning_details"][1]["data"] == "provider-private-state"

    loaded = client.get(f"/api/sessions/{session['id']}").get_json()["session"]
    assert loaded["message_count"] == 4
    assert loaded["messages"][1]["model"] == "test-model"
    assert "reasoning_details" not in loaded["messages"][1]


def test_same_session_rejects_an_inflight_turn_then_releases_it(client):
    session = new_session(client)
    first = client.post(
        f"/api/sessions/{session['id']}/messages",
        json={"message": "First turn"},
        buffered=False,
    )
    assert first.status_code == 200
    duplicate = client.post(
        f"/api/sessions/{session['id']}/messages", json={"message": "Overlapping turn"}
    )
    assert duplicate.status_code == 409
    assert duplicate.get_json()["error"] == "This chat already has a reply in progress"
    first.get_data()
    first.close()

    following = client.post(
        f"/api/sessions/{session['id']}/messages", json={"message": "Following turn"}
    )
    assert following.status_code == 200
    following.get_data()
    following.close()
    loaded = client.get(f"/api/sessions/{session['id']}").get_json()["session"]
    assert [message["content"] for message in loaded["messages"]].count("Overlapping turn") == 0
    assert loaded["message_count"] == 4


def test_agent_mode_is_routed_and_session_rename_delete_work(client, app):
    session = new_session(client, mode="agent")
    response = client.post(f"/api/sessions/{session['id']}/messages", json={"message": "Fix it"})
    response.get_data()
    assert app.config["FAKE_RUNNER"].calls[0]["mode"] == "agent"

    response = client.patch(
        f"/api/sessions/{session['id']}", json={"title": "Engineering", "mode": "chat"}
    )
    assert response.get_json()["session"]["title"] == "Engineering"
    assert response.get_json()["session"]["mode"] == "chat"
    assert client.delete(f"/api/sessions/{session['id']}").status_code == 204
    assert client.get(f"/api/sessions/{session['id']}").status_code == 404


def test_request_validation_and_missing_sessions(client):
    session = new_session(client)
    assert client.post(f"/api/sessions/{session['id']}/messages", json={"message": " "}).status_code == 400
    wrong_type = client.post(f"/api/sessions/{session['id']}/messages", data="hello")
    assert wrong_type.status_code == 415
    assert wrong_type.is_json
    assert wrong_type.get_json()["error"]
    wrong_shape = client.post(f"/api/sessions/{session['id']}/messages", json=[1, 2, 3])
    assert wrong_shape.status_code == 400
    assert wrong_shape.is_json
    assert wrong_shape.get_json()["error"] == "Expected a JSON object"
    assert client.get("/api/sessions/not-present").status_code == 404
    assert client.patch(f"/api/sessions/{session['id']}", json={"title": ""}).status_code == 400
    assert client.post("/api/sessions", json={"mode": "invalid"}).status_code == 400


def test_optional_remote_token_authenticates_cookie_and_api_header(tmp_path):
    app = create_app(
        {"TESTING": True},
        session_store=SessionStore(str(tmp_path / "token.sqlite3"), sessions_dir=str(tmp_path / "logs")),
        runner=FakeRunner(),
        access_token="test-access-token",
    )
    client = app.test_client()
    assert client.get("/api/health").status_code == 401
    assert client.get("/?token=wrong").status_code == 401
    response = client.get("/?token=test-access-token")
    assert response.status_code == 302
    assert client.get("/api/health").status_code == 200

    other = app.test_client()
    assert other.get("/api/health").status_code == 401
    assert other.get("/api/health", headers={"X-Termux-AI-Token": "test-access-token"}).status_code == 200


def test_chat_runner_uses_production_client_contract_without_voice():
    client = SimpleNamespace(
        ask_ai=lambda prompt, history, voice: "chat answer",
        ask_agent=lambda prompt, history, voice: "agent answer",
        get_last_response_metadata=lambda: {"state": "complete"},
    )
    runner = ChatRunner()
    runner._client = client
    chat_events = list(runner.stream("question", [], "chat"))
    agent_events = list(runner.stream("task", [], "agent"))
    assert chat_events[-1]["content"] == "chat answer"
    assert agent_events[-1]["content"] == "agent answer"
    assert chat_events[-1]["metadata"] == {"state": "complete"}


def test_loopback_guard_accepts_ipv4_ipv6_and_localhost(tmp_path):
    app = create_app(
        {"TESTING": True},
        session_store=SessionStore(str(tmp_path / "loopback.sqlite3"), sessions_dir=str(tmp_path / "logs")),
        runner=FakeRunner(),
        loopback_only=True,
    )
    client = app.test_client()
    for base_url in ("http://127.0.0.1:5000", "http://localhost:5000", "http://[::1]:5000"):
        response = client.get("/api/health", base_url=base_url)
        assert response.status_code == 200, base_url
    assert client.get("/api/health", base_url="http://example.com").status_code == 400


def test_loopback_detection():
    assert _is_loopback("127.0.0.1")
    assert _is_loopback("localhost")
    assert _is_loopback("::1")
    assert _request_hostname("[::1]:5000") == "::1"
    assert _request_hostname("127.0.0.1:5000") == "127.0.0.1"
    assert _request_hostname("localhost") == "localhost"
    assert not _is_loopback("0.0.0.0")
    assert not _is_loopback("example.com")


@pytest.mark.skipif(shutil.which("node") is None, reason="Node syntax checker unavailable")
def test_frontend_javascript_syntax():
    root = Path(__file__).resolve().parents[1]
    files = [root / "web/static/app.js", root / "web/static/theme.js", *sorted((root / "web/static/js").glob("*.js"))]
    for path in files:
        subprocess.run(["node", "--check", str(path)], check=True, capture_output=True, text=True)



def test_terminal_and_browser_share_the_same_json_records(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    original = {
        "session_id": "2026-12-01_10-00-00",
        "started": "2026-12-01T10:00:00",
        "ended": "2026-12-01T10:20:00",
        "updated": "2026-12-01T10:20:00",
        "chunk_range": [4, 4],
        "summary": "Investigated the browser adapter",
        "steps": [{"ts": "2026-12-01T10:05:00", "type": "finding",
                   "content": "The browser needs the saved terminal context", "chunk_id": 4}],
        "key_outcomes": ["Map the shared storage contract"],
        "decisions": ["Keep the original steps intact"],
        "open_questions": [], "files_modified": ["web/sessions.py"],
        "tools_used": ["read_file"], "token_estimate": 42,
    }
    original_path = logs / "session_2026-12-01_10-00-00.json"
    original_path.write_text(json.dumps(original), encoding="utf-8")
    store = SessionStore(sessions_dir=str(logs))

    listed = store.list_sessions()
    assert len(listed) == 1
    assert listed[0]["id"] == original["session_id"]
    assert "source" not in listed[0]
    assert listed[0]["title"] == "Investigated the browser adapter"
    imported = store.get_session(listed[0]["id"])
    assert "Investigated the browser adapter" in imported["messages"][0]["content"]
    assert "Keep the original steps intact" in imported["messages"][0]["content"]
    assert "<h2>Saved session context</h2>" in imported["messages"][0]["content_html"]

    store.add_message(imported["id"], "user", "Continue in the browser")
    store.add_message(imported["id"], "assistant", "The saved context is available")
    continued = json.loads(original_path.read_text(encoding="utf-8"))
    assert continued["steps"][:1] == original["steps"]
    assert continued["summary"] == original["summary"]
    assert "web" not in continued
    assert [m["content"] for m in continued["messages"][-2:]] == [
        "Continue in the browser", "The saved context is available",
    ]
    assert continued["steps"][-1]["metadata"]["event"] == "conversation_message"

    browser = store.create_session(mode="agent")
    mirror_path = logs / f"session_{browser['id']}.json"
    assert mirror_path.exists()
    store.add_message(browser["id"], "user", "Share this conversation")
    mirrored = json.loads(mirror_path.read_text(encoding="utf-8"))
    assert mirrored["mode"] == "agent"
    assert mirrored["messages"][0]["content"] == "Share this conversation"
    assert "web" not in mirrored

    later = dict(original, session_id="2026-12-02_11-00-00", summary="A later terminal save")
    (logs / "session_2026-12-02_11-00-00.json").write_text(json.dumps(later), encoding="utf-8")
    reopened = SessionStore(sessions_dir=str(logs))
    ids = {session["id"] for session in reopened.list_sessions()}
    assert ids == {imported["id"], browser["id"], "2026-12-02_11-00-00"}


def test_remote_token_has_an_accessible_login_form(tmp_path):
    app = create_app(
        {"TESTING": True},
        session_store=SessionStore(str(tmp_path / "token-form.sqlite3"), sessions_dir=str(tmp_path / "logs")),
        runner=FakeRunner(),
        access_token="test-access-token",
    )
    anonymous = app.test_client()
    response = anonymous.get("/")
    assert response.status_code == 401
    html = response.get_data(as_text=True)
    assert '<form method="post" action="/auth"' in html
    assert '<label for="access-token">' in html
    assert 'type="password"' in html
    assert "test-access-token" not in html
    assert response.headers["Cache-Control"] == "no-store"

    wrong = anonymous.post("/auth", data={"token": "wrong"})
    assert wrong.status_code == 401
    assert "test-access-token" not in wrong.get_data(as_text=True)
    assert anonymous.get("/api/health").status_code == 401

    accepted = anonymous.post("/auth", data={"token": "test-access-token"})
    assert accepted.status_code == 302
    assert accepted.headers["Location"] == "/"
    assert anonymous.get("/api/health").status_code == 200
    assert anonymous.get("/").status_code == 200


@pytest.mark.skipif(shutil.which("node") is None, reason="Node test runner unavailable")
def test_frontend_session_state_helpers():
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        ["node", "--test", str(root / "tests/js/utils.test.mjs")],
        check=True,
        capture_output=True,
        text=True,
    )


def test_legacy_nested_id_cannot_redirect_the_shared_file(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    original = logs / "session_invalid.json"
    original.write_text(json.dumps({
        "session_id": "invalid",
        "web": {"session_id": "..", "messages": []},
    }), encoding="utf-8")
    store = SessionStore(sessions_dir=str(logs))
    assert [item["id"] for item in store.list_sessions()] == ["invalid"]
    store.update_session("invalid", title="Safe local record")
    saved = json.loads(original.read_text(encoding="utf-8"))
    assert saved["title"] == "Safe local record"
    assert "web" not in saved


def test_fresh_store_update_uses_the_original_shared_path(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    original_path = logs / "session_custom-record.json"
    original_path.write_text(json.dumps({
        "session_id": "custom-record", "summary": "Original terminal summary",
        "steps": [], "web": {"session_id": "terminal-custom", "messages": []},
    }), encoding="utf-8")
    store = SessionStore(sessions_dir=str(logs))
    updated = store.update_session("custom-record", title="Renamed without listing")
    assert updated["title"] == "Renamed without listing"
    record = json.loads(original_path.read_text(encoding="utf-8"))
    assert record["title"] == "Renamed without listing"
    assert "web" not in record
    assert not (logs / "session_custom.json").exists()


def test_active_session_rejects_mutation_then_allows_it_after_stream(client):
    session = new_session(client)
    first = client.post(
        f"/api/sessions/{session['id']}/messages",
        json={"message": "Keep the reservation"},
        buffered=False,
    )
    assert first.status_code == 200
    assert client.patch(f"/api/sessions/{session['id']}", json={"title": "Too soon"}).status_code == 409
    assert client.delete(f"/api/sessions/{session['id']}").status_code == 409
    first.get_data()
    first.close()
    assert client.patch(f"/api/sessions/{session['id']}", json={"title": "Now safe"}).status_code == 200


def test_midstream_storage_error_releases_reservation(client, app, monkeypatch):
    session = new_session(client)
    store = app.config["SESSION_STORE"]
    original = store.add_message

    def fail_assistant(session_id, role, content, **kwargs):
        if role == "assistant":
            raise RuntimeError("assistant storage failed")
        return original(session_id, role, content, **kwargs)

    monkeypatch.setattr(store, "add_message", fail_assistant)
    monkeypatch.setattr("web.server.runtime_log.log_note", lambda *a, **k: None)
    response = client.post(f"/api/sessions/{session['id']}/messages", json={"message": "First"})
    stream = events(response)
    assert stream[-1] == {"type": "error", "error": "assistant storage failed"}

    monkeypatch.setattr(store, "add_message", original)
    following = client.post(f"/api/sessions/{session['id']}/messages", json={"message": "Second"})
    assert following.status_code == 200
    assert events(following)[-1] == {"type": "done"}


def test_python_markdown_is_sanitized_and_preserves_rich_content():
    from web.rendering import render_markdown_html

    html = render_markdown_html(
        "## Title\n\n<script>alert(1)</script>\n\n"
        "[bad](javascript:alert(1))\n\n"
        "| A | B |\n|---|---|\n| 1 | 2 |\n\n"
        "```python\nprint('ok')\n```"
    )
    assert "<h2>Title</h2>" in html
    assert "<script" not in html
    assert 'href="javascript:' not in html
    assert "<table>" in html
    assert '<code class="language-python">' in html


def test_core_cloud_speech_opens_unclosed_audio_and_uses_shared_rotation(monkeypatch, config_state):
    from core import speech as speech_engine

    class FakeResponse:
        status_code = 200
        headers = {"Content-Type": "application/octet-stream"}
        text = ""

        def __init__(self):
            self.chunks = iter([b"", b"first", b"rest"])
            self.closed = False

        def iter_content(self, chunk_size):
            assert chunk_size == 16384
            return self.chunks

        def close(self):
            self.closed = True

    response = FakeResponse()
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        return response

    monkeypatch.setattr(speech_engine.requests, "post", post)
    monkeypatch.setattr(
        speech_engine,
        "_key_runtime",
        lambda: ({"openrouter": ["fake-key"]}, lambda *_args: "fake-key"),
    )
    opened = speech_engine.open_speech("Hello", config_state)
    assert isinstance(opened, speech_engine.OpenedSpeech)
    assert opened.prefix == b"first"
    assert response.closed is False
    assert list(opened.iter_bytes()) == [b"first", b"rest"]
    assert calls[0][1]["json"]["input"] == "Hello"
    assert calls[0][1]["stream"] is True
    opened.close()
    assert response.closed is True


def test_browser_preparation_streams_shared_pcm(monkeypatch, config_state):
    from core import speech as speech_engine
    from web.speech import PCM_CONTENT_TYPE, prepare_speech

    class FakeResponse:
        headers = {"Content-Type": "application/octet-stream"}

        def __init__(self):
            self.closed = False

        def iter_content(self, chunk_size):
            return iter([b"-rest"])

        def close(self):
            self.closed = True

    response = FakeResponse()
    slot = {
        "provider_id": "openrouter",
        "name": "speech-model",
        "response_format": "pcm",
        "audio": {"encoding": "s16le", "sample_rate": 44100, "channels": 1},
    }
    opened = speech_engine.OpenedSpeech(response, slot, "nadine", b"first")
    monkeypatch.setattr("web.speech.speech_engine.open_speech", lambda *_args: opened)
    prepared = prepare_speech("**Hello**")
    assert prepared.content_type == PCM_CONTENT_TYPE
    assert prepared.headers["X-Audio-Sample-Rate"] == "44100"
    assert b"".join(prepared.stream()) == b"first-rest"
    assert response.closed is True


def test_edge_async_audio_is_streamed_without_mpv(monkeypatch):
    import sys
    from web.speech import _edge_stream

    class FakeCommunicate:
        def __init__(self, text, voice):
            self.text = text
            self.voice = voice

        async def stream(self):
            assert self.voice == "test-voice"
            yield {"type": "WordBoundary", "text": "ignored"}
            yield {"type": "audio", "data": self.text.encode()}

    monkeypatch.setitem(sys.modules, "edge_tts", SimpleNamespace(Communicate=FakeCommunicate))
    assert b"".join(_edge_stream(["one", "two"], "test-voice")) == b"onetwo"


def test_speech_endpoint_returns_complete_asset_and_validates_input(client, monkeypatch, tmp_path):
    from web.speech import SpeechAsset

    seen = []
    def render(text):
        seen.append(text)
        path = tmp_path / "reply.mp3"
        path.write_bytes(b"onetwo")
        return SpeechAsset(str(path), "audio/mpeg", 6, {"X-Speech-Provider": "edge-tts"})

    monkeypatch.setattr("web.speech.render_speech_asset", render)
    created = client.post("/api/speech", json={"message": "**Hello**"})
    assert created.status_code == 200
    payload = created.get_json()
    assert payload["size"] == 6
    assert payload["content_type"] == "audio/mpeg"
    assert payload["provider"] == "edge-tts"
    assert "Hello" not in payload["url"]
    response = client.get(payload["url"])
    assert response.status_code == 200
    assert response.content_type == "audio/mpeg"
    assert response.data == b"onetwo"
    assert response.headers["Content-Length"] == "6"
    assert response.headers["X-Speech-Provider"] == "edge-tts"
    response.close()
    assert not (tmp_path / "reply.mp3").exists()
    assert client.get(payload["url"]).status_code == 404
    assert seen == ["**Hello**"]
    assert client.post("/api/speech", json={"message": " "}).status_code == 400
    assert client.post("/api/speech", json={"message": 4}).status_code == 400


def test_shared_slash_catalog_and_composer_controls(client):
    payload = client.get("/api/bootstrap").get_json()
    names = {item["name"] for item in payload["commands"]}
    assert {"agent", "session", "speak", "autolisten", "expand", "plugin", "mcp", "help"} <= names
    assert len(payload["commands"]) == len(names)
    html = client.get("/").get_data(as_text=True)
    assert 'id="attachment-button"' in html
    assert 'id="slash-button"' in html
    assert 'role="listbox"' in html
    assert 'aria-controls="slash-menu"' in html
    app_js = client.get("/static/app.js").get_data(as_text=True)
    assert "#runCommand" in app_js
    assert "#pickAttachments" in app_js
    speech_js = client.get("/static/js/speech.js").get_data(as_text=True)
    assert "response.blob()" in speech_js
    assert "content-length" in speech_js
    assert "Preparing audio" in speech_js
    assert '"playing"' in speech_js


def test_same_device_file_browser_returns_navigable_references_without_copies(app, client):
    root = Path(app.config["DEVICE_ROOT"])
    pictures = root / "Pictures"
    pictures.mkdir()
    photo = pictures / "photo one.jpg"
    photo.write_bytes(b"original-image-bytes")
    (root / "notes.txt").write_text("do not return file contents", encoding="utf-8")

    listing = client.get("/api/files/browse?root=home")
    assert listing.status_code == 200
    payload = listing.get_json()
    assert payload["path"] == str(root)
    assert [item["name"] for item in payload["entries"]] == ["Pictures", "notes.txt"]
    assert "do not return file contents" not in listing.get_data(as_text=True)

    nested = client.get(f"/api/files/browse?root=home&path={pictures}").get_json()
    assert nested["parent"] == str(root)
    assert nested["entries"][0]["type"] == "file"
    selected = client.post("/api/files/pick", json={"paths": [str(photo), str(photo)]})
    assert selected.status_code == 200
    files = selected.get_json()["files"]
    assert len(files) == 1
    assert files[0]["path"] == str(photo)
    assert files[0]["name"] == "photo one.jpg"
    assert files[0]["size"] == len(b"original-image-bytes")
    assert files[0]["mime_type"] == "image/jpeg"
    assert photo.read_bytes() == b"original-image-bytes"
    assert list(root.iterdir()) == [pictures, root / "notes.txt"]

    assert client.get(f"/api/files/browse?root=home&path={root.parent}").status_code == 400
    remote = {"REMOTE_ADDR": "203.0.113.20"}
    assert client.get("/api/files/browse", environ_overrides=remote).status_code == 403
    assert client.post("/api/files/pick", json={"paths": [str(photo)]}, environ_overrides=remote).status_code == 403


def test_attachment_message_preserves_display_and_supplies_model_paths(client, app):
    session = new_session(client)
    references = [{"path": "/home/user/project/demo.py", "name": "demo.py"}]
    response = client.post(
        f"/api/sessions/{session['id']}/messages",
        json={"message": "Review this file", "attachments": references},
    )
    assert response.status_code == 200
    stream = events(response)
    assert stream[0]["message"]["content"] == "Review this file"
    assert stream[0]["message"]["attachments"] == references
    runner = app.config["FAKE_RUNNER"]
    assert "Review this file" in runner.calls[0]["prompt"]
    assert "/home/user/project/demo.py" in runner.calls[0]["prompt"]
    assert "host-accessible path reference" in runner.calls[0]["prompt"]
    stored = app.config["SESSION_STORE"].get_session(session["id"])
    assert stored["messages"][0]["content"] == "Review this file"
    assert stored["messages"][0]["attachments"] == references
    history = app.config["SESSION_STORE"].history(session["id"])
    assert "/home/user/project/demo.py" in history[0]["content"]
    assert "attachments" not in history[0]


def test_attachment_only_message_is_a_real_resumable_turn(client, app):
    session = new_session(client)
    reference = {"path": "/home/user/image.jpg", "name": "image.jpg"}
    response = client.post(
        f"/api/sessions/{session['id']}/messages",
        json={"message": "", "attachments": [reference]},
    )
    assert response.status_code == 200
    stream = events(response)
    assert any(event.get("type") == "message" for event in stream)
    stored = app.config["SESSION_STORE"].get_session(session["id"])
    assert stored["messages"][0]["content"] == ""
    assert stored["messages"][0]["attachments"] == [reference]
    assert stored["title"] == "image.jpg"
    assert stored["message_count"] == 2
    prompt = app.config["FAKE_RUNNER"].calls[0]["prompt"]
    assert isinstance(prompt, list)
    assert "Please inspect" in prompt[0]["text"]
    assert prompt[1] == {"type": "orion_image", "path": "/home/user/image.jpg", "label": "image.jpg"}
    history_content = app.config["SESSION_STORE"].history(session["id"])[0]["content"]
    assert isinstance(history_content, list)
    assert "image.jpg" in history_content[0]["text"]
    assert history_content[1]["type"] == "orion_image"


def test_slash_commands_update_shared_state_without_calling_inference(client, app, config_state):
    session = new_session(client)
    response = client.post(f"/api/sessions/{session['id']}/command", json={"command": "/speak toggle"})
    assert response.status_code == 200
    assert response.get_json()["settings"]["speak"] is True
    assert config_state["tts_enabled"] is True
    assert app.config["FAKE_RUNNER"].calls == []
    stored = app.config["SESSION_STORE"].get_session(session["id"])
    assert [message["content"] for message in stored["messages"]] == [
        "/speak toggle", "Spoken replies is now on.",
    ]
    assert all(message["display_only"] for message in stored["messages"])
    assert app.config["SESSION_STORE"].history(session["id"]) == []

    expanded = client.post(f"/api/sessions/{session['id']}/command", json={"command": "/expand"})
    assert expanded.get_json()["settings"]["show_details"] is True
    agent = client.post(f"/api/sessions/{session['id']}/command", json={"command": "/agent inspect this"})
    assert agent.get_json()["session"]["mode"] == "agent"
    assert agent.get_json()["action"] == {"type": "send", "prompt": "inspect this"}
    assert client.post(f"/api/sessions/{session['id']}/command", json={"command": "/not-a-command"}).status_code == 400


def test_slash_session_new_is_idempotent_and_resume_uses_same_store(client):
    first = new_session(client)
    reused = client.post(f"/api/sessions/{first['id']}/command", json={"command": "/session new"})
    assert reused.status_code == 200
    assert reused.get_json()["session"]["id"] == first["id"]
    client.post(f"/api/sessions/{first['id']}/messages", json={"message": "Persist me"})
    # Turns now run eagerly on a producer thread; wait for this one to
    # drain before running a command (which is correctly busy-guarded).
    import time as _time

    for _ in range(100):
        if first["id"] not in client.get("/api/activity").get_json()["active_sessions"]:
            break
        _time.sleep(0.05)
    fresh = client.post(f"/api/sessions/{first['id']}/command", json={"command": "/session new"})
    second = fresh.get_json()["session"]
    assert second["id"] != first["id"]
    resumed = client.post(f"/api/sessions/{second['id']}/command", json={"command": f"/session resume {first['id']}"})
    assert resumed.status_code == 200
    assert "Persist me" in [message["content"] for message in resumed.get_json()["session"]["messages"]]
    saved = client.post(f"/api/sessions/{first['id']}/command", json={"command": "/session save"})
    assert "already saved" in saved.get_json()["message"]


def test_attachment_validation_and_file_wrapper_contract(client, monkeypatch):
    session = new_session(client)
    bad = client.post(
        f"/api/sessions/{session['id']}/messages",
        json={"message": "x", "attachments": [{"path": "bad\npath"}]},
    )
    assert bad.status_code == 400
    from core import tools as core_tools
    wrapper = core_tools._filepicker_wrapper
    pick_file = wrapper.pick_file

    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=0, stdout='{"text":"/tmp/a.txt"}', stderr="")

    monkeypatch.setattr(wrapper.subprocess, "run", run)
    monkeypatch.setattr(wrapper.sys, "platform", "linux")
    assert pick_file(multiple=True, quiet=True) == [{"path": "/tmp/a.txt", "name": "a.txt"}]
    assert calls[0][0][:2] == ["termux-dialog", "text"]
    assert "-m" in calls[0][0]
    assert "--pick" not in calls[0][0]
    assert calls[0][1]["timeout"] == 120
    assert calls[0][1]["capture_output"] is True




def test_open_speech_preserves_real_chunked_response_iterator(monkeypatch, config_state):
    """Regression: the old prefix loop closed urllib3 after exactly one chunk."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import requests
    from core import speech as speech_engine

    parts = (b"a" * 16384, b"b" * 16384, b"c" * 16384)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for part in parts:
                self.wfile.write(f"{len(part):X}\r\n".encode() + part + b"\r\n")
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()

        def log_message(self, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setattr(
            speech_engine.requests,
            "post",
            lambda *_args, **_kwargs: requests.get(
                f"http://127.0.0.1:{server.server_port}/", stream=True, timeout=5,
            ),
        )
        monkeypatch.setattr(
            speech_engine,
            "_key_runtime",
            lambda: ({"openrouter": ["fake-key"]}, lambda *_args: "fake-key"),
        )
        opened = speech_engine.open_speech("Hello", config_state)
        assert isinstance(opened, speech_engine.OpenedSpeech)
        assert b"".join(opened.iter_bytes()) == b"".join(parts)
        opened.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_cloud_pcm_becomes_a_complete_wav_asset(monkeypatch, config_state, tmp_path):
    import wave
    from core import speech as speech_engine
    from web.speech import render_speech_asset

    class FakeResponse:
        headers = {"Content-Type": "application/octet-stream"}

        def __init__(self):
            self.closed = False

        def iter_content(self, chunk_size):
            return iter([b"\x03\x00\x04\x00"])

        def close(self):
            self.closed = True

    response = FakeResponse()
    slot = {
        "provider_id": "openrouter",
        "name": "speech-model",
        "response_format": "pcm",
        "audio": {"encoding": "s16le", "sample_rate": 44100, "channels": 1},
    }
    opened = speech_engine.OpenedSpeech(response, slot, "nadine", b"\x01\x00\x02\x00")
    monkeypatch.setattr("web.speech.paths.SPEECH_ASSET_DIR", str(tmp_path / "assets"))
    monkeypatch.setattr("web.speech.speech_engine.open_speech", lambda *_args: opened)
    asset = render_speech_asset("**Hello**")
    try:
        assert asset.content_type == "audio/wav"
        assert asset.size == Path(asset.path).stat().st_size
        with wave.open(asset.path, "rb") as source:
            assert source.getnchannels() == 1
            assert source.getsampwidth() == 2
            assert source.getframerate() == 44100
            assert source.getnframes() == 4
            assert source.readframes(4) == b"\x01\x00\x02\x00\x03\x00\x04\x00"
    finally:
        asset.cleanup()
    assert response.closed is True
    assert not Path(asset.path).exists()


def test_remote_upload_cap_references_and_cleanup(client, app, config_state):
    config_state["browser_upload_max_bytes"] = 5
    remote = {"REMOTE_ADDR": "203.0.113.20"}
    created = client.post(
        "/api/files/upload",
        data={"files": (io.BytesIO(b"12345"), "../notes.txt")},
        content_type="multipart/form-data",
        environ_overrides=remote,
    )
    assert created.status_code == 201
    uploaded = created.get_json()["files"][0]
    assert uploaded["name"] == "notes.txt"
    assert uploaded["size"] == 5
    assert uploaded["temporary"] is True
    path = Path(uploaded["path"])
    assert path.read_bytes() == b"12345"
    assert ".." not in path.name

    oversized = client.post(
        "/api/files/upload",
        data={"files": (io.BytesIO(b"123456"), "too-big.txt")},
        content_type="multipart/form-data",
        environ_overrides=remote,
    )
    assert oversized.status_code == 413
    assert list(path.parent.iterdir()) == [path]

    removed = client.delete("/api/files/upload", json={"path": uploaded["path"]}, environ_overrides=remote)
    assert removed.status_code == 200
    assert not path.exists()

    created = client.post(
        "/api/files/upload",
        data={"files": (io.BytesIO(b"abcde"), "context.txt")},
        content_type="multipart/form-data",
        environ_overrides=remote,
    )
    uploaded = created.get_json()["files"][0]
    path = Path(uploaded["path"])
    session = new_session(client)
    sent = client.post(
        f"/api/sessions/{session['id']}/messages",
        json={"message": "Inspect this upload", "attachments": [uploaded]},
    )
    assert sent.status_code == 200
    sent.get_data()
    assert "temporary=true" in app.config["FAKE_RUNNER"].calls[0]["prompt"]
    assert client.delete("/api/files/upload", json={"path": uploaded["path"]}, environ_overrides=remote).status_code == 409
    assert client.delete(f"/api/sessions/{session['id']}").status_code == 204
    assert not path.exists()

    config_state["browser_upload_max_bytes"] = 0
    disabled = client.post(
        "/api/files/upload",
        data={"files": (io.BytesIO(b"x"), "disabled.txt")},
        content_type="multipart/form-data",
        environ_overrides=remote,
    )
    assert disabled.status_code == 403


def test_uploadcap_and_display_settings_are_shared(client, config_state):
    session = new_session(client)
    changed = client.post(
        f"/api/sessions/{session['id']}/command", json={"command": "/uploadcap 1KB"},
    )
    assert changed.status_code == 200
    assert changed.get_json()["settings"]["upload_cap_bytes"] == 1024
    assert config_state["browser_upload_max_bytes"] == 1024
    status = client.post(
        f"/api/sessions/{session['id']}/command", json={"command": "/cap status"},
    )
    assert "1 KB" in status.get_json()["message"]

    expanded = client.patch("/api/settings", json={"show_details": True})
    assert expanded.get_json()["settings"]["show_details"] is True
    assert config_state["show_details"] is True
    # Simulate the terminal writer; an already-open browser polls this endpoint.
    from core import display_state
    display_state.set_expanded(False)
    assert client.get("/api/settings").get_json()["settings"]["show_details"] is False


def test_remote_attachment_policy_and_slash_menu_placement(client):
    local = client.get("/api/bootstrap").get_json()
    assert local["attachments"]["remote"] is False
    remote = client.get(
        "/api/bootstrap", environ_overrides={"REMOTE_ADDR": "203.0.113.20"},
    ).get_json()
    assert remote["attachments"]["remote"] is True
    assert local["attachments"]["same_device"] is True
    assert local["attachments"]["picker"] == "device"
    assert remote["attachments"]["picker"] == "upload"
    assert "uploadcap" in {item["name"] for item in remote["commands"]}

    html = client.get("/").get_data(as_text=True)
    composer_end = html.index("</form>", html.index('id="composer"'))
    menu = html.index('<div class="slash-menu" id="slash-menu"')
    assert menu > composer_end
    assert 'id="remote-file-input"' in html
    assert 'id="device-file-list"' in html
    assert 'id="attachment-paths"' not in html
    assert "Add file references" not in html
    styles = client.get("/static/styles.css").get_data(as_text=True)
    selected = styles.split(".slash-option[aria-selected=", 1)[1].split("}", 1)[0]
    assert "border-left" not in selected
    assert "background: var(--surface-inset)" in selected


def test_speech_settings_and_management_commands_use_shared_managers(client, config_state, monkeypatch):
    route = "openrouter/heygen/heygen-voice-1-turbo:free"
    saved = client.patch("/api/settings", json={"speech": {
        "model": route, "voice": "meredith", "edge_voice": "en-GB-SoniaNeural",
    }})
    assert saved.status_code == 200
    assert config_state["speech_model"] == route
    assert config_state["speech_voices"][route] == "meredith"
    assert config_state["edge_tts_voice"] == "en-GB-SoniaNeural"
    edge = client.patch("/api/settings", json={"speech": {
        "model": "edge-tts", "voice": "", "edge_voice": "en-US-AndrewNeural",
    }})
    assert edge.status_code == 200
    assert config_state["speech_provider"] == "edge-tts"

    from core import tools as core_tools
    calls = []
    monkeypatch.setattr(core_tools, "manage_plugin", lambda **kwargs: calls.append(("plugin", kwargs)) or "Plugin status")
    monkeypatch.setattr(core_tools, "manage_mcp", lambda **kwargs: calls.append(("mcp", kwargs)) or "MCP status")
    session = new_session(client)
    plugin = client.post(f"/api/sessions/{session['id']}/command", json={"command": "/plugin status gmail"})
    mcp = client.post(f"/api/sessions/{session['id']}/command", json={"command": "/mcp status local"})
    assert plugin.get_json()["message"] == "Plugin status"
    assert mcp.get_json()["message"] == "MCP status"
    assert calls == [
        ("plugin", {"action": "status", "plugin": "gmail", "code": ""}),
        ("mcp", {"action": "status", "server": "local"}),
    ]


def test_agent_auto_runner_is_shared(monkeypatch):
    import sys
    from core.agent_auto import run_agent_steps

    answers = iter(["VERIFIED", "No pending tasks"])
    runtime = SimpleNamespace(run_agent_step=lambda voice: next(answers))
    monkeypatch.setitem(sys.modules, "llm_client", runtime)
    seen = []
    results = run_agent_steps(voice=False, on_result=seen.append)
    assert results == ["VERIFIED", "No pending tasks"]
    assert seen == results



def test_activity_and_cancel_suppress_a_queued_reply(client, app, monkeypatch):
    # Turns now start eagerly on their own producer thread (so a reload
    # cannot lose a reply), which means an instant runner can finish
    # before this assertion runs.  Gate the runner so the queued state
    # is observable deterministically, exactly as a real provider behaves.
    import threading

    gate = threading.Event()
    calls = []

    class GatedRunner(FakeRunner):
        def stream(self, prompt, history, mode):
            calls.append({"prompt": prompt, "history": history, "mode": mode})
            assert gate.wait(5)
            yield {"type": "status", "status": "thinking"}
            yield {"type": "reply", "content": "should be suppressed",
                   "metadata": {"state": "complete"}}

    gated = GatedRunner()
    monkeypatch.setattr(app.config["CHAT_RUNNER"], "stream", gated.stream)
    session = new_session(client)
    response = client.post(
        f"/api/sessions/{session['id']}/messages",
        json={"message": "Cancel before inference"},
        buffered=False,
    )
    activity = client.get("/api/activity")
    assert activity.status_code == 200
    assert activity.get_json()["active_sessions"] == [session["id"]]
    assert activity.get_json()["active"][0]["cancelling"] is False

    cancelled = client.post(f"/api/sessions/{session['id']}/cancel", json={})
    assert cancelled.status_code == 202
    assert cancelled.get_json()["status"] == "stopping"
    assert cancelled.get_json()["message"]["role"] == "status"
    assert cancelled.get_json()["message"]["content"] == "Stopped by user"
    gate.set()  # let any queued producer observe the cancel boundary
    streamed = events(response)
    assert [event["type"] for event in streamed] == ["status", "cancelled"]
    assert streamed[-1]["message"]["content"] == "Stopped by user"
    # The eager producer may have entered the gated runner before the
    # cancel landed; its late reply must be suppressed either way.
    assert [m["role"] for m in app.config["SESSION_STORE"].get_session(session["id"])["messages"]] == ["user", "status"]
    response.close()

    assert client.get("/api/activity").get_json()["active_sessions"] == []
    stored = app.config["SESSION_STORE"].get_session(session["id"])
    assert [message["role"] for message in stored["messages"]] == ["user", "status"]
    assert stored["messages"][-1]["content"] == "Stopped by user"
    assert [message["role"] for message in app.config["SESSION_STORE"].history(session["id"])] == ["user"]
    assert client.post(f"/api/sessions/{session['id']}/cancel", json={}).status_code == 409


def test_cancellation_persists_one_stop_and_discards_a_late_provider_reply(client, app):
    import threading

    started = threading.Event()
    release = threading.Event()

    class LateRunner:
        def stream(self, prompt, history, mode):
            started.set()
            yield {"type": "status", "status": "thinking"}
            assert release.wait(5)
            yield {"type": "reply", "content": "late answer", "metadata": {}}

    app.config["CHAT_RUNNER"] = LateRunner()
    session = new_session(client)
    response = client.post(
        f"/api/sessions/{session['id']}/messages",
        json={"message": "Wait for the provider"},
        buffered=False,
    )
    iterator = iter(response.response)
    chunks = [next(iterator), next(iterator)]
    assert started.is_set()
    cancelled = client.post(f"/api/sessions/{session['id']}/cancel", json={})
    assert cancelled.status_code == 202
    release.set()
    chunks.extend(iterator)
    response.close()
    streamed = [
        json.loads("\n".join(line[5:].strip() for line in block.splitlines() if line.startswith("data:")))
        for block in b"".join(chunks).decode("utf-8").strip().split("\n\n")
        if any(line.startswith("data:") for line in block.splitlines())
    ]
    assert [event["type"] for event in streamed] == ["status", "status", "cancelled"]
    messages = app.config["SESSION_STORE"].get_session(session["id"])["messages"]
    assert [message["role"] for message in messages] == ["user", "status"]
    assert [message["content"] for message in messages].count("Stopped by user") == 1
    assert all(message["content"] != "late answer" for message in messages)



def test_chat_runner_cancellation_never_emits_a_late_reply():
    import threading

    cancel = threading.Event()
    client = SimpleNamespace(
        ask_ai=lambda prompt, history, voice: cancel.set() or "late answer",
        ask_agent=lambda prompt, history, voice: "unused",
        get_last_response_metadata=lambda: {"state": "complete"},
    )
    runner = ChatRunner()
    runner._client = client
    streamed = list(runner.stream("question", [], "chat", cancel_event=cancel))
    assert streamed[-1] == {"type": "cancelled", "status": "stopped"}
    assert all(event.get("type") != "reply" for event in streamed)
    assert not runner._lock.locked()


def test_chat_runner_cancels_while_waiting_for_the_shared_lock():
    import threading

    runner = ChatRunner()
    runner._lock.acquire()
    cancel = threading.Event()
    try:
        streamed = runner.stream("queued", [], "chat", cancel_event=cancel)
        assert next(streamed) == {"type": "status", "status": "queued"}
        cancel.set()
        assert next(streamed) == {"type": "cancelled", "status": "stopped"}
        with pytest.raises(StopIteration):
            next(streamed)
    finally:
        runner._lock.release()


def test_activity_summaries_identify_the_latest_assistant_reply(client):
    session = new_session(client)
    response = client.post(
        f"/api/sessions/{session['id']}/messages", json={"message": "Hello"}
    )
    response.get_data()
    summary = next(
        item for item in client.get("/api/activity").get_json()["sessions"]
        if item["id"] == session["id"]
    )
    assert summary["last_message_role"] == "assistant"
    assert summary["last_message_id"] == 2
    assert "reasoning_details" not in summary
    assert "working_trace" not in summary


def test_activity_session_and_atom_static_contract(client):
    html = client.get("/").get_data(as_text=True)
    assert 'id="i-stop"' in html
    assert 'id="sidebar-atom"' in html
    empty_atom = html.index('id="empty-atom"')
    heading = html.index("<h2>How can I help?</h2>")
    assert empty_atom < heading

    styles = client.get("/static/styles.css").get_data(as_text=True)
    assert ".session-item::before" not in styles
    assert ".session-item[data-unread=\"true\"]" in styles
    assert ".session-spinner" in styles
    assert "margin-inline-start: auto" in styles
    assert "bottom: calc(100% - 4px)" in styles
    assert "top: max(12px, env(safe-area-inset-top)); left: 12px" in styles

    app_js = client.get("/static/app.js").get_data(as_text=True)
    assert "#cancelCurrentMessage" in app_js
    assert 'send.querySelector("use").setAttribute("href", generating ? "#i-stop" : "#i-send")' in app_js
    assert "setTimeout(() => notification.close(), 8000)" in app_js
    assert 'matches(":popover-open")' in app_js


def test_session_library_page_contract(client):
    """Clicking 'Session library' routes to a dedicated /sessions page where
    every session can be renamed or deleted; the sidebar list itself stays
    open-only.  Direct GET /sessions serves the same app shell."""
    html = client.get("/").get_data(as_text=True)
    assert 'id="session-library-toggle"' in html
    assert 'id="session-library-page"' in html
    assert 'id="library-session-list"' in html
    assert 'id="delete-description"' in html
    # The toggle is a route into the page, not an inline list toggle.
    assert 'aria-controls="session-library-page"' in html
    assert 'aria-expanded' not in html.split('id="session-library-toggle"')[1].split(">")[0]

    library = client.get("/sessions")
    assert library.status_code == 200
    assert 'id="session-library-page"' in library.get_data(as_text=True)

    components = client.get("/static/js/components.js").get_data(as_text=True)
    assert 'session-open' in components
    # Manageable rows (library page only) carry quiet icon actions — pencil
    # rename, semi-red trash delete — next to the open button, with the
    # labels in aria-label. Nothing nested.
    assert 'manageable' in components
    assert 'iconButton("edit"' in components
    assert 'iconButton("trash"' in components
    assert 'session-action session-rename' in components
    assert 'session-action session-delete' in components
    assert 'dataset.action = "rename"' in components
    assert 'dataset.action = "delete"' in components
    assert 'node("button", "session-item")' not in components

    # Multi-select starts with a long press, not a visible Select button;
    # every row then exposes a check mark and body-click toggle.
    assert 'id="library-select-button"' not in html
    assert 'id="library-select-bar"' in html
    assert 'id="library-select-count"' in html
    assert 'id="library-delete-selected"' in html
    assert 'id="library-select-cancel"' in html
    assert 'session-select-mark' in components
    assert 'dataset.selecting' in components
    assert 'aria-pressed' in components
    assert 'selectionIds' in components

    app_js = client.get("/static/app.js").get_data(as_text=True)
    assert "#openLibrary" in app_js
    assert "#renderLibrary" in app_js
    assert '"/sessions"' in app_js
    assert "#openRename(sessionId" in app_js
    assert "#confirmDelete(target" in app_js
    assert "#pendingRenameId" in app_js
    # Bulk delete goes through one path, single or many.
    assert "#deleteSessions(" in app_js
    assert "Promise.allSettled" in app_js
    assert "#enterLibrarySelect" in app_js
    assert "#exitLibrarySelect" in app_js
    assert "#toggleLibrarySelect" in app_js
    assert 'action === "toggle"' in app_js
    assert "LIBRARY_LONG_PRESS_MS = 500" in app_js
    assert "LIBRARY_DRAG_THRESHOLD" in app_js
    assert '#libraryPointerDown(event)' in app_js
    assert '#libraryPointerMove(event)' in app_js
    assert '#selectLibraryAt(gesture, event.clientX, event.clientY)' in app_js
    assert 'document.elementFromPoint(x, y)' in app_js
    assert 'this.#libraryClickSuppressed' in app_js
    assert 'event.key !== " " || !(event.ctrlKey || event.metaKey)' in app_js
    # Sidebar click handler must NOT route rename/delete anymore.
    sidebar_block = app_js.split('el["session-list"]', 1)[1].split("});", 1)[0]
    assert "rename" not in sidebar_block
    assert "delete" not in sidebar_block
    assert "toggle" not in sidebar_block

    styles = client.get("/static/styles.css").get_data(as_text=True)
    assert ".session-open" in styles
    assert ".session-library-page" in styles
    assert ".library-session-list" in styles
    assert "--danger" in styles
    assert ".session-select-mark" in styles
    assert '.session-item[data-selecting="true"] .session-open' in styles
    assert ".library-select-bar" in styles
    assert ".session-action.session-delete" in styles
    assert '.library-session-list[data-selecting="true"] .session-open' in styles
    assert ".danger-button { border: 1px solid var(--danger); background: var(--danger);" in styles
    assert ".library-select-button" not in styles


def test_session_open_loading_state_contract(client):
    """Opening a saved session shows the atom loading state at click time:
    the transcript is swapped for the moving atom + label while the
    history fetch is in flight, and restored in the finally block."""
    html = client.get("/").get_data(as_text=True)
    assert 'id="session-open-loading"' in html
    assert 'id="session-loading-label"' in html
    assert 'class="atom-logo session-loading-atom"' in html
    assert 'role="status"' in html.split('id="session-open-loading"')[1].split(">")[0]

    app_js = client.get("/static/app.js").get_data(as_text=True)
    assert "#showSessionLoading(sessionId)" in app_js
    assert "#hideSessionLoading(revision)" in app_js
    assert '#openingRevision' in app_js
    assert 'this.#elements["session-open-loading"].hidden = false' in app_js
    assert 'this.#elements.transcript.hidden = true' in app_js
    assert 'Loading ${title}…' in app_js
    assert 'setAttribute("aria-busy", "true")' in app_js
    # Shown before the await; hidden in finally so errors also restore.
    show_at = app_js.index("const loadingRevision = provided ? null : this.#showSessionLoading(sessionId);")
    await_at = app_js.index("await api(`/api/sessions/${encodeURIComponent(sessionId)}`)", show_at)
    hide_at = app_js.index("this.#hideSessionLoading(loadingRevision);", await_at)
    assert show_at < await_at < hide_at
    assert "finally {" in app_js[await_at:hide_at + 60]
    # A WebSocket activity pass can arrive while the detail fetch is gated.
    # It must neither render the previous chat's title over the loading title
    # nor rebuild the sidebar without its opening spinner/aria-busy state.
    activity = app_js.split("async #applyActivity", 1)[1].split(
        "async #refreshSessionAfterActivity", 1,
    )[0]
    assert "const sessionOpening = Boolean(this.#openingSessionId" in activity
    assert "if (!sessionOpening) this.#renderHeader();" in activity
    render_sessions = app_js.split("  #renderSessions() {", 1)[1].split(
        "  #updateSession(", 1,
    )[0]
    assert (
        'if (this.#openingSessionId && !this.#elements["session-open-loading"]?.hidden) {\n'
        "      this.#renderOpeningSessionRow(this.#openingSessionId);"
    ) in render_sessions

    styles = client.get("/static/styles.css").get_data(as_text=True)
    assert ".session-open-loading" in styles
    assert ".session-loading-label" in styles
    assert ".session-item[data-opening=\"true\"]" in styles
    assert ".app-shell .session-open-loading .atom-orbit-a" in styles


def test_boot_atom_paints_the_session_page_on_a_deep_link(client, app):
    """A saved-chat deep link must render the session page from first paint:
    the atom loading state (with the real session title) + loading header,
    never the new-chat empty state that used to flash before the app
    jumped into the session. app.js also paints the same atom pre-bootstrap
    when the boot target is knowable client-side (resume hint)."""
    created = client.post("/api/sessions", json={"mode": "chat"}).get_json()["session"]
    session_id = created["id"]
    patch = client.patch(f"/api/sessions/{session_id}", json={"title": "Boot atom chat"})
    assert patch.status_code in (200, 204)

    html = client.get(f"/sessions/{session_id}/").get_data(as_text=True)
    assert 'data-boot-title="Boot atom chat"' in html
    loading = html.split('id="session-open-loading"', 1)[1]
    assert "hidden" not in loading[:80]
    assert "Loading Boot atom chat…" in html
    assert '<section class="empty-state" id="empty-state" hidden>' in html
    assert "session-skeleton" not in html
    assert 'class="sk-row' not in html

    home = client.get("/").get_data(as_text=True)
    assert '<section class="empty-state" id="empty-state">' in home
    home_loading = home.split('id="session-open-loading"', 1)[1]
    assert "hidden" in home_loading[:80]
    assert "session-skeleton" not in home

    app_js = client.get("/static/app.js").get_data(as_text=True)
    for marker in (
        "#beginBootSession(sessionId)",
        "let bootTarget = deepLinkSession || null;",
        "Boolean(bootTarget)",
        "this.bootLoading = true;",
        "this.#showSessionLoading(sessionId);",
        "if (bootHint) this.#beginBootSession(bootHint);",
        "this.dataset.bootTitle",
    ):
        assert marker in app_js, marker
    assert "bootSkeleton" not in app_js
    assert "session-skeleton" not in app_js
    assert "quiet = false" in app_js.split("#newConversation(focus = true, updateHistory = false")[1][:40]

    styles = client.get("/static/styles.css").get_data(as_text=True)
    for marker in (".session-open-loading", ".session-loading-atom", ".session-loading-label"):
        assert marker in styles, marker
    assert ".session-skeleton" not in styles
    assert "sk-pulse" not in styles


def test_draft_commands_do_not_create_a_session_record(client, app):
    store = app.config["SESSION_STORE"]
    assert store.list_sessions() == []
    expanded = client.post("/api/commands", json={"command": "/expand"})
    assert expanded.status_code == 200
    assert expanded.get_json()["settings"]["show_details"] is True
    assert store.list_sessions() == []

    fresh = client.post("/api/commands", json={"command": "/session new"})
    assert fresh.get_json()["action"] == {"type": "draft"}
    assert "Nothing is saved" in fresh.get_json()["message"]
    draft = client.post("/api/commands", json={"command": "/session draft"})
    assert "No session file" in draft.get_json()["message"]
    agent = client.post("/api/commands", json={"command": "/agent inspect this"})
    assert agent.get_json()["action"] == {
        "type": "send", "prompt": "inspect this", "mode": "agent",
    }
    assert "session" not in agent.get_json()
    assert store.list_sessions() == []


def test_image_attachments_use_shared_vision_and_cloud_eye_paths(client, app, monkeypatch):
    from core import llm_client

    image = Path(app.config["DEVICE_ROOT"]) / "pixel.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    reference = client.post("/api/files/pick", json={"paths": [str(image)]}).get_json()["files"][0]
    session = new_session(client)
    response = client.post(
        f"/api/sessions/{session['id']}/messages",
        json={"message": "What is in this picture?", "attachments": [reference]},
    )
    assert response.status_code == 200
    response.get_data()

    current = app.config["FAKE_RUNNER"].calls[0]["prompt"]
    assert isinstance(current, list)
    assert current[1] == {"type": "orion_image", "path": str(image), "label": "pixel.png"}
    history_content = app.config["SESSION_STORE"].history(session["id"])[0]["content"]
    assert history_content == current

    vision = llm_client._sanitize_multimodal_content(
        history_content, "google", "gemini-3.5-flash",
    )
    assert any(part.get("type") == "orion_image" for part in vision)
    wire = llm_client._prepare_messages_for_wire(
        [{"role": "user", "content": vision}], "google", "gemini-3.5-flash",
    )
    image_part = next(part for part in wire[0]["content"] if part.get("type") == "image_url")
    assert image_part["image_url"]["url"].startswith("data:image/png;base64,")

    monkeypatch.setattr(llm_client, "_vision", SimpleNamespace(
        available=lambda: True,
        describe_image=lambda image: "a small test image",
    ))
    text_only = llm_client._sanitize_multimodal_content(
        history_content, "groq", "openai/gpt-oss-120b",
    )
    assert isinstance(text_only, str)
    assert "a small test image" in text_only
    assert "Moondream" in text_only
    assert "What is in this picture?" in text_only


def test_lazy_draft_header_atom_and_picker_static_contract(client):
    html = client.get("/").get_data(as_text=True)
    assert 'id="i-stopped"' in html
    assert 'id="i-folder"' in html
    assert 'id="attachment-form"' not in html
    assert 'id="attachment-paths"' not in html
    app_js = client.get("/static/app.js").get_data(as_text=True)
    assert "#ensureSession" in app_js
    assert 'payload.command_session' in app_js
    assert 'this.#newConversation(false);' in app_js
    assert "return false;" in app_js
    assert "#applySidebarPreference" in app_js
    assert "#onConversationScroll" in app_js
    assert 'termux-dialog' not in app_js
    styles = client.get("/static/styles.css").get_data(as_text=True)
    assert '.app-shell .empty-atom .atom-orbit-a' in styles
    assert '.app-shell[data-header-hidden="true"] .topbar' in styles
    assert '.device-file-entry[aria-pressed="true"]' in styles
    assert '.stopped-status' in styles


def test_expired_unreferenced_uploads_are_reaped_but_session_files_survive(client, app):
    from web.attachments import UPLOAD_TTL_SECONDS

    upload_root = Path(app.config["SESSION_STORE"].sessions_dir).parent / "remote-uploads"
    upload_root.mkdir()
    expired = upload_root / "expired.bin"
    referenced = upload_root / "referenced.bin"
    recent = upload_root / "recent.bin"
    for path in (expired, referenced, recent):
        path.write_bytes(b"x")
    session = new_session(client)
    app.config["SESSION_STORE"].add_message(
        session["id"], "user", "Keep this",
        attachments=[{"path": str(referenced), "name": "referenced.bin", "temporary": True}],
    )
    old = 1_600_000_000
    assert old < __import__("time").time() - UPLOAD_TTL_SECONDS
    os.utime(expired, (old, old))
    os.utime(referenced, (old, old))

    app.config["LAST_UPLOAD_CLEANUP"] = 0.0
    assert client.get("/api/activity").status_code == 200
    assert not expired.exists()
    assert referenced.exists()
    assert recent.exists()


def test_forwarded_client_ip_is_ignored_unless_proxy_trust_is_explicit(tmp_path):
    remote = {"REMOTE_ADDR": "203.0.113.20"}
    spoofed = create_app(
        {"TESTING": True},
        session_store=SessionStore(sessions_dir=str(tmp_path / "default-logs")),
        runner=FakeRunner(),
    )
    default_client = spoofed.test_client()
    payload = default_client.get(
        "/api/bootstrap", environ_overrides=remote,
        headers={"X-Forwarded-For": "127.0.0.1"},
    ).get_json()
    assert payload["attachments"]["remote"] is True

    proxied = create_app(
        {"TESTING": True},
        session_store=SessionStore(sessions_dir=str(tmp_path / "proxy-logs")),
        runner=FakeRunner(),
        trust_proxy=True,
    )
    proxy_client = proxied.test_client()
    payload = proxy_client.get(
        "/api/bootstrap",
        environ_overrides={"REMOTE_ADDR": "127.0.0.1"},
        headers={"X-Forwarded-For": "203.0.113.20"},
    ).get_json()
    assert payload["attachments"]["remote"] is True
    assert proxy_client.get(
        "/api/files/browse",
        environ_overrides={"REMOTE_ADDR": "127.0.0.1"},
        headers={"X-Forwarded-For": "203.0.113.20"},
    ).status_code == 403


def test_oversized_vision_image_uses_eye_or_reports_explicit_reason(app, monkeypatch):
    from core import llm_client

    image = Path(app.config["DEVICE_ROOT"]) / "large.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 900_000)
    content = [
        {"type": "text", "text": "Inspect this"},
        {"type": "orion_image", "path": str(image), "label": "large.png"},
    ]
    monkeypatch.setattr(llm_client, "_vision", SimpleNamespace(
        available=lambda: True,
        describe_image=lambda image: "large-image-description",
    ))
    wire = llm_client._prepare_messages_for_wire(
        [{"role": "user", "content": content}], "google", "gemini-3.5-flash",
    )
    fallback = wire[0]["content"][1]["text"]
    assert "large-image-description" in fallback
    assert "cloud vision model was used instead" in fallback
    assert "exceeds the 900000-byte inline limit" in fallback

    monkeypatch.setattr(llm_client, "_vision", SimpleNamespace(
        available=lambda: False,
        describe_image=lambda image: "",
    ))
    wire = llm_client._prepare_messages_for_wire(
        [{"role": "user", "content": content}], "google", "gemini-3.5-flash",
    )
    warning = wire[0]["content"][1]["text"]
    assert "image not sent" in warning
    assert "exceeds the 900000-byte inline limit" in warning


def test_sitemap_xml_lists_public_pages_without_auth(tmp_path):
    app = create_app(
        {"TESTING": True},
        session_store=SessionStore(str(tmp_path / "sitemap.sqlite3"), sessions_dir=str(tmp_path / "logs")),
        runner=FakeRunner(),
        access_token="test-access-token",
    )
    anonymous = app.test_client()
    response = anonymous.get("/sitemap.xml")
    assert response.status_code == 200
    assert response.content_type.startswith("application/xml")
    body = response.get_data(as_text=True)
    assert body.startswith('<?xml version="1.0" encoding="UTF-8"?>')
    root = ET.fromstring(response.get_data())
    namespace = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
    locations = [loc.text for loc in root.findall(f"{namespace}url/{namespace}loc")]
    assert locations == ["http://localhost/", "http://localhost/expand", "http://localhost/sessions"]
    # The sitemap itself stays readable without the token while the app pages do not.
    assert anonymous.get("/").status_code == 401
    assert anonymous.get("/expand").status_code == 401


def test_sitemap_xml_escapes_host_url(tmp_path):
    app = create_app(
        {"TESTING": True},
        session_store=SessionStore(str(tmp_path / "sitemap-escape.sqlite3"), sessions_dir=str(tmp_path / "logs")),
        runner=FakeRunner(),
    )
    client = app.test_client()
    response = client.get(
        "/sitemap.xml",
        environ_overrides={"HTTP_HOST": "example.org:8443", "wsgi.url_scheme": "https"},
    )
    body = response.get_data(as_text=True)
    assert "<loc>https://example.org:8443/</loc>" in body
    assert "<loc>https://example.org:8443/expand</loc>" in body
    ET.fromstring(response.get_data())
