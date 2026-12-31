import os
import json
import sys
import subprocess
from concurrent.futures import ThreadPoolExecutor

# Path bootstrap
_CORE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_CORE)
sys.dont_write_bytecode = True
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)
if _ROOT not in sys.path:
    sys.path.insert(1, _ROOT)

import paths

# Project imports
from core.__main__ import VERSION
from llm_client import ask_ai, ask_agent, get_last_response_metadata
from core.renderer import render_markdown_terminal, GRAY, RESET, RED, YELLOW, GREEN, BLUE, CYAN
from core.input_handler import get_interactive_input
import core.display_state as display_state
import core.runtime_log as runtime_log
import core.ui as ui
import core.app_config as app_config
from core import permissions
import core.speech as speech
import core.notifier as notifier
from core.tools import *
import context_manager as _cm
from core.plugin_manager import plugin_manager

# The WhatsApp manager is a flat module that only imports when the Termux-WP
# checkout is present.  ``from tools import *`` above binds the name only when
# that import succeeded, so relying on it left this name undefined on a
# device without Termux-WP — and the startup path below turned that into a
# NameError instead of a message.
try:
    from whatsapp_manager import whatsapp_manager
except (ImportError, FileNotFoundError):
    whatsapp_manager = None

# Session memory
try:
    from core.session_memory import (
        list_sessions,
        resume_session,
        delete_session,
        finalize_session,
        get_session_draft,
        archive_current_draft,
    )
except Exception:
    list_sessions = resume_session = delete_session = finalize_session = get_session_draft = None
    archive_current_draft = None

# Config
BASE_DIR    = _ROOT
CONFIG_PATH = paths.CONFIG_FILE
# The canonical default set lives in core/app_config.py.  Three modules used
# to carry their own copy of it and they drifted — the copies in
# core/tools.py and core/permissions.py never learned about the "notify"
# flag, so a config.json they created was missing a key this interface
# expected.
DEFAULT_CONFIG = dict(app_config.DEFAULT_CONFIG)
os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
if not os.path.exists(CONFIG_PATH):
    with open(CONFIG_PATH, "w") as f:
        json.dump(DEFAULT_CONFIG, f, indent=4)
        
try:
    with open(CONFIG_PATH, "r") as f:
        config = json.load(f)
except:
    config = DEFAULT_CONFIG

# Ensure all required config keys exist
for key, value in DEFAULT_CONFIG.items():
    if key not in config:
        config[key] = value

# The STT checkout location comes from config.json.  A hardcoded default used
# to be re-applied further down this module, which silently ignored whatever
# the user had configured — the setting looked editable but did nothing.
STT_PATH = os.path.expanduser(config["stt_path"])
if STT_PATH not in sys.path:
    sys.path.insert(0, STT_PATH)


class _TerminalStreamer:
    """Render streamed deltas without showing the final answer twice."""

    def __init__(self, header: str, voice: bool = False):
        self.header = header
        self.voice = voice
        self.streamed = False
        self._reasoning_open = False
        self._route = ""
        self._reasoning_expanded = True
        self._reasoning_words = 0
        self._reasoning_dirty = False
        self._content_parts: list[str] = []
        self._working_parts: list[str] = []

    def _close_reasoning(self) -> None:
        if self._reasoning_open:
            if self._reasoning_expanded:
                if self._reasoning_dirty:
                    print()
                    self._reasoning_dirty = False
            else:
                print(
                    f"{GRAY}[reasoning details collapsed: {self._reasoning_words} words] "
                    f"Press Ctrl+O to expand.{RESET}"
                )
            print(f"{GRAY}[End reasoning]{RESET}\n")
            self._reasoning_open = False

    def _flush_working_trace(self) -> None:
        """Show narration as soon as a tool call establishes its role."""
        text = "".join(self._content_parts).strip()
        self._content_parts.clear()
        if not text:
            return
        intermediate_print(text, voice=self.voice)
        self._working_parts.append(text)

    def _is_only_working_trace(self, reply: str) -> bool:
        """Whether printing *reply* would repeat narration already shown."""
        return (
            not self._content_parts
            and bool(self._working_parts)
            and (reply or "").strip() == "\n\n".join(self._working_parts)
        )

    def __call__(self, kind: str, text: str) -> None:
        if not text:
            return
        if kind == "reasoning_route":
            if self._reasoning_open and text != self._route:
                self._close_reasoning()
            self._route = text
            return
        if kind == "reasoning":
            if not self._reasoning_open:
                route = f" | {self._route}" if self._route else ""
                print(f"\n{GRAY}[Reasoning{route}]{RESET}")
                self._reasoning_open = True
                self._reasoning_expanded = display_state.is_expanded()
                self._reasoning_words = 0
                self._reasoning_dirty = False
            if self._reasoning_expanded:
                sys.stdout.write(f"{GRAY}{text}{RESET}")
                sys.stdout.flush()
                self._reasoning_dirty = not text.endswith("\n")
            else:
                self._reasoning_words += len(text.split())
        elif kind == "tool_call":
            self._close_reasoning()
            self._flush_working_trace()
        elif kind == "content":
            self._close_reasoning()
            self.streamed = True
            self._content_parts.append(text)

    def finish(self, show_pending: bool = True) -> None:
        """Close live blocks, optionally showing a partial interrupted reply."""
        self._close_reasoning()
        text = "".join(self._content_parts).strip()
        self._content_parts.clear()
        if show_pending and text:
            print(f"\n{self.header}")
            print(render_markdown_terminal(text))


def _finish_streamed_reply(streamer: _TerminalStreamer, header: str, reply: str) -> bool:
    """Print the reply once; return whether narration already emitted it."""
    narration_only = streamer._is_only_working_trace(reply)
    streamer.finish(show_pending=False)
    if narration_only:
        return True
    print(f"\n{header}")
    print(render_markdown_terminal(reply))
    return False


def _send_notification(title: str, message: str) -> None:
    """Send a system notification using termux-notification.

    Routed through ``core.notifier`` so that the ``notify`` flag in
    config.json is honoured in exactly one place: the same flag that decides
    whether the runtime pings the user for a permission request or a question
    decides this one too.  A missing Termux:API package is not an error —
    the notification is simply skipped.
    """
    notifier.push(title, message)


def _update_config(**kwargs) -> dict:
    """Merge kwargs into config.json with a fresh read right before writing.

    display_state.py (Ctrl+O / /expand / /collapse) persists to this same
    file independently and can run mid-session — e.g. while a message is
    still being composed, before this loop's next top-of-loop reload. Reading
    fresh here (instead of writing back whatever this module's `config` var
    last held) avoids clobbering a show_details change that landed after
    `config` was last loaded but before this write.
    """
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = dict(config)
    data.update(kwargs)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4)
    os.replace(tmp, CONFIG_PATH)
    return data


def _autonomous_level_of(value) -> str:
    """Normalize a config value through the gate's single level mapping."""
    return permissions.normalize_autonomous_level(value)


def _autonomous_next_level(current: str) -> str:
    """Cycle off -> semi -> full -> plan -> off; full-trust is explicit-only."""
    return {
        "off": "semi",
        "semi": "full",
        "full": "plan",
        "plan": "off",
        "full-trust": "off",
    }.get(current, "semi")


def _autonomous_config_value(level: str):
    """The config.json value that selects *level*."""
    return {
        "full-trust": "full-trust",
        "full": True,
        "semi": "semi",
        "plan": "plan",
        "off": False,
    }[level]


def _autonomous_status_str(config: dict) -> str:
    """The human-readable autonomy level for status output."""
    level = _autonomous_level_of(config.get("autonomous", False))
    if level == "full-trust":
        return "FULL-TRUST (permission gate and output redaction disabled)"
    if level == "full":
        return ("AUTONOMOUS (permission gate bypassed; "
                "confidential files refused)")
    if level == "semi":
        return ("SEMI-AUTONOMOUS (routine actions auto-approved; "
                "confidential/credential operations stop and ask)")
    if level == "plan":
        return ("PLAN (read-only) — reads run freely; every mutation is "
                "refused without asking")
    return "NON-AUTONOMOUS (permission layer active)"


def _read_config() -> dict:
    """The stored configuration, read fresh from disk.

    The module-level ``config`` is a snapshot taken at import time.  The
    notifier reads ``config.json`` at every prompt, so a status command has
    to read the same file — otherwise the two can disagree (e.g. the flag was
    edited by hand while the session was running) and the command reports a
    state the runtime is not actually in.
    """
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = dict(config)
    return data


def _handle_history_limit_command(command: str) -> bool:
    """Handle /histcap (alias /hcap); return whether it was consumed."""
    from core import input_handler
    word = str(command or "").strip().casefold()
    if not (word == "/histcap" or word.startswith("/histcap ")
            or word == "/hcap" or word.startswith("/hcap ")):
        return False
    argument = command.strip().split(" ", 1)[1] if " " in command.strip() else ""
    _stored, message = input_handler.apply_history_limit_command(argument)
    print(ui.notice("ok", message))
    return True


def _handle_undo_command(command: str) -> bool:
    """Handle /undo [list]; return whether it was consumed.

    /undo restores the file changed by the last structured edit
    (write_file / find_replace) to its pre-edit state.  /undo list shows
    the recorded edits without changing anything.
    """
    word = str(command or "").strip().casefold()
    if not (word == "/undo" or word.startswith("/undo ")):
        return False
    from core import edit_history
    argument = command.strip().partition(" ")[2].strip().casefold()
    if argument in ("list", "ls", "history"):
        print(ui.notice("ok", edit_history.list_edits()))
    elif argument:
        print(ui.notice("warn", "Usage: /undo (restore last edit) or /undo list"))
    else:
        message = edit_history.undo()
        kind = "warn" if message.startswith("[ERROR]") else "ok"
        print(ui.notice(kind, message))
    return True


def _handle_usage_command(command: str) -> bool:
    """Handle /usage [today|7d|30d|all]; return whether it was consumed."""
    word = str(command or "").strip().casefold()
    if not (word == "/usage" or word.startswith("/usage ")):
        return False
    from core.usage_ledger import usage_report
    argument = command.strip().partition(" ")[2].strip().casefold()
    if argument and argument not in ("today", "day", "7d", "week",
                                     "30d", "month", "all"):
        print(ui.notice("warn",
                        "Usage: /usage [today|7d|30d|all]"))
        return True
    print(ui.notice("ok", usage_report(argument or "today")))
    return True


def _handle_cron_command(command: str) -> bool:
    """Handle /cron [list|add|remove|clear]; return whether it was consumed.

    Delegates to ``core/cron.py``, which wraps ``termux-job-scheduler``;
    each job is a headless one-shot run whose output lands in
    ``logs/cron/job_<id>.log``.
    """
    word = str(command or "").strip().casefold()
    if not (word == "/cron" or word.startswith("/cron ")):
        return False
    from core import cron
    argument = command.strip().partition(" ")[2].strip()
    head, _sep, rest = argument.partition(" ")
    head = head.casefold()
    usage = ("Usage: /cron list | /cron add <job-id> <minutes> <prompt> | "
             "/cron remove <job-id> | /cron clear")
    try:
        if not head or head in ("list", "ls", "status"):
            print(ui.notice("ok", cron.list_jobs()))
        elif head == "add" or head == "schedule":
            parts = rest.split(" ", 2)
            if len(parts) < 3:
                print(ui.notice("warn", usage))
            else:
                print(ui.notice("ok",
                                cron.add_job(parts[0], parts[1], parts[2])))
        elif head in ("remove", "rm", "cancel", "delete"):
            if not rest.strip():
                print(ui.notice("warn", usage))
            else:
                print(ui.notice("ok", cron.remove_job(rest.strip())))
        elif head in ("clear", "cancel-all", "cancelall"):
            print(ui.notice("ok", cron.clear_all()))
        else:
            print(ui.notice("warn", usage))
    except cron.CronError as exc:
        print(ui.notice("warn", str(exc)))
    return True


def _handle_export_command(command: str) -> bool:
    """Handle /export [sanitize] [path]; return whether it was consumed."""
    word = str(command or "").strip().casefold()
    if not (word == "/export" or word.startswith("/export ")):
        return False
    from core import session_export
    argument = command.strip().partition(" ")[2].strip()
    tokens = argument.split(" ")
    sanitize = False
    path_parts = []
    for token in tokens:
        if token.casefold() == "sanitize":
            sanitize = True
        elif token:
            path_parts.append(token)
    out_path = " ".join(path_parts) or None
    try:
        message = session_export.export_transcript(sanitize=sanitize,
                                                   out_path=out_path)
    except session_export.ExportError as exc:
        print(ui.notice("warn", str(exc)))
        return True
    kind = "warn" if message.startswith("[ERROR]") else "ok"
    print(ui.notice(kind, message))
    return True


def _handle_spill_retention_command(command: str) -> bool:
    """Handle /spill; return whether it was consumed."""
    word = str(command or "").strip().casefold()
    if not (word == "/spill" or word.startswith("/spill ")):
        return False
    try:
        _stored, message = app_config.configure_spill_retention(
            command.strip().partition(" ")[2]
        )
        print(ui.notice("ok", message))
    except ValueError as exc:
        print(ui.notice("warn", str(exc)))
    return True


def _handle_change_threshold_command(command: str) -> bool:
    """Handle /changethreshold; return whether it was consumed.

    Mirrors the browser command in ``web/commands.py`` so the threshold is
    settable from the terminal chat as well: ``/changethreshold agent 10``,
    ``/changethreshold chat 3``, ``/changethreshold status``.
    """
    word = str(command or "").strip().casefold()
    if not (word == "/changethreshold" or word.startswith("/changethreshold ")):
        return False
    argument = command.strip().partition(" ")[2]
    parts = argument.split()
    usage = "Usage: /changethreshold <agent|chat> <value> or /changethreshold status"
    if not parts or parts[0].casefold() == "status":
        if len(parts) > 1:
            print(ui.notice("warn", usage))
            return True
        current = app_config.load_config()
        print(ui.notice("ok", (
            f"chat failure threshold: {current.get('chat_failure_threshold', 2)}, "
            f"agent failure threshold: {current.get('agent_failure_threshold', 10)}."
        )))
        return True
    if len(parts) != 2:
        print(ui.notice("warn", usage))
        return True
    mode, value = parts[0].casefold(), parts[1]
    if mode not in {"agent", "chat"}:
        print(ui.notice("warn", "Mode must be 'agent' or 'chat'"))
        return True
    if value.casefold() == "status":
        current = app_config.load_config()
        print(ui.notice("ok", f"{mode} failure threshold: {current.get(f'{mode}_failure_threshold')}."))
        return True
    try:
        ivalue = int(value)
    except ValueError:
        print(ui.notice("warn", "Threshold must be a whole number"))
        return True
    if ivalue < 1:
        print(ui.notice("warn", "Threshold must be at least 1"))
        return True
    key = f"{mode}_failure_threshold"
    app_config.save_config(**{key: ivalue})
    print(ui.notice("ok", f"{mode} failure threshold is now {ivalue}."))
    return True


def _handle_notify_command(command_low: str) -> bool:
    """Handle a ``/notify`` command.  Returns True when it was consumed.

    The command used to switch the flag silently — no output at all, so
    "/notify true" looked like it had been ignored.  It now confirms what it
    did, reports the current state on request, and proves the plumbing works
    by sending one test notification when notifications are switched on.
    """
    global config

    if command_low in ("/notify true", "/notify on", "/notify enable",
                       "notify true", "notify on"):
        config = _update_config(notify=True)
        print(ui.notice("ok", "Notifications: ON — you will be pinged when "
                              "the AI needs your permission, a confirmation "
                              "or an answer."))
        _send_notification("Termux-AI: Notifications enabled",
                           "Notifications are on. The AI will ping you when "
                           "it needs a permission, a confirmation or an "
                           "answer.")
        return True

    if command_low in ("/notify false", "/notify off", "/notify disable",
                       "notify false", "notify off"):
        config = _update_config(notify=False)
        print(ui.notice("muted", "Notifications: OFF — the AI will no "
                                "longer ping you while it waits."))
        return True

    if command_low in ("/notify toggle", "notify toggle"):
        # Read the current value from disk, not from the import-time
        # snapshot, so the toggle reflects what is really in force.
        new_state = not bool(_read_config().get("notify", True))
        config = _update_config(notify=new_state)
        if new_state:
            print(ui.notice("ok", "Notifications: ON — you will be pinged "
                                  "when the AI needs your permission, a "
                                  "confirmation or an answer."))
            _send_notification("Termux-AI: Notifications enabled",
                               "Notifications are on. The AI will ping you "
                               "when it needs a permission, a confirmation or "
                               "an answer.")
        else:
            print(ui.notice("muted", "Notifications: OFF — the AI will no "
                                    "longer ping you while it waits."))
        return True

    if command_low in ("/notify", "/notify status", "notify",
                       "notify status"):
        on = bool(_read_config().get("notify", True))
        print(ui.notice("ok" if on else "muted",
                        f"Notifications: {'ON' if on else 'OFF'}"))
        if on:
            print(ui.hint("A notification is pushed when the AI waits for "
                          "a permission, a confirmation or an answer."))
        return True

    # A "/notify ..." with an argument that is not one of the four known
    # ones is still a notify command — a typo.  Consume it and show the
    # usage instead of letting it fall through to the model as a chat
    # message, which is what every unrecognised slash command does.
    if command_low.startswith("/notify ") or command_low.startswith("notify "):
        print(ui.notice("warn", "Usage: /notify [true|false|toggle|status]"))
        return True

    return False


def _handle_autolisten_command(command_low: str) -> bool:
    """Handle an ``/autolisten`` command.  Returns True when it was consumed.

    Autolisten is the microphone loop — listen, transcribe, send — the
    behaviour ``tts_enabled`` used to provide on the input side.  It is
    independent of ``/speak`` (spoken output) and of ``/listen`` (a
    one-shot capture that needs no config flag at all).
    """
    global config

    if command_low in ("/autolisten true", "/autolisten on", "/autolisten enable",
                       "autolisten true", "autolisten on"):
        config = _update_config(autolisten=True)
        print(ui.notice("ok", "Autolisten: ON — the AI listens and sends "
                              "automatically. /listen still works for a "
                              "one-shot capture you can edit first."))
        return True

    if command_low in ("/autolisten false", "/autolisten off", "/autolisten disable",
                       "autolisten false", "autolisten off"):
        config = _update_config(autolisten=False)
        print(ui.notice("muted", "Autolisten: OFF — type normally, or use "
                                 "/listen for a one-shot capture you can "
                                 "edit before sending."))
        return True

    if command_low in ("/autolisten toggle", "autolisten toggle"):
        # Read the current value from disk, not from the import-time
        # snapshot, so the toggle reflects what is really in force.
        new_state = not bool(_read_config().get("autolisten", False))
        config = _update_config(autolisten=new_state)
        print(ui.notice("ok" if new_state else "muted",
                        f"Autolisten: {'ON' if new_state else 'OFF'}"))
        return True

    if command_low in ("/autolisten", "/autolisten status", "autolisten",
                       "autolisten status"):
        on = bool(_read_config().get("autolisten", False))
        print(ui.notice("ok" if on else "muted",
                        f"Autolisten: {'ON' if on else 'OFF'}"))
        if on:
            print(ui.hint("The AI listens and sends automatically; Ctrl+C "
                          "at the prompt turns it off."))
        return True

    # An "/autolisten ..." with an argument that is not one of the known
    # ones is still an autolisten command — a typo.  Consume it and show
    # the usage instead of letting it fall through to the model.
    if command_low.startswith("/autolisten ") or command_low.startswith("autolisten "):
        print(ui.notice("warn", "Usage: /autolisten [true|false|toggle|status]"))
        return True

    return False


def _handle_setvoice_command(command_low: str) -> bool:
    """Choose a registered speech model, its voice, and the Edge voice."""
    global config

    if command_low == "/setvoice status":
        settings = speech.get_speech_settings(_read_config())
        if settings["mode"] == "edge-tts":
            print(ui.notice(
                "info", "Default speech: edge-tts only (cloud speech disabled)"))
        else:
            print(ui.notice(
                "info",
                f"Default speech: {settings['preferred_id'] or 'edge-tts only'} "
                "(registered model fallback enabled)",
            ))
        if settings["preferred"] is not None:
            label = "Cloud model" if settings["mode"] == "auto" \
                else "Cloud model (when enabled)"
            print(ui.notice("info", f"{label}: {settings['preferred_id']}"))
            print(ui.notice(
                "info", f"Model voice: {settings['preferred_voice']}"))
        if settings["preferred_missing"]:
            print(ui.notice(
                "warn",
                f"Saved model is not registered: {settings['requested_model']}; "
                "using the registry order instead.",
            ))
        print(ui.notice("info", f"edge-tts voice: {settings['edge_voice']}"))
        if settings["mode"] == "auto" and len(settings["routes"]) > 1:
            order = " -> ".join(
                speech.speech_model_id(slot) for slot, _ in settings["routes"])
            print(ui.hint(f"Cloud fallback order: {order} -> edge-tts"))
        return True

    if command_low.startswith("/setvoice "):
        print(ui.notice("warn", "Usage: /setvoice [status]"))
        return True
    if command_low != "/setvoice":
        return False

    current = _read_config()
    settings = speech.get_speech_settings(current)
    entries = speech.speech_models()
    edge_option = len(entries) + 1
    current_option = edge_option
    if settings["mode"] == "auto" and settings["preferred"] in entries:
        current_option = entries.index(settings["preferred"]) + 1
    default_choice = str(current_option)

    print(ui.notice(
        "info",
        "Choose a speech model and its voice. Other registered models are "
        "fallbacks; edge-tts is the final fallback. Enter keeps the current value.",
    ))
    previous_provider = None
    for index, slot in enumerate(entries, 1):
        provider = slot["provider_id"]
        if provider != previous_provider:
            print(ui.hint(f"{provider}:"))
            previous_provider = provider
        label = str(slot.get("label") or slot["name"])
        print(ui.hint(f"  {index} = {label} ({slot['name']})"))
        voices = ", ".join(str(voice) for voice in slot.get("voices", ()))
        if voices:
            print(ui.hint(f"     voices: {voices}"))
    print(ui.hint(
        f"{edge_option} = edge-tts only; never use cloud speech"))

    try:
        selected = None
        while selected is None:
            answer = get_interactive_input(
                f"Speech model [{default_choice}]: ", prefill=default_choice)
            selected = speech.resolve_model_choice(
                answer or default_choice, entries)
            if selected is None:
                print(ui.notice(
                    "warn",
                    f"Choose 1-{edge_option}, a listed model, or edge-tts."))

        voice_map = dict(settings["voices"])
        selected_route = settings["preferred_id"]
        selected_voice = ""
        if selected != "edge-tts":
            selected_route = speech.speech_model_id(selected)
            voice_config = dict(current)
            voice_config["speech_model"] = selected_route
            voice_config["speech_voices"] = voice_map
            selected_voice = speech.get_speech_settings(
                voice_config)["preferred_voice"]
            selected_voice = selected_voice or str(
                selected.get("default_voice") or "")
            while True:
                answer = get_interactive_input(
                    f"{selected['name']} voice [{selected_voice}]: ",
                    prefill=selected_voice,
                )
                voice = speech.resolve_voice_choice(
                    answer, selected, selected_voice)
                if voice is not None:
                    selected_voice = voice
                    break
                print(ui.notice(
                    "warn", "Choose a listed voice or its menu number."))
            voice_map[selected_route] = selected_voice

        edge = get_interactive_input(
            f"edge-tts voice [{settings['edge_voice']}]: ",
            prefill=settings["edge_voice"],
        )
    except (EOFError, KeyboardInterrupt):
        print(ui.notice("muted", "Voice selection cancelled; settings unchanged."))
        return True

    edge = edge.strip() or settings["edge_voice"]
    provider = "edge-tts" if selected == "edge-tts" else "auto"
    config = _update_config(
        speech_provider=provider,
        speech_model=selected_route,
        speech_voices=voice_map,
        edge_tts_voice=edge,
    )
    if selected == "edge-tts":
        detail = f"default: edge-tts only; edge-tts voice: {edge}"
    else:
        detail = (
            f"default: {selected_route}; model voice: {selected_voice}; "
            f"edge-tts fallback: {edge}"
        )
    print(ui.notice("ok", f"Voices saved — {detail}."))
    return True


# The newest completed assistant reply, kept for on-demand /speaklatest
# synthesis when it was never spoken (or the RAM cache holds an older one).
_LATEST_REPLY_TEXT = ""


def _remember_latest_reply(reply: str) -> None:
    """Keep the newest completed reply text for /speaklatest."""
    global _LATEST_REPLY_TEXT
    text = str(reply or "").strip()
    if text:
        _LATEST_REPLY_TEXT = text


def _handle_speaklatest_command(command_low: str) -> bool:
    """Speak the latest assistant reply: replay RAM audio or synthesize it.

    Works regardless of the ``/speak`` switch.  When the RAM cache holds the
    audio of exactly the latest reply, it is replayed without synthesis or
    network.  Otherwise — nothing was ever spoken, speak was off, or the
    cache is an older reply — the latest reply text is synthesized through
    the normal cloud/Edge rotation, played, and kept in RAM so the next
    /speaklatest replays it without another request.
    """
    if command_low.startswith("/speaklatest "):
        print(ui.notice("warn", "Usage: /speaklatest"))
        return True
    if command_low != "/speaklatest":
        return False

    if not HAS_MPV:
        print(ui.notice(
            "warn", "MPV is unavailable, so audio cannot be played."))
        return True

    latest_text = _LATEST_REPLY_TEXT.strip()
    spoken_text = speech.latest_spoken_text().strip()
    if speech.has_latest_speech() and (
            not latest_text or spoken_text == latest_text):
        try:
            result = speech.replay_latest_speech()
        except KeyboardInterrupt:
            print(ui.notice("muted", "Replay interrupted; the cached reply is kept."))
            return True
        if not result.played:
            print(ui.notice(
                "warn", result.detail or "Cached audio could not be replayed."))
        return True

    if not latest_text:
        print(ui.notice(
            "warn",
            "Nothing has been spoken yet and no reply is available "
            "to synthesize in this session."))
        return True

    print(ui.notice("info", "Synthesizing the latest reply…"))
    status = speak(latest_text, block=True)
    if status != "OK":
        print(ui.notice(
            "muted" if status == "Interrupted" else "warn",
            f"Speaking the latest reply did not finish: {status}"))
    return True


def _handle_speak_command(command_low: str) -> bool:
    """Handle a ``/speak`` command.  Returns True when it was consumed.

    Stores under the historical ``tts_enabled`` config key — the same key
    the reply pipeline and the permission gate already read — so spoken
    replies, speech-formatted answers and the spoken permission alerts
    all follow this one switch.  Independent of ``/autolisten``.

    Slash forms only: bare ``speak ...`` is ordinary chat language
    ("speak hindi with me"), unlike the command-like "autolisten".
    """
    global config

    if command_low in ("/speak true", "/speak on", "/speak enable"):
        config = _update_config(tts_enabled=True)
        print(ui.notice("ok", "Speak: ON — replies are read aloud."))
        if not HAS_TTS:
            print(ui.notice("warn", "edge-tts or mpv is missing, so nothing "
                                    "will actually sound — install them "
                                    "(see README) to hear it."))
        return True

    if command_low in ("/speak false", "/speak off", "/speak disable"):
        config = _update_config(tts_enabled=False)
        print(ui.notice("muted", "Speak: OFF — replies stay on screen."))
        return True

    if command_low in ("/speak toggle",):
        # Read the current value from disk, not from the import-time
        # snapshot, so the toggle reflects what is really in force.
        new_state = not bool(_read_config().get("tts_enabled", False))
        config = _update_config(tts_enabled=new_state)
        print(ui.notice("ok" if new_state else "muted",
                        f"Speak: {'ON' if new_state else 'OFF'}"))
        return True

    if command_low in ("/speak", "/speak status"):
        on = bool(_read_config().get("tts_enabled", False))
        print(ui.notice("ok" if on else "muted",
                        f"Speak: {'ON' if on else 'OFF'}"))
        return True

    # A "/speak ..." with an argument that is not one of the known ones is
    # still a speak command — a typo.  Consume it and show the usage.
    if command_low.startswith("/speak "):
        print(ui.notice("warn", "Usage: /speak [true|false|toggle|status]"))
        return True

    return False


# Notices emitted by the STT module while it is imported.  Collected rather
# than printed inline; see the comment inside the try block below.
STT_IMPORT_NOTICES: list[str] = []

try:
    # Importing the STT module prints its own notices (missing optional
    # dependencies, VAD fallbacks).  Those are dependency chatter rather than
    # interface output, so they are captured here and shown once — grouped
    # with the rest of the startup information — instead of scattering over
    # the banner.
    import contextlib
    import io

    _stt_stdout = io.StringIO()
    with contextlib.redirect_stdout(_stt_stdout):
        from main import listen

    STT_IMPORT_NOTICES = [
        line for line in _stt_stdout.getvalue().splitlines() if line.strip()
    ]

    # Only the microphone is needed here: /listen and /autolisten work
    # without a speaker stack, and /speak works without a microphone —
    # the two directions are independent, so their dependencies are too.
    HAS_STT = True

except Exception:
    HAS_STT = False

# Spoken output needs edge-tts and mpv, not the microphone.  Kept as its
# own flag so /speak is judged on its own dependencies.
HAS_TTS = False
HAS_MPV = False
try:
    check_tts = "where edge-tts" if sys.platform == "win32" else "which edge-tts"
    check_mpv = "where mpv" if sys.platform == "win32" else "which mpv"
    HAS_MPV = (
        subprocess.run(check_mpv, shell=True, capture_output=True).returncode == 0
    )
    HAS_TTS = HAS_MPV and (
        subprocess.run(check_tts, shell=True, capture_output=True).returncode == 0
    )
except Exception:
    HAS_TTS = False
    HAS_MPV = False

# Start sys diagnosis in background immediately (after HAS_STT so the
# diagnosis helpers are defined).
#
# The probe runs *quietly*.  It runs on a background thread while the chat
# prompt is already on screen, and the platform wrappers behind it print an
# "[EXECUTING] …" / "[OUT] …" trace.  That trace used to land in the middle
# of the user's prompt — and in the raw-mode fallback input path it even
# staircased across the screen, because a bare "\n" no longer returns the
# cursor to column 0.  The data itself still reaches the model as a system
# message (_get_diag_history), so nothing is lost by keeping the probe mute.
_diag_executor = ThreadPoolExecutor(max_workers=1)
_diag_future   = None


def _start_background_diagnosis():
    """Launch the one-shot environment diagnosis exactly once, on demand."""
    global _diag_future
    if _diag_future is None:
        _diag_future = _diag_executor.submit(run_background_diagnosis)
    return _diag_future


def _get_diag_history():
    """Return a one-shot system message with diagnosis data, or None."""
    try:
        # None until chat_loop() started the probe - imports must not.
        if _diag_future is not None and _diag_future.done():
            result = _diag_future.result()
            if result:
                return {
                    "role": "system",
                    "content": (
                        "Here is background diagnostic data collected from the environment:\n"
                        f"{json.dumps(result, indent=2)}\n"
                        "Check if anything is genuinely concerning and inform the user. "
                        "If everything looks normal, say nothing about it."
                    )
                }
    except Exception:
        pass
    return None

# Shared display state is owned by display_state.py and toggled by
# input_handler.py so the shortcut is attached to the real PromptSession.
display_state.configure(CONFIG_PATH)


def _format_session_time(value: str) -> str:
    """A compact, readable timestamp for the session list.

    The stored timestamps are ISO strings with microseconds; the list only
    needs "2026-11-03 14:32".
    """
    if not value:
        return ""
    text = str(value).replace("T", " ")
    if "." in text:
        text = text.split(".", 1)[0]
    return text.strip()


def _render_session_list(sessions: list) -> None:
    """Pretty-print the saved sessions.

    The old version printed the raw Python list — a wall of dict repr that
    says nothing at a glance and wraps badly on a phone.  This is the same
    terminal chrome the rest of the interface uses: a heading, one aligned
    block per session, and the summary underneath it.
    """
    if not sessions:
        print(ui.banner("Sessions", "none saved yet"))
        print(ui.hint("Nothing saved yet — '/session save' writes the current "
                      "session here, '/session new' closes the current one."))
        print()
        return

    print(ui.banner("Sessions", f"{len(sessions)} saved"))

    for session in sessions:
        if not isinstance(session, dict):
            continue
        session_id = str(session.get("session_id", "") or "(unnamed)")
        started = _format_session_time(session.get("started", "")) or "—"
        ended = _format_session_time(session.get("ended", "")) or "in progress"
        steps = session.get("step_count", 0)
        tokens = session.get("token_estimate", 0)

        print(f"  {CYAN}{session_id}{RESET}")
        rows = [
            ("started", started),
            ("ended", ended),
            ("steps", f"{steps}"),
            ("tokens", f"~{tokens:,}"),
        ]
        for line in ui.key_value_rows(rows, key_width=7, indent=4, tone="muted"):
            print(line)

        summary = str(session.get("summary", "") or "").strip()
        if summary:
            summary = ui.clip(summary, max(40, ui.term_width() - 6))
            for line in ui.wrap(summary, ui.term_width() - 6, "    "):
                print(f"{GRAY}{line}{RESET}")
        print()


def _render_session_detail(label: str, text: str, route: str = "") -> None:
    """Replay one saved reasoning/trace block without logging it as new work."""
    text = str(text or "").strip()
    if not text:
        return
    suffix = f" | {route}" if route else ""
    print(f"\n{GRAY}[{label}{suffix}]{RESET}")
    if display_state.is_expanded():
        print(text)
    else:
        print(f"{GRAY}[{label.lower()} collapsed: {len(text.split())} words] "
              f"Press Ctrl+O to expand.{RESET}")
    print(f"{GRAY}[End {label.lower()}]{RESET}\n")


def _render_session_activity(session: dict) -> None:
    """Show the useful parts of records that predate full message storage."""
    print(ui.heading("Saved session activity", "info"))
    print(ui.hint("No full message transcript was saved."))
    summary = str(session.get("summary") or "").strip()
    if summary:
        print(render_markdown_terminal(f"**Summary:** {summary}"))
    shown = False
    for step in session.get("steps") or []:
        if not isinstance(step, dict):
            continue
        content = str(step.get("content") or "").strip()
        if content:
            kind = str(step.get("type") or "note").replace("_", " ")
            print(render_markdown_terminal(f"- **{kind}:** {content}"))
            shown = True
        metadata = step.get("metadata")
        if isinstance(metadata, dict):
            preview = str(metadata.get("assistant_preview") or "").strip()
            if preview:
                print(render_markdown_terminal(f"  - Reply preview: {preview}"))
                shown = True
    if not summary and not shown:
        print(ui.hint("This session has no readable transcript or activity."))


def _render_session_transcript(session: dict) -> None:
    """Print a saved session in the same back-and-forth shape as live chat."""
    messages = session.get("messages")
    if not isinstance(messages, list) and isinstance(session.get("web"), dict):
        messages = session["web"].get("messages")
    if not isinstance(messages, list) or not messages:
        _render_session_activity(session)
        return

    agent_mode = session.get("mode") == "agent"
    thinking = "Agent Thinking" if agent_mode else "Thinking"
    ai_label = "Agent AI" if agent_mode else "AI"
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        content = str(message.get("content") or "").strip()
        if not content and message.get("attachments"):
            content = "[Attachment]"
        if role == "status":
            if content:
                print(ui.notice("muted", content))
            continue
        if role not in {"user", "assistant"}:
            continue
        if role == "user":
            if content:
                print(f"\n{ui.prompt('YOU')}{render_markdown_terminal(content)}")
            continue

        display_only = message.get("display_only") is True
        if not display_only:
            print(ui.notice("info", thinking))
            reasoning = str(message.get("reasoning") or "").strip()
            details = message.get("reasoning_details")
            if not reasoning and isinstance(details, list):
                reasoning = "\n".join(
                    str(item.get("text") if isinstance(item, dict) else item)
                    for item in details if item
                ).strip()
            elif not reasoning and details:
                reasoning = str(details).strip()
            route = "/".join(str(message.get(key) or "").strip()
                             for key in ("provider", "model")
                             if str(message.get(key) or "").strip())
            _render_session_detail("Reasoning", reasoning, route)
            _render_session_detail("Working trace", message.get("working_trace"))
            for event in message.get("working_events") or []:
                if not isinstance(event, dict):
                    continue
                name = str(event.get("name") or "").strip()
                if not name:
                    continue
                summary = str(event.get("summary") or "").strip()
                print(f"\n{CYAN}[TOOL: {name}]{RESET}"
                      + (f" {summary}" if summary else ""))
                output = str(event.get("output") or "")
                if output:
                    print(f"{GRAY}[OUTPUT]{RESET}")
                    print(output)
                done = event.get("complete") is not False
                color = GREEN if done else YELLOW
                print(f"{color}[TOOL {'DONE' if done else 'INCOMPLETE'}]{RESET}")
        if content:
            print(f"\n{ui.prompt(ai_label)}{render_markdown_terminal(content)}")


def _reset_conversation_context(history: list, agent_history: list) -> dict:
    """Wipe the conversation context — and nothing else.

    This is the "/clear" of Termux-AI: the chat history, the agent history
    and the chunk context the model is fed go away, so the next message
    starts from a blank slate.

    What is deliberately *not* touched: the mode (agent or chat), the
    preferences in config.json, the display state, the plugins and the
    terminal chrome.  The mode is not even a parameter here, so it cannot
    be reset by accident.
    """
    report = {
        "history": len(history),
        "agent_history": len(agent_history),
    }
    history.clear()
    agent_history.clear()
    report.update(_cm.reset_context())
    return report


def _handle_session_command(command: str, on_new=None) -> None:
    """Handle /session subcommands: list, new, resume, save, delete, draft.

    ``on_new`` is the callback that starts a fresh conversation.  The chat
    loop passes one that also clears its own history lists; without it the
    command still resets the chunk context.
    """
    parts = command.strip().split()
    if len(parts) < 2:
        print(ui.hint("Usage: /session <list|new|resume|save|delete|draft> [session_id]"))
        print(ui.hint("  /session list           — List all saved sessions"))
        print(ui.hint("  /session new            — Start a fresh conversation (keeps the mode)"))
        print(ui.hint("  /session resume <id>    — Resume a session (injects context)"))
        print(ui.hint("  /session save             — Finalize current session draft"))
        print(ui.hint("  /session delete <id>    — Delete a saved session"))
        print(ui.hint("  /session draft            — Show current draft"))
        return

    sub = parts[1].lower()

    try:
        if sub == "new":
            _start_new_session(on_new)
            return

        if list_sessions is None:
            print(ui.notice("error", "Session memory module not available"))
            return

        if sub == "list":
            _render_session_list(list_sessions())

        elif sub == "resume":
            if len(parts) < 3:
                print(ui.notice("error", "Usage: /session resume <session_id>"))
                return
            session_id = parts[2]
            result = resume_session(session_id)
            if isinstance(result, dict) and result.get("error"):
                print(ui.notice("error", str(result["error"])))
                return
            print(ui.notice("ok", f"Session {session_id} loaded."))
            _render_session_transcript(result)

        elif sub == "save":
            print(ui.notice("info", "Finalizing current session..."))
            path = finalize_session(use_small_model=False)  # Set True when API configured
            if path.startswith("[ERROR"):
                print(ui.notice("error", path))
            else:
                print(ui.notice("ok", f"Session saved to {path}"))

        elif sub == "delete":
            if len(parts) < 3:
                print(ui.notice("error", "Usage: /session delete <session_id>"))
                return
            session_id = parts[2]
            result = delete_session(session_id)
            if result.startswith("[ERROR]"):
                print(ui.notice("error", result))
            else:
                print(ui.notice("ok", result))

        elif sub == "draft":
            draft = get_session_draft()
            print(json.dumps(draft, ensure_ascii=False, indent=2))

        else:
            print(ui.notice("error", f"Unknown subcommand: {sub}"))
            print(ui.hint("Available: list, new, resume, save, delete, draft"))

    except Exception as e:
        print(ui.notice("error", f"Session error: {e}"))


def _start_new_session(on_new=None) -> dict:
    """Close the current conversation and start a fresh one.

    The old conversation is not thrown away: the chunk store keeps it (the
    model can still retrieve it when the user asks about earlier work) and
    the session draft is written out as a saved session.

    The mode, the preferences and the terminal chrome stay exactly as they
    are — this is a context wipe, not a restart.
    """
    if on_new is None:
        on_new = lambda: _reset_conversation_context([], [])

    archived = None
    if archive_current_draft is not None:
        try:
            archived = archive_current_draft()
        except Exception as exc:
            print(ui.notice("warn", f"The session draft could not be archived: {exc}"))

    report = on_new() or {}

    print(ui.notice("ok", "New session — the conversation context is cleared."))

    dropped = report.get("dropped_chunks", 0)
    if dropped:
        print(ui.hint(f"{dropped} earlier chunk(s) stay on disk and can still be "
                      "retrieved if you ask about that work."))
    if archived:
        print(ui.hint(f"The previous session was saved to {archived}."))

    print(ui.hint("Mode, preferences and plugins are unchanged."))

    runtime_log.log_note(
        "new session — conversation context cleared "
        f"(chunks dropped from the active context: {dropped})",
        "session",
    )
    return report


def _plugin_state(plugin_name: str, info: dict | None = None) -> dict:
    """Connection state of a plugin.

    Uses ``plugin_manager.plugin_state`` when the manager provides it and
    falls back to the plain enabled/disabled information otherwise, so the
    command keeps working with a reduced manager.
    """
    info = info or {}
    getter = getattr(plugin_manager, "plugin_state", None)
    if callable(getter):
        try:
            state = getter(plugin_name)
            if isinstance(state, dict) and state:
                return state
        except Exception as exc:
            print(f"{GRAY}[Plugins] Setup state unavailable: {exc}{RESET}")
    return {
        "name": plugin_name,
        "enabled": bool(info.get("enabled")),
        "description": info.get("description", ""),
        "requires_setup": False,
        "authorized": True,
        "account": "",
        "client_configured": True,
        "setup_hint": "",
    }


def _run_plugin_setup(plugin_name: str) -> bool:
    """Run the account consent flow for a plugin (Google or GitHub).

    Prints the URL the user has to open, waits for the approval and stores the
    token.  Returns True when the account is connected afterwards.
    """
    service_getter = getattr(plugin_manager, "get_plugin_service", None)
    service = service_getter(plugin_name) if callable(service_getter) else None
    if not service:
        return False

    if service == "github":
        return _run_github_setup(plugin_name)

    try:
        from core import google_oauth
    except Exception as exc:
        print(f"{RED}[Plugins] The Google setup module is unavailable: {exc}{RESET}")
        return False

    result = google_oauth.run_setup(service)

    if result.get("stage") == "need_client":
        print(google_oauth.client_setup_instructions(service))
        try:
            client_id = input("\n  Client ID: ").strip()
            client_secret = input("  Client secret (Enter to skip): ").strip()
        except (EOFError, KeyboardInterrupt):
            print(f"\n{YELLOW}Setup cancelled.{RESET}")
            return False
        if not client_id:
            print(f"{YELLOW}No client id given — setup cancelled.{RESET}")
            return False
        print(f"{GRAY}  Saved the client credentials to config/google_oauth.json{RESET}")
        result = google_oauth.run_setup(service, client_id=client_id,
                                        client_secret=client_secret)

    if result.get("stage") == "blocked":
        # Google refused the client/redirect combination.  Say why and show
        # the fix — a bare "setup failed" is what made this so confusing.
        print(f"\n{RED}[✗] '{plugin_name}' setup was blocked by Google.{RESET}")
        print(f"{GRAY}  {result.get('message', '')}{RESET}")
        print(google_oauth.client_setup_instructions(service))
        return False

    if result.get("stage") == "no_code":
        # The approval never came back — most likely the link was opened on
        # another device, where the local redirect cannot reach us.  The
        # redirect URL in that browser's address bar is still a valid code.
        pasted = ""
        if sys.stdin.isatty():
            try:
                pasted = input(
                    f"\n  {CYAN}Paste the redirect URL or the code "
                    f"(Enter to skip):{RESET} ").strip()
            except (EOFError, KeyboardInterrupt):
                pasted = ""
        if pasted:
            ok, detail = google_oauth.complete_code_flow(service, pasted)
            if ok:
                print(f"\n{GREEN}[✓] '{plugin_name}' is connected.{RESET}")
                return True
            print(f"\n{RED}[✗] Google rejected that code: {detail}{RESET}")
            print(f"{GRAY}Try again with '/plugin setup {plugin_name}'.{RESET}")
            return False
        print(f"\n{YELLOW}[!] The approval never arrived.{RESET}")
        print(f"{GRAY}  Open the link on this device, or paste the redirect URL "
              f"after approving on another device.{RESET}")
        print(f"{GRAY}  Then run '/plugin setup {plugin_name}' again.{RESET}")
        return False

    if result.get("ok"):
        account = result.get("account") or ""
        print(f"\n{GREEN}[✓] '{plugin_name}' is connected"
              + (f" as {account}" if account else "") + f".{RESET}")
        return True

    message = result.get("message") or "the setup did not finish"
    print(f"\n{RED}[✗] '{plugin_name}' setup failed: {message}{RESET}")
    print(f"{GRAY}You can try again with '/plugin setup {plugin_name}'.{RESET}")
    return False


def _run_github_setup(plugin_name: str) -> bool:
    """Run the GitHub consent flow for the github plugin.

    Mirrors the Google flow step for step: the interactive ``run_setup``
    opens the browser, and when the approval never reaches the local
    callback (the link was opened on another device) the redirect URL the
    user pasted is still a valid code.
    """
    try:
        from core import github_oauth
    except Exception as exc:
        print(f"{RED}[Plugins] The GitHub setup module is unavailable: {exc}{RESET}")
        return False

    result = github_oauth.run_setup()

    if result.get("stage") == "need_client":
        print(github_oauth.client_setup_instructions())
        try:
            client_id = input("\n  Client ID: ").strip()
            client_secret = input("  Client secret (Enter to skip): ").strip()
        except (EOFError, KeyboardInterrupt):
            print(f"\n{YELLOW}Setup cancelled.{RESET}")
            return False
        if not client_id:
            print(f"{YELLOW}No client id given — setup cancelled.{RESET}")
            return False
        print(f"{GRAY}  Saved the client credentials to config/github_oauth.json{RESET}")
        result = github_oauth.run_setup(client_id=client_id,
                                        client_secret=client_secret)

    if result.get("stage") == "no_code":
        pasted = ""
        if sys.stdin.isatty():
            try:
                pasted = input(
                    f"\n  {CYAN}Paste the redirect URL or the code "
                    f"(Enter to skip):{RESET} ").strip()
            except (EOFError, KeyboardInterrupt):
                pasted = ""
        if pasted:
            ok, detail = github_oauth.complete_code_flow(pasted)
            if ok:
                print(f"\n{GREEN}[✓] '{plugin_name}' is connected.{RESET}")
                return True
            print(f"\n{RED}[✗] GitHub rejected that code: {detail}{RESET}")
            print(f"{GRAY}Try again with '/plugin setup {plugin_name}'.{RESET}")
            return False
        print(f"\n{YELLOW}[!] The approval never arrived.{RESET}")
        print(f"{GRAY}  Open the link on this device, or paste the redirect URL "
              f"after approving on another device.{RESET}")
        print(f"{GRAY}  Then run '/plugin setup {plugin_name}' again.{RESET}")
        return False

    if result.get("ok"):
        account = result.get("account") or ""
        print(f"\n{GREEN}[✓] '{plugin_name}' is connected"
              + (f" as {account}" if account else "") + f".{RESET}")
        return True

    message = result.get("message") or "the setup did not finish"
    print(f"\n{RED}[✗] '{plugin_name}' setup failed: {message}{RESET}")
    print(f"{GRAY}You can try again with '/plugin setup {plugin_name}'.{RESET}")
    return False


def _setup_whatsapp() -> None:
    """The WhatsApp pairing path behind '/plugin setup whatsapp'.

    The pairing code is rendered once, here, because the user asked for
    it.  The gateway's event loop never prints it: an unpaired gateway
    stays silent for the rest of the session instead of reprinting a
    rotating secret into the middle of the chat.

    When the session is already linked there is no code to give — a QR is
    only wanted for a re-link — so the gateway is killed and the plugin is
    switched off instead.
    """
    global config

    setup = getattr(plugin_manager, "setup", None)
    if not callable(setup):
        print(f"{YELLOW}[WhatsApp] The plugin manager cannot run the "
              f"pairing step.{RESET}")
        return

    try:
        result = setup("whatsapp") or {}
    except Exception as exc:
        print(f"{RED}[WhatsApp] The pairing step failed: {exc}{RESET}")
        return

    state = result.get("state", "")
    message = result.get("message") or ""
    if result.get("ok"):
        color = YELLOW if state == "reset" else GREEN
        print(f"{color}[✓] {message}{RESET}")
    else:
        print(f"{RED}[✗] {message}{RESET}")

    # The setup may have switched the plugin on or off — pick that up.
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            config = json.load(f)
    except Exception:
        pass


# Every subcommand the ``/plugin`` command understands.
PLUGIN_SUBCOMMANDS = {
    "list", "status", "enable", "disable", "setup", "auth", "connect",
    "disconnect", "revoke", "logout",
}


def _parse_plugin_args(parts: list[str]) -> tuple[str, str]:
    """Split ``/plugin ...`` into ``(subcommand, plugin name)``.

    Both orders are accepted: ``/plugin setup gmail`` (the documented form)
    and ``/plugin gmail setup`` (the form people naturally type).  The old
    hints advertised the second one while the parser only understood the
    first — a small lie that cost the user an afternoon.
    """
    if len(parts) < 2:
        return "", ""
    first = parts[1].lower()
    second = parts[2].lower() if len(parts) > 2 else ""

    if first in PLUGIN_SUBCOMMANDS:
        return first, second
    if second in PLUGIN_SUBCOMMANDS:
        return second, first
    return first, second


def _handle_plugin_command(command: str) -> None:
    """Handle /plugin subcommands: list, enable, disable, status, setup."""
    global config
    parts = command.strip().split()
    if len(parts) < 2:
        # No subcommand - show all plugins and their status (same as /plugin list)
        _show_all_plugins()
        return

    sub, plugin_name = _parse_plugin_args(parts)

    if sub == "list":
        _show_all_plugins()
        return

    if sub == "status":
        if not plugin_name:
            # /plugin status without name - show all plugins
            _show_all_plugins()
            return
        info = plugin_manager.get_plugin_info(plugin_name)
        if info:
            status = f"{GREEN}ENABLED{RESET}" if info["enabled"] else f"{RED}DISABLED{RESET}"
            print(f"\n  {CYAN}{plugin_name}{RESET}")
            print(f"  Status:  {status}")
            print(f"  Description: {info['description']}")
            # The runtime is what makes an enabled plugin usable — a plugin
            # that is on while its service is down still fails every call.
            runtime_getter = getattr(plugin_manager, "runtime_state", None)
            if callable(runtime_getter):
                runtime = runtime_getter(plugin_name) or {}
                if runtime.get("state") not in ("no_runtime", "unknown"):
                    mark = f"{GREEN}RUNNING{RESET}" if runtime.get("ok") else f"{YELLOW}NOT RUNNING{RESET}"
                    print(f"  Runtime: {mark}  {GRAY}{runtime.get('message', '')}{RESET}")
                    # The pairing state is only asked for here, in an
                    # explicit status command — it is never volunteered in
                    # the middle of a chat.
                    pairing = (runtime.get("detail") or {}).get("pairing_state")
                    if pairing == "READY":
                        print(f"  Pairing: {GREEN}LINKED{RESET}")
                    elif pairing == "QR_REQUIRED":
                        print(f"  Pairing: {YELLOW}NOT PAIRED{RESET}  "
                              f"{GRAY}('/plugin setup whatsapp' shows the code){RESET}")
                    elif pairing:
                        print(f"  Pairing: {GRAY}{pairing}{RESET}")
            state = _plugin_state(plugin_name, info)
            if state.get("requires_setup"):
                if state.get("authorized"):
                    account = state.get("account") or ""
                    print(f"  Account: {GREEN}CONNECTED{RESET}"
                          + (f"  {GRAY}({account}){RESET}" if account else ""))
                elif state.get("client_configured"):
                    print(f"  Account: {YELLOW}NOT CONNECTED{RESET}")
                else:
                    print(f"  Account: {YELLOW}NO OAUTH CLIENT CONFIGURED{RESET}")
                print(f"  Setup:   {CYAN}/plugin setup {plugin_name}{RESET}")
            if info["enabled"]:
                tools = plugin_manager.get_enabled_plugin_tools(plugin_name)
                if tools:
                    print(f"  Available tools ({len(tools)}):")
                    for t in tools:
                        print(f"    - {t}")
        else:
            print(f"{RED}Unknown plugin: '{plugin_name}'{RESET}")
        return

    if sub in ("setup", "auth", "connect"):
        if not plugin_name:
            print(f"{RED}Plugin name required. Usage: /plugin {sub} <plugin_name>{RESET}")
            return
        info = plugin_manager.get_plugin_info(plugin_name)
        if not info:
            print(f"{RED}Unknown plugin: '{plugin_name}'{RESET}")
            print(f"{GRAY}Available: {', '.join(plugin_manager.list_plugins().keys())}{RESET}")
            return
        state = _plugin_state(plugin_name, info)
        if not state.get("requires_setup"):
            if plugin_name == "whatsapp":
                # The pairing path.  The code is shown once, here, because
                # the user asked for it — the gateway itself stays quiet.
                _setup_whatsapp()
                return
            print(f"{GRAY}'{plugin_name}' runs locally — no account setup needed.{RESET}")
            # Activation has to start the runtime, not just flip the flag:
            # an enabled WhatsApp plugin whose gateway is down still fails
            # every call.  It is safe to run even when the plugin is already
            # on — activating a running gateway is a no-op.
            activate = getattr(plugin_manager, "activate", None)
            if callable(activate):
                result = activate(plugin_name)
                if not result.get("ok"):
                    print(f"{RED}[✗] Unknown plugin: '{plugin_name}'{RESET}")
                    if result.get("message"):
                        print(f"{RED}{result.get('message')}{RESET}")
                    print(f"{GRAY}Available: {', '.join(plugin_manager.list_plugins().keys())}{RESET}")
                    return
                print(f"{GREEN}[✓] Plugin '{plugin_name}' enabled.{RESET}")
                runtime = result.get("runtime") or {}
                runtime_message = runtime.get("message")
                if runtime.get("ok"):
                    if runtime_message:
                        print(f"{GRAY}  {runtime_message}{RESET}")
                elif runtime_message and runtime.get("state") != "no_runtime":
                    print(f"{YELLOW}[!] {runtime_message}{RESET}")
            else:
                if not plugin_manager.is_enabled(plugin_name):
                    plugin_manager.enable(plugin_name)
                print(f"{GREEN}[✓] Plugin '{plugin_name}' enabled.{RESET}")
            return
        if not plugin_manager.is_enabled(plugin_name):
            plugin_manager.enable(plugin_name)
            print(f"{GREEN}[✓] Plugin '{plugin_name}' enabled.{RESET}")
        _run_plugin_setup(plugin_name)
        return

    if sub in ("disconnect", "revoke", "logout"):
        if not plugin_name:
            print(f"{RED}Plugin name required. Usage: /plugin {sub} <plugin_name>{RESET}")
            return
        info = plugin_manager.get_plugin_info(plugin_name)
        if not info:
            print(f"{RED}Unknown plugin: '{plugin_name}'{RESET}")
            return
        service_getter = getattr(plugin_manager, "get_plugin_service", None)
        service = service_getter(plugin_name) if callable(service_getter) else None
        if not service:
            print(f"{GRAY}'{plugin_name}' has no account to disconnect.{RESET}")
            return
        try:
            if service == "github":
                from core import github_oauth
                github_oauth.revoke_token()
            else:
                from core import google_oauth
                google_oauth.revoke_token(service)
            print(f"{GREEN}[✓] '{plugin_name}' disconnected — the access was revoked.{RESET}")
            print(f"{GRAY}Run '/plugin setup {plugin_name}' to connect it again.{RESET}")
        except Exception as exc:
            print(f"{RED}[✗] Could not disconnect '{plugin_name}': {exc}{RESET}")
        return

    if sub in ("enable", "disable"):
        if not plugin_name:
            print(f"{RED}Plugin name required. Usage: /plugin {sub} <plugin_name>{RESET}")
            return

        # A manager that knows about runtimes (the real one) enables *and*
        # starts the plugin; a reduced manager falls back to the plain flag.
        activate = getattr(plugin_manager, "activate", None)
        deactivate = getattr(plugin_manager, "deactivate", None)

        if sub == "enable" and callable(activate):
            result = activate(plugin_name)
            if not result.get("ok"):
                print(f"{RED}[✗] Unknown plugin: '{plugin_name}'{RESET}")
                if result.get("message"):
                    print(f"{RED}{result.get('message')}{RESET}")
                print(f"{GRAY}Available: {', '.join(plugin_manager.list_plugins().keys())}{RESET}")
                return
            print(f"{GREEN}[✓] Plugin '{plugin_name}' enabled.{RESET}")
            runtime = result.get("runtime") or {}
            runtime_ok = runtime.get("ok")
            runtime_state = runtime.get("state")
            runtime_message = runtime.get("message")
            if runtime_ok:
                if runtime_message:
                    print(f"{GRAY}  {runtime_message}{RESET}")
            elif runtime_message and runtime_state != "no_runtime":
                print(f"{YELLOW}[!] {runtime_message}{RESET}")
            # Reload config to pick up the change
            try:
                with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                    config = json.load(f)
            except Exception:
                pass
            # An account plugin is useless until the user granted access,
            # so enabling it starts the consent flow right away.
            info = plugin_manager.get_plugin_info(plugin_name) or {}
            state = _plugin_state(plugin_name, info)
            if state.get("requires_setup") and not state.get("authorized"):
                what = "GitHub account" if state.get("service") == "github" \
                    else "Google account"
                print(f"{YELLOW}[!] '{plugin_name}' needs access to your "
                      f"{what} — starting the permission request.{RESET}")
                _run_plugin_setup(plugin_name)
                return
            tools = result.get("tools") or []
            if tools:
                if runtime_ok or runtime_state == "no_runtime":
                    print(f"{GREEN}[✓] Its {len(tools)} tools are now in my tool "
                          f"context — say 'try again' and I can use them right "
                          f"away.{RESET}")
                else:
                    print(f"{YELLOW}[!] Its {len(tools)} tools are advertised but will fail until the runtime is up. Use '/plugin status {plugin_name}' to see the state.{RESET}")
            if plugin_name == "whatsapp":
                # No pairing code here: it is only rendered when the user
                # asks for it with '/plugin setup whatsapp'.
                print(f"{GRAY}  (Run '/plugin setup whatsapp' if this device "
                      f"is not paired yet.){RESET}")
            return

        if sub == "disable" and callable(deactivate):
            result = deactivate(plugin_name)
            if not result.get("ok"):
                print(f"{RED}[✗] Unknown plugin: '{plugin_name}'{RESET}")
                print(f"{GRAY}Available: {', '.join(plugin_manager.list_plugins().keys())}{RESET}")
                return
            print(f"{YELLOW}[✓] Plugin '{plugin_name}' disabled.{RESET}")
            runtime = result.get("runtime") or {}
            if runtime.get("message"):
                print(f"{GRAY}  {runtime.get('message')}{RESET}")
            try:
                with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                    config = json.load(f)
            except Exception:
                pass
            return

        if sub == "enable":
            ok = plugin_manager.enable(plugin_name)
            verb, color = "enabled", GREEN
        else:
            ok = plugin_manager.disable(plugin_name)
            verb, color = "disabled", YELLOW
        if ok:
            print(f"{color}[✓] Plugin '{plugin_name}' {verb}.{RESET}")
            # Reload config to pick up the change
            try:
                with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                    config = json.load(f)
            except Exception:
                pass
            if sub == "enable":
                # An account plugin is useless until the user granted access,
                # so enabling it starts the consent flow right away.
                info = plugin_manager.get_plugin_info(plugin_name) or {}
                state = _plugin_state(plugin_name, info)
                if state.get("requires_setup") and not state.get("authorized"):
                    print(f"{YELLOW}[!] '{plugin_name}' needs access to your "
                          f"Google account — starting the permission request.{RESET}")
                    _run_plugin_setup(plugin_name)
        else:
            print(f"{RED}[✗] Unknown plugin: '{plugin_name}'{RESET}")
            print(f"{GRAY}Available: {', '.join(plugin_manager.list_plugins().keys())}{RESET}")
        return

    print(f"{RED}Unknown subcommand: {sub}{RESET}")
    print(f"{GRAY}Available: list, enable, disable, status, setup, disconnect{RESET}")


def _handle_mcp_command(command: str) -> None:
    """Handle /mcp subcommands: list, status, tools, add, remove,
    enable, disable, connect, disconnect, refresh."""
    from core import mcp_client
    mm = mcp_client.mcp_manager

    parts = command.strip().split()
    sub = parts[1] if len(parts) > 1 else "list"
    rest = parts[2:]

    if sub in ("list", ""):
        configs = mm.configs()
        if not configs:
            print(ui.notice("muted", "No MCP servers configured."))
            print(ui.hint("/mcp add <name> stdio <command> [args...] — "
                          "launch a local server"))
            print(ui.hint("/mcp add <name> http <url> — connect to a "
                          "remote one"))
            return
        for name, cfg in configs.items():
            body = mm.status(name)
            body = body if body.get("ok") else {"state": "unknown"}
            state = body.get("state", "unknown")
            mark = {"connected": f"{GREEN}CONNECTED{RESET}",
                    "failed": f"{RED}FAILED{RESET}",
                    "disabled": f"{GRAY}DISABLED{RESET}",
                    "invalid": f"{RED}INVALID{RESET}"}.get(
                        state, f"{YELLOW}{state.upper()}{RESET}")
            print(f"  {CYAN}{name}{RESET}  [{cfg.transport}]  {mark}")
            if body.get("tools"):
                print(f"    tools ({len(body['tools'])}): "
                      f"{', '.join(body['tools'][:8])}"
                      + (" …" if len(body["tools"]) > 8 else ""))
            if body.get("error"):
                print(f"    {RED}error: {body['error']}{RESET}")
        return

    if sub == "status":
        if not rest:
            print(f"{RED}Usage: /mcp status <server>{RESET}")
            return
        body = mm.status(rest[0])
        if not body.get("ok"):
            print(f"{RED}{body.get('message', 'unknown error')}{RESET}")
            return
        import json as _json
        printable = {k: v for k, v in body.items() if k != "ok"}
        print(f"  {CYAN}{rest[0]}{RESET}")
        for key, value in printable.items():
            if key == "stderr_tail":
                print(f"  stderr (last lines):")
                for line in value:
                    print(f"    {GRAY}{line}{RESET}")
            else:
                print(f"  {key}: {value}")
        return

    if sub == "tools":
        try:
            schemas = mm.tool_schemas()
        except Exception as exc:
            print(f"{RED}Could not list the MCP tools: {exc}{RESET}")
            return
        if rest:
            prefix = f"mcp__{rest[0]}__"
            schemas = [s for s in schemas
                       if s["function"]["name"].startswith(prefix)]
        if not schemas:
            print(ui.notice("muted", "No MCP tools are advertised."))
            return
        print(ui.heading(f"MCP tools ({len(schemas)})", "info"))
        for s in schemas:
            fn = s["function"]
            first = (fn.get("description") or "").splitlines()[0]
            print(f"  {CYAN}{fn['name']}{RESET} — {first}")
        return

    if sub == "add":
        if len(rest) < 2:
            print(f"{RED}Usage: /mcp add <name> stdio <command> [args...] "
                  f"[--desc <text>]  |  /mcp add <name> http <url> "
                  f"[--desc <text>]{RESET}")
            return
        name, transport = rest[0], rest[1].lower()
        desc = ""
        if "--desc" in rest:
            i = rest.index("--desc")
            if i + 1 < len(rest):
                desc = " ".join(rest[i + 1:])
            rest = rest[:i]
        if transport == "http":
            if len(rest) < 2:
                print(f"{RED}Usage: /mcp add <name> http <url>{RESET}")
                return
            cfg = mcp_client.MCPServerConfig(
                name=name, transport="http", url=rest[2],
                description=desc)
        elif transport == "stdio":
            if len(rest) < 3:
                print(f"{RED}Usage: /mcp add <name> stdio <command> "
                      f"[args...]{RESET}")
                return
            cfg = mcp_client.MCPServerConfig(
                name=name, transport="stdio", command=rest[2],
                args=rest[3:], description=desc)
        else:
            print(f"{RED}Unknown transport '{transport}' — stdio or http.{RESET}")
            return
        result = mm.add_server(cfg)
        if result.get("ok"):
            print(ui.notice("ok", result["message"]))
            print(ui.hint("/mcp connect " + name +
                          " — start it now and list its tools"))
        else:
            print(f"{RED}{result['message']}{RESET}")
        return

    if sub in ("remove", "rm"):
        if not rest:
            print(f"{RED}Usage: /mcp remove <server>{RESET}")
            return
        result = mm.remove_server(rest[0])
        print(ui.notice("ok", result["message"]) if result.get("ok")
              else f"{RED}{result['message']}{RESET}")
        return

    if sub in ("enable", "disable"):
        if not rest:
            print(f"{RED}Usage: /mcp {sub} <server>{RESET}")
            return
        result = mm.set_enabled(rest[0], sub == "enable")
        print(ui.notice("ok", result["message"]) if result.get("ok")
              else f"{RED}{result['message']}{RESET}")
        return

    if sub in ("connect", "start"):
        if not rest:
            print(f"{RED}Usage: /mcp connect <server>{RESET}")
            return
        try:
            conn = mm.get_connection(rest[0], force=True)
        except Exception as exc:
            print(f"{RED}Could not connect to '{rest[0]}': {exc}{RESET}")
            tail = []
            try:
                tail = mm.status(rest[0]).get("stderr_tail") or []
            except Exception:
                pass
            for line in tail:
                print(f"  {GRAY}{line}{RESET}")
            return
        info = conn.server_info or {}
        print(ui.notice("ok", f"Connected: {info.get('name', '?')} "
                               f"{info.get('version', '?')} "
                               f"(protocol {conn.negotiated_version})"))
        try:
            tools = [t.get("name", "?") for t in conn.list_tools(refresh=True)]
            print(f"  tools ({len(tools)}): {', '.join(tools) or '(none)'}")
        except Exception as exc:
            print(f"{YELLOW}Connected, but the tool listing failed: {exc}{RESET}")
        return

    if sub in ("disconnect", "stop"):
        if not rest:
            print(f"{RED}Usage: /mcp disconnect <server>{RESET}")
            return
        result = mm.disconnect(rest[0])
        print(ui.notice("ok", result["message"]))
        return

    if sub == "refresh":
        result = mm.refresh(rest[0] if rest else "")
        print(ui.notice("ok", result.get("message", "cache cleared")))
        return

    if sub in ("oauth", "login"):
        if not rest:
            print(f"{RED}Usage: /mcp oauth <server>{RESET}")
            return
        from core import mcp_oauth
        cfg = mm.configs().get(rest[0])
        if cfg is None:
            print(f"{RED}Unknown server '{rest[0]}'.{RESET}")
            return
        if cfg.transport != "http":
            print(f"{YELLOW}OAuth only applies to http servers; "
                  f"'{rest[0]}' is {cfg.transport}.{RESET}")
            return
        print(ui.notice("info", f"Starting OAuth for '{rest[0]}' — "
                                "authorize in the browser that opens."))
        result = mcp_oauth.authorize(rest[0], cfg)
        if result.get("ok"):
            print(ui.notice("ok", result.get("message", "OAuth complete.")))
        else:
            print(f"{RED}{result.get('message', 'OAuth failed')}{RESET}")
        return

    print(f"{RED}Unknown subcommand: {sub}{RESET}")
    print(f"{GRAY}Available: list, status, tools, add, remove, enable, "
          f"disable, connect, disconnect, refresh{RESET}")


def _show_all_plugins() -> None:
    """Display all plugins with their status."""
    plugins = plugin_manager.list_plugins()
    print(ui.banner("Plugins", f"{len(plugins)} registered"))
    rows = []
    for name, info in plugins.items():
        status = "● ENABLED" if info["enabled"] else "○ DISABLED"
        desc = info["description"]
        extra = ""
        state = _plugin_state(name, info)
        if state.get("requires_setup"):
            if state.get("authorized"):
                account = state.get("account") or ""
                extra = "  ● CONNECTED" + (f"  ({account})" if account else "")
            elif state.get("client_configured"):
                extra = "  ○ NEEDS SETUP"
            else:
                extra = "  ○ NO OAUTH CLIENT"
        rows.append((f"  {name}", f"{status}  {desc}{extra}"))
    if rows:
        for line in ui.key_value_rows(rows, key_width=22, tone="muted"):
            print(line)
    print()

def _show_help() -> None:
    """Display shared commands plus those implemented only by terminal."""
    from core.slash_commands import TERMINAL_SLASH_COMMANDS

    print(ui.heading("Available commands", "info"))
    for item in TERMINAL_SLASH_COMMANDS:
        print(f"  {CYAN}{item['usage']} — {item['description']}{RESET}")
    print()


def _pending_plugin_setups() -> list[dict]:
    """Account plugins that are switched on but have not been granted access."""
    pending = []
    for name in plugin_manager.list_plugins():
        state = _plugin_state(name)
        if (state.get("requires_setup") and state.get("enabled")
                and not state.get("authorized")):
            pending.append(state)
    return pending


def _notify_plugin_setups() -> None:
    """Warn about enabled-but-unconnected plugins when the session starts.

    Enabling a Google plugin is only half the job — until the account has
    granted access its tools stay hidden from the model.  Without this notice
    a plugin can be switched on in config.json and then silently do nothing,
    which is the confusing state this whole flow exists to prevent.
    """
    pending = _pending_plugin_setups()
    if not pending:
        return

    names = ", ".join(f"'{s.get('name', '')}'" for s in pending)
    noun = "plugin" if len(pending) == 1 else "plugins"
    print(ui.notice("warn", f"{noun.capitalize()} {names} enabled but not connected — the account has not been granted access yet, so the tools stay hidden."))
    for state in pending:
        print(ui.hint(f"/plugin setup {state.get('name', '')} — shows the URL to approve"))

    # Only offer the interactive jump when someone is actually there.  In a
    # piped or scripted session an input() would swallow the next real line.
    if not sys.stdin.isatty():
        return

    name = pending[0].get("name", "")
    try:
        answer = input(ui.prompt(f"Connect '{name}' now? [y/N]")).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return
    if answer in ("y", "yes"):
        _run_plugin_setup(name)


def _other_sessions() -> list:
    """The pids of other running Termux-AI sessions.

    Two sessions share one WhatsApp gateway, and each of them opens its own
    WebSocket listener to it — so every incoming message would be handled
    twice and the busy auto-reply would answer twice.  The sessions cannot
    see each other in memory, so they have to be found in the process table.
    """
    pids = []
    me = os.getpid()
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == me:
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as fh:
                cmdline = fh.read().decode("utf-8", "replace").replace("\0", " ")
        except OSError:
            continue
        if "core/interface.py" in cmdline and "python" in cmdline:
            pids.append(pid)
    return pids


def _start_whatsapp_runtime() -> bool:
    """Start the WhatsApp runtime when the plugin is enabled.

    An enabled plugin has to be *running*: the node gateway (bot.js) is
    started here as well, otherwise every WhatsApp tool would fail with
    "connection refused" until the plugin was enabled again.
    """
    if not plugin_manager.is_enabled("whatsapp"):
        # A disabled plugin is the normal case — start nothing, say nothing.
        return False
    if whatsapp_manager is None:
        print(ui.notice("warn", "Termux-WP is not installed; the gateway cannot start. Install Termux-WP to use WhatsApp tools."))
        return False
    try:
        ok, message = whatsapp_manager.ensure_running()
        if not ok:
            print(ui.notice("warn", f"The plugin is enabled but its runtime did not start: {message}"))
            print(ui.notice("muted", "The WhatsApp tools will fail until it is up — '/plugin status whatsapp' shows the state."))
        return bool(ok)
    except Exception as e:
        print(ui.notice("error", f"Failed to start WhatsApp Manager: {e}"))
        return False


def chat_loop():
    # Start WhatsApp Manager (only if plugin is enabled)
    log_write("—" * 20)
    # Session marker in the live log: the first line of a run, so a log
    # that is read after the fact shows where one session ended and the next
    # began.
    runtime_log.log_note(
        f"session started (pid {os.getpid()}) — live log: "
        f"{runtime_log.log_path()}",
        "session",
    )
    global config

    # Kick off the one-shot environment probe here (moved out of import time
    # - see the note above _diag_executor).  It overlaps with the startup UI,
    # and its data reaches the first turn through _get_diag_history().
    _start_background_diagnosis()

    # A second session would open a second listener on the same gateway and
    # answer every incoming message twice.
    others = _other_sessions()
    if others:
        print(ui.notice("warn", "Another Termux-AI session is running (pid " +
              ", ".join(str(p) for p in others) +
              "). Both would open a WhatsApp listener on the same gateway, "
              "so every incoming message could be answered twice — "
              "close the other one if you want a single reply."))

    _start_whatsapp_runtime()

    # A plugin can be switched on in config.json without the account ever
    # having granted access; say so now instead of failing silently later.
    _notify_plugin_setups()

    history: list[dict] = []
    agent_history: list[dict] = []
    agent_mode = False
    _diag_injected = False

    def _new_session() -> dict:
        """Start a fresh conversation without touching the mode or the UI.

        The chat history, the agent history and the chunk context go away;
        the mode (``agent_mode``), the preferences, the plugins and the
        terminal chrome stay exactly as they are.  This is a context wipe,
        not a restart — nothing here reprints the banner, the status row or
        the hints.

        The diagnosis is re-armed as well: it was injected into the old
        context, which no longer exists, so a fresh conversation would
        otherwise start without any knowledge of the device it runs on.
        The probe itself is not run again — the data it collected is still
        here.
        """
        nonlocal _diag_injected
        _diag_injected = False
        return _reset_conversation_context(history, agent_history)

    # ── Startup UI ──────────────────────────────────────────────────────
    # The banner, import notices, and a single status row replace the old
    # scattered prints so the terminal always shows a clean, aligned header.

    banner_lines = ui.banner("ORION", f"Termux-AI v{VERSION}")
    if banner_lines:
        print(banner_lines)
        print(ui.hint("Terminal AI ready."))
        # A rule separates the header from the status row below it, so the
        # settings are not read as part of the banner.
        print(ui.rule())

    # STT import notices (missing optional deps, VAD fallbacks)
    for line in STT_IMPORT_NOTICES:
        print(ui.notice("muted", line))

    # Single status row with the essential settings.
    detail_state = "EXPANDED" if display_state.is_expanded() else "COLLAPSED"
    ai_mode = _autonomous_status_str(config).split(" (")[0]
    autolisten_on = bool(config.get("autolisten"))
    speak_on = bool(config.get("tts_enabled"))
    notify_on = bool(config.get("notify", True))
    print(ui.status_row([
        ("mode", ai_mode, "info"),
        ("details", detail_state, "muted"),
        ("autolisten", "ON" if autolisten_on else "OFF",
         "ok" if autolisten_on else "muted"),
        ("speak", "ON" if speak_on else "OFF",
         "ok" if speak_on else "muted"),
        ("notify", "ON" if notify_on else "OFF",
         "ok" if notify_on else "muted"),
    ]))

    # Keyboard hint line.
    print(ui.hint("Enter = send  •  Ctrl+N = new line  •  /listen = say it once, edit, send  •  Ctrl+O (or /expand, /collapse) = toggle details"))

    # /speak reads replies, permission requests and questions, but it never
    # greets on startup by itself.  The greeting belongs to hands-free voice
    # mode: autolisten enables the feature and /speak supplies the audio.
    if HAS_TTS and config.get("autolisten") and config.get("tts_enabled"):
        streamer = _TerminalStreamer("AI (Voice) >", voice=True)
        try:
            greeting_prompt = (
                "SYSTEM: Start the conversation naturally like a friendly assistant. "
                "Avoid robotic introductions, capability lists, or mentioning tools unless asked. "
                "Keep the tone warm and casual."
            )

            # Inject diagnosis into greeting if already done
            diag_msg = _get_diag_history()
            greeting_history = [diag_msg] if diag_msg else []
            if diag_msg:
                _diag_injected = True

            runtime_log.log_user_input(greeting_prompt, source="greeting")
            reply = ask_ai(greeting_prompt, history=greeting_history, voice=config.get("tts_enabled", False) and HAS_TTS, on_delta=streamer)
            narration_only = _finish_streamed_reply(
                streamer, "AI (Voice) >", reply)
            if not narration_only:
                _remember_latest_reply(reply)
                speak(reply, block=True)
            runtime_log.log_assistant_reply(reply, voice=True)
            history.append({"role": "user",      "content": greeting_prompt})
            history.append({"role": "assistant",  "content": reply})
        except:
            streamer.finish()

    while True:
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                loaded_config = json.load(f)
            if isinstance(loaded_config, dict):
                config = loaded_config
        except Exception as e:
            # A missing or corrupt config.json must not kill the session —
            # keep the last known-good settings and carry on.
            print(ui.notice("warn", f"Could not read config.json ({e}); keeping the previous settings."))
        if not config.get("autolisten") or not HAS_STT:
            try:
                user_input = get_interactive_input(ui.prompt("YOU"))
            except EOFError:
                break

        else:
            print(ui.notice("info", "Listening..."))
            try:
                user_input = listen(once=True, calibrate_once=True, use_groq=config.get("use_groq", False))
                if user_input:
                    print(f"\n{ui.prompt('YOU (Voice)')}{user_input}")
                else:
                    print(ui.notice("muted", "No speech detected"))
                    continue
            except KeyboardInterrupt:
                print(ui.notice("info", "Auto-listen cancelled. Switching to typing mode."))
                config = _update_config(autolisten=False)
                continue
            except Exception as e:
                print(ui.notice("error", f"STT error: {e}"))
                continue

        if not user_input:
            continue

        # /listen — one-shot capture: listen once, then drop the transcript
        # into the input field so the user can edit it before sending.
        # Unlike /autolisten it does not loop and never sends on its own.
        if user_input.strip().casefold() in ("/listen", "/listen."):
            if not HAS_STT:
                print(ui.notice("warn", "STT is not available — install Termux-STT and run its setup (see README)."))
                continue
            print(ui.notice("info", "Listening..."))
            try:
                transcript = listen(once=True, calibrate_once=True,
                                    use_groq=config.get("use_groq", False))
            except KeyboardInterrupt:
                print(ui.notice("muted", "Listen cancelled."))
                continue
            except Exception as e:
                print(ui.notice("error", f"STT error: {e}"))
                continue
            if not transcript:
                print(ui.notice("muted", "No speech detected"))
                continue
            print(f"\n{ui.prompt('YOU (Voice)')}{transcript}")
            print(ui.hint("Edit the transcript if needed, then press Enter to send."))
            try:
                user_input = get_interactive_input(ui.prompt("YOU"), prefill=transcript)
            except EOFError:
                break
            if not user_input or not user_input.strip():
                continue

        if user_input.lower() in ("exit", "quit", "exit.", "quit.", "/exit", "/quit", "/exit.", "/quit."):
            print(ui.notice("info", "Session ended."))
            break
        # Legacy voice switches: "start voice" used to flip the single
        # tts_enabled flag that drove both the microphone and the speaker.
        # It now sets both independent flags at once, so the old habit
        # keeps its old effect; /autolisten and /speak move them apart.
        if user_input.lower() in ["start voice.", "start voice"]:
            config = _update_config(autolisten=True, tts_enabled=True)
            print(ui.notice("ok", "Voice mode: ON — auto-listen and speak enabled."))
            print(ui.hint("/autolisten and /speak now control them separately."))
            continue
        if user_input.lower() in ["start voice local.", "start voice local"]:
            config = _update_config(autolisten=True, tts_enabled=True, use_groq=False)
            print(ui.notice("ok", "Voice mode: ON (local STT) — auto-listen and speak enabled."))
            print(ui.hint("/autolisten and /speak now control them separately."))
            continue
        if user_input.lower() in ["start voice remote.", "start voice remote"]:
            config = _update_config(autolisten=True, tts_enabled=True, use_groq=True)
            print(ui.notice("ok", "Voice mode: ON (remote STT) — auto-listen and speak enabled."))
            print(ui.hint("/autolisten and /speak now control them separately."))
            continue
        if user_input.lower() in ("stop voice.", "stop voice"):
            config = _update_config(autolisten=False, tts_enabled=False)
            print(ui.notice("muted", "Voice mode: OFF — auto-listen and speak disabled."))
            continue

        command = user_input.strip()
        command_low = command.casefold()

        # The user's input is logged the moment it is received — before the
        # model is even asked.  A session that is cut short still shows what
        # was asked, and the log starts before the first tool call does.
        if command_low.startswith("/"):
            runtime_log.log_event("command", command, header="slash command")
        else:
            runtime_log.log_user_input(
                user_input, source="agent" if agent_mode else "chat"
            )

        # Four stored levels: off, semi, legacy full (credentials refused),
        # and explicit full-trust (no permission checks or output redaction).
        if command_low in ("/autonomous full", "autonomous full",
                           "/autonomous full-trust", "autonomous full-trust"):
            config = _update_config(autonomous="full-trust")
            print(ui.notice("info", "AI Mode: FULL-TRUST (permission gate and credential output redaction fully disabled)"))
            continue

        if command_low in ("/autonomous on", "autonomous on", "/autonomous enable", "autonomous enable", "/autonomous 1", "/autonomous true"):
            config = _update_config(autonomous=True)
            print(ui.notice("info", "AI Mode: AUTONOMOUS (permission gate bypassed; confidential files refused)"))
            continue

        if command_low in ("/autonomous semi", "autonomous semi", "/autonomous half", "autonomous half", "/autonomous ask", "autonomous ask"):
            config = _update_config(autonomous="semi")
            print(ui.notice("info", "AI Mode: SEMI-AUTONOMOUS (routine actions auto-approved; confidential/credential operations stop and ask)"))
            continue

        if command_low in ("/autonomous plan", "autonomous plan", "/autonomous read", "autonomous read", "/autonomous read-only", "autonomous read-only", "/autonomous ro", "autonomous ro"):
            config = _update_config(autonomous="plan")
            print(ui.notice("info", "AI Mode: PLAN (read-only) — reads and inspection run freely; every mutation is refused without asking"))
            continue

        if command_low in ("/autonomous off", "autonomous off", "/autonomous disable", "autonomous disable", "/autonomous 0", "/autonomous false"):
            config = _update_config(autonomous=False)
            print(ui.notice("info", "AI Mode: NON-AUTONOMOUS (Permission layer active)"))
            continue

        if command_low in ("/autonomous status", "autonomous status"):
            print(ui.notice("info", f"AI Mode is currently: {_autonomous_status_str(config)}"))
            continue

        if command_low in ("/autonomous", "autonomous", "/autonomous toggle", "autonomous toggle"):
            level = _autonomous_level_of(config.get("autonomous", False))
            new_level = _autonomous_next_level(level)
            new_value = _autonomous_config_value(new_level)
            config = _update_config(autonomous=new_value)
            print(ui.notice("info", f"AI Mode toggled to: {_autonomous_status_str(config)}"))
            continue

        # Legacy project runner: /agent auto
        if command_low in ("/agent auto", "agent auto"):
            from core.agent_auto import run_agent_steps

            def _on_agent_auto_result(result: str) -> None:
                print(render_markdown_terminal(f"**Agent Status:** {result}"))
                _remember_latest_reply(str(result))

            run_agent_steps(
                voice=config.get("tts_enabled", False) and HAS_TTS,
                on_result=_on_agent_auto_result,
            )
            # Send notification when agent auto work is done
            if config.get("notify", True):
                _send_notification("Termux-AI Agent", "Agent auto task completed")
            continue

        # Direct persistent agent mode.
        if command_low == "/agent" or command_low.startswith("/agent "):
            agent_mode = True
            inline_prompt = command[6:].strip()
            print(ui.notice("info", "Agent mode enabled. Use /normal to return."))
            if inline_prompt:
                streamer = _TerminalStreamer(
                    "Agent AI >",
                    voice=config.get("tts_enabled", False) and HAS_TTS,
                )
                try:
                    print(ui.notice("info", "Agent Thinking"))
                    runtime_log.log_user_input(inline_prompt, source="agent")
                    reply = ask_agent(
                        inline_prompt,
                        history=list(agent_history),
                        voice=config.get("tts_enabled", False) and HAS_TTS,
                        on_delta=streamer,
                    )
                    narration_only = _finish_streamed_reply(
                        streamer, "Agent AI >", reply)
                    runtime_log.log_assistant_reply(reply, agent=True)
                    if not narration_only:
                        _remember_latest_reply(reply)
                        if config.get("tts_enabled") and HAS_TTS:
                            speak(reply, block=True)
                    metadata = get_last_response_metadata()
                    assistant_msg = {"role": "assistant", "content": reply}
                    if metadata.get("reasoning_details"):
                        assistant_msg["reasoning_details"] = metadata["reasoning_details"]
                        assistant_msg["_reasoning_provider"] = metadata.get("reasoning_provider")
                    agent_history.extend([
                        {"role": "user", "content": inline_prompt},
                        assistant_msg,
                    ])
                    # Send notification when agent inline task is done
                    if config.get("notify", True):
                        _send_notification("Termux-AI Agent", "Agent task completed")
                except KeyboardInterrupt:
                    streamer.finish()
                    print(ui.notice("warn", "Interrupted."))
                except Exception as e:
                    streamer.finish()
                    print(ui.notice("error", f"Error: {e}"))
            continue

        if command_low in ("/normal", "/chat"):
            agent_mode = False
            print(ui.notice("info", "Agent mode disabled. Returning to normal AI."))
            continue

        # Text-command alternative to the Ctrl+O keybinding: some terminals
        # never pass Ctrl+O through to the app at all, so this is a reliable
        # fallback. Checked here (before the agent_mode split below) so it
        # works identically in both /agent and normal chat.
        if command_low in ("/expand", "/e", "/e on", "/details on", "/view extended", "/view expanded"):
            display_state.set_expanded(True)
            print(ui.notice("ok", "Tool/Reasoning details: EXPANDED"))
            continue

        if command_low in ("/collapse", "/c", "/c off", "/details off", "/view collapsed", "/view compact"):
            display_state.set_expanded(False)
            print(ui.notice("ok", "Tool/Reasoning details: COLLAPSED"))
            continue
        # Notifications.  The command used to switch the flag silently —
        # no output at all, so "/notify true" looked like it had been
        # ignored.  It now confirms, reports the current state, and proves
        # the plumbing works by sending one test notification.
        if _handle_history_limit_command(command):
            continue
        if _handle_undo_command(command):
            continue
        if _handle_usage_command(command):
            continue
        if _handle_cron_command(command):
            continue
        if _handle_export_command(command):
            continue
        if _handle_spill_retention_command(command):
            continue
        if _handle_change_threshold_command(command):
            continue

        if _handle_notify_command(command_low):
            continue
        if _handle_autolisten_command(command_low):
            continue
        if command_low == "/uploadcap" or command_low.startswith("/uploadcap ") or command_low == "/cap" or command_low.startswith("/cap "):
            try:
                config, message = app_config.configure_browser_upload_limit(
                    command.partition(" ")[2]
                )
                print(ui.notice("ok", message))
            except ValueError as exc:
                print(ui.notice("warn", str(exc)))
            continue
        if _handle_setvoice_command(command_low):
            continue
        if _handle_speaklatest_command(command_low):
            continue
        if _handle_speak_command(command_low):
            continue
        if command_low in ("/help", "/commands"):
            _show_help()
            continue
        # Session memory commands
        if command_low.startswith("/session"):
            _handle_session_command(command, on_new=_new_session)
            continue

        # Plugin commands
        if command_low.startswith("/plugin"):
            _handle_plugin_command(command)
            continue

        if command_low.startswith("/mcp"):
            _handle_mcp_command(command)
            continue

        if agent_mode:
            streamer = _TerminalStreamer(
                "Agent AI >",
                voice=config.get("tts_enabled", False) and HAS_TTS,
            )
            try:
                print(ui.notice("info", "Agent Thinking"))
                reply = ask_agent(
                    user_input,
                    history=list(agent_history),
                    voice=config.get("tts_enabled", False) and HAS_TTS,
                    on_delta=streamer,
                )
            except KeyboardInterrupt:
                streamer.finish()
                print(ui.notice("warn", "Interrupted."))
                continue
            except Exception as e:
                streamer.finish()
                print(ui.notice("error", f"Error: {e}"))
                continue

            narration_only = _finish_streamed_reply(
                streamer, "Agent AI >", reply)
            runtime_log.log_assistant_reply(reply, agent=True)
            if not narration_only:
                _remember_latest_reply(reply)
                if config.get("tts_enabled") and HAS_TTS:
                    speak(reply, block=True)
            metadata = get_last_response_metadata()
            assistant_msg = {"role": "assistant", "content": reply}
            if metadata.get("reasoning_details"):
                assistant_msg["reasoning_details"] = metadata["reasoning_details"]
                assistant_msg["_reasoning_provider"] = metadata.get("reasoning_provider")
            agent_history.extend([
                {"role": "user", "content": user_input},
                assistant_msg,
            ])
            # Send notification when agent mode task is done
            if config.get("notify", True):
                _send_notification("Termux-AI Agent", "Agent task completed")
            continue

        print(ui.notice("info", "Thinking"))

        # Inject diagnosis on first user message if not already done
        call_history = list(history)
        if not _diag_injected:
            diag_msg = _get_diag_history()
            if diag_msg:
                call_history = [diag_msg] + call_history
                _diag_injected = True

        # Open a new chunk for this turn
        _cm.open_chunk(user_input)

        # Prepend chunk-based history (summaries + recent raw) before any
        # other history items. Chunk history goes first so the model sees
        # the full conversation arc before the current session's messages.
        chunk_history = _cm.build_history()
        if chunk_history:
            call_history = chunk_history + call_history

        header = "AI (Voice) >" if config.get("tts_enabled") and HAS_TTS else "AI >"
        streamer = _TerminalStreamer(
            header, voice=config.get("tts_enabled", False) and HAS_TTS)
        try:
            reply = ask_ai(
                user_input,
                history=call_history,
                voice=config.get("tts_enabled", False) and HAS_TTS,
                on_delta=streamer,
            )

        except KeyboardInterrupt:
            streamer.finish()
            print(ui.notice("warn", "Interrupted."))
            continue

        except Exception as e:
            streamer.finish()
            print(ui.notice("error", f"Error: {e}"))
            continue

        if config.get("tts_enabled") and HAS_TTS:
            runtime_log.log_assistant_reply(reply, voice=True)
        else:
            runtime_log.log_assistant_reply(reply)

        narration_only = _finish_streamed_reply(streamer, header, reply)
        if not narration_only:
            _remember_latest_reply(reply)
            if config.get("tts_enabled") and HAS_TTS:
                speak(reply, block=True)

        # Close the chunk with the final reply, then trigger background summarization.
        _cm.close_chunk(reply)
        _cm.maybe_summarize_async()


if __name__ == "__main__":
    chat_loop()
