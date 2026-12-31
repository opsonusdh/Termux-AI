"""Registry-driven cloud speech synthesis for the ``speak`` tool.

``core.models.SPEECH_MODEL_SLOTS`` is the ordered speech rotation.  A saved
preference chooses the first model to try; failures continue through the other
registered models and finally return to the caller for the edge-tts fallback.
Provider endpoints, request extras, voices, limits and audio layout all come
from the model entry, so another OpenAI-compatible speech model is a registry
addition rather than a new speech subsystem.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
import json
import re
import subprocess
import sys
import threading
import time

import requests

from core import app_config
from core import models


# Legacy names kept for callers from the original HeyGen-only implementation.
# New code must use play_speech() and SPEECH_MODEL_SLOTS instead.
HEYGEN_MODEL = "heygen/heygen-voice-1-turbo:free"
HEYGEN_SPEECH_URL = "https://openrouter.ai/api/v1/audio/speech"
HEYGEN_MAX_CHARACTERS = 5000
_LEGACY_HEYGEN_ROUTE = f"openrouter/{HEYGEN_MODEL}"

MPV_PCM_COMMAND = [
    "mpv",
    "--no-video",
    "--no-terminal",
    "--demuxer=rawaudio",
    "--demuxer-rawaudio-format=s16le",
    "--demuxer-rawaudio-rate=44100",
    "--demuxer-rawaudio-channels=1",
    "-",
]
MPV_AUDIO_COMMAND = ["mpv", "--no-video", "--no-terminal", "-"]

# Rate-limit parks are provider+model+key scoped: one removed or limited model
# must not prevent a different model on the same provider from being tried.
_KEY_UNLOCK: dict[tuple[str, str, str], float] = {}
# Authentication failures belong to the provider key, not to one model.
_DEAD_KEYS: set[tuple[str, str]] = set()
# 404/410 model removals are remembered for this process, like the chat chain.
_BAD_SPEECH_MODELS: set[str] = set()


@dataclass(frozen=True)
class _CachedSpeechSegment:
    """One successfully played chunk, retained only in this process's RAM."""

    audio: bytes
    slot: dict


class _UtteranceCapture:
    """Collect chunks privately until their complete reply can be published."""

    def __init__(self) -> None:
        self._segments: list[_CachedSpeechSegment] = []

    def append(self, audio: bytes, slot: dict) -> None:
        if audio:
            self._segments.append(_CachedSpeechSegment(audio, dict(slot)))

    def commit(self) -> bool:
        """Atomically replace the last reply, never with an empty capture.

        Returns whether a complete generation was actually published, so
        the caller can tell a real success from a silent no-op.
        """
        global _LATEST_SPEECH
        if not self._segments:
            return False
        with _LATEST_SPEECH_LOCK:
            _LATEST_SPEECH = tuple(self._segments)
        self._segments.clear()
        return True


# No audio is written to disk or persistent state.  A thread-local capture
# keeps a background speak() call isolated; the published tuple is swapped
# under a lock so replay always sees one complete, immutable generation.
_LATEST_SPEECH: tuple[_CachedSpeechSegment, ...] = ()
_LATEST_SPEECH_LOCK = threading.Lock()
_CAPTURE_STATE = threading.local()


@contextmanager
def capture_latest_utterance():
    """Capture one reply; call ``commit()`` only after every chunk plays."""
    capture = _UtteranceCapture()
    previous = getattr(_CAPTURE_STATE, "current", None)
    _CAPTURE_STATE.current = capture
    try:
        yield capture
    finally:
        _CAPTURE_STATE.current = previous


def _capture_audio(audio: bytes, slot: dict) -> None:
    capture = getattr(_CAPTURE_STATE, "current", None)
    if capture is not None:
        capture.append(audio, slot)


def has_latest_speech() -> bool:
    """Return whether a complete spoken reply is available for replay."""
    with _LATEST_SPEECH_LOCK:
        return bool(_LATEST_SPEECH)


# The text the published audio cache was built from.  ``/speaklatest``
# compares it with the latest assistant reply to tell a fresh cache from
# one left over by an earlier, never-superseded utterance.
_LATEST_SPEECH_TEXT: str = ""


def note_spoken_text(text: str) -> None:
    """Record the reply text the published audio cache was built from."""
    global _LATEST_SPEECH_TEXT
    with _LATEST_SPEECH_LOCK:
        _LATEST_SPEECH_TEXT = str(text or "")


def latest_spoken_text() -> str:
    """Return the text behind the published cache ('' when nothing was)."""
    with _LATEST_SPEECH_LOCK:
        return _LATEST_SPEECH_TEXT


@dataclass(frozen=True)
class SpeechResult:
    """Tell the caller whether audio played and whether Edge may safely run."""

    played: bool
    use_edge: bool = True
    detail: str = ""
    provider_id: str = ""
    model: str = ""
    voice: str = ""


# Source-compatible result alias for the previous public API.
HeyGenResult = SpeechResult


def speech_models() -> list[dict]:
    """Return the registered speech slots in their configured fallback order."""
    return list(models.SPEECH_MODEL_SLOTS)


def speech_model_id(slot: dict) -> str:
    """Return the stable provider/model key used by config.json."""
    return f"{slot['provider_id']}/{slot['name']}"


def _voice_for_slot(slot: dict, voices: dict, legacy_voice: str,
                    requested_model: str) -> str:
    route = speech_model_id(slot)
    saved = voices.get(route)
    if not saved and not requested_model and route == _LEGACY_HEYGEN_ROUTE:
        # Migrate the original config shape lazily; no config write is needed.
        saved = legacy_voice
    registered = [str(voice) for voice in slot.get("voices", ()) if str(voice)]
    return str(
        saved
        or slot.get("default_voice")
        or (registered[0] if registered else "")
    )


def get_speech_settings(config: dict) -> dict:
    """Resolve mode, preferred route, per-model voices and fallback order.

    A removed/unknown preferred model is ignored safely and the registry's
    first entry becomes the starting point.  Otherwise the preferred entry is
    tried first, followed by every remaining entry in registry order.
    """
    entries = speech_models()
    by_id = {speech_model_id(slot): slot for slot in entries}
    requested_model = str(config.get("speech_model") or "").strip()
    preferred = by_id.get(requested_model)
    preferred_missing = bool(requested_model and preferred is None)
    if preferred is None and entries:
        preferred = entries[0]

    ordered: list[dict] = []
    if preferred is not None:
        start = entries.index(preferred)
        ordered = entries[start:] + entries[:start]

    raw_voices = config.get("speech_voices")
    voices = dict(raw_voices) if isinstance(raw_voices, dict) else {}
    legacy_voice = str(config.get("heygen_voice") or "")
    routes = [
        (slot, _voice_for_slot(slot, voices, legacy_voice, requested_model))
        for slot in ordered
    ]
    mode = (
        app_config.parse_speech_provider(config.get("speech_provider"))
        or app_config.DEFAULT_CONFIG["speech_provider"]
    )
    return {
        "mode": mode,
        "requested_model": requested_model,
        "preferred_missing": preferred_missing,
        "preferred": preferred,
        "preferred_id": speech_model_id(preferred) if preferred else "",
        "preferred_voice": routes[0][1] if routes else "",
        "routes": routes,
        "voices": voices,
        "edge_voice": str(
            config.get("edge_tts_voice")
            or app_config.DEFAULT_CONFIG["edge_tts_voice"]
        ),
    }


def speech_chunk_limit(config: dict) -> int:
    """Return a request size every configured cloud fallback can accept.

    Using the smallest registered limit means a chunk that fails on the
    preferred model remains eligible for the next model.  The historical
    HeyGen limit is also a conservative default for the Edge-only path.
    """
    settings = get_speech_settings(config)
    limits = []
    for slot, _voice in settings["routes"]:
        try:
            maximum = int(slot.get("max_characters", 0) or 0)
        except (TypeError, ValueError):
            continue
        if maximum > 0:
            limits.append(maximum)
    return min(limits, default=HEYGEN_MAX_CHARACTERS)


def _natural_speech_break(text: str, maximum: int) -> int:
    """Find the latest natural break at or before ``maximum`` characters."""
    # One look-ahead character lets a sentence ending exactly at the limit see
    # the whitespace that follows it.  Every returned index still fits.
    window = text[:maximum + 1]
    boundaries = []
    for pattern in (
        r"\n\s*\n",  # paragraph boundary
        r"[.!?]+(?:[\"'”’)\]]+)?(?=\s)",  # sentence + optional closing quote
    ):
        for match in re.finditer(pattern, window):
            if 0 < match.end() <= maximum:
                boundaries.append(match.end())
    if boundaries:
        return max(boundaries)

    # No sentence or paragraph fits: use the last line/word boundary.  A hard
    # split is the final fallback for a single over-long token or code block.
    whitespace = [
        match.end() for match in re.finditer(r"\s+", window)
        if 0 < match.end() <= maximum
    ]
    return whitespace[-1] if whitespace else maximum


def chunk_speech_text(text: str, maximum: int) -> list[str]:
    """Split speech into ordered chunks no longer than ``maximum``.

    Paragraphs and sentence endings are preferred, then whitespace, then a
    hard split when nothing natural fits.  Leading/trailing and inter-chunk
    whitespace is discarded, but every non-whitespace character is retained
    exactly once, so playback resumes at the break instead of dropping text.
    """
    try:
        maximum = int(maximum)
    except (TypeError, ValueError) as exc:
        raise ValueError("speech chunk limit must be a positive integer") from exc
    if maximum < 1:
        raise ValueError("speech chunk limit must be a positive integer")

    remaining = str(text or "").strip()
    chunks = []
    while len(remaining) > maximum:
        break_at = _natural_speech_break(remaining, maximum)
        chunk = remaining[:break_at].strip()
        if not chunk:  # defensive: always make progress on pathological input
            break_at = maximum
            chunk = remaining[:break_at]
        chunks.append(chunk)
        remaining = remaining[break_at:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


def resolve_model_choice(answer: str, entries: list[dict]):
    """Resolve a menu number, route id, model name, or edge-tts selection."""
    text = str(answer or "").strip()
    folded = text.casefold()
    if folded in {"edge", "edge-tts", "edge_tts"}:
        return "edge-tts"
    if text.isdigit():
        index = int(text)
        if 1 <= index <= len(entries):
            return entries[index - 1]
        if index == len(entries) + 1:
            return "edge-tts"
        return None
    matches = [
        slot for slot in entries
        if folded in {
            speech_model_id(slot).casefold(),
            str(slot.get("name", "")).casefold(),
            str(slot.get("label", "")).casefold(),
        }
    ]
    return matches[0] if len(matches) == 1 else None


def resolve_voice_choice(answer: str, slot: dict, current: str) -> str | None:
    """Resolve a voice menu number or one of the slot's registered voices."""
    voices = [str(voice) for voice in slot.get("voices", ())]
    text = str(answer or "").strip()
    if not text:
        return current or str(slot.get("default_voice") or "")
    if text.isdigit() and 1 <= int(text) <= len(voices):
        return voices[int(text) - 1]
    folded = text.casefold()
    return next((voice for voice in voices if voice.casefold() == folded), None)


def _key_runtime():
    """Use the active key runtime lazily, avoiding the llm_client/tools cycle."""
    runtime = sys.modules.get("llm_client")
    if runtime is None:
        from core import llm_client as runtime
    return runtime.API_KEYS, runtime._next_key


def _excluded_keys(provider_id: str, model_name: str, now: float) -> set[str]:
    """Return dead or parked keys, releasing expired model-specific parks."""
    excluded = {key for pid, key in _DEAD_KEYS if pid == provider_id}
    for identity, until in list(_KEY_UNLOCK.items()):
        pid, name, key = identity
        if now >= until:
            _KEY_UNLOCK.pop(identity, None)
        elif pid == provider_id and name == model_name:
            excluded.add(key)
    return excluded


def _reset_at(response: requests.Response, body: str) -> float | None:
    """Read a provider reset timestamp from headers or error metadata."""
    candidates = [
        response.headers.get("X-RateLimit-Reset"),
        response.headers.get("x-ratelimit-reset"),
    ]
    try:
        payload = json.loads(body)
        metadata = payload.get("error", {}).get("metadata", {}) or {}
        headers = metadata.get("headers", {}) or {}
        candidates.extend([
            headers.get("X-RateLimit-Reset"),
            headers.get("x-ratelimit-reset"),
        ])
    except (AttributeError, TypeError, ValueError):
        # Non-JSON error bodies simply have no metadata reset to contribute.
        metadata = {}

    for raw in candidates:
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        return value / 1000.0 if value > 1e11 else value
    return None


def _park_key(provider_id: str, model_name: str, key: str, status: int,
              response: requests.Response, body: str, now: float) -> None:
    if status == 401:
        _DEAD_KEYS.add((provider_id, key))
    elif status == 429:
        reset_at = _reset_at(response, body)
        _KEY_UNLOCK[(provider_id, model_name, key)] = (
            reset_at if reset_at is not None and reset_at > now
            else now + 24 * 3600
        )


def _stop_process(process: subprocess.Popen) -> None:
    """Terminate a failed player without leaving a child process behind."""
    try:
        if process.poll() is None:
            process.kill()
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"Could not stop audio player: {exc}", file=sys.stderr)
    try:
        process.wait(timeout=5)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"Could not reap audio player: {exc}", file=sys.stderr)


def _speech_url(slot: dict) -> str:
    """Build an OpenAI-compatible speech URL from the central provider map."""
    if slot.get("api", "openai-speech") != "openai-speech":
        return ""
    base = models.PROVIDERS.get(slot["provider_id"], {}).get("base_url", "")
    if not base:
        return ""
    path = str(slot.get("path", "/audio/speech"))
    return base.rstrip("/") + "/" + path.lstrip("/")


def _request_payload(slot: dict, text: str, voice: str) -> dict:
    payload = dict(slot.get("request", {}))
    payload.update({"model": slot["name"], "input": text})
    if voice:
        payload["voice"] = voice
    if slot.get("response_format"):
        payload["response_format"] = slot["response_format"]
    return payload


def _mpv_command(slot: dict) -> list[str]:
    """Choose raw-PCM flags or container auto-detection for this model."""
    if slot.get("response_format") != "pcm":
        return list(MPV_AUDIO_COMMAND)
    audio = slot.get("audio", {})
    return [
        "mpv",
        "--no-video",
        "--no-terminal",
        "--demuxer=rawaudio",
        f"--demuxer-rawaudio-format={audio.get('encoding', 's16le')}",
        f"--demuxer-rawaudio-rate={audio.get('sample_rate', 44100)}",
        f"--demuxer-rawaudio-channels={audio.get('channels', 1)}",
        "-",
    ]


def _playback_timeout(slot: dict, audio_bytes: int) -> float:
    """Return a playback watchdog that does not cut off normal long audio."""
    if slot.get("response_format") != "pcm":
        # A compressed byte count says nothing reliable about duration.  This
        # is a hang watchdog, not a 30-second speech-length limit.
        return 900.0

    audio = slot.get("audio", {})
    sample_width = {
        "u8": 1, "s16le": 2, "s24le": 3, "s32le": 4,
        "f32le": 4, "f64le": 8,
    }.get(str(audio.get("encoding", "s16le")).lower(), 2)
    try:
        sample_rate = max(1, int(audio.get("sample_rate", 44100)))
    except (TypeError, ValueError):
        sample_rate = 44100
    try:
        channels = max(1, int(audio.get("channels", 1)))
    except (TypeError, ValueError):
        channels = 1
    duration = audio_bytes / float(sample_rate * channels * sample_width)
    return max(30.0, duration + 30.0)


def _play_audio_response(
        response: requests.Response, slot: dict, cache: bool = True) -> SpeechResult:
    """Stream audio to MPV and optionally tee it into the active RAM capture."""
    process = None
    audio_bytes = 0
    label = speech_model_id(slot)
    capture = getattr(_CAPTURE_STATE, "current", None) if cache else None
    captured = bytearray() if capture is not None else None
    try:
        process = subprocess.Popen(
            _mpv_command(slot),
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            start_new_session=(sys.platform != "win32"),
        )
        for chunk in response.iter_content(chunk_size=16384):
            if not chunk:
                continue
            process.stdin.write(chunk)
            if captured is not None:
                captured.extend(chunk)
            audio_bytes += len(chunk)

        process.stdin.close()
        process.stdin = None
        returncode = process.wait(
            timeout=_playback_timeout(slot, audio_bytes))
        stderr = ""
        if process.stderr is not None:
            stderr = process.stderr.read().decode(
                "utf-8", errors="replace").strip()

        if not audio_bytes:
            return SpeechResult(False, True, f"{label} returned no audio")
        if returncode != 0:
            return SpeechResult(
                False, False,
                f"mpv exited with status {returncode}: {stderr[:300]}",
            )
        if captured:
            capture.append(bytes(captured), slot)
        return SpeechResult(True, False)

    except KeyboardInterrupt:
        if process is not None:
            _stop_process(process)
        raise
    except requests.RequestException as exc:
        if process is not None:
            _stop_process(process)
        # Restarting after partial audio would duplicate speech.  With zero
        # bytes, another model or Edge can safely take over.
        return SpeechResult(
            False, audio_bytes == 0, f"{label} audio stream failed: {exc}",
        )
    except (BrokenPipeError, OSError, subprocess.SubprocessError) as exc:
        if process is not None:
            _stop_process(process)
        return SpeechResult(False, False, f"Audio playback failed: {exc}")
    finally:
        if process is not None and process.stderr is not None:
            try:
                process.stderr.close()
            except OSError as exc:
                print(f"Could not close audio player stderr: {exc}", file=sys.stderr)


def _play_pcm_response(response: requests.Response) -> SpeechResult:
    """Compatibility wrapper for the original raw-PCM playback tests/API."""
    legacy_slot = {
        "provider_id": "openrouter",
        "name": HEYGEN_MODEL,
        "response_format": "pcm",
        "audio": {"encoding": "s16le", "sample_rate": 44100, "channels": 1},
    }
    return _play_audio_response(response, legacy_slot)


class _EdgeAudioResponse:
    """Adapt an edge-tts stdout pipe to the shared streaming player."""

    def __init__(self, process: subprocess.Popen) -> None:
        self.process = process
        self.audio = bytearray()

    def iter_content(self, chunk_size: int = 16384) -> Iterator[bytes]:
        if self.process.stdout is None:
            return
        while True:
            chunk = self.process.stdout.read(chunk_size)
            if not chunk:
                break
            self.audio.extend(chunk)
            yield chunk


def play_edge_speech(text: str, voice: str) -> SpeechResult:
    """Stream Edge audio to MPV and the active capture without a shell or file."""
    slot = {
        "provider_id": "local",
        "name": "edge-tts",
        "response_format": "mp3",
    }
    process = None
    try:
        process = subprocess.Popen(
            [
                "edge-tts", "--voice", str(voice), "--text", str(text),
                "--write-media", "-",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=(sys.platform != "win32"),
        )
        response = _EdgeAudioResponse(process)
        result = _play_audio_response(response, slot, cache=False)
        if not result.played:
            # finally closes Edge's stdout before terminating it, so a player
            # failure cannot leave a writer blocked on a full pipe.
            return result

        # stdout reached EOF, so a healthy edge-tts process is already exiting.
        returncode = process.wait(timeout=30)
        stderr = ""
        if process.stderr is not None:
            stderr = process.stderr.read().decode(
                "utf-8", errors="replace").strip()
        if returncode != 0:
            return SpeechResult(
                False, False,
                f"edge-tts exited with status {returncode}: {stderr[:300]}",
            )
        # A zero-exit diagnostic does not undo audio that MPV already played.
        # Cache it as a successful chunk and retain the diagnostic as metadata.
        _capture_audio(bytes(response.audio), slot)
        return SpeechResult(True, False, stderr)

    except KeyboardInterrupt:
        raise
    except (OSError, subprocess.SubprocessError) as exc:
        return SpeechResult(False, False, f"Edge audio playback failed: {exc}")
    finally:
        if process is not None:
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError as exc:
                        print(f"Could not close Edge audio pipe: {exc}", file=sys.stderr)
            if process.poll() is None:
                _stop_process(process)


class _BufferedAudioResponse:
    """Replay immutable RAM bytes through the existing MPV streaming path."""

    def __init__(self, audio: bytes) -> None:
        self.audio = audio

    def iter_content(self, chunk_size: int = 16384) -> Iterator[bytes]:
        for offset in range(0, len(self.audio), chunk_size):
            yield self.audio[offset:offset + chunk_size]


def replay_latest_speech() -> SpeechResult:
    """Replay the latest complete reply from RAM without synthesis or network."""
    with _LATEST_SPEECH_LOCK:
        segments = _LATEST_SPEECH
    if not segments:
        return SpeechResult(False, False, "No completed spoken reply is cached")

    for segment in segments:
        result = _play_audio_response(
            _BufferedAudioResponse(segment.audio), segment.slot, cache=False)
        if not result.played:
            return SpeechResult(
                False, False, f"Cached audio replay failed: {result.detail}")
    return SpeechResult(True, False)


def _with_route(result: SpeechResult, slot: dict, voice: str) -> SpeechResult:
    return SpeechResult(
        result.played,
        result.use_edge,
        result.detail,
        slot["provider_id"],
        slot["name"],
        voice,
    )


def play_speech(text: str) -> SpeechResult:
    """Play text through the configured model rotation, or request Edge.

    Every eligible key is tried at most once per model.  Model-not-found and
    invalid-request responses advance to the next model; rate limits and
    transient failures advance through keys first.  A partial playback failure
    is decisive so the reply is never spoken twice.
    """
    return _play_speech(text, app_config.load_config())


def play_heygen(text: str, voice: str) -> SpeechResult:
    """Legacy entry point; route through the generic registry-based engine."""
    current = dict(app_config.load_config())
    if app_config.parse_speech_provider(current.get("speech_provider")) == "edge-tts":
        return SpeechResult(False, True, "edge-tts selected as default")
    voices = current.get("speech_voices")
    voices = dict(voices) if isinstance(voices, dict) else {}
    voices[_LEGACY_HEYGEN_ROUTE] = voice
    current.update({
        "speech_provider": "auto",
        "speech_model": _LEGACY_HEYGEN_ROUTE,
        "speech_voices": voices,
    })
    return _play_speech(text, current)


def _play_speech(text: str, config: dict) -> SpeechResult:
    settings = get_speech_settings(config)
    if settings["mode"] == "edge-tts":
        return SpeechResult(False, True, "edge-tts selected as default")
    if not text.strip():
        return SpeechResult(False, True, "No text to synthesize")
    if not settings["routes"]:
        return SpeechResult(False, True, "No cloud speech models registered")

    try:
        api_keys, next_key = _key_runtime()
    except Exception as exc:
        return SpeechResult(False, True, f"Speech keys unavailable: {exc}")

    details: list[str] = []
    for slot, voice in settings["routes"]:
        provider_id = slot["provider_id"]
        model_name = slot["name"]
        route = speech_model_id(slot)
        if route in _BAD_SPEECH_MODELS:
            details.append(f"{route} is unavailable")
            continue

        maximum = slot.get("max_characters")
        if maximum and len(text) > int(maximum):
            details.append(f"{route} input exceeds {maximum} characters")
            continue

        url = _speech_url(slot)
        if not url:
            details.append(f"{route} has no supported speech endpoint")
            continue

        keys = [
            key for key in api_keys.get(provider_id, [])
            if isinstance(key, str) and key.strip()
        ]
        if not keys:
            details.append(f"No {provider_id} keys configured for {model_name}")
            continue

        tried: set[str] = set()
        model_detail = f"{route} unavailable"
        for _ in range(len(keys)):
            now = time.time()
            key = next_key(
                provider_id,
                model_name,
                tried | _excluded_keys(provider_id, model_name, now),
            )
            if key is None or key in tried:
                break
            tried.add(key)
            try:
                with requests.post(
                    url,
                    headers={
                        "Authorization": f"Bearer {key}",
                        "Content-Type": "application/json",
                    },
                    json=_request_payload(slot, text, voice),
                    stream=True,
                    timeout=slot.get("timeout", (10, 60)),
                ) as response:
                    if response.status_code == 200:
                        result = _play_audio_response(response, slot)
                        if result.played or not result.use_edge:
                            return _with_route(result, slot, voice)
                        # Empty/pre-playback streams are safe to replace with
                        # another model; do not burn more keys on a HTTP 200.
                        model_detail = result.detail
                        break

                    try:
                        body = response.text[:1000]
                    except (AttributeError, requests.RequestException):
                        body = ""
                    _park_key(
                        provider_id, model_name, key,
                        response.status_code, response, body, now,
                    )
                    model_detail = f"{route} HTTP {response.status_code}"
                    if response.status_code in {400, 404, 410, 422}:
                        if response.status_code in {404, 410}:
                            _BAD_SPEECH_MODELS.add(route)
                        # Every key would send the same invalid/removed model
                        # request, so move directly to the next speech slot.
                        break
            except requests.RequestException as exc:
                model_detail = f"{route} request failed: {type(exc).__name__}"
        details.append(model_detail)

    return SpeechResult(
        False,
        True,
        "; ".join(details[-4:]) or "No usable speech model/key combination",
    )


@dataclass(frozen=True)
class OpenedSpeech:
    """An open provider audio response with its first non-empty chunk."""

    response: requests.Response
    slot: dict
    voice: str
    prefix: bytes
    _iterator: Iterator[bytes] | None = field(default=None, repr=False, compare=False)

    def iter_bytes(self) -> Iterator[bytes]:
        """Consume the prefix and the original response iterator exactly once."""
        if self.prefix:
            yield self.prefix
        iterator = self._iterator
        if iterator is None:
            iterator = self.response.iter_content(chunk_size=16384)
        yield from iterator

    def close(self) -> None:
        """Close the underlying HTTP response and release its iterator."""
        object.__setattr__(self, "_iterator", None)
        self.response.close()


def open_speech(text: str, config: dict | None = None) -> OpenedSpeech | SpeechResult:
    """Open the configured cloud speech route without sending audio to MPV.

    The browser uses the same model registry, key rotation, request payloads,
    rate-limit bookkeeping and timeout policy as terminal playback.  The first
    audio bytes are read before returning so empty HTTP 200 responses can fall
    through safely.  The caller owns and must close the returned response.
    """
    current = config if config is not None else app_config.load_config()
    settings = get_speech_settings(current)
    if settings["mode"] == "edge-tts":
        return SpeechResult(False, True, "edge-tts selected as default")
    if not text.strip():
        return SpeechResult(False, True, "No text to synthesize")
    if not settings["routes"]:
        return SpeechResult(False, True, "No cloud speech models registered")

    try:
        api_keys, next_key = _key_runtime()
    except Exception as exc:
        return SpeechResult(False, True, f"Speech keys unavailable: {exc}")

    details: list[str] = []
    for slot, voice in settings["routes"]:
        provider_id = slot["provider_id"]
        model_name = slot["name"]
        route = speech_model_id(slot)
        if route in _BAD_SPEECH_MODELS:
            details.append(f"{route} is unavailable")
            continue
        maximum = slot.get("max_characters")
        if maximum and len(text) > int(maximum):
            details.append(f"{route} input exceeds {maximum} characters")
            continue
        url = _speech_url(slot)
        if not url:
            details.append(f"{route} has no supported speech endpoint")
            continue
        keys = [
            key for key in api_keys.get(provider_id, [])
            if isinstance(key, str) and key.strip()
        ]
        if not keys:
            details.append(f"No {provider_id} keys configured for {model_name}")
            continue

        tried: set[str] = set()
        model_detail = f"{route} unavailable"
        for _ in range(len(keys)):
            now = time.time()
            key = next_key(
                provider_id,
                model_name,
                tried | _excluded_keys(provider_id, model_name, now),
            )
            if key is None or key in tried:
                break
            tried.add(key)
            response = None
            try:
                response = requests.post(
                    url,
                    headers={
                        "Authorization": f"Bearer {key}",
                        "Content-Type": "application/json",
                    },
                    json=_request_payload(slot, text, voice),
                    stream=True,
                    timeout=slot.get("timeout", (10, 60)),
                )
                if response.status_code == 200:
                    prefix = b""
                    # Keep this generator alive in OpenedSpeech.  Abandoning
                    # requests.iter_content() here closes urllib3's chunked
                    # response, so a second iterator would return no audio.
                    iterator = response.iter_content(chunk_size=16384)
                    while not prefix:
                        try:
                            prefix = next(iterator)
                        except StopIteration:
                            break
                    if prefix:
                        opened = OpenedSpeech(
                            response, slot, voice, prefix, _iterator=iterator,
                        )
                        response = None
                        return opened
                    response.close()
                    response = None
                    model_detail = f"{route} returned no audio"
                    break

                try:
                    body = response.text[:1000]
                except (AttributeError, requests.RequestException):
                    body = ""
                _park_key(
                    provider_id, model_name, key,
                    response.status_code, response, body, now,
                )
                model_detail = f"{route} HTTP {response.status_code}"
                if response.status_code in {400, 404, 410, 422}:
                    if response.status_code in {404, 410}:
                        _BAD_SPEECH_MODELS.add(route)
                    response.close()
                    response = None
                    break
            except requests.RequestException as exc:
                model_detail = f"{route} request failed: {type(exc).__name__}"
            finally:
                if response is not None:
                    response.close()
        details.append(model_detail)

    return SpeechResult(
        False,
        True,
        "; ".join(details[-4:]) or "No usable speech model/key combination",
    )
