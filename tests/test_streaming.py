"""Streaming tests for the LLM client (core/llm_client.py).

With an ``on_delta`` callback the request streams: reasoning, content and
tool-call fragments reach the callback as they arrive and are reassembled
into the same message dict the buffered path builds.  Without a callback
the buffered raw-response path is unchanged.
"""
import io
import json
import os
import sys
from contextlib import redirect_stdout
from types import SimpleNamespace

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


class _StreamCompletions:
    """create(stream=True) yields the queued chunk lists, one per call."""

    def __init__(self, chunk_lists):
        self._queue = list(chunk_lists)
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return iter(self._queue.pop(0))


class _FakeClient:
    def __init__(self, completions):
        self.chat = SimpleNamespace(completions=completions)


def _run(monkeypatch, completions, on_delta=None, dispatched=None):
    client = _FakeClient(completions)
    monkeypatch.setattr(lc, "_make_client", lambda pid, api_key: client)
    monkeypatch.setattr(lc, "API_KEYS", {"testprov": ["key-1"]})

    def _dispatch(tc, voice=False, should_cancel=None):
        if dispatched is not None:
            dispatched.append(tc)
        return "tool output"

    monkeypatch.setattr(lc, "_dispatch_tool", _dispatch)
    slots = [{"provider_id": "testprov", "name": "fake-model",
              "max_tokens": 1024}]
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        reply = lc._ask_with_slots(
            "do the thing", [], False, "system prompt", slots,
            on_delta=on_delta)
    return reply, buffer.getvalue()


def test_reasoning_and_content_stream_live(monkeypatch):
    events = []
    completions = _StreamCompletions([[
        _chunk(reasoning="Thi"),
        _chunk(reasoning="nking "),
        _chunk(content="Hel"),
        _chunk(content="lo", finish="stop"),
    ]])

    reply, printed = _run(monkeypatch, completions,
                          on_delta=lambda k, t: events.append((k, t)))

    assert reply == "Hello"
    assert completions.calls[0]["stream"] is True
    assert "".join(t for k, t in events if k == "reasoning") == "Thinking "
    assert "".join(t for k, t in events if k == "content") == "Hello"
    # Live-streamed reasoning replaces the post-hoc collapsed display.
    assert "reasoning details collapsed" not in printed
    assert lc.get_last_response_metadata()["reasoning"] == "Thinking "


def test_tool_call_fragments_are_reassembled_and_dispatched(monkeypatch):
    events = []
    dispatched = []
    completions = _StreamCompletions([
        [
            _chunk(content="Let me check.",
                   tool_calls=[_tool_frag(tc_id="call-1", name="read_")]),
            _chunk(tool_calls=[_tool_frag(name="file", arguments='{"path":')]),
            _chunk(tool_calls=[_tool_frag(arguments='"x.py"}')],
                   finish="tool_calls"),
        ],
        [_chunk(content="Done.", finish="stop")],
    ])

    reply, _printed = _run(
        monkeypatch, completions,
        on_delta=lambda k, t: events.append((k, t)), dispatched=dispatched)

    assert reply == "Done."
    # Exactly one tool_call announcement, at dispatch, carrying the tool
    # detail as JSON (name + summary + id) for the web activity timeline.
    tool_calls = [t for k, t in events if k == "tool_call"]
    assert len(tool_calls) == 1
    assert json.loads(tool_calls[0])["name"] == "read_file"
    assert len(dispatched) == 1
    tc = dispatched[0]
    assert tc["id"] == "call-1"
    assert tc["function"]["name"] == "read_file"
    assert json.loads(tc["function"]["arguments"]) == {"path": "x.py"}


def test_tool_call_delta_carries_allowlisted_redacted_details(monkeypatch):
    """shell/find_replace announce only their allowlisted, redacted fields."""
    # Built at runtime: no credential-shaped literal ever reaches source.
    fake_secret = "sk-" + "proj-" + "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6"
    events = []
    completions = _StreamCompletions([
        [
            _chunk(content="Running.",
                   tool_calls=[_tool_frag(
                       tc_id="call-1", name="shell",
                       arguments=json.dumps({
                           "bash": f"echo API_KEY={fake_secret}",
                           "timeout": 45,
                           "total_timeout": 90,
                           "unrelated": "must-not-leak",
                       }))],
                   finish="tool_calls"),
        ],
        [
            _chunk(content="Replacing.",
                   tool_calls=[_tool_frag(
                       tc_id="call-2", name="find_replace",
                       arguments=json.dumps({
                           "path": "core/app.py",
                           "find": "before",
                           "replace": "",
                           "segment_start": 3,
                           "segment_end": 8,
                           "unrelated": "must-not-leak",
                       }))],
                   finish="tool_calls"),
        ],
        [_chunk(content="Done.", finish="stop")],
    ])

    reply, _printed = _run(
        monkeypatch, completions,
        on_delta=lambda k, t: events.append((k, t)))

    assert reply == "Done."
    details = [json.loads(t) for k, t in events if k == "tool_call"]
    assert len(details) == 2

    assert details[0]["name"] == "shell"
    assert details[0]["summary"] == "timeout=45s, total_timeout=90s"
    assert "sk-proj-" not in details[0]["command"]
    assert "[REDACTED:" in details[0]["command"]

    assert details[1]["name"] == "find_replace"
    assert details[1]["summary"] == "core/app.py (at lines 3-8)"
    assert details[1]["find"] == "before"
    assert details[1]["replace"] == ""

    # Arbitrary/raw arguments never reach the wire.
    assert "must-not-leak" not in json.dumps(details)
    assert "unrelated" not in json.dumps(details)
    assert "arguments" not in json.dumps(details)


def test_buffered_fallback_when_streaming_is_refused(monkeypatch):
    """A provider/client that rejects stream=True still answers, once."""

    class _Msg:
        def model_dump(self, **_kw):
            return {"role": "assistant", "content": "buffered answer"}

    class _Raw:
        text = json.dumps({"choices": [{"message": {
            "role": "assistant", "content": "buffered answer"}}]})

        def parse(self):
            return SimpleNamespace(choices=[SimpleNamespace(
                message=_Msg(), finish_reason="stop")])

    class _Completions:
        def __init__(self):
            self.with_raw_response = self

        def create(self, **kwargs):
            if kwargs.get("stream"):
                raise TypeError("streaming not supported")
            return _Raw()

    events = []
    reply, _printed = _run(monkeypatch, _Completions(),
                           on_delta=lambda k, t: events.append((k, t)))

    assert reply == "buffered answer"
    assert "".join(t for k, t in events if k == "content") == "buffered answer"


def test_no_callback_keeps_the_buffered_path(monkeypatch):
    """Without on_delta: with_raw_response.create, no stream kwarg."""
    seen = {}

    class _Msg:
        def model_dump(self, **_kw):
            return {"role": "assistant", "content": "quiet answer"}

    class _Raw:
        text = json.dumps({"choices": [{"message": {
            "role": "assistant", "content": "quiet answer"}}]})

        def parse(self):
            return SimpleNamespace(choices=[SimpleNamespace(
                message=_Msg(), finish_reason="stop")])

    class _Completions:
        @property
        def with_raw_response(self):
            return self

        def create(self, **kwargs):
            seen.update(kwargs)
            return _Raw()

    reply, _printed = _run(monkeypatch, _Completions())

    assert reply == "quiet answer"
    assert "stream" not in seen


def test_reasoning_details_fragments_accumulate():
    events = []

    def det(text):
        return SimpleNamespace(choices=[SimpleNamespace(
            delta=SimpleNamespace(content=None, tool_calls=None,
                                  reasoning_details=[{"index": 0, "text": text}]),
            finish_reason=None)])

    msg, finish = lc._consume_completion_stream(
        [det("pla"), det("nning")], on_delta=lambda k, t: events.append((k, t)))

    assert finish is None
    assert msg["reasoning_details"] == [{"index": 0, "text": "planning"}]
    assert "".join(t for k, t in events if k == "reasoning") == "planning"


def test_terminal_streamer_keeps_working_trace_and_renders_markdown(capsys):
    import core.interface as interface

    streamer = interface._TerminalStreamer("AI >")
    streamer("reasoning_route", "openrouter/meta/muse-ember-1.1:free")
    streamer("reasoning", "hmm")
    streamer("content", "Full suite green. Saving the delta-protocol fact:")
    streamer("tool_call", "save_memory")
    streamer("content", "**Saved.**")
    streamer("content", "\n\n- Ready")
    narration_only = interface._finish_streamed_reply(
        streamer, "AI >", "**Saved.**\n\n- Ready")

    out = capsys.readouterr().out
    assert narration_only is False
    # The reasoning header carries the provider/model route, exactly like the
    # buffered display ([Reasoning | provider/model]).
    assert "[Reasoning | openrouter/meta/muse-ember-1.1:free]" in out
    # Pre-tool narration remains automatic and appears directly after reasoning.
    narration = "Full suite green. Saving the delta-protocol fact:"
    assert out.count(narration) == 1
    assert out.index("[End reasoning]") < out.index(narration) < out.index("AI >")
    # The final answer is printed once through render_markdown_terminal(), not
    # as raw Markdown, and the streamer adds no duplicate tool-call line.
    assert "**Saved.**" not in out
    assert "\x1b[1mSaved.\x1b[22m" in out
    assert "\x1b[32m•\x1b[0m Ready" in out
    assert out.count("AI >") == 1
    assert "[calling" not in out
    assert streamer.streamed is True


def test_terminal_working_trace_matches_intermediate_print_and_voice(
        capsys, monkeypatch):
    """Live narration uses the tool's exact Markdown/output/speech path."""
    import core.interface as interface
    from core import tools

    spoken = []
    monkeypatch.setattr(tools, "speak", lambda text: spoken.append(text))
    narration = "**Inspecting** the parser next."
    streamer = interface._TerminalStreamer("AI >", voice=True)
    streamer("content", narration)
    streamer("tool_call", "read_file")
    actual = capsys.readouterr().out

    interface.intermediate_print(narration, voice=True)
    expected = capsys.readouterr().out

    assert actual == expected
    assert actual.startswith("AI (Intermediate) >\n")
    assert "**Inspecting**" not in actual
    assert "\x1b[1mInspecting\x1b[22m" in actual
    assert spoken == [tools.render_for_voice(narration)] * 2


def test_terminal_streamer_without_route_keeps_bare_header(capsys):
    """No route event (older caller): the header still renders."""
    import core.interface as interface

    streamer = interface._TerminalStreamer("AI >")
    streamer("reasoning", "hmm")
    streamer("content", "Hi")
    streamer.finish()

    out = capsys.readouterr().out
    assert "[Reasoning]" in out
    assert " | " not in out.split("[Reasoning]")[1].split("]")[0]


def test_terminal_streamer_collapsed_reasoning_shows_word_notice(
        capsys, monkeypatch):
    """Collapsed (Ctrl+O) reasoning shows the word-count notice, no body."""
    import core.interface as interface

    monkeypatch.setattr(interface.display_state, "is_expanded", lambda: False)
    streamer = interface._TerminalStreamer("AI >")
    streamer("reasoning_route", "testprov/fake-model")
    streamer("reasoning", "one two")
    streamer("reasoning", "three four five")
    streamer.finish()

    out = capsys.readouterr().out
    assert "[Reasoning | testprov/fake-model]" in out
    assert "one two" not in out
    assert ("[reasoning details collapsed: 5 words] "
            "Press Ctrl+O to expand.") in out
    assert out.index("collapsed: 5 words") < out.index("[End reasoning]")


def test_reasoning_route_precedes_each_reasoning_segment(monkeypatch):
    """The callback learns provider/model before the first reasoning delta."""
    events = []
    completions = _StreamCompletions([
        [
            _chunk(reasoning="Thi"),
            _chunk(reasoning="nking", finish="tool_calls"),
            _chunk(tool_calls=[_tool_frag(tc_id="call-1", name="read_file")]),
        ],
        [
            _chunk(reasoning="More"),
            _chunk(content="Done.", finish="stop"),
        ],
    ])

    _reply, _printed = _run(monkeypatch, completions,
                            on_delta=lambda k, t: events.append((k, t)))

    kinds = [k for k, _ in events]
    # One route + one bare-model event per reasoning segment, both before
    # that segment's text.
    assert events.count(("reasoning_route", "testprov/fake-model")) == 2
    assert events.count(("reasoning_model", "fake-model")) == 2
    assert kinds[0] == "reasoning_route"
    assert kinds[1] == "reasoning_model"
    assert kinds[2] == "reasoning"
    second = kinds.index("reasoning_route", 1)
    assert kinds[second + 1] == "reasoning_model"
    assert kinds[second + 2] == "reasoning"
    assert "".join(t for k, t in events if k == "reasoning") == "ThinkingMore"


def test_reasoning_route_absent_without_reasoning(monkeypatch):
    events = []
    completions = _StreamCompletions([[_chunk(content="Hello", finish="stop")]])

    _reply, _printed = _run(monkeypatch, completions,
                            on_delta=lambda k, t: events.append((k, t)))

    assert [k for k, _ in events] == ["content"]
    assert not any(k == "reasoning_route" for k, _ in events)


def test_end_to_end_streamed_turn_restores_the_original_ui(monkeypatch):
    """_ask_with_slots → _TerminalStreamer prints the original headers."""
    import core.interface as interface

    monkeypatch.setattr(interface.display_state, "is_expanded", lambda: True)
    completions = _StreamCompletions([[
        _chunk(reasoning="Thinking "),
        _chunk(reasoning="hard.\n"),
        _chunk(content="Hello"),
        _chunk(content=" there", finish="stop"),
    ]])
    streamer = interface._TerminalStreamer("AI >")
    client = _FakeClient(completions)
    monkeypatch.setattr(lc, "_make_client", lambda pid, api_key: client)
    monkeypatch.setattr(lc, "API_KEYS", {"testprov": ["key-1"]})
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        reply = lc._ask_with_slots(
            "do the thing", [], False, "system prompt",
            [{"provider_id": "testprov", "name": "fake-model",
              "max_tokens": 1024}],
            on_delta=streamer)
        interface._finish_streamed_reply(streamer, "AI >", reply)

    printed = buffer.getvalue().replace("\x1b[90m", "").replace("\x1b[0m", "")
    assert reply == "Hello there"
    assert "[Reasoning | testprov/fake-model]" in printed
    assert "Thinking hard." in printed
    # The reasoning block closes before the reply header; the answer streams
    # once under it and is never reprinted.
    assert printed.index("[End reasoning]") < printed.index("AI >")
    assert printed.count("AI >") == 1
    assert "Hello there" in printed
    assert "streamer" not in printed


def test_end_to_end_streamed_turn_collapsed_reasoning(monkeypatch):
    """Collapsed: the streamed turn shows the notice, never the body."""
    import core.interface as interface

    monkeypatch.setattr(interface.display_state, "is_expanded", lambda: False)
    completions = _StreamCompletions([[
        _chunk(reasoning="one two"),
        _chunk(reasoning=" three"),
        _chunk(content="The answer.", finish="stop"),
    ]])
    streamer = interface._TerminalStreamer("AI >")
    client = _FakeClient(completions)
    monkeypatch.setattr(lc, "_make_client", lambda pid, api_key: client)
    monkeypatch.setattr(lc, "API_KEYS", {"testprov": ["key-1"]})
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        reply = lc._ask_with_slots(
            "do the thing", [], False, "system prompt",
            [{"provider_id": "testprov", "name": "fake-model",
              "max_tokens": 1024}],
            on_delta=streamer)
        interface._finish_streamed_reply(streamer, "AI >", reply)

    printed = buffer.getvalue().replace("\x1b[90m", "").replace("\x1b[0m", "")
    assert reply == "The answer."
    assert "[Reasoning | testprov/fake-model]" in printed
    assert "one two" not in printed and "three" not in printed
    assert ("[reasoning details collapsed: 3 words] "
            "Press Ctrl+O to expand.") in printed
    assert "[The answer.]" not in printed and "The answer." in printed


def test_route_change_closes_the_open_reasoning_block(capsys):
    """A mid-turn slot/model switch starts a fresh labelled reasoning block."""
    import core.interface as interface

    streamer = interface._TerminalStreamer("AI >")
    streamer("reasoning_route", "provA/modA")
    streamer("reasoning", "first model\n")
    streamer("reasoning_route", "provB/modB")
    streamer("reasoning", "second model\n")
    streamer.finish()

    out = capsys.readouterr().out.replace("\x1b[90m", "").replace("\x1b[0m", "")
    assert "[Reasoning | provA/modA]" in out
    assert "[Reasoning | provB/modB]" in out
    assert out.count("[End reasoning]") == 2
    assert out.index("[End reasoning]") < out.index("[Reasoning | provB/modB]")


def test_end_reasoning_gets_its_own_line_after_streamed_body(capsys):
    import core.interface as interface

    streamer = interface._TerminalStreamer("AI >")
    streamer("reasoning_route", "provA/modA")
    streamer("reasoning", "no trailing newline")
    streamer.finish()

    out = capsys.readouterr().out.replace("\x1b[90m", "").replace("\x1b[0m", "")
    assert "no trailing newline[End reasoning]" not in out
    assert "no trailing newline\n[End reasoning]" in out


def test_buffered_fallback_without_reasoning_emits_no_empty_reasoning(
        monkeypatch):
    """The replay path must not fabricate an empty reasoning delta."""

    class _Msg:
        def model_dump(self, **_kw):
            return {"role": "assistant", "content": "buffered answer"}

    class _Raw:
        text = json.dumps({"choices": [{"message": {
            "role": "assistant", "content": "buffered answer"}}]})

        def parse(self):
            return SimpleNamespace(choices=[SimpleNamespace(
                message=_Msg(), finish_reason="stop")])

    class _Completions:
        def __init__(self):
            self.with_raw_response = self

        def create(self, **kwargs):
            if kwargs.get("stream"):
                raise TypeError("streaming not supported")
            return _Raw()

    events = []
    _reply, _printed = _run(monkeypatch, _Completions(),
                            on_delta=lambda k, t: events.append((k, t)))

    assert ("reasoning", "") not in events
    assert [k for k, _ in events] == ["content"]


def test_end_to_end_working_trace_precedes_tool_and_markdown_reply(monkeypatch):
    """The real request path keeps live narration and renders only the answer."""
    import core.interface as interface

    monkeypatch.setattr(interface.display_state, "is_expanded", lambda: True)
    narration = "Full suite green. Saving the delta-protocol fact to memory:"
    completions = _StreamCompletions([
        [
            _chunk(reasoning="The work is complete.\n"),
            _chunk(
                content=narration,
                tool_calls=[_tool_frag(
                    tc_id="call-1", name="save_memory", arguments="{}")],
                finish="tool_calls",
            ),
        ],
        [_chunk(content="**Saved.**\n\n- Ready", finish="stop")],
    ])
    client = _FakeClient(completions)
    monkeypatch.setattr(lc, "_make_client", lambda pid, api_key: client)
    monkeypatch.setattr(lc, "API_KEYS", {"testprov": ["key-1"]})

    def dispatch(_tc, voice=False, should_cancel=None):
        print("[TOOL: save_memory]")
        return "tool output"

    monkeypatch.setattr(lc, "_dispatch_tool", dispatch)
    streamer = interface._TerminalStreamer("AI >")
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        reply = lc._ask_with_slots(
            "do the thing", [], False, "system prompt",
            [{"provider_id": "testprov", "name": "fake-model",
              "max_tokens": 1024}],
            on_delta=streamer)
        interface._finish_streamed_reply(streamer, "AI >", reply)

    printed = buffer.getvalue()
    assert reply == "**Saved.**\n\n- Ready"
    assert narration not in reply
    assert printed.count(narration) == 1
    assert printed.index("[End reasoning]") < printed.index(narration)
    assert printed.index(narration) < printed.index("[TOOL: save_memory]")
    assert printed.index("[TOOL: save_memory]") < printed.index("AI >")
    assert "**Saved.**" not in printed
    assert "\x1b[1mSaved.\x1b[22m" in printed
    assert "\x1b[32m•\x1b[0m Ready" in printed
    assert lc.get_last_response_metadata()["working_trace"] == narration


def test_finish_renders_an_interrupted_partial_reply(capsys):
    """Buffering for Markdown must not hide a reply when streaming stops."""
    import core.interface as interface

    streamer = interface._TerminalStreamer("AI >")
    streamer("content", "**Partial")
    streamer("content", " reply**")
    streamer.finish()

    out = capsys.readouterr().out
    assert "AI >" in out
    assert "**Partial reply**" not in out
    assert "\x1b[1mPartial reply\x1b[22m" in out


def test_narration_only_reply_is_not_printed_twice(capsys):
    """A narration fallback answer must not repeat the automatic live trace."""
    import core.interface as interface

    streamer = interface._TerminalStreamer("AI >")
    streamer("content", "Only working narration.")
    streamer("tool_call", "read_file")
    narration_only = interface._finish_streamed_reply(
        streamer, "AI >", "Only working narration.")

    out = capsys.readouterr().out
    assert narration_only is True
    assert out.count("Only working narration.") == 1
    assert "AI >" not in out


def test_terminal_streamer_flushes_narration_before_the_first_tool_call(capsys):
    """Narration is shown at the tool boundary, even before answer text."""
    import core.interface as interface

    streamer = interface._TerminalStreamer("AI >")
    streamer("content", "I will inspect the parser next.")
    streamer("tool_call", "read_file")

    out = capsys.readouterr().out
    assert "I will inspect the parser next." in out
    assert streamer._working_parts == ["I will inspect the parser next."]
    assert not streamer._content_parts



def _helper_completion(events):
    """Return a fake shared completion that proves the callback reaches it."""
    def complete(_client, _kwargs, on_delta):
        assert on_delta is not None
        on_delta("reasoning", "Recovered thinking")
        on_delta("content", "Recovered answer")
        return (
            {"content": "Recovered answer", "tool_calls": []},
            "stop",
            {"choices": [{"message": {"content": "Recovered answer"}}]},
        )
    return complete


def test_delegate_subtask_forwards_on_delta_to_shared_completion(monkeypatch):
    """Delegation keeps the post-streaming helper path, not raw buffered calls."""
    import llm_client
    from core import tools

    events = []
    monkeypatch.setattr(llm_client, "API_KEYS", {"openrouter": ["key"]})
    monkeypatch.setattr(llm_client, "_create_completion", _helper_completion(events))
    monkeypatch.setattr(
        llm_client, "_sanitize_messages_for_provider",
        lambda messages, *_args, **_kwargs: list(messages),
    )
    monkeypatch.setattr(tools, "OpenAI", lambda **_kwargs: object())
    monkeypatch.setattr(tools, "get_subagent_rotation", lambda _level: [{
        "provider_id": "openrouter",
        "name": "fake-delegate",
        "tier": "high",
        "max_tokens": 256,
    }])
    monkeypatch.setattr(tools.display_state, "is_expanded", lambda: False)
    monkeypatch.setattr(tools, "runtime_context_block", lambda: "")
    monkeypatch.setattr(tools, "log_write", lambda *_args: None)
    monkeypatch.setattr(tools.runtime_log, "log_delegate_request",
                        lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tools.runtime_log, "log_delegate_report",
                        lambda *_args, **_kwargs: None)

    with redirect_stdout(io.StringIO()):
        report = tools.delegate_subtask(
            task="stream this helper",
            intelligence="high",
            available_tools=[],
            tool_call_iterations=0,
            on_delta=lambda kind, text: events.append((kind, text)),
        )

    assert "Recovered answer" in report
    assert events == [
        ("reasoning", "Recovered thinking"),
        ("content", "Recovered answer"),
    ]


def test_ask_ai_simple_forwards_on_delta_to_shared_completion(monkeypatch):
    """The lightweight internal helper streams when its caller supplies a sink."""
    import llm_client
    from core import tools

    events = []
    monkeypatch.setattr(llm_client, "API_KEYS", {"groq": ["key"]})
    monkeypatch.setattr(llm_client, "_create_completion", _helper_completion(events))
    monkeypatch.setattr("openai.OpenAI", lambda **_kwargs: object())

    answer = tools.ask_ai_simple(
        "stream this helper",
        model_name="gpt",
        on_delta=lambda kind, text: events.append((kind, text)),
    )

    assert answer == "Recovered answer"
    assert events == [
        ("reasoning", "Recovered thinking"),
        ("content", "Recovered answer"),
    ]
