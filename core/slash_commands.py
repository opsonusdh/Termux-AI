"""Slash-command discovery shared by the terminal and browser.

Execution remains in each interface's existing command loop.  The base
catalogue stays common; terminal-only commands are appended explicitly so
browser-only audio controls are never replaced by an irrelevant command.
"""
from __future__ import annotations


SLASH_COMMANDS = (
    {"name": "agent", "usage": "/agent [auto|task]", "description": "Enter agent mode, optionally with a task.", "aliases": []},
    {"name": "normal", "usage": "/normal", "description": "Return to ordinary conversation.", "aliases": ["chat"]},
    {"name": "session", "usage": "/session [list|new|resume|save|delete|draft]", "description": "Manage the shared session library.", "aliases": []},
    {"name": "autonomous", "usage": "/autonomous [on|off|semi|plan|full|full-trust|status|toggle]", "description": "Change permission mode; plan = read-only (reads run, every mutation refused); full/full-trust disables all checks and output redaction.", "aliases": []},
    {"name": "changethreshold", "usage": "/changethreshold [agent|chat <value>|status]", "description": "Set how many consecutive identical API errors a model tolerates before switching, per mode.", "aliases": []},
    {"name": "speak", "usage": "/speak [true|false|toggle|status]", "description": "Control spoken replies through the shared speech engine.", "aliases": []},
    {"name": "autolisten", "usage": "/autolisten [true|false|toggle|status]", "description": "Control the continuous listen-and-send loop.", "aliases": []},
    {"name": "listen", "usage": "/listen", "description": "Listen once and place the transcript in the composer.", "aliases": []},
    {"name": "setvoice", "usage": "/setvoice [status]", "description": "Inspect or change the configured speech model and voices.", "aliases": []},
    {"name": "uploadcap", "usage": "/uploadcap [size|status]", "description": "Set the maximum size of each remote browser upload.", "aliases": ["cap"]},
    {"name": "histcap", "usage": "/histcap [number|status]", "description": "Set how many entries the CLI history keeps (0 keeps everything).", "aliases": ["hcap"]},
    {"name": "spill", "usage": "/spill [days|status]", "description": "Set how long spilled tool output is kept (0 disables age-based cleanup).", "aliases": []},
    {"name": "notify", "usage": "/notify [true|false|toggle|status]", "description": "Control notifications when attention is needed.", "aliases": []},
    {"name": "expand", "usage": "/expand", "description": "Expand reasoning and working details.", "aliases": ["e", "details on", "view expanded"]},
    {"name": "collapse", "usage": "/collapse", "description": "Collapse reasoning and working details.", "aliases": ["c", "details off", "view collapsed"]},
    {"name": "plugin", "usage": "/plugin [list|status|setup|finish|enable|disable|disconnect]", "description": "Inspect or manage optional integrations.", "aliases": []},
    {"name": "undo", "usage": "/undo [list]", "description": "Restore the file changed by the last structured edit; /undo list shows the recorded edits.", "aliases": []},
    {"name": "usage", "usage": "/usage [today|7d|30d|all]", "description": "Report token usage by mode and model (measured where the provider reports it, estimated for streamed turns).", "aliases": []},
    {"name": "mcp", "usage": "/mcp [list|status|tools|add|remove|enable|disable|connect|disconnect|refresh|oauth]", "description": "Inspect or manage Model Context Protocol servers; oauth starts the OAuth flow for an http server.", "aliases": []},
    {"name": "cron", "usage": "/cron [list|add <id> <minutes> <prompt>|remove <id>|clear]", "description": "Schedule a headless one-shot run (python core -p) through termux-job-scheduler; output lands in logs/cron/job_<id>.log.", "aliases": []},
    {"name": "export", "usage": "/export [sanitize] [path]", "description": "Write the active conversation to a Markdown file (default under workspace/exports/); sanitize redacts credential-shaped values first.", "aliases": []},
    {"name": "help", "usage": "/help", "description": "Show the available slash commands.", "aliases": ["commands"]},
)


TERMINAL_SLASH_COMMANDS = SLASH_COMMANDS + (
    {
        "name": "speaklatest",
        "usage": "/speaklatest",
        "description": "Speak the latest reply: replay it from RAM when cached, or synthesize it on demand.",
        "aliases": [],
    },
)


def completion_commands() -> list[str]:
    """Return completions, including commands implemented only by terminal."""
    words = set()
    for item in TERMINAL_SLASH_COMMANDS:
        words.add(item["name"])
        words.update(alias for alias in item["aliases"] if " " not in alias)
    return sorted(f"/{word}" for word in words)


def public_commands() -> list[dict]:
    """Return JSON-safe copies for API clients."""
    return [dict(item, aliases=list(item["aliases"])) for item in SLASH_COMMANDS]


def command_help() -> str:
    """Render the shared catalogue for browser and API clients."""
    return "\n".join(
        f"{item['usage']} — {item['description']}" for item in SLASH_COMMANDS
    )
