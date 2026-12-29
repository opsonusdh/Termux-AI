"""Headless one-shot mode — the scriptable entry of Termux-AI.

``python core -p "prompt"`` answers one prompt and exits; there is no
interactive chat loop, no STT/TTS and no terminal chrome.  This is the
primitive that unblocks cron jobs, CI and shell pipelines: every other
harness (Claude Code, OpenCode, Aider, Gemini CLI) has it, and scripts
now work the same way here.

Contract:

* ``run_one_shot(prompt)``            — fresh conversation (the chunk
  context boundary is moved forward first, like ``/session new``), one
  chat turn, the reply goes to stdout, exit code 0.
* ``run_one_shot(prompt, continue_session=True)`` — the same, but the
  active conversation is continued instead of reset (the chunk store is
  the conversation; the boundary in data/context_session.json is what
  ``--continue`` keeps).
* ``run_one_shot(prompt, agent=True)`` — one turn of the direct agent
  (``ask_agent``), with a fresh in-memory agent history.  The agent
  history is session-local, so ``--continue`` does not apply to it.

The reply is printed as the last block on stdout; everything the model
did on the way (tool calls, working trace) is printed above it, exactly
like the interactive loop shows it.  Exit codes: 0 answered, 1 the model
call failed, 130 interrupted.

Safety: ``TERMUX_AI_HEADLESS=1`` is set for the duration of the run
(and restored afterwards, so an in-process caller cannot leak the flag
into the host).  The permission gate reads it and *denies* a gated
action instead of blocking on a y/n prompt nobody can answer — a
headless run must fail closed, never hang.  Routine commands still run
under whatever autonomous level config.json selects, because those never
reach the interactive prompt.
"""
import os
import sys

_CORE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_CORE)
sys.dont_write_bytecode = True
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)
if _ROOT not in sys.path:
    sys.path.insert(1, _ROOT)

import context_manager as _cm
import core.runtime_log as runtime_log

from llm_client import ask_ai, ask_agent


def run_one_shot(prompt: str,
                 continue_session: bool = False,
                 agent: bool = False) -> int:
    """Answer exactly one prompt without the interactive UI.

    Returns the process exit code: 0 the reply was printed, 1 the model
    call failed, 130 the turn was interrupted.
    """
    prompt = (prompt or "").strip()
    if not prompt:
        print("[headless] no prompt given", file=sys.stderr)
        return 2

    # Never block on an interactive y/n nobody can answer.  The flag is
    # scoped to this run: run_one_shot() is importable and can be called
    # in-process, and a leaked TERMUX_AI_HEADLESS=1 would fail-close the
    # permission gate for everything the host process does afterwards.
    prior_headless = os.environ.get("TERMUX_AI_HEADLESS")
    os.environ["TERMUX_AI_HEADLESS"] = "1"
    try:
        return _run_one_shot_scoped(prompt, continue_session, agent)
    finally:
        if prior_headless is None:
            os.environ.pop("TERMUX_AI_HEADLESS", None)
        else:
            os.environ["TERMUX_AI_HEADLESS"] = prior_headless


def _run_one_shot_scoped(prompt: str, continue_session: bool,
                         agent: bool) -> int:
    """The body of run_one_shot(), with TERMUX_AI_HEADLESS already set."""

    runtime_log.log_note(
        f"headless run (pid {os.getpid()}, "
        f"{'agent' if agent else 'chat'}, "
        f"{'continue' if continue_session else 'fresh'})",
        "session",
    )

    if agent:
        runtime_log.log_user_input(prompt, source="agent")
        try:
            reply = ask_agent(prompt, history=None, voice=False)
        except KeyboardInterrupt:
            print("\n[headless] interrupted", file=sys.stderr)
            return 130
        except Exception as exc:
            print(f"[headless] agent turn failed: {exc}", file=sys.stderr)
            return 1
        runtime_log.log_assistant_reply(reply, agent=True)
        print(reply)
        return 0

    # Chat turn.  The chunk store is the conversation: a fresh one-shot
    # moves the context boundary forward (old chunks stay retrievable,
    # they just stop being injected), a continued one keeps it.
    if not continue_session:
        _cm.reset_context()
    runtime_log.log_user_input(prompt, source="headless")
    _cm.open_chunk(prompt)
    call_history = _cm.build_history()
    try:
        reply = ask_ai(prompt, history=call_history, voice=False)
    except KeyboardInterrupt:
        print("\n[headless] interrupted", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"[headless] turn failed: {exc}", file=sys.stderr)
        return 1
    runtime_log.log_assistant_reply(reply)
    _cm.close_chunk(reply)
    _cm.maybe_summarize_async()
    print(reply)
    return 0
