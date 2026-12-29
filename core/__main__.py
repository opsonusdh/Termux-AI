import os
import sys
from pathlib import Path

sys.dont_write_bytecode = True

# The version of Termux-AI.
#
# This is the one place the version is written down.  The startup banner
# reads it (core/interface.py imports the constant from here), and the
# changelog's newest release heading is checked against it by
# tests/test_version.py, so the number cannot drift away from the release
# notes.
#
# It lives in the entry point because that is the module that says what
# this program *is*.  The module deliberately has no import-time side
# effects — everything that starts something sits behind the ``__main__``
# guard at the bottom — so another module can import it for the constant
# without waking the chat loop.
VERSION = "3.8.0"

_CORE = Path(__file__).resolve().parent
_ROOT = _CORE.parent

# Keep flat imports anchored to core/.  The repository root is second so a
# stale root-level interface.py cannot shadow the real command loop when the
# application is started with ``python core``.
sys.path[:] = [str(_CORE), str(_ROOT)] + [
    path for path in sys.path
    if path not in (str(_CORE), str(_ROOT))
]

def ensure_termux_property() -> None:
    if sys.platform == "win32" or os.name == "nt":
        return
    termux_dir = Path.home() / ".termux"
    props_file = termux_dir / "termux.properties"
    target_line = "terminal-onclick-url-open=true"

    termux_dir.mkdir(parents=True, exist_ok=True)

    if not props_file.exists():
        props_file.write_text(target_line + "\n", encoding="utf-8")
        return

    content = props_file.read_text(encoding="utf-8")
    lines = content.splitlines()

    if target_line not in lines:
        with props_file.open("a", encoding="utf-8") as f:
            f.write(target_line + "\n")

# The WhatsApp gateway (Termux-WP/bot.js) is started by the plugin runtime,
# not here.
#
# This module used to spawn its own `node bot` and print the gateway's
# stdout into the terminal.  That had three defects:
#
#   1. the gateway prints the rotating pairing QR to its stdout, so every
#      session that started before pairing was buried under QR art;
#   2. the read loop waited for "System Connected!" before the chat loop
#      even began, so an unpaired device never reached the prompt;
#   3. it started a *second* gateway next to the one the plugin runtime
#      starts — two WebSocket listeners on one WhatsApp session means every
#      incoming message is handled twice.
#
# The runtime owns the gateway now (core/plugin_runtime.py), and the
# pairing code is only ever rendered on request ('/plugin setup whatsapp').

def _run_headless(prompt, continue_session, agent) -> int:
    """One-shot headless mode — see core/headless.py for the contract."""
    from headless import run_one_shot
    return run_one_shot(
        prompt,
        continue_session=continue_session,
        agent=agent,
    )


def _parse_argv(argv):
    """Parse the headless flags; anything else keeps the interactive loop.

    Supported:
      -p, --prompt <text>   one-shot prompt (also read from stdin when
                            stdin is piped and -p is absent)
      --continue            continue the active conversation instead of
                            starting a fresh one
      --agent               one direct-agent turn instead of a chat turn

    Unknown flags never break the interactive start — they are echoed as
    a warning and ignored, because the interactive loop has never taken
    arguments and old habits must not crash.
    """
    args = {
        "prompt": None,
        "continue": False,
        "agent": False,
        "unknown": [],
    }
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("-p", "--prompt"):
            if i + 1 < len(argv):
                i += 1
                args["prompt"] = argv[i]
            else:
                args["unknown"].append(arg)
        elif arg == "--continue":
            args["continue"] = True
        elif arg == "--agent":
            args["agent"] = True
        else:
            args["unknown"].append(arg)
        i += 1
    return args


if __name__ == "__main__":
    ensure_termux_property()

    argv = sys.argv[1:]
    args = _parse_argv(argv)

    if args["unknown"]:
        print(
            f"NOTE: unrecognized argument(s): {' '.join(args['unknown'])} — ignored.",
            file=sys.stderr,
        )

    # A piped stdin with no -p is a prompt too — `echo "hi" | python core`
    # and `python core --continue < task.txt` behave like -p with the pipe
    # as the prompt.  A tty stdin means the user wants the chat loop.
    prompt = args["prompt"]
    if prompt is None and not sys.stdin.isatty():
        piped = sys.stdin.read().strip()
        if piped:
            prompt = piped

    if prompt is not None:
        sys.exit(_run_headless(
            prompt,
            continue_session=args["continue"],
            agent=args["agent"],
        ))

    from interface import chat_loop
    chat_loop()
