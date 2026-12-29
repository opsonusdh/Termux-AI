"""User-defined delegate profiles — named sub-AI presets.

Claude Code has ``.claude/agents/*.md`` and Goose has recipes: a named
preset that fixes the intelligence tier, the tool set and the persona of
a delegated worker, so ``delegate_subtask`` does not need the caller to
re-specify them every time.  This module is that mechanism for Termux-AI.

A profile is a Markdown file in ``config/delegate_profiles/`` with a
simple header block and a prompt body::

    ---
    name: reviewer
    description: Read-only code review that loads the verification skill.
    intelligence: medium
    tools: read_file, search_in_files, browse_web, skill
    iterations: 8
    ---
    You are a meticulous, skeptical code reviewer. ...

``name`` defaults to the filename stem.  ``tools`` accepts a
comma-separated list or a JSON array.  ``iterations`` is the tool-calling
round cap.  The body below the header is the sub-AI's system prompt.

Semantics in ``delegate_subtask``: the profile supplies *defaults* — an
explicitly passed argument still wins.  This keeps the tool's existing
signature intact and lets a caller use a profile for the persona while
narrowing the tools for one specific run.

The header parser is deliberately minimal (no YAML dependency): every
``key: value`` line inside the ``---`` fence, everything after it is the
prompt.  A malformed file is skipped with its reason — one bad profile
must not disable the directory.
"""
import json
import os
import re
import sys
import time

_CORE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_CORE)
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)
if _ROOT not in sys.path:
    sys.path.insert(1, _ROOT)

import paths

PROFILES_DIR = os.path.join(_ROOT, "config", "delegate_profiles")

VALID_LEVELS = ("low", "medium", "high")

#: Parsed profiles, with the directory state they were parsed from —
#: the cache is keyed by (mtime, size) of every profile file, so an edit
#: takes effect on the next delegation without a restart.
_cache: dict = {"stamp": None, "profiles": {}}


def _parse_header(text: str) -> tuple[dict, str]:
    """Split a profile file into (header dict, prompt body)."""
    header: dict = {}
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            for line in parts[1].splitlines():
                line = line.strip()
                if not line or ":" not in line:
                    continue
                key, _, value = line.partition(":")
                header[key.strip().casefold()] = value.strip()
            return header, parts[2].strip()
    # No fence: the whole file is the prompt, name comes from the filename.
    return header, text.strip()


def _parse_tools(raw) -> list[str] | None:
    if raw is None:
        return None
    raw = str(raw).strip()
    if not raw:
        return []
    if raw.startswith("["):
        try:
            items = json.loads(raw)
            if isinstance(items, list):
                return [str(x).strip() for x in items if str(x).strip()]
        except ValueError:
            return None
    return [x.strip() for x in raw.split(",") if x.strip()]


def _dir_stamp() -> tuple | None:
    """The state of the profiles directory, for cache invalidation."""
    try:
        entries = []
        if os.path.isdir(PROFILES_DIR):
            for name in sorted(os.listdir(PROFILES_DIR)):
                if not name.endswith(".md"):
                    continue
                st = os.stat(os.path.join(PROFILES_DIR, name))
                entries.append((name, st.st_mtime_ns, st.st_size))
        return tuple(entries)
    except OSError:
        return None


def load_profiles() -> dict:
    """Every valid profile, keyed by name. Empty when none are defined."""
    stamp = _dir_stamp()
    if stamp == _cache["stamp"]:
        return _cache["profiles"]

    profiles: dict = {}
    if stamp:
        for name, _mtime, _size in stamp:
            path = os.path.join(PROFILES_DIR, name)
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            except OSError:
                continue
            header, prompt = _parse_header(text)
            level = header.get("intelligence", "").casefold()
            profile = {
                "name": header.get("name") or name[:-3],
                "description": header.get("description", ""),
                "intelligence": level if level in VALID_LEVELS else None,
                "tools": _parse_tools(header.get("tools")),
                "iterations": None,
                "prompt": prompt or None,
            }
            if "iterations" in header:
                try:
                    profile["iterations"] = max(0, int(header["iterations"]))
                except ValueError:
                    pass
            profiles[profile["name"]] = profile

    _cache["stamp"] = stamp
    _cache["profiles"] = profiles
    return profiles


def get_profile(name: str) -> dict | None:
    """One profile by name, or None."""
    return load_profiles().get(str(name or "").strip())


def _profile_listing() -> str:
    profiles = load_profiles()
    if not profiles:
        return (f"No delegate profiles defined — create Markdown files in "
                f"{PROFILES_DIR} (see core/delegate_profiles.py).")
    lines = []
    for profile in profiles.values():
        desc = f" — {profile['description']}" if profile["description"] else ""
        lines.append(f"  {profile['name']}{desc}")
    return "Available delegate profiles:\n" + "\n".join(lines)


def apply_profile(name: str,
                  intelligence: str,
                  available_tools: list | None,
                  tool_call_iterations: int,
                  system_prompt: str | None) -> tuple:
    """Merge a named profile into explicit delegate_subtask arguments.

    Returns ``(merged, error)`` — exactly one of them is set.  The
    profile's values fill the *defaults* of the call; the caller's
    explicit values (detected as the signature defaults) win.
    """
    profile = get_profile(name)
    if profile is None:
        return None, (f"[ERROR] Unknown delegate profile '{name}'. "
                      f"{_profile_listing()}")
    # The profile fills the *defaults* of the call, detected as the
    # signature defaults of delegate_subtask: an explicit value differs
    # from the default, and the caller's explicit choice always wins.
    if profile["intelligence"] and intelligence == "medium":
        intelligence = profile["intelligence"]
    if profile["tools"] is not None and available_tools is None:
        available_tools = profile["tools"]
    if profile["iterations"] is not None and tool_call_iterations == 5:
        tool_call_iterations = profile["iterations"]
    if system_prompt is None and profile["prompt"]:
        system_prompt = profile["prompt"]
    return {
        "intelligence": intelligence,
        "available_tools": available_tools,
        "tool_call_iterations": tool_call_iterations,
        "system_prompt": system_prompt,
        "profile": profile,
    }, None
