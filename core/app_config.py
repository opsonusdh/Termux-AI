"""core/app_config.py — the canonical shape of ``config/config.json``.

Three modules used to carry their own copy of the default configuration:

* ``core/interface.py``
* ``core/tools.py`` (``sleep_mode``)
* ``core/permissions.py``

Each copy drifted.  The ones in ``tools.sleep_mode`` and ``permissions.py``
never learned about the ``notify`` flag, so a ``config.json`` created by
either of them was missing a key the interface expected — and the interface
silently re-added it on the next load, which is exactly the kind of
half-working setting that is hard to notice.

One definition, used everywhere, is the fix.  The *shape* of the file lives
here; the *I/O* stays with whoever needs it, because the display-state writer
(``core/display_state.py``) persists ``show_details`` on its own schedule and
must not be folded into a shared writer that would clobber it.
"""
from __future__ import annotations

import json
import os
import re
import sys

# Path bootstrap — same convention as every other cross-package module.
_CORE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_CORE)
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)
if _ROOT not in sys.path:
    sys.path.insert(1, _ROOT)

import paths  # noqa: E402


#: Every key the runtime understands, with the value used when it is absent.
DEFAULT_CONFIG: dict = {
    "stt_path":    os.path.join(paths.ROOT, "Termux-STT"),
    "tts_enabled": False,
    # "auto" starts at the preferred SPEECH_MODEL_SLOTS entry and falls
    # back through the registry; "edge-tts" disables all cloud requests.
    "speech_provider": "auto",
    # Provider/model route id (for example openrouter/vendor/model:free).
    # Blank selects the first registered model. Voices are remembered per
    # route so switching models does not discard earlier choices.
    "speech_model": "",
    "speech_voices": {},
    "edge_tts_voice": "en-US-AndrewNeural",
    # The microphone loop (/autolisten): listen and send automatically.
    # Independent of tts_enabled (/speak), which only controls spoken
    # output; /listen is a one-shot capture and needs no config key.
    "autolisten":  False,
    "use_groq":    False,
    "show_details": False,
    "autonomous":  False,
    "notify":      True,
    # Terminal CLI history cap: how many entries data/cli_history keeps.
    # 0 keeps everything.  /histcap changes this shared setting.
    "cli_history_max_entries": 1000,
    # Oversized tool results go to disk instead of into the context window.
    # The threshold is in tokens (roughly 4 characters each); 4000 tokens is
    # about 16 KB, so an ordinary command still arrives whole.
    "spill_trigger_tokens": 4000,
    "spill_enabled":        True,
    # Spill directories are pruned oldest-first by age and total footprint;
    # either zero disables the corresponding rule.  /spill changes the age.
    "spill_retention_days": 7,
    "spill_max_mb": 100,
    # Maximum size of each file accepted from a remote browser.  The
    # /uploadcap command changes this shared setting for both interfaces.
    "browser_upload_max_bytes": 10 * 1024 * 1024,
    # Consecutive identical API-error threshold before switching keys/models.
    # Normal chat switches quickly (2); the direct agent keeps trying longer
    # (10) because it is an autonomous task.  /changethreshold changes these
    # at runtime without touching code.
    "chat_failure_threshold": 2,
    "agent_failure_threshold": 10,
}


def parse_speech_provider(value) -> str | None:
    """Return the canonical speech provider name, or None for invalid input.

    "heygen" and "openrouter" are legacy config spellings of "auto".
    The numeric aliases remain for callers of the original two-option menu.
    """
    aliases = {
        "1": "auto",
        "auto": "auto",
        "cloud": "auto",
        "heygen": "auto",
        "openrouter": "auto",
        "2": "edge-tts",
        "edge": "edge-tts",
        "edge-tts": "edge-tts",
        "edge_tts": "edge-tts",
    }
    return aliases.get(str(value or "").strip().casefold())


def load_config() -> dict:
    """The stored configuration with every default key filled in.

    A missing or corrupt ``config.json`` yields the defaults rather than an
    exception — the runtime has to survive a bad file, not die on it.
    """
    data: dict = {}
    try:
        with open(paths.CONFIG_FILE, "r", encoding="utf-8") as fh:
            loaded = json.load(fh)
        if isinstance(loaded, dict):
            data = loaded
    except Exception:
        data = {}
    for key, value in DEFAULT_CONFIG.items():
        data.setdefault(key, value)
    return data


def ensure_config() -> dict:
    """Create ``config.json`` from the defaults when it does not exist yet."""
    try:
        if not os.path.exists(paths.CONFIG_FILE):
            os.makedirs(paths.CONFIG_DIR, exist_ok=True)
            with open(paths.CONFIG_FILE, "w", encoding="utf-8") as fh:
                json.dump(dict(DEFAULT_CONFIG), fh, indent=4)
    except Exception:
        pass
    return load_config()


def save_config(**updates) -> dict:
    """Merge *updates* into ``config.json`` and return what was stored.

    The file is read fresh immediately before the write, so a change made by
    another writer in the meantime (``show_details`` from the Ctrl+O toggle,
    for instance) is not clobbered.
    """
    data = load_config()
    data.update(updates)
    try:
        os.makedirs(paths.CONFIG_DIR, exist_ok=True)
        tmp = paths.CONFIG_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=4)
        os.replace(tmp, paths.CONFIG_FILE)
    except Exception:
        pass
    return data


_UPLOAD_SIZE_PATTERN = re.compile(
    r"^(?P<number>(?:\d+(?:\.\d+)?|\.\d+))\s*(?P<unit>b|kb|k|mb|m|gb|g)?$",
    re.IGNORECASE,
)
_MAX_BROWSER_UPLOAD_BYTES = 1024 * 1024 * 1024


def browser_upload_limit_bytes(config: dict | None = None) -> int:
    """Return the enforced per-file remote-upload cap in bytes."""
    current = load_config() if config is None else config
    try:
        value = int(current.get(
            "browser_upload_max_bytes",
            DEFAULT_CONFIG["browser_upload_max_bytes"],
        ))
    except (TypeError, ValueError):
        value = DEFAULT_CONFIG["browser_upload_max_bytes"]
    return min(_MAX_BROWSER_UPLOAD_BYTES, max(0, value))


def parse_browser_upload_limit(value) -> int:
    """Parse /uploadcap input; a bare number means MiB, and zero disables."""
    match = _UPLOAD_SIZE_PATTERN.fullmatch(str(value or "").strip())
    if not match:
        raise ValueError("Use a size such as 10MB, 512KB, 1GB, or 0 to disable uploads")
    number = float(match.group("number"))
    unit = (match.group("unit") or "mb").casefold()
    factor = {
        "b": 1, "kb": 1024, "k": 1024,
        "mb": 1024 ** 2, "m": 1024 ** 2,
        "gb": 1024 ** 3, "g": 1024 ** 3,
    }[unit]
    size = int(number * factor)
    if size < 0 or size > _MAX_BROWSER_UPLOAD_BYTES:
        raise ValueError("Upload cap must be between 0 and 1024MB")
    return size


def format_byte_size(size: int) -> str:
    """Format a cap without hiding the binary units used by the parser."""
    if size == 0:
        return "0 MB (uploads disabled)"
    for unit, factor in (("GB", 1024 ** 3), ("MB", 1024 ** 2), ("KB", 1024)):
        if size >= factor:
            return f"{size / factor:g} {unit}"
    return f"{size} bytes"


def configure_browser_upload_limit(argument: str) -> tuple[dict, str]:
    """Shared /uploadcap executor for terminal and browser."""
    word = str(argument or "").strip()
    if word.casefold() in {"", "status"}:
        size = browser_upload_limit_bytes()
        return load_config(), f"Remote browser upload limit: {format_byte_size(size)} per file."
    size = parse_browser_upload_limit(word)
    stored = save_config(browser_upload_max_bytes=size)
    return stored, f"Remote browser upload limit is now {format_byte_size(size)} per file."


_MAX_HISTORY_ENTRIES = 100_000


def history_limit_entries(config: dict | None = None) -> int:
    """Return the CLI-history cap in entries; 0 keeps everything."""
    current = load_config() if config is None else config
    value = current.get(
        "cli_history_max_entries", DEFAULT_CONFIG["cli_history_max_entries"],
    )
    if type(value) is not int:
        value = DEFAULT_CONFIG["cli_history_max_entries"]
    return min(_MAX_HISTORY_ENTRIES, max(0, value))


def parse_history_limit(value) -> int:
    """Parse a non-negative /histcap integer; 0 keeps everything."""
    word = str(value or "").strip()
    if not word.isdigit():
        raise ValueError("Use a non-negative whole number of history entries")
    limit = int(word)
    if limit > _MAX_HISTORY_ENTRIES:
        raise ValueError(f"History cap must be between 0 and {_MAX_HISTORY_ENTRIES}")
    return limit


def format_history_limit(limit: int) -> str:
    """Describe the history cap without hiding the unlimited case."""
    return "unlimited" if limit == 0 else f"{limit} entries"


def configure_history_limit(argument: str) -> tuple[dict, str]:
    """Shared /histcap executor for terminal and browser."""
    word = str(argument or "").strip()
    if word.casefold() in {"", "status"}:
        limit = history_limit_entries()
        return load_config(), f"CLI history limit: {format_history_limit(limit)}."
    limit = parse_history_limit(word)
    stored = save_config(cli_history_max_entries=limit)
    return stored, f"CLI history limit is now {format_history_limit(limit)}."


_MAX_SPILL_RETENTION_DAYS = 3650


def spill_retention_days(config: dict | None = None) -> int:
    """Return the spill age limit in days; 0 disables age-based pruning."""
    current = load_config() if config is None else config
    try:
        value = int(current.get(
            "spill_retention_days", DEFAULT_CONFIG["spill_retention_days"],
        ))
    except (TypeError, ValueError):
        value = DEFAULT_CONFIG["spill_retention_days"]
    return min(_MAX_SPILL_RETENTION_DAYS, max(0, value))


def configure_spill_retention(argument: str) -> tuple[dict, str]:
    """Shared /spill executor for terminal and browser."""
    word = str(argument or "").strip().casefold()
    if word in {"", "status"}:
        days = spill_retention_days()
        return load_config(), _spill_retention_message("Spill retention", days)
    if not word.isdigit():
        raise ValueError("Use a whole number of days, or 0 to disable age-based spill cleanup")
    days = int(word)
    if days > _MAX_SPILL_RETENTION_DAYS:
        raise ValueError(f"Spill retention must be between 0 and {_MAX_SPILL_RETENTION_DAYS} days")
    stored = save_config(spill_retention_days=days)
    return stored, _spill_retention_message("Spill retention is now", days)


def _spill_retention_message(prefix: str, days: int) -> str:
    if days == 0:
        return f"{prefix} unlimited (age-based cleanup disabled; the size cap still applies)."
    return f"{prefix} {days} {'day' if days == 1 else 'days'}."
