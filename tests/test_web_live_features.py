"""Focused tests for remote picking, live state, and sandboxed HTML previews."""
from __future__ import annotations

import json
import threading
import time
import re

from bs4 import BeautifulSoup
import pytest

from web.live import LiveBroker
from web.rendering import LIVE_NONCE_PLACEHOLDER, render_markdown_html
from web.server import ChatRunner, _same_origin_request, create_app
from web.sessions import SessionStore


@pytest.fixture()
def app(tmp_path, monkeypatch):
    data = {
        "tts_enabled": False,
        "autolisten": False,
        "notify": True,
        "show_details": False,
        "autonomous": False,
        "browser_upload_max_bytes": 2 * 1024 * 1024,
    }
    monkeypatch.setattr("web.server.display_state.configure", lambda *a, **k: None)
    monkeypatch.setattr("web.server.display_state.is_expanded", lambda: False)
    monkeypatch.setattr("web.server.app_config.load_config", lambda: dict(data))
    monkeypatch.setattr("web.server.app_config.save_config", lambda **updates: {**data, **updates})
    store = SessionStore(sessions_dir=str(tmp_path / "logs"))
    application = create_app({"TESTING": True}, session_store=store)
    application.config["DEVICE_FILE_ROOTS"] = [
        {"id": "home", "name": "Termux home", "path": str(tmp_path)},
        {"id": "storage", "name": "Shared device storage", "path": str(tmp_path)},
    ]
    return application


def test_remote_storage_chooser_has_visible_client_upload(app):
    client = app.test_client()
    response = client.get(
        "/api/bootstrap",
        environ_overrides={"REMOTE_ADDR": "192.0.2.44"},
    )
    payload = response.get_json()
    assert payload["attachments"]["remote"] is True
    assert [item["name"] for item in payload["host_storage"]] == [
        "Termux home", "Shared device storage",
    ]
    html = client.get("/").get_data(as_text=True)
    assert 'id="remote-file-input" type="file" multiple>' in html
    assert 'id="remote-file-input" type="file" multiple hidden' not in html
    assert 'id="attachment-upload"' in html
    assert "Upload to Termux" in html
    assert 'id="attachment-root"' in html
    app_js = client.get("/static/app.js").get_data(as_text=True)
    assert "This device (upload)" in app_js
    assert "(open Orion on the host)" in app_js
    assert "setTimeout(() => dismiss(), 2500)" in app_js
    assert "Dismiss notification" in app_js
    assert 'api("/api/live")' not in app_js
    assert 'event.animationName === "toast-exit"' in app_js
    assert "setInterval(() => this.#syncSharedSettings(), 2000)" not in app_js
    assert "setInterval(() => this.#syncActivity(), 1200)" not in app_js


def test_motion_refinements_keep_accessible_fallbacks(app):
    client = app.test_client()
    styles = client.get("/static/styles.css").get_data(as_text=True)
    app_js = client.get("/static/app.js").get_data(as_text=True)
    assert "--motion-fast: 140ms" in styles
    assert "--motion-drawer: 240ms" in styles
    assert "--radius-toast: 18px" in styles
    assert "@keyframes toast-enter" in styles
    assert "@keyframes toast-exit" in styles
    assert '.toast[data-leaving="true"]' in styles
    assert ".app-shell[data-sidebar-open=\"false\"] .sidebar { display: none; }" not in styles
    assert "transition: all" not in styles
    assert "targetAtom.animate" not in app_js
    assert "sourceAtom" not in app_js
    assert "sidebar.style.transition" not in app_js
    assert '@media (prefers-reduced-motion: reduce)' in styles
    assert '.app-shell[data-sidebar-open="true"] .sidebar { position: relative;' in styles
    assert '.auth-atom .atom-orbit { animation: none !important; }' in styles
    assert 'getComputedStyle(toast).animationDuration' in app_js
    assert 'setTimeout(finish, 240)' not in app_js
    assert "grid-template-rows var(--motion-drawer)" in styles
    assert "grid-template-rows: auto auto 49px" in styles
    assert "view-transition" not in styles
    assert "startViewTransition" not in app_js
    assert "#composerTransition" not in app_js
    assert "@starting-style" in styles
    assert "transition-behavior: allow-discrete" in styles
    assert ".settings-panel:popover-open, dialog[open]" in styles
    assert "transform: scale(0)" in styles
    assert "transform: translateY(100%)" in styles
    assert "transform: translateY(-100%)" not in styles
    assert 'closedby="any"' in client.get("/").get_data(as_text=True)


def test_help_command_is_a_persistent_python_rendered_chat_exchange(app):
    client = app.test_client()
    session = client.post("/api/sessions", json={}).get_json()["session"]
    response = client.post(f"/api/sessions/{session['id']}/command", json={"command": "/help"})
    assert response.status_code == 200
    payload = response.get_json()
    assert [message["role"] for message in payload["command_messages"]] == ["user", "assistant"]
    assert payload["command_messages"][0]["content"] == "/help"
    assert payload["command_messages"][1]["content"] == payload["message"]
    assert payload["command_messages"][1]["content_html"].startswith("<p>")
    assert "<br>" in payload["command_messages"][1]["content_html"]
    assert all(message["display_only"] for message in payload["command_messages"])
    assert payload["command_session"]["messages"] == payload["command_messages"]
    assert payload["command_session"]["last_message_display_only"] is True
    store = app.config["SESSION_STORE"]
    assert store.history(session["id"]) == []
    assert client.get(f"/api/sessions/{session['id']}").get_json()["session"]["messages"] == payload["command_messages"]


def test_live_http_fallback_contains_both_channels(app):
    session = app.config["SESSION_STORE"].create_session()
    response = app.test_client().get("/api/live")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["settings"]["upload_cap_bytes"] == 2 * 1024 * 1024
    assert payload["activity"]["active_sessions"] == []
    assert payload["activity"]["sessions"][0]["id"] == session["id"]


def test_live_fingerprint_tracks_shared_json_changes(app):
    store = app.config["SESSION_STORE"]
    initial = store.live_fingerprint()
    session = store.create_session()
    created = store.live_fingerprint()
    assert created != initial
    store.add_message(session["id"], "user", "Terminal edit")
    assert store.live_fingerprint() != created


def test_html_live_is_an_opaque_sandbox_and_normal_html_stays_code():
    html = render_markdown_html(
        "Before\n\n```html-live\n<button id=\"go\">Go</button>\n"
        "<script>document.getElementById('go').textContent = 'Done'</script>\n```\n\n"
        "```html\n<script>displayOnly()</script>\n```"
    )
    assert html.count("<iframe") == 1
    assert 'sandbox="allow-scripts allow-forms allow-modals"' in html
    assert "allow-same-origin" not in html
    assert "allow-popups" not in html
    assert "allow-top-navigation" not in html
    assert "data-live-doc=" in html
    assert '<code class="language-html">' in html
    document = BeautifulSoup(html, "html.parser").iframe["data-live-doc"]
    nested = BeautifulSoup(document, "html.parser")
    csp = nested.find("meta", attrs={"http-equiv": "Content-Security-Policy"})["content"]
    assert LIVE_NONCE_PLACEHOLDER in document
    assert "connect-src 'none'" in csp
    assert "form-action 'none'" in csp
    assert "default-src 'none'" in csp
    assert "--primary" in document and "--secondary" in document
    assert "document.getElementById('go').textContent = 'Done'" in document


def test_raw_html_and_oversized_live_blocks_cannot_execute():
    raw = render_markdown_html("<img src=x onerror=alert(1)>")
    assert "<img" not in raw
    oversized = render_markdown_html("```html-live\n" + ("x" * (64 * 1024 + 1)) + "\n```")
    assert "<iframe" not in oversized
    assert 'data-live-limit="64 KB"' in oversized
    assert '<code class="language-html-live">' in oversized


def test_terminal_keeps_html_live_as_a_boxed_code_block():
    from core.renderer import render_markdown_terminal

    rendered = render_markdown_terminal(
        "```html-live\n<somepage>Hello</somepage>\n```",
        highlight_code_blocks=False,
    )
    assert "html-live" in rendered
    assert "<somepage>Hello</somepage>" in rendered
    assert "╭── html-live" in re.sub(r"\x1b\[[0-9;]*m", "", rendered)


class _InferenceClient:
    def __init__(self):
        self.calls = []

    def ask_ai(self, prompt, history, voice):
        self.calls.append(("chat", history, voice))
        return "answer"

    def ask_agent(self, prompt, history, voice):
        self.calls.append(("agent", history, voice))
        return "agent answer"

    def get_last_response_metadata(self):
        return {}


@pytest.mark.parametrize("mode", ["chat", "agent"])
def test_production_runner_prepends_web_prompt_only_for_browser(mode):
    runner = ChatRunner()
    client = _InferenceClient()
    runner._client = client
    events = list(runner.stream("Hello", [{"role": "user", "content": "Earlier"}], mode))
    assert events[-1]["type"] == "reply"
    called_mode, history, voice = client.calls[0]
    assert called_mode == mode
    assert voice is False
    assert history[0]["role"] == "system"
    assert "Orion browser surface" in history[0]["content"]
    assert "html-live" in history[0]["content"]
    assert history[1] == {"role": "user", "content": "Earlier"}


def test_websocket_origin_boundary(app):
    with app.test_request_context("/ws", base_url="http://127.0.0.1:5000", headers={"Origin": "http://127.0.0.1:5000"}):
        assert _same_origin_request() is True
    with app.test_request_context("/ws", base_url="http://127.0.0.1:5000", headers={"Origin": "https://attacker.invalid"}):
        assert _same_origin_request() is False
    with app.test_request_context("/ws", base_url="http://127.0.0.1:5000"):
        assert _same_origin_request() is False
    with app.test_request_context("/ws", base_url="http://127.0.0.1:5000", headers={"Origin": "https://127.0.0.1:5000"}):
        assert _same_origin_request() is False


class FakeSocket:
    def __init__(self):
        self.sent = []
        self.incoming = []
        self.closed = False
        self.lock = threading.Lock()

    def send(self, raw):
        with self.lock:
            self.sent.append(json.loads(raw))

    def receive(self, timeout=None):
        if self.incoming:
            return self.incoming.pop(0)
        if self.closed:
            raise OSError("closed")
        time.sleep(min(float(timeout or 0), 0.01))
        return None

    def close(self):
        self.closed = True


def _wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_broker_pushes_actions_external_changes_and_cleans_up():
    state = {"fingerprint": 0, "settings": {"show_details": False}}
    broker = LiveBroker(
        snapshot=lambda: {"settings": dict(state["settings"]), "activity": {"active_sessions": []}},
        fingerprint=lambda: state["fingerprint"],
        watch_interval=0.02,
    )
    socket = FakeSocket()
    thread = threading.Thread(target=broker.serve, args=(socket,))
    thread.start()
    assert _wait_for(lambda: len(socket.sent) >= 1)
    assert socket.sent[0]["type"] == "snapshot"

    state["settings"]["show_details"] = True
    broker.notify()
    assert _wait_for(lambda: any(item["settings"]["show_details"] for item in socket.sent))

    previous = len(socket.sent)
    state["fingerprint"] = 1
    assert _wait_for(lambda: len(socket.sent) > previous)

    socket.incoming.append(json.dumps({"type": "resync"}))
    assert _wait_for(lambda: len(socket.sent) > previous + 1)
    socket.closed = True
    thread.join(2)
    assert not thread.is_alive()
    assert broker.client_count == 0


def test_browser_live_path_has_no_http_polling_or_idle_suicide(app):
    app_js = app.test_client().get("/static/app.js").get_data(as_text=True)
    assert 'api("/api/live")' not in app_js
    assert 'api("/api/activity")' not in app_js
    assert "#syncLiveFallback" not in app_js
    assert "#liveLastMessage" not in app_js
    assert "Date.now() - this.#liveLastMessage" not in app_js
    assert 'type: "pong"' in app_js


def test_bootstrap_carries_initial_activity_without_a_second_request(app):
    payload = app.test_client().get("/api/bootstrap").get_json()
    assert payload["activity"]["active_sessions"] == []
    assert payload["activity"]["sessions"] == payload["sessions"]


def test_live_preview_has_adaptive_channel_and_clean_label():
    html = render_markdown_html("```html-live\n<p>Size me</p>\n```")
    soup = BeautifulSoup(html, "html.parser")
    frame = soup.iframe
    channel = frame["data-live-channel"]
    assert re.fullmatch(r"[A-Za-z0-9_-]{12,64}", channel)
    assert soup.find("figcaption").string == "Live preview"
    document = frame["data-live-doc"]
    assert f"const channel = '{channel}'" in document
    assert "ResizeObserver(reportSize)" in document
    assert "document.body.scrollHeight" in document
    assert "min-height: 0" in document
    app_source = (app_module_static("rich_text.js"))
    assert 'event.origin !== "null"' in app_source
    assert "candidate.contentWindow === event.source" in app_source
    assert "candidate.dataset.liveChannel === data.channel" in app_source


def app_module_static(name: str) -> str:
    from pathlib import Path

    return (Path(__file__).parents[1] / "web" / "static" / "js" / name).read_text(encoding="utf-8")


def test_composer_and_preview_controls_are_present(app):
    html = app.test_client().get("/").get_data(as_text=True)
    assert 'class="visually-hidden" for="composer-input"' in html
    assert 'id="composer-expand"' in html
    assert 'aria-controls="composer-input" aria-expanded="false" title="Maximize message box" hidden' in html
    assert 'id="i-expand"' in html and 'id="i-collapse"' in html
    styles = app.test_client().get("/static/styles.css").get_data(as_text=True)
    assert ".composer[data-maximized=\"true\"] textarea" in styles
    assert ".html-live:fullscreen .html-live-frame" in styles
    assert "height: 380px" not in styles
    assert "height: 320px" not in styles


def test_broker_does_not_close_a_quiet_healthy_socket(monkeypatch):
    real_monotonic = time.monotonic
    clock = [0.0]
    monkeypatch.setattr("web.live.time.monotonic", lambda: clock[0])

    class AdvancingSocket(FakeSocket):
        def __init__(self):
            super().__init__()
            self.reads = 0

        def receive(self, timeout=None):
            self.reads += 1
            clock[0] += 1.0
            if self.closed:
                raise OSError("closed")
            time.sleep(0.001)
            return None

    broker = LiveBroker(lambda: {"settings": {}, "activity": {}}, lambda: 0, watch_interval=60)
    socket = AdvancingSocket()
    thread = threading.Thread(target=broker.serve, args=(socket,), daemon=True)
    thread.start()
    try:
        deadline = real_monotonic() + 2
        while socket.reads < 65 and real_monotonic() < deadline:
            time.sleep(0.005)
        assert socket.reads >= 65
        assert thread.is_alive(), "an idle healthy socket must not be closed"
        assert sum(item["type"] == "ping" for item in socket.sent) >= 3
    finally:
        socket.closed = True
        thread.join(2)
    assert not thread.is_alive()
    assert broker.client_count == 0
