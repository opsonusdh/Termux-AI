"""Replayable browser audio rendered by Termux-AI's existing speech systems."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import importlib.util
import os
import tempfile
import wave

import paths
from core import app_config
from core import speech as speech_engine
from core.renderer import render_for_voice


PCM_CONTENT_TYPE = "application/vnd.termux-ai.pcm"


class SpeechUnavailableError(RuntimeError):
    """Raised when no configured speech backend can produce a complete asset."""


@dataclass
class SpeechAsset:
    """A complete host-temporary audio file awaiting one browser transfer."""

    path: str
    content_type: str
    size: int
    headers: dict[str, str]

    def cleanup(self) -> None:
        """Idempotently remove the host copy after delivery or expiry."""
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            return


@dataclass
class PreparedSpeech:
    """An opened speech route plus the configuration for remaining text."""

    chunks: list[str]
    config: dict
    content_type: str
    opened: speech_engine.OpenedSpeech | None = None
    edge_voice: str = ""

    @property
    def headers(self) -> dict[str, str]:
        if not self.opened:
            return {"X-Speech-Provider": "edge-tts"}
        slot = self.opened.slot
        headers = {
            "X-Speech-Provider": str(slot.get("provider_id") or ""),
            "X-Speech-Model": str(slot.get("name") or ""),
        }
        audio = slot.get("audio", {})
        if slot.get("response_format") == "pcm":
            headers.update({
                "X-Audio-Sample-Rate": str(audio.get("sample_rate", 44100)),
                "X-Audio-Channels": str(audio.get("channels", 1)),
                "X-Audio-Encoding": str(audio.get("encoding", "s16le")),
            })
        return headers

    def stream(self):
        """Yield source bytes for compatibility; browser playback uses assets."""
        if self.opened:
            yield from self._cloud_stream()
        else:
            yield from _edge_stream(self.chunks, self.edge_voice)

    @staticmethod
    def _route_signature(opened: speech_engine.OpenedSpeech) -> tuple:
        slot = opened.slot
        return (
            slot.get("response_format") or "compressed",
            dict(slot.get("audio") or {}),
            opened.response.headers.get("Content-Type", "").split(";", 1)[0],
        )

    def _cloud_stream(self):
        opened = self.opened
        signature = self._route_signature(opened)
        try:
            for index, chunk in enumerate(self.chunks):
                if index:
                    candidate = speech_engine.open_speech(chunk, self.config)
                    if not isinstance(candidate, speech_engine.OpenedSpeech):
                        detail = getattr(candidate, "detail", "Cloud speech stopped")
                        raise SpeechUnavailableError(detail)
                    if self._route_signature(candidate) != signature:
                        candidate.close()
                        raise SpeechUnavailableError(
                            "Cloud speech changed audio formats between text chunks"
                        )
                    opened = candidate
                try:
                    yield from opened.iter_bytes()
                finally:
                    opened.close()
        finally:
            if opened is not None:
                opened.close()

    def write_asset(self, path: str) -> tuple[str, int]:
        """Write a complete WAV or compressed file, never a partial asset."""
        opened = self.opened
        if opened and opened.slot.get("response_format") == "pcm":
            audio = opened.slot.get("audio", {})
            encoding = str(audio.get("encoding", "s16le")).casefold()
            sample_width = {"u8": 1, "s16le": 2, "s24le": 3, "s32le": 4}.get(encoding)
            if sample_width is None:
                opened.close()
                raise SpeechUnavailableError(f"Unsupported PCM encoding: {encoding}")
            channels = int(audio.get("channels", 1))
            sample_rate = int(audio.get("sample_rate", 44100))
            frame_size = channels * sample_width
            total = 0
            with wave.open(path, "wb") as output:
                output.setnchannels(channels)
                output.setsampwidth(sample_width)
                output.setframerate(sample_rate)
                for chunk in self._cloud_stream():
                    output.writeframesraw(chunk)
                    total += len(chunk)
            if not total:
                raise SpeechUnavailableError("The speech provider returned no audio")
            if total % frame_size:
                raise SpeechUnavailableError("The speech provider returned an incomplete PCM frame")
            return "audio/wav", total + 44

        total = 0
        with open(path, "wb") as output:
            for chunk in self.stream():
                if chunk:
                    output.write(chunk)
                    total += len(chunk)
        if not total:
            raise SpeechUnavailableError("The speech provider returned no audio")
        return self.content_type, total


def prepare_speech(text: str) -> PreparedSpeech:
    """Clean Markdown with the shared voice renderer and open the first route."""
    clean = render_for_voice(str(text or "")).strip()
    if not clean:
        raise SpeechUnavailableError("There is no speakable text in this reply")
    config = app_config.load_config()
    chunks = speech_engine.chunk_speech_text(
        clean, speech_engine.speech_chunk_limit(config)
    )
    if not chunks:
        raise SpeechUnavailableError("There is no speakable text in this reply")

    settings = speech_engine.get_speech_settings(config)
    opened = None
    if settings["mode"] != "edge-tts":
        candidate = speech_engine.open_speech(chunks[0], config)
        if isinstance(candidate, speech_engine.OpenedSpeech):
            opened = candidate
    if opened:
        slot = opened.slot
        content_type = (
            PCM_CONTENT_TYPE
            if slot.get("response_format") == "pcm"
            else opened.response.headers.get("Content-Type", "audio/mpeg").split(";", 1)[0]
        )
        return PreparedSpeech(chunks, config, content_type, opened=opened)

    if importlib.util.find_spec("edge_tts") is None:
        raise SpeechUnavailableError(
            "Cloud speech was unavailable and the edge-tts Python package is not installed"
        )
    return PreparedSpeech(
        chunks,
        config,
        "audio/mpeg",
        edge_voice=settings["edge_voice"],
    )


def render_speech_asset(text: str) -> SpeechAsset:
    """Synthesize a complete temporary asset using the shared cloud/Edge engine."""
    prepared = prepare_speech(text)
    suffix = {
        "audio/mpeg": ".mp3",
        "audio/mp4": ".m4a",
        "audio/aac": ".aac",
        "audio/ogg": ".ogg",
    }.get(prepared.content_type, ".wav" if prepared.content_type == PCM_CONTENT_TYPE else ".audio")
    os.makedirs(paths.SPEECH_ASSET_DIR, mode=0o700, exist_ok=True)
    descriptor, path = tempfile.mkstemp(prefix="reply-", suffix=suffix, dir=paths.SPEECH_ASSET_DIR)
    os.close(descriptor)
    try:
        content_type, size = prepared.write_asset(path)
        return SpeechAsset(path, content_type, size, prepared.headers)
    except Exception as exc:
        if prepared.opened:
            prepared.opened.close()
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        if isinstance(exc, SpeechUnavailableError):
            raise
        raise SpeechUnavailableError(f"Speech synthesis failed: {exc}") from exc


def _edge_stream(chunks: list[str], voice: str):
    """Drive edge-tts' async chunk stream from the synchronous asset writer."""
    import edge_tts

    async def audio_chunks():
        for chunk in chunks:
            communicate = edge_tts.Communicate(chunk, voice)
            async for item in communicate.stream():
                if item.get("type") == "audio" and item.get("data"):
                    yield item["data"]

    loop = asyncio.new_event_loop()
    iterator = audio_chunks()
    try:
        asyncio.set_event_loop(loop)
        while True:
            try:
                chunk = loop.run_until_complete(iterator.__anext__())
            except StopAsyncIteration:
                break
            yield chunk
    finally:
        try:
            loop.run_until_complete(iterator.aclose())
        finally:
            asyncio.set_event_loop(None)
            loop.close()
