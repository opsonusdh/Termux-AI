"""A disconnected stream resumes its partial work instead of starting over."""
import io
import os
import sys
from contextlib import redirect_stdout
from types import SimpleNamespace

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
if REPO_ROOT + "/core" not in sys.path:
    sys.path.insert(0, REPO_ROOT + "/core")

import core.llm_client as lc


def _chunk(content=None, reasoning=None, tool_calls=None, finish=None):
    delta = SimpleNamespace(content=content, tool_calls=tool_calls)
    if reasoning is not None:
        delta.reasoning_content = reasoning
    return SimpleNamespace(
        choices=[SimpleNamespace(delta=delta, finish_reason=finish)])


def _tool_frag(index=0, tc_id=None, name=None, arguments=None):
    return SimpleNamespace(
        index=index, id=tc_id,
        function=SimpleNamespace(name=name, arguments=arguments))


def _cut(*chunks):
    def stream():
        yield from chunks
        raise ConnectionError("connection dropped")
    return stream


class _StreamCompletions:
    def __init__(self, responses):
        self._queue = list(responses)
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        response = self._queue.pop(0)
        return response() if callable(response) else iter(response)


def _run(monkeypatch, responses):
    completions = _StreamCompletions(responses)
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    monkeypatch.setattr(lc, "_make_client", lambda pid, api_key: client)
    monkeypatch.setattr(lc, "API_KEYS", {"testprov": ["key-1"]})
    monkeypatch.setattr(lc.time, "sleep", lambda _seconds: None)
    dispatched = []
    monkeypatch.setattr(
        lc, "_dispatch_tool",
        lambda tc, voice=False, should_cancel=None: dispatched.append(tc) or "tool output",
    )
    events = []
    slots = [{"provider_id": "testprov", "name": "fake-model", "max_tokens": 1024}]
    printed = io.StringIO()
    with redirect_stdout(printed):
        reply = lc._ask_with_slots(
            "do the thing", [], False, "system prompt", slots,
            on_delta=lambda kind, text: events.append((kind, text)),
        )
    return reply, printed.getvalue(), completions.calls, events, dispatched


def test_partial_answer_and_reasoning_resume_on_the_same_model(monkeypatch):
    reply, printed, calls, events, _dispatched = _run(monkeypatch, [
        _cut(_chunk(reasoning="Think."), _chunk(content="partial")),
        [_chunk(content=" answer", finish="stop")],
    ])

    assert reply == "partial answer"
    assert len(calls) == 2
    carried = next(
        message for message in calls[1]["messages"]
        if message.get("role") == "assistant" and message.get("content") == "partial"
    )
    assert carried["reasoning_content"] == "Think."
    assert "Last words: '...partial'" in calls[1]["messages"][-1]["content"]
    assert "".join(text for kind, text in events if kind == "content") == "partial answer"
    assert "Resuming from the partial answer" in printed


def test_reasoning_only_cut_resumes_from_that_reasoning_block(monkeypatch):
    reply, _printed, calls, _events, _dispatched = _run(monkeypatch, [
        _cut(_chunk(reasoning="unfinished analysis")),
        [_chunk(content="done", finish="stop")],
    ])

    assert reply == "done"
    assert len(calls) == 2
    carried = next(
        message for message in calls[1]["messages"]
        if message.get("role") == "assistant"
    )
    assert carried["reasoning_content"] == "unfinished analysis"
    assert "Continue from that reasoning block" in calls[1]["messages"][-1]["content"]


def test_repeated_stream_cuts_are_capped_before_model_fallback(monkeypatch):
    reply, printed, calls, _events, _dispatched = _run(monkeypatch, [
        _cut(_chunk(content="one")),
        _cut(_chunk(content=" two")),
        _cut(_chunk(content=" three")),
    ])

    assert len(calls) == 1 + lc._MAX_STREAM_RECOVERIES
    assert reply.startswith("[ERROR] All configured models")
    assert "trying the next model with the partial work preserved" in printed


def test_interrupted_tool_call_is_not_dispatched(monkeypatch):
    reply, _printed, calls, _events, dispatched = _run(monkeypatch, [
        _cut(_chunk(
            content="Let me check.",
            tool_calls=[_tool_frag(tc_id="call-1", name="read_", arguments='{"path":')],
        )),
        [_chunk(content="Done.", finish="stop")],
    ])

    assert reply == "Done."
    assert dispatched == []
    tool_messages = [m for m in calls[1]["messages"] if m.get("role") == "tool"]
    assert len(tool_messages) == 1
    assert "stream interruption" in tool_messages[0]["content"]


def test_user_cancellation_is_not_retried_as_an_api_error(monkeypatch):
    def cancelled():
        yield _chunk(content="partial")
        raise lc.TurnCancelled("Turn stopped by user")

    completions = _StreamCompletions([cancelled])
    client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    monkeypatch.setattr(lc, "_make_client", lambda pid, api_key: client)
    monkeypatch.setattr(lc, "API_KEYS", {"testprov": ["key-1"]})
    slots = [{"provider_id": "testprov", "name": "fake-model", "max_tokens": 1024}]

    with pytest.raises(lc.TurnCancelled):
        lc._ask_with_slots(
            "do the thing", [], False, "system prompt", slots,
            on_delta=lambda _kind, _text: None,
        )
    assert len(completions.calls) == 1
