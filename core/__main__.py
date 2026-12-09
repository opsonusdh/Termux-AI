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
VERSION = "3.7.0"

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

if __name__ == "__main__":
    ensure_termux_property()

    from interface import chat_loop
    chat_loop()
