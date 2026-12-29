"""Browser execution of the shared Termux-AI slash-command catalogue."""
from __future__ import annotations

import shlex

from core import app_config
from core import display_state
from core import permissions
from core import speech as speech_engine
from core.slash_commands import command_help


_TRUE = {"", "1", "true", "on", "yes", "enable", "enabled"}
_FALSE = {"0", "false", "off", "no", "disable", "disabled"}
_PLUGIN_ACTIONS = {
    "list", "status", "enable", "disable", "setup", "finish", "connect", "auth",
    "disconnect", "revoke", "logout",
}


def _boolean(argument: str, current: bool) -> bool | None:
    word = argument.strip().casefold()
    if word in {"status"}:
        return None
    if word in _TRUE:
        return True
    if word in _FALSE:
        return False
    if word == "toggle":
        return not current
    raise ValueError("Use true, false, toggle, or status")


def _setting(config: dict, key: str, argument: str, label: str) -> dict:
    current = bool(config.get(key, False))
    value = _boolean(argument, current)
    if value is None:
        return {"message": f"{label} is {'on' if current else 'off'}."}
    stored = app_config.save_config(**{key: value})
    return {
        "message": f"{label} is now {'on' if value else 'off'}.",
        "config": stored,
    }


def _plugin_command(argument: str) -> dict:
    from core import tools as core_tools

    parts = shlex.split(argument)
    if not parts:
        return {"message": core_tools.manage_plugin(action="list")}
    if len(parts) >= 2 and parts[0].casefold() not in _PLUGIN_ACTIONS and parts[1].casefold() in _PLUGIN_ACTIONS:
        parts[0], parts[1] = parts[1], parts[0]
    action = parts[0].casefold()
    action = {"auth": "setup", "connect": "setup", "revoke": "disconnect", "logout": "disconnect"}.get(action, action)
    plugin = parts[1] if len(parts) > 1 else ""
    code = " ".join(parts[2:]) if action == "finish" else ""
    return {"message": core_tools.manage_plugin(action=action, plugin=plugin, code=code)}


def _mcp_command(argument: str) -> dict:
    from core import tools as core_tools

    parts = shlex.split(argument)
    action = parts[0].casefold() if parts else "list"
    rest = parts[1:]
    if action in {"list", "status", "tools", "enable", "disable", "connect", "disconnect", "refresh"}:
        return {"message": core_tools.manage_mcp(
            action=action, server=rest[0] if rest else "",
        )}
    if action in {"oauth", "login"}:
        from core import mcp_oauth
        from core import mcp_client
        mm = mcp_client.mcp_manager
        cfg = mm.configs().get(rest[0] if rest else "")
        if cfg is None:
            return {"message": f"Unknown server '{rest[0] if rest else ''}'."}
        result = mcp_oauth.authorize(rest[0] if rest else "", cfg)
        return {"message": result.get("message", "OAuth failed")}
    if action in {"remove", "rm"}:
        return {"message": core_tools.manage_mcp(
            action="remove", server=rest[0] if rest else "",
        )}
    if action != "add" or len(rest) < 2:
        raise ValueError("Usage: /mcp <list|status|tools|add|remove|enable|disable|connect|disconnect|refresh|oauth>")
    server, transport = rest[0], rest[1].casefold()
    values = rest[2:]
    description = ""
    if "--desc" in values:
        index = values.index("--desc")
        description = " ".join(values[index + 1:])
        values = values[:index]
    if transport == "http":
        if not values:
            raise ValueError("Usage: /mcp add <name> http <url> [--desc <text>]")
        return {"message": core_tools.manage_mcp(
            action="add", server=server, transport="http", url=values[0], description=description,
        )}
    if transport == "stdio":
        if not values:
            raise ValueError("Usage: /mcp add <name> stdio <command> [args...] [--desc <text>]")
        return {"message": core_tools.manage_mcp(
            action="add", server=server, transport="stdio", command=values[0],
            args=values[1:], description=description,
        )}
    raise ValueError("MCP transport must be stdio or http")


def execute_command(store, session_id: str | None, raw_command: str) -> dict:
    """Execute a command against the same managers/configuration as terminal."""
    command = str(raw_command or "").strip()
    if not command.startswith("/"):
        raise ValueError("A slash command must start with /")
    head, _separator, tail = command.partition(" ")
    words = head.casefold().lstrip("/").split(maxsplit=1)
    name = words[0] if words else ""
    argument = tail.strip()
    if name in {"e", "details", "view"}:
        detail = f"{name} {argument}".casefold()
        name = "expand" if detail in {"e", "e on", "details on", "view extended", "view expanded"} else "collapse"
        argument = ""
    elif name == "c":
        name, argument = "collapse", ""
    elif name == "chat":
        name = "normal"
    elif name == "commands":
        name = "help"
    elif name == "cap":
        name = "uploadcap"
    elif name == "hcap":
        name = "histcap"

    config = app_config.load_config()
    current = store.get_session(session_id) if session_id else None

    if name == "help":
        return {"message": command_help()}
    if name in {"speak", "autolisten", "notify"}:
        key = "tts_enabled" if name == "speak" else name
        label = {"speak": "Spoken replies", "autolisten": "Auto listen", "notify": "Notifications"}[name]
        return _setting(config, key, argument, label)
    if name == "uploadcap":
        stored, message = app_config.configure_browser_upload_limit(argument)
        return {"message": message, "config": stored}
    if name == "histcap":
        from core import input_handler
        stored, message = input_handler.apply_history_limit_command(argument)
        return {"message": message, "config": stored}
    if name == "undo":
        from core import edit_history
        arg = argument.casefold()
        if arg in ("list", "ls", "history"):
            return {"message": edit_history.list_edits()}
        if arg:
            return {"message": "Usage: /undo (restore last edit) or /undo list"}
        return {"message": edit_history.undo()}
    if name == "usage":
        from core.usage_ledger import usage_report
        arg = argument.casefold()
        if arg and arg not in ("today", "day", "7d", "week",
                               "30d", "month", "all"):
            return {"message": "Usage: /usage [today|7d|30d|all]"}
        return {"message": usage_report(arg or "today")}
    if name == "cron":
        from core import cron
        head, _sep, rest = argument.partition(" ")
        head = head.casefold()
        usage = ("Usage: /cron list | /cron add <job-id> <minutes> <prompt> | "
                 "/cron remove <job-id> | /cron clear")
        if not head or head in ("list", "ls", "status"):
            return {"message": cron.list_jobs()}
        if head in ("add", "schedule"):
            parts = rest.split(" ", 2)
            if len(parts) < 3:
                raise ValueError(usage)
            return {"message": cron.add_job(parts[0], parts[1], parts[2])}
        if head in ("remove", "rm", "cancel", "delete"):
            if not rest.strip():
                raise ValueError(usage)
            return {"message": cron.remove_job(rest.strip())}
        if head in ("clear", "cancel-all", "cancelall"):
            return {"message": cron.clear_all()}
        raise ValueError(usage)
    if name == "export":
        from core import session_export
        tokens = [token for token in argument.split(" ") if token]
        sanitize = False
        path_parts = []
        for token in tokens:
            if token.casefold() == "sanitize":
                sanitize = True
            else:
                path_parts.append(token)
        out_path = " ".join(path_parts) or None
        try:
            return {"message": session_export.export_transcript(
                sanitize=sanitize, out_path=out_path)}
        except session_export.ExportError as exc:
            raise ValueError(str(exc))
    if name == "spill":
        stored, message = app_config.configure_spill_retention(argument)
        return {"message": message, "config": stored}
    if name == "autonomous":
        raw = config.get("autonomous", False)
        level = permissions.normalize_autonomous_level(raw)
        word = argument.casefold() or "toggle"
        if word == "status":
            return {"message": f"Permission mode is {level}."}
        aliases = {
            "on": "full", "enable": "full", "1": "full", "true": "full",
            "full": "full-trust", "trust": "full-trust",
            "half": "semi", "ask": "semi",
            "plan": "plan", "read": "plan", "read-only": "plan", "ro": "plan",
            "disable": "off", "0": "off", "false": "off",
        }
        word = aliases.get(word, word)
        if word == "toggle":
            word = {
                "off": "semi", "semi": "full",
                "full": "plan", "plan": "off",
                "full-trust": "off",
            }[level]
        values = {
            "off": False, "semi": "semi",
            "plan": "plan",
            "full": True, "full-trust": "full-trust",
        }
        if word not in values:
            raise ValueError("Use on, off, semi, plan, full, status, or toggle")
        stored = app_config.save_config(autonomous=values[word])
        return {"message": f"Permission mode is now {word}.", "config": stored}
    if name == "changethreshold":
        parts = argument.split()
        usage = "Usage: /changethreshold <agent|chat> <value> or /changethreshold status"
        if not parts or parts[0].casefold() == "status":
            if len(parts) > 1:
                raise ValueError(usage)
            return {
                "message": (
                    f"chat failure threshold: {config.get('chat_failure_threshold', 2)}, "
                    f"agent failure threshold: {config.get('agent_failure_threshold', 10)}."
                ),
                "config": config,
            }
        if len(parts) != 2:
            raise ValueError(usage)
        mode, value = parts[0].casefold(), parts[1]
        if mode not in {"agent", "chat"}:
            raise ValueError("Mode must be 'agent' or 'chat'")
        if value.casefold() == "status":
            return {
                "message": f"{mode} failure threshold: {config.get(f'{mode}_failure_threshold')}.",
                "config": config,
            }
        try:
            ivalue = int(value)
        except ValueError:
            raise ValueError("Threshold must be a whole number")
        if ivalue < 1:
            raise ValueError("Threshold must be at least 1")
        key = f"{mode}_failure_threshold"
        stored = app_config.save_config(**{key: ivalue})
        return {
            "message": f"{mode} failure threshold is now {ivalue}.",
            "config": stored,
        }
    if name in {"expand", "collapse"}:
        expanded = name == "expand"
        display_state.set_expanded(expanded)
        return {
            "message": f"Reasoning and working details {'expanded' if expanded else 'collapsed'}.",
            "config": app_config.load_config(),
            "action": {"type": "details", "open": expanded},
        }
    if name == "listen":
        if argument:
            raise ValueError("/listen does not take an argument")
        return {"message": "Listening once. Edit the transcript before sending.", "action": {"type": "listen"}}
    if name == "setvoice":
        if argument not in {"", "status"}:
            raise ValueError("Use /setvoice or /setvoice status, then choose voices in Controls")
        resolved = speech_engine.get_speech_settings(config)
        preferred = resolved.get("preferred") or {}
        label = "Edge TTS" if resolved["mode"] == "edge-tts" else preferred.get("label") or "Automatic"
        voice = resolved["edge_voice"] if resolved["mode"] == "edge-tts" else resolved["preferred_voice"]
        return {"message": f"Speech output: {label}, voice {voice}. Choose voices in Controls.", "action": {"type": "settings"}}
    if name in {"normal", "agent"}:
        if name == "agent" and argument.casefold() == "auto":
            from core.agent_auto import run_agent_steps
            from core import notifier
            results = run_agent_steps(voice=False)
            if config.get("notify", True):
                notifier.push("Termux-AI Agent", "Agent auto task completed")
            return {"message": "\n\n".join(f"Agent status: {result}" for result in results)}
        mode = "agent" if name == "agent" else "chat"
        message = f"{'Agent' if mode == 'agent' else 'Conversation'} mode enabled."
        if current is None:
            result = {"message": message, "action": {"type": "mode", "mode": mode}}
        else:
            updated = store.update_session(session_id, mode=mode)
            result = {"message": message, "session": updated}
        if mode == "agent" and argument:
            action = {"type": "send", "prompt": argument}
            if current is None:
                action["mode"] = mode
            result["action"] = action
        return result
    if name == "session":
        subcommand, _space, target = argument.partition(" ")
        subcommand, target = subcommand.casefold(), target.strip()
        if subcommand in {"", "list"}:
            return {"message": "The shared session library is open.", "action": {"type": "sessions"}}
        if subcommand == "new":
            if current is None:
                return {"message": "New conversation ready. Nothing is saved until you send a message.", "action": {"type": "draft"}}
            fresh = current if not current.get("messages") else store.create_session(mode=current.get("mode", "chat"))
            return {"message": "New conversation ready.", "session": fresh, "action": {"type": "select", "session_id": fresh["id"]}}
        if subcommand == "save":
            if current is None:
                return {"message": "This draft will be saved when you send your first message."}
            return {"message": "This conversation is already saved in the shared logs/session_*.json library."}
        if subcommand == "draft":
            if current is None:
                return {"message": "Unsaved new conversation. No session file has been created."}
            return {"message": f"{current['title']}: {current.get('message_count', 0)} messages, stored in the shared session library."}
        if subcommand == "resume":
            if not target:
                raise ValueError("Usage: /session resume <session_id>")
            resumed = store.get_session(target)
            return {"message": f"Resumed {resumed['title']}.", "session": resumed, "action": {"type": "select", "session_id": resumed["id"]}}
        if subcommand == "delete":
            if not target:
                raise ValueError("Usage: /session delete <session_id>")
            store.delete_session(target)
            return {"message": "Conversation deleted from the shared session library.", "action": {"type": "deleted", "session_id": target}}
        raise ValueError("Usage: /session <list|new|resume|save|delete|draft> [session_id]")
    if name == "plugin":
        return _plugin_command(argument)
    if name == "mcp":
        return _mcp_command(argument)
    raise ValueError(f"Unknown command: {head}. Choose a command from the slash menu or use /help.")
