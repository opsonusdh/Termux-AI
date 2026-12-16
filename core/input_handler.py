"""
core/input_handler.py — Enhanced CLI input handler for Termux-AI.

Features:
  - Arrow key navigation (Left/Right/Home/End/Ctrl+A/Ctrl+E).
  - Multiline input: Enter (or Ctrl+J) submits, Ctrl+N inserts a newline.
  - Persistent command history (stored in data/cli_history).
  - History search with Ctrl+R.
  - Tab completion for commands.
  - Seamless fallback between prompt_toolkit and readline.
"""
import os
import sys
import time

_CORE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_CORE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import paths
from core import app_config
from core.renderer import GRAY, CYAN, YELLOW, RESET
import core.display_state as display_state

# Ensure data and workspace directories exist
os.makedirs(paths.DATA_DIR, exist_ok=True)
os.makedirs(paths.WORKSPACE_DIR, exist_ok=True)

HISTORY_FILE = os.path.join(paths.DATA_DIR, "cli_history")


def _history_limit() -> int:
    """Return the configured history cap (0 means unlimited)."""
    return app_config.history_limit_entries()


def _split_history_blocks(text: str) -> list[str]:
    """Split prompt_toolkit or readline history without rewriting entries."""
    if any(line.startswith("+") for line in text.splitlines()):
        blocks, current = [], []
        for line in text.splitlines(keepends=True):
            if line.startswith("#") and any(item.startswith("+") for item in current):
                blocks.append("".join(current))
                current = [line]
            else:
                current.append(line)
        if any(item.startswith("+") for item in current):
            blocks.append("".join(current))
        return blocks

    blocks, current = [], []
    for line in text.splitlines(keepends=True):
        current.append(line)
        if line.rstrip("\r\n").endswith("\\"):
            continue
        blocks.append("".join(current))
        current = []
    if current:
        blocks.append("".join(current))
    return [block for block in blocks if block.strip()]


def trim_history_file(path: str | None = None, limit: int | None = None) -> tuple[int, int]:
    """Keep the newest history blocks byte-for-byte; return (kept, removed)."""
    target = path or HISTORY_FILE
    cap = _history_limit() if limit is None else limit
    if cap <= 0 or not os.path.isfile(target):
        return 0, 0
    try:
        with open(target, "r", encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        return 0, 0
    blocks = _split_history_blocks(text)
    if len(blocks) <= cap:
        return len(blocks), 0
    kept = blocks[-cap:]
    removed = len(blocks) - len(kept)
    temporary = f"{target}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        handle.write("".join(kept))
    os.replace(temporary, target)
    return len(kept), removed


def apply_history_limit_command(argument: str) -> tuple[dict, str]:
    """Apply /histcap immediately to config, the file, and readline."""
    stored, message = app_config.configure_history_limit(argument)
    limit = app_config.history_limit_entries(stored)
    _kept, removed = trim_history_file(limit=limit)
    if _HAS_READLINE:
        readline.set_history_length(limit if limit > 0 else -1)
    if removed:
        message += f" Removed {removed} older entries."
    return stored, message


# Trim once on startup before either history backend reads the file.
trim_history_file()


# Check for prompt_toolkit
_HAS_PROMPT_TOOLKIT = False
_pt_session = None

try:
    from prompt_toolkit import PromptSession
    from prompt_toolkit.history import FileHistory
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.formatted_text import ANSI
    from prompt_toolkit.keys import Keys
    from prompt_toolkit.application import run_in_terminal

    _bindings = KeyBindings()

    @_bindings.add("enter", eager=True)
    def _submit(event):
        """Enter submits the prompt."""
        event.current_buffer.validate_and_handle()

    @_bindings.add("c-n", eager=True)
    def _insert_newline(event):
        """Ctrl+N inserts a newline, for messages spanning multiple lines."""
        event.current_buffer.insert_text("\n")

    @_bindings.add("c-j", eager=True)
    def _submit_alt(event):
        """Ctrl+J also submits (kept as a compatibility alias — harmless
        alongside plain Enter, and useful if a terminal ever mangles Enter)."""
        event.current_buffer.validate_and_handle()

    # Some terminals (kitty keyboard protocol / CSI-u capable ones) send a
    # distinct escape sequence for literal Ctrl+Enter. Bind it opportunistically:
    # if this terminal never emits that sequence, the binding just never fires.
    try:
        @_bindings.add("escape", "[", "1", "3", ";", "5", "u", eager=True)
        def _accept_ctrl_enter_csiu(event):
            event.current_buffer.validate_and_handle()
    except Exception:
        pass

    @_bindings.add("c-o", eager=True)
    def _toggle_details(event):
        """Toggle collapsed/expanded tool & reasoning detail display.

        Presentation-layer only: flips the shared display_state flag that
        llm_client/renderer read when deciding how much detail to print.
        Nothing about tool results or reasoning data is discarded here.
        Also reachable as /expand and /collapse from the chat prompt itself
        (see interface.py), for terminals that don't pass Ctrl+O through.
        """
        expanded = display_state.toggle()
        state = "EXPANDED" if expanded else "COLLAPSED"
        event.app.output.write(f"\r\n[{state} Tool/Reasoning Details]\n")
        event.app.output.flush()

    # History search with Ctrl+R
    @_bindings.add("c-r", eager=True)
    def _history_search(event):
        """Ctrl+R for reverse incremental history search."""
        event.current_buffer.start_history_lines_search()

    # Tab completion for commands
    @_bindings.add("tab", eager=True)
    def _tab_complete(event):
        """Tab completion for commands and paths."""
        buffer = event.current_buffer
        text = buffer.text
        cursor_pos = buffer.cursor_position
        
        # Get the word before cursor
        before_cursor = text[:cursor_pos]
        word_start = before_cursor.rfind(' ') + 1
        if word_start > 0 and before_cursor[word_start-1] in ' \t':
            word_start = before_cursor.rfind(' ', 0, word_start-1) + 1
        current_word = before_cursor[word_start:]
        
        # Discovery and browser suggestions share one catalogue.
        from core.slash_commands import completion_commands
        commands = completion_commands()
        
        # Filter commands that start with current word
        matches = [cmd for cmd in commands if cmd.startswith(current_word)]
        
        if matches:
            if len(matches) == 1:
                # Single match - complete it
                completion = matches[0][len(current_word):]
                buffer.insert_text(completion)
            else:
                # Multiple matches - show common prefix or cycle
                common_prefix = os.path.commonprefix(matches)
                if len(common_prefix) > len(current_word):
                    buffer.insert_text(common_prefix[len(current_word):])
                else:
                    # Cycle through matches
                    if not hasattr(_tab_complete, '_cycle_index'):
                        _tab_complete._cycle_index = 0
                    _tab_complete._cycle_index = (_tab_complete._cycle_index + 1) % len(matches)
                    match = matches[_tab_complete._cycle_index]
                    # Delete current word and insert match
                    buffer.delete_before_cursor(count=len(current_word))
                    buffer.insert_text(match)
        return

    _pt_session = PromptSession(
        history=FileHistory(HISTORY_FILE),
        key_bindings=_bindings,
        multiline=True,
    )
    _HAS_PROMPT_TOOLKIT = True
except Exception:
    _HAS_PROMPT_TOOLKIT = False


# Setup fallback readline
_HAS_READLINE = False
if not _HAS_PROMPT_TOOLKIT:
    try:
        import readline
        _HAS_READLINE = True
        trim_history_file()
        try:
            readline.read_history_file(HISTORY_FILE)
        except (FileNotFoundError, IOError):
            pass
        # Standard readline bindings
        readline.parse_and_bind("tab: complete")
        readline.parse_and_bind(r'"\e[A": previous-history')
        readline.parse_and_bind(r'"\e[B": next-history')
        readline.parse_and_bind(r'"\e[C": forward-char')
        readline.parse_and_bind(r'"\e[D": backward-char')
        # History search with Ctrl+R
        readline.parse_and_bind(r'"\C-r": reverse-search-history')
        import atexit
        atexit.register(lambda: readline.write_history_file(HISTORY_FILE))
    except Exception:
        pass


def _fallback_multiline_input(prompt_str: str, prefill: str = "") -> str:
    """
    Multiline terminal input used when prompt_toolkit is unavailable.

    Enter (or Ctrl+J) submits. Ctrl+N inserts a newline for a multiline
    message — mirrors the prompt_toolkit key bindings above so behavior
    doesn't change if this degraded fallback ever kicks in.  ``prefill``
    seeds the editable line (the /listen transcript).
    """
    if os.name == "nt":
        return _fallback_windows_input(prompt_str, prefill=prefill)
    return _fallback_posix_input(prompt_str, prefill=prefill)


def _stdin_is_tty() -> bool:
    """True when stdin is an interactive terminal (not a pipe / redirect)."""
    try:
        return bool(sys.stdin.isatty())
    except Exception:
        return False


def _fallback_windows_input(prompt_str: str, prefill: str = "") -> str:
    import msvcrt

    # Non-interactive stdin (pipe / redirect): plain line input. msvcrt.getwch()
    # only works on a real console.
    if not _stdin_is_tty():
        return input(prompt_str)

    print(prompt_str, end="", flush=True)
    lines = [""]
    if prefill:
        # Seed the editable line (the /listen transcript) — backspace
        # below still edits it before Enter submits.
        lines[0] = prefill
        print(prefill, end="", flush=True)
    while True:
        ch = msvcrt.getwch()
        if ch == "\x03":
            raise KeyboardInterrupt
        if ch == "\x04":
            raise EOFError
        if ch in ("\r", "\n"):  # Enter or Ctrl+J: submit
            break
        if ch == "\x0e":  # Ctrl+N: insert newline
            lines.append("")
            print()
            continue
        if ch == "\b":
            if lines[-1]:
                lines[-1] = lines[-1][:-1]
                print("\b \b", end="", flush=True)
            elif len(lines) > 1:
                lines.pop()
                print("\b \b", end="", flush=True)
            continue
        lines[-1] += ch
        print(ch, end="", flush=True)
    return "\n".join(lines)


def _fallback_posix_input(prompt_str: str, prefill: str = "") -> str:
    import termios
    import tty

    # Non-interactive stdin (pipe / redirect): plain line input. Putting the
    # terminal into raw mode raises termios.error on a non-tty stdin.
    if not _stdin_is_tty():
        return input(prompt_str)

    print(prompt_str, end="", flush=True)
    fd = sys.stdin.fileno()
    try:
        old = termios.tcgetattr(fd)
    except termios.error:
        return input(prompt_str)
    lines = [""]
    if prefill:
        # Seed the editable line (the /listen transcript) — backspace
        # below still edits it before Enter submits.
        lines[0] = prefill
        sys.stdout.write(prefill)
        sys.stdout.flush()
    try:
        tty.setraw(fd)
        # ``tty.setraw`` also clears OPOST, so the tty stops expanding "\n"
        # into "\r\n".  While this function owns the terminal, output from
        # another thread (a plugin worker, a background probe) would then
        # move the cursor down one row but keep the column — the staircase
        # this app used to show in the middle of the prompt.  Output
        # post-processing is safe to keep: the input side stays fully raw,
        # only the bytes leaving the terminal are translated.  (tcgetattr
        # returns [iflag, oflag, cflag, lflag, ispeed, ospeed, cc]; index 1
        # is oflag — the termios module has no name for that index.)
        _attrs = termios.tcgetattr(fd)
        _attrs[1] |= termios.OPOST | termios.ONLCR
        termios.tcsetattr(fd, termios.TCSADRAIN, _attrs)
        while True:
            data = os.read(fd, 1)
            if not data:
                raise EOFError
            code = data[0]
            if code == 3:
                raise KeyboardInterrupt
            if code == 4:
                raise EOFError
            if code in (10, 13):  # Ctrl+J (LF) or Enter (CR): submit
                break
            if code == 14:  # Ctrl+N: insert newline
                lines.append("")
                sys.stdout.write("\r\n")
                sys.stdout.flush()
                continue
            if code in (127, 8):
                if lines[-1]:
                    lines[-1] = lines[-1][:-1]
                    sys.stdout.write("\b \b")
                    sys.stdout.flush()
                elif len(lines) > 1:
                    lines.pop()
                    sys.stdout.write("\b \b")
                    sys.stdout.flush()
                continue
            try:
                ch = data.decode("utf-8")
            except UnicodeDecodeError:
                continue
            lines[-1] += ch
            sys.stdout.write(ch)
            sys.stdout.flush()
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        sys.stdout.write("\r\n")
        sys.stdout.flush()
    return "\n".join(lines)


def get_interactive_input(prompt_str: str = "\nYOU > ", prefill: str = "") -> str:
    """
    Get interactive input from the user with full arrow-key editing,
    multiline support, persistent history, and tab completion.

    ``prefill`` seeds the editable input line — used by ``/listen``, which
    drops the STT transcript into the field so the user can correct it
    before pressing Enter.  It is ignored when stdin is not a terminal.
    """
    raw_input = ""

    if _HAS_PROMPT_TOOLKIT and _pt_session is not None:
        try:
            # prompt_toolkit supports ANSI escape codes in prompt via ANSI wrapper
            if prefill:
                raw_input = _pt_session.prompt(ANSI(prompt_str), default=prefill)
            else:
                raw_input = _pt_session.prompt(ANSI(prompt_str))
        except (EOFError, KeyboardInterrupt):
            raise
        except Exception:
            # Fallback to standard prompt
            raw_input = input(prompt_str)
    else:
        raw_input = _fallback_multiline_input(prompt_str, prefill=prefill)

    limit = _history_limit()
    if limit > 0:
        trim_history_file(limit=limit)
        if _HAS_READLINE and not _HAS_PROMPT_TOOLKIT:
            readline.set_history_length(limit)

    cleaned = raw_input.strip()
    if not cleaned:
        return ""
    return cleaned
