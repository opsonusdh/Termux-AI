"""Focused tests for registry-driven speech and its edge-tts fallback."""
import io
import os
import sys
import time

import pytest
import requests

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
if os.path.join(REPO_ROOT, "core") not in sys.path:
    sys.path.insert(0, os.path.join(REPO_ROOT, "core"))

from core import speech  # noqa: E402
from core import tools  # noqa: E402


class FakeResponse:
    def __init__(self, status=200, chunks=(), body="", headers=None):
        self.status_code = status
        self._chunks = list(chunks)
        self.text = body
        self.headers = headers or {}
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True

    def iter_content(self, chunk_size=16384):
        assert chunk_size == 16384
        yield from self._chunks


@pytest.fixture(autouse=True)
def clear_key_parks(monkeypatch):
    monkeypatch.setattr(
        speech.app_config, "load_config",
        lambda: {"speech_provider": "auto"},
    )
    speech._KEY_UNLOCK.clear()
    speech._DEAD_KEYS.clear()
    speech._BAD_SPEECH_MODELS.clear()
    speech._LATEST_SPEECH = ()
    speech._CAPTURE_STATE.current = None
    yield
    speech._KEY_UNLOCK.clear()
    speech._DEAD_KEYS.clear()
    speech._BAD_SPEECH_MODELS.clear()
    speech._LATEST_SPEECH = ()
    speech._CAPTURE_STATE.current = None


def install_keys(monkeypatch, keys):
    """Use a deterministic first-available key selector with fake secrets."""
    def next_key(provider, model, excluded):
        assert provider == "openrouter"
        assert model == speech.HEYGEN_MODEL
        return next((key for key in keys if key not in excluded), None)

    monkeypatch.setattr(
        speech, "_key_runtime", lambda: ({"openrouter": list(keys)}, next_key))


def install_post(monkeypatch, responses):
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        response = responses[len(calls) - 1]
        if isinstance(response, BaseException):
            raise response
        return response

    monkeypatch.setattr(speech.requests, "post", post)
    return calls


def test_heygen_success_uses_requested_model_voice_and_one_key(monkeypatch):
    install_keys(monkeypatch, ["fake-a", "fake-b"])
    calls = install_post(monkeypatch, [FakeResponse(200)])
    monkeypatch.setattr(
        speech, "_play_audio_response",
        lambda response, slot: speech.SpeechResult(True, False))

    result = speech.play_heygen("Hello", "bram")

    assert result.played is True
    assert result.use_edge is False
    assert len(calls) == 1
    url, kwargs = calls[0]
    assert url == speech.HEYGEN_SPEECH_URL
    assert kwargs["json"] == {
        "model": "heygen/heygen-voice-1-turbo:free",
        "input": "Hello",
        "voice": "bram",
        "response_format": "pcm",
    }
    assert kwargs["headers"]["Authorization"] == "Bearer fake-a"
    assert kwargs["stream"] is True


def test_every_rate_limited_key_is_tried_once_then_parked(monkeypatch):
    keys = ["fake-a", "fake-b", "fake-c"]
    install_keys(monkeypatch, keys)
    reset_ms = int((time.time() + 3600) * 1000)
    calls = install_post(monkeypatch, [
        FakeResponse(429, body="{}", headers={"X-RateLimit-Reset": str(reset_ms)})
        for _ in keys
    ])

    result = speech.play_heygen("Hello", "nadine")

    assert result.played is False
    assert result.use_edge is True
    assert len(calls) == 3
    attempted = [call[1]["headers"]["Authorization"] for call in calls]
    assert attempted == [f"Bearer {key}" for key in keys]
    assert set(speech._KEY_UNLOCK) == {
        ("openrouter", speech.HEYGEN_MODEL, key) for key in keys
    }

    # A second reply does not hammer keys that are parked until their reset.
    again = speech.play_heygen("Hello again", "nadine")
    assert again.use_edge is True
    assert len(calls) == 3


def test_success_on_second_key_stops_before_third(monkeypatch):
    install_keys(monkeypatch, ["fake-a", "fake-b", "fake-c"])
    calls = install_post(monkeypatch, [FakeResponse(500), FakeResponse(200)])
    monkeypatch.setattr(
        speech, "_play_audio_response",
        lambda response, slot: speech.SpeechResult(True, False))

    result = speech.play_heygen("Hello", "nadine")

    assert result.played is True
    assert len(calls) == 2


def test_network_failure_moves_to_next_key(monkeypatch):
    install_keys(monkeypatch, ["fake-a", "fake-b"])
    calls = install_post(monkeypatch, [requests.Timeout("slow"), FakeResponse(200)])
    monkeypatch.setattr(
        speech, "_play_audio_response",
        lambda response, slot: speech.SpeechResult(True, False))

    assert speech.play_heygen("Hello", "nadine").played is True
    assert len(calls) == 2


class FakeStdin:
    def __init__(self):
        self.data = bytearray()
        self.closed = False

    def write(self, chunk):
        self.data.extend(chunk)

    def close(self):
        self.closed = True


class FakePlayer:
    def __init__(self, wait_result=0):
        self.stdin = FakeStdin()
        self.input = self.stdin  # Keep captured bytes available after close.
        self.stderr = io.BytesIO()
        self.returncode = None
        self.wait_result = wait_result
        self.killed = False
        self.wait_timeouts = []

    def wait(self, timeout=None):
        self.wait_timeouts.append(timeout)
        self.returncode = self.wait_result
        return self.wait_result

    def poll(self):
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9


def test_successful_response_streams_raw_pcm_to_mpv(monkeypatch):
    players = []

    def popen(command, **kwargs):
        player = FakePlayer()
        players.append((player, command, kwargs))
        return player

    monkeypatch.setattr(speech.subprocess, "Popen", popen)
    response = FakeResponse(200, chunks=[b"\x01\x00", b"", b"\x02\x00"])

    result = speech._play_pcm_response(response)

    assert result.played is True
    player, command, kwargs = players[0]
    assert bytes(player.input.data) == b"\x01\x00\x02\x00"
    assert player.input.closed is True
    assert player.stdin is None
    assert command == speech.MPV_PCM_COMMAND
    assert "--demuxer=rawaudio" in command
    assert "--demuxer-rawaudio-format=s16le" in command
    assert "--demuxer-rawaudio-rate=44100" in command
    assert "--demuxer-rawaudio-channels=1" in command
    assert kwargs["stdin"] is speech.subprocess.PIPE


def test_http_200_without_audio_requests_edge(monkeypatch):
    monkeypatch.setattr(speech.subprocess, "Popen", lambda *a, **k: FakePlayer())

    result = speech._play_pcm_response(FakeResponse(200, chunks=[]))

    assert result.played is False
    assert result.use_edge is True


def test_speak_does_not_call_edge_after_cloud_success(monkeypatch):
    monkeypatch.setattr(tools.app_config, "load_config", lambda: {
        "edge_tts_voice": "en-GB-SoniaNeural"})
    seen = []
    monkeypatch.setattr(
        tools._speech, "play_speech",
        lambda text: seen.append(text) or speech.SpeechResult(True, False))
    monkeypatch.setattr(
        tools, "_speak_edge", lambda *args: pytest.fail("Edge must not run"))

    assert tools._speak_blocking("Hello") == "OK"
    assert seen == ["Hello"]


def test_speak_uses_configured_edge_voice_after_cloud_failure(monkeypatch):
    monkeypatch.setattr(tools.app_config, "load_config", lambda: {
        "edge_tts_voice": "en-GB-SoniaNeural"})
    monkeypatch.setattr(
        tools._speech, "play_speech",
        lambda text: speech.SpeechResult(False, True, "all routes unavailable"))
    seen = []
    monkeypatch.setattr(
        tools, "_speak_edge",
        lambda text, voice: seen.append((text, voice)) or "OK")

    assert tools._speak_blocking("Hello") == "OK"
    assert seen == [("Hello", "en-GB-SoniaNeural")]


def test_edge_default_skips_openrouter_and_uses_configured_edge_voice(monkeypatch):
    monkeypatch.setattr(tools.app_config, "load_config", lambda: {
        "speech_provider": "edge-tts",
        "heygen_voice": "bram",
        "edge_tts_voice": "en-GB-SoniaNeural",
    })
    monkeypatch.setattr(
        speech, "_key_runtime",
        lambda: pytest.fail("Edge-only mode must not look up OpenRouter keys"))
    monkeypatch.setattr(
        speech.requests, "post",
        lambda *args, **kwargs: pytest.fail("Edge-only mode made a request"))
    seen = []
    monkeypatch.setattr(
        tools, "_speak_edge",
        lambda text, voice: seen.append((text, voice)) or "OK")

    assert tools._speak_blocking("Hello") == "OK"
    assert seen == [("Hello", "en-GB-SoniaNeural")]


# ---------------------------------------------------------- registry rotation

HEYGEN_ROUTE = "openrouter/heygen/heygen-voice-1-turbo:free"


def make_nvidia_slot():
    return {
        "provider_id": "nvidia",
        "name": "nvidia/test-speech",
        "label": "Test NVIDIA Speech",
        "api": "openai-speech",
        "path": "/audio/speech",
        "voices": ("nova", "ember"),
        "default_voice": "nova",
        "response_format": "mp3",
        "request": {"speed": 1.0},
        "timeout": (5, 30),
    }


def install_provider_keys(monkeypatch, api_keys):
    """Select the first non-excluded fake key for any provider and model."""
    def next_key(provider, model, excluded):
        return next(
            (key for key in api_keys.get(provider, []) if key not in excluded),
            None,
        )

    monkeypatch.setattr(
        speech, "_key_runtime", lambda: (api_keys, next_key))


def test_cross_provider_fallback_uses_registry_url_model_and_voice(monkeypatch):
    heygen = dict(speech.models.SPEECH_MODEL_SLOTS[0])
    nvidia = make_nvidia_slot()
    nvidia_route = speech.speech_model_id(nvidia)
    monkeypatch.setattr(
        speech.models, "SPEECH_MODEL_SLOTS", [heygen, nvidia])
    monkeypatch.setattr(speech.app_config, "load_config", lambda: {
        "speech_provider": "auto",
        "speech_model": HEYGEN_ROUTE,
        "speech_voices": {
            HEYGEN_ROUTE: "bram",
            nvidia_route: "ember",
        },
    })
    install_provider_keys(monkeypatch, {
        "openrouter": ["fake-or"],
        "nvidia": ["fake-nv"],
    })
    calls = install_post(monkeypatch, [FakeResponse(404), FakeResponse(200)])
    monkeypatch.setattr(
        speech, "_play_audio_response",
        lambda response, slot: speech.SpeechResult(True, False))

    result = speech.play_speech("Hello")

    assert result.played is True
    assert result.provider_id == "nvidia"
    assert result.model == "nvidia/test-speech"
    assert result.voice == "ember"
    assert len(calls) == 2
    assert calls[0][0] == speech.HEYGEN_SPEECH_URL
    assert calls[0][1]["json"]["model"] == speech.HEYGEN_MODEL
    assert calls[0][1]["json"]["voice"] == "bram"
    assert calls[1][0] == "https://integrate.api.nvidia.com/v1/audio/speech"
    assert calls[1][1]["json"] == {
        "speed": 1.0,
        "model": "nvidia/test-speech",
        "input": "Hello",
        "voice": "ember",
        "response_format": "mp3",
    }
    assert calls[1][1]["timeout"] == (5, 30)
    assert HEYGEN_ROUTE in speech._BAD_SPEECH_MODELS


def test_rate_limit_park_does_not_block_another_model_on_same_provider(
        monkeypatch):
    first = {
        "provider_id": "openrouter",
        "name": "vendor/speech-a:free",
        "voices": ("alice",),
        "default_voice": "alice",
        "response_format": "mp3",
    }
    second = {
        "provider_id": "openrouter",
        "name": "vendor/speech-b:free",
        "voices": ("bella",),
        "default_voice": "bella",
        "response_format": "mp3",
    }
    monkeypatch.setattr(
        speech.models, "SPEECH_MODEL_SLOTS", [first, second])
    monkeypatch.setattr(speech.app_config, "load_config", lambda: {
        "speech_provider": "auto",
        "speech_model": speech.speech_model_id(first),
    })
    install_provider_keys(monkeypatch, {"openrouter": ["fake-or"]})
    calls = install_post(monkeypatch, [FakeResponse(429), FakeResponse(200)])
    monkeypatch.setattr(
        speech, "_play_audio_response",
        lambda response, slot: speech.SpeechResult(True, False))

    result = speech.play_speech("Hello")

    assert result.played is True
    assert result.model == "vendor/speech-b:free"
    assert [call[1]["json"]["model"] for call in calls] == [
        "vendor/speech-a:free", "vendor/speech-b:free"]
    assert [call[1]["json"]["voice"] for call in calls] == ["alice", "bella"]
    assert ("openrouter", "vendor/speech-a:free", "fake-or") in speech._KEY_UNLOCK


def test_removed_saved_model_is_ignored_and_remaining_registry_is_used(
        monkeypatch):
    nvidia = make_nvidia_slot()
    monkeypatch.setattr(speech.models, "SPEECH_MODEL_SLOTS", [nvidia])
    config = {
        "speech_provider": "auto",
        "speech_model": "openrouter/vendor/removed:free",
        "speech_voices": {speech.speech_model_id(nvidia): "nova"},
    }
    monkeypatch.setattr(speech.app_config, "load_config", lambda: config)
    install_provider_keys(monkeypatch, {"nvidia": ["fake-nv"]})
    calls = install_post(monkeypatch, [FakeResponse(200)])
    monkeypatch.setattr(
        speech, "_play_audio_response",
        lambda response, slot: speech.SpeechResult(True, False))

    settings = speech.get_speech_settings(config)
    result = speech.play_speech("Hello")

    assert settings["preferred_missing"] is True
    assert settings["preferred_id"] == speech.speech_model_id(nvidia)
    assert result.played is True
    assert result.provider_id == "nvidia"
    assert len(calls) == 1
    assert calls[0][1]["json"]["model"] == "nvidia/test-speech"


def test_non_pcm_models_use_mpv_container_detection():
    assert speech._mpv_command(make_nvidia_slot()) == speech.MPV_AUDIO_COMMAND


def test_speech_registry_has_unique_routes_valid_voices_and_free_models():
    routes = [speech.speech_model_id(slot) for slot in speech.speech_models()]
    assert len(routes) == len(set(routes))
    for slot in speech.speech_models():
        assert slot["provider_id"] in speech.models.PROVIDERS
        assert slot["voices"]
        assert slot["default_voice"] in slot["voices"]
    assert speech.models.free_route_violations({
        "SPEECH_MODEL_SLOTS": speech.speech_models(),
    }) == []


# ------------------------------------------------------- long-reply chunking

def test_chunk_speech_text_uses_sentence_and_paragraph_boundaries():
    assert speech.chunk_speech_text(
        "One two. Three four. Five six.", 20
    ) == ["One two. Three four.", "Five six."]

    assert speech.chunk_speech_text(
        "First paragraph.\n\nSecond paragraph.", 18
    ) == ["First paragraph.", "Second paragraph."]


def test_chunk_speech_text_hard_split_is_lossless_and_bounded():
    chunks = speech.chunk_speech_text("abcdefghij", 4)
    assert chunks == ["abcd", "efgh", "ij"]
    assert "".join(chunks) == "abcdefghij"
    assert all(len(chunk) <= 4 for chunk in chunks)
    assert speech.chunk_speech_text("", 20) == []


def test_speech_chunk_limit_uses_smallest_registered_route_limit(monkeypatch):
    first = dict(speech.models.SPEECH_MODEL_SLOTS[0])
    second = dict(first)
    second["name"] = "vendor/smaller-speech:free"
    second["max_characters"] = 40
    monkeypatch.setattr(
        speech.models, "SPEECH_MODEL_SLOTS", [first, second])

    assert speech.speech_chunk_limit({}) == 40


def test_long_reply_gives_each_chunk_a_fresh_cloud_attempt(monkeypatch):
    monkeypatch.setattr(tools.app_config, "load_config", lambda: {
        "edge_tts_voice": "en-GB-SoniaNeural"})
    monkeypatch.setattr(tools._speech, "speech_chunk_limit", lambda config: 20)
    seen = []
    monkeypatch.setattr(
        tools._speech, "play_speech",
        lambda text: seen.append(text) or speech.SpeechResult(True, False))
    monkeypatch.setattr(
        tools, "_speak_edge", lambda *args: pytest.fail("Edge must not run"))

    assert tools._speak_blocking("One two. Three four. Five six.") == "OK"
    assert seen == ["One two. Three four.", "Five six."]


def test_later_chunk_edge_fallback_does_not_repeat_played_audio(monkeypatch):
    monkeypatch.setattr(tools.app_config, "load_config", lambda: {
        "edge_tts_voice": "en-GB-SoniaNeural"})
    monkeypatch.setattr(tools._speech, "speech_chunk_limit", lambda config: 20)
    outcomes = iter([
        speech.SpeechResult(True, False),
        speech.SpeechResult(False, True, "cloud unavailable"),
        speech.SpeechResult(True, False),
    ])
    cloud = []
    edge = []

    def play_chunk(text):
        cloud.append(text)
        return next(outcomes)

    monkeypatch.setattr(tools._speech, "play_speech", play_chunk)
    monkeypatch.setattr(
        tools, "_speak_edge",
        lambda text, voice: edge.append((text, voice)) or "OK")

    assert tools._speak_blocking(
        "One two. Three four. Five six. Seven eight.") == "OK"
    assert cloud == ["One two. Three four.", "Five six.", "Seven eight."]
    assert edge == [("Five six.", "en-GB-SoniaNeural")]


def test_edge_only_mode_also_chunks_long_text(monkeypatch):
    config = {
        "speech_provider": "edge-tts",
        "edge_tts_voice": "en-GB-SoniaNeural",
    }
    monkeypatch.setattr(tools.app_config, "load_config", lambda: config)
    monkeypatch.setattr(tools._speech, "speech_chunk_limit", lambda current: 20)
    seen = []
    monkeypatch.setattr(
        tools, "_speak_edge",
        lambda text, voice: seen.append((text, voice)) or "OK")

    assert tools._speak_blocking("One two. Three four. Five six.") == "OK"
    assert seen == [
        ("One two. Three four.", "en-GB-SoniaNeural"),
        ("Five six.", "en-GB-SoniaNeural"),
    ]


def test_pcm_playback_watchdog_uses_audio_duration_not_flat_30_seconds(
        monkeypatch):
    players = []

    def popen(command, **kwargs):
        player = FakePlayer()
        players.append(player)
        return player

    monkeypatch.setattr(speech.subprocess, "Popen", popen)
    seventy_seconds_of_pcm = b"\0" * (44100 * 2 * 70)

    result = speech._play_pcm_response(
        FakeResponse(200, chunks=[seventy_seconds_of_pcm]))

    assert result.played is True
    assert players[0].wait_timeouts == [100.0]


def test_over_limit_reply_reaches_cloud_as_natural_bounded_requests(
        monkeypatch):
    heygen = dict(speech.models.SPEECH_MODEL_SLOTS[0])
    heygen["max_characters"] = 20
    monkeypatch.setattr(speech.models, "SPEECH_MODEL_SLOTS", [heygen])
    monkeypatch.setattr(tools.app_config, "load_config", lambda: {
        "speech_provider": "auto",
        "edge_tts_voice": "en-GB-SoniaNeural",
    })
    install_keys(monkeypatch, ["fake-a"])
    calls = install_post(
        monkeypatch, [FakeResponse(200), FakeResponse(200)])
    monkeypatch.setattr(
        speech, "_play_audio_response",
        lambda response, slot: speech.SpeechResult(True, False))

    assert tools._speak_blocking("One two. Three four. Five six.") == "OK"
    assert [call[1]["json"]["input"] for call in calls] == [
        "One two. Three four.", "Five six."]
    assert all(len(call[1]["json"]["input"]) <= 20 for call in calls)


# ------------------------------------------------------- RAM /speaklatest

def test_latest_reply_replays_exact_mixed_format_bytes_without_network(monkeypatch):
    players = []

    def popen(command, **kwargs):
        player = FakePlayer()
        players.append((player, list(command)))
        return player

    monkeypatch.setattr(speech.subprocess, "Popen", popen)
    pcm_slot = dict(speech.models.SPEECH_MODEL_SLOTS[0])
    mp3_slot = make_nvidia_slot()
    pcm_audio = b"\x01\x00\x02\x00\x03\x00"
    mp3_audio = b"ID3exact-mp3-payload\x00\xff"

    with speech.capture_latest_utterance() as utterance:
        assert speech._play_audio_response(
            FakeResponse(200, chunks=[pcm_audio[:3], b"", pcm_audio[3:]]),
            pcm_slot,
        ).played
        assert speech._play_audio_response(
            FakeResponse(200, chunks=[mp3_audio[:5], mp3_audio[5:]]),
            mp3_slot,
        ).played
        utterance.commit()

    assert speech.has_latest_speech()
    assert [bytes(player.input.data) for player, _command in players] == [
        pcm_audio, mp3_audio]
    original_commands = [command for _player, command in players]
    players.clear()
    monkeypatch.setattr(
        speech.requests, "post",
        lambda *args, **kwargs: pytest.fail("replay made a speech request"))

    assert speech.replay_latest_speech().played
    assert [bytes(player.input.data) for player, _command in players] == [
        pcm_audio, mp3_audio]
    assert [command for _player, command in players] == original_commands

    # Replay is not a new utterance: repeating it uses the same generation.
    players.clear()
    assert speech.replay_latest_speech().played
    assert [bytes(player.input.data) for player, _command in players] == [
        pcm_audio, mp3_audio]


def test_incomplete_or_failed_reply_preserves_previous_complete_audio(monkeypatch):
    wait_results = iter([0, 0, 1, 0, 0, 0])
    players = []

    def popen(command, **kwargs):
        player = FakePlayer(next(wait_results))
        players.append(player)
        return player

    monkeypatch.setattr(speech.subprocess, "Popen", popen)
    slot = make_nvidia_slot()
    old_audio = b"old-complete-reply"
    partial_audio = b"new-first-chunk"
    new_audio = b"new-complete-reply"

    with speech.capture_latest_utterance() as utterance:
        assert speech._play_audio_response(
            FakeResponse(200, chunks=[old_audio]), slot).played
        utterance.commit()

    with speech.capture_latest_utterance():
        assert speech._play_audio_response(
            FakeResponse(200, chunks=[partial_audio]), slot).played
        assert not speech._play_audio_response(
            FakeResponse(200, chunks=[b"failed-second-chunk"]), slot).played
        # _speak_blocking takes this same no-commit path on an early return.

    players.clear()
    assert speech.replay_latest_speech().played
    assert [bytes(player.input.data) for player in players] == [old_audio]

    players.clear()
    with speech.capture_latest_utterance() as utterance:
        assert speech._play_audio_response(
            FakeResponse(200, chunks=[new_audio]), slot).played
        utterance.commit()

    players.clear()
    assert speech.replay_latest_speech().played
    assert [bytes(player.input.data) for player in players] == [new_audio]


def test_edge_stream_is_teed_to_mpv_and_ram_for_identical_replay(monkeypatch):
    payload = b"ID3edge-audio-with-original-voice-and-speed"
    players = []
    edge_calls = []

    class FakeEdgeProcess:
        def __init__(self):
            self.stdout = io.BytesIO(payload)
            self.stderr = io.BytesIO(b"edge-tts harmless diagnostic")
            self.returncode = None
            self.killed = False

        def wait(self, timeout=None):
            self.returncode = 0
            return 0

        def poll(self):
            return self.returncode

        def kill(self):
            self.killed = True
            self.returncode = -9

    def popen(command, **kwargs):
        if command[0] == "edge-tts":
            edge_calls.append(list(command))
            return FakeEdgeProcess()
        player = FakePlayer()
        players.append((player, list(command)))
        return player

    monkeypatch.setattr(speech.subprocess, "Popen", popen)
    with speech.capture_latest_utterance() as utterance:
        result = speech.play_edge_speech("Read this exactly", "en-GB-SoniaNeural")
        assert result.played
        assert "harmless diagnostic" in result.detail
        utterance.commit()

    assert edge_calls == [[
        "edge-tts", "--voice", "en-GB-SoniaNeural",
        "--text", "Read this exactly", "--write-media", "-",
    ]]
    assert len(players) == 1
    assert bytes(players[0][0].input.data) == payload

    players.clear()
    edge_calls.clear()
    assert speech.replay_latest_speech().played
    assert edge_calls == []  # no synthesis, even locally
    assert len(players) == 1
    assert bytes(players[0][0].input.data) == payload


# ------------------------------- spoken-text tracking for on-demand /speaklatest

def test_commit_reports_whether_a_generation_was_published(monkeypatch):
    monkeypatch.setattr(speech, "_LATEST_SPEECH_TEXT", "")
    with speech.capture_latest_utterance() as utterance:
        # An empty capture must not publish anything.
        assert utterance.commit() is False
    assert not speech.has_latest_speech()

    slot = make_nvidia_slot()
    monkeypatch.setattr(speech.subprocess, "Popen", lambda *a, **k: FakePlayer())
    with speech.capture_latest_utterance() as utterance:
        assert speech._play_audio_response(
            FakeResponse(200, chunks=[b"audio-bytes"]), slot).played
        assert utterance.commit() is True
    assert speech.has_latest_speech()


def test_spoken_text_is_recorded_only_after_a_successful_generation(
        monkeypatch):
    monkeypatch.setattr(speech, "_LATEST_SPEECH_TEXT", "older reply")
    monkeypatch.setattr(speech, "_LATEST_SPEECH", ())
    monkeypatch.setattr(tools.app_config, "load_config", lambda: {
        "speech_provider": "auto",
        "edge_tts_voice": "en-GB-SoniaNeural",
    })

    # A failed generation keeps the previously recorded text.
    monkeypatch.setattr(
        speech, "play_speech",
        lambda text: speech.SpeechResult(False, True, "cloud unavailable"))
    monkeypatch.setattr(
        tools, "_speak_edge",
        lambda text, voice: "[ERROR] edge-tts missing")
    assert tools._speak_blocking("failed reply") != "OK"
    assert speech.latest_spoken_text() == "older reply"
    assert not speech.has_latest_speech()

    # A successful generation records exactly the reply it spoke.
    def fake_play(text):
        # Played audio is normally teed into the active capture; mirror that.
        speech._capture_audio(b"audio-bytes", {"provider_id": "p", "name": "m"})
        return speech.SpeechResult(True, False)

    monkeypatch.setattr(speech, "play_speech", fake_play)
    monkeypatch.setattr(
        tools, "_speak_edge",
        lambda text, voice: pytest.fail("cloud success must not reach Edge"))
    assert tools.speak("fresh spoken reply", block=True) == "OK"
    assert speech.latest_spoken_text() == "fresh spoken reply"
    assert speech.has_latest_speech()


def test_speak_non_blocking_returns_none_without_recording(monkeypatch):
    monkeypatch.setattr(speech, "_LATEST_SPEECH_TEXT", "")
    monkeypatch.setattr(tools.app_config, "load_config", lambda: {
        "speech_provider": "auto",
        "edge_tts_voice": "en-GB-SoniaNeural",
    })

    class _LazyThread:
        def __init__(self, *args, **kwargs):
            self.started = False

        def start(self):
            self.started = True

    monkeypatch.setattr(tools.threading, "Thread", _LazyThread)
    assert tools.speak("hello", block=False) is None
    assert speech.latest_spoken_text() == ""
