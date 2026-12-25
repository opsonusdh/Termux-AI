"""
Tests for the vision pipeline and the persistent browser sessions.

Three things are covered:

  1. The vision registry — which models accept an image, verified live
     against the real endpoints rather than taken from marketing copy.
  2. The image pipeline — a tool queues a picture, the picture travels to
     the model in a *user* message (Google rejects an image part inside a
     tool message), and a text-only model gets a note instead of a picture.
  3. The browser session manager — sessions survive between calls, are
     addressed by id, and are cleaned up.
  4. Moondream — when the serving model cannot see, the cloud vision
     model describes the picture as text, and the vision-model switch is
     held while Moondream is available.
  5. core/vision itself — the /query and /detect request paths, multi-key
     rotation and the structured analysis behind the analyze_image tool
     (the HTTP layer is faked; no network access).

No network access and no real API keys are used here.
"""
import base64
import json
import io
import os
import sys
import types

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CORE = os.path.join(REPO_ROOT, "core")
for _p in (REPO_ROOT, CORE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from core import tools  # noqa: E402
from core.models import (IMAGE_MODEL_SLOTS, VISION_CAPABLE_MODELS,  # noqa: E402
                          model_supports_vision)
from core import context_manager  # noqa: E402
from core import llm_client  # noqa: E402
from core import vision  # noqa: E402
from core.models import OCR_MODEL_SLOTS  # noqa: E402

PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + b"\x00" * 64
)


def _write_png(tmp_path, name="shot.png", size=64):
    path = tmp_path / name
    path.write_bytes(PNG_BYTES)
    return str(path)


# ── 1. the vision registry ───────────────────────────────────────────────────

class TestVisionRegistry:
    def test_verified_vision_models_are_listed(self):
        # Verified by sending a real PNG and checking the request was
        # accepted (workspace/audit/probe_vision_models.py).
        assert model_supports_vision("google", "gemini-3.5-flash")
        assert model_supports_vision("google", "gemini-3.1-flash-lite")
        assert model_supports_vision("google", "gemma-4-31b-it")
        assert model_supports_vision("nvidia",
                                     "nvidia/nemotron-3.5-super-vl-120b-a12b")
        assert model_supports_vision("nvidia", "minimaxai/minimax-m3.1-flash")
        # ollama is currently commented out of the registry, so its models
        # are treated as text-only again.
        assert not model_supports_vision("ollama", "gemma4:31b")

    def test_text_only_models_are_excluded(self):
        # Each of these was seen rejecting an image payload with a 400.
        assert not model_supports_vision("groq", "openai/gpt-oss-120b")
        assert not model_supports_vision(
            "nvidia", "nvidia/nemotron-3-ultra-550b-a55b")
        assert not model_supports_vision(
            "nvidia", "nvidia/nemotron-3.5-lightning-30b-a3b")
        assert not model_supports_vision("ollama", "gpt-oss:120b-cloud")
        assert not model_supports_vision("ollama", "nemotron-3-ultra:cloud")

    def test_unknown_model_is_treated_as_text_only(self):
        # An unlisted model must never be handed an image: the safe default
        # is "cannot see".
        assert not model_supports_vision("google", "some-unknown-model")
        assert not model_supports_vision("nvidia", "")
        assert not model_supports_vision("nvidia", None)

    def test_registry_only_names_known_providers(self):
        assert set(VISION_CAPABLE_MODELS) <= {"nvidia", "google", "openrouter", "ollama"}


# ── 2. the image pipeline ────────────────────────────────────────────────────

class TestMultimodalSanitizer:
    def test_text_only_model_gets_a_string_with_a_note(self):
        content = [{"type": "text", "text": "look"},
                   {"type": "orion_image", "path": "/tmp/x.png",
                    "label": "shot"}]
        out = llm_client._sanitize_multimodal_content(
            content, "groq", "openai/gpt-oss-120b")
        assert isinstance(out, str)
        assert "cannot view images" in out
        assert "look" in out

    def test_vision_model_keeps_the_image_marker(self):
        content = [{"type": "text", "text": "look"},
                   {"type": "orion_image", "path": "/tmp/x.png",
                    "label": "shot"}]
        out = llm_client._sanitize_multimodal_content(
            content, "google", "gemini-3.5-flash")
        assert isinstance(out, list)
        assert any(p.get("type") == "orion_image" for p in out)

    def test_sanitizer_is_idempotent(self):
        content = [{"type": "text", "text": "look"},
                   {"type": "orion_image", "path": "/tmp/x.png",
                    "label": "shot"}]
        once = llm_client._sanitize_multimodal_content(
            content, "google", "gemini-3.5-flash")
        twice = llm_client._sanitize_multimodal_content(
            once, "google", "gemini-3.5-flash")
        assert once == twice

    def test_strip_images_removes_the_picture_and_leaves_a_note(self):
        messages = [{"role": "user", "content": [
            {"type": "text", "text": "look"},
            {"type": "orion_image", "path": "/tmp/x.png", "label": "shot"}]}]
        stripped = llm_client._strip_images(messages)
        assert all(p.get("type") != "orion_image"
                   for p in stripped[0]["content"])
        assert any("image omitted" in str(p.get("text", "")).lower()
                   for p in stripped[0]["content"])

    def test_strip_images_reports_no_change_when_there_are_no_images(self):
        messages = [{"role": "user", "content": "plain"}]
        assert llm_client._strip_images(messages) is messages


class TestMoondreamEyes:
    """Moondream turns a picture into text when the serving model cannot see."""

    @staticmethod
    def _pin(monkeypatch, describe, available=True):
        fake = types.SimpleNamespace(
            available=lambda: available,
            describe_image=describe,
        )
        monkeypatch.setattr(llm_client, "_vision", fake)
        return fake

    def test_text_only_model_gets_the_moondream_description(self, monkeypatch,
                                                             tmp_path):
        calls = []

        def describe(image, instruction=None):
            calls.append(image)
            return "a red square on white"

        self._pin(monkeypatch, describe)
        content = [{"type": "text", "text": "look"},
                   {"type": "orion_image", "path": _write_png(tmp_path),
                    "label": "shot"}]
        out = llm_client._sanitize_multimodal_content(
            content, "groq", "openai/gpt-oss-120b")
        assert isinstance(out, str)
        assert "a red square on white" in out
        assert "Moondream" in out
        assert "shot" in out
        # the local path reached the describer
        assert calls and os.path.isfile(calls[0])
        # a local picture carries the reuse hint for the analyze_image tool
        assert "analyze_image(image_path=" in out

    def test_a_failed_description_still_leaves_the_note(self, monkeypatch):
        def describe(image, instruction=None):
            raise RuntimeError("cloud call crashed")

        self._pin(monkeypatch, describe)
        content = [{"type": "orion_image", "path": "/tmp/x.png",
                    "label": "shot"}]
        out = llm_client._sanitize_multimodal_content(
            content, "groq", "openai/gpt-oss-120b")
        assert isinstance(out, str)
        assert "cannot view images" in out

    def test_an_empty_description_leaves_the_note(self, monkeypatch):
        self._pin(monkeypatch, lambda image, instruction=None: "   ")
        content = [{"type": "orion_image", "path": "/tmp/x.png",
                    "label": "shot"}]
        out = llm_client._sanitize_multimodal_content(
            content, "groq", "openai/gpt-oss-120b")
        assert isinstance(out, str)
        assert "cannot view images" in out

    def test_data_uri_is_decoded_into_bytes(self, monkeypatch):
        seen = {}

        def describe(image, instruction=None):
            seen["image"] = image
            return "ocr says hello"

        self._pin(monkeypatch, describe)
        uri = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode()
        content = [{"type": "image_url", "image_url": {"url": uri},
                    "label": "paste"}]
        out = llm_client._sanitize_multimodal_content(
            content, "groq", "openai/gpt-oss-120b")
        assert seen["image"] == PNG_BYTES
        assert "ocr says hello" in out
        # a pasted picture has no local path, so there is no reuse hint
        assert "analyze_image(image_path=" not in out

    def test_a_remote_url_is_not_described(self, monkeypatch):
        def describe(image, instruction=None):
            raise AssertionError("a remote URL must not reach the describer")

        self._pin(monkeypatch, describe)
        content = [{"type": "image_url",
                    "image_url": {"url": "https://example.com/x.png"},
                    "label": "web"}]
        out = llm_client._sanitize_multimodal_content(
            content, "groq", "openai/gpt-oss-120b")
        assert isinstance(out, str)
        assert "cannot view images" in out

    def test_vision_switch_holds_when_moondream_serves(self, monkeypatch):
        self._pin(monkeypatch, None, available=True)
        atts = [{"path": "/tmp/x.png", "explicit": True}]
        assert not llm_client._wants_vision_switch(
            atts, "groq", "openai/gpt-oss-120b", False)

    def test_vision_switch_still_happens_without_moondream(self, monkeypatch):
        self._pin(monkeypatch, None, available=False)
        atts = [{"path": "/tmp/x.png", "explicit": True}]
        assert llm_client._wants_vision_switch(
            atts, "groq", "openai/gpt-oss-120b", False)

    def test_switch_rules_are_unchanged_otherwise(self, monkeypatch):
        self._pin(monkeypatch, None, available=False)
        atts = [{"path": "/tmp/x.png", "explicit": True}]
        # a model that sees images is never switched away from
        assert not llm_client._wants_vision_switch(
            atts, "google", "gemini-3.5-flash", False)
        # an already-switched turn never switches again
        assert not llm_client._wants_vision_switch(
            atts, "groq", "openai/gpt-oss-120b", True)
        # an unasked-for picture never changes the model
        implicit = [{"path": "/tmp/x.png", "explicit": False}]
        assert not llm_client._wants_vision_switch(
            implicit, "groq", "openai/gpt-oss-120b", False)

    def test_describe_header_carries_the_path_only_for_local_parts(
            self, monkeypatch, tmp_path):
        img_path = _write_png(tmp_path)
        self._pin(monkeypatch, lambda image, instruction=None: "a scene")

        rendered_local = llm_client._vision_describe({
            "type": "orion_image", "path": img_path, "label": "shot"})
        assert "Moondream" in rendered_local
        assert "analyze_image(image_path=" in rendered_local
        assert img_path in rendered_local
        assert "data:image" not in rendered_local

        uri = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode()
        rendered_uri = llm_client._vision_describe({
            "type": "image_url", "image_url": {"url": uri},
            "label": "paste"})
        assert "Moondream" in rendered_uri
        assert "analyze_image(image_path=" not in rendered_uri
        assert "data:image" not in rendered_uri


class TestCloudVision:
    """core/vision.py — the Moondream request paths, faked at the HTTP edge."""

    @staticmethod
    def _pin_keys(monkeypatch, keys):
        monkeypatch.setattr(llm_client, "API_KEYS", {"moondream": list(keys)})
        monkeypatch.setattr(vision, "_exhausted", {})

    @staticmethod
    def _fake_http(monkeypatch, replies):
        """Pin httpx.post; ``replies`` is consumed one entry per request.

        An entry is ``(status, body)`` — ``body`` a JSON-able dict or a
        plain string — or an exception instance, which is raised instead.
        """
        calls = []

        class _Reply:
            def __init__(self, status, body):
                self.status_code = status
                self.text = body if isinstance(body, str) else json.dumps(body)
                self._body = body

            def json(self):
                if isinstance(self._body, str):
                    raise ValueError("not json")
                return self._body

        def post(url, headers=None, json=None, timeout=None):
            calls.append({"url": url, "headers": headers, "json": json})
            if not replies:
                raise AssertionError("unexpected extra request")
            status, body = replies.pop(0)
            if isinstance(status, Exception):
                raise status
            return _Reply(status, body)

        monkeypatch.setattr(vision.httpx, "post", post)
        return calls

    def test_describe_image_posts_the_slot_model_and_key(self, monkeypatch,
                                                         tmp_path):
        self._pin_keys(monkeypatch, ["k1"])
        calls = self._fake_http(monkeypatch, [(200, {"answer": "a garden"})])
        assert vision.describe_image(_write_png(tmp_path)) == "a garden"
        assert len(calls) == 1
        call = calls[0]
        assert call["url"].endswith("/query")
        assert call["headers"]["X-Moondream-Auth"] == "k1"
        assert call["json"]["image_url"].startswith("data:image/png;base64,")
        slot = next(s for s in OCR_MODEL_SLOTS
                    if s.get("provider_id") == "moondream")
        assert call["json"]["model"] == slot["name"]
        assert "describe" in call["json"]["question"].lower()

    def test_describe_image_rejects_an_empty_answer(self, monkeypatch,
                                                     tmp_path):
        self._pin_keys(monkeypatch, ["k1"])
        self._fake_http(monkeypatch, [(200, {"answer": "   "})])
        with pytest.raises(vision.VisionError):
            vision.describe_image(_write_png(tmp_path))

    def test_a_custom_instruction_replaces_the_default_question(
            self, monkeypatch, tmp_path):
        self._pin_keys(monkeypatch, ["k1"])
        calls = self._fake_http(monkeypatch, [(200, {"answer": "red"})])
        vision.describe_image(_write_png(tmp_path), "what color?")
        assert calls[0]["json"]["question"] == "what color?"

    def test_a_bad_key_rotates_to_the_next_one(self, monkeypatch, tmp_path):
        self._pin_keys(monkeypatch, ["k1", "k2"])
        calls = self._fake_http(
            monkeypatch,
            [(401, "unauthorized"), (200, {"answer": "ok"}),
             (200, {"answer": "again"})])
        assert vision.describe_image(_write_png(tmp_path)) == "ok"
        assert vision.describe_image(_write_png(tmp_path)) == "again"
        # the dead key was marked exhausted and skipped for the cooldown
        assert [c["headers"]["X-Moondream-Auth"] for c in calls]
        assert calls[0]["headers"]["X-Moondream-Auth"] == "k1"
        assert calls[1]["headers"]["X-Moondream-Auth"] == "k2"
        assert calls[2]["headers"]["X-Moondream-Auth"] == "k2"

    def test_rate_limited_and_forbidden_keys_rotate_too(self, monkeypatch,
                                                        tmp_path):
        self._pin_keys(monkeypatch, ["k1", "k2", "k3"])
        calls = self._fake_http(
            monkeypatch,
            [(429, "slow down"), (403, "forbidden"), (200, {"answer": "ok"})])
        assert vision.describe_image(_write_png(tmp_path)) == "ok"
        assert [c["headers"]["X-Moondream-Auth"] for c in calls] == [
            "k1", "k2", "k3"]

    def test_every_key_exhausted_reports_the_unavailable_note(
            self, monkeypatch, tmp_path):
        self._pin_keys(monkeypatch, ["k1"])
        self._fake_http(monkeypatch, [(429, "slow down")])
        img = _write_png(tmp_path)
        with pytest.raises(vision.VisionError):
            vision.describe_image(img)
        # the cooldown now hides the only key: no request is even sent
        with pytest.raises(vision.VisionError) as exc:
            vision.describe_image(img)
        assert str(exc.value) == vision._UNAVAILABLE_NOTE

    def test_a_malformed_request_is_not_rotated(self, monkeypatch, tmp_path):
        self._pin_keys(monkeypatch, ["k1", "k2"])
        calls = self._fake_http(monkeypatch, [(400, "bad request")])
        with pytest.raises(vision.VisionError):
            vision.describe_image(_write_png(tmp_path))
        assert len(calls) == 1, "a 400 is a request bug, not a key bug"

    def test_a_transport_failure_raises_vision_error(self, monkeypatch,
                                                     tmp_path):
        self._pin_keys(monkeypatch, ["k1"])
        self._fake_http(
            monkeypatch,
            [(vision.httpx.HTTPError("connection reset"), None)])
        with pytest.raises(vision.VisionError):
            vision.describe_image(_write_png(tmp_path))

    def test_detect_objects_returns_normalized_boxes(self, monkeypatch,
                                                     tmp_path):
        self._pin_keys(monkeypatch, ["k1"])
        calls = self._fake_http(
            monkeypatch, [(200, {"objects": [[10, 20, 300, 400]]})])
        boxes = vision.detect_objects(_write_png(tmp_path), "tree")
        assert boxes == [[10, 20, 300, 400]]
        assert calls[0]["url"].endswith("/detect")
        assert calls[0]["json"]["object"] == "tree"
        assert "model" not in calls[0]["json"]

    def test_detect_objects_degrades_to_an_empty_list(self, monkeypatch,
                                                      tmp_path):
        self._pin_keys(monkeypatch, ["k1"])
        self._fake_http(monkeypatch, [(200, {"objects": "not a list"})])
        assert vision.detect_objects(_write_png(tmp_path), "tree") == []

    def test_to_data_url_sniffs_the_mime_type(self, tmp_path):
        def _file(name, data):
            path = tmp_path / name
            path.write_bytes(data)
            return str(path)

        assert vision.to_data_url(_file("p.png", PNG_BYTES)).startswith(
            "data:image/png;base64,")
        assert vision.to_data_url(_file("j.jpg", b"\xff\xd8\xffmore")).startswith(
            "data:image/jpeg;base64,")
        assert vision.to_data_url(_file("b.bmp", b"BMbits")).startswith(
            "data:image/bmp;base64,")
        assert vision.to_data_url(_file("g.webp",
                                         b"RIFF1234WEBP")).startswith(
            "data:image/webp;base64,")
        # raw bytes take the same path as a file
        assert vision.to_data_url(PNG_BYTES).startswith("data:image/png;base64,")

    def test_strip_fence_removes_a_json_fence(self):
        assert vision._strip_fence("```json\n{\"a\": 1}\n```") == '{"a": 1}'
        assert vision._strip_fence('  {"a": 1}  ') == '{"a": 1}'

    def test_structured_analysis_parses_a_good_reply(self, monkeypatch):
        monkeypatch.setattr(
            vision, "describe_image",
            lambda image, instruction=None:
                '{"scene_summary": "s", "objects": ["a"]}')
        assert vision._structured_analysis("x") == {
            "scene_summary": "s", "objects": ["a"]}

    def test_structured_analysis_retries_then_degrades(self, monkeypatch):
        attempts = []

        def flaky(image, instruction=None):
            attempts.append(image)
            return "not json at all"

        monkeypatch.setattr(vision, "describe_image", flaky)
        out = vision._structured_analysis("img")
        assert out == {"description": "not json at all"}
        assert len(attempts) == vision._STRUCTURED_ATTEMPTS

    def test_analyze_image_answers_a_custom_question(self, monkeypatch):
        monkeypatch.setattr(vision, "describe_image",
                            lambda image, instruction=None: "42 dots")
        out = vision.analyze_image("img", {"question": "how many dots?"})
        assert out == {"answer": "42 dots"}

    def test_analyze_image_caps_the_box_objects(self, monkeypatch):
        objects = [f"obj{i}" for i in range(12)]
        monkeypatch.setattr(
            vision, "_structured_analysis",
            lambda image: {"scene_summary": "busy", "objects": objects})
        monkeypatch.setattr(vision, "detect_objects",
                            lambda image, name: [[0, 0, 1, 1]])
        out = vision.analyze_image("img")
        assert len(out["locations"]) == vision._MAX_BOX_OBJECTS
        assert "locations_note" in out
        assert out["locations"]["obj0"] == [[0, 0, 1, 1]]

    def test_analyze_image_survives_a_detect_failure(self, monkeypatch):
        monkeypatch.setattr(
            vision, "_structured_analysis",
            lambda image: {"scene_summary": "s", "objects": ["a", "b"]})

        def boom(image, name):
            raise vision.VisionError("detect failed")

        monkeypatch.setattr(vision, "detect_objects", boom)
        out = vision.analyze_image("img")
        assert out == {"scene_summary": "s", "objects": ["a", "b"]}

    def test_analyze_image_can_skip_the_boxes(self, monkeypatch):
        seen = []
        monkeypatch.setattr(
            vision, "_structured_analysis",
            lambda image: {"scene_summary": "s", "objects": ["a"]})
        monkeypatch.setattr(vision, "detect_objects",
                            lambda image, name: seen.append(name) or [])
        out = vision.analyze_image("img", {"boxes": False})
        assert "locations" not in out
        assert seen == []


class TestWirePreparation:
    def _history(self, path):
        return [
            {"role": "user", "content": "take a screenshot"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function",
                 "function": {"name": "browser", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "done"},
            {"role": "user", "content": [
                {"type": "text", "text": "what is this?"},
                {"type": "orion_image", "path": path, "label": "screenshot"}]},
        ]

    def test_vision_model_gets_a_data_uri(self, tmp_path):
        path = _write_png(tmp_path)
        wire = llm_client._prepare_messages_for_wire(
            self._history(path), "google", "gemini-3.5-flash")
        parts = [p for m in wire for p in (m.get("content") or [])
                 if isinstance(p, dict) and p.get("type") == "image_url"]
        assert len(parts) == 1
        assert parts[0]["image_url"]["url"].startswith("data:image/png;base64,")

    def test_text_only_model_gets_no_image_part(self, tmp_path):
        path = _write_png(tmp_path)
        wire = llm_client._prepare_messages_for_wire(
            self._history(path), "groq", "openai/gpt-oss-120b")
        parts = [p for m in wire for p in (m.get("content") or [])
                 if isinstance(p, dict) and p.get("type") == "image_url"]
        assert parts == []
        assert any("cannot view images" in str(p.get("text", "")).lower()
                   for m in wire for p in (m.get("content") or [])
                   if isinstance(p, dict))

    def test_the_number_of_images_is_capped(self, tmp_path):
        path = _write_png(tmp_path)
        history = []
        for i in range(6):
            history.append({"role": "user", "content": [
                {"type": "text", "text": f"shot {i}"},
                {"type": "orion_image", "path": path, "label": f"s{i}"}]})
        wire = llm_client._prepare_messages_for_wire(
            history, "google", "gemini-3.5-flash", max_images=2)
        parts = [p for m in wire for p in (m.get("content") or [])
                 if isinstance(p, dict) and p.get("type") == "image_url"]
        assert len(parts) == 2

    def test_the_most_recent_images_are_the_ones_kept(self, tmp_path):
        path = _write_png(tmp_path)
        history = [{"role": "user", "content": [
            {"type": "text", "text": "old"},
            {"type": "orion_image", "path": path, "label": "old"}]},
            {"role": "user", "content": [
                {"type": "text", "text": "new"},
                {"type": "orion_image", "path": path, "label": "new"}]}]
        wire = llm_client._prepare_messages_for_wire(
            history, "google", "gemini-3.5-flash", max_images=1)
        old_parts = wire[0]["content"]
        new_parts = wire[1]["content"]
        # The older picture was dropped, the recent one was inlined.
        assert not any(p.get("type") == "image_url" for p in old_parts)
        assert any(p.get("type") == "image_url" for p in new_parts)
        assert any("old" in str(p.get("text", "")) for p in old_parts)

    def test_the_original_messages_are_not_mutated(self, tmp_path):
        path = _write_png(tmp_path)
        history = self._history(path)
        llm_client._prepare_messages_for_wire(
            history, "google", "gemini-3.5-flash")
        assert history[3]["content"][1]["type"] == "orion_image"


class TestAttachmentQueue:
    def test_queue_and_pop(self, tmp_path):
        path = _write_png(tmp_path)
        tools.pop_image_attachments()
        tools.queue_image_attachment(path, "a screenshot")
        pending = tools.pop_image_attachments()
        assert len(pending) == 1
        assert pending[0]["path"] == os.path.abspath(path)
        assert pending[0]["label"] == "a screenshot"
        assert tools.pop_image_attachments() == []

    def test_a_missing_file_is_ignored(self):
        tools.pop_image_attachments()
        assert tools.queue_image_attachment("/no/such/file.png") == ""
        assert tools.pop_image_attachments() == []

    def test_data_uri_rejects_an_oversized_file(self, tmp_path):
        path = tmp_path / "big.bin"
        path.write_bytes(b"\x00" * 5000)
        assert tools.image_to_data_uri(str(path), max_bytes=1000) is None

    def test_data_uri_detects_the_mime_type(self, tmp_path):
        jpg = tmp_path / "x.jpg"
        jpg.write_bytes(b"\xff\xd8\xff" + b"\x00" * 32)
        uri = tools.image_to_data_uri(str(jpg))
        assert uri.startswith("data:image/jpeg;base64,")

    def test_image_message_is_a_user_message(self):
        # Google rejects an image part inside a tool message, so the picture
        # has to travel in a user message after the tool result.
        messages = [{"role": "tool", "tool_call_id": "c1", "content": "done"}]
        llm_client._append_image_message(
            messages, [{"path": "/tmp/x.png", "label": "shot"}])
        assert messages[-1]["role"] == "user"
        assert messages[-1]["content"][1]["type"] == "orion_image"

    def test_no_attachments_means_no_extra_message(self):
        messages = [{"role": "tool", "tool_call_id": "c1", "content": "done"}]
        llm_client._append_image_message(messages, [])
        assert len(messages) == 1


class TestHistoryPersistence:
    def test_a_multimodal_tool_result_survives_into_the_history(self):
        content = [{"type": "text", "text": "look"},
                   {"type": "orion_image", "path": "/tmp/x.png",
                    "label": "shot"}]
        out = context_manager._msg_to_history(
            {"role": "tool", "tool_call_id": "c1", "content": content})
        assert isinstance(out[0]["content"], list)
        assert out[0]["content"][1]["type"] == "orion_image"

    def test_a_plain_tool_result_is_unchanged(self):
        out = context_manager._msg_to_history(
            {"role": "tool", "tool_call_id": "c1", "content": "done"})
        assert out[0]["content"] == "done"


# ── 3. the browser sessions ──────────────────────────────────────────────────

class TestBrowserToolContract:
    def test_the_browser_tool_is_advertised(self):
        names = [t["function"]["name"] for t in tools.TOOLS_DESCRIPTION]
        assert "browser" in names
        assert "browse_web" in names

    def test_the_action_types_are_advertised(self):
        entry = next(t for t in tools.TOOLS_DESCRIPTION
                     if t["function"]["name"] == "browser")
        actions = entry["function"]["parameters"]["properties"]["action"]
        assert set(actions["enum"]) == {
            "open", "act", "navigate", "screenshot", "state", "close", "list"}

    def test_the_dispatch_route_exists(self):
        # The route table is built inside _dispatch_tool; the tool has to be
        # reachable by name.  action='list' touches nothing.
        tools._browser_close_all()
        out = llm_client._dispatch_tool({
            "function": {"name": "browser",
                         "arguments": '{"action": "list"}'}})
        assert "No browser sessions" in out

    def test_closing_an_unknown_session_reports_the_error(self):
        out = tools.browser(action="close", browser_id="does-not-exist")
        assert out.startswith("[ERROR]")

    def test_acting_on_an_unknown_session_reports_the_error(self):
        out = tools.browser(action="act", browser_id="does-not-exist",
                            actions=[{"type": "click", "selector": "#x"}])
        assert out.startswith("[ERROR]")

    def test_an_unknown_action_is_rejected(self):
        out = tools.browser(action="teleport")
        assert out.startswith("[ERROR]")

    def test_opening_without_a_url_is_rejected(self):
        out = tools.browser(action="open", url="")
        assert out.startswith("[ERROR]")

    def test_listing_with_no_sessions(self):
        tools._browser_close_all()
        assert "No browser sessions" in tools.browser(action="list")

    def test_the_session_registry_is_empty_after_close_all(self):
        tools._browser_close_all()
        assert tools._BROWSER_SESSIONS == {}


class TestBrowserHelpers:
    def test_element_extraction_includes_form_values(self):
        # A form control's current value is not part of its text content,
        # so reading back a field the model typed into has to ask for it
        # explicitly.
        src = open(os.path.join(CORE, "tools.py"), encoding="utf-8").read()
        assert "el.value" in src
        assert "[value: " in src

    def test_the_action_types_include_scroll_press_and_select(self):
        src = open(os.path.join(CORE, "tools.py"), encoding="utf-8").read()
        for action in ("scroll", "press", "select"):
            assert f'action_type == "{action}"' in src

    def test_the_browser_profile_lives_in_the_workspace(self):
        # /tmp is not writable on Termux and does not exist on Windows.
        assert os.path.join("workspace", ".browser") in tools._BROWSER_DIR
        assert os.path.join("workspace", "screenshots") in tools._SCREENSHOT_DIR

    def test_old_screenshots_are_pruned(self, tmp_path, monkeypatch):
        # Screenshots must not accumulate forever on a phone.
        shots = tmp_path / "shots"
        shots.mkdir()
        monkeypatch.setattr(tools, "_SCREENSHOT_DIR", str(shots))
        monkeypatch.setattr(tools, "_SCREENSHOT_KEEP", 3)
        for i in range(6):
            path = shots / f"shot_{i}.jpg"
            path.write_bytes(b"\xff\xd8\xff")
            os.utime(path, (1000 + i, 1000 + i))

        tools._prune_screenshots()
        left = sorted(p.name for p in shots.iterdir())
        assert left == ["shot_3.jpg", "shot_4.jpg", "shot_5.jpg"]

    def test_pruning_is_a_no_op_below_the_limit(self, tmp_path, monkeypatch):
        shots = tmp_path / "shots"
        shots.mkdir()
        monkeypatch.setattr(tools, "_SCREENSHOT_DIR", str(shots))
        monkeypatch.setattr(tools, "_SCREENSHOT_KEEP", 10)
        (shots / "only.jpg").write_bytes(b"\xff\xd8\xff")
        tools._prune_screenshots()
        assert (shots / "only.jpg").exists()

    def test_pruning_protects_pending_and_cached_images(self, tmp_path, monkeypatch):
        shots = tmp_path / "shots"
        shots.mkdir()
        monkeypatch.setattr(tools, "_SCREENSHOT_DIR", str(shots))
        monkeypatch.setattr(tools, "_SCREENSHOT_KEEP", 2)
        paths = []
        for index in range(6):
            path = shots / f"shot_{index}.jpg"
            path.write_bytes(b"\xff\xd8\xff")
            os.utime(path, (1000 + index, 1000 + index))
            paths.append(str(path))
        monkeypatch.setattr(
            tools, "_IMAGE_ATTACHMENTS", [{"path": paths[0], "label": "pending"}])
        monkeypatch.setattr(
            tools, "_IMAGE_DATA_URI_CACHE", {paths[1]: (1001, "cached")})

        tools._prune_screenshots()

        assert not os.path.exists(paths[2])
        assert not os.path.exists(paths[3])
        for index in (0, 1, 4, 5):
            assert os.path.exists(paths[index])

    def test_screenshot_names_do_not_collide_within_one_second(
            self, tmp_path, monkeypatch):
        monkeypatch.setattr(tools, "_SCREENSHOT_DIR", str(tmp_path))
        monkeypatch.setattr(tools, "_IMAGE_ATTACHMENTS", [])
        monkeypatch.setattr(tools, "_IMAGE_DATA_URI_CACHE", {})
        raw = base64.b64encode(b"\xff\xd8\xffnot-a-full-jpeg").decode()
        monkeypatch.setattr(
            tools, "_send_cdp",
            lambda *_args, **_kwargs: {"result": {"data": raw}},
        )
        session = {"ws": object(), "msg_id": 1}
        first = tools._browser_screenshot(session, label="same")
        second = tools._browser_screenshot(session, label="same")
        assert first != second
        assert os.path.isfile(first) and os.path.isfile(second)

    def test_pruning_a_missing_directory_does_not_raise(self, tmp_path,
                                                        monkeypatch):
        monkeypatch.setattr(tools, "_SCREENSHOT_DIR",
                            str(tmp_path / "does-not-exist"))
        tools._prune_screenshots()  # must not raise


# ── 4. the extended NVIDIA image registry ────────────────────────────────────

class TestNvidiaImageRegistry:
    ALL_CATALOGUE_MODELS = [
        "black-forest-labs/flux-3-image-klein",
        "black-forest-labs/flux.2-klein-4b",
        "black-forest-labs/flux.1-dev",
        "black-forest-labs/flux.1-schnell",
        "black-forest-labs/flux.1-kontext-dev",
        "qwen/qwen-image",
        "qwen/qwen-image-edit",
        "nvidia/qwen-image-edit-nvpcb-ovsl2sl",
        "stabilityai/stable-diffusion-3.5-large",
    ]

    def test_every_catalogue_model_is_registered(self):
        names = [s["name"] for s in IMAGE_MODEL_SLOTS]
        for model in self.ALL_CATALOGUE_MODELS:
            assert model in names, model

    def test_the_self_hosted_models_are_flagged(self):
        # These 404 from ai.api.nvidia.com — they are self-hosted NIMs.
        for model in ("qwen/qwen-image", "qwen/qwen-image-edit",
                      "nvidia/qwen-image-edit-nvpcb-ovsl2sl",
                      "stabilityai/stable-diffusion-3.5-large"):
            slot = next(s for s in IMAGE_MODEL_SLOTS if s["name"] == model)
            assert slot.get("hosted_available") is False, model
            assert slot.get("hosted_note"), model

    def test_the_hosted_models_are_flagged(self):
        for model in ("black-forest-labs/flux-3-image-klein",
                      "black-forest-labs/flux.2-klein-4b",
                      "black-forest-labs/flux.1-dev",
                      "black-forest-labs/flux.1-schnell",
                      "black-forest-labs/flux.1-kontext-dev"):
            slot = next(s for s in IMAGE_MODEL_SLOTS if s["name"] == model)
            assert slot.get("hosted_available") is not False, model

    def test_every_model_has_its_own_size_grid(self):
        for slot in IMAGE_MODEL_SLOTS:
            if slot.get("provider_id") != "nvidia-images":
                continue
            enum = slot.get("size_enum")
            assert enum, slot["name"]
            assert 1024 in enum, slot["name"]
            assert all(v > 0 for v in enum), slot["name"]

    def test_the_flux1_grid_is_the_narrow_one(self):
        slot = next(s for s in IMAGE_MODEL_SLOTS
                    if s["name"] == "black-forest-labs/flux.1-dev")
        assert slot["size_enum"] == (768, 832, 896, 960, 1024, 1088,
                                     1152, 1216, 1280, 1344)

    def test_the_klein_grid_is_the_wide_one(self):
        slot = next(s for s in IMAGE_MODEL_SLOTS
                    if s["name"] == "black-forest-labs/flux.2-klein-4b")
        assert slot["size_enum"][0] == 512
        assert slot["size_enum"][-1] == 1568

    def test_the_image_editing_model_requires_an_image(self):
        slot = next(s for s in IMAGE_MODEL_SLOTS
                    if s["name"] == "black-forest-labs/flux.1-kontext-dev")
        assert slot.get("requires_image") is True


class TestNvidiaImageBody:
    def _slot(self, name):
        return next(s for s in IMAGE_MODEL_SLOTS if s["name"] == name)

    def test_the_size_is_snapped_onto_the_models_own_grid(self):
        slot = self._slot("black-forest-labs/flux.1-dev")
        body = tools._build_nvidia_image_body(slot, "x", width=1000, height=1000)
        assert body["width"] in slot["size_enum"]
        assert body["height"] in slot["size_enum"]

    def test_the_flux1_grid_rejects_the_klein_only_sizes(self):
        slot = self._slot("black-forest-labs/flux.1-dev")
        body = tools._build_nvidia_image_body(slot, "x", width=512, height=512)
        assert body["width"] == 768  # 512 is not in the FLUX.1 grid

    def test_the_klein_grid_accepts_512(self):
        slot = self._slot("black-forest-labs/flux.2-klein-4b")
        body = tools._build_nvidia_image_body(slot, "x", width=512, height=512)
        assert body["width"] == 512

    def test_the_pixel_budget_is_enforced(self):
        slot = self._slot("black-forest-labs/flux-3-image-klein")
        body = tools._build_nvidia_image_body(slot, "x", width=1568, height=1568)
        assert body["width"] * body["height"] <= 1062400

    def test_the_mode_key_is_never_sent(self):
        # flux.2-klein-4b and flux.1-kontext-dev reject it as an extra
        # field; flux-3-image-klein defaults to text-to-image anyway.
        for slot in IMAGE_MODEL_SLOTS:
            if slot.get("provider_id") != "nvidia-images":
                continue
            body = tools._build_nvidia_image_body(slot, "x")
            assert "mode" not in body, slot["name"]

    def test_negative_prompt_only_where_it_is_supported(self):
        supported = self._slot("black-forest-labs/flux-3-image-klein")
        body = tools._build_nvidia_image_body(supported, "x",
                                              negative_prompt="blurry")
        assert body["negative_prompt"] == "blurry"

        unsupported = self._slot("black-forest-labs/flux.2-klein-4b")
        body2 = tools._build_nvidia_image_body(unsupported, "x",
                                               negative_prompt="blurry")
        assert "negative_prompt" not in body2

    def test_cfg_scale_is_clamped_per_model(self):
        klein = self._slot("black-forest-labs/flux.2-klein-4b")
        body = tools._build_nvidia_image_body(klein, "x", cfg_scale=3.5)
        assert body["cfg_scale"] <= 1.0

        dev = self._slot("black-forest-labs/flux.1-dev")
        body2 = tools._build_nvidia_image_body(dev, "x", cfg_scale=1.0)
        assert body2["cfg_scale"] > 1.0

    def test_steps_are_clamped_per_model(self):
        klein = self._slot("black-forest-labs/flux.2-klein-4b")
        body = tools._build_nvidia_image_body(klein, "x", steps=30)
        assert body["steps"] <= 4


class TestNvidiaImageHealth:
    def test_a_failed_endpoint_is_skipped_afterwards(self):
        tools._NVIDIA_IMAGE_HEALTH.clear()
        assert tools._nvidia_image_is_healthy("black-forest-labs/flux.1-dev")
        tools._nvidia_image_mark_failure("black-forest-labs/flux.1-dev")
        assert not tools._nvidia_image_is_healthy("black-forest-labs/flux.1-dev")
        tools._nvidia_image_mark_success("black-forest-labs/flux.1-dev")
        assert tools._nvidia_image_is_healthy("black-forest-labs/flux.1-dev")
        tools._NVIDIA_IMAGE_HEALTH.clear()

    def test_the_cooldown_grows_with_repeated_failures(self):
        tools._NVIDIA_IMAGE_HEALTH.clear()
        name = "black-forest-labs/flux.1-schnell"
        tools._nvidia_image_mark_failure(name)
        first = tools._NVIDIA_IMAGE_HEALTH[name]["fails"]
        tools._nvidia_image_mark_failure(name)
        second = tools._NVIDIA_IMAGE_HEALTH[name]["fails"]
        assert second > first
        tools._NVIDIA_IMAGE_HEALTH.clear()

    def test_the_timeout_is_bounded(self):
        # A hung endpoint must not stall the whole rotation for minutes.
        assert tools._NVIDIA_IMAGE_TIMEOUT <= 90


# ── 5. the tool wiring ───────────────────────────────────────────────────────

class TestToolWiring:
    def test_the_browser_route_is_registered(self):
        assert "browser" in tools._SUB_TOOL_FUNCS
        assert tools._SUB_TOOL_FUNCS["browser"] is tools.browser

    def test_the_generated_image_is_attached_for_the_model(self):
        src = open(os.path.join(CORE, "tools.py"), encoding="utf-8").read()
        assert "_attach_generated_image" in src
        assert "queue_image_attachment" in src

    def test_the_generate_image_schema_lists_the_nvidia_models(self):
        entry = next(t for t in tools.TOOLS_DESCRIPTION
                     if t["function"]["name"] == "generate_image")
        description = entry["function"]["description"]
        assert "flux-3-image-klein" in description
        assert "flux.1-schnell" in description
        assert "flux.1-kontext-dev" in description
        assert "qwen/qwen-image" in description

    def test_the_generate_image_schema_has_the_new_arguments(self):
        entry = next(t for t in tools.TOOLS_DESCRIPTION
                     if t["function"]["name"] == "generate_image")
        props = entry["function"]["parameters"]["properties"]
        assert "negative_prompt" in props
        assert "screenshot" not in props  # that belongs to browser/browse_web

    def test_the_browse_web_schema_has_the_screenshot_argument(self):
        entry = next(t for t in tools.TOOLS_DESCRIPTION
                     if t["function"]["name"] == "browse_web")
        props = entry["function"]["parameters"]["properties"]
        assert "screenshot" in props

    def test_the_analyze_image_schema_is_minimal(self):
        entry = next(t for t in tools.TOOLS_DESCRIPTION
                     if t["function"]["name"] == "analyze_image")
        fn = entry["function"]
        params = fn["parameters"]
        assert params["required"] == ["image_path"]
        assert set(params["properties"]) == {"image_path", "options"}
        assert "question" in params["properties"]["options"]["description"]
        assert "Moondream" in fn["description"]
        assert "analyze_image" in tools._SUB_TOOL_FUNCS
        assert tools._SUB_TOOL_FUNCS["analyze_image"] is tools.analyze_image


class TestAnalyzeImageTool:
    def test_direct_and_dispatch_success_return_complete_raw_output(
            self, monkeypatch, tmp_path):
        img_path = _write_png(tmp_path)
        calls = []
        payload = {
            "scene_summary": "a desk with a monitor",
            "objects": ["monitor", "keyboard"],
            "relationships": ["keyboard in front of the monitor"],
            "ocr_text": "hello",
            "locations": {"monitor": [[10, 10, 500, 400]]},
        }

        def fake_analyze(path, options=None):
            calls.append({"path": path, "options": options})
            return dict(payload)

        monkeypatch.setattr(tools._vision, "analyze_image", fake_analyze)
        monkeypatch.setattr(tools._vision, "available", lambda: True)
        monkeypatch.setattr(llm_client.plugin_manager, "is_tool_allowed",
                            lambda _n: True)
        monkeypatch.setattr(tools, "request_file_permission",
                            lambda *_args: (True, ""))

        direct = tools.analyze_image(
            image_path=img_path, options={"question": "what is this?"},
        )
        assert direct == payload
        assert calls[0] == {
            "path": os.path.abspath(img_path),
            "options": {"question": "what is this?"},
        }

        dispatched = llm_client._dispatch_tool({
            "function": {
                "name": "analyze_image",
                "arguments": json.dumps({"image_path": img_path}),
            }
        })
        assert json.loads(dispatched) == payload
        assert calls[1] == {"path": os.path.abspath(img_path), "options": None}

    def test_analyze_image_rejects_missing_file_urls_and_invalid_options(
            self, monkeypatch, tmp_path):
        img_path = _write_png(tmp_path)
        monkeypatch.setattr(tools, "request_file_permission",
                            lambda *_args: (True, ""))
        monkeypatch.setattr(tools._vision, "available", lambda: True)
        monkeypatch.setattr(tools._vision, "analyze_image",
                            lambda *_a, **_kw: {})

        missing = tools.analyze_image(str(tmp_path / "does_not_exist.png"))
        assert missing.startswith("[ERROR]")

        remote = tools.analyze_image("https://example.com/a.png")
        assert remote.startswith("[ERROR]")

        data_uri = tools.analyze_image("data:image/png;base64,AAAA")
        assert data_uri.startswith("[ERROR]")

        invalid = tools.analyze_image(img_path, options=[])
        assert invalid.startswith("[ERROR]")
        assert "options" in invalid.lower()

    def test_analyze_image_respects_permission_denial(self, monkeypatch,
                                                      tmp_path):
        img_path = _write_png(tmp_path)
        called = False

        def fail_if_called(*_args, **_kwargs):
            nonlocal called
            called = True
            return {}

        monkeypatch.setattr(tools._vision, "analyze_image", fail_if_called)
        monkeypatch.setattr(tools, "request_file_permission",
                            lambda *_args: (False, "[PERMISSION DENIED] blocked"))

        res = tools.analyze_image(img_path)
        assert res == "[PERMISSION DENIED] blocked"
        assert not called

    def test_analyze_image_reports_an_unconfigured_key(self, monkeypatch,
                                                       tmp_path):
        img_path = _write_png(tmp_path)
        monkeypatch.setattr(tools, "request_file_permission",
                            lambda *_args: (True, ""))
        monkeypatch.setattr(tools._vision, "available", lambda: False)

        def boom(*_a, **_kw):
            raise AssertionError("no key means no cloud call")

        monkeypatch.setattr(tools._vision, "analyze_image", boom)
        res = tools.analyze_image(img_path)
        assert res.startswith("[ERROR]")
        assert "unavailable" in res

    def test_a_vision_error_is_reported_not_raised(self, monkeypatch,
                                                   tmp_path):
        img_path = _write_png(tmp_path)
        monkeypatch.setattr(tools, "request_file_permission",
                            lambda *_args: (True, ""))
        monkeypatch.setattr(tools._vision, "available", lambda: True)

        def failing(_path, options=None):
            raise tools._vision.VisionError("every key failed")

        monkeypatch.setattr(tools._vision, "analyze_image", failing)
        res = tools.analyze_image(img_path)
        assert res == "[ERROR] Cloud vision analysis failed: every key failed"
