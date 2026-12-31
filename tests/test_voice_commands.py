"""Tests for the three independent voice controls.

``/listen``, ``/autolisten`` and ``/speak`` split what the single
``tts_enabled`` flag used to do:

* ``/listen``     — one-shot STT capture dropped into the input field for
                    editing before it is sent (no config flag at all),
* ``/autolisten`` — the mic loop that listens and sends automatically
                    (new config key ``autolisten``),
* ``/speak``      — spoken replies (the historical ``tts_enabled`` key,
                    which the reply pipeline and the permission gate read).

The contract pinned here: each command moves exactly its own flag,
reports its state on request, and never touches the other two.
"""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
if os.path.join(REPO_ROOT, "core") not in sys.path:
    sys.path.insert(0, os.path.join(REPO_ROOT, "core"))

from core import app_config  # noqa: E402
from core import speech  # noqa: E402
import core.interface as interface  # noqa: E402
import core.input_handler as ih  # noqa: E402


@pytest.fixture()
def store(monkeypatch):
    """An in-memory config.json for the command handlers.

    The handlers must behave as if it were the real file: a merged write
    on every switch, a fresh read on every status/toggle (they call
    ``_read_config`` for that, so it has to read the same store).
    """
    data = {"tts_enabled": False, "autolisten": False}

    def fake_update(**kwargs):
        data.update(kwargs)
        return dict(data)

    monkeypatch.setattr(interface, "_update_config", fake_update)
    monkeypatch.setattr(interface, "_read_config", lambda: dict(data))
    monkeypatch.setattr(interface, "config", dict(data))
    return data


# ---------------------------------------------------------------- /autolisten

def test_autolisten_moves_only_its_own_flag(store):
    assert interface._handle_autolisten_command("/autolisten true") is True
    assert store["autolisten"] is True
    assert store["tts_enabled"] is False  # /speak untouched

    assert interface._handle_autolisten_command("/autolisten false") is True
    assert store["autolisten"] is False


def test_autolisten_aliases_and_toggle(store, capsys):
    assert interface._handle_autolisten_command("/autolisten on") is True
    assert store["autolisten"] is True
    assert interface._handle_autolisten_command("autolisten off") is True  # bare form
    assert store["autolisten"] is False

    assert interface._handle_autolisten_command("/autolisten toggle") is True
    assert store["autolisten"] is True
    assert interface._handle_autolisten_command("/autolisten toggle") is True
    assert store["autolisten"] is False


def test_autolisten_status_reports_state(store, capsys):
    interface._handle_autolisten_command("/autolisten true")
    capsys.readouterr()
    assert interface._handle_autolisten_command("/autolisten status") is True
    assert "Autolisten: ON" in capsys.readouterr().out

    interface._handle_autolisten_command("/autolisten off")
    capsys.readouterr()
    interface._handle_autolisten_command("/autolisten")
    assert "Autolisten: OFF" in capsys.readouterr().out


def test_autolisten_unknown_argument_is_consumed_with_usage(store, capsys):
    assert interface._handle_autolisten_command("/autolisten banana") is True
    assert "Usage:" in capsys.readouterr().out


def test_autolisten_leaves_other_commands_alone(store):
    assert interface._handle_autolisten_command("/notify true") is False
    assert interface._handle_autolisten_command("/help") is False
    assert store == {"tts_enabled": False, "autolisten": False}


# -------------------------------------------------------------------- /speak

def test_speak_moves_only_its_own_flag(store):
    assert interface._handle_speak_command("/speak true") is True
    assert store["tts_enabled"] is True
    assert store["autolisten"] is False  # /autolisten untouched

    assert interface._handle_speak_command("/speak false") is True
    assert store["tts_enabled"] is False


def test_speak_aliases_and_toggle(store):
    assert interface._handle_speak_command("/speak on") is True
    assert store["tts_enabled"] is True
    assert interface._handle_speak_command("/speak toggle") is True
    assert store["tts_enabled"] is False
    assert interface._handle_speak_command("/speak enable") is True
    assert store["tts_enabled"] is True


def test_speak_status_reports_state(store, capsys):
    interface._handle_speak_command("/speak true")
    capsys.readouterr()
    assert interface._handle_speak_command("/speak status") is True
    assert "Speak: ON" in capsys.readouterr().out

    interface._handle_speak_command("/speak off")
    capsys.readouterr()
    interface._handle_speak_command("/speak")
    assert "Speak: OFF" in capsys.readouterr().out


def test_speak_unknown_argument_is_consumed_with_usage(store, capsys):
    assert interface._handle_speak_command("/speak banana") is True
    assert "Usage:" in capsys.readouterr().out


def test_bare_speak_stays_chat(store):
    # "/speak" is slash-only: bare "speak ..." is ordinary chat language
    # ("speak hindi with me") and must reach the model, not the handler.
    assert interface._handle_speak_command("speak louder please") is False
    assert store == {"tts_enabled": False, "autolisten": False}


def test_speak_leaves_other_commands_alone(store):
    assert interface._handle_speak_command("/notify false") is False
    assert interface._handle_speak_command("/autolisten true") is False


# -------------------------------------------------------------- independence

def test_flags_are_independent_both_ways(store):
    assert interface._handle_speak_command("/speak true") is True
    assert interface._handle_autolisten_command("/autolisten true") is True
    assert store["tts_enabled"] and store["autolisten"]
class _FakeSession:
    """Records what get_interactive_input asks the prompt toolkit."""

    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def prompt(self, message, default=None):
        # ``message`` arrives ANSI-wrapped by get_interactive_input; the
        # prefill contract is about ``default``, so only that is pinned.
        self.calls.append(default)
        return self.reply


def test_prefill_reaches_prompt_toolkit(monkeypatch):
    fake = _FakeSession("  corrected text  ")
    monkeypatch.setattr(ih, "_HAS_PROMPT_TOOLKIT", True)
    monkeypatch.setattr(ih, "_pt_session", fake)

    result = ih.get_interactive_input("YOU > ", prefill="hello world")

    assert result == "corrected text"  # cleaned, as always
    assert fake.calls == ["hello world"]


def test_no_prefill_prompts_without_default(monkeypatch):
    fake = _FakeSession("typed")
    monkeypatch.setattr(ih, "_HAS_PROMPT_TOOLKIT", True)
    monkeypatch.setattr(ih, "_pt_session", fake)

    ih.get_interactive_input("YOU > ")

    assert fake.calls == [None]

def test_prefill_ignored_without_a_terminal(monkeypatch):
    # A piped session has no mic and no editable line: prefill is dropped,
    # and plain input() is used exactly as before.
    monkeypatch.setattr(ih, "_HAS_PROMPT_TOOLKIT", False)
    monkeypatch.setattr(ih, "_stdin_is_tty", lambda: False)
    monkeypatch.setattr("builtins.input", lambda prompt="": "piped line\n")

    assert ih.get_interactive_input("YOU > ", prefill="hello") == "piped line"


# ------------------------------------------------------------------- config

def test_autolisten_is_a_default_config_key():
    assert app_config.DEFAULT_CONFIG["autolisten"] is False
    assert app_config.DEFAULT_CONFIG["tts_enabled"] is False


# ----------------------------------------------------------------- /setvoice

HEYGEN_ROUTE = "openrouter/heygen/heygen-voice-1-turbo:free"
NVIDIA_ROUTE = "nvidia/nvidia/test-speech"


def test_setvoice_prompts_for_model_and_both_voices(store, monkeypatch, capsys):
    answers = iter(["1", "bram", "en-GB-SoniaNeural"])
    calls = []

    def fake_input(prompt, prefill=""):
        calls.append((prompt, prefill))
        return next(answers)

    monkeypatch.setattr(interface, "get_interactive_input", fake_input)

    assert interface._handle_setvoice_command("/setvoice") is True
    assert store["speech_provider"] == "auto"
    assert store["speech_model"] == HEYGEN_ROUTE
    assert store["speech_voices"][HEYGEN_ROUTE] == "bram"
    assert store["edge_tts_voice"] == "en-GB-SoniaNeural"
    assert store["tts_enabled"] is False
    assert store["autolisten"] is False
    assert [call[1] for call in calls] == [
        "1", "nadine", "en-US-AndrewNeural"]
    assert "Voices saved" in capsys.readouterr().out


def test_setvoice_edge_option_is_selectable(store, monkeypatch):
    answers = iter(["2", "en-GB-SoniaNeural"])
    monkeypatch.setattr(
        interface, "get_interactive_input", lambda *args, **kwargs: next(answers))

    assert interface._handle_setvoice_command("/setvoice") is True
    assert store["speech_provider"] == "edge-tts"
    assert store["speech_model"] == HEYGEN_ROUTE  # kept for later cloud mode
    assert store["edge_tts_voice"] == "en-GB-SoniaNeural"


def test_setvoice_blank_answers_keep_current_values(store, monkeypatch):
    store.update(
        speech_provider="auto",
        speech_model=HEYGEN_ROUTE,
        speech_voices={HEYGEN_ROUTE: "noelle"},
        edge_tts_voice="en-IN-NeerjaNeural",
    )
    answers = iter(["", "   ", ""])
    monkeypatch.setattr(
        interface, "get_interactive_input", lambda *args, **kwargs: next(answers))

    assert interface._handle_setvoice_command("/setvoice") is True
    assert store["speech_provider"] == "auto"
    assert store["speech_model"] == HEYGEN_ROUTE
    assert store["speech_voices"][HEYGEN_ROUTE] == "noelle"
    assert store["edge_tts_voice"] == "en-IN-NeerjaNeural"


def test_setvoice_rejects_an_unknown_model_without_saving(
        store, monkeypatch, capsys):
    answers = iter(["banana", "2", "en-US-AvaNeural"])
    monkeypatch.setattr(
        interface, "get_interactive_input", lambda *args, **kwargs: next(answers))

    assert interface._handle_setvoice_command("/setvoice") is True
    assert store["speech_provider"] == "edge-tts"
    assert "Choose 1-2" in capsys.readouterr().out


def test_setvoice_cancellation_does_not_save_a_partial_change(store, monkeypatch, capsys):
    answers = iter(["1", "bram", KeyboardInterrupt()])

    def fake_input(*args, **kwargs):
        answer = next(answers)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(interface, "get_interactive_input", fake_input)
    before = dict(store)

    assert interface._handle_setvoice_command("/setvoice") is True
    assert store == before
    assert "settings unchanged" in capsys.readouterr().out


def test_setvoice_status_does_not_prompt(store, monkeypatch, capsys):
    store.update(
        speech_provider="edge-tts",
        speech_model=HEYGEN_ROUTE,
        speech_voices={HEYGEN_ROUTE: "tabitha"},
        edge_tts_voice="en-US-AvaNeural",
    )
    monkeypatch.setattr(
        interface, "get_interactive_input",
        lambda *args, **kwargs: pytest.fail("status must not prompt"))

    assert interface._handle_setvoice_command("/setvoice status") is True
    output = capsys.readouterr().out
    assert "Default speech: edge-tts only" in output
    assert f"Cloud model (when enabled): {HEYGEN_ROUTE}" in output
    assert "Model voice: tabitha" in output
    assert "edge-tts voice: en-US-AvaNeural" in output


def test_setvoice_status_migrates_the_legacy_heygen_config(
        store, monkeypatch, capsys):
    store.update(
        speech_provider="heygen",
        heygen_voice="bram",
        edge_tts_voice="en-US-AvaNeural",
    )
    monkeypatch.setattr(
        interface, "get_interactive_input",
        lambda *args, **kwargs: pytest.fail("status must not prompt"))

    assert interface._handle_setvoice_command("/setvoice status") is True
    output = capsys.readouterr().out
    assert f"Default speech: {HEYGEN_ROUTE}" in output
    assert "Model voice: bram" in output


def test_setvoice_lists_multiple_providers_models_and_voice_numbers(
        store, monkeypatch, capsys):
    heygen = dict(speech.models.SPEECH_MODEL_SLOTS[0])
    nvidia = {
        "provider_id": "nvidia",
        "name": "nvidia/test-speech",
        "label": "Test NVIDIA Speech",
        "api": "openai-speech",
        "voices": ("nova", "ember"),
        "default_voice": "nova",
        "response_format": "mp3",
    }
    monkeypatch.setattr(
        speech.models, "SPEECH_MODEL_SLOTS", [heygen, nvidia])
    answers = iter(["2", "2", "en-GB-SoniaNeural"])
    monkeypatch.setattr(
        interface, "get_interactive_input", lambda *args, **kwargs: next(answers))

    assert interface._handle_setvoice_command("/setvoice") is True
    assert store["speech_model"] == NVIDIA_ROUTE
    assert store["speech_voices"][NVIDIA_ROUTE] == "ember"
    output = capsys.readouterr().out
    assert "openrouter:" in output
    assert "nvidia:" in output
    assert "Test NVIDIA Speech" in output
    assert "voices: nova, ember" in output


def test_bare_setvoice_stays_chat(store):
    assert interface._handle_setvoice_command("setvoice") is False
    assert interface._handle_setvoice_command("/speak status") is False


def test_voice_names_and_provider_are_default_config_keys():
    assert app_config.DEFAULT_CONFIG["speech_provider"] == "auto"
    assert app_config.DEFAULT_CONFIG["speech_model"] == ""
    assert app_config.DEFAULT_CONFIG["speech_voices"] == {}
    assert app_config.DEFAULT_CONFIG["edge_tts_voice"] == "en-US-AndrewNeural"
    assert app_config.parse_speech_provider("1") == "auto"
    assert app_config.parse_speech_provider("openrouter") == "auto"
    assert app_config.parse_speech_provider("heygen") == "auto"
    assert app_config.parse_speech_provider("2") == "edge-tts"
    assert app_config.parse_speech_provider("edge") == "edge-tts"
    assert app_config.parse_speech_provider("invalid") is None


def test_typed_setvoice_runs_in_chat_loop_and_help_lists_it(
        store, monkeypatch, capsys, tmp_path):
    """Exercise the actual command dispatch, not only the handler in isolation."""
    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps({
        "tts_enabled": False,
        "autolisten": False,
        "autonomous": False,
        "notify": False,
        "show_details": False,
        "stt_path": "",
    }), encoding="utf-8")
    monkeypatch.setattr(interface, "CONFIG_PATH", str(config_file))
    monkeypatch.setattr(interface, "HAS_STT", False)
    monkeypatch.setattr(interface, "HAS_TTS", False)
    monkeypatch.setattr(interface, "_start_background_diagnosis", lambda: None)
    monkeypatch.setattr(interface, "_other_sessions", lambda: [])
    monkeypatch.setattr(interface, "_start_whatsapp_runtime", lambda: False)
    monkeypatch.setattr(interface, "_notify_plugin_setups", lambda: None)
    monkeypatch.setattr(
        interface, "ask_ai",
        lambda *args, **kwargs: pytest.fail("a slash command reached the model"))

    answers = iter([
        "/setvoice",
        "2",                    # Edge-only default
        "en-GB-SoniaNeural",  # Edge voice
        "/help",
    ])

    def fake_input(prompt, prefill=""):
        try:
            return next(answers)
        except StopIteration:
            raise EOFError

    monkeypatch.setattr(interface, "get_interactive_input", fake_input)
    interface.chat_loop()

    output = capsys.readouterr().out
    assert store["speech_provider"] == "edge-tts"
    assert store["edge_tts_voice"] == "en-GB-SoniaNeural"
    assert "Voices saved" in output
    assert "/setvoice [status]" in output


def test_python_core_entrypoint_prefers_core_interface_over_root_shadow(tmp_path):
    """A stray root interface.py must not hide the real slash commands."""
    core_dir = tmp_path / "core"
    core_dir.mkdir()
    entrypoint_source = Path(REPO_ROOT) / "core" / "__main__.py"
    (core_dir / "__main__.py").write_text(
        entrypoint_source.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "interface.py").write_text(
        "# stale root shadow\n", encoding="utf-8")
    (core_dir / "interface.py").write_text(
        "# real implementation\n", encoding="utf-8")

    probe = (
        "import importlib.util, runpy\n"
        "runpy.run_path('core/__main__.py', run_name='entrypoint_path_test')\n"
        "print(importlib.util.find_spec('interface').origin)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=15,
    )

    assert result.returncode == 0, result.stderr
    resolved = result.stdout.strip().splitlines()[-1]
    assert os.path.samefile(resolved, core_dir / "interface.py")


# ---------------------------------------------------------- startup greeting

def _run_startup_voice_case(monkeypatch, tmp_path, autolisten, speak_on):
    """Run the real startup path until the first input raises EOF."""
    config_data = {
        "tts_enabled": speak_on,
        "autolisten": autolisten,
        "autonomous": False,
        "notify": False,
        "show_details": False,
        "stt_path": "",
    }
    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps(config_data), encoding="utf-8")
    monkeypatch.setattr(interface, "CONFIG_PATH", str(config_file))
    monkeypatch.setattr(interface, "config", dict(config_data))
    monkeypatch.setattr(interface, "HAS_TTS", True)
    # Keep the post-startup path on typed input even when autolisten is on;
    # these tests are about the greeting gate, not the microphone loop.
    monkeypatch.setattr(interface, "HAS_STT", False)
    monkeypatch.setattr(interface, "_start_background_diagnosis", lambda: None)
    monkeypatch.setattr(interface, "_get_diag_history", lambda: None)
    monkeypatch.setattr(interface, "_other_sessions", lambda: [])
    monkeypatch.setattr(interface, "_start_whatsapp_runtime", lambda: False)
    monkeypatch.setattr(interface, "_notify_plugin_setups", lambda: None)

    def eof_input(*args, **kwargs):
        raise EOFError

    monkeypatch.setattr(interface, "get_interactive_input", eof_input)
    ai_calls = []
    spoken = []

    def fake_ask_ai(prompt, history=None, voice=False, on_delta=None):
        ai_calls.append((prompt, history, voice))
        return "Hello, Sir."

    monkeypatch.setattr(interface, "ask_ai", fake_ask_ai)
    monkeypatch.setattr(
        interface, "speak",
        lambda text, block=False: spoken.append((text, block)))
    interface.chat_loop()
    return ai_calls, spoken


@pytest.mark.parametrize("autolisten,speak_on", [
    (False, True),   # /speak alone must not greet on app startup
    (True, False),   # autolisten alone has no spoken-output permission
])
def test_startup_greeting_requires_both_voice_flags(
        monkeypatch, tmp_path, autolisten, speak_on):
    ai_calls, spoken = _run_startup_voice_case(
        monkeypatch, tmp_path, autolisten, speak_on)
    assert ai_calls == []
    assert spoken == []


def test_autolisten_with_speak_gets_the_startup_greeting(
        monkeypatch, tmp_path):
    ai_calls, spoken = _run_startup_voice_case(
        monkeypatch, tmp_path, autolisten=True, speak_on=True)

    assert len(ai_calls) == 1
    prompt, _history, voice = ai_calls[0]
    assert "Start the conversation naturally" in prompt
    assert voice is True
    assert spoken == [("Hello, Sir.", True)]


# -------------------------------------------------------------- /speaklatest

def _patch_speaklatest_env(monkeypatch, latest_reply="", spoken="",
                            cached=False):
    """Deterministic /speaklatest state: MPV present, controlled cache."""
    monkeypatch.setattr(interface, "HAS_MPV", True)
    monkeypatch.setattr(interface, "_LATEST_REPLY_TEXT", latest_reply)
    monkeypatch.setattr(
        interface.speech, "has_latest_speech", lambda: cached)
    monkeypatch.setattr(
        interface.speech, "latest_spoken_text", lambda: spoken)


def test_speaklatest_replays_cached_audio_even_when_speak_is_off(
        store, monkeypatch):
    store["tts_enabled"] = False
    _patch_speaklatest_env(
        monkeypatch, latest_reply="the reply", spoken="the reply", cached=True)
    replayed = []
    monkeypatch.setattr(
        interface.speech, "replay_latest_speech",
        lambda: replayed.append(1) or speech.SpeechResult(True, False))
    monkeypatch.setattr(
        interface, "speak",
        lambda *args, **kwargs: pytest.fail("replay must not synthesize"))

    assert interface._handle_speaklatest_command("/speaklatest") is True
    assert replayed == [1]


def test_speaklatest_replays_a_fresh_cache_without_synthesis(
        store, monkeypatch):
    store["tts_enabled"] = True
    _patch_speaklatest_env(
        monkeypatch, latest_reply="current reply",
        spoken="current reply", cached=True)
    replayed = []
    monkeypatch.setattr(
        interface.speech, "replay_latest_speech",
        lambda: replayed.append(1) or speech.SpeechResult(True, False))
    monkeypatch.setattr(
        interface, "speak",
        lambda *args, **kwargs: pytest.fail("replay must not synthesize"))

    assert interface._handle_speaklatest_command("/speaklatest") is True
    assert replayed == [1]


def test_speaklatest_synthesizes_on_demand_when_nothing_was_spoken(
        store, monkeypatch, capsys):
    store["tts_enabled"] = False
    _patch_speaklatest_env(
        monkeypatch, latest_reply="Fresh unspoken reply.", cached=False)
    monkeypatch.setattr(
        interface.speech, "replay_latest_speech",
        lambda: pytest.fail("an empty buffer must not start MPV"))
    spoken = []

    def fake_speak(text, block=False):
        spoken.append((text, block))
        return "OK"

    monkeypatch.setattr(interface, "speak", fake_speak)

    assert interface._handle_speaklatest_command("/speaklatest") is True
    assert spoken == [("Fresh unspoken reply.", True)]
    assert "Synthesizing" in capsys.readouterr().out


def test_speaklatest_synthesizes_when_the_cache_is_stale(
        store, monkeypatch):
    # The cache holds an older spoken reply while a newer one was never
    # spoken: the latest reply must be synthesized, not the stale audio.
    store["tts_enabled"] = True
    _patch_speaklatest_env(
        monkeypatch, latest_reply="newer reply",
        spoken="older reply", cached=True)
    monkeypatch.setattr(
        interface.speech, "replay_latest_speech",
        lambda: pytest.fail("stale audio must not be replayed"))
    spoken = []
    monkeypatch.setattr(
        interface, "speak",
        lambda text, block=False: spoken.append((text, block)) or "OK")

    assert interface._handle_speaklatest_command("/speaklatest") is True
    assert spoken == [("newer reply", True)]


def test_speaklatest_warns_when_no_reply_is_available(
        store, monkeypatch, capsys):
    store["tts_enabled"] = True
    _patch_speaklatest_env(monkeypatch, latest_reply="", cached=False)
    monkeypatch.setattr(
        interface, "speak",
        lambda *args, **kwargs: pytest.fail("nothing to synthesize"))

    assert interface._handle_speaklatest_command("/speaklatest") is True
    assert "no reply is available" in capsys.readouterr().out


def test_speaklatest_reports_replay_failure(store, monkeypatch, capsys):
    store["tts_enabled"] = True
    _patch_speaklatest_env(
        monkeypatch, latest_reply="the reply", spoken="the reply", cached=True)
    monkeypatch.setattr(
        interface.speech, "replay_latest_speech",
        lambda: speech.SpeechResult(False, False, "MPV replay failed"))

    assert interface._handle_speaklatest_command("/speaklatest") is True
    assert "MPV replay failed" in capsys.readouterr().out


def test_speaklatest_ctrl_c_warns_without_leaving_the_chat_loop(
        store, monkeypatch, capsys):
    store["tts_enabled"] = True
    _patch_speaklatest_env(
        monkeypatch, latest_reply="the reply", spoken="the reply", cached=True)

    def interrupt_replay():
        raise KeyboardInterrupt

    monkeypatch.setattr(interface.speech, "replay_latest_speech", interrupt_replay)
    assert interface._handle_speaklatest_command("/speaklatest") is True
    assert "Replay interrupted" in capsys.readouterr().out


def test_speaklatest_reports_synthesis_failure(store, monkeypatch, capsys):
    store["tts_enabled"] = False
    _patch_speaklatest_env(monkeypatch, latest_reply="a reply", cached=False)
    monkeypatch.setattr(
        interface, "speak",
        lambda text, block=False: "[ERROR] every speech route failed")

    assert interface._handle_speaklatest_command("/speaklatest") is True
    out = capsys.readouterr().out
    assert "did not finish" in out
    assert "[ERROR] every speech route failed" in out


def test_speaklatest_reports_interrupted_synthesis(store, monkeypatch, capsys):
    store["tts_enabled"] = False
    _patch_speaklatest_env(monkeypatch, latest_reply="a reply", cached=False)
    monkeypatch.setattr(interface, "speak", lambda text, block=False: "Interrupted")

    assert interface._handle_speaklatest_command("/speaklatest") is True
    assert "Interrupted" in capsys.readouterr().out


def test_speaklatest_rejects_arguments_and_leaves_other_commands_alone(
        store, capsys):
    assert interface._handle_speaklatest_command("/speaklatest now") is True
    assert "Usage: /speaklatest" in capsys.readouterr().out
    assert interface._handle_speaklatest_command("/speak") is False
    assert interface._handle_speaklatest_command("speaklatest") is False


def test_speaklatest_is_terminal_only_in_help_and_completion(capsys):
    from core import slash_commands

    assert "/speaklatest" in slash_commands.completion_commands()
    assert "speaklatest" in {
        item["name"] for item in slash_commands.TERMINAL_SLASH_COMMANDS}
    assert "speaklatest" not in {
        item["name"] for item in slash_commands.public_commands()}
    assert "/speaklatest" not in slash_commands.command_help()

    interface._show_help()
    assert "/speaklatest" in capsys.readouterr().out


def test_speaklatest_runs_in_real_chat_loop_without_inference(
        store, monkeypatch, tmp_path):
    store["tts_enabled"] = True
    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps({
        "tts_enabled": True,
        "autolisten": False,
        "autonomous": False,
        "notify": False,
        "show_details": False,
        "stt_path": "",
    }), encoding="utf-8")
    monkeypatch.setattr(interface, "CONFIG_PATH", str(config_file))
    monkeypatch.setattr(interface, "HAS_STT", False)
    monkeypatch.setattr(interface, "HAS_MPV", True)
    monkeypatch.setattr(interface, "_start_background_diagnosis", lambda: None)
    monkeypatch.setattr(interface, "_other_sessions", lambda: [])
    monkeypatch.setattr(interface, "_start_whatsapp_runtime", lambda: False)
    monkeypatch.setattr(interface, "_notify_plugin_setups", lambda: None)
    _patch_speaklatest_env(
        monkeypatch, latest_reply="the reply", spoken="the reply", cached=True)
    replayed = []
    monkeypatch.setattr(
        interface.speech, "replay_latest_speech",
        lambda: replayed.append(1) or speech.SpeechResult(True, False))
    monkeypatch.setattr(
        interface, "ask_ai",
        lambda *args, **kwargs: pytest.fail("/speaklatest reached inference"))

    answers = iter(["/speaklatest"])

    def fake_input(*args, **kwargs):
        try:
            return next(answers)
        except StopIteration:
            raise EOFError

    monkeypatch.setattr(interface, "get_interactive_input", fake_input)
    interface.chat_loop()
    assert replayed == [1]
