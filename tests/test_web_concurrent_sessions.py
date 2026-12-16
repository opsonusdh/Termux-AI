"""Concurrency regressions for independent browser sessions.

Different session IDs must execute production inference concurrently, while a
single session remains serialized and all per-turn metadata/dialogs stay with
the turn that produced them.
"""
from __future__ import annotations

import copy
import threading
import time
from types import SimpleNamespace

import pytest

import core.llm_client as lc
from web.server import ChatRunner, create_app
from web.sessions import SessionStore


class _ConcurrentClient:
    """Thread-safe fake whose first prompt stays in flight until released."""

    def __init__(self):
        self.local = threading.local()
        self.first_started = threading.Event()
        self.release_first = threading.Event()

    def ask_ai(self, prompt, history=None, voice=False, on_delta=None,
               should_cancel=None):
        if prompt == "first":
            self.first_started.set()
            if not self.release_first.wait(timeout=15):
                raise TimeoutError("test did not release the first turn")
        self.local.metadata = {
            "state": "complete",
            "provider": f"provider-{prompt}",
            "model": f"model-{prompt}",
            "reasoning": f"reasoning-{prompt}",
            "activity_items": [{"kind": "working", "text": f"activity-{prompt}"}],
        }
        return f"{prompt} reply"

    ask_agent = ask_ai

    def get_last_response_metadata(self):
        return copy.deepcopy(getattr(self.local, "metadata", {}))


def _post_async(application, session_id, message):
    result = {}

    def run():
        try:
            response = application.test_client().post(
                f"/api/sessions/{session_id}/messages", json={"message": message})
            result["status"] = response.status_code
            result["body"] = response.get_data(as_text=True)
        except BaseException as exc:  # surfaced in the parent thread
            result["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, result


def _join(thread, timeout=10):
    thread.join(timeout=timeout)
    assert not thread.is_alive(), "web request did not finish before the timeout"


def test_http_sessions_overlap_without_crossing_state(tmp_path, monkeypatch):
    config = {
        "tts_enabled": False,
        "autolisten": False,
        "notify": False,
        "show_details": False,
        "autonomous": False,
    }
    monkeypatch.setattr("web.server.display_state.configure", lambda *a, **k: None)
    monkeypatch.setattr("web.server.display_state.is_expanded", lambda: False)
    monkeypatch.setattr("web.server.app_config.load_config", lambda: dict(config))
    monkeypatch.setattr(
        "web.server.app_config.save_config", lambda **updates: {**config, **updates})

    fake = _ConcurrentClient()
    runner = ChatRunner()
    runner._client = fake
    store = SessionStore(sessions_dir=str(tmp_path / "sessions"))
    application = create_app({"TESTING": True}, session_store=store, runner=runner)
    client = application.test_client()
    first_id = client.post("/api/sessions", json={"mode": "chat"}).get_json()["session"]["id"]
    second_id = client.post("/api/sessions", json={"mode": "chat"}).get_json()["session"]["id"]

    first_thread, first_result = _post_async(application, first_id, "first")
    second_thread = None
    try:
        assert fake.first_started.wait(timeout=15), "first inference did not start"

        # The existing reservation remains the same-session concurrency guard.
        duplicate = client.post(
            f"/api/sessions/{first_id}/messages", json={"message": "duplicate"})
        assert duplicate.status_code == 409

        second_thread, second_result = _post_async(application, second_id, "second")
        _join(second_thread, timeout=8)
        assert "error" not in second_result
        assert second_result["status"] == 200
        assert "second reply" in second_result["body"]
        assert first_thread.is_alive(), "the first fake should still be blocked"

        # Finishing one turn releases that session's lock, not a global one.
        follow_up = client.post(
            f"/api/sessions/{second_id}/messages", json={"message": "follow-up"})
        assert follow_up.status_code == 200
        assert "follow-up reply" in follow_up.get_data(as_text=True)
        assert first_thread.is_alive()
    finally:
        fake.release_first.set()
        _join(first_thread, timeout=15)
        if second_thread is not None and second_thread.is_alive():
            _join(second_thread, timeout=15)

    assert "error" not in first_result
    assert first_result["status"] == 200
    assert "first reply" in first_result["body"]

    first_messages = store.get_session(first_id)["messages"]
    second_messages = store.get_session(second_id)["messages"]
    first_assistant = next(m for m in first_messages if m["role"] == "assistant")
    second_assistants = [m for m in second_messages if m["role"] == "assistant"]
    assert first_assistant["content"] == "first reply"
    assert first_assistant["provider"] == "provider-first"
    assert first_assistant["model"] == "model-first"
    assert first_assistant["reasoning"] == "reasoning-first"
    assert [(item["kind"], item["text"])
            for item in first_assistant["activity_items"]] == [
        ("working", "activity-first")]
    assert [m["content"] for m in second_assistants] == [
        "second reply", "follow-up reply"]
    assert second_assistants[0]["provider"] == "provider-second"
    assert second_assistants[1]["provider"] == "provider-follow-up"
    assert all(m["content"] != "duplicate" for m in first_messages)


@pytest.mark.parametrize("kind", ["permission", "question"])
def test_simultaneous_prompts_route_to_their_own_turn(kind):
    runner = ChatRunner()
    published = {"first": [], "second": []}
    replies = {}
    cancels = {"first": threading.Event(), "second": threading.Event()}
    publish_lock = threading.Lock()

    def ask(prompt, history=None, voice=False, on_delta=None, should_cancel=None):
        from core import permissions

        prompter = permissions.get_prompter()
        assert prompter is not None
        if kind == "permission":
            answer, _reason = prompter([(f"shell:{prompt}", "concurrency test")])
            value = "approved" if answer else "denied"
        else:
            value = prompter.ask_question({"question": prompt, "options": []})
        replies[prompt] = value
        return f"{prompt} done"

    runner._client = SimpleNamespace(
        ask_ai=ask,
        ask_agent=ask,
        get_last_response_metadata=lambda: {"state": "complete"},
    )

    def run(prompt):
        def publish(event):
            with publish_lock:
                published[prompt].append(event)

        list(runner.stream(
            prompt, [], "chat", cancel_event=cancels[prompt],
            publish=publish, session_id=prompt,
        ))

    threads = {name: threading.Thread(target=run, args=(name,), daemon=True)
               for name in ("first", "second")}

    def pending_id(name):
        event_type = "permission" if kind == "permission" else "question"
        for event in published[name]:
            if event.get("type") == event_type:
                return event["id"]
        return None

    try:
        for thread in threads.values():
            thread.start()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not all(pending_id(name) for name in threads):
            time.sleep(0.02)
        first_pid = pending_id("first")
        second_pid = pending_id("second")
        assert first_pid and second_pid and first_pid != second_pid

        if kind == "permission":
            assert runner.answer_permission(second_pid, True)
        else:
            assert runner.answer_question(second_pid, "second answer")
        _join(threads["second"], timeout=8)
        assert threads["first"].is_alive(), "answering B must not release A"
        assert replies["second"] == (
            "approved" if kind == "permission" else "second answer")

        if kind == "permission":
            assert runner.answer_permission(first_pid, False)
        else:
            assert runner.answer_question(first_pid, "first answer")
        _join(threads["first"], timeout=8)
        assert replies["first"] == (
            "denied" if kind == "permission" else "first answer")
    finally:
        for name, thread in threads.items():
            pid = pending_id(name)
            if pid and thread.is_alive():
                if kind == "permission":
                    runner.answer_permission(pid, False)
                else:
                    runner.answer_question(pid, "")
            cancels[name].set()
        for thread in threads.values():
            thread.join(timeout=15)
        assert not any(thread.is_alive() for thread in threads.values())


def test_production_metadata_is_thread_local_and_copied(monkeypatch):
    """Force B to finish after A publishes metadata but before A returns."""
    local = threading.local()
    first_finalizing = threading.Event()
    release_first = threading.Event()
    second_done = threading.Event()
    results = {}

    monkeypatch.setattr(lc, "API_KEYS", {"testprov": ["key-1"]})
    monkeypatch.setattr(lc, "_make_client", lambda pid, key: object())
    monkeypatch.setattr(lc.plugin_manager, "filter_tools_description", lambda tools: [])
    monkeypatch.setattr(lc.mcp_client.mcp_manager, "tool_schemas", lambda: [])
    monkeypatch.setattr(lc, "reasoning_request_kwargs", lambda pid, slot: {})
    monkeypatch.setattr(lc, "_display_reasoning", lambda *args, **kwargs: None)

    def create_completion(client, kwargs, on_delta=None, should_cancel=None):
        prompt = kwargs["messages"][-1]["content"]
        local.prompt = prompt
        return ({
            "role": "assistant",
            "content": f"{prompt} reply",
            "reasoning_content": f"reasoning-{prompt}",
        }, "stop", None)

    def set_tool_context(_messages):
        if getattr(local, "prompt", "") == "first":
            first_finalizing.set()
            if not release_first.wait(timeout=15):
                raise TimeoutError("test did not release metadata finalization")

    monkeypatch.setattr(lc, "_create_completion", create_completion)
    monkeypatch.setattr(lc._cm, "set_tool_context", set_tool_context)
    def run(prompt):
        slots = [{
            "provider_id": "testprov", "name": f"model-{prompt}", "max_tokens": 1024,
        }]
        reply = lc._ask_with_slots(prompt, [], False, "system", slots)
        metadata = lc.get_last_response_metadata()
        metadata["activity_items"].append({"kind": "caller-mutation"})
        reread = lc.get_last_response_metadata()
        results[prompt] = {"reply": reply, "metadata": metadata, "reread": reread}
        if prompt == "second":
            second_done.set()

    first = threading.Thread(target=run, args=("first",), daemon=True)
    second = threading.Thread(target=run, args=("second",), daemon=True)
    first.start()
    try:
        assert first_finalizing.wait(timeout=15)
        second.start()
        assert second_done.wait(timeout=15)
    finally:
        release_first.set()
    _join(first, timeout=15)
    _join(second, timeout=15)

    for prompt in ("first", "second"):
        result = results[prompt]
        assert result["reply"] == f"{prompt} reply"
        assert result["metadata"]["provider"] == "testprov"
        assert result["metadata"]["model"] == f"model-{prompt}"
        assert result["metadata"]["reasoning"] == f"reasoning-{prompt}"
        assert result["reread"]["activity_items"][-1]["text"] == f"reasoning-{prompt}"
        assert all(item.get("kind") != "caller-mutation"
                   for item in result["reread"]["activity_items"])


def test_image_tool_dispatch_and_attachment_drain_are_atomic(monkeypatch):
    pending = []
    pops = []
    image_queued = threading.Event()
    ordinary_dispatched = threading.Event()
    release_image = threading.Event()

    def dispatch(tool_call, voice=False, should_cancel=None):
        name = tool_call["function"]["name"]
        if name == "generate_image":
            pending.append("owned-by-image-turn")
            image_queued.set()
            if not release_image.wait(timeout=15):
                raise TimeoutError("test did not release image dispatch")
        else:
            ordinary_dispatched.set()
        return name

    def pop_attachments():
        name = threading.current_thread().name
        popped = list(pending)
        pending.clear()
        pops.append(name)
        return popped

    monkeypatch.setattr(lc, "_dispatch_tool", dispatch)
    monkeypatch.setattr(lc._tool_runtime, "pop_image_attachments", pop_attachments)
    results = {}

    def run(name, tool_name):
        call = {"function": {"name": tool_name, "arguments": "{}"}}
        results[name] = lc._dispatch_tool_and_attachments(
            call, tool_name, voice=False, should_cancel=None)

    image = threading.Thread(
        target=run, args=("image", "generate_image"), name="image-turn", daemon=True)
    ordinary = threading.Thread(
        target=run, args=("ordinary", "read_file"), name="ordinary-turn", daemon=True)
    image.start()
    try:
        assert image_queued.wait(timeout=10)
        ordinary.start()
        assert ordinary_dispatched.wait(timeout=10)
        time.sleep(0.1)
        assert ordinary.is_alive(), "ordinary drain must wait for the image turn"
        assert pops == []
    finally:
        release_image.set()
    _join(image, timeout=15)
    _join(ordinary, timeout=15)

    assert results["image"] == ("generate_image", ["owned-by-image-turn"])
    assert results["ordinary"] == ("read_file", [])
    assert pops == ["image-turn", "ordinary-turn"]



def test_cancel_is_scoped_to_one_running_session(tmp_path, monkeypatch):
    config = {
        "tts_enabled": False, "autolisten": False, "notify": False,
        "show_details": False, "autonomous": False,
    }
    monkeypatch.setattr("web.server.display_state.configure", lambda *a, **k: None)
    monkeypatch.setattr("web.server.display_state.is_expanded", lambda: False)
    monkeypatch.setattr("web.server.app_config.load_config", lambda: dict(config))
    monkeypatch.setattr(
        "web.server.app_config.save_config", lambda **updates: {**config, **updates})

    started = {"first": threading.Event(), "second": threading.Event()}
    release_first = threading.Event()
    local = threading.local()

    def ask(prompt, history=None, voice=False, on_delta=None, should_cancel=None):
        started[prompt].set()
        try:
            while True:
                if should_cancel is not None and should_cancel.is_set():
                    raise lc.TurnCancelled("test cancellation")
                if prompt == "first" and release_first.wait(timeout=0.05):
                    break
                if prompt == "second":
                    time.sleep(0.05)
        finally:
            local.metadata = {
                "state": "complete", "provider": f"provider-{prompt}",
                "activity_items": [],
            }
        return f"{prompt} reply"

    runner = ChatRunner()
    runner._client = SimpleNamespace(
        ask_ai=ask, ask_agent=ask, TurnCancelled=lc.TurnCancelled,
        get_last_response_metadata=lambda: copy.deepcopy(
            getattr(local, "metadata", {})),
    )
    store = SessionStore(sessions_dir=str(tmp_path / "sessions"))
    application = create_app({"TESTING": True}, session_store=store, runner=runner)
    client = application.test_client()
    first_id = client.post("/api/sessions", json={"mode": "chat"}).get_json()["session"]["id"]
    second_id = client.post("/api/sessions", json={"mode": "chat"}).get_json()["session"]["id"]
    first_thread, first_result = _post_async(application, first_id, "first")
    second_thread, second_result = _post_async(application, second_id, "second")
    try:
        assert started["first"].wait(timeout=15)
        assert started["second"].wait(timeout=15)
        cancelled = client.post(f"/api/sessions/{second_id}/cancel", json={})
        assert cancelled.status_code == 202
        _join(second_thread, timeout=10)
        assert second_result["status"] == 200
        assert "Stopped by user" in second_result["body"]
        assert first_thread.is_alive(), "stopping B must not stop A"
    finally:
        release_first.set()
        first_thread.join(timeout=15)
        with application.config["ACTIVE_SESSIONS_LOCK"]:
            if first_thread.is_alive() and first_id in application.config["ACTIVE_RUNS"]:
                application.config["ACTIVE_RUNS"][first_id]["cancel"].set()
            if second_thread.is_alive() and second_id in application.config["ACTIVE_RUNS"]:
                application.config["ACTIVE_RUNS"][second_id]["cancel"].set()
        _join(first_thread, timeout=15)
        _join(second_thread, timeout=15)

    assert first_result["status"] == 200
    assert "first reply" in first_result["body"]
    first_messages = store.get_session(first_id)["messages"]
    second_messages = store.get_session(second_id)["messages"]
    assert [m["role"] for m in first_messages] == ["user", "assistant"]
    assert first_messages[-1]["content"] == "first reply"
    assert [m["role"] for m in second_messages] == ["user", "status"]
    assert second_messages[-1]["content"] == "Stopped by user"
    assert all(m["content"] != "second reply" for m in second_messages)
