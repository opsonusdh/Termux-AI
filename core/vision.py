"""Cloud vision — the runtime's eyes (Moondream).

Mirage's on-device engine is retired: the cactus package path, the wasm
bridge in ``core/mirage_server.py`` and the pinned weights under
``data/models/mirage/`` are no longer part of the seeing pipeline.  Seeing
is a cloud call to Moondream (https://api.moondream.ai/v1), whose
vision-to-text model answers the native ``/query`` (description, VQA) and
``/detect`` (bounding boxes) endpoints.

One function is the contract the rest of the runtime uses:

    describe_image(image) -> str

``image`` is a local file path or raw image bytes; the return value is the
picture's description as plain text.  Everything else here — multi-key
rotation, the ``/detect`` skill, the structured analysis behind the
``analyze_image`` tool — exists to serve that call.

API keys live in ``config/api.keys`` under ``"moondream"`` as a list, like
every other provider, so several keys can be configured; the rotation is
the same cursor-plus-cooldown scheme ``core.llm_client`` uses for chat
keys.  ``core.models.OCR_MODEL_SLOTS`` is the declarative model list.
"""

import base64
import json
import os
import sys
import threading
import time

import httpx

# Path bootstrap (core/ first, root second — mirrors every core module).
_CORE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_CORE)
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)
if _ROOT not in sys.path:
    sys.path.insert(1, _ROOT)

from core.models import OCR_MODEL_SLOTS, PROVIDERS  # noqa: E402

API_BASE = PROVIDERS["moondream"]["base_url"].rstrip("/")

# A key that answered 401/403/429 is skipped for this long before a retry.
KEY_COOLDOWN = 300.0
# The structured analysis asks for JSON; the model occasionally wraps it in
# a fence or garbles it, so a few attempts are made before degrading.
_STRUCTURED_ATTEMPTS = 3
# Bounding boxes cost one /detect call per object; the list is capped so a
# busy screenshot cannot burn the key quota.
_MAX_BOX_OBJECTS = 10

_lock = threading.Lock()
_cursor = 0
_exhausted: dict[str, float] = {}

_UNAVAILABLE_NOTE = ("no moondream API key is configured "
                     "(api.keys 'moondream' or MOONDREAM_API_KEY)")


class VisionError(RuntimeError):
    """A describe/detect attempt failed on every configured key."""


def _keys() -> list[str]:
    """The configured moondream keys.

    ``core.llm_client`` loads api.keys (with the MOONDREAM_API_KEY
    environment fallback) for every provider and registers every value with
    the redaction filter, so its table is the source of truth.  It is
    imported lazily: llm_client imports this module itself, and a direct
    import here would be circular at load time.
    """
    try:
        from core import llm_client
        return list(llm_client.API_KEYS.get("moondream", []))
    except Exception:  # noqa: BLE001 — standalone use must still see
        key = os.environ.get("MOONDREAM_API_KEY", "")
        if not key:
            return []
        try:
            from core import confidential
            confidential.register_secret(key, "moondream key")
        except Exception:  # noqa: BLE001 — redaction must not block seeing
            pass
        return [key]


def available() -> bool:
    """Whether a cloud vision call is possible at all (a key is set)."""
    return bool(_keys())


def _synchronized(function):
    def wrapper(*args, **kwargs):
        with _lock:
            return function(*args, **kwargs)
    return wrapper


@_synchronized
def _mark_key_exhausted(key: str) -> None:
    _exhausted[key] = time.time()


@_synchronized
def _candidate_keys() -> list[str]:
    """Round-robin rotation over the keys whose cooldown has elapsed."""
    keys = [k for k in _keys()
            if time.time() - _exhausted.get(k, 0.0) >= KEY_COOLDOWN]
    if not keys:
        return []
    global _cursor
    start = _cursor % len(keys)
    _cursor = (_cursor + 1) % len(keys)
    return keys[start:] + keys[:start]


def to_data_url(image) -> str:
    """Encode a local file path or raw bytes as a data: URL.

    The MIME type is sniffed from the magic bytes so a PNG is never sent
    labelled as JPEG.
    """
    if isinstance(image, (bytes, bytearray)):
        data = bytes(image)
    else:
        with open(os.path.expanduser(str(image)), "rb") as handle:
            data = handle.read()
    mime = "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        mime = "image/png"
    elif data[:3] == b"GIF":
        mime = "image/gif"
    elif data[:2] == b"BM":
        mime = "image/bmp"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        mime = "image/webp"
    return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")


def _post(path: str, payload: dict, timeout: float) -> dict:
    """POST one Moondream request, rotating keys on auth/rate failures.

    401/403/429 marks the key exhausted and tries the next one; any other
    non-2xx status (or a transport error) fails the call immediately —
    there is nothing another key would fix about a malformed request.
    """
    errors: list[str] = []
    for key in _candidate_keys():
        try:
            response = httpx.post(
                f"{API_BASE}{path}",
                headers={"X-Moondream-Auth": key,
                         "Content-Type": "application/json"},
                json=payload,
                timeout=timeout,
            )
        except httpx.HTTPError as error:
            raise VisionError(f"{path}: {error}") from error
        if response.status_code in (401, 403, 429):
            _mark_key_exhausted(key)
            errors.append(f"{path}: HTTP {response.status_code}")
            continue
        if response.status_code >= 400:
            raise VisionError(
                f"{path}: HTTP {response.status_code} "
                f"{response.text[:200]}")
        try:
            return response.json()
        except ValueError as error:
            raise VisionError(f"{path}: invalid JSON reply") from error
    raise VisionError("; ".join(errors) or _UNAVAILABLE_NOTE)


def _slot_for(provider_id: str) -> dict | None:
    """The first configured OCR slot for one provider, or ``None``."""
    for slot in OCR_MODEL_SLOTS:
        if slot.get("provider_id") == provider_id:
            return slot
    return None


_DEFAULT_INSTRUCTION = (
    "Describe this image in detail: what is happening, every distinct "
    "object that is visible, any text on screen, and the spatial layout."
)


def describe_image(image, instruction: str | None = None) -> str:
    """Describe one image (a local path or raw bytes) as plain text.

    This is the single entry the rest of the runtime calls — both the
    ``analyze_image`` tool and the eyes of a model that cannot see images
    go through here.  ``instruction`` replaces the default "describe"
    question, so the same call answers arbitrary visual questions.

    Raises :class:`VisionError` when no key is configured or every
    configured key failed.
    """
    slot = _slot_for("moondream")
    if slot is None:
        raise VisionError("no moondream slot in OCR_MODEL_SLOTS")
    data = _post("/query", {
        "model": slot["name"],
        "image_url": to_data_url(image),
        "question": instruction or _DEFAULT_INSTRUCTION,
    }, float(slot.get("timeout", 30.0)))
    answer = str(data.get("answer") or "").strip()
    if not answer:
        raise VisionError("/query returned an empty answer")
    return answer


def detect_objects(image, object_name: str) -> list:
    """Bounding boxes for one object label via the native /detect skill.

    Each box is ``[x_min, y_min, x_max, y_max]`` on Moondream's normalized
    0-1 scale (verified live: the /detect replies carry 0-1 floats, not the
    0-1000 integers the older docs describe).  An empty list means the
    object was not found.
    """
    slot = _slot_for("moondream")
    if slot is None:
        raise VisionError("no moondream slot in OCR_MODEL_SLOTS")
    data = _post("/detect", {
        "image_url": to_data_url(image),
        "object": object_name,
    }, float(slot.get("timeout", 30.0)))
    objects = data.get("objects")
    return objects if isinstance(objects, list) else []


_STRUCTURED_INSTRUCTION = (
    "Analyze this image and return ONLY valid JSON with exactly these "
    'keys: "scene_summary" (detailed paragraph of everything happening), '
    '"objects" (list of every distinct object visible), "relationships" '
    "(list of how the objects interact or sit relative to each other), "
    '"ocr_text" (all visible text, labels, or signs).'
)


def _strip_fence(text: str) -> str:
    """Remove a ```json fence around a model reply, if there is one."""
    text = text.strip()
    if text.startswith("```"):
        text = text.strip("`").strip()
        if text[:4].lower() == "json":
            text = text[4:]
    return text.strip()


def _structured_analysis(image) -> dict:
    """The full perception dict, or a plain description when JSON fails."""
    last = ""
    for _ in range(_STRUCTURED_ATTEMPTS):
        last = describe_image(image, _STRUCTURED_INSTRUCTION)
        try:
            parsed = json.loads(_strip_fence(last))
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(parsed, dict):
            return parsed
    return {"description": last}


def analyze_image(image, options: dict | None = None) -> dict:
    """The ``analyze_image`` tool body: structured perception plus boxes.

    ``options`` (all optional):
      * ``question`` — a custom question; the answer comes back under
        ``answer`` instead of the structured keys.
      * ``boxes`` — include ``locations`` (a ``[x_min, y_min, x_max,
        y_max]`` box list per object, normalized 0-1 scale).  Default
        ``True``.
    """
    options = options if isinstance(options, dict) else {}
    question = options.get("question")
    if question:
        return {"answer": describe_image(image, str(question))}

    result = _structured_analysis(image)
    if options.get("boxes", True):
        objects = result.get("objects")
        if isinstance(objects, list) and objects:
            locations: dict[str, list] = {}
            for name in objects[:_MAX_BOX_OBJECTS]:
                if not isinstance(name, str) or not name.strip():
                    continue
                try:
                    locations[name] = detect_objects(image, name.strip())
                except VisionError:
                    break  # keep the analysis; boxes are an enrichment
            if locations:
                result["locations"] = locations
                if len(objects) > _MAX_BOX_OBJECTS:
                    result["locations_note"] = (
                        f"boxes are capped at the first {_MAX_BOX_OBJECTS} "
                        "objects")
    return result
