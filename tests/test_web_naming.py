"""Conversation auto-naming: model-suggested titles for the web interface.

Three layers are covered:

* the suggestion helpers in ``core.tools`` (cleanup + cheapest-first
  fallback rotation, question-as-title default when no route answers);
* the store's title lock (a manual rename is never overwritten);
* the server flow (first reply triggers the background naming, later
  replies do not, the suggested title is broadcast and persisted).
"""
from __future__ import annotations

import json
import time

import pytest

from core import tools
from core.models import NAMING_MODEL_SLOTS
from web.sessions import SessionStore
from web.server import ChatRunner, create_app


# ── suggestion helpers ────────────────────────────────────────────────────────

def test_clean_title_suggestion_strips_wrappers_and_prefixes():
    cases = [
        ('"Fixing the Login Bug"', "Fixing the Login Bug"),
        ("Title: Database Migration Plan", "Database Migration Plan"),
        ("Here's a title: Mars Rover Landing\n", "Mars Rover Landing"),
        ("`quick-sort-pitfalls`", "quick-sort-pitfalls"),
        ("  \n  ", ""),
        ("Why does my dog lick paws?", "Why does my dog lick paws"),
    ]
    for raw, expected in cases:
        assert tools._clean_title_suggestion(raw) == expected, raw


def test_clean_title_suggestion_cuts_long_phrases_at_word_boundaries():
    cleaned = tools._clean_title_suggestion("a " * 60)
    assert len(cleaned) <= 48
    assert not cleaned.endswith(" ")
    # No word boundary inside the cut: keep the hard cut, never fabricate.
    assert tools._clean_title_suggestion("x" * 80) == "x" * 48


def test_naming_slots_walk_cheapest_provider_first():
    assert [slot["provider_id"] for slot in NAMING_MODEL_SLOTS] == ["groq", "nvidia", "google", "openrouter"]
    assert all(slot.get("max_tokens") for slot in NAMING_MODEL_SLOTS)
    assert all(slot.get("timeout") for slot in NAMING_MODEL_SLOTS)


def test_suggest_title_falls_through_failed_routes(monkeypatch):
    calls = []

    def fake_chat(slot, messages, max_tokens, timeout):
        calls.append(slot["provider_id"])
        if slot["provider_id"] == "groq":
            return None, slot["name"]
        return '"Termux Boot Fixes"', slot["name"]

    monkeypatch.setattr(tools, "_decision_call_chat", fake_chat)
    result = tools.suggest_conversation_title(
        "Why does Termux fail to boot?", "It usually fails because…")
    assert result == "Termux Boot Fixes"
    assert calls == ["groq", "nvidia"]


def test_suggest_title_returns_none_when_every_route_fails(monkeypatch):
    monkeypatch.setattr(
        tools, "_decision_call_chat",
        lambda slot, messages, max_tokens, timeout: (None, slot["name"]))
    # None is the caller's signal to keep the question as the title.
    assert tools.suggest_conversation_title("Any question", "Any answer") is None


def test_suggest_title_skips_unusable_replies(monkeypatch):
    replies = iter(['   ', '"   "', 'Real Title Phrase'])
    monkeypatch.setattr(
        tools, "_decision_call_chat",
        lambda slot, messages, max_tokens, timeout: (next(replies), slot["name"]))
    assert tools.suggest_conversation_title("q", "a") == "Real Title Phrase"


def test_suggest_title_never_calls_without_a_question(monkeypatch):
    calls = []
    monkeypatch.setattr(
        tools, "_decision_call_chat",
        lambda slot, messages, max_tokens, timeout: calls.append(1) or ("T", "m"))
    assert tools.suggest_conversation_title("", "answer") is None
    assert calls == []


def test_suggest_title_prompt_carries_question_and_answer_preview(monkeypatch):
    seen = {}

    def fake_chat(slot, messages, max_tokens, timeout):
        seen.update({message["role"]: message["content"] for message in messages})
        return "Short Phrase", slot["name"]

    monkeypatch.setattr(tools, "_decision_call_chat", fake_chat)
    tools.suggest_conversation_title("What is photosynthesis?", "Plants turn light into sugar…")
    assert "photosynthesis" in seen["user"]
    assert "Plants turn light into sugar" in seen["user"]
    assert "Suggest one small phrase" in seen["user"]


# ── store title lock ──────────────────────────────────────────────────────────

def test_auto_title_applies_until_a_manual_rename_locks_it(tmp_path):
    store = SessionStore(str(tmp_path / "s.db"), sessions_dir=str(tmp_path / "logs"))
    session = store.create_session()
    store.add_message(session["id"], "user", "Why does my battery drain overnight?")
    store.auto_title(session["id"], "Battery Drain Diagnosis")
    assert store.get_session(session["id"])["title"] == "Battery Drain Diagnosis"
    # A second suggestion still applies (auto titling does not lock itself).
    store.auto_title(session["id"], "Overnight Battery Drain")
    assert store.get_session(session["id"])["title"] == "Overnight Battery Drain"
    # A rename typed by a person locks the title for good.
    store.update_session(session["id"], title="My own name")
    assert store.auto_title(session["id"], "Model Suggestion") is None
    assert store.get_session(session["id"])["title"] == "My own name"


def test_mode_only_patch_does_not_lock_the_title(tmp_path):
    store = SessionStore(str(tmp_path / "s.db"), sessions_dir=str(tmp_path / "logs"))
    session = store.create_session()
    store.update_session(session["id"], mode="agent")
    assert store.auto_title(session["id"], "Agent Chat Title") is not None


# ── server flow ───────────────────────────────────────────────────────────────

class NamingRunner(ChatRunner):
    """Yield one plain reply so the first-reply naming path triggers."""

    def stream(self, prompt, history, mode, **kwargs):
        yield {"type": "status", "status": "thinking"}
        yield {"type": "reply",
               "content": "Rayleigh scattering makes the sky look blue.",
               "metadata": {"provider": "test", "model": "test"}}


@pytest.fixture()
def naming_app(tmp_path, monkeypatch):
    monkeypatch.setattr("web.server.runtime_log.log_user_input", lambda *a, **k: None)
    monkeypatch.setattr("web.server.runtime_log.log_assistant_reply", lambda *a, **k: None)
    monkeypatch.setattr("web.server.runtime_log.log_note", lambda *a, **k: None)
    monkeypatch.setattr("web.server.notifier.push", lambda *a, **k: True)
    application = create_app(
        {"TESTING": True},
        session_store=SessionStore(
            str(tmp_path / "s.db"), sessions_dir=str(tmp_path / "logs")),
        runner=NamingRunner(),
    )
    return application


def _drain(response):
    assert response.status_code == 200
    return response.get_data(as_text=True)


def _wait_for_title(client, session_id, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        session = client.get(f"/api/sessions/{session_id}").get_json()["session"]
        if session["title"] != "Why is the sky blue today?":
            return session
        time.sleep(0.05)
    pytest.fail("the suggested title never arrived")


def test_first_reply_names_the_conversation(naming_app, monkeypatch):
    monkeypatch.setattr(
        tools, "suggest_conversation_title",
        lambda question, answer: "Blue Sky Physics")
    client = naming_app.test_client()
    session = client.post("/api/sessions", json={"mode": "chat"}).get_json()["session"]
    _drain(client.post(f"/api/sessions/{session['id']}/messages",
                       json={"message": "Why is the sky blue today?"}))
    updated = _wait_for_title(client, session["id"])
    assert updated["title"] == "Blue Sky Physics"


def test_naming_thread_passes_question_and_answer_preview(naming_app, monkeypatch):
    seen = {}

    def fake_suggest(question, answer):
        seen["question"] = question
        seen["answer"] = answer
        return "Blue Sky Physics"

    monkeypatch.setattr(tools, "suggest_conversation_title", fake_suggest)
    client = naming_app.test_client()
    session = client.post("/api/sessions", json={"mode": "chat"}).get_json()["session"]
    _drain(client.post(f"/api/sessions/{session['id']}/messages",
                       json={"message": "Why is the sky blue today?"}))
    _wait_for_title(client, session["id"])
    assert seen["question"] == "Why is the sky blue today?"
    assert "Rayleigh scattering" in seen["answer"]


def test_later_replies_do_not_rename_again(naming_app, monkeypatch):
    monkeypatch.setattr(
        tools, "suggest_conversation_title",
        lambda question, answer: "Blue Sky Physics")
    client = naming_app.test_client()
    session = client.post("/api/sessions", json={"mode": "chat"}).get_json()["session"]
    session_id = session["id"]
    _drain(client.post(f"/api/sessions/{session_id}/messages",
                       json={"message": "Why is the sky blue today?"}))
    _wait_for_title(client, session_id)
    # A second turn names nothing: only the first assistant reply triggers
    # the naming route, so a later suggestion must never appear.
    monkeypatch.setattr(
        tools, "suggest_conversation_title",
        lambda question, answer: "Second Suggestion")
    _drain(client.post(f"/api/sessions/{session_id}/messages",
                       json={"message": "And sunsets?"}))
    time.sleep(0.3)  # any stray naming thread would have finished by now
    assert client.get(f"/api/sessions/{session_id}").get_json()["session"]["title"] == (
        "Blue Sky Physics"
    )


def test_no_route_answering_keeps_the_question_as_title(naming_app, monkeypatch):
    monkeypatch.setattr(
        tools, "suggest_conversation_title", lambda question, answer: None)
    client = naming_app.test_client()
    session = client.post("/api/sessions", json={"mode": "chat"}).get_json()["session"]
    _drain(client.post(f"/api/sessions/{session['id']}/messages",
                       json={"message": "Why is the sky blue today?"}))
    time.sleep(0.3)
    assert client.get(f"/api/sessions/{session['id']}").get_json()["session"]["title"] == (
        "Why is the sky blue today?"
    )


def test_manual_rename_before_the_suggestion_wins(naming_app, monkeypatch):
    import threading

    late = threading.Event()

    def slow_suggest(question, answer):
        late.wait(5)  # the user renames while the naming route is "thinking"
        return "Late Model Title"

    monkeypatch.setattr(tools, "suggest_conversation_title", slow_suggest)
    client = naming_app.test_client()
    session = client.post("/api/sessions", json={"mode": "chat"}).get_json()["session"]
    session_id = session["id"]
    _drain(client.post(f"/api/sessions/{session_id}/messages",
                       json={"message": "Why is the sky blue today?"}))
    renamed = client.patch(f"/api/sessions/{session_id}",
                           json={"title": "My own name"})
    assert renamed.status_code == 200, renamed.get_json()
    late.set()
    time.sleep(0.3)
    assert client.get(f"/api/sessions/{session_id}").get_json()["session"]["title"] == (
        "My own name"
    )


def test_title_event_is_broadcast_to_other_devices(naming_app, monkeypatch):
    published = []
    original_publish = type(naming_app.config["LIVE_BROKER"]).publish

    def recording_publish(self, payload):
        published.append(payload)
        original_publish(self, payload)

    monkeypatch.setattr(type(naming_app.config["LIVE_BROKER"]),
                        "publish", recording_publish)
    monkeypatch.setattr(
        tools, "suggest_conversation_title",
        lambda question, answer: "Blue Sky Physics")
    client = naming_app.test_client()
    session = client.post("/api/sessions", json={"mode": "chat"}).get_json()["session"]
    _drain(client.post(f"/api/sessions/{session['id']}/messages",
                       json={"message": "Why is the sky blue today?"}))
    updated = _wait_for_title(client, session["id"])

    # auto_title lands in the store a moment before the broadcast fires;
    # wait for the event instead of assuming the thread finished.
    deadline = time.time() + 5
    titles = []
    while time.time() < deadline:
        titles = [payload for payload in published
                  if payload.get("type") == "turn_event"
                  and payload.get("event", {}).get("type") == "title"]
        if titles:
            break
        time.sleep(0.05)
    assert len(titles) == 1, published
    event = titles[0]["event"]
    assert event["title"] == "Blue Sky Physics"
    assert event["session"]["title"] == "Blue Sky Physics"
    assert event["session"]["id"] == session["id"]
    assert titles[0]["session_id"] == session["id"]
    assert updated["title"] == "Blue Sky Physics"
