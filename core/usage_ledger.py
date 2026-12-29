"""Usage ledger — token accounting behind ``/usage``.

Providers return token counts in every buffered completion
(``usage.prompt_tokens`` / ``completion_tokens`` / ``total_tokens``) and
the runtime used to throw them away.  This module records them, per day,
per model, per mode (chat / agent / delegate), into
``data/usage_ledger.json`` — so ``/usage`` can report what the harness
actually consumed, the way Claude Code's ``/usage`` and Gemini CLI's
token report do.

Streaming responses do not carry a usage block (unless the provider is
asked for ``stream_options.include_usage``, which not all support), so a
streamed completion is recorded with a character-based estimate and
flagged ``estimated`` — never silently mixed in with measured numbers.

The ledger keeps ``MAX_DAYS`` days (oldest pruned on write) — a small,
bounded file, not a second log.
"""
import json
import os
import re
import sys
import threading
import time

_CORE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_CORE)
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)
if _ROOT not in sys.path:
    sys.path.insert(1, _ROOT)

import paths

LEDGER_FILE = os.path.join(paths.DATA_DIR, "usage_ledger.json")

#: How many days of records to keep.
MAX_DAYS = 90

VALID_MODES = ("chat", "agent", "delegate")

_lock = threading.Lock()


def _day_key(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def _load() -> dict:
    try:
        with open(LEDGER_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _prune(data: dict) -> dict:
    days = sorted(k for k in data if re.fullmatch(r"\d{4}-\d{2}-\d{2}", k))
    if len(days) > MAX_DAYS:
        for day in days[:-MAX_DAYS]:
            data.pop(day, None)
    return data


def _save(data: dict) -> None:
    os.makedirs(os.path.dirname(LEDGER_FILE), exist_ok=True)
    tmp = LEDGER_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(_prune(data), fh, indent=1)
    os.replace(tmp, LEDGER_FILE)


def _entry(data: dict, day: str, mode: str, model: str) -> dict:
    day_map = data.setdefault(day, {})
    mode_map = day_map.setdefault(mode, {})
    return mode_map.setdefault(
        model, {"calls": 0, "prompt": 0, "completion": 0,
                "total": 0, "estimated": 0})


def record_usage(provider: str, model: str, mode: str,
                 prompt_tokens: int, completion_tokens: int,
                 total_tokens: int | None, estimated: bool = False) -> None:
    """Append one completion's token counts; never raises.

    ``mode`` is one of ``chat``, ``agent`` or ``delegate`` — anything
    else is recorded under ``chat`` so a caller can never corrupt the
    file with an unexpected label.
    """
    if mode not in VALID_MODES:
        mode = "chat"
    model = f"{provider}/{model}"
    with _lock:
        data = _load()
        entry = _entry(data, _day_key(), mode, model)
        entry["calls"] += 1
        entry["prompt"] += max(0, int(prompt_tokens or 0))
        entry["completion"] += max(0, int(completion_tokens or 0))
        # total: prefer the provider's number; fall back to the sum.
        if total_tokens is not None:
            entry["total"] += max(0, int(total_tokens))
        else:
            entry["total"] += (max(0, int(prompt_tokens or 0)) +
                               max(0, int(completion_tokens or 0)))
        if estimated:
            entry["estimated"] += 1
        try:
            _save(data)
        except OSError:
            pass


def record_from_response(provider: str, model: str, mode: str,
                         raw_json: dict | None,
                         messages_payload, reply_text: str) -> None:
    """Record the usage of one completion, measured or estimated.

    ``raw_json`` is the raw provider JSON (buffered responses carry
    ``usage``); when it is missing (a streamed response), a chars//4
    estimate over the request and the reply is recorded instead and
    flagged ``estimated``.
    """
    usage = None
    if isinstance(raw_json, dict):
        usage = raw_json.get("usage")
    # A provider that sends a non-dict usage field ("junk", a list, null)
    # must not crash accounting — only a dict with counts is measured.
    if isinstance(usage, dict) and usage:
        record_usage(
            provider, model, mode,
            prompt_tokens=usage.get("prompt_tokens", 0) or 0,
            completion_tokens=usage.get("completion_tokens", 0) or 0,
            total_tokens=usage.get("total_tokens"),
            estimated=False,
        )
        return
    # Estimate: characters // 4 over the request payload and the reply.
    try:
        prompt_chars = len(json.dumps(messages_payload, default=str))
    except (TypeError, ValueError):
        prompt_chars = 0
    reply_chars = len(reply_text or "")
    record_usage(
        provider, model, mode,
        prompt_tokens=prompt_chars // 4,
        completion_tokens=reply_chars // 4,
        total_tokens=None,
        estimated=True,
    )


def usage_summary(period: str = "today") -> dict:
    """Aggregated totals for a period: today, 7d, 30d, all.

    Returns ``{"days", "total", "prompt", "completion", "calls",
    "estimated_calls", "per_mode", "per_model"}``.
    """
    period = str(period or "today").casefold()
    with _lock:
        data = _load()
    days = sorted(k for k in data if re.fullmatch(r"\d{4}-\d{2}-\d{2}", k))
    if period in ("today", "day"):
        days = days[-1:]
    elif period in ("week", "7d"):
        days = days[-7:]
    elif period in ("month", "30d"):
        days = days[-30:]
    # "all" and anything else: keep every day.

    summary = {
        "period": period,
        "days": len(days),
        "total": 0, "prompt": 0, "completion": 0,
        "calls": 0, "estimated_calls": 0,
        "per_mode": {}, "per_model": {},
    }
    for day in days:
        for mode, models in (data.get(day) or {}).items():
            mode_tot = summary["per_mode"].setdefault(
                mode, {"total": 0, "calls": 0})
            for model, entry in models.items():
                total = entry.get("total", 0)
                calls = entry.get("calls", 0)
                summary["total"] += total
                summary["prompt"] += entry.get("prompt", 0)
                summary["completion"] += entry.get("completion", 0)
                summary["calls"] += calls
                summary["estimated_calls"] += entry.get("estimated", 0)
                mode_tot["total"] += total
                mode_tot["calls"] += calls
                model_tot = summary["per_model"].setdefault(
                    model, {"total": 0, "calls": 0})
                model_tot["total"] += total
                model_tot["calls"] += calls
    return summary


def _fmt_count(n: int) -> str:
    return f"{n:,}"


def usage_report(period: str = "today") -> str:
    """A human-readable report for ``/usage``."""
    summary = usage_summary(period)
    if summary["calls"] == 0:
        return ("No token usage recorded yet. Usage is counted from "
                "completions made after this feature landed.")
    lines = [
        f"Token usage ({summary['period']}, {summary['days']} day(s) on record):",
        f"  calls:      {_fmt_count(summary['calls'])}"
        + (f"  ({summary['estimated_calls']} estimated — streamed responses)"
           if summary["estimated_calls"] else ""),
        f"  prompt:     {_fmt_count(summary['prompt'])}",
        f"  completion: {_fmt_count(summary['completion'])}",
        f"  total:      {_fmt_count(summary['total'])}",
    ]
    if summary["per_mode"]:
        lines.append("  by mode:")
        for mode, tot in sorted(summary["per_mode"].items()):
            lines.append(f"    {mode:8s} {_fmt_count(tot['total'])} tokens "
                         f"across {tot['calls']} calls")
    if summary["per_model"]:
        lines.append("  by model:")
        for model, tot in sorted(summary["per_model"].items(),
                                  key=lambda kv: -kv[1]["total"]):
            lines.append(f"    {model:44s} {_fmt_count(tot['total'])} "
                         f"({tot['calls']})")
    return "\n".join(lines)
