import os
import sys
import time
import json
import re
import copy
import functools
import threading

# Path bootstrap
_CORE   = os.path.dirname(os.path.abspath(__file__))
_ROOT   = os.path.dirname(_CORE)
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)
if _ROOT not in sys.path:
    sys.path.insert(1, _ROOT)

import paths
from agent import state_manager
from openai import OpenAI
import httpx
from core.renderer import (RED, YELLOW, RESET, GRAY, GREEN, BLUE, CYAN, MAG, DIM,
                           highlight_code, language_for_path, render_tool_code)
from core import tools as _tool_runtime
from core import runtime_log
from core import spill as _spill
from core import tool_pipeline as _tool_pipeline
from core import confidential
from core.tools import *
from core.plugin_manager import plugin_manager
from core import mcp_client
from core import hooks as _hooks
import context_manager as _cm
import context_compressor as _cc
import core.display_state as display_state
from core.models import (PROVIDERS, MODEL_SLOTS, AGENT_MODEL_SLOTS,
                       model_supports_vision, reasoning_request_kwargs)
from core import vision as _vision

with open(paths.PROMPT_FILE, encoding="utf-8") as file:
    SYSTEM_PROMPT = file.read()
with open(paths.AGENT_PROMPT_FILE, encoding="utf-8") as file:
    _AGENT_SYSTEM_PROMPT = file.read()


def _load_api_keys() -> dict[str, list[str]]:
    path = paths.API_KEYS_FILE
    res: dict[str, list[str]] = {}

    if os.path.exists(path):
        try:
            raw = open(path, "r", encoding="utf-8").read()
            # Strip control characters (except whitespace) that break JSON parsing
            raw = "".join(ch for ch in raw if ch == "\n" or ch == "\r" or ch == "\t" or ord(ch) >= 32)
            raw = raw.strip()
            data = json.loads(raw)
            res = {k: (v if isinstance(v, list) else [v]) for k, v in data.items()}
        except json.JSONDecodeError:
            # Legacy plain-text format: one key per line (no braces, no quotes)
            # Only use this fallback if the file does NOT look like JSON.
            raw = open(path, "r", encoding="utf-8").read().strip()
            if raw and not (raw.startswith("{") or raw.startswith("[")):
                keys = [line.strip() for line in raw.splitlines() if line.strip()]
                print(f"{YELLOW}[WARN] api.keys is legacy plain-text format. {RESET}")
                res = {"google": keys}
            else:
                # File looks like JSON but failed to parse — surface the error
                raise

    # Fallback to Environment Variables
    env_map = {
        "openrouter": ["OPENROUTER_API_KEY"],
        "google":     ["GEMINI_API_KEY", "GOOGLE_API_KEY"],
        "groq":       ["GROQ_API_KEY"],
        "nvidia":     ["NVIDIA_API_KEY"],
        "moondream":  ["MOONDREAM_API_KEY"],
    }
    for provider, env_vars in env_map.items():
        existing = res.get(provider, [])
        for ev in env_vars:
            val = os.environ.get(ev)
            if val and val not in existing:
                existing.append(val)
        res[provider] = existing

    # Every key this runtime can use is a secret it holds *by value*.  The
    # redaction filter is told about them so a tool result that carries one
    # is scrubbed whatever the key's shape — the shape rules alone were
    # measured to miss two of the configured keys.
    for provider, values in res.items():
        for key in values:
            confidential.register_secret(key, f"{provider} key")

    return res

API_KEYS: dict[str, list[str]] = _load_api_keys()

# The OAuth client secret and the Google refresh tokens are credentials this
# runtime holds too, so they are registered with the redaction filter as
# well.  A Google refresh token is an opaque string with no recognisable
# shape — only the literal value identifies it.  The GitHub module does the
# same for its client secret and stored tokens (GitHub token *shapes* are
# recognised by pattern; the client secret is not, so it needs the literal).
try:
    from core import google_oauth as _google_oauth
    _google_oauth.register_stored_secrets()
except Exception as _oauth_reg_error:  # noqa: BLE001 — never block start-up
    print(f"{YELLOW}[WARN] Could not register the stored OAuth secrets "
          f"with the redaction filter: {_oauth_reg_error}{RESET}")

try:
    from core import github_oauth as _github_oauth_module
    _github_oauth_module.register_stored_secrets()
except Exception as _github_reg_error:  # noqa: BLE001 — never block start-up
    print(f"{YELLOW}[WARN] Could not register the stored GitHub secrets "
          f"with the redaction filter: {_github_reg_error}{RESET}")

# Tracks whether we are currently executing an autonomous agent task
_in_agent_mode = False


def _warn_missing_keys() -> None:
    seen: set[str] = set()
    for slot in MODEL_SLOTS + AGENT_MODEL_SLOTS:
        pid = slot["provider_id"]
        if pid not in seen:
            seen.add(pid)
            keys = API_KEYS.get(pid, [])
            if not keys:
                print(
                    f"{YELLOW}[WARN] Provider '{pid}' has no API keys in api.keys or environment. "
                    f"All its slots will be skipped.{RESET}"
                )

_warn_missing_keys()

# Simplified availability state:
# - _bad_models: permanently disabled (model not found, repeated invalid requests)
# - _key_cursor: per (provider, model) cursor for key rotation
_bad_models: set[tuple[str, str]] = set()
_key_cursor: dict[tuple[str, str], int] = {}

# Persistent consecutive same-status-code error tracking across all API calls.
# Keyed by (provider_id, model_name). When the same HTTP status code is seen
# _SAME_STATUS_THRESHOLD times in a row the current API key is exhausted and
# the next key is tried. Any successful response resets the counter to 0.
_SAME_STATUS_THRESHOLD = 10
# Internal finish reason for a connection that dies after streaming output.
# Two resumes make progress possible without letting a dead stream loop forever.
_STREAM_INTERRUPTED = "stream_interrupted"
_MAX_STREAM_RECOVERIES = 2
_consecutive_error_status: dict[tuple[str, str], int | None] = {}
_consecutive_error_count: dict[tuple[str, str], int] = {}
_persistent_exhausted_keys: dict[tuple[str, str], set[str]] = {}
# Timestamps when keys were added to _persistent_exhausted_keys, so they
# can be retried after _EXHAUSTED_COOLDOWN seconds (rate-limit reset window).
_exhausted_key_timestamps: dict[tuple[str, str], dict[str, float]] = {}

# Inference may run in parallel in different web sessions.  Keep provider
# health/key bookkeeping atomic, but never hold this lock across a provider
# request, retry sleep, tool call, or any other blocking external operation.
_provider_state_lock = threading.RLock()


def _provider_state_synchronized(function):
    """Run one short provider-state operation under the shared reentrant lock."""
    @functools.wraps(function)
    def synchronized(*args, **kwargs):
        with _provider_state_lock:
            return function(*args, **kwargs)
    return synchronized


@_provider_state_synchronized
def _next_key(
    provider_id: str,
    model_name: str,
    excluded_keys: set[str] | None = None,
) -> str | None:
    """Get next available API key for the given provider+model."""
    keys = API_KEYS.get(provider_id, [])
    if not keys or (provider_id, model_name) in _bad_models:
        return None

    excluded_keys = excluded_keys or set()

    cursor_key = (provider_id, model_name)
    idx = _key_cursor.get(cursor_key, 0) % len(keys)
    for offset in range(len(keys)):
        key = keys[(idx + offset) % len(keys)]
        if key in excluded_keys:
            continue
        _key_cursor[cursor_key] = (keys.index(key) + 1) % len(keys)
        return key
    return None


@_provider_state_synchronized
def _mark_model_bad(provider_id: str, model_name: str) -> None:
    _bad_models.add((provider_id, model_name))


@_provider_state_synchronized
def _reset_provider(provider_id: str) -> None:
    # Reset per-model key cursors for this provider
    for key in list(_key_cursor):
        if key[0] == provider_id:
            _key_cursor.pop(key, None)


@_provider_state_synchronized
def _reset_error_counters(provider_id: str, model_name: str) -> None:
    """Reset persistent error counters for a provider+model (called on success).

    A successful API response means the current key/model is healthy again, so
    the same-status-code streak is zeroed and the exhausted-key set is cleared.
    This is what makes a single success reset the 10-strike counter.
    """
    _pkey = (provider_id, model_name)
    _consecutive_error_status[_pkey] = None
    _consecutive_error_count[_pkey] = 0
    _persistent_exhausted_keys.pop(_pkey, None)
    _exhausted_key_timestamps.pop(_pkey, None)


@_provider_state_synchronized
def _get_exhausted_keys(pid: str, model_name: str,
                        exhausted_keys: dict) -> set[str]:
    """Union of locally- and persistently-exhausted keys for a provider+model.

    Keys that have been in _persistent_exhausted_keys for longer than
    _EXHAUSTED_COOLDOWN seconds are automatically released — a rate-limit
    or transient-server-error lock should be temporary, not permanent.
    Without this, a single 429 storm (10 rapid retries) would blacklist a
    key forever, since the only other clearance path is a successful API
    response, which is impossible while the key is blocked.
    """
    pkey = (pid, model_name)
    merged = (
        exhausted_keys.get(pkey, set())
        | _persistent_exhausted_keys.get(pkey, set())
    )
    # Expiry sweep: release keys whose cooldown has elapsed
    timestamps = _exhausted_key_timestamps.get(pkey, {})
    if timestamps:
        now = time.time()
        expired = [
            k for k, ts in timestamps.items()
            if now - ts >= _EXHAUSTED_COOLDOWN
        ]
        if expired:
            persistent = _persistent_exhausted_keys.get(pkey)
            if persistent is not None:
                for k in expired:
                    persistent.discard(k)
                if not persistent:
                    _persistent_exhausted_keys.pop(pkey, None)
            for k in expired:
                timestamps.pop(k, None)
            if not timestamps:
                _exhausted_key_timestamps.pop(pkey, None)
    # Recompute merged AFTER the cooldown sweep so that keys which are both
    # locally exhausted (this call) and past their persistent cooldown are
    # still retained — local exhaustion has no cooldown and must keep the
    # key blocked for the remainder of this _ask_with_slots call.
    merged = (
        exhausted_keys.get(pkey, set())
        | _persistent_exhausted_keys.get(pkey, set())
    )
    return merged


@_provider_state_synchronized
def _record_error_status(provider_id: str, model_name: str,
                         status: int | None) -> int:
    """Increment and return one provider/model same-status error streak."""
    pkey = (provider_id, model_name)
    if (pkey in _consecutive_error_count
            and status == _consecutive_error_status.get(pkey)):
        _consecutive_error_count[pkey] += 1
    else:
        _consecutive_error_status[pkey] = status
        _consecutive_error_count[pkey] = 1
    return _consecutive_error_count[pkey]


@_provider_state_synchronized
def _clear_error_streak(provider_id: str, model_name: str) -> None:
    """Reset only the consecutive-error streak, retaining exhausted keys."""
    pkey = (provider_id, model_name)
    _consecutive_error_status[pkey] = None
    _consecutive_error_count[pkey] = 0


@_provider_state_synchronized
def _mark_key_exhausted(provider_id: str, model_name: str, api_key: str) -> None:
    """Remember one exhausted key and its cooldown start as one atomic update."""
    pkey = (provider_id, model_name)
    _persistent_exhausted_keys.setdefault(pkey, set()).add(api_key)
    _exhausted_key_timestamps.setdefault(pkey, {})[api_key] = time.time()


def _log_api_error_log(
    provider_id: str,
    model_name: str,
    status: int | None,
    count: int,
    threshold: int,
    key_switched: bool = False,
    message: str = "",
) -> None:
    """Append a concise API-error line to ``workspace/error.log`` for diagnostics."""
    try:
        with open(
            os.path.join(paths.WORKSPACE_DIR, "error.log"),
            "a",
            encoding="utf-8",
        ) as fh:
            ts = time.strftime("%Y-%m-%dT%H:%M:%S")
            suffix = " - key switched, continuing workflow" if key_switched else ""
            detail = f" | {message.strip()[:200]}" if message else ""
            fh.write(
                f"[{ts}] [{provider_id}/{model_name}] API error "
                f"(status {status or 'unknown'}), attempt "
                f"{count}/{threshold} on current key{suffix}{detail}.\n"
            )
    except Exception:
        pass


def _error_status(exc: Exception) -> int | None:
    """Extract HTTP status code from an exception."""
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        return status
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(status, int):
        return status
    message = str(exc)
    for code in (400, 401, 403, 404, 429, 500, 502, 503, 504):
        if re.search(rf"\b{code}\b", message):
            return code
    return None


# Phrasing that providers actually use when the *prompt* does not fit.
# The old matcher looked for bare words ("context", "exceed", "window"),
# which also matched unrelated failures — "rate limit exceeded" was read as
# a context error, and the runtime then spent the request halving
# max_tokens instead of compressing the context it actually had.
_CONTEXT_ERROR_PATTERNS = (
    "context length",
    "context_length",
    "context window",
    "context limit",
    "maximum context",
    "max context",
    "available context",
    "exceeds the maximum number of tokens",
    "maximum number of tokens",
    "too many tokens",
    "prompt is too long",
    "input is too long",
    "input length",
    "token limit",
    "tokens exceeds",
    "reduce the length",
    "request too large",
    "payload too large",
    "string too long",
    "payload size exceeds",
    "exceeds the limit",
    "prompt size exceeds",
    "max_model_len",
    "model_length",
    "max_prompt_tokens",
    "context_overflow",
    "input token count",
    "prompt exceeds",
    "input exceeds",
    "request exceeds",
)

# HTTP statuses a provider — or a proxy in front of it — uses when the
# request itself is too big.  413 is the standard one; the others are seen
# in the wild as a gateway refusing an oversized body.  They are only a
# hint: the message decides when it says anything useful.
_CONTEXT_STATUS_CODES = {405, 413, 422, 431}

# A failure that is definitely about something else — credentials, quota,
# rate limiting — must never be answered by compressing the context.
_OTHER_CAUSE_PATTERNS = (
    "rate limit",
    "too many requests",
    "quota",
    "insufficient_quota",
    "unauthorized",
    "invalid api key",
    "authentication",
    "permission denied",
    "forbidden",
    "insufficient credits",
    "payment required",
)

# The window the provider states in its own error message.  This is the
# only trustworthy number — the endpoint decides, not a local registry:
#   "This model's maximum context length is 8192 tokens"      -> 8192
#   "This endpoint's maximum context length is 262144 tokens"  -> 262144
_CONTEXT_LIMIT_PATTERNS = (
    re.compile(r"['\"]limit['\"]\s*:\s*([\d][\d,_]*)", re.I),
    re.compile(r"max(?:imum)?\s+context\s+length\s+is\s*([\d][\d,_]*)(?:\s*tokens)?", re.I),
    re.compile(r"max(?:imum)?\s+context\s+length\s*[:=]\s*([\d][\d,_]*)", re.I),
    re.compile(r"context\s+window\s+is\s*([\d][\d,_]*)(?:\s*tokens)?", re.I),
    re.compile(r"max(?:imum)?\s+context\s+window\s*[:=]\s*([\d][\d,_]*)", re.I),
    re.compile(r"([\d][\d,_]*)\s*tokens?\s+(?:is|are)\s+(?:the\s+)?(?:maximum|max)\s+context", re.I),
    re.compile(r"tokens?\s*[>:]\s*([\d][\d,_]*)\s*(?:maximum|max)", re.I),
    re.compile(r"limit\s+of\s+([\d][\d,_]*)\s*tokens?", re.I),
    re.compile(r"context\s+length\s+of\s+([\d][\d,_]*)\s*tokens?", re.I),
    re.compile(r"max(?:imum)?\s+context[^\d]{0,24}([\d][\d,_]*)\s*tokens?", re.I),
    re.compile(r"max_model_len\s*[:=]\s*([\d][\d,_]*)", re.I),
)


def _error_text(exc: Exception) -> str:
    """Everything the provider said about the failure.

    The SDK's exception string usually carries the provider's message, but
    some providers put the detail only in the response body — both are read
    so a context error is recognised whatever shape it arrives in.
    """
    parts = [str(exc)]
    response = getattr(exc, "response", None)
    body = getattr(response, "text", None)
    if isinstance(body, str) and body:
        parts.append(body)
    return " ".join(parts)


def _is_context_error(exc: Exception) -> bool:
    """Identify request-size/context errors independently of HTTP status."""
    text = _error_text(exc).lower()
    if any(x in text for x in _CONTEXT_ERROR_PATTERNS):
        return True
    status = _error_status(exc)
    if status == 413:
        return True
    if status in _CONTEXT_STATUS_CODES:
        # The body says nothing useful — the status is the only hint left.
        # Compressing once is cheap, and the ordinary fallback still runs if
        # this was something else entirely.
        return not any(x in text for x in _OTHER_CAUSE_PATTERNS)
    return False


def _parse_context_limit(exc: Exception) -> int | None:
    """The context window the provider states in its own error message.

    Returns ``None`` when the provider does not say — the caller then
    compresses without a budget instead of guessing a window.
    """
    text = _error_text(exc)
    for pattern in _CONTEXT_LIMIT_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        try:
            value = int(match.group(1).replace(",", "").replace("_", ""))
        except ValueError:
            continue
        if 256 <= value <= 10_000_000:
            return value
    return None


# The smallest prompt and the smallest output cap that are still worth
# sending.  Below these a request cannot do anything useful, so the runtime
# stops tuning and moves on to another model.
_MIN_PROMPT_TOKENS = 512
_MIN_OUTPUT_TOKENS = 512


def _estimate_tool_tokens(tools) -> int:
    """
    Rough token cost of the tool catalogue the provider receives.

    The catalogue is part of the request: a provider that counts the prompt
    counts the schemas too ("9089 of tool input" in an OpenRouter error).
    It is not part of the message list, so the compressor cannot shrink it
    — but it has to be subtracted from the window, or the history is
    compressed into a budget that was never available in the first place.
    """
    if not tools:
        return 0
    try:
        payload = json.dumps(tools)
    except (TypeError, ValueError):
        return 0
    return len(payload) // 4


def _context_input_budget(limit_tokens: int, max_tok: int | None,
                           tool_tokens: int) -> int:
    """
    How many tokens the message history may use inside the provider's window.

    The window is shared between the prompt, the tool catalogue and the
    output the model is allowed to produce, so both are taken off the top
    before the history is measured.  The token estimate itself is rough
    (characters / 4), so a margin is kept on top of it.
    """
    reserve_output = max_tok if max_tok else 0
    usable = limit_tokens - reserve_output - tool_tokens
    usable = int(usable * 0.85)
    return max(usable, _MIN_PROMPT_TOKENS)


def _clamp_max_tokens(max_tok: int | None, limit_tokens: int,
                       tool_tokens: int = 0) -> int | None:
    """
    Keep the output cap inside the window the provider actually enforces.

    The window is shared by the tool catalogue, the prompt and the output, so
    the cap has to leave room for both.  A slot may ask for more output
    tokens than the model has room for in total — NVIDIA's endpoint answered
    "maximum context length is 8192 tokens" to a request that asked for 16384
    output tokens.  The request can only succeed when the output cap leaves
    room for the prompt.
    """
    if max_tok is None:
        return None
    room = limit_tokens - tool_tokens - _MIN_PROMPT_TOKENS
    cap = min(max_tok, max(_MIN_OUTPUT_TOKENS,
                            min(limit_tokens // 4, room)))
    return max(_MIN_OUTPUT_TOKENS, cap)


def _normalize_reasoning_key(d: dict) -> None:
    """Collapse duplicate reasoning keys to a single ``reasoning_content`` entry.

    Some providers (nvidia, OpenRouter) return reasoning under
    ``reasoning_content``; the OpenAI Python SDK stores it in ``model_extra``
    and ``model_dump()`` copies it into the dict.  Older code paths may also
    set a separate ``reasoning`` key.  Having both keys in the same message dict
    causes nvidia's API to reject the request with a 400 "duplicate field
    ``reasoning_content``".  This helper guarantees a single canonical key
    survives into the serialised JSON.
    """
    if "reasoning" in d and "reasoning_content" in d and d["reasoning"] != d.get("reasoning_content"):
        # Prefer reasoning_content (nvidia/OpenRouter convention)
        d.pop("reasoning", None)
    elif "reasoning" in d:
        d["reasoning_content"] = d.pop("reasoning")


def _msg_to_dict(msg) -> dict:
    """Serialize an SDK message while preserving native reasoning metadata."""
    if isinstance(msg, dict):
        d = dict(msg)
    elif hasattr(msg, "model_dump"):
        try:
            d = msg.model_dump(exclude_none=True)
        except Exception:
            d = {"role": getattr(msg, "role", "assistant")}
    else:
        d = {"role": getattr(msg, "role", "assistant")}

    if not isinstance(msg, dict):
        content = getattr(msg, "content", None)
        reasoning = getattr(msg, "reasoning", None) or getattr(
            msg, "reasoning_content", None
        )
        reasoning_details = getattr(msg, "reasoning_details", None)

        if content is not None:
            d["content"] = content
        if reasoning:
            # Normalise to a single canonical key.  The OpenAI SDK v2.53
            # stores ``reasoning_content`` in ``model_extra`` and
            # ``model_dump()`` already copies it into *d*.  If we also add a
            # separate ``reasoning`` key here, the dict ends up with both —
            # and when it is later serialised, nvidia's API rejects the
            # request with a 400 ("duplicate field `reasoning_content`").
            # Always use ``reasoning_content`` as the single key and drop any
            # stray ``reasoning`` copy to guarantee no duplicate ever reaches
            # the wire.
            d.pop("reasoning", None)
            if "reasoning_content" not in d:
                d["reasoning_content"] = reasoning
        if reasoning_details is not None:
            d["reasoning_details"] = reasoning_details

    # Normalise reasoning keys for dict inputs too — a message dict may
    # already carry both ``reasoning`` and ``reasoning_content`` (from a prior
    # unnormalised serialisation).  Collapse to the single canonical key so
    # the downstream JSON never contains a duplicate that nvidia rejects.
    _normalize_reasoning_key(d)

    # Tool-call serialisation only applies to SDK message objects.
    if not isinstance(msg, dict):
        tool_calls = getattr(msg, "tool_calls", None)
        if tool_calls:
            serialised = []
            for tc in tool_calls:
                tc_dict = {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.function.name,
                        "arguments": tc.function.arguments,
                    },
                }
                extra = getattr(tc, "extra_content", None)
                if extra is None and hasattr(tc, "model_extra"):
                    extra = (tc.model_extra or {}).get("extra_content")
                if extra is not None:
                    if isinstance(extra, dict):
                        tc_dict["extra_content"] = extra
                    elif hasattr(extra, "model_dump"):
                        tc_dict["extra_content"] = extra.model_dump(exclude_none=True)
                    elif hasattr(extra, "__dict__"):
                        tc_dict["extra_content"] = extra.__dict__
                serialised.append(tc_dict)
            d["tool_calls"] = serialised

    if "reasoning_details" not in d and hasattr(msg, "model_extra"):
        extra = getattr(msg, "model_extra", None) or {}
        if isinstance(extra, dict) and "reasoning_details" in extra:
            d["reasoning_details"] = extra["reasoning_details"]

    return d



_DUMMY_SIG = "context_engineering_is_the_way_to_go"

_GEMINI_PROVIDERS = {"google"}


def _find_vision_slot(model_slots: list[dict], start: int) -> int | None:
    """Index of a slot whose model can see images.

    Slots after ``start`` are preferred; if there is none, the ones before
    it are considered.  Returning ``None`` means no configured model can
    look at an image.
    """
    for index in range(start + 1, len(model_slots)):
        slot = model_slots[index]
        if model_supports_vision(slot.get("provider_id", ""),
                                 slot.get("name")):
            return index
    for index in range(0, start):
        slot = model_slots[index]
        if model_supports_vision(slot.get("provider_id", ""),
                                 slot.get("name")):
            return index
    return None


def _wants_vision_switch(attachments: list[dict], pid: str,
                         model_name: str | None,
                         already_switched: bool) -> bool:
    """Whether the turn has to move to a model that can see images.

    Only a picture the model *asked for* counts.  A picture nobody asked
    for must never change the model underneath the conversation: the model
    would silently stop being the one the user chose, and for a picture
    that was never requested in the first place.

    When Moondream is available the switch is not wanted either: the cloud
    vision model describes the picture and the text-only model the user chose
    keeps the turn.
    """
    if already_switched:
        return False
    wanted = [att for att in attachments if att.get("explicit", True)]
    if not wanted:
        return False
    if model_supports_vision(pid, model_name):
        return False
    return not _moondream_available()


def _append_image_message(messages: list[dict], attachments: list[dict]) -> None:
    """Hand the pictures a tool produced to the model.

    The images travel in a *user* message that follows the tool result.
    Putting the image part inside the tool message itself is rejected by
    Google ("Invalid content part type: image_url"), and a user message is
    accepted by every provider that can see images.

    The parts carry a path rather than the pixels; the payload is inlined
    once per request by :func:`_prepare_messages_for_wire`.
    """
    if not attachments:
        return
    # A picture the model did not ask for is not handed over: handing it
    # over would force a swap to a vision-capable model, and the
    # conversation would change models for a picture nobody wanted.
    wanted = [att for att in attachments if att.get("explicit", True)]
    if not wanted:
        return
    parts: list[dict] = [{
        "type": "text",
        "text": ("[Screenshot(s) captured by the tool above — this is what "
                 "the page looks like.]"),
    }]
    for att in wanted:
        parts.append({
            "type": "orion_image",
            "path": att.get("path", ""),
            "label": att.get("label", "image"),
        })
    messages.append({"role": "user", "content": parts})


# ── MOONDREAM (cloud eyes for a text-only model) ────────────────────────────
# When the model serving a turn cannot see images, the cloud vision model
# (Moondream, served by :mod:`core.vision` from the ``moondream`` keys in
# api.keys) describes the picture and the description travels as plain
# text — the language-only model the user chose keeps the turn instead of
# the conversation being moved to a vision-capable model.  Only when no key
# is configured (or the call fails) does the pipeline fall back to the
# text notes and the vision-model switch.


def _moondream_available() -> bool:
    """Whether the cloud vision model can serve a describe call."""
    return _vision.available()


def _vision_describe(part: dict) -> str | None:
    """Return one image's description, or ``None`` on failure.

    Handles the two shapes an image part takes internally: an
    ``orion_image`` marker carrying a local path, and an ``image_url`` /
    ``input_image`` part carrying a data URI.  Remote URLs are left to the
    vision-model switch — the cloud model receives base64 pixels and never
    fetches a URL itself.
    """
    image: str | bytes | None = None
    ptype = part.get("type")
    try:
        if ptype == "orion_image":
            path = part.get("path", "")
            if path and os.path.isfile(path):
                image = path
        else:
            url = part.get("image_url", {})
            url = url.get("url", "") if isinstance(url, dict) else str(url)
            if url.startswith("data:") and ";base64" in url:
                import base64
                image = base64.b64decode(url.partition(",")[2])
    except Exception:  # noqa: BLE001 — an unreadable part is just not described
        return None
    if image is None:
        return None

    try:
        text = _vision.describe_image(image)
    except Exception:  # noqa: BLE001 — a failed description falls back to a note
        return None

    if not isinstance(text, str):
        return None
    text = text.strip()
    if not text:
        return None
    label = str(part.get("label") or "image")
    reuse_note = ""
    if ptype == "orion_image" and isinstance(image, str):
        reuse_note = (
            f" To re-analyze with a custom question or bounding-box "
            f"locations, call analyze_image(image_path={json.dumps(image)})."
        )
    return (f"[Image: {label} — described by Moondream, the cloud vision "
            f"model.{reuse_note}]\n"
            f"{text}")


def _sanitize_multimodal_content(content: list, pid: str,
                                 model_name: str | None) -> list | str:
    """Prepare a multimodal content list for the target model.

    Image parts are kept when the model can see images.  When it cannot,
    Moondream — the cloud vision model — describes each picture and the
    description travels as text; only when Moondream is unavailable or the
    picture undescribable does the part become a short text note.  The
    pixels are *not* inlined here: that happens once per request in
    :func:`_prepare_messages_for_wire`.
    """
    vision = model_supports_vision(pid, model_name)
    kept: list = []
    texts: list[str] = []
    dropped: list[str] = []

    for part in content:
        if not isinstance(part, dict):
            texts.append(str(part))
            continue
        ptype = part.get("type")
        if ptype in ("image_url", "orion_image", "input_image"):
            if vision:
                kept.append(part)
                continue
            described = _vision_describe(part)
            if described:
                texts.append(described)
            else:
                dropped.append(str(part.get("label") or "image"))
            continue
        if ptype == "text":
            texts.append(str(part.get("text", "")))
            continue
        kept.append(part)

    if dropped:
        texts.append(
            f"[{len(dropped)} image(s) omitted: {', '.join(dropped)} — this "
            "model cannot view images]"
        )

    if not kept:
        return "\n".join(t for t in texts if t)

    if texts:
        joined = "\n".join(t for t in texts if t)
        if joined:
            kept = [{"type": "text", "text": joined}] + kept
    return kept


def _strip_images(messages: list[dict]) -> list[dict]:
    """Return a copy of the messages with every image part removed.

    Used as the fallback when a provider rejects a request because it
    cannot handle image input: the same model is retried with the picture
    replaced by a text note instead of the whole model being abandoned.
    """
    stripped: list[dict] = []
    changed = False
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list):
            stripped.append(msg)
            continue
        parts: list = []
        for part in content:
            if isinstance(part, dict) and part.get("type") in (
                    "orion_image", "image_url", "input_image"):
                changed = True
                parts.append({
                    "type": "text",
                    "text": f"[image omitted: {part.get('label', 'image')}]",
                })
            else:
                parts.append(part)
        new_msg = dict(msg)
        new_msg["content"] = parts
        stripped.append(new_msg)
    return stripped if changed else messages


def _prepare_messages_for_wire(messages: list[dict], pid: str,
                               model_name: str | None,
                               max_images: int = 3) -> list[dict]:
    """Turn the internal message list into the form the provider expects.

    Images are held internally as ``{"type": "orion_image", "path": …}``
    markers so the stored conversation keeps the *path* rather than a
    megabyte of base64 pixels.  Here the markers are inlined as the
    OpenAI-style ``image_url`` parts that providers accept.

    At most ``max_images`` pictures go out in a single request — the most
    recent ones win — so a long browsing session cannot blow the context
    budget.  A model that cannot see images gets a text note instead, so the
    request still succeeds.
    """
    if not messages:
        return messages

    vision = model_supports_vision(pid, model_name)

    # Locate the image markers, newest message first, so the cap keeps the
    # most recent pictures.
    markers: list[tuple[int, int]] = []
    for mi in range(len(messages) - 1, -1, -1):
        content = messages[mi].get("content")
        if not isinstance(content, list):
            continue
        for pi, part in enumerate(content):
            if isinstance(part, dict) and part.get("type") == "orion_image":
                markers.append((mi, pi))
    if not markers:
        return messages

    allowed = set(markers[:max_images]) if vision else set()

    result: list[dict] = list(messages)
    for mi, pi in markers:
        msg = result[mi]
        content = list(msg.get("content") or [])
        part = content[pi]
        if (mi, pi) in allowed:
            uri = image_to_data_uri(part.get("path", ""))
            if uri:
                content[pi] = {"type": "image_url", "image_url": {"url": uri}}
                new_msg = dict(msg)
                new_msg["content"] = content
                result[mi] = new_msg
                continue
            path = str(part.get("path") or "")
            label = str(part.get("label") or "image")
            try:
                size = os.path.getsize(path)
                problem = (
                    f"{size} bytes exceeds the 900000-byte inline limit"
                    if size > 900_000 else "the image bytes could not be read"
                )
            except OSError:
                problem = "the host image file is missing or inaccessible"
            described = _vision_describe(part)
            if described:
                note = (
                    f"[Image could not be inlined: {problem}. The cloud "
                    f"vision model was used instead.]\n"
                    f"{described}"
                )
            else:
                note = (
                    f"[image not sent: {label} — {problem}; the cloud "
                    "vision model is unavailable]"
                )
        else:
            note = (f"[image omitted: {part.get('label', 'image')} — this "
                    f"model cannot view images]")
        content[pi] = {"type": "text", "text": note}
        new_msg = dict(msg)
        new_msg["content"] = content
        result[mi] = new_msg
    return result


def _sanitize_messages_for_provider(
    messages: list[dict],
    pid: str,
    model_name: str | None = None,
    preserve_native_reasoning: bool = True,
    reasoning_carry_provider: str | None = None,
) -> list[dict]:
    """Sanitise a message list for the target provider.

    ``reasoning_carry_provider`` enables cross-model reasoning carry within the
    same provider (e.g. OpenRouter).  When set to ``"openrouter"``, any
    assistant message whose ``_reasoning_provider`` equals that value will
    have its ``reasoning`` / ``reasoning_details`` preserved even though the
    model name differs -- OpenRouter accepts ``reasoning_details`` in the
    assistant role so a fresh model can continue the prior model's chain-of-
    thought.
    """
    going_to_gemini = pid in _GEMINI_PROVIDERS
    result = []

    for m in messages:
        if not isinstance(m, dict):
            continue

        clean_m = {"role": m.get("role", "user")}

        content = m.get("content")
        if isinstance(content, list):
            # Multimodal content (text parts plus image parts).  The list
            # shape is preserved for models that can see images and flattened
            # to text for the ones that cannot, so the request still goes
            # through instead of being rejected.
            clean_m["content"] = _sanitize_multimodal_content(
                content, pid, model_name)
        elif isinstance(content, dict):
            clean_m["content"] = json.dumps(content, ensure_ascii=False)
        elif content is not None:
            clean_m["content"] = content
        else:
            clean_m["content"] = None

        if "tool_call_id" in m:
            clean_m["tool_call_id"] = m["tool_call_id"]
        if "name" in m:
            clean_m["name"] = m["name"]

        # Native reasoning is preserved when the provider+model match exactly,
        # OR when a reasoning-carry provider is specified and the message came
        # from that provider (enables cross-model carry within OpenRouter).
        same_provider_model = (
            preserve_native_reasoning
            and m.get("_reasoning_provider") == pid
            and m.get("_reasoning_model") == model_name
        )
        cross_model_carry = (
            reasoning_carry_provider is not None
            and m.get("_reasoning_provider") == reasoning_carry_provider
        )
        if same_provider_model or cross_model_carry:
            # Copy reasoning keys but normalise to a single field.  Historical
            # messages may contain *both* ``reasoning`` and ``reasoning_content``
            # (the latter comes from nvidia/OpenRouter, the former from some
            # OpenAI-style backends).  Sending both in the same message object
            # makes nvidia's API reject the request with a 400 "duplicate field
            # `reasoning_content`".  Prefer ``reasoning_content``; fall back
            # to ``reasoning`` only when content is absent.
            if "reasoning_content" in m:
                clean_m["reasoning_content"] = m["reasoning_content"]
            elif "reasoning" in m:
                clean_m["reasoning_content"] = m["reasoning"]
            if "reasoning_details" in m:
                clean_m["reasoning_details"] = m["reasoning_details"]
            # Preserve reasoning provenance so downstream code can identify
            # which provider/model produced the carried chain-of-thought.
            for prov_key in ("_reasoning_provider", "_reasoning_model"):
                if prov_key in m:
                    clean_m[prov_key] = m[prov_key]

        if "tool_calls" in m and m["tool_calls"]:
            new_tcs = []
            for i, tc in enumerate(m["tool_calls"]):
                tc = dict(tc)
                clean_tc = {
                    "id": tc.get("id", ""),
                    "type": tc.get("type", "function"),
                    "function": tc.get("function", {}),
                }
                has_sig = (
                    isinstance(tc.get("extra_content"), dict)
                    and tc["extra_content"].get("google", {}).get("thought_signature")
                )

                if going_to_gemini:
                    if has_sig:
                        clean_tc["extra_content"] = tc["extra_content"]
                    elif i == 0:
                        clean_tc["extra_content"] = {"google": {"thought_signature": _DUMMY_SIG}}

                new_tcs.append(clean_tc)

            clean_m["tool_calls"] = new_tcs

        result.append(clean_m)

    return result


def _make_client(provider_id: str, api_key: str | None) -> OpenAI:
    headers = {}
    if provider_id == "openrouter":
        headers = {
            "HTTP-Referer": "https://github.com/opsonusdh/Termux-AI",
            "X-Title": "Termux-AI",
        }
    client_kwargs: dict = {
        "api_key": api_key or "no-key",
        "base_url": PROVIDERS[provider_id]["base_url"],
    }
    if headers:
        client_kwargs["default_headers"] = headers
    return OpenAI(**client_kwargs)


def _split_assistant_turns(messages: list[dict], last_chunk: str) -> tuple[str, str]:
    """Split a turn's assistant text into ``(answer, working trace)``.

    An assistant message that carries tool calls holds *narration* — the
    "Let me look at X." the model writes while it works — and that text is
    not part of the answer the user reads.  Stitching it into the reply
    (as this function used to do) pasted the model's running commentary on
    top of the answer, glued to it without a line break, so the answer
    arrived with a paragraph of thinking trace in front of it.

    The narration is therefore separated here and printed in the trace
    channel, while the answer keeps every fragment that belongs to it.
    """
    answer_parts: list[str] = []
    trace_parts: list[str] = []
    for m in messages:
        if m.get("role") != "assistant":
            continue
        content = m.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        if m.get("tool_calls"):
            trace_parts.append(content.strip())
        else:
            answer_parts.append(content)
    if isinstance(last_chunk, str) and last_chunk.strip():
        answer_parts.append(last_chunk)
    # Answer fragments are glued exactly as streamed: stripping each fragment
    # would turn "partial" + " answer" into "partialanswer".  Only the outer
    # edges of the completed answer are trimmed.
    answer = "".join(answer_parts).strip()
    trace = "\n\n".join(trace_parts).strip()
    return answer, trace


def _trace_text(value: object) -> str:
    """Return tool output as text suitable for a local display record."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, indent=2, default=str)
    except (TypeError, ValueError):
        return str(value)


def _tool_event_summary(name: str, arguments: dict) -> str:
    """Summarize a call without copying raw arguments or credential values."""
    if name == "shell":
        timeout = _safe_int(arguments.get("timeout"), 30) if arguments.get("timeout") is not None else 30
        parts = [f"timeout={timeout}s"]
        if arguments.get("total_timeout") is not None:
            parts.append(f"total_timeout={_safe_int(arguments.get('total_timeout'), 0)}s")
        return ", ".join(parts)
    path = arguments.get("path") or arguments.get("file_path")
    summary = str(path or "").strip()
    if name == "read_file" and arguments.get("segment_start") is not None:
        start = arguments.get("segment_start")
        end = arguments.get("segment_end", start)
        unit = "bytes" if arguments.get("unit") == "bytes" else "lines"
        span = str(start) if end == start else f"{start}–{end}"
        summary = f"{summary}, {unit} {span}" if summary else f"{unit} {span}"
    elif name == "find_replace" and (
        arguments.get("segment_start") is not None
        or arguments.get("segment_end") is not None
    ):
        start = arguments.get("segment_start")
        end = arguments.get("segment_end")
        span = f"(at lines {start if start is not None else 1}-{end if end is not None else 'end'})"
        summary = f"{summary} {span}" if summary else span
    return summary


def _tool_event_details(name: str, arguments: dict) -> dict:
    """Return allowlisted, redacted display fields for shell/find_replace only."""
    if name == "shell":
        return {"command": confidential.redact_credentials(
            str(arguments.get("bash") or ""))}
    if name == "find_replace":
        return {
            "find": confidential.redact_credentials(str(arguments.get("find") or "")),
            "replace": confidential.redact_credentials(str(arguments.get("replace") or "")),
        }
    return {}


def _call_arguments(call: dict) -> tuple[str, dict]:
    """Tool name and parsed arguments for one assistant tool call."""
    function = call.get("function")
    if not isinstance(function, dict):
        return "tool", {}
    name = str(function.get("name") or "tool")
    raw_arguments = function.get("arguments") or {}
    if isinstance(raw_arguments, str):
        try:
            arguments = json.loads(raw_arguments)
        except (TypeError, ValueError, json.JSONDecodeError):
            arguments = {}
    else:
        arguments = raw_arguments
    if not isinstance(arguments, dict):
        arguments = {}
    return name, arguments


def _working_tool_events(messages: list[dict]) -> list[dict]:
    """Build ordered browser display events from this turn's real tool calls.

    Raw argument blobs are deliberately omitted: they can contain credentials.
    The shared session retains only a safe path/line summary and the tool output
    that the terminal already displays.  This metadata is additive and is never
    inserted into provider history.
    """
    results = {
        message.get("tool_call_id"): _trace_text(message.get("content"))
        for message in messages
        if message.get("role") == "tool" and message.get("tool_call_id") is not None
    }
    events: list[dict] = []
    for message in messages:
        if message.get("role") != "assistant":
            continue
        calls = message.get("tool_calls")
        if not isinstance(calls, list):
            continue
        for call in calls:
            if not isinstance(call, dict):
                continue
            name, arguments = _call_arguments(call)
            call_id = call.get("id")
            events.append({
                "name": name,
                "summary": _tool_event_summary(name, arguments),
                "output": results.get(call_id, ""),
                "complete": call_id in results,
                **_tool_event_details(name, arguments),
            })
    return events


def _turn_activity_events(messages: list[dict]) -> list[dict]:
    """Rebuild one turn's chronological activity for the browser blob.

    Thinking (native reasoning), working narration (assistant text that
    rides alongside tool calls) and the tool calls themselves are normally
    kept in separate buckets, which is why the browser could only ever
    show them as three grouped blobs.  Walking the turn's messages in order
    and pairing each tool result with its call restores the real sequence:
    thinking, narration, tool, thinking, narration, tool, ...

    Reasoning snapshots are stashed on each assistant message under the
    private ``_activity_reasoning`` key when it completes (see
    ``_ask_with_slots``); ``_sanitize_messages_for_provider`` allowlists
    keys for the wire, so that key never reaches a provider.  Tool items
    keep the safe name/summary from :func:`_working_tool_events` — never
    raw arguments, which can carry credentials.  The narration-only final
    answer is excluded (the caller may append it as a working item when it
    becomes the visible reply).
    """
    results = {
        message.get("tool_call_id"): _trace_text(message.get("content"))
        for message in messages
        if message.get("role") == "tool" and message.get("tool_call_id") is not None
    }
    events: list[dict] = []
    last = len(messages) - 1
    for index, message in enumerate(messages):
        role = message.get("role")
        if role == "tool":
            continue
        if role != "assistant":
            continue
        reasoning = _reasoning_flatten(
            message.get("reasoning") or message.get("reasoning_content"),
            message.get("reasoning_details"))
        if not reasoning:
            reasoning = str(message.get("_activity_reasoning") or "").strip()
        if reasoning:
            events.append({
                "kind": "thinking",
                "text": reasoning,
                "model": str(
                    message.get("_reasoning_model")
                    or message.get("_activity_model") or ""),
            })
        calls = message.get("tool_calls")
        has_calls = isinstance(calls, list) and bool(calls)
        content = message.get("content")
        narration = content.strip() if isinstance(content, str) else ""
        # The final assistant message becomes the answer, not narration —
        # unless it also carries tool calls, in which case its text is
        # narration by definition.
        is_final = index == last and not has_calls
        if narration and not is_final:
            events.append({"kind": "working", "text": narration})
        if has_calls:
            for call in calls:
                if not isinstance(call, dict):
                    continue
                name, arguments = _call_arguments(call)
                call_id = call.get("id")
                events.append({
                    "kind": "tool",
                    "name": name,
                    "summary": _tool_event_summary(name, arguments),
                    "output": results.get(call_id, ""),
                    "complete": call_id in results,
                **_tool_event_details(name, arguments),
                })
    return events


_TOOL_TAGS = {
    "shell":    "EXEC",
    "write_file":  "EDITING FILE",
    "read_file":   "READING FILE",
    "find_replace": "FIND REPLACE",
    "manage_todos": "TODO",
}

# Muted color mapping for each tool type (using dim variants for subtlety)
_TOOL_COLORS = {
    "shell":       {"tag": GREEN,     "body": DIM + GREEN,     "end": GREEN},      # Green for shell/exec
    "write_file":  {"tag": CYAN,      "body": DIM + CYAN,      "end": CYAN},       # Cyan for file writes
    "read_file":   {"tag": BLUE,      "body": DIM + BLUE,      "end": BLUE},       # Blue for file reads
    "find_replace": {"tag": MAG,      "body": DIM + MAG,      "end": MAG},        # Magenta for find/replace
    "manage_todos": {"tag": YELLOW,   "body": DIM + YELLOW,   "end": YELLOW},     # Yellow for todos
    # Default fallback
    "default":     {"tag": GRAY,      "body": DIM,            "end": GRAY},
}

# Individual lines longer than this in a *collapsed* command preview get cut
# off — "first three lines" is meant to stay a brief preview even if one of
# those lines is itself huge (e.g. a minified one-liner). Expanded mode is
# never capped: that mode's whole point is to show everything.
_COLLAPSED_LINE_CHAR_CAP = 200


def _format_tool_args(args: dict) -> list:
    """Render every tool argument as ``key: value`` lines.

    Used by the expanded display.  The old code picked a single field out of
    a fixed preference list ("path", "bash", "query", …), so any tool whose
    arguments were not on that list — ``delegate_subtask``,
    ``create_calendar_event``, ``share_drive_file`` — showed *nothing* at
    all even with the details expanded.  The expanded view now shows the
    whole argument set.
    """
    if not isinstance(args, dict) or not args:
        return []
    out: list[str] = []
    for key, value in args.items():
        if value is None or value == "":
            continue
        if isinstance(value, (dict, list)):
            rendered = json.dumps(value, ensure_ascii=False, indent=2, default=str)
        else:
            rendered = str(value)
        if "\n" in rendered:
            head, *rest = rendered.split("\n")
            out.append(f"{key}: {head}")
            out.extend("    " + line for line in rest)
        else:
            out.append(f"{key}: {rendered}")
    return out


def _tool_header_lines(name: str, args: dict, expanded: bool) -> dict:
    """Build the tag/preview line(s) printed before [OUTPUT]/[TOOL DONE] for
    one tool call. Presentation-layer only — never touches the tool's actual
    return value, only what gets echoed to the terminal.
    Returns a dict with 'lines' (list of strings) and 'tool_name' (for color mapping).
    """
    tag = _TOOL_TAGS.get(name, name.upper())

    if name == "shell":
        bash = str(args.get("bash", "") or "")
        lines = bash.splitlines() or [""]
        if expanded:
            meta = []
            if args.get("timeout") is not None:
                meta.append(f"timeout={args.get('timeout')}")
            if args.get("total_timeout") is not None:
                meta.append(f"total_timeout={args.get('total_timeout')}")
            head = f"[{tag}]" + (f" | {' | '.join(meta)}" if meta else "")
            return {"lines": [head, bash], "tool_name": name}
        preview_lines = lines[:3]
        preview_lines = [
            (l if len(l) <= _COLLAPSED_LINE_CHAR_CAP else l[: _COLLAPSED_LINE_CHAR_CAP - 3] + "...")
            for l in preview_lines
        ]
        body = "\n".join(preview_lines)
        if len(lines) > 3:
            body += "\n..."
        return {"lines": [f"[{tag}]", body], "tool_name": name}

    if name in ("write_file", "read_file"):
        if not expanded:
            return {"lines": [f"[{tag}]"], "tool_name": name}
        path = args.get("path", "")
        seg_start = args.get("segment_start")
        seg_end = args.get("segment_end")
        unit = args.get("unit", "lines") or "lines"
        span = f"{seg_start}-{seg_end}" if (seg_start is not None or seg_end is not None) else "all"
        if name == "write_file":
            mode = args.get("mode", "overwrite")
            lines = [f"[{tag}] {path} | mode: {mode} | {unit}: {span}"]
            # The content that is being written is part of the command — in
            # the expanded view it is shown, so a write can be reviewed
            # before it is trusted.
            content = args.get("content")
            if content:
                lines.append("content:")
                lines.extend(str(content).splitlines() or [""])
            return {"lines": lines, "tool_name": name}
        return {"lines": [f"[{tag}] {path} | {unit}: {span}"], "tool_name": name}

    if name == "find_replace":
        if not expanded:
            return {"lines": [f"[{tag}]"], "tool_name": name}
        path = args.get("path", "")
        find_text = args.get("find", "")
        replace_text = args.get("replace", "")
        segment_start = args.get("segment_start")
        segment_end = args.get("segment_end")
        lines = [f"[{tag}] {path}"]
        # The case-sensitivity flag decides *which* occurrences are replaced,
        # so leaving it out made a surprising replacement look inexplicable.
        case_sensitive = args.get("case_sensitive", True)
        if not isinstance(case_sensitive, bool):
            case_sensitive = str(case_sensitive).lower() not in (
                "false", "0", "no", "none", ""
            )
        lines[0] += f" | case-sensitive: {case_sensitive}"
        if segment_start is not None or segment_end is not None:
            lines[0] += (
                f" | lines {(segment_start if segment_start is not None else 1)}"
                f"..{(segment_end if segment_end is not None else 'end')}"
            )
        # The *full* find and replace text.  The old preview cut the pattern
        # off at 80 characters, which hid exactly the part that matters when
        # a replacement behaved unexpectedly.
        if find_text:
            lines.append("find:")
            lines.extend(str(find_text).splitlines() or [""])
        if replace_text:
            lines.append("replace:")
            lines.extend(str(replace_text).splitlines() or [""])
        return {"lines": lines, "tool_name": name}

    # Every other tool.  Collapsed: the tag alone.  Expanded: every
    # argument, so nothing about the call is hidden.
    if not expanded:
        return {"lines": [f"[{tag}]"], "tool_name": name}
    lines = [f"[{tag}]"]
    lines.extend(_format_tool_args(args))
    return {"lines": lines, "tool_name": name}


# ── syntax-highlighted code snippets ─────────────────────────────────────────

#: The header lines that introduce a block of code.  Everything that follows
#: one of them is code, not prose, and is handed to the highlighter.
_CODE_BLOCK_MARKERS = ("content:", "find:", "replace:")

#: ``read_file`` returns its lines with a ``12| `` prefix.  The prefix is
#: stripped before the code reaches the lexer — otherwise every line would
#: start at column 0 and the indentation structure of the file would be lost —
#: and it is put back afterwards.
_NUMBERED_LINE_RE = re.compile(r"^(\s*\d+\| ?)(.*)$")


def _highlight_numbered_code(text: str, lang: str) -> list[str]:
    """Highlight a numbered file listing, keeping the numbers out of the lexer."""
    if not text:
        return []
    prefixes: list[str] = []
    bodies: list[str] = []
    for line in text.split("\n"):
        m = _NUMBERED_LINE_RE.match(line)
        prefixes.append(m.group(1) if m else "")
        bodies.append(m.group(2) if m else line)
    highlighted = highlight_code("\n".join(bodies), lang).split("\n")
    if len(highlighted) != len(bodies):
        # The highlighter changed the line count — keep its output rather than
        # pairing a line number with the wrong line.
        return highlighted
    return [prefix + line for prefix, line in zip(prefixes, highlighted)]


def _tool_code_language(name: str, args: dict) -> str:
    """The lexer a tool's code is highlighted with.

    * ``shell`` — always **bash**;
    * ``write_file`` and ``find_replace`` — the lexer of the *target file's*
      extension, because that is the language the code belongs to;
    * every other tool — no code of its own.
    """
    if name == "shell":
        return "bash"
    if name in ("write_file", "find_replace"):
        return language_for_path(str(args.get("path", "") or ""))
    return ""


def _tool_code_blocks(name: str, args: dict, header: dict) -> tuple[list[str], list[tuple[str, list[str]]]]:
    """Split a tool header into its prose and the code blocks it carries.

    Returns ``(meta_lines, blocks)``.  A block is ``(label, lines)``: the
    label is the ``content:`` / ``find:`` / ``replace:`` line that introduces
    it (empty when the code follows the tag directly, as it does for a shell
    command), and the lines are the code itself.

    The header stays the single source of truth for *what* is shown — this
    only decides which of its lines are code, and therefore which ones the
    highlighter gets to colour.
    """
    lines = list(header.get("lines") or [])

    if name == "shell":
        # The command follows the tag directly — there is no marker line.
        return lines[:1], [("", lines[1:])]

    if name in ("write_file", "find_replace"):
        meta: list[str] = []
        blocks: list[tuple[str, list[str]]] = []
        current: list[str] | None = None
        label = ""
        for index, line in enumerate(lines):
            if index == 0:
                meta.append(line)
                continue
            if line.strip() in _CODE_BLOCK_MARKERS:
                label = line
                current = []
                blocks.append((label, current))
                continue
            if current is None:
                meta.append(line)
            else:
                current.append(line)
        return meta, blocks

    # Every other tool shows prose only.
    return lines, []


def _tool_snippet(name: str, args: dict, header: dict) -> tuple[list[str], str, str]:
    """The meta lines of a tool header, the language of its code and the code.

    Returns ``(meta_lines, language, code)`` — the *first* code block, if the
    tool has one.  The tool viewer itself works on blocks (a find/replace
    call carries two), but most tools carry exactly one.
    """
    meta, blocks = _tool_code_blocks(name, args, header)
    lang = _tool_code_language(name, args)
    _label, lines = blocks[0] if blocks else ("", [])
    return meta, lang, "\n".join(lines)


def _tool_display_parts(name: str, args: dict, header: dict, expanded: bool) -> list[tuple[str, str]]:
    """The lines shown for one tool call, as ``(text, kind)`` pairs.

    ``kind`` is ``"tag"`` for the tool tag, ``"body"`` for the meta lines and
    ``"raw"`` for code that carries its own colours.  A highlighted snippet is
    never wrapped in the dim tool colour — the dim attribute would dull the
    very colours the highlighter produced.

    The code is coloured but *not* framed: the gutter box (``╭── lang ──``)
    belongs to the markdown renderer, and inside the running transcript it
    would repeat itself on every single call.  See
    ``renderer.render_tool_code``.
    """
    meta, blocks = _tool_code_blocks(name, args, header)
    lang = _tool_code_language(name, args)

    parts: list[tuple[str, str]] = []
    for index, line in enumerate(meta):
        parts.append((line, "tag" if index == 0 else "body"))
    for label, code_lines in blocks:
        if label:
            parts.append((label, "body"))
        code = "\n".join(code_lines)
        if not code.strip():
            continue
        parts.extend((line, "raw") for line in render_tool_code(code, lang))
    return parts


def _print_tool_display(name: str, args: dict, header: dict, expanded: bool, colors: dict) -> None:
    """Print one tool call's header, with its code snippet syntax-highlighted."""
    for text, kind in _tool_display_parts(name, args, header, expanded):
        if kind == "tag":
            print(f"{colors['tag']}{text}{RESET}")
        elif kind == "body":
            print(f"{colors['body']}{text}{RESET}")
        else:
            print(text)


#: The lines a replacement touched, as the tool reports them:
#: ``Successfully replaced 2 occurrences in core/demo.py (at lines 12, 15).``
_CHANGED_LINES_RE = re.compile(r"\(at lines? ([^)]*)\)")


def _find_replace_changed_lines(args: dict, output: str) -> list[str]:
    """The lines a ``find_replace`` call changed, in the file's own colours.

    The tool reports the lines it touched; they are read back from the file
    and highlighted with the lexer of *that file*, so the result of an edit
    is code the user can actually read — not a sentence about code.

    Anything that goes wrong here (the file moved, the report carries no
    line numbers, the file cannot be read) simply means no preview: the
    status line printed above it is still the truth.
    """
    match = _CHANGED_LINES_RE.search(output or "")
    if not match:
        return []

    ranges: list[tuple[int, int]] = []
    for token in match.group(1).split(","):
        token = token.strip()
        if not token:
            continue
        start_text, _, end_text = token.partition("-")
        try:
            start = int(start_text)
            end = int(end_text) if end_text else start
        except ValueError:
            continue
        if start < 1 or end < start:
            continue
        ranges.append((start, end))
    if not ranges:
        return []

    path = str(args.get("path", "") or "")
    if not path:
        return []
    resolved = os.path.expanduser(path)
    if not os.path.isabs(resolved):
        resolved = os.path.join(paths.ROOT, resolved)
    try:
        with open(resolved, "r", encoding="utf-8", errors="replace") as handle:
            file_lines = handle.readlines()
    except OSError:
        return []

    numbered: list[str] = []
    for start, end in ranges:
        for number in range(start, min(end, len(file_lines)) + 1):
            text = file_lines[number - 1].rstrip("\r\n")
            numbered.append(f"{number}| {text}")
    if not numbered:
        return []

    lang = language_for_path(path)
    return _highlight_numbered_code("\n".join(numbered), lang)


def _print_tool_output(tool_name: str, args: dict, output: str, body_color: str) -> None:
    """Print what a tool returned.

    ``read_file`` hands back the *source* of a file, so it is highlighted with
    the lexer of that file's extension.  ``find_replace`` hands back a status
    line, and the lines it changed are shown in colour underneath it.
    Everything else stays plain text — a command's stdout is not necessarily
    code, and colouring it as bash would be a guess.

    The colour comes without the gutter frame: the frame belongs to the
    markdown renderer, not to the running transcript.
    """
    if tool_name == "read_file" and output and not output.startswith("[ERROR]"):
        lang = language_for_path(str(args.get("path", "") or ""))
        for line in _highlight_numbered_code(output, lang):
            print(line)
        return

    if tool_name == "find_replace" and output and not output.startswith("[ERROR]"):
        print(f"{body_color}{output}{RESET}")
        for line in _find_replace_changed_lines(args, output):
            print(line)
        return

    print(f"{body_color}{output}{RESET}")


def _print_tool_header(name: str, args: dict, expanded: bool) -> str:
    """Print the tag/preview line(s) of one tool call and return its colour key.

    Every path that handles a tool call goes through this, including the ones
    that *refuse* the call.  A refused call used to vanish from the screen
    completely: the user saw nothing at all and could not tell what the model
    had tried to do or why it had been turned down.
    """
    header = _tool_header_lines(name, args, expanded)
    colors = _TOOL_COLORS.get(header["tool_name"], _TOOL_COLORS["default"])
    _print_tool_display(name, args, header, expanded, colors)
    return header["tool_name"]


def _dispatch_tool(tool_call: dict, voice: bool = False, should_cancel=None) -> str:
    name     = tool_call["function"]["name"]
    raw_args = tool_call["function"].get("arguments", "{}")
    try:
        args = json.loads(raw_args or "{}")
    except Exception:
        args = {}

    # Check if the tool's plugin is enabled *and* connected
    if not plugin_manager.is_tool_allowed(name):
        plugin = plugin_manager.get_tool_plugin(name)
        state = {}
        try:
            state = plugin_manager.plugin_state(plugin) or {}
        except Exception:
            state = {}
        # A refused call is still a call: the model tried something and the
        # user has to be able to see what it tried and why it was refused.
        # Before this the call vanished from the screen completely.
        expanded = display_state.is_expanded()
        _print_tool_header(name, args, expanded)
        if state.get("enabled") and not state.get("authorized"):
            runtime_log.log_tool_result(
                name,
                f"plugin '{plugin}' enabled but not connected",
                error=True,
            )
            _provider = "GitHub" if plugin == "github" else "Google"
            print(f"{RED}[ERROR] Tool '{name}' is not available yet: the "
                  f"'{plugin}' plugin is enabled but the account is not "
                  f"connected. Run '/plugin setup {plugin}' and approve the "
                  f"{_provider} permission request in the browser.{RESET}")
            return (f"[ERROR] Tool '{name}' is not available yet: the "
                    f"'{plugin}' plugin is enabled but the account is not "
                    f"connected. Run '/plugin setup {plugin}' and approve the "
                    f"{_provider} permission request in the browser.")
        # The plugin manager is always in the tool context, so the model can
        # switch the plugin on itself — the runtime starts with it and the
        # tools are available in the next request of this very turn.
        runtime_log.log_tool_result(
            name, f"plugin '{plugin}' disabled", error=True
        )
        print(f"{RED}[ERROR] Tool '{name}' is not available: plugin '{plugin}' is "
              f"disabled. Enable it with manage_plugin(action='enable', "
              f"plugin='{plugin}') — its runtime starts with it and the "
              f"tools become available immediately — or ask the user to run "
              f"'/plugin enable {plugin}' and then retry.{RESET}")
        return (f"[ERROR] Tool '{name}' is not available: plugin '{plugin}' is "
                f"disabled. Enable it with manage_plugin(action='enable', "
                f"plugin='{plugin}') — its runtime starts with it and the "
                f"tools become available immediately — or ask the user to run "
                f"'/plugin enable {plugin}' and then retry.")

    # Lifecycle hooks (config/hooks.json).  A pre_tool_use hook that exits
    # 2 vetoes the call before any route runs; the veto is shown like any
    # other refusal so the model can read what happened and adapt.
    try:
        hook_deny = _hooks.pre_tool_use(name, args)
    except Exception:
        hook_deny = None
    if hook_deny:
        runtime_log.log_tool_result(name, hook_deny, error=True)
        _print_tool_header(name, args, display_state.is_expanded())
        print(f"{RED}[ERROR] Tool '{name}' blocked by pre_tool_use hook: "
              f"{hook_deny}{RESET}")
        return (f"[PERMISSION DENIED] Tool '{name}' blocked by "
                f"pre_tool_use hook: {hook_deny}")

    g = args.get
    # Lazy import for toggle_torch to avoid circular import
    try:
        import importlib.util
        import os
        wrapper_path = os.path.join(os.path.dirname(__file__), '..', 'tools', 'wrapper_termux_torch.py')
        spec = importlib.util.spec_from_file_location("wrapper_termux_torch", wrapper_path)
        wrapper_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(wrapper_module)
        toggle_torch = wrapper_module.toggle_torch
    except Exception:
        toggle_torch = None
    started = time.monotonic()
    routes = {
        "shell":        lambda: shell(
                                bash         = g("bash", ""),
                                timeout      = _safe_int(g("timeout", 30), 30),
                                total_timeout = _safe_int(g("total_timeout"), 0) if "total_timeout" in args else None,
                                **({"should_cancel": should_cancel} if should_cancel is not None else {}),
                           ),
        "memory":          lambda: memory(
                                name = g("name", ""),
                                text = g("text", ""),
                                mode = g("mode", "append"),
                           ),
        "skill":            lambda: skill(
                                name = g("name", ""),
                           ),
        "read_file":       lambda: read_file(
                                path          = g("path", ""),
                                segment_start = g("segment_start"),
                                segment_end   = g("segment_end"),
                                unit          = g("unit", "lines"),
                           ),
        "write_file":      lambda: write_file(
                                path          = g("path", ""),
                                content       = g("content", ""),
                                mode          = g("mode", "overwrite"),
                                segment_start = g("segment_start"),
                                segment_end   = g("segment_end"),
                                unit          = g("unit", "lines"),
                           ),
        "find_replace":    lambda: find_replace(
                                path          = g("path", ""),
                                find          = g("find", ""),
                                replace       = g("replace", ""),
                                case_sensitive = _safe_bool(g("case_sensitive", True)),
                                segment_start = g("segment_start"),
                                segment_end   = g("segment_end"),
                           ),
        "index_files":     lambda: index_files(
                                path             = g("path", ""),
                                extension_filter = g("extension_filter", ""),
                           ),
        "browse_web":      lambda: browse_web(
                                url      = g("url", ""),
                                selector = g("selector", None),
                                max_chars = int(g("max_chars", 12000)),
                                actions  = g("actions", None),
                                screenshot = _safe_bool(g("screenshot", False)),
                                extract_html = _safe_bool(g("extract_html", False)),
                                search   = g("search", ""),
                           ),
        "browser":         lambda: browser(
                                action     = g("action", "open"),
                                url        = g("url", ""),
                                browser_id = g("browser_id", ""),
                                selector   = g("selector", None),
                                actions    = g("actions", None),
                                max_chars  = int(g("max_chars", 12000)),
                                screenshot = _safe_bool(g("screenshot", False)),
                                extract_html = _safe_bool(g("extract_html", False)),
                                search     = g("search", ""),
                           ),
        "sleep_mode":      lambda: sleep_mode(),
        "make_decision":   lambda: make_decision(
                                question    = g("question", ""),
                                options     = g("options", None),
                                scale       = g("scale", None),
                                context     = g("context", ""),
                                criteria    = g("criteria", ""),
                            ),
        "intermediate_print": lambda: intermediate_print(
                                text  = g("text", ""),
                                voice = voice,
                            ),
        "send_whatsapp_message": lambda: send_whatsapp_message(
                                to_phone     = g("to_phone", ""),
                                message_text = g("message_text", ""),
                            ),
        "get_whatsapp_status": lambda: get_whatsapp_status(),
        "get_whatsapp_chats": lambda: get_whatsapp_chats(
                                filter_type  = g("filter_type", "all")
                            ),
        "get_pending_whatsapp_messages": lambda: get_pending_whatsapp_messages(
                                clear        = _safe_bool(g("clear", True)),
                            ),
        "fetch_whatsapp_chat_history": lambda: fetch_whatsapp_chat_history(
                                to_phone     = g("to_phone", ""),
                                limit        = int(g("limit", 5)),
                            ),
        "set_whatsapp_busy_mode": lambda: set_whatsapp_busy_mode(
                                enabled      = _safe_bool(g("enabled", False)),
                                instruction  = g("instruction", ""),
                                exclude_all_groups_except = g("exclude_all_groups_except", None)
                            ),
        "get_whatsapp_report": lambda: get_whatsapp_report(
                                clear        = _safe_bool(g("clear", False)),
                            ),
        "set_whatsapp_user_profile": lambda: set_whatsapp_user_profile(
                                profile      = g("profile", ""),
                            ),
        "initialize_project": lambda: json.dumps(state_manager.initialize_project(
                                 name = g("name", ""),
                                 goal = g("goal", ""),
                                 project_path = g("project_path"),
                             )),
        "add_subtask":     lambda: state_manager.add_subtask(
                                 description = g("description", ""),
                             ),
        "update_subtask":  lambda: state_manager.update_subtask(
                                 task_id      = int(g("task_id", 0)),
                                 status       = g("status"),
                                 notes        = g("notes"),
                                 verification = g("verification"),
                             ),
        "retrieve_chunk":  lambda: _cm.retrieve_chunk(
                                 chunk_id = g("chunk_id", 0),
                             ),
        "list_chunks":     lambda: _cm.list_chunks(
                                 page      = int(g("page", 1) or 1),
                                 page_size = int(g("page_size", 20) or 20),
                             ),
        "retrieve_archive": lambda: _cc.retrieve_archive(
                                   archive_id = g("archive_id", ""),
                                   offset     = int(g("offset", 0) or 0),
                                   limit      = int(g("limit", 20000) or 20000),
                               ),
        "list_archives":   lambda: _cc.list_archives(),
        "run_diagnosis":   lambda: run_diagnosis(),
        "silence_whatsapp_contact": lambda: silence_whatsapp_contact(
                                jid   = g("jid",   ""),
                                hours = float(g("hours", 24)),
                            ),
        "react_to_whatsapp_message": lambda: react_to_whatsapp_message(
                                message_id = g("message_id", ""),
                                emoji      = g("emoji", ""),
                            ),
        "get_whatsapp_contact_info": lambda: get_whatsapp_contact_info(
                                jid = g("jid", ""),
                            ),
        "get_whatsapp_group_participants": lambda: get_whatsapp_group_participants(
                                jid = g("jid", ""),
                            ),
        "download_whatsapp_media": lambda: download_whatsapp_media(
                                message_id = g("message_id", ""),
                            ),
        "schedule_whatsapp_message": lambda: schedule_whatsapp_message(
                                to      = g("to", ""),
                                message = g("message", ""),
                                send_at = g("send_at", ""),
                            ),
        "search_whatsapp_chat": lambda: search_whatsapp_chat(
                                jid   = g("jid", ""),
                                query = g("query", ""),
                                limit = int(g("limit", 20)),
                            ),
        "archive_whatsapp_chat": lambda: archive_whatsapp_chat(
                                jid     = g("jid", ""),
                                archive = _safe_bool(g("archive", True)),
                            ),
        "set_whatsapp_seen": lambda: set_whatsapp_seen(
                                jid = g("jid", ""),
                            ),
        "send_gmail_message": lambda: send_gmail_message(
                                to      = g("to", ""),
                                subject = g("subject", ""),
                                body    = g("body", ""),
                                cc      = g("cc", ""),
                                bcc     = g("bcc", ""),
                            ),
        "get_gmail_messages": lambda: get_gmail_messages(
                                query       = g("query", ""),
                                max_results = int(g("max_results", 10)),
                                label_ids   = g("label_ids", ""),
                            ),
        "search_gmail":       lambda: search_gmail(
                                query       = g("query", ""),
                                max_results = int(g("max_results", 20)),
                            ),
        "get_gmail_labels":   lambda: get_gmail_labels(),
        "create_gmail_label": lambda: create_gmail_label(
                                name = g("name", ""),
                            ),
        "delete_gmail_message": lambda: delete_gmail_message(
                                message_id = g("message_id", ""),
                                permanent  = _safe_bool(g("permanent", False)),
                            ),
        "read_gmail_message": lambda: read_gmail_message(
                                message_id = g("message_id", ""),
                                format     = g("format", "full"),
                            ),
        "get_gmail_profile":  lambda: get_gmail_profile(),
        "list_calendars":     lambda: list_calendars(),
        "get_calendar_events": lambda: get_calendar_events(
                                calendar_id = g("calendar_id", "primary"),
                                time_min    = g("time_min", ""),
                                time_max    = g("time_max", ""),
                                max_results = int(g("max_results", 25)),
                                query       = g("query", ""),
                            ),
        "create_calendar_event": lambda: create_calendar_event(
                                calendar_id = g("calendar_id", "primary"),
                                summary     = g("summary", ""),
                                start       = g("start", ""),
                                end         = g("end", ""),
                                description = g("description", ""),
                                location    = g("location", ""),
                                attendees   = g("attendees", None),
                            ),
        "update_calendar_event": lambda: update_calendar_event(
                                event_id    = g("event_id", ""),
                                calendar_id = g("calendar_id", "primary"),
                                summary     = g("summary", ""),
                                start       = g("start", ""),
                                end         = g("end", ""),
                                description = g("description", ""),
                                location    = g("location", ""),
                                attendees   = g("attendees", None),
                            ),
        "delete_calendar_event": lambda: delete_calendar_event(
                                event_id    = g("event_id", ""),
                                calendar_id = g("calendar_id", "primary"),
                            ),
        "list_drive_files":   lambda: list_drive_files(
                                query     = g("query", ""),
                                page_size = int(g("page_size", 25)),
                                order_by  = g("order_by", "modifiedTime desc"),
                            ),
        "upload_drive_file":  lambda: upload_drive_file(
                                file_path        = g("file_path", ""),
                                name             = g("name", ""),
                                parent_folder_id = g("parent_folder_id", ""),
                            ),
        "download_drive_file": lambda: download_drive_file(
                                file_id     = g("file_id", ""),
                                output_path = g("output_path", ""),
                            ),
        "delete_drive_file":  lambda: delete_drive_file(
                                file_id = g("file_id", ""),
                            ),
        "create_drive_folder": lambda: create_drive_folder(
                                name             = g("name", ""),
                                parent_folder_id = g("parent_folder_id", ""),
                            ),
        "share_drive_file":   lambda: share_drive_file(
                                file_id         = g("file_id", ""),
                                email           = g("email", ""),
                                role            = g("role", "reader"),
                                permission_type = g("permission_type", "user"),
                            ),
        "github_status":      lambda: github_status(),
        "github_list_repos":  lambda: github_list_repos(
                                page     = int(g("page", 1)),
                                per_page = int(g("per_page", 30)),
                                sort     = g("sort", "updated"),
                            ),
        "github_clone":       lambda: github_clone(
                                source = g("source", ""),
                                dest   = g("dest", ""),
                            ),
        "github_pull":        lambda: github_pull(
                                repo_dir = g("repo_dir", ""),
                            ),
        "github_push":        lambda: github_push(
                                repo_dir = g("repo_dir", ""),
                                message  = g("message", ""),
                                branch   = g("branch", ""),
                                add_all  = _safe_bool(g("add_all", True)),
                                push     = _safe_bool(g("push", True)),
                                author_name = g("author_name", ""),
                                author_email = g("author_email", ""),
                            ),
        "github_api":         lambda: github_api(
                                method = g("method", "GET"),
                                path   = g("path", ""),
                                params = g("params", None),
                                body   = g("body", None),
                            ),
        "github_store_pat":   lambda: github_store_pat(
                                token = g("token", ""),
                            ),
        "github_issue_create": lambda: github_issue_create(
                                owner_repo = g("owner_repo", ""),
                                title      = g("title", ""),
                                body       = g("body", ""),
                                labels     = g("labels", None),
                            ),
        "github_issue_list":  lambda: github_issue_list(
                                owner_repo  = g("owner_repo", ""),
                                state       = g("state", "open"),
                                limit       = int(g("limit", 10)),
                                labels      = g("labels", None),
                                include_prs = _safe_bool(g("include_prs", False)),
                            ),
        "github_comment":     lambda: github_comment(
                                owner_repo = g("owner_repo", ""),
                                number     = int(g("number", 0)),
                                body       = g("body", ""),
                            ),
        "github_pr_create":   lambda: github_pr_create(
                                owner_repo = g("owner_repo", ""),
                                title      = g("title", ""),
                                head       = g("head", ""),
                                base       = g("base", ""),
                                body       = g("body", ""),
                                draft      = _safe_bool(g("draft", False)),
                            ),
        "github_notifications": lambda: github_notifications(
                                limit         = int(g("limit", 10)),
                                mark_read     = _safe_bool(g("mark_read", False)),
                                all_          = _safe_bool(g("all", False)),
                                participating = _safe_bool(g("participating", False)),
                            ),
        "github_discussion_create": lambda: github_discussion_create(
                                owner_repo = g("owner_repo", ""),
                                title      = g("title", ""),
                                body       = g("body", ""),
                                category   = g("category", ""),
                            ),
        "github_graphql":     lambda: github_graphql(
                                query     = g("query", ""),
                                variables = g("variables", None),
                            ),
        "manage_plugin":     lambda: manage_plugin(
                                action = g("action", "list"),
                                plugin = g("plugin", ""),
                                code   = g("code", ""),
                            ),
        "delegate_subtask":  lambda: delegate_subtask(
                                task                = g("task", ""),
                                context             = g("context", ""),
                                intelligence         = g("intelligence", "medium"),
                                available_tools     = g("available_tools", None),
                                tool_call_iterations  = int(g("tool_call_iterations", 5)),
                                system_prompt        = g("system_prompt", None),
                                profile             = g("profile", None),
                             ),
        "generate_image":    lambda: generate_image(
                                 prompt    = g("prompt", ""),
                                 quality   = g("quality", "flash"),
                                 filename  = g("filename", None),
                                 provider  = g("provider", "auto"),
                                 model     = g("model", None),
                                 width     = g("width", None),
                                 height    = g("height", None),
                                 seed      = g("seed", None),
                                 steps     = g("steps", None),
                                 cfg_scale = g("cfg_scale", None),
                                 negative_prompt = g("negative_prompt", None),
                              ),
        "analyze_image":     lambda: analyze_image(
                                 image_path = g("image_path", ""),
                                 options    = g("options", None),
                              ),
        "get_contacts":      lambda: get_contacts(),
        "get_contact_by_id": lambda: get_contact_by_id(
                                contact_id = g("contact_id", ""),
                             ),
        "list_sensors":      lambda: list_sensors(),
        "get_sensor_data":   lambda: get_sensor_data(
                                sensor_type = g("sensor_type", "accelerometer"),
                                samples     = int(g("samples", 1)),
                                delay       = int(g("delay", 100)),
                             ),
        "set_wallpaper":     lambda: set_wallpaper(
                                image_path = g("image_path", ""),
                                lockscreen = _safe_bool(g("lockscreen", False)),
                             ),
        "take_photo":        lambda: take_photo(
                                output_path = g("output_path", None),
                                camera_id   = int(g("camera_id", 0)),
                             ),
        "record_video":      lambda: record_video(
                                output_path = g("output_path", None),
                                camera_id   = int(g("camera_id", 0)),
                                limit       = int(g("limit", 0)),
                             ),
        "record_audio":      lambda: record_audio(
                                output_path = g("output_path", None),
                                format      = g("format", "aac"),
                                bitrate     = int(g("bitrate", 128000)),
                                duration    = int(g("duration", 10)),
                             ),
        "pick_file":         lambda: pick_file(
                                multiple   = _safe_bool(g("multiple", False)),
                                mime_type  = g("mime_type", "*/*"),
                             ),
        "share_file":        lambda: share_file(
                                file_path  = g("file_path", ""),
                                mime_type  = g("mime_type", None),
                                subject    = g("subject", None),
                                text       = g("text", None),
                             ),
        "share_text":        lambda: share_text(
                                text    = g("text", ""),
                                subject = g("subject", None),
                             ),
        "manage_todos":      lambda: manage_todos(
                                action      = g("action", ""),
                                title       = g("title", None),
                                tasks       = g("tasks", None),
                                task_id     = g("task_id"),
                                text        = g("text", None),
                                list_id     = g("list_id"),
                                auto_delete = g("auto_delete"),
                             ),
        "ask_user":          lambda: ask_user(
                                question     = g("question", ""),
                                options      = g("options", None),
                                default      = g("default"),
                                allow_custom = _safe_bool(g("allow_custom", True)),
                             ),
"confirm":           lambda: confirm(
                                question = g("question", ""),
                                default  = _safe_bool(g("default", True)),
                              ),
"toggle_torch":      lambda: toggle_torch(on=_safe_bool(g("on", True))) if toggle_torch else "toggle_torch not available",
        "manage_mcp":        lambda: manage_mcp(
                                action      = g("action", "list"),
                                server      = g("server", ""),
                                transport   = g("transport", "stdio"),
                                command     = g("command", ""),
                                args        = g("args", None),
                                url         = g("url", ""),
                                description = g("description", ""),
                             ),
    }

    fn = routes.get(name)
    if fn is None and name.startswith("mcp__"):
        # An MCP tool: not in the static route table because the catalogue
        # is dynamic.  The manager resolves the qualified name to a server
        # and a tool; the same display/logging path below wraps the call.
        try:
            fn = mcp_client.mcp_manager.make_route(name, args)
        except Exception:
            fn = None
    if fn:
        expanded = display_state.is_expanded()
        header = _tool_header_lines(name, args, expanded)
        tool_name = header["tool_name"]
        colors = _TOOL_COLORS.get(tool_name, _TOOL_COLORS["default"])
        body_color = colors["body"]
        end_color = colors["end"]

        # The call is logged *before* the tool runs.  If the process is killed
        # while the tool is still working, the log already says what was
        # asked and with which arguments — which is the whole point of a
        # real-time log.
        runtime_log.log_tool_call(name, args)
        _print_tool_display(name, args, header, expanded, colors)
        sys.stdout.flush()

        try:
            res = fn()
        except Exception as exc:
            elapsed = time.monotonic() - started
            # The exception text is redacted too: a script that fails *after*
            # reading a credential can put its value in the message
            # (``raise ValueError(open("config/api.keys").read())``), and the
            # exception path used to log and return it untouched.
            message = confidential.redact_credentials(str(exc))
            runtime_log.log_tool_result(name, message, elapsed, error=True)
            if expanded:
                print(f"{body_color}[OUTPUT]{RESET}")
                print(f"{body_color}{message}{RESET}")
            print(f"{end_color}[TOOL ERROR] ({elapsed:.2f}s){RESET}")
            return f"[TOOL ERROR] {name} raised an exception: {message}"

        elapsed = time.monotonic() - started
        if res is None:
            normalized = "Success"
        elif isinstance(res, str):
            normalized = res
        elif isinstance(res, (dict, list)):
            normalized = json.dumps(res, ensure_ascii=False)
        else:
            normalized = str(res)

        # Redact any credential material before it reaches the log, the
        # screen or the model — every tool result passes through here.
        normalized = confidential.redact_credentials(normalized)

        # Post_tool_use hooks observe the finished result; they can never
        # veto it, and a broken hook never breaks the result either.
        try:
            _hooks.post_tool_use(name, args, normalized)
        except Exception:
            pass

        # The result is logged the moment the tool returns — not when the
        # turn ends.
        runtime_log.log_tool_result(name, normalized, elapsed)

        if expanded:
            print(f"{body_color}[OUTPUT]{RESET}")
            _print_tool_output(tool_name, args, normalized, body_color)
        print(f"{end_color}[TOOL DONE] ({elapsed:.2f}s){RESET}")

        return normalized
    runtime_log.log_tool_result(name, "unknown tool", error=True)
    # Show what was asked for, even though the runtime cannot run it.
    _print_tool_header(name, args, display_state.is_expanded())
    print(f"{RED}[ERROR] Unknown tool: {name}{RESET}")
    return f"[ERROR] Unknown tool: {name}"


# These are the tools that currently call queue_image_attachment().  Their
# dispatch and drain must be atomic with respect to every other drain: the
# queue itself has list-operation locking, but that alone cannot establish
# which concurrent inference turn owns an image.  Ordinary tools still run in
# parallel; only their brief drain waits behind an image-producing call.
_IMAGE_ATTACHMENT_TOOLS = frozenset({"browse_web", "browser", "generate_image"})
_image_attachment_turn_lock = threading.Lock()


def _dispatch_tool_and_attachments(tool_call: dict, tool_name: str,
                                   voice: bool, should_cancel):
    """Dispatch one tool and drain only images belonging to that invocation."""
    if tool_name in _IMAGE_ATTACHMENT_TOOLS:
        with _image_attachment_turn_lock:
            result = _dispatch_tool(
                tool_call, voice=voice, should_cancel=should_cancel)
            return result, _tool_runtime.pop_image_attachments()
    result = _dispatch_tool(tool_call, voice=voice, should_cancel=should_cancel)
    with _image_attachment_turn_lock:
        attachments = _tool_runtime.pop_image_attachments()
    return result, attachments


_EXHAUSTED_COOLDOWN = 30


def _safe_bool(value) -> bool:
    """Normalize booleans coming from model-generated JSON arguments."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().casefold()
        if normalized in {"false", "0", "no", "off", "none", "null", ""}:
            return False
        if normalized in {"true", "1", "yes", "on"}:
            return True
    return bool(value)


def _safe_int(value, default: int = 0) -> int:
    """Coerce a model-supplied value into an int, falling back to *default*."""
    if isinstance(value, bool):
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError):
        pass
    if isinstance(value, str):
        try:
            return int(float(value.strip()))
        except (TypeError, ValueError):
            pass
    return default


DEBUG = False

# This channel is read immediately after ask_ai()/ask_agent() on the same
# worker thread.  Thread-local storage preserves that public contract while
# preventing parallel web turns from overwriting each other's metadata.
_response_metadata_local = threading.local()


def _set_response_metadata(metadata: dict) -> dict:
    """Replace and return the current inference thread's response metadata."""
    _response_metadata_local.value = metadata
    return metadata


def _mutable_response_metadata() -> dict:
    """Return the current thread's mutable metadata, initially an empty dict."""
    return getattr(_response_metadata_local, "value", {})


def _dbg(*args) -> None:
    if DEBUG:
        print("[DEBUG]", *args)


def get_last_response_metadata() -> dict:
    """Return this thread's latest response metadata without shared activity."""
    metadata = dict(_mutable_response_metadata())
    if "activity_items" in metadata:
        metadata["activity_items"] = copy.deepcopy(metadata["activity_items"])
    return metadata


def _reasoning_flatten(reasoning: object = None,
                       reasoning_details: object = None) -> str:
    """Plain reasoning text from a plain field and/or typed detail blocks."""
    text = str(reasoning).strip() if reasoning else ""
    if text:
        return text
    if isinstance(reasoning_details, list):
        parts = []
        for item in reasoning_details:
            if isinstance(item, dict) and item.get("text"):
                parts.append(str(item["text"]))
            elif item:
                parts.append(str(item))
        return "\n".join(parts).strip()
    return str(reasoning_details).strip() if reasoning_details else ""


def _field(obj, name: str):
    """One field from a dict or SDK object, including ``model_extra`` extras."""
    if isinstance(obj, dict):
        return obj.get(name)
    value = getattr(obj, name, None)
    if value is None and hasattr(obj, "model_extra"):
        extra = obj.model_extra or {}
        if isinstance(extra, dict):
            value = extra.get(name)
    return value


class TurnCancelled(Exception):
    """Cooperative stop requested by the terminal or a browser turn."""


def _cancel_predicate(should_cancel):
    """Normalize an Event-like object or callable into a cancel predicate."""
    if should_cancel is None:
        return lambda: False
    if callable(should_cancel):
        return should_cancel
    is_set = getattr(should_cancel, "is_set", None)
    if callable(is_set):
        return is_set
    raise TypeError("should_cancel must be callable or expose is_set()")


def _raise_if_cancelled(should_cancel) -> None:
    if should_cancel is not None and should_cancel():
        raise TurnCancelled("Turn stopped by user")


def _cancelable_stream(stream, should_cancel):
    """Yield chunks until cancellation, closing the provider stream on stop."""
    try:
        for chunk in stream:
            _raise_if_cancelled(should_cancel)
            yield chunk
    finally:
        if should_cancel():
            close = getattr(stream, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass


def _consume_completion_stream(stream, on_delta=None, should_cancel=None):
    """Accumulate one streamed completion into ``(msg_dict, finish_reason)``.

    Content, reasoning and tool-call fragments are emitted live through
    ``on_delta(kind, text)`` — kind is ``"content"``, ``"reasoning"`` or
    ``"tool_call"`` (the tool name, once known) — and reassembled here so the
    caller keeps working with the same message dict the buffered path builds.
    Through ``_announce_reasoning_route`` the callback also receives a
    ``"reasoning_route"`` (``provider/model``) and ``"reasoning_model"`` (bare
    model) event before each reasoning segment, so live streamers can render
    the same labelled headers the buffered path prints.
    """
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    detail_acc: dict[int, dict] = {}
    tool_acc: dict[int, dict] = {}
    finish_reason = None

    def emit(kind, text):
        if on_delta is not None and text:
            on_delta(kind, text)

    chunks = iter(_cancelable_stream(stream, _cancel_predicate(should_cancel)))
    while True:
        try:
            chunk = next(chunks)
        except StopIteration:
            break
        except TurnCancelled:
            raise
        except Exception:
            # Before any live output, _create_completion can still use its
            # ordinary buffered fallback.  Afterwards, return the partial
            # message so the slot loop resumes it instead of starting over.
            if not (content_parts or reasoning_parts or detail_acc):
                raise
            finish_reason = _STREAM_INTERRUPTED
            break
        choices = _field(chunk, "choices") or []
        if not choices:
            continue
        choice = choices[0]
        finish_reason = _field(choice, "finish_reason") or finish_reason
        delta = _field(choice, "delta")
        if delta is None:
            delta = _field(choice, "message")
        if delta is None:
            continue

        content = _field(delta, "content")
        if isinstance(content, str) and content:
            content_parts.append(content)
            emit("content", content)

        reasoning = _field(delta, "reasoning") or _field(delta, "reasoning_content")
        if isinstance(reasoning, str) and reasoning:
            reasoning_parts.append(reasoning)
            emit("reasoning", reasoning)

        details = _field(delta, "reasoning_details")
        if isinstance(details, list):
            for pos, item in enumerate(details):
                frag = dict(item) if isinstance(item, dict) else (
                    item.model_dump(exclude_none=True)
                    if hasattr(item, "model_dump") else {})
                text = frag.get("text") or frag.get("summary") or frag.get("content")
                if not text:
                    continue
                idx = frag.get("index", pos)
                entry = detail_acc.setdefault(idx, {})
                entry.update({k: v for k, v in frag.items() if k != "text"})
                entry["text"] = str(entry.get("text", "")) + str(text)
                if not reasoning:
                    emit("reasoning", str(text))

        for pos, tc in enumerate(_field(delta, "tool_calls") or []):
            idx = _field(tc, "index")
            idx = pos if idx is None else idx
            acc = tool_acc.setdefault(idx, {
                "id": "", "type": "function",
                "function": {"name": "", "arguments": ""},
            })
            if _field(tc, "id"):
                acc["id"] = _field(tc, "id")
            fn = _field(tc, "function")
            if fn is not None:
                if _field(fn, "name"):
                    acc["function"]["name"] += _field(fn, "name")
                if _field(fn, "arguments"):
                    acc["function"]["arguments"] += _field(fn, "arguments")
            extra = _field(tc, "extra_content")
            if extra is not None:
                acc["extra_content"] = (
                    extra.model_dump(exclude_none=True)
                    if hasattr(extra, "model_dump") else extra)
            # The name arrives fragmented too ("read_" + "file"): tool-call
            # announcement happens once, at dispatch in _ask_with_slots,
            # where the complete name/summary/detail are known.  Announcing
            # here as well produced a duplicate (bare name + JSON detail)
            # that broke the streaming contract for other consumers.

    msg_dict: dict = {"role": "assistant", "content": "".join(content_parts)}
    if reasoning_parts:
        msg_dict["reasoning_content"] = "".join(reasoning_parts)
    if detail_acc:
        msg_dict["reasoning_details"] = [detail_acc[k] for k in sorted(detail_acc)]
    if tool_acc:
        msg_dict["tool_calls"] = [tool_acc[k] for k in sorted(tool_acc)]
    return msg_dict, finish_reason


def _create_completion(client, kwargs: dict, on_delta=None, should_cancel=None):
    """One completion as ``(msg_dict, finish_reason, raw_json_or_None)``.

    Without a callback this is the buffered raw-response path, unchanged.
    With one, the request streams and deltas go to the callback; a provider
    (or fake client) that cannot stream falls back to the buffered call
    before anything was emitted, so fallback logic downstream is unaffected.
    """
    should_cancel = _cancel_predicate(should_cancel)
    _raise_if_cancelled(should_cancel)

    def buffered():
        _raise_if_cancelled(should_cancel)
        raw = client.chat.completions.with_raw_response.create(**kwargs)
        response = raw.parse()
        raw_json = json.loads(raw.text)
        choice = response.choices[0]
        return _msg_to_dict(choice.message), choice.finish_reason, raw_json

    if on_delta is None:
        return buffered()

    emitted = False

    def emit(kind, text):
        nonlocal emitted
        emitted = True
        on_delta(kind, text)

    def replay(msg_dict):
        reasoning = msg_dict.get("reasoning") or msg_dict.get("reasoning_content")
        reasoning_text = _reasoning_flatten(
            reasoning, msg_dict.get("reasoning_details"))
        if reasoning_text:
            emit("reasoning", reasoning_text)
        if msg_dict.get("content"):
            emit("content", msg_dict["content"])
        # tool_call is announced once at dispatch (see _ask_with_slots);
        # replaying the bare name here too would duplicate that event.

    try:
        stream = client.chat.completions.create(**kwargs, stream=True)
    except TurnCancelled:
        raise
    except Exception:
        if emitted:
            raise
        msg_dict, finish_reason, raw_json = buffered()
        replay(msg_dict)
        return msg_dict, finish_reason, raw_json
    if hasattr(stream, "parse") and hasattr(stream, "text"):
        # A client that ignored stream=True answered buffered (fakes do).
        response = stream.parse()
        raw_json = json.loads(stream.text)
        choice = response.choices[0]
        msg_dict = _msg_to_dict(choice.message)
        replay(msg_dict)
        return msg_dict, choice.finish_reason, raw_json
    try:
        msg_dict, finish_reason = _consume_completion_stream(
            stream, emit, should_cancel=should_cancel)
        return msg_dict, finish_reason, None
    except TurnCancelled:
        raise
    except Exception:
        if emitted:
            raise  # partial output already shown; let the caller's handler deal with it
        msg_dict, finish_reason, raw_json = buffered()
        replay(msg_dict)
        return msg_dict, finish_reason, raw_json


def _announce_reasoning_route(on_delta, provider_id: str, model_name: str):
    """Wrap the delta callback so every reasoning segment opens with its route.

    The live streamers build the reasoning header from the route event — the
    same ``[Reasoning | provider/model]`` line the buffered path prints — and
    a route must precede each reasoning segment, because one turn can stream
    several of them (one per completion, across slot fallbacks too).
    """
    if on_delta is None:
        return None
    state = {"last": ""}

    def routed(kind: str, text: str) -> None:
        if kind == "reasoning" and text and state["last"] != "reasoning":
            # The terminal header shows the full route; the web live block
            # shows the bare model name, the same meta the persisted message
            # carries.
            on_delta("reasoning_route", f"{provider_id}/{model_name}")
            on_delta("reasoning_model", model_name)
        if text:
            state["last"] = kind
        on_delta(kind, text)

    return routed


def _display_reasoning(
    provider_id: str,
    model_name: str,
    reasoning: object = None,
    reasoning_details: object = None,
) -> None:
    """Display provider reasoning, compactly or fully according to Ctrl+O."""
    if not reasoning and not reasoning_details:
        return

    print(f"\n{GRAY}[Reasoning | {provider_id}/{model_name}]{RESET}")

    text = _reasoning_flatten(reasoning, reasoning_details)

    # The reasoning is logged as soon as the provider returns it, before the
    # tool calls that follow are even issued — so the log shows what the
    # model was thinking while it was thinking it.
    runtime_log.log_reasoning(provider_id, model_name, text)

    if display_state.is_expanded():
        print(text)
    else:
        words = len(text.split()) if text else 0
        print(
            f"{GRAY}[reasoning details collapsed: {words} words] "
            f"Press Ctrl+O to expand.{RESET}"
        )

    print(f"{GRAY}[End reasoning]{RESET}\n")


def _display_working_trace(text: str) -> None:
    """Display the model's mid-turn narration in its own labelled block.

    This is the text a model writes while it works ("Let me look at the
    fallback extraction code first.") next to its tool calls.  It belongs
    to the trace channel — the same channel as the provider's native
    reasoning — and never to the answer, so it is printed separately and
    follows the Ctrl+O expand/collapse preference.
    """
    text = (text or "").strip()
    if not text:
        return

    print(f"\n{GRAY}[Working trace]{RESET}")

    runtime_log.log_working_trace(text)

    if display_state.is_expanded():
        print(text)
    else:
        words = len(text.split())
        print(
            f"{GRAY}[working trace collapsed: {words} words] "
            f"Press Ctrl+O to expand.{RESET}"
        )

    print(f"{GRAY}[End working trace]{RESET}\n")



def _ask_with_slots(
    prompt: str | list[dict],
    history: list[dict] | None,
    voice: bool,
    system_content: str,
    model_slots: list[dict],
    on_delta=None,
    should_cancel=None,
    failure_threshold: int = _SAME_STATUS_THRESHOLD,
    usage_mode: str = "chat",
) -> str:
    _set_response_metadata({})
    should_cancel = _cancel_predicate(should_cancel)
    base_messages: list[dict] = [{"role": "system", "content": system_content}]
    if history:
        base_messages.extend(history)
    base_messages.append({"role": "user", "content": prompt})

    slot = 0
    last_slot = -1
    messages: list[dict] = []
    base_len = len(base_messages)
    # Generic API-error policy for this request:
    # same status code -> retry up to failure_threshold times;
    # then change key and continue. The same-status-code streak is tracked
    # persistently across calls so a steadily-failing provider/model
    # accumulates the counter even across separate ask_ai() invocations.
    # Any successful response resets the counter. Keys exhausted by reaching
    # the threshold are tracked locally (this call) and persisted (next
    # call) so ordinary server errors never permanently blacklist
    # credentials — a single success clears the exhaustion record.
    forced_retry_key: tuple[str, str, str] | None = None
    exhausted_keys: dict[tuple[str, str], set[str]] = {}
    # The output cap is request-local.  Shrinking it on a context error must
    # not mutate the shared MODEL_SLOTS registry — one over-long prompt
    # would otherwise degrade that model for the rest of the process.
    slot_max_tokens: dict[tuple[str, str], int] = {}
    # How often a context error already triggered a compression for a slot.
    context_compress_attempts: dict[tuple[str, str], int] = {}

    # Track which model/provider the current in-memory history belongs to.
    # Native reasoning is preserved only while continuing the same model.
    history_model_identity: tuple[str, str] | None = None

    # Guard against an agent repeatedly issuing the exact same failing tool call.
    # The model gets an explicit recovery instruction after two identical failures,
    # and the third identical attempt ends the turn instead of burning the context.
    tool_failure_counts: dict[str, int] = {}
    reasoning_exhaustion_retries: dict[tuple[str, str, str], int] = {}
    stream_recovery_attempts: dict[tuple[str, str, str], int] = {}

    # Invalid request recovery is scoped to provider+model, not individual keys.
    # A malformed request will fail the same way for every key in an account.
    invalid_request_retries: set[tuple[str, str]] = set()

    while True:
        _raise_if_cancelled(should_cancel)
        if slot >= len(model_slots):
            _set_response_metadata({
                "state": "all_models_unavailable",
                "reasoning_complete": False,
            })
            return (
                "[ERROR] All configured models are currently unavailable. "
                "No usable key/model combination remains."
            )

        slot_cfg = model_slots[slot]
        pid = slot_cfg["provider_id"]
        model_name = slot_cfg["name"]
        max_tok = slot_max_tokens.get((pid, model_name),
                                      slot_cfg["max_tokens"])

        with _provider_state_lock:
            model_bad = (pid, model_name) in _bad_models
        if model_bad:
            slot += 1
            continue

        # Skip a model that already answered with an invalid request in this
        # call (duplicate slot entries would otherwise retry it).
        if (pid, model_name) in invalid_request_retries:
            slot += 1
            continue

        # During a consecutive identical error, retry the exact same key.
        if forced_retry_key is not None:
            retry_pid, retry_model, retry_key = forced_retry_key
            if retry_pid == pid and retry_model == model_name:
                api_key = retry_key
            else:
                forced_retry_key = None
                api_key = _next_key(
                    pid, model_name,
                    _get_exhausted_keys(pid, model_name, exhausted_keys),
                )
        else:
            api_key = _next_key(
                pid, model_name,
                _get_exhausted_keys(pid, model_name, exhausted_keys),
            )

        if api_key is None:
            slot += 1
            continue

        if slot != last_slot:
            source = messages if messages else list(base_messages)
            current_model_identity = (pid, model_name)
            preserve_native_reasoning = (
                history_model_identity == current_model_identity
            )
            if not preserve_native_reasoning:
                for previous in reversed(source):
                    if previous.get("role") != "assistant":
                        continue
                    preserve_native_reasoning = (
                        previous.get("_reasoning_provider") == pid
                        and previous.get("_reasoning_model") == model_name
                    )
                    break
            # Cross-model reasoning carry within OpenRouter: when switching
            # between OpenRouter models, preserve the prior model's
            # reasoning_details so the new model can continue the chain-of-
            # thought (OpenRouter accepts reasoning_details in the assistant
            # role across different model IDs).
            reasoning_carry_provider = None
            if pid == "openrouter" and not preserve_native_reasoning:
                if any(
                    m.get("role") == "assistant"
                    and m.get("_reasoning_provider") == "openrouter"
                    and any(
                        m.get(k)
                        for k in ("reasoning", "reasoning_content",
                                  "reasoning_details")
                    )
                    for m in source
                ):
                    reasoning_carry_provider = "openrouter"
            messages = _sanitize_messages_for_provider(
                source,
                pid,
                model_name=model_name,
                preserve_native_reasoning=preserve_native_reasoning,
                reasoning_carry_provider=reasoning_carry_provider,
            )
            # If switching providers (not just models), and native reasoning
            # cannot be carried, inject the prior model's reasoning and tool_calls
            # as raw content so the new model has full context.
            provider_changed = (
                history_model_identity is not None
                and history_model_identity[0] != pid
            )
            if provider_changed and not preserve_native_reasoning and not reasoning_carry_provider:
                # Find the last assistant message with reasoning or tool_calls
                for prev in reversed(source):
                    if prev.get("role") != "assistant":
                        continue
                    reasoning = prev.get("reasoning") or prev.get("reasoning_content")
                    reasoning_details = prev.get("reasoning_details")
                    tool_calls = prev.get("tool_calls")
                    if reasoning or reasoning_details or tool_calls:
                        # Build a raw context message
                        parts = []
                        if reasoning:
                            parts.append(f"[Previous model reasoning]\n{reasoning}")
                        if reasoning_details:
                            if isinstance(reasoning_details, list):
                                for item in reasoning_details:
                                    if isinstance(item, dict) and item.get("text"):
                                        parts.append(f"[Previous model reasoning detail]\n{item['text']}")
                                    else:
                                        parts.append(f"[Previous model reasoning detail]\n{item}")
                            else:
                                parts.append(f"[Previous model reasoning detail]\n{reasoning_details}")
                        if tool_calls:
                            for tc in tool_calls:
                                fn = tc.get("function", {})
                                parts.append(
                                    f"[Previous tool call] {fn.get('name', 'unknown')}"
                                    f"({fn.get('arguments', '{}')})"
                                )
                        if parts:
                            raw_context = "\n\n".join(parts)
                            messages.append({
                                "role": "user",
                                "content": (
                                    "The previous model ("
                                    f"{history_model_identity[0]}/{history_model_identity[1]}) "
                                    "produced the following reasoning and tool calls. "
                                    "Use this context to continue:\n\n"
                                    f"{raw_context}"
                                ),
                            })
                            print(
                                f"{YELLOW}[{pid}/{model_name}] Injected reasoning and "
                                f"tool calls from previous provider as raw context.{RESET}"
                            )
                        break
            history_model_identity = current_model_identity
            last_slot = slot
            carried = max(0, len(messages) - len(base_messages))
            if carried > 0:
                print(
                    f"{YELLOW}[{pid}/{model_name}] Continuing with "
                    f"{carried} accumulated message(s) from previous model.{RESET}"
                )
        else:
            _dbg(f"Key retry on [{pid}/{model_name}]")

        client = _make_client(pid, api_key)

        # Set once the images have been stripped from the request, so a
        # provider that cannot handle them is only retried without them
        # once per request.
        images_stripped = False

        # Set once the turn has been moved to a vision-capable model, so
        # the switch cannot loop.
        vision_switched = False

        # The token cost of the tool catalogue: part of the request payload,
        # but not part of the message list.  It is needed when a context
        # error has to be answered with a budget that actually fits.
        tool_tokens = 0

        try:
            while True:
                _raise_if_cancelled(should_cancel)
                # The payload is sent as it is.  Whether it fits the model's
                # window is the provider's decision, not a local guess: the
                # registry of "context limits per model" was wrong about the
                # models that actually overflowed (256K on paper, 8K on the
                # wire), and a wrong guess either compresses work that did
                # not need it or lets the request through to fail.  When the
                # provider answers with a context error, the context is
                # compressed then and retried on the same model.

                # Filter tools based on enabled plugins
                available_tools = plugin_manager.filter_tools_description(TOOLS_DESCRIPTION)
                # MCP servers contribute their tools dynamically: the
                # schemas come from each server's own tools/list, not
                # from the static catalogue.  A dead, disabled or
                # unreachable server contributes nothing — /mcp status
                # (or manage_mcp) is where the reason shows up.
                available_tools = available_tools + mcp_client.mcp_manager.tool_schemas()
                # A provider that counts the prompt counts the schemas too.
                tool_tokens = _estimate_tool_tokens(available_tools)

                kwargs: dict = {
                    "model": model_name,
                    # Images are inlined here, once per request, only for a
                    # model that can actually see them.
                    "messages": _prepare_messages_for_wire(
                        messages, pid, model_name),
                    "tools": available_tools,
                    "tool_choice": "auto",
                }
                if max_tok is not None:
                    kwargs["max_tokens"] = max_tok

                # One source of truth for the provider-native reasoning
                # controls (core/models.py): chat, agents and subtasks all run
                # reasoning at maximum effort, high being the floor.
                kwargs.update(reasoning_request_kwargs(pid, slot_cfg))

                _dbg(
                    f"\u2192 API call [{pid}/{model_name}] | "
                    f"messages: {len(messages)} | max_tokens: {max_tok}"
                )

                _raise_if_cancelled(should_cancel)
                msg_dict, finish_reason, raw_json = _create_completion(
                    client, kwargs,
                    _announce_reasoning_route(on_delta, pid, model_name),
                    should_cancel=should_cancel)

                # Any successful model response resets the generic API-error
                # streak (both within-call and persistent same-status-code
                # counters). This is what makes a single success reset the
                # 10-strike error counter.
                forced_retry_key = None
                _reset_error_counters(pid, model_name)

                # Token accounting: measured when the provider reports it
                # (buffered), estimated when the turn streamed (no usage
                # block). The ledger write never breaks the turn.
                try:
                    from usage_ledger import record_from_response
                    record_from_response(
                        pid, model_name, usage_mode,
                        raw_json,
                        kwargs.get("messages", []),
                        msg_dict.get("content", ""),
                    )
                except Exception:  # noqa: BLE001 — accounting is best-effort
                    pass

                reasoning = msg_dict.get("reasoning") or msg_dict.get(
                    "reasoning_content"
                )
                reasoning_details = msg_dict.get("reasoning_details")
                if reasoning or reasoning_details:
                    msg_dict["_reasoning_provider"] = pid
                    msg_dict["_reasoning_model"] = model_name
                # Snapshot this segment's reasoning for the browser activity
                # timeline.  The private key is allowlist-stripped before the
                # wire (see _sanitize_messages_for_provider), so it never
                # reaches a provider.
                _activity_text = _reasoning_flatten(reasoning, reasoning_details)
                if _activity_text:
                    msg_dict["_activity_reasoning"] = _activity_text
                    msg_dict["_activity_model"] = model_name

                _set_response_metadata({
                    "provider": pid,
                    "model": model_name,
                    "reasoning": reasoning,
                    "reasoning_details": reasoning_details,
                    "reasoning_provider": pid if (reasoning or reasoning_details) else None,
                    "finish_reason": finish_reason,
                })

                if raw_json and msg_dict.get("tool_calls"):
                    raw_tcs = (
                        raw_json.get("choices", [{}])[0]
                        .get("message", {})
                        .get("tool_calls", [])
                    )
                    for tc_dict, raw_tc in zip(msg_dict["tool_calls"], raw_tcs):
                        raw_extra = raw_tc.get("extra_content")
                        if raw_extra and "extra_content" not in tc_dict:
                            tc_dict["extra_content"] = raw_extra

                if raw_json and pid == "openrouter" and not msg_dict.get("reasoning_details"):
                    raw_message = (
                        raw_json.get("choices", [{}])[0]
                        .get("message", {})
                    )
                    raw_details = raw_message.get("reasoning_details")
                    if raw_details:
                        msg_dict["reasoning_details"] = raw_details
                        reasoning_details = raw_details
                        _mutable_response_metadata()["reasoning_details"] = raw_details

                # Display the final native reasoning payload after all SDK/raw
                # fallback extraction has completed.  When deltas were
                # streamed live the callback already showed it; only log it.
                if on_delta is not None:
                    text = _reasoning_flatten(reasoning, reasoning_details)
                    if text:
                        runtime_log.log_reasoning(pid, model_name, text)
                else:
                    _display_reasoning(
                        pid,
                        model_name,
                        reasoning,
                        reasoning_details,
                    )

                if msg_dict.get("tool_calls"):
                    if finish_reason in {"length", _STREAM_INTERRUPTED}:
                        cutoff = ("the token limit" if finish_reason == "length"
                                  else "a stream interruption")
                        print(
                            f"{RED}[{pid}/{model_name}] Tool call cut off by "
                            f"{cutoff}. Injecting error and retrying.{RESET}"
                        )
                        messages.append(msg_dict)
                        for tc in msg_dict["tool_calls"]:
                            messages.append({
                                "role": "tool",
                                "tool_call_id": tc["id"],
                                "content": (
                                    f"[ERROR] Tool call was cut off by {cutoff}. "
                                    "Please retry with smaller or fewer arguments."
                                ),
                            })
                        continue

                    messages.append(msg_dict)
                    turn_attachments: list[dict] = []
                    for tc in msg_dict["tool_calls"]:
                        tool_name = tc["function"].get("name", "unknown")
                        raw_args = tc["function"].get("arguments", "{}")
                        try:
                            call_args = json.loads(raw_args or "{}")
                        except Exception:
                            call_args = {}
                        if not isinstance(call_args, dict):
                            call_args = {}
                        if on_delta is not None:
                            on_delta("tool_call", json.dumps({
                                "name": tool_name,
                                "summary": _tool_event_summary(tool_name, call_args),
                                "id": tc.get("id"),
                                **_tool_event_details(tool_name, call_args),
                            }, ensure_ascii=False))
                        _raise_if_cancelled(should_cancel)

                        # Drain any images the tool produced (a browser
                        # screenshot, for instance).  They are collected here
                        # and handed to the model in a *user* message after
                        # the tool results: Google rejects an image part
                        # inside a tool message ("Invalid content part type:
                        # image_url"), while a following user message works
                        # on every provider that can see images.  The helper
                        # keeps image ownership atomic between parallel turns.
                        tool_result, produced_attachments = (
                            _dispatch_tool_and_attachments(
                                tc, tool_name, voice=voice,
                                should_cancel=should_cancel)
                        )
                        turn_attachments.extend(produced_attachments)

                        # Stable signature: identical tool + arguments + error.
                        # The error check lives in core/tool_pipeline.py — one
                        # tested helper instead of inline string sniffing —
                        # and the signature is the canonical JSON of the
                        # arguments, so {"a":1,"b":2} and {"b":2,"a":1} are
                        # recognised as the same call.
                        error_kind = _tool_pipeline.looks_like_error(tool_result)
                        is_failure = error_kind is not None
                        signature = (
                            _tool_pipeline.normalize_call_signature(
                                tool_name, call_args
                            )
                            if is_failure else ""
                        )

                        if is_failure:
                            count = tool_failure_counts.get(signature, 0) + 1
                            tool_failure_counts[signature] = count

                            if count == 2:
                                tool_result += (
                                    "\n[AGENT RECOVERY] This exact tool call has "
                                    "failed twice. Do not repeat the same call. "
                                    "Use a different tool/command or explain the blocker."
                                )
                            elif count >= 3:
                                tool_result += (
                                    "\n[AGENT RECOVERY] Repeated identical tool "
                                    "failure detected. The current turn will stop "
                                    "after this result to prevent an infinite loop."
                                )

                        # An oversized result is written to disk instead of
                        # being pushed into the context window: the model
                        # receives the head, the tail and a path it can read
                        # on demand.  A read of a spill file is exempt, so
                        # the content the model asked for is never replaced
                        # by another pointer.
                        tool_result = _spill.spill_result(
                            tool_name, tool_result, call_args
                        )

                        messages.append({
                            "role": "tool",
                            "tool_call_id": tc["id"],
                            "content": tool_result,
                        })
                        if on_delta is not None:
                            on_delta("tool_result", json.dumps({
                                "id": tc.get("id"),
                                "output": confidential.redact_credentials(
                                    _trace_text(tool_result)),
                            }, ensure_ascii=False))

                        if is_failure and tool_failure_counts.get(signature, 0) >= 3:
                            # Hand over whatever pictures the failed call
                            # produced before the turn is abandoned, so they
                            # are not left dangling in the queue.
                            _append_image_message(messages, turn_attachments)
                            _mutable_response_metadata()["state"] = "repeated_tool_failure"
                            _mutable_response_metadata()["activity_items"] = (
                                _turn_activity_events(messages[base_len:]))
                            _cm.set_tool_context(messages[base_len:])
                            return (
                                f"[ERROR] Agent stopped after repeated identical "
                                f"failure from tool '{tool_name}'."
                            )

                    _append_image_message(messages, turn_attachments)

                    # The tool produced a picture the model asked for, but the
                    # model that is running cannot see images — it would only
                    # get a note saying the image was dropped.  Move the turn
                    # to a vision-capable model so the screenshot is actually
                    # usable.  The switch happens at most once per turn, and
                    # only for a picture that was asked for: an unasked-for
                    # picture must never change the model.
                    if _wants_vision_switch(turn_attachments, pid, model_name,
                                            vision_switched):
                        vision_index = _find_vision_slot(model_slots, slot)
                        if vision_index is not None:
                            vision_switched = True
                            vision_slot = model_slots[vision_index]
                            print(
                                f"{YELLOW}[{pid}/{model_name}] A screenshot was "
                                f"captured but this model cannot view images — "
                                f"switching to "
                                f"{vision_slot.get('provider_id')}/"
                                f"{vision_slot.get('name')}.{RESET}"
                            )
                            slot = vision_index
                            last_slot = -1
                            # `break`, not `continue`: the inner loop is the
                            # tool loop, so continuing would just ask the
                            # *same* text-only model again.  Breaking lets
                            # the outer slot loop pick up the new model.
                            break
                    continue

                partial = msg_dict.get("content") or ""

                # Reasoning-budget exhaustion is different from an ordinary
                # truncated final answer. If the model produced reasoning but
                # no final content, blindly asking it to "continue" can create
                # an infinite reasoning-only loop.
                if (
                    finish_reason == "length"
                    and (reasoning or reasoning_details)
                    and not partial.strip()
                ):
                    exhaustion_key = (pid, model_name, api_key)
                    retry_count = reasoning_exhaustion_retries.get(exhaustion_key, 0)
                    _mutable_response_metadata()["state"] = "reasoning_exhausted"
                    _mutable_response_metadata()["reasoning_complete"] = False

                    if retry_count == 0:
                        reasoning_exhaustion_retries[exhaustion_key] = 1

                        # Effort stays at the registered maximum (high): a
                        # reasoning run that filled the window falls back to
                        # another route rather than being asked again with a
                        # weaker effort.
                        print(
                            f"{YELLOW}[{pid}/{model_name}] "
                            f"Reasoning budget exhausted before a final answer. "
                            f"Falling back instead of continuing the same reasoning loop.{RESET}"
                        )

                    # No second reasoning-only retry for this exact
                    # key/model. Move to another key/model combination.
                    # Carry the prior model's reasoning so the new model
                    # (if also OpenRouter) can continue the chain-of-thought
                    # instead of starting from scratch.
                    if reasoning or reasoning_details:
                        carry_msg: dict = {
                            "role": "assistant",
                            "content": partial if partial.strip() else None,
                            "_reasoning_provider": pid,
                            "_reasoning_model": model_name,
                        }
                        if reasoning:
                            carry_msg["reasoning_content"] = reasoning
                        if reasoning_details:
                            carry_msg["reasoning_details"] = reasoning_details
                        if carry_msg not in messages:
                            messages.append(carry_msg)
                        messages.append({
                            "role": "user",
                            "content": (
                                "The previous model began reasoning but was "
                                "cut off before producing a final answer. "
                                "Continue from that reasoning and provide "
                                "the complete final answer."
                            ),
                        })
                    slot += 1
                    last_slot = -1
                    # Leave the inner request loop so the outer slot loop
                    # validates and selects the new model.
                    break

                if finish_reason in {"length", _STREAM_INTERRUPTED}:
                    interrupted = finish_reason == _STREAM_INTERRUPTED
                    recovery = 0
                    recovery_key = (pid, model_name, api_key)
                    if interrupted:
                        recovery = stream_recovery_attempts.get(recovery_key, 0) + 1
                        stream_recovery_attempts[recovery_key] = recovery
                    anchor = partial[-80:].strip() if partial else ""
                    if interrupted:
                        source = "partial answer" if anchor else "reasoning block"
                        print(
                            f"{YELLOW}[{pid}/{model_name}] Stream interrupted. "
                            f"Resuming from the {source} (attempt "
                            f"{min(recovery, _MAX_STREAM_RECOVERIES)}/"
                            f"{_MAX_STREAM_RECOVERIES}).{RESET}"
                        )
                    else:
                        print(
                            f"{RED}[{pid}/{model_name}] Token limit hit. "
                            f"Continuing from: '...{anchor}'{RESET}"
                        )
                    carry = {"role": "assistant", "content": partial}
                    if reasoning or reasoning_details:
                        carry["_reasoning_provider"] = pid
                        carry["_reasoning_model"] = model_name
                        if reasoning:
                            carry["reasoning_content"] = reasoning
                        if reasoning_details:
                            carry["reasoning_details"] = reasoning_details
                    messages.append(carry)
                    if interrupted and not anchor:
                        instruction = (
                            "The response stream was interrupted during your "
                            "reasoning. Continue from that reasoning block and "
                            "provide the complete final answer. Do not repeat it."
                        )
                    else:
                        instruction = (
                            "Continue exactly from where you left off. "
                            f"Do not repeat anything. Last words: '...{anchor}'"
                        )
                    messages.append({"role": "user", "content": instruction})
                    if interrupted and recovery > _MAX_STREAM_RECOVERIES:
                        print(
                            f"{YELLOW}[{pid}/{model_name}] Stream kept "
                            f"interrupting; trying the next model with the "
                            f"partial work preserved.{RESET}"
                        )
                        slot += 1
                        last_slot = -1
                        break
                    continue

                _mutable_response_metadata()["state"] = "complete"
                _mutable_response_metadata()["reasoning_complete"] = bool(
                    reasoning or reasoning_details
                )
                _cm.set_tool_context(messages[base_len:])
                answer, trace = _split_assistant_turns(
                    messages[base_len:], partial
                )
                _mutable_response_metadata()["working_trace"] = trace
                _mutable_response_metadata()["working_events"] = _working_tool_events(
                    messages[base_len:]
                )
                # The final completion is not appended to ``messages`` on
                # this path, so include it: its reasoning snapshot belongs
                # at the end of the timeline (its text is the answer).
                _activity = _turn_activity_events(
                    messages[base_len:] + [msg_dict])
                if trace and not answer:
                    # Narration-only turn: the trace becomes the visible
                    # reply, so the timeline carries it as a working item
                    # instead of leaving the blob empty.
                    _activity.append({"kind": "working", "text": trace})
                _mutable_response_metadata()["activity_items"] = _activity
                if trace:
                    if answer:
                        # Narration goes to the trace channel, never into
                        # the answer the user reads.  Streamed live it was
                        # already shown as it arrived; log it either way.
                        if on_delta is None:
                            _display_working_trace(trace)
                        else:
                            runtime_log.log_working_trace(trace)
                    else:
                        # The turn produced narration but no final answer:
                        # show it as the answer instead of "[EMPTY RESPONSE]".
                        answer = trace
                return answer or "[EMPTY RESPONSE]"

        except TurnCancelled:
            # A user stop is not an API failure and must not enter key retry.
            raise
        except Exception as exc:
            status = _error_status(exc)
            message = str(exc)

            # ── Context / token limit ───────────────────────────────────────
            # The payload did not fit the model's window.  Before shrinking
            # the output cap or handing the work to another model, compress
            # the oldest passes of the context: the reasoning details, tool
            # calls and tool outputs are replaced by a digest and the raw
            # text is archived, so the model can pull it back by id and
            # continue the work instead of losing the thread.  This is what
            # keeps a multi-day task alive on one model.
            #
            # The trigger is the provider's own answer, not a local guess.
            # A registry of "context limits per model" is a guess, and the
            # guess was wrong: the registry claimed 256K for a model whose
            # endpoint enforces 8K, so the compression never ran on the
            # model that actually overflowed.  When the provider states the
            # limit, that number is the budget; when it does not, the whole
            # context is compressed and the request is tried again.
            if _is_context_error(exc):
                ctx_key = (pid, model_name)
                attempt = context_compress_attempts.get(ctx_key, 0)
                limit_tokens = _parse_context_limit(exc)

                if limit_tokens:
                    # The provider said how big the window really is.  The
                    # output cap has to fit inside it too: a slot that asks
                    # for more output tokens than the whole window leaves no
                    # room for the prompt at all.
                    clamped = _clamp_max_tokens(max_tok, limit_tokens,
                                              tool_tokens)
                    if clamped is not None and clamped != max_tok:
                        slot_max_tokens[ctx_key] = clamped
                        max_tok = clamped
                        print(
                            f"{YELLOW}[{pid}/{model_name}] Provider reports a "
                            f"{limit_tokens:,}-token context window — lowering "
                            f"max_tokens to {clamped:,} for this request."
                            f"{RESET}"
                        )

                # The tool catalogue is part of the payload and cannot be
                # compressed.  When the catalogue alone does not fit the
                # window the provider stated, no amount of compression can
                # save the request.
                catalogue_too_big = bool(
                    limit_tokens
                    and tool_tokens + _MIN_PROMPT_TOKENS + _MIN_OUTPUT_TOKENS
                    > limit_tokens
                )

                if attempt < 2:
                    if attempt >= 1 and catalogue_too_big:
                        print(
                            f"{YELLOW}[{pid}/{model_name}] The tool catalogue "
                            f"(~{tool_tokens:,} tokens) does not fit the "
                            f"{limit_tokens:,}-token window on its own — "
                            f"skipping this model.{RESET}"
                        )
                        slot += 1
                        last_slot = -1
                        continue
                    context_compress_attempts[ctx_key] = attempt + 1
                    target = ""
                    if attempt == 0 and limit_tokens:
                        # The provider stated the window: compress the
                        # history until it fits that window, with the tool
                        # catalogue and the output cap taken off the top.
                        budget = _context_input_budget(
                            limit_tokens, max_tok, tool_tokens)
                        squeezed, new_base, creport = _cc.fit_to_budget(
                            messages, budget, head_len=base_len)
                        target = f"fit ~{budget:,} tokens"
                    else:
                        # No window stated — or the first attempt did not
                        # fit: compress everything that can be compressed.
                        level = 2 if attempt == 0 else 3
                        squeezed, new_base, creport = _cc.compress_forced(
                            messages, head_len=base_len, level=level)
                        target = f"level {level}"
                    if creport.get("compressed") and squeezed is not messages:
                        messages = _sanitize_messages_for_provider(
                            squeezed, pid, model_name=model_name,
                            preserve_native_reasoning=True,
                        )
                        base_len = new_base
                        ids = ", ".join(creport.get("archive_ids", []))
                        print(
                            f"{YELLOW}[{pid}/{model_name}] Context limit hit. "
                            f"Compressed {creport.get('passes')} old segment(s) "
                            f"({target}); raw archived as {ids}. "
                            f"Retrying the same model.{RESET}"
                        )
                        continue

                # Compression cannot free anything more — shrink the output
                # cap for *this request only* and try again.
                #
                # The local variable is updated as well: the retry below is
                # sent from this loop, so shrinking only the request-local
                # dict would have changed nothing until the next slot.
                if max_tok and max_tok > _MIN_OUTPUT_TOKENS:
                    max_tok = max_tok // 2
                    slot_max_tokens[ctx_key] = max_tok
                    print(
                        f"{YELLOW}[{pid}/{model_name}] Context/token limit hit. "
                        f"Reducing max_tokens to {max_tok} for this "
                        f"request and retrying.{RESET}"
                    )
                    continue

                # The context is compressed to the bone, the output cap is at
                # its floor and the payload still does not fit: this model
                # cannot serve the request.  Move on to the next one instead
                # of retrying the same hopeless request ten times.
                if attempt >= 2 or catalogue_too_big:
                    print(
                        f"{YELLOW}[{pid}/{model_name}] Context still does not "
                        f"fit after compression — skipping this model.{RESET}"
                    )
                    slot += 1
                    last_slot = -1
                    continue

            # Track consecutive same-status-code errors persistently across
            # all API calls. A success resets the counter to 0. When the same
            # status code is seen failure_threshold times in a row
            # the current API key is exhausted and the next key is tried.
            _pkey = (pid, model_name)
            error_count = _record_error_status(pid, model_name, status)

            print(
                f"{RED}[{pid}/{model_name}] API error "
                f"(status {status or 'unknown'}), attempt "
                f"{error_count}/{failure_threshold} on current key.{RESET}"
            )

            # Log every API error to workspace/error.log for diagnostics.
            _log_api_error_log(
                pid, model_name, status, error_count,
                failure_threshold, message=message,
            )

            # A provider that rejects the *image payload* can usually
            # still answer the same model without the picture.  Strip the
            # images and retry the model once before abandoning it —
            # otherwise one screenshot would cost the whole model slot.
            if status == 400 and not images_stripped:
                stripped = _strip_images(messages)
                if stripped is not messages:
                    images_stripped = True
                    messages = stripped
                    last_slot = -1
                    print(
                        f"{YELLOW}[{pid}/{model_name}] Provider rejected the "
                        f"image payload (400). Retrying without images.{RESET}"
                    )
                    continue

            # HTTP 400 — the request itself is malformed, so every key of this
            # account will fail the same way.  Retrying the same key (or
            # burning through the whole key pool) just delays the fallback and
            # wrongly marks healthy keys as exhausted.  Move to the next model
            # instead and remember the model so a duplicate slot entry is not
            # retried either.
            if status == 400:
                invalid_request_retries.add(_pkey)
                _clear_error_streak(pid, model_name)
                forced_retry_key = None
                last_slot = -1
                print(
                    f"{RED}[{pid}/{model_name}] Invalid request (400) — "
                    f"skipping this model and trying the next one.{RESET}"
                )
                slot += 1
                continue

            if error_count < failure_threshold:
                # Retry the exact same key quickly before switching.
                forced_retry_key = (pid, model_name, api_key)
                time.sleep(1)
                continue

            # Same status code reached the threshold — exhaust this key
            # for this model and switch to the next available key.
            exhausted_keys.setdefault((pid, model_name), set()).add(api_key)
            _mark_key_exhausted(pid, model_name, api_key)
            remaining = len(API_KEYS.get(pid, [])) - len(
                _get_exhausted_keys(pid, model_name, exhausted_keys)
            )
            print(
                f"{RED}[{pid}/{model_name}] Same status code reached "
                f"{failure_threshold} consecutive times. "
                f"Switching API key; {max(remaining, 0)} key(s) remain "
                f"for this model.{RESET}"
            )
            _log_api_error_log(
                pid, model_name, status, error_count,
                failure_threshold, key_switched=True, message=message,
            )

            # Reset the same-status streak for this slot; the next key
            # gets a fresh count. The exhausted key stays blocked until
            # either a success clears it (via _reset_error_counters) or
            # the _EXHAUSTED_COOLDOWN window elapses (via _get_exhausted_keys).
            forced_retry_key = None
            last_slot = -1
            _clear_error_streak(pid, model_name)

            # Stay on this model while another key is available. Once every
            # key has reached the threshold of identical failures, move to
            # the next model.
            continue




def _prompt_memory_text(prompt: str | list[dict]) -> str:
    """Extract only text parts for memory lookup; image pixels stay out of it."""
    if isinstance(prompt, str):
        return prompt
    if isinstance(prompt, list):
        return "\n".join(
            str(part.get("text") or "")
            for part in prompt
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return str(prompt or "")


def ask_ai(
    prompt: str | list[dict],
    history: list[dict] | None = None,
    voice: bool = False,
    on_delta=None,
    should_cancel=None,
) -> str:
    memory_block = build_memory_block(_prompt_memory_text(prompt))
    system_content = (
        (memory_block + "\n\n" + SYSTEM_PROMPT)
        if memory_block else SYSTEM_PROMPT
    )
    # The runtime context (permission state + the core skill catalogue) is
    # rebuilt for every request, so a mode toggle takes effect on the next
    # turn instead of the next restart.
    system_content = system_content + "\n\n" + runtime_context_block()
    config = app_config.load_config()
    threshold = int(config.get("chat_failure_threshold", _SAME_STATUS_THRESHOLD))
    return _ask_with_slots(
        prompt, history, voice, system_content, MODEL_SLOTS,
        on_delta=on_delta,
        failure_threshold=threshold,
        **({"should_cancel": should_cancel} if should_cancel is not None else {}),
    )


def ask_agent(
    prompt: str | list[dict],
    history: list[dict] | None = None,
    voice: bool = False,
    on_delta=None,
    should_cancel=None,
) -> str:
    """Execute one turn of the persistent direct coding/reasoning agent."""
    memory_block = build_memory_block(_prompt_memory_text(prompt))
    system_content = SYSTEM_PROMPT+"\n---\n"+_AGENT_SYSTEM_PROMPT
    if memory_block:
        system_content = memory_block + "\n\n" + system_content
    # Project instructions (AGENTS.md / CLAUDE.md of the repo being worked
    # on, when one exists) — the same pickup every other harness honors.
    from project_instructions import project_instructions_block
    system_content = system_content + project_instructions_block()
    system_content = system_content + "\n\n" + runtime_context_block()
    config = app_config.load_config()
    threshold = int(config.get("agent_failure_threshold", _SAME_STATUS_THRESHOLD))
    return _ask_with_slots(
        prompt, history, voice, system_content, AGENT_MODEL_SLOTS,
        on_delta=on_delta,
        failure_threshold=threshold,
        usage_mode="agent",
        **({"should_cancel": should_cancel} if should_cancel is not None else {}),
    )


def run_agent_step(voice: bool = False) -> str:
    """Execute a single step of the agent: Supervisor -> Worker -> Critic loop."""
    global _in_agent_mode
    _in_agent_mode = True
    try:
        state = state_manager.load_state()
        if not state or state.get("status") != "active":
            return "No active project found."

        subtasks = state.get("subtasks", [])
        goal = state.get("goal", "Unknown")

        task = None
        active_id = state.get("active_task_id")
        if active_id is not None:
            task = next((t for t in subtasks if t["id"] == active_id and t["status"] in ("pending", "active")), None)

        if task is None:
            cursor = state.get("cursor")
            if cursor is not None:
                task = next((t for t in subtasks if t["id"] == cursor and t["status"] in ("pending", "active")), None)

        if task is None:
            task = next((t for t in subtasks if t["status"] in ("pending", "active")), None)

        if task is None:
            return "No pending or active subtasks found."

        task_id = task["id"]
        desc    = task["description"]
        retry_count = task.get("retry_count", 0)

        def _worker_call() -> str:
            prompt = (
                f"AGENT WORKER MODE\nProject Goal: {goal}\n"
                f"Execute Subtask {task_id}: {desc}\n\n"
                "Complete the task using available tools. Be precise and thorough."
            )
            return ask_agent(prompt, voice=voice)

        def _critic_call(worker_reply: str) -> str:
            prompt = (
                f"AGENT CRITIC MODE\nTask: {desc}\nWorker Output:\n{worker_reply}\n\n"
                "Verify if the task was completed correctly. "
                "Reply with exactly 'VERIFIED' or 'FAILED: <reason>'."
            )
            return ask_agent(prompt, voice=voice)

        state_manager.update_subtask(task_id, status="active",
                                     notes=f"Execution attempt {retry_count + 1} started.")
        worker_reply = _worker_call()
        state_manager.update_subtask(task_id, worker_output=worker_reply)

        critic_reply = _critic_call(worker_reply)
        state_manager.update_subtask(task_id, critic_output=critic_reply,
                                     verification=critic_reply)

        if "VERIFIED" in critic_reply.upper():
            state_manager.update_subtask(task_id, status="completed",
                                         notes="Verified by LLM critic.")
            return f"Subtask {task_id} completed and verified."

        if retry_count >= 1:
            state_manager.update_subtask(task_id, status="failed",
                                         notes=f"Final failure after retry. {critic_reply}")
            return f"Subtask {task_id} failed after retry."

        print(f"{YELLOW}[Agent] Critic rejected task {task_id}. Running retry...{RESET}")
        state_manager.update_subtask(task_id, retry_count=1, status="active",
                                     notes=f"Retry 1 triggered. Previous: {critic_reply}")

        retry_worker_reply = _worker_call()
        state_manager.update_subtask(task_id, worker_output=retry_worker_reply)

        retry_critic_reply = _critic_call(retry_worker_reply)
        state_manager.update_subtask(task_id, critic_output=retry_critic_reply,
                                     verification=retry_critic_reply)

        if "VERIFIED" in retry_critic_reply.upper():
            state_manager.update_subtask(task_id, status="completed",
                                         notes="Verified by LLM critic on retry.")
            return f"Subtask {task_id} completed on retry."
        else:
            state_manager.update_subtask(task_id, status="failed",
                                         notes=f"Final failure after retry. {retry_critic_reply}")
            return f"Subtask {task_id} failed after retry."
    finally:
        _in_agent_mode = False
