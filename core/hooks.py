"""Lifecycle hooks — user shell commands that run around every tool call.

Claude Code has PreToolUse / PostToolUse hooks, Goose has hooks in its
recipes; this is the same primitive, sized for this runtime.  The user
lists shell commands per event in ``config/hooks.json`` and they run
every time the dispatch loop passes that point:

.. code-block:: json

    {
      "pre_tool_use": [
        {"command": "python hooks/guard.py", "timeout": 10}
      ],
      "post_tool_use": ["python hooks/observe.py"]
    }

An entry is a command string or a dict with ``command`` and an optional
``timeout`` (seconds, default :data:`DEFAULT_TIMEOUT`).

Event payload — one JSON object on the hook's stdin:

* ``pre_tool_use``  → ``{"event": "pre_tool_use", "tool": ..., "args": {...}}``
* ``post_tool_use`` → the same plus ``"result": "<normalized result text>"``

Exit-code contract (Claude Code's, simplified):

* ``pre_tool_use``  0 = allow, 2 = block (the hook's stdout is the deny
  reason the model sees), anything else = allow and log.
* ``post_tool_use`` never blocks; a non-zero exit is only logged.

A hook that times out fails **open** (allow + log): hooks are the user's
own configuration, and a hung hook must not hang the tool loop or lock
the agent out of its tools.  A missing or malformed hooks file means no
hooks at all.  Nothing here ever raises into the tool loop — every
failure is caught and logged, because a broken hook must not break the
edit it guards.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading

_CORE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_CORE)
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)
if _ROOT not in sys.path:
    sys.path.insert(1, _ROOT)

import paths

#: Default per-hook budget.  A hook is consulted synchronously inside the
#: tool loop, so the default stays small.
DEFAULT_TIMEOUT = 10

#: The events a hook can subscribe to.
EVENTS = ("pre_tool_use", "post_tool_use")

HOOKS_FILE = os.path.join(paths.CONFIG_DIR, "hooks.json")

_lock = threading.Lock()
_cache: dict = {"stamp": None, "hooks": {}}


def _stamp() -> tuple:
    try:
        info = os.stat(HOOKS_FILE)
        return (info.st_mtime_ns, info.st_size)
    except OSError:
        return None


def load_hooks(force: bool = False) -> dict:
    """Parse ``config/hooks.json``; ``{event: [entry, ...]}``.

    The result is cached on the file's (mtime, size); the cache is
    re-checked on every call so an edit to the file is picked up without
    a restart.  A missing file returns ``{}`` — hooks are opt-in.
    """
    stamp = _stamp()
    if not force and _cache["stamp"] == stamp:
        return _cache["hooks"]
    hooks: dict = {}
    if stamp is not None:
        try:
            with open(HOOKS_FILE, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError):
            raw = None
        if isinstance(raw, dict):
            for event, entries in raw.items():
                if event not in EVENTS or not isinstance(entries, list):
                    continue
                kept = []
                for entry in entries:
                    if isinstance(entry, str) and entry.strip():
                        kept.append({"command": entry.strip(),
                                     "timeout": DEFAULT_TIMEOUT})
                    elif isinstance(entry, dict) and str(
                            entry.get("command", "")).strip():
                        try:
                            timeout = float(entry.get("timeout", DEFAULT_TIMEOUT))
                        except (TypeError, ValueError):
                            timeout = DEFAULT_TIMEOUT
                        kept.append({"command": str(entry["command"]).strip(),
                                     "timeout": max(1.0, min(timeout, 120.0))})
                if kept:
                    hooks[event] = kept
    with _lock:
        _cache["stamp"] = stamp
        _cache["hooks"] = hooks
    return hooks


def _run_entry(entry: dict, payload: dict) -> tuple[int, str]:
    """Run one hook entry; return ``(exit_code, stdout)``.

    A hook that cannot be started or that times out reports
    ``(-1, "")`` — the caller treats it as "failed open".
    """
    try:
        proc = subprocess.run(
            entry["command"],
            shell=True,
            cwd=_ROOT,
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            timeout=entry["timeout"],
        )
        return proc.returncode, (proc.stdout or "")
    except subprocess.TimeoutExpired:
        return -1, ""
    except OSError as exc:
        try:
            from core import runtime_log
            runtime_log.log_note(f"hook start failed: {exc}", "hooks")
        except Exception:
            pass
        return -1, ""


def pre_tool_use(name: str, args) -> str | None:
    """Consult every ``pre_tool_use`` hook for one call.

    Returns ``None`` to allow the call, or the deny reason assembled
    from the first hook that exits 2.  Never raises.
    """
    hooks = load_hooks().get("pre_tool_use")
    if not hooks:
        return None
    payload = {"event": "pre_tool_use", "tool": name,
               "args": args if isinstance(args, dict) else {}}
    from core import runtime_log
    for entry in hooks:
        code, out = _run_entry(entry, payload)
        if code == 2:
            reason = (out or "").strip() or f"blocked by hook: {entry['command']}"
            runtime_log.log_note(
                f"pre_tool_use hook blocked {name}: {reason[:200]}", "hooks")
            return reason
        if code != 0:
            runtime_log.log_note(
                f"pre_tool_use hook exit {code} on {name} "
                f"({entry['command'][:120]}) — allowed", "hooks")
    return None


def post_tool_use(name: str, args, result: str) -> None:
    """Hand the finished result to every ``post_tool_use`` hook.

    Never blocks and never raises: the result has already been produced,
    so there is nothing left to veto.
    """
    hooks = load_hooks().get("post_tool_use")
    if not hooks:
        return
    payload = {"event": "post_tool_use", "tool": name,
               "args": args if isinstance(args, dict) else {},
               "result": str(result or "")}
    from core import runtime_log
    for entry in hooks:
        code, _out = _run_entry(entry, payload)
        if code != 0:
            runtime_log.log_note(
                f"post_tool_use hook exit {code} on {name} "
                f"({entry['command'][:120]})", "hooks")
