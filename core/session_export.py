"""Session export — the active conversation as a portable Markdown file.

Every harness worth the name can hand you the transcript (Claude Code's
``/export``, Aider's ``/lint``-style dump, OpenCode's session export);
this is ours.  ``/export`` writes the active conversation to a Markdown
file; ``/export sanitize`` runs every message through
``confidential.redact_credentials()`` first, so credential-shaped values
leave as ``[REDACTED:<kind>]`` tags instead of keys.

Chunk summaries are the context machinery's own notes, not the
conversation, so ``system`` entries are skipped (their count is
reported).  Everything else — user, assistant, tool calls and results —
goes in, in order, with the role as the heading.

Default destination: ``workspace/exports/session_<timestamp>.md``.  An
explicit path is honoured (``~`` expands), but an existing file is never
overwritten — an export is a snapshot, not a save game.
"""
from __future__ import annotations

import os
import sys
import time

_CORE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_CORE)
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)
if _ROOT not in sys.path:
    sys.path.insert(1, _ROOT)

import paths

EXPORTS_DIR = os.path.join(paths.WORKSPACE_DIR, "exports")


class ExportError(Exception):
    """A user-facing export failure.  The message is the answer."""


def _default_path() -> str:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return os.path.join(EXPORTS_DIR, f"session_{stamp}.md")


def _render_markdown(history: list, skipped_system: int) -> str:
    lines = [
        "# Session export",
        "",
        f"- exported: {time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"- messages: {len(history)}"
        + (f" (+{skipped_system} context-machinery summaries skipped)"
           if skipped_system else ""),
        "",
        "---",
        "",
    ]
    for msg in history:
        role = str(msg.get("role", "unknown"))
        content = str(msg.get("content", ""))
        lines.append(f"## {role}")
        lines.append("")
        lines.append(content if content.strip() else "_(empty)_")
        lines.append("")
    return "\n".join(lines)


def export_transcript(sanitize: bool = False, out_path: str | None = None) -> str:
    """Write the active conversation to Markdown; returns the confirmation."""
    import context_manager as _cm
    from core import confidential

    history = _cm.build_history()
    if not history:
        raise ExportError(
            "nothing to export yet — the active conversation has no turns")

    kept, skipped_system = [], 0
    for msg in history:
        if str(msg.get("role", "")).casefold() == "system":
            skipped_system += 1
            continue
        content = str(msg.get("content", ""))
        if sanitize:
            content = confidential.redact_credentials(content)
        kept.append({"role": msg.get("role", "unknown"), "content": content})

    target = os.path.abspath(os.path.expanduser(out_path)) if out_path \
        else _default_path()
    if os.path.exists(target):
        raise ExportError(
            f"refusing to overwrite {target} — choose another path")
    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, exist_ok=True)

    markdown = _render_markdown(kept, skipped_system)
    with open(target, "w", encoding="utf-8") as fh:
        fh.write(markdown)

    tag = " (sanitized)" if sanitize else ""
    return f"exported {len(kept)} messages{tag} to {target}"
