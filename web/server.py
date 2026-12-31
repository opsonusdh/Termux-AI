"""Flask adapter between the browser UI and Termux-AI's real LLM client."""
from __future__ import annotations

import argparse
import copy
import hmac
import importlib
import inspect
import ipaddress
import json
import os
import queue
import secrets
import threading
import time
import weakref
from urllib.parse import urlencode, urlsplit
from xml.sax.saxutils import escape

from flask_sock import Sock
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

from flask import (
    Flask,
    Response,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    g,
    session,
    stream_with_context,
    url_for,
)

import paths
from core import app_config
from core import confidential
from core import display_state
from core import notifier
from core import permissions
from core import runtime_log
from core import speech as speech_engine
from core.__main__ import VERSION
from core.slash_commands import public_commands
from .attachments import (
    MAX_ATTACHMENTS,
    UploadDisabledError,
    UploadLimitError,
    browse_device_files,
    cleanup_stale_browser_uploads,
    delete_browser_upload,
    device_file_roots,
    multimodal_prompt,
    normalize_attachments,
    reference_device_files,
    save_browser_uploads,
)
from .live import LiveBroker
from .sessions import SessionNotFoundError, SessionStore


MAX_MESSAGE_CHARS = 64_000
TRANSCRIPT_PAGE_SIZE = 5
_BOOLEAN_SETTINGS = {"speak", "autolisten", "notify", "show_details"}
_SETTING_KEYS = _BOOLEAN_SETTINGS | {"autonomous", "speech"}


def _json_object() -> dict:
    """Require a JSON object, including for cross-site request protection."""
    if not request.is_json:
        from werkzeug.exceptions import UnsupportedMediaType

        raise UnsupportedMediaType("Expected Content-Type: application/json")
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        from werkzeug.exceptions import BadRequest

        raise BadRequest("Expected a JSON object")
    return payload


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"


def _session_page(session: dict, before: str | None = None) -> dict:
    """Return one browser transcript page without changing the stored session."""
    messages = session.get("messages") or []
    end = len(messages)
    if before is not None:
        end = next(
            (index for index, message in enumerate(messages)
             if str(message.get("id")) == before),
            -1,
        )
        if end < 0:
            raise ValueError("Unknown earlier-message cursor")
    start = max(0, end - TRANSCRIPT_PAGE_SIZE)
    page = dict(session)
    page["messages"] = messages[start:end]
    page["has_older"] = start > 0
    page["next_before"] = messages[start].get("id") if start > 0 else None
    return page


def _publish_turn(publish, session_id: str, run_id: str, event: dict,
                  seq: int | None = None) -> None:
    """Mirror one turn event onto the shared WebSocket (best-effort).

    ``seq`` is the run's monotonic delta sequence at publish time; a device
    that attached from a snapshot carrying the same state can skip events
    at or below it instead of applying them twice.
    """
    if publish is None:
        return
    payload = {
        key: value for key, value in event.items()
        if key not in {"activity_items"}
    }
    envelope = {
        "type": "turn_event",
        "session_id": session_id,
        "run_id": run_id,
        "event": payload,
    }
    if seq is not None:
        envelope["seq"] = seq
    try:
        publish(envelope)
    except Exception:  # noqa: BLE001 — live fan-out must never fail the turn
        pass


def _readable_reasoning(metadata: dict) -> str:
    reasoning = metadata.get("reasoning")
    if reasoning:
        return str(reasoning).strip()
    details = metadata.get("reasoning_details")
    if isinstance(details, str):
        return details.strip()
    if isinstance(details, list):
        parts: list[str] = []
        for item in details:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("text"):
                parts.append(str(item["text"]))
        return "\n".join(parts).strip()
    return ""


def _public_settings(config: dict | None = None) -> dict:
    config = config if config is not None else app_config.load_config()
    raw_autonomous = config.get("autonomous", False)
    autonomous = permissions.normalize_autonomous_level(raw_autonomous)
    return {
        "speak": bool(config.get("tts_enabled", False)),
        "autolisten": bool(config.get("autolisten", False)),
        "notify": bool(config.get("notify", True)),
        "show_details": display_state.is_expanded(),
        "autonomous": autonomous,
        "upload_cap_bytes": app_config.browser_upload_limit_bytes(config),
        "history_max_entries": app_config.history_limit_entries(config),
        "speech": _speech_settings(config),
    }


def _speech_settings(config: dict) -> dict:
    """Describe the shared speech route without exposing provider credentials."""
    resolved = speech_engine.get_speech_settings(config)
    preferred = resolved.get("preferred") or {}
    edge = resolved["mode"] == "edge-tts"
    choices = [{
        "id": speech_engine.speech_model_id(slot),
        "label": str(slot.get("label") or slot["name"]),
        "voices": [str(voice) for voice in slot.get("voices", ())],
    } for slot in speech_engine.speech_models()]
    return {
        "mode": resolved["mode"],
        "label": "Edge TTS" if edge else str(preferred.get("label") or "Automatic"),
        "voice": resolved["edge_voice"] if edge else resolved["preferred_voice"],
        "selected": "edge-tts" if edge else resolved["preferred_id"],
        "edge_voice": resolved["edge_voice"],
        "choices": choices,
    }


def _permission_speech(requests) -> str:
    """One speakable sentence for a permission ask (reasons, not commands)."""
    reasons = "; ".join(str(why or "").strip() for _what, why in (requests or []) if str(why or "").strip())
    return f"Permission required. {reasons}" if reasons else "Permission required."


class WebPrompter:
    """Bridge the terminal permission gate and questions onto the web stream.

    Installed (thread-locally, by :class:`ChatRunner`) for the duration of a
    web turn.  Both blocking dialogs share one pending map keyed by an
    unguessable id:

    * ``_ask_permission`` emits a ``permission`` event and blocks until the
      browser POSTs the answer to ``/permission``.  A spurious answer
      (wrong id, stale session) never unblocks it; cancel denies — the gate
      fails closed, like an unanswered terminal prompt.
    * ``ask_user`` / ``confirm`` emit a ``question`` event and block until
      the browser POSTs to ``/question``.  Cancel returns None so the
      caller keeps its terminal fallback (``[USER CANCELLED]`` / default).

    Every ask carries a ``speak`` line: when the browser's /speak setting is
    on, it reads that aloud on every connected device, the way the terminal
    speaks the permission alert — spoken *reasons*, never raw commands.
    """

    def __init__(self, emit, cancel_event: threading.Event | None = None):
        self._emit = emit
        self._cancel = cancel_event
        self._lock = threading.Lock()
        self._pending: dict[str, threading.Event] = {}
        self._answers: dict[str, object] = {}

    def _wait(self, pid: str, event: threading.Event, fallback):
        """Block until answered or cancelled; the answer, or *fallback*."""
        while not event.wait(timeout=0.1):
            if self._cancel is not None and self._cancel.is_set():
                with self._lock:
                    self._pending.pop(pid, None)
                    self._answers.pop(pid, None)
                return fallback
        with self._lock:
            self._pending.pop(pid, None)
            return self._answers.pop(pid, fallback)

    def __call__(self, requests):
        pid = secrets.token_urlsafe(12)
        event = threading.Event()
        with self._lock:
            self._pending[pid] = event
        try:
            self._emit({
                "type": "permission", "id": pid,
                "requests": [{"what": what, "why": why} for what, why in requests],
                "speak": _permission_speech(requests),
            })
        except Exception:
            with self._lock:
                self._pending.pop(pid, None)
            return False, "Permission channel unavailable"
        approved = self._wait(pid, event, False)
        if approved:
            return True, "OK"
        if self._cancel is not None and self._cancel.is_set():
            return False, "Permission request aborted"
        return False, "Denied: explicit user denial"

    def ask_question(self, payload: dict):
        """Block on a browser question (``ask_user``/``confirm``).

        Returns the raw answer text, or None when the channel is gone or
        the turn was stopped — the caller then keeps its terminal fallback.
        """
        pid = secrets.token_urlsafe(12)
        event = threading.Event()
        with self._lock:
            self._pending[pid] = event
        prefix = "Confirmation needed. " if payload.get("confirm") else "Question. "
        try:
            self._emit({
                "type": "question", "id": pid,
                "question": str(payload.get("question") or ""),
                "options": [str(o) for o in (payload.get("options") or [])],
                "allow_custom": bool(payload.get("allow_custom", True)),
                "confirm": bool(payload.get("confirm")),
                "speak": prefix + str(payload.get("question") or ""),
            })
        except Exception:
            with self._lock:
                self._pending.pop(pid, None)
            return None
        return self._wait(pid, event, None)

    def reject(self, pid: str) -> bool:
        """Reject one pending ask and wake its waiter without an answer."""
        with self._lock:
            event = self._pending.pop(pid, None)
            self._answers.pop(pid, None)
        if event is None:
            return False
        event.set()
        return True

    def reject_all(self) -> None:
        """Fail closed every ask owned by this prompter and forget its answers."""
        with self._lock:
            pending = tuple(self._pending.values())
            self._pending.clear()
            self._answers.clear()
        for event in pending:
            event.set()

    def answer(self, pid: str, approved: bool) -> bool:
        """Record a permission answer; True when it matched a pending ask."""
        with self._lock:
            event = self._pending.get(pid)
            if event is None:
                return False
            self._answers[pid] = bool(approved)
        event.set()
        return True

    def answer_question(self, pid: str, text: str) -> bool:
        """Record a question answer; True when it matched a pending ask."""
        with self._lock:
            event = self._pending.get(pid)
            if event is None:
                return False
            self._answers[pid] = str(text or "")
        event.set()
        return True


class ChatRunner:
    """Run the synchronous production LLM path and emit web events.

    ``ask_ai`` is deliberately not wrapped or reimplemented.  Inference
    receives ``voice=False`` so the terminal never starts MPV; browser audio is
    streamed separately through the shared speech engine.  Native reasoning is
    kept separate from the answer.  Token deltas stream live (``delta``
    events) and permission asks are routed to the browser dialog through a
    :class:`WebPrompter` installed for the turn.

    Turns in different web sessions run independently.  Turns carrying the
    same session ID still share one lock as defense in depth behind the
    route's active-session reservation.  Callers that supply no session ID
    retain the original single-lock behavior.  Per-turn prompters are
    registered together and matched by their unguessable pending-ask IDs, so
    one session can never consume another session's browser answer.
    """

    def __init__(self):
        # Compatibility lock for direct callers that do not identify a web
        # session.  Session locks are weakly held: once every generator using
        # one finishes, the entry disappears instead of growing with history.
        self._lock = threading.Lock()
        self._session_locks = weakref.WeakValueDictionary()
        self._session_locks_guard = threading.Lock()
        self._client = None
        self._app = None
        self._prompters: dict[str, WebPrompter] = {}
        self._prompter_lock = threading.Lock()
        # Legacy sink kept for tests/callers that set it directly; the route
        # no longer uses it (it would cross-wire concurrent sessions).
        self.activity_sink: list[dict] | None = None

    def _get_client(self):
        if self._client is None:
            self._client = importlib.import_module("core.llm_client")
        return self._client

    def _turn_lock(self, session_id: str | None) -> threading.Lock:
        """Return the live lock for one session, or the legacy default lock."""
        if session_id is None:
            return self._lock
        key = str(session_id)
        with self._session_locks_guard:
            lock = self._session_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._session_locks[key] = lock
            return lock

    def answer_permission(self, pid: str, approved: bool,
                          session_id: str | None = None) -> bool:
        with self._prompter_lock:
            if session_id is not None:
                prompters = (self._prompters.get(str(session_id)),)
            else:
                prompters = tuple(self._prompters.values())
        return any(prompter.answer(pid, approved)
                   for prompter in prompters if prompter is not None)

    def answer_question(self, pid: str, text: str,
                        session_id: str | None = None) -> bool:
        with self._prompter_lock:
            if session_id is not None:
                prompters = (self._prompters.get(str(session_id)),)
            else:
                prompters = tuple(self._prompters.values())
        return any(prompter.answer_question(pid, text)
                   for prompter in prompters if prompter is not None)

    def stream(
        self,
        prompt: str | list[dict],
        history: list[dict],
        mode: str,
        cancel_event: threading.Event | None = None,
        *,
        publish=None,
        on_activity=None,
        session_id: str | None = None,
    ):
        """Yield events for one turn, incl. live deltas and permission asks.

        ``publish(event)`` (optional) receives every event the moment it
        happens — including from the inference worker thread — so the route
        can fan it out to all devices over WebSocket.  ``on_activity`` is
        called after each delta classification with the running state
        (items / pending narration / live text / model) so the route can
        keep the per-run snapshot a reload attaches to.  ``session_id`` scopes
        mutual exclusion; different IDs never wait for one another.
        """
        turn_lock = self._turn_lock(session_id)
        if turn_lock.locked():
            yield {"type": "status", "status": "queued"}
            if publish is not None:
                publish({"type": "status", "status": "queued"})
        while True:
            if cancel_event is not None and cancel_event.is_set():
                yield {"type": "cancelled", "status": "stopped"}
                return
            if turn_lock.acquire(timeout=0.1):
                break
        # Deltas and permission events are produced on the inference thread,
        # so they travel through a queue to this generator.
        events: "queue.Queue[dict]" = queue.Queue()
        # Ordered live activity for this turn (thinking/working/tool items),
        # built as deltas arrive so a stop/error keeps the partial trace.
        activity_items: list[dict] = []
        activity_pending: list[str] = []  # narration not yet classified
        # Sticky copy of the newest working segment for the browser's
        # .message-content note: classifying ``activity_pending`` into
        # the timeline must not clear it (the trace stays visible until
        # a newer trace replaces it or the final answer flushes it).
        activity_note: list[str] = []
        # Deliberately no "live_text" accumulator: a raw content delta is
        # not yet known to be answer or narration (classification happens at
        # the tool_call boundary, like the terminal).  Snapshots carry only
        # ``pending_working`` — the newest unclassified segment.  The
        # browser shows its sticky copy (``live_note``) inside
        # .message-content.markdown until a newer trace or the final
        # answer replaces it; classifying the segment into the blob
        # timeline never clears the note early.

        def emit(event: dict) -> None:
            if publish is not None:
                publish(event)
            events.put(event)

        def _progress(drop_pending: bool = False) -> None:
            if on_activity is None:
                return
            try:
                on_activity({
                    # Deep-copy: the list keeps mutating after publication,
                    # and a snapshot must show the timeline as of *this*
                    # _progress call, not the final one.
                    "activity_items": _copy_activity_items(activity_items),
                    # ``drop_pending`` (final answer): report the pending
                    # segment as answered so no reload resurrects it, but
                    # keep ``live_note``'s counterpart empty too — the run
                    # is over and the final message replaces the note.
                    "pending_working": "" if drop_pending else "".join(activity_pending),
                    "live_note": "" if drop_pending else "".join(activity_note),
                    "live_model": getattr(on_delta, "_model", "") or "",
                })
            except Exception:  # noqa: BLE001 — snapshot bookkeeping only
                pass

        def _push(item: dict) -> None:
            activity_items.append(item)
            if self.activity_sink is not None:
                self.activity_sink.append(item)

        def _flush_pending_working() -> None:
            text = "".join(activity_pending).strip()
            activity_pending.clear()
            if text:
                _push({"kind": "working", "text": text})

        def on_delta(kind: str, text: str) -> None:
            _progress()
            if kind == "reasoning":
                # Narration buffered before this reasoning burst belongs
                # before it in the timeline (terminal order); flush first.
                _flush_pending_working()
                if text:
                    if (activity_items and activity_items[-1].get("kind") == "thinking"
                            and activity_items[-1].get("model") == getattr(on_delta, "_model", "")):
                        activity_items[-1]["text"] += text
                    else:
                        _push({"kind": "thinking", "text": text,
                               "model": getattr(on_delta, "_model", "")})
            elif kind == "reasoning_model":
                on_delta._model = text or ""
            elif kind == "content":
                if not activity_pending and activity_note:
                    activity_note.clear()
                activity_pending.append(text or "")
                activity_note.append(text or "")
                _progress()
                emit({"type": "delta", "kind": kind, "text": text})
                return
            elif kind == "tool_call":
                _flush_pending_working()
                detail = {}
                parsed_dict = False
                try:
                    parsed = json.loads(text or "{}")
                    if isinstance(parsed, dict):
                        detail = parsed
                        parsed_dict = True
                    else:
                        detail = {"name": text or ""}
                except (TypeError, ValueError):
                    detail = {"name": text or ""}
                name = str(detail.get("name") or text or "tool")
                item = {
                    "kind": "tool",
                    "name": name,
                    "summary": str(detail.get("summary") or ""),
                    "output": "",
                    "complete": False,
                    "id": detail.get("id"),
                }
                if name == "shell" and detail.get("command") is not None:
                    item["command"] = confidential.redact_credentials(
                        str(detail.get("command") or "")
                    )
                elif name == "find_replace":
                    if detail.get("find") is not None:
                        item["find"] = confidential.redact_credentials(
                            str(detail.get("find") or "")
                        )
                    if detail.get("replace") is not None:
                        item["replace"] = confidential.redact_credentials(
                            str(detail.get("replace") or "")
                        )
                _push(item)
                # Publish the flushed timeline before emitting: without this
                # the snapshot still shows pre-flush pending/note values, and
                # a WS snapshot overwrites the origin tab's sticky note.
                _progress()
                emit_text = text
                if parsed_dict:
                    safe_detail = {
                        "name": item["name"],
                        "summary": item["summary"],
                        "id": item["id"],
                    }
                    for key in ("command", "find", "replace"):
                        if key in item:
                            safe_detail[key] = item[key]
                    emit_text = json.dumps(safe_detail, ensure_ascii=False)
                emit({"type": "delta", "kind": kind, "text": emit_text})
                return
            elif kind == "tool_result":
                detail = {}
                try:
                    detail = json.loads(text or "{}")
                except (TypeError, ValueError):
                    detail = {}
                for item in reversed(activity_items):
                    if item.get("kind") == "tool" and not item.get("complete"):
                        item["output"] = str(detail.get("output") or "")
                        item["complete"] = True
                        break
                _progress()
                emit({"type": "delta", "kind": kind, "text": text})
                return
            _progress()
            emit({"type": "delta", "kind": kind, "text": text})

        def run_turn() -> None:
            from core import permissions, tools as _tools
            # Never inherit a prompt channel left by an aborted turn on a
            # reused inference thread.
            permissions.set_prompter(None)
            _tools.set_question_prompter(None)
            prompter = WebPrompter(emit, cancel_event)
            prompter_key = str(session_id) if session_id is not None else ""
            with self._prompter_lock:
                self._prompters[prompter_key] = prompter
            permissions.set_prompter(prompter)
            _tools.set_question_prompter(prompter.ask_question)
            try:
                client = self._get_client()
                web_history = _web_history(history)
                ask = client.ask_agent if mode == "agent" else client.ask_ai
                # Peek at the signature instead of try/except TypeError: a
                # TypeError raised *inside* the turn must not be mistaken
                # for "no streaming kwarg" and retried.
                import inspect
                kwargs = {"history": web_history, "voice": False}
                if "on_delta" in inspect.signature(ask).parameters:
                    kwargs["on_delta"] = on_delta
                if "should_cancel" in inspect.signature(ask).parameters:
                    kwargs["should_cancel"] = cancel_event
                answer = ask(prompt, **kwargs)
                metadata = client.get_last_response_metadata()
                _flush_pending_working()
                activity_note.clear()
                # The final snapshot keeps the classified pending segment
                # but drops the note: the authoritative answer replaces
                # the live note wholesale, and a reload must not resurrect
                # narration as a pending segment either.
                _progress(drop_pending=True)
                if isinstance(metadata, dict) and metadata.get("activity_items"):
                    activity_items[:] = metadata["activity_items"]
                    if self.activity_sink is not None:
                        self.activity_sink[:] = _copy_activity_items(activity_items)
                emit({"type": "reply", "content": answer, "metadata": metadata})
            except BaseException as exc:  # noqa: BLE001 — reported on the stream
                # TurnCancelled (browser Stop) is a stop, never an error:
                # flagged so the stream loop settles the turn at once with
                # whatever trace exists, exactly as Ctrl+C does.  Resolved
                # lazily: a fake client may not carry the class at all.
                try:
                    cancelled = client.TurnCancelled
                except Exception:
                    cancelled = None
                if cancelled is not None and isinstance(exc, cancelled):
                    emit({"_cancelled": True})
                else:
                    emit({"_error": exc})
            finally:
                permissions.set_prompter(None)
                _tools.set_question_prompter(None)
                prompter.reject_all()
                with self._prompter_lock:
                    if self._prompters.get(prompter_key) is prompter:
                        self._prompters.pop(prompter_key, None)
                events.put(None)

        worker = threading.Thread(target=run_turn, daemon=True)
        try:
            if publish is not None:
                publish({"type": "status", "status": "thinking"})
            yield {"type": "status", "status": "thinking"}
            worker.start()
            while True:
                event = events.get()
                if event is None:
                    break
                if cancel_event is not None and cancel_event.is_set():
                    events.queue.clear()
                    _flush_pending_working()
                    payload = {"type": "cancelled", "status": "stopped"}
                    if activity_items:
                        payload["activity_items"] = _copy_activity_items(activity_items)
                    yield payload
                    return
                if event.get("_cancelled"):
                    _flush_pending_working()
                    activity_note.clear()
                    payload = {"type": "cancelled", "status": "stopped"}
                    if activity_items:
                        payload["activity_items"] = _copy_activity_items(activity_items)
                    yield payload
                    return
                if "_error" in event:
                    exc = event["_error"]
                    runtime_log.log_note(f"web inference failed: {exc}", "error")
                    _flush_pending_working()
                    activity_note.clear()
                    payload = {"type": "error", "error": str(exc)}
                    if activity_items:
                        payload["activity_items"] = _copy_activity_items(activity_items)
                    error_message = _record_error_message(self._app, session_id, exc)
                    if error_message is not None:
                        payload["message"] = error_message
                    yield payload
                    continue
                yield event
                if event.get("type") == "reply":
                    break
        finally:
            turn_lock.release()


def _copy_activity_items(items: list[dict]) -> list[dict]:
    """Deep-copy collected live activity so callers cannot mutate the run."""
    return json.loads(json.dumps(items or [], ensure_ascii=False, default=str))


def _record_stopped_message(app: Flask, session_id: str) -> dict | None:
    """Persist one non-model status entry and suppress a late assistant reply."""
    with app.config["ACTIVE_SESSIONS_LOCK"]:
        run = app.config["ACTIVE_RUNS"].get(session_id)
        if run is None or run.get("reply_saved"):
            return None
        run["cancel"].set()
        if run.get("stopped_message") is None:
            run["stopped_message"] = app.config["SESSION_STORE"].add_message(
                session_id, "status", "Stopped by user",
            )
            # Keep whatever trace was gathered before the stop on the status
            # line, so the partial work stays visible instead of vanishing.
            partial = run.get("activity_items") or []
            if partial:
                updated = app.config["SESSION_STORE"].attach_activity(
                    session_id, run["stopped_message"]["id"], partial,
                )
                if updated is not None:
                    run["stopped_message"] = updated
        return run["stopped_message"]


def _record_error_message(app: Flask, session_id: str, error: BaseException) -> dict | None:
    """Persist one failed status entry with the trace gathered before the error."""
    if app is None or not session_id:
        return None
    with app.config["ACTIVE_SESSIONS_LOCK"]:
        run = app.config["ACTIVE_RUNS"].get(session_id)
        if run is None or run.get("reply_saved"):
            return None
        if run.get("error_message") is None:
            run["error_message"] = app.config["SESSION_STORE"].add_message(
                session_id, "status", f"Error: {error}",
            )
            partial = run.get("activity_items") or []
            if partial:
                updated = app.config["SESSION_STORE"].attach_activity(
                    session_id, run["error_message"]["id"], partial,
                )
                if updated is not None:
                    run["error_message"] = updated
        return run["error_message"]


def _activity_snapshot(app: Flask) -> dict:
    """Public live state shared by HTTP fallback and WebSocket snapshots."""
    with app.config["ACTIVE_SESSIONS_LOCK"]:
        active = [{
            "session_id": session_id,
            "started_at": run["started_at"],
            "cancelling": run["cancel"].is_set(),
        } for session_id, run in app.config["ACTIVE_RUNS"].items()]
    active.sort(key=lambda item: item["started_at"])
    return {
        "active": active,
        "active_sessions": [item["session_id"] for item in active],
        "live": _live_state(app),
        "sessions": app.config["SESSION_STORE"].list_sessions(),
    }


def _sync_prompt_state(run: dict, *, update_label: bool = False) -> None:
    """Derive legacy prompt snapshots from the run's ordered prompt queue."""
    prompts = run.setdefault("prompts", [])
    for kind in ("permission", "question"):
        run[kind] = copy.deepcopy(next(
            (prompt for prompt in prompts if prompt.get("type") == kind), None,
        ))
    if not update_label:
        return
    if prompts:
        run["label"] = ("Waiting for permission" if prompts[0].get("type") == "permission"
                        else "Waiting for your answer")
    elif run.get("label") in {"Waiting for permission", "Waiting for your answer"}:
        run["label"] = "Working"


def _live_state(app: Flask) -> dict:
    """Per-run live buffer snapshot for every active session.

    This is what makes an in-flight turn survive a reload or a second
    device: the snapshot carries the ordered activity items gathered so
    far plus the pending (unclassified) narration, so an attaching
    browser can rebuild the Working blob exactly where the turn is.
    """
    with app.config["ACTIVE_SESSIONS_LOCK"]:
        runs = []
        for session_id, run in app.config["ACTIVE_RUNS"].items():
            with run["state_lock"]:
                _sync_prompt_state(run)
                runs.append({
                    "session_id": session_id,
                    "run_id": run["id"],
                    "seq": run["seq"],
                    "started_at": run["started_at"],
                    "cancelling": run["cancel"].is_set(),
                    "label": run.get("label") or "Working",
                    "live_model": run.get("live_model") or "",
                    "pending_working": run.get("pending_working") or "",
                    "live_note": run.get("live_note") or "",
                    "activity_items": _copy_activity_items(run.get("activity_items") or []),
                    "prompt": run.get("prompt") or "",
                    "user_message": run.get("user_message"),
                    "prompts": copy.deepcopy(run.get("prompts") or []),
                    "permission": copy.deepcopy(run.get("permission")),
                    "question": copy.deepcopy(run.get("question")),
                })
    runs.sort(key=lambda item: item["started_at"])
    return {
        "runs": runs,
        "active_sessions": [item["session_id"] for item in runs],
    }


def _live_fingerprint(app: Flask) -> tuple:
    """Cheap local change detection; no HTTP requests or transcript parsing."""
    with app.config["ACTIVE_SESSIONS_LOCK"]:
        active = tuple(sorted(
            (session_id, run["started_at"], run["seq"], run["cancel"].is_set(),
             bool(run.get("reply_saved")))
            for session_id, run in app.config["ACTIVE_RUNS"].items()
        ))
    try:
        stat = os.stat(paths.CONFIG_FILE)
        config = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        config = None
    return active, config, app.config["SESSION_STORE"].live_fingerprint()


def _web_history(history: list[dict]) -> list[dict]:
    """Add the browser-only system addendum without changing terminal prompts."""
    prompt_path = os.path.join(paths.CORE_DIR, "WEB_PROMPT.md")
    with open(prompt_path, encoding="utf-8") as handle:
        web_prompt = handle.read().strip()
    return [{"role": "system", "content": web_prompt}, *history]


def _cleanup_stale_uploads(app: Flask, force: bool = False) -> None:
    """Lazily reap abandoned uploads while preserving every session reference."""
    now = time.time()
    if not force and now - app.config["LAST_UPLOAD_CLEANUP"] < 300:
        return
    lock = app.config["UPLOAD_CLEANUP_LOCK"]
    if not lock.acquire(blocking=False):
        return
    try:
        store: SessionStore = app.config["SESSION_STORE"]
        protected = set()
        for summary in store.list_sessions():
            record = store.get_session(summary["id"])
            for message in record.get("messages", []):
                for item in message.get("attachments", []):
                    if item.get("temporary") is True:
                        protected.add(item["path"])
        cleanup_stale_browser_uploads(protected)
        app.config["LAST_UPLOAD_CLEANUP"] = now
    finally:
        lock.release()


def create_app(
    test_config: dict | None = None,
    *,
    session_store: SessionStore | None = None,
    runner=None,
    access_token: str | None = None,
    trusted_hosts: list[str] | None = None,
    loopback_only: bool = False,
    trust_proxy: bool = False,
) -> Flask:
    """Create the browser interface without starting inference at import time."""
    app = Flask(__name__)
    display_state.configure(paths.CONFIG_FILE)
    app.config.update(
        SESSION_STORE=session_store or SessionStore(),
        CHAT_RUNNER=runner or ChatRunner(),
        ACTIVE_SESSIONS=set(),
        ACTIVE_RUNS={},
        ACTIVE_SESSIONS_LOCK=threading.Lock(),
        FILE_PICKER_LOCK=threading.Lock(),
        UPLOAD_CLEANUP_LOCK=threading.Lock(),
        LAST_UPLOAD_CLEANUP=0.0,
        DEVICE_FILE_ROOTS=None,
        SPEECH_TICKETS={},
        SPEECH_TICKETS_LOCK=threading.Lock(),
        ACCESS_TOKEN=access_token or "",
        LOOPBACK_ONLY=bool(loopback_only),
        MAX_CONTENT_LENGTH=None,
        SEND_FILE_MAX_AGE_DEFAULT=0,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
    )
    # A random per-process key protects the optional remote-access login
    # cookie.  Restarting simply asks for the launch URL's token again.
    app.config["CHAT_RUNNER"]._app = app
    app.secret_key = secrets.token_bytes(32)
    if trusted_hosts is not None:
        app.config["TRUSTED_HOSTS"] = trusted_hosts
    if test_config:
        app.config.update(test_config)
    if trust_proxy:
        # Opt in only when the operator's reverse proxy strips and rewrites
        # forwarding headers. Direct client-supplied XFF is ignored by default.
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1)

    broker = LiveBroker(
        snapshot=lambda: {"settings": _public_settings(), "activity": _activity_snapshot(app)},
        fingerprint=lambda: _live_fingerprint(app),
    )
    app.config["LIVE_BROKER"] = broker
    sock = Sock(app)

    @app.before_request
    def protect_browser_access():
        g.csp_nonce = secrets.token_urlsafe(18)
        if request.path == "/ws" and not _same_origin_request():
            return jsonify(error="Cross-site WebSocket connections are not allowed"), 403
        # Werkzeug 3.1's TRUSTED_HOSTS parser cannot match bracketed IPv6
        # literals.  Check the loopback boundary ourselves instead of making
        # http://[::1] unusable or dropping Host validation entirely.
        if app.config.get("LOOPBACK_ONLY") and not _is_loopback(_request_hostname(request.host)):
            return jsonify(error="Only loopback hosts are allowed"), 400
        if request.path == "/api/files/upload":
            cap = app_config.browser_upload_limit_bytes()
            request.max_content_length = max(1, cap) * MAX_ATTACHMENTS + 1_048_576
        else:
            request.max_content_length = (MAX_MESSAGE_CHARS * 4) + 16_384
        if request.method in {"POST", "PATCH", "PUT", "DELETE"}:
            if request.headers.get("Sec-Fetch-Site", "").casefold() == "cross-site":
                return jsonify(error="Cross-site requests are not allowed"), 403
        token = app.config.get("ACCESS_TOKEN")
        if (not token or request.blueprint == "static" or request.path.startswith("/static/")
                or request.path == "/sitemap.xml"):
            return None
        supplied = request.headers.get("X-Termux-AI-Token", "")
        if supplied and hmac.compare_digest(str(supplied), str(token)):
            return None
        if session.get("orion_web_authenticated") is True:
            return None
        if request.path == "/auth":
            return None
        if request.path == "/":
            launch_token = request.args.get("token", "")
            if launch_token and hmac.compare_digest(str(launch_token), str(token)):
                session["orion_web_authenticated"] = True
                return redirect(url_for("index"))
            error = "That launch link is not valid. Enter the token manually." if launch_token else ""
            return render_template("auth.html", version=VERSION, error=error), 401
        if request.path.startswith("/api/"):
            return jsonify(error="A valid browser access token is required"), 401
        return render_template("auth.html", version=VERSION, error=""), 401

    @app.after_request
    def security_headers(response: Response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            f"script-src 'self' 'nonce-{g.csp_nonce}'; "
            "style-src 'self' 'unsafe-inline' https:; "
            "font-src 'self' data: https:; "
            "img-src 'self' data: blob: https:; connect-src 'self'; "
            "media-src 'self' blob:; object-src 'none'; base-uri 'none'; "
            "frame-src 'self'; frame-ancestors 'none'; form-action 'self'"
        )
        if request.method in {"POST", "PATCH", "PUT", "DELETE"} and request.path.startswith("/api/"):
            broker.notify()
        if (request.path.startswith("/api/") or request.path.startswith("/sessions/")
                or request.path in {"/", "/expand", "/auth", "/sessions"}):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.errorhandler(HTTPException)
    def http_error(exc: HTTPException):
        """Keep API errors machine-readable, including malformed JSON bodies."""
        if request.path.startswith("/api/"):
            return jsonify(error=exc.description), exc.code
        return exc

    @app.errorhandler(SessionNotFoundError)
    def missing_session(_exc):
        return jsonify(error="Chat not found"), 404

    @app.errorhandler(UploadLimitError)
    def upload_too_large(exc):
        return jsonify(error=str(exc)), 413

    @app.errorhandler(UploadDisabledError)
    def upload_disabled(exc):
        return jsonify(error=str(exc)), 403

    @app.errorhandler(ValueError)
    def invalid_value(exc):
        return jsonify(error=str(exc)), 400

    @app.get("/")
    def index():
        return render_template("index.html", version=VERSION, csp_nonce=g.csp_nonce)

    @app.get("/expand")
    def expanded_index():
        """Compatibility URL; live disclosure state remains globally shared."""
        return render_template("index.html", version=VERSION, csp_nonce=g.csp_nonce)

    @app.get("/sessions")
    def session_library_index():
        """Dedicated session library page (same app shell, library view)."""
        return render_template("index.html", version=VERSION, csp_nonce=g.csp_nonce)

    @app.get("/sessions/<session_id>/")
    def saved_session_index(session_id: str):
        """Serve a canonical saved-chat deep link, or 404 for an unknown id.

        The session's title rides along as boot_title so the shell can
        paint the session page (atom loading state) from first render,
        before app.js boots, instead of flashing the new-chat empty state
        and jumping into the session."""
        record = app.config["SESSION_STORE"].get_session(session_id)
        boot_title = str(record.get("title") or "").strip()
        return render_template(
            "index.html", version=VERSION, csp_nonce=g.csp_nonce, boot_title=boot_title,
        )

    @app.get("/sitemap.xml")
    def sitemap_index():
        """Serve sitemap.xml for crawlers; public app pages only."""
        base = request.host_url.rstrip("/")
        pages = ("/", "/expand", "/sessions")
        entries = "".join(
            f"<url><loc>{escape(base + path)}</loc></url>\n" for path in pages
        )
        document = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            f"{entries}</urlset>\n"
        )
        return Response(document, mimetype="application/xml")

    @app.route("/auth", methods=["GET", "POST"])
    def auth():
        if not app.config.get("ACCESS_TOKEN") or session.get("orion_web_authenticated") is True:
            return redirect(url_for("index"))
        error = ""
        status = 200
        if request.method == "POST":
            supplied = request.form.get("token", "")
            if supplied and hmac.compare_digest(str(supplied), str(app.config["ACCESS_TOKEN"])):
                session["orion_web_authenticated"] = True
                return redirect(url_for("index"))
            error = "That token did not match. Paste the token printed in the terminal."
            status = 401
        return render_template("auth.html", version=VERSION, error=error), status

    @app.get("/api/health")
    def health():
        return jsonify(status="ok", version=VERSION)

    @sock.route("/ws")
    def live_socket(ws):
        # The normal cookie/token gate runs before this upgrade. The socket
        # carries no provider credentials and exposes only public UI state.
        broker.serve(ws)

    @app.get("/api/live")
    def live_snapshot():
        """Manual compatibility snapshot; the browser itself never polls this."""
        return jsonify(settings=_public_settings(), activity=_activity_snapshot(app))

    @app.get("/api/bootstrap")
    def bootstrap():
        store: SessionStore = app.config["SESSION_STORE"]
        return jsonify(
            version=VERSION,
            settings=_public_settings(),
            sessions=store.list_sessions(),
            activity=_activity_snapshot(app),
            commands=public_commands(),
            host_storage=[{"id": root["id"], "name": root["name"]} for root in device_file_roots(
                custom_roots=app.config.get("DEVICE_FILE_ROOTS"),
            )],
            attachments={
                "remote": not _is_loopback(request.remote_addr or ""),
                "same_device": _is_loopback(request.remote_addr or ""),
                "picker": "upload" if not _is_loopback(request.remote_addr or "") else "device",
                "max_bytes": app_config.browser_upload_limit_bytes(),
            },
        )

    @app.route("/api/settings", methods=["GET", "PATCH"])
    def settings():
        if request.method == "GET":
            return jsonify(settings=_public_settings())
        payload = _json_object()
        if not payload or any(key not in _SETTING_KEYS for key in payload):
            return jsonify(error="No supported settings were supplied"), 400
        updates: dict = {}
        for key in _BOOLEAN_SETTINGS & payload.keys():
            value = payload[key]
            if type(value) is not bool:
                return jsonify(error=f"{key} must be true or false"), 400
            updates["tts_enabled" if key == "speak" else key] = value
        if "autonomous" in payload:
            level = payload["autonomous"]
            levels = {"off", "semi", "full", "full-trust"}
            if level not in levels:
                return jsonify(error="autonomous must be off, semi, full, or full-trust"), 400
            updates["autonomous"] = {
                "off": False,
                "semi": "semi",
                "full": True,
                "full-trust": "full-trust",
            }[level]
        if "speech" in payload:
            speech = payload["speech"]
            if not isinstance(speech, dict) or any(key not in {"model", "voice", "edge_voice"} for key in speech):
                return jsonify(error="speech must contain model, voice, and edge_voice"), 400
            selected = speech_engine.resolve_model_choice(
                str(speech.get("model") or ""), speech_engine.speech_models(),
            )
            if selected is None:
                return jsonify(error="Choose a registered speech model or edge-tts"), 400
            settings = speech_engine.get_speech_settings(app_config.load_config())
            voices = dict(settings["voices"])
            edge_voice = str(speech.get("edge_voice") or settings["edge_voice"]).strip()
            if not edge_voice or len(edge_voice) > 120:
                return jsonify(error="Edge voice must be between 1 and 120 characters"), 400
            updates["edge_tts_voice"] = edge_voice
            if selected == "edge-tts":
                updates["speech_provider"] = "edge-tts"
            else:
                route = speech_engine.speech_model_id(selected)
                current_voice = voices.get(route) or str(selected.get("default_voice") or "")
                voice = speech_engine.resolve_voice_choice(
                    str(speech.get("voice") or ""), selected, current_voice,
                )
                if voice is None:
                    return jsonify(error="Choose one of the selected model's registered voices"), 400
                voices[route] = voice
                updates.update({
                    "speech_provider": "auto",
                    "speech_model": route,
                    "speech_voices": voices,
                })
        details = updates.pop("show_details", None)
        if details is not None:
            display_state.set_expanded(details)
        stored = app_config.save_config(**updates) if updates else app_config.load_config()
        return jsonify(settings=_public_settings(stored))

    @app.get("/api/files/browse")
    def browse_local_files():
        """List host files for the same-device picker; never return file bytes."""
        if not _is_loopback(request.remote_addr or ""):
            return jsonify(error="Device file references are available only in a browser on the host"), 403
        listing = browse_device_files(
            root_id=str(request.args.get("root") or "home"),
            path=str(request.args.get("path") or ""),
            custom_roots=app.config.get("DEVICE_FILE_ROOTS"),
        )
        return jsonify(**listing)

    @app.post("/api/files/pick")
    def pick_file_references():
        """Validate selected host files and return references without copying."""
        if not _is_loopback(request.remote_addr or ""):
            return jsonify(error="Use the remote file upload picker instead"), 403
        payload = _json_object()
        files = reference_device_files(
            payload.get("paths"), custom_roots=app.config.get("DEVICE_FILE_ROOTS"),
        )
        return jsonify(files=files)

    @app.post("/api/files/upload")
    def upload_remote_files():
        """Stage remote browser files on the host within the shared size cap."""
        if _is_loopback(request.remote_addr or ""):
            return jsonify(error="This browser is on the host; choose device file references instead"), 400
        _cleanup_stale_uploads(app, force=True)
        cap = app_config.browser_upload_limit_bytes()
        files = save_browser_uploads(request.files.getlist("files"), cap)
        return jsonify(files=files, max_bytes=cap), 201

    @app.delete("/api/files/upload")
    def discard_remote_file():
        """Remove an unused staged upload without allowing arbitrary deletion."""
        payload = _json_object()
        candidate = str(payload.get("path") or "")
        if not candidate:
            return jsonify(error="An uploaded file path is required"), 400
        store: SessionStore = app.config["SESSION_STORE"]
        real_candidate = os.path.realpath(candidate)
        for summary in store.list_sessions():
            record = store.get_session(summary["id"])
            for message in record.get("messages", []):
                for item in message.get("attachments", []):
                    if item.get("temporary") and os.path.realpath(item["path"]) == real_candidate:
                        return jsonify(error="This upload is referenced by a saved conversation"), 409
        removed = delete_browser_upload(candidate)
        return jsonify(removed=removed)

    @app.post("/api/commands")
    def run_draft_slash_command():
        """Run global commands without creating an empty session record."""
        payload = _json_object()
        command = payload.get("command", "")
        if not isinstance(command, str) or not command.strip():
            return jsonify(error="Enter a slash command"), 400
        if len(command) > MAX_MESSAGE_CHARS:
            return jsonify(error="Command is too long"), 400
        from .commands import execute_command

        store: SessionStore = app.config["SESSION_STORE"]
        result = execute_command(store, None, command)
        if result.get("session") is not None:
            result["session"] = _session_page(result["session"])
        config = result.pop("config", None)
        return jsonify(
            **result,
            settings=_public_settings(config),
            sessions=store.list_sessions(),
        )

    @app.post("/api/sessions/<session_id>/command")
    def run_slash_command(session_id: str):
        """Run a shared slash command without adding it to model history."""
        payload = _json_object()
        command = payload.get("command", "")
        if not isinstance(command, str) or not command.strip():
            return jsonify(error="Enter a slash command"), 400
        if len(command) > MAX_MESSAGE_CHARS:
            return jsonify(error="Command is too long"), 400
        with app.config["ACTIVE_SESSIONS_LOCK"]:
            if session_id in app.config["ACTIVE_SESSIONS"]:
                return jsonify(error="Wait for the current reply before running a command"), 409
        from .commands import execute_command

        store: SessionStore = app.config["SESSION_STORE"]
        result = execute_command(store, session_id, command)
        if result.get("session") is not None:
            result["session"] = _session_page(result["session"])
        command_messages = []
        command_session = None
        try:
            store.get_session(session_id)
        except SessionNotFoundError:
            pass  # /session delete removed the exchange together with its chat.
        else:
            command_messages = [
                store.add_message(session_id, "user", command, display_only=True),
                store.add_message(
                    session_id, "assistant", result.get("message") or "Command completed.",
                    display_only=True,
                ),
            ]
            command_session = _session_page(store.get_session(session_id))
            if result.get("session", {}).get("id") == session_id:
                result["session"] = command_session
        config = result.pop("config", None)
        return jsonify(
            **result,
            command_messages=command_messages,
            command_session=command_session,
            settings=_public_settings(config),
            sessions=store.list_sessions(),
        )

    def discard_speech_ticket(ticket: str) -> None:
        with app.config["SPEECH_TICKETS_LOCK"]:
            entry = app.config["SPEECH_TICKETS"].pop(ticket, None)
        if entry:
            entry["asset"].cleanup()

    @app.post("/api/speech")
    def speech_audio():
        """Render one complete shared speech asset for reliable browser replay."""
        payload = _json_object()
        message = payload.get("message", "")
        transport = payload.get("transport", "asset")
        if not isinstance(message, str):
            return jsonify(error="message must be a string"), 400
        if not message.strip():
            return jsonify(error="message cannot be blank"), 400
        if len(message) > MAX_MESSAGE_CHARS:
            return jsonify(error=f"Messages are limited to {MAX_MESSAGE_CHARS} characters"), 400
        if transport not in {"asset", "url", "stream"}:
            return jsonify(error="transport must be asset"), 400
        from .speech import SpeechUnavailableError, render_speech_asset

        try:
            asset = render_speech_asset(message)
        except SpeechUnavailableError as exc:
            return jsonify(error=str(exc)), 503

        now = time.monotonic()
        with app.config["SPEECH_TICKETS_LOCK"]:
            tickets = app.config["SPEECH_TICKETS"]
            expired = [key for key, entry in tickets.items() if entry["expires"] <= now]
            for key in expired:
                tickets.pop(key)["asset"].cleanup()
            while len(tickets) >= 4:
                oldest = next(iter(tickets))
                tickets.pop(oldest)["asset"].cleanup()
            ticket = secrets.token_urlsafe(24)
            tickets[ticket] = {
                "asset": asset, "expires": now + 300, "active": False,
            }
        return jsonify(
            url=url_for("speech_audio_ticket", ticket=ticket),
            expires_in=300,
            content_type=asset.content_type,
            size=asset.size,
            provider=asset.headers.get("X-Speech-Provider", ""),
        )

    @app.get("/api/speech/<ticket>")
    def speech_audio_ticket(ticket: str):
        with app.config["SPEECH_TICKETS_LOCK"]:
            entry = app.config["SPEECH_TICKETS"].get(ticket)
            if not entry:
                return jsonify(error="This audio link has expired"), 404
            if entry["expires"] <= time.monotonic():
                app.config["SPEECH_TICKETS"].pop(ticket, None)
                entry["asset"].cleanup()
                return jsonify(error="This audio link has expired"), 410
            if entry.get("active"):
                return jsonify(error="This audio asset is already being read"), 409
            entry["active"] = True
            asset = entry["asset"]

        response = send_file(
            asset.path,
            mimetype=asset.content_type,
            as_attachment=False,
            conditional=False,
            max_age=0,
            download_name=os.path.basename(asset.path),
        )
        # send_file() otherwise enables direct passthrough, which bypasses
        # Response.close() and would strand the host-temporary asset.
        response.direct_passthrough = False
        response.headers.update(asset.headers)
        response.headers["Accept-Ranges"] = "none"
        response.headers["X-Accel-Buffering"] = "no"
        response.call_on_close(lambda: discard_speech_ticket(ticket))
        return response

    @app.route("/api/sessions", methods=["GET", "POST"])
    def sessions():
        store: SessionStore = app.config["SESSION_STORE"]
        if request.method == "GET":
            return jsonify(sessions=store.list_sessions())
        payload = _json_object() if request.content_length else {}
        mode = payload.get("mode", "chat")
        return jsonify(session=store.create_session(mode=mode)), 201

    @app.route("/api/sessions/<session_id>", methods=["GET", "PATCH", "DELETE"])
    def session_detail(session_id: str):
        store: SessionStore = app.config["SESSION_STORE"]
        if request.method == "GET":
            return jsonify(session=_session_page(
                store.get_session(session_id), request.args.get("before")))
        with app.config["ACTIVE_SESSIONS_LOCK"]:
            if session_id in app.config["ACTIVE_SESSIONS"]:
                return jsonify(error="Wait for the current reply before changing or deleting this chat"), 409
        if request.method == "DELETE":
            store.delete_session(session_id)
            return Response(status=204)
        payload = _json_object()
        if not payload or any(key not in {"title", "mode"} for key in payload):
            return jsonify(error="Only title or mode can be changed"), 400
        updated = store.update_session(
            session_id,
            title=payload.get("title"),
            mode=payload.get("mode"),
        )
        return jsonify(session=_session_page(updated))

    @app.get("/api/activity")
    def activity():
        """Compatibility endpoint; normal browser updates arrive over /ws."""
        _cleanup_stale_uploads(app)
        return jsonify(**_activity_snapshot(app))

    def _answer_with_session(runner, kind: str, pid: str, answer, session_id: str):
        """Call old or new runner answer APIs without hiding internal errors."""
        method = runner.answer_permission if kind == "permission" else runner.answer_question
        if "session_id" in inspect.signature(method).parameters:
            return method(pid, answer, session_id)
        return method(pid, answer)

    def _answer_pending(session_id: str, kind: str, pid: str, answer) -> bool:
        """Resolve one queued ask, then remove only that accepted answer."""
        with app.config["ACTIVE_SESSIONS_LOCK"]:
            run = app.config["ACTIVE_RUNS"].get(session_id)
        if run is None:
            return False
        with run["state_lock"]:
            prompts = run.get("prompts") or []
            index = next((i for i, prompt in enumerate(prompts)
                          if prompt.get("type") == kind and prompt.get("id") == pid), -1)
            if index < 0 or not answer(prompts[index]):
                return False
            prompts.pop(index)
            _sync_prompt_state(run, update_label=True)
        # The API after-request hook notifies LiveBroker, so every attached
        # browser receives the advanced queue instead of resurrecting it.
        return True

    @app.post("/api/sessions/<session_id>/permission")
    def answer_permission(session_id: str):
        """Answer a pending permission ask from ``WebPrompter`` (fail-closed)."""
        payload = _json_object()
        pid = payload.get("id")
        approved = payload.get("approved")
        if not isinstance(pid, str) or not isinstance(approved, bool):
            return jsonify(error="id and approved (boolean) are required"), 400
        runner = app.config["CHAT_RUNNER"]
        ok = _answer_pending(
            session_id, "permission", pid,
            lambda _pending: _answer_with_session(
                runner, "permission", pid, approved, session_id,
            ) if isinstance(runner, ChatRunner) else False,
        )
        if not ok:
            return jsonify(error="No matching permission request"), 404
        return jsonify(ok=True)

    @app.post("/api/sessions/<session_id>/question")
    def answer_question(session_id: str):
        """Answer a pending ask_user/confirm from ``WebPrompter``.

        ``text`` is the raw answer (an option's text, a typed sentence, or
        "" for the default/cancel); resolution is identical to the terminal
        in core.tools.  ``cancelled`` is True when the dialog was dismissed:
        the turn then keeps its graceful fallback answer.
        """
        payload = _json_object()
        pid = payload.get("id")
        text = payload.get("text", "")
        if not isinstance(pid, str) or not isinstance(text, str):
            return jsonify(error="id and text (string) are required"), 400
        runner = app.config["CHAT_RUNNER"]

        def resolve_answer(pending):
            raw = text
            options = pending.get("options") or []
            # Option buttons submit their labels; the shared numbers-only
            # resolver expects the corresponding one-based option number.
            if not pending.get("allow_custom", True) and raw in options:
                raw = str(options.index(raw) + 1)
            return _answer_with_session(runner, "question", pid, raw, session_id) \
                if isinstance(runner, ChatRunner) else False

        ok = _answer_pending(session_id, "question", pid, resolve_answer)
        if not ok:
            return jsonify(error="No matching question request"), 404
        return jsonify(ok=True)

    @app.post("/api/sessions/<session_id>/cancel")
    def cancel_message(session_id: str):
        """Stop a turn now, like Ctrl+C in the terminal, and suppress its reply.

        The worker's ``should_cancel`` event is set and the live snapshot is
        dropped, so the provider stream closes and any running tool is torn
        down at the next chunk/boundary (milliseconds), a pending permission
        or question dialog fails closed at once, and no late assistant reply
        is ever saved.  The producer thread unwinds itself promptly; nothing
        is left running in the background to a "pretty spot".
        """
        stopped = _record_stopped_message(app, session_id)
        if stopped is None:
            return jsonify(error="This chat has no reply in progress"), 409
        with app.config["ACTIVE_SESSIONS_LOCK"]:
            run = app.config["ACTIVE_RUNS"].get(session_id) or {}
            run_id = run.get("id", "")
            # Drop the live snapshot NOW: every device stops showing the
            # turn as running (and stops re-speaking a pending ask), while
            # the cancelled event below settles the transcript.
            if run.get("id") == run_id:
                with run["state_lock"]:
                    run["prompts"] = []
                    _sync_prompt_state(run)
        _publish_turn(
            app.config["LIVE_BROKER"].publish, session_id, run_id,
            {"type": "cancelled", "status": "stopped"},
        )
        app.config["LIVE_BROKER"].notify()
        return jsonify(
            session_id=session_id,
            status="stopping",
            message=stopped,
            session=_session_page(app.config["SESSION_STORE"].get_session(session_id)),
        ), 202

    @app.post("/api/sessions/<session_id>/messages")
    def send_message(session_id: str):
        store: SessionStore = app.config["SESSION_STORE"]
        current = store.get_session(session_id)
        payload = _json_object()
        raw_prompt = payload.get("message", "")
        if not isinstance(raw_prompt, str):
            return jsonify(error="message must be a string"), 400
        prompt = raw_prompt.strip()
        try:
            attachments = normalize_attachments(payload.get("attachments"))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        if not prompt and not attachments:
            return jsonify(error="Write a message or select a file before sending"), 400
        if len(prompt) > MAX_MESSAGE_CHARS:
            return jsonify(error=f"Messages are limited to {MAX_MESSAGE_CHARS} characters"), 400
        inference_prompt = multimodal_prompt(prompt, attachments)

        active_sessions = app.config["ACTIVE_SESSIONS"]
        active_runs = app.config["ACTIVE_RUNS"]
        active_lock = app.config["ACTIVE_SESSIONS_LOCK"]
        run_id = secrets.token_urlsafe(18)
        cancel_event = threading.Event()
        with active_lock:
            if session_id in active_sessions:
                return jsonify(error="This chat already has a reply in progress"), 409
            active_sessions.add(session_id)
            active_runs[session_id] = {
                "id": run_id,
                "cancel": cancel_event,
                "started_at": time.time(),
                "prompt": prompt,
                "activity_items": [],
                "state_lock": threading.Lock(),
                "seq": 0,
                "label": "Working",
                "live_model": "",
                "pending_working": "",
                "live_note": "",
                "user_message": None,
                "prompts": [],
                "permission": None,
                "question": None,
            }

        def release_reservation() -> None:
            with active_lock:
                run = active_runs.get(session_id)
                if run is not None and run["id"] == run_id:
                    active_runs.pop(session_id, None)
                    active_sessions.discard(session_id)
            broker.notify()

        try:
            history = store.history(session_id)
            user_message = store.add_message(
                session_id, "user", prompt, attachments=attachments
            )
            runtime_log.log_user_input(
                prompt, source="web-agent" if current["mode"] == "agent" else "web"
            )
        except Exception:
            release_reservation()
            raise

        with active_lock:
            run0 = active_runs.get(session_id)
            if run0 is not None and run0["id"] == run_id:
                run0["user_message"] = user_message
        _publish_turn(
            broker.publish, session_id, run_id,
            {"type": "status", "status": "received", "message": user_message},
        )
        broker.notify()

        started = threading.Event()

        def _run_snapshot() -> dict | None:
            with active_lock:
                run = active_runs.get(session_id)
                if run is None or run["id"] != run_id:
                    return None
                return run

        def _bump(event: dict) -> int | None:
            """Record one published event in the run's live snapshot."""
            run = _run_snapshot()
            if run is None:
                return None
            with run["state_lock"]:
                run["seq"] += 1
                seq_value = run["seq"]
                if event.get("type") == "status":
                    run["label"] = {
                        "received": "Message received",
                        "queued": "Waiting for the current turn",
                        "thinking": "Thinking",
                    }.get(event.get("status"), "Working")
                elif event.get("type") in {"permission", "question"}:
                    prompt = copy.deepcopy(event)
                    if not any(item.get("type") == prompt.get("type")
                               and item.get("id") == prompt.get("id")
                               for item in run["prompts"]):
                        run["prompts"].append(prompt)
                    _sync_prompt_state(run, update_label=True)
                # Content/tool/reasoning deltas deliberately do not touch the
                # prompt queue: only an accepted answer or cancellation may
                # remove a pending ask.
            return seq_value

        def _publish_event(event: dict) -> None:
            seq_value = _bump(event)
            _publish_turn(broker.publish, session_id, run_id, event, seq=seq_value)
            broker.notify()

        def _current_seq() -> int | None:
            run = _run_snapshot()
            if run is None:
                return None
            with run["state_lock"]:
                return run["seq"]

        def _on_activity(state: dict) -> None:
            # State-only progress: seq is stamped by _publish_event for the
            # delta that follows, so snapshot and stream share one counter.
            run = _run_snapshot()
            if run is None:
                return
            with run["state_lock"]:
                run["activity_items"] = _copy_activity_items(state.get("activity_items") or [])
                run["pending_working"] = state.get("pending_working") or ""
                run["live_note"] = state.get("live_note") or ""
                run["live_model"] = state.get("live_model") or ""

        def cancelled_event(activity_items=None) -> dict:
            if activity_items:
                with active_lock:
                    run = active_runs.get(session_id)
                    if run is not None:
                        run["activity_items"] = _copy_activity_items(activity_items)
            stopped = _record_stopped_message(app, session_id)
            event = {"type": "cancelled", "status": "stopped"}
            if stopped is not None:
                event["message"] = stopped
                event["session"] = _session_page(store.get_session(session_id))
            elif activity_items:
                event["session"] = _session_page(store.get_session(session_id))
                event["activity_items"] = _copy_activity_items(activity_items)
            return event

        # The turn producer runs on its own thread, decoupled from the SSE
        # response: a reload, a second device, or a closed tab must never
        # kill inference or lose the reply save.  Producers publish every
        # event onto `sse_queue` (forwarded verbatim to the originating
        # tab) *and* onto the shared WebSocket via _publish_event.
        sse_queue: "queue.Queue[dict | None]" = queue.Queue()

        def _attach_error_activity(activity_items=None) -> dict | None:
            """Persist a partial trace on a status line for a failed turn."""
            if not activity_items:
                return None
            with active_lock:
                run = active_runs.get(session_id)
                if run is None or run.get("reply_saved"):
                    return None
                run["activity_items"] = _copy_activity_items(activity_items)
                target = run.get("error_message") or run.get("stopped_message")
                if target is None:
                    run["stopped_message"] = store.add_message(
                        session_id, "status", "Stopped by user")
                    target = run["stopped_message"]
            updated = store.attach_activity(
                session_id, target["id"], activity_items)
            return updated if updated is not None else target

        def _emit_sse(payload: dict) -> None:
            sse_queue.put(payload)

        def _spawn_title_naming(question: str, answer: str) -> None:
            """Name the conversation in the background once its first reply
            is saved.

            One small fast model is asked for a short phrase, walking
            ``NAMING_MODEL_SLOTS`` cheapest-first (see
            ``suggest_conversation_title`` in core/tools.py).  When no route
            answers the session simply keeps its question-as-title
            placeholder, and a title renamed by the user is never
            overwritten (``SessionStore.auto_title`` enforces the lock).
            """

            def _name() -> None:
                try:
                    from core.tools import suggest_conversation_title
                    suggestion = suggest_conversation_title(question, answer)
                    if not suggestion:
                        return
                    updated = store.auto_title(session_id, suggestion)
                    if updated is None:
                        return
                    payload = {
                        "type": "title",
                        "title": updated["title"],
                        "session": _session_page(store.get_session(session_id)),
                    }
                    _publish_event(payload)
                    _emit_sse(payload)
                except Exception as exc:  # naming must never break the turn
                    runtime_log.log_note(f"conversation naming failed: {exc}", "error")

            threading.Thread(
                target=_name, name=f"orion-web-title-{session_id[:8]}", daemon=True
            ).start()

        def _produce_turn() -> None:
            """Consume the runner and persist the outcome, thread-owned."""
            try:
                _emit_sse({"type": "status", "status": "received", "message": user_message})
                # A stop requested before inference starts suppresses the
                # turn entirely (the runner is never invoked).
                if cancel_event.is_set():
                    _publish_turn(broker.publish, session_id, run_id,
                                  {"type": "cancelled", "status": "stopped"}, seq=_current_seq())
                    _emit_sse(cancelled_event())
                    return
                runner = app.config["CHAT_RUNNER"]
                if isinstance(runner, ChatRunner):
                    events = runner.stream(
                        inference_prompt, history, current["mode"],
                        cancel_event=cancel_event,
                        publish=_publish_event,
                        on_activity=_on_activity,
                        session_id=session_id,
                    )
                else:
                    # Preserve the existing custom-runner contract.  The
                    # cancellation check below still honors stops before
                    # writes.
                    events = runner.stream(inference_prompt, history, current["mode"])
                for event in events:
                    if cancel_event.is_set() and event.get("type") != "cancelled":
                        _publish_turn(broker.publish, session_id, run_id,
                                      {"type": "cancelled", "status": "stopped"}, seq=_current_seq())
                        _emit_sse(cancelled_event(event.get("activity_items")))
                        return
                    if event.get("type") == "cancelled":
                        _publish_turn(broker.publish, session_id, run_id,
                                      {"type": "cancelled", "status": "stopped"}, seq=_current_seq())
                        _emit_sse(cancelled_event(event.get("activity_items")))
                        return
                    if event.get("type") == "error":
                        stopped = _attach_error_activity(event.get("activity_items"))
                        payload = dict(event)
                        payload.pop("activity_items", None)
                        if stopped is not None:
                            payload["message"] = stopped
                            payload["session"] = _session_page(store.get_session(session_id))
                        _publish_turn(broker.publish, session_id, run_id, payload, seq=_current_seq())
                        _emit_sse(payload)
                        continue
                    if event.get("type") != "reply":
                        _emit_sse(event)
                        continue
                    # Serialize the final cancellation check with the cancel
                    # endpoint.  Whichever acquires this lock first wins the
                    # race; a cancelled turn never writes a late assistant.
                    with active_lock:
                        if cancel_event.is_set():
                            assistant = None
                        else:
                            metadata = event.get("metadata") or {}
                            assistant = store.add_message(
                                session_id,
                                "assistant",
                                event.get("content") or "[EMPTY RESPONSE]",
                                reasoning=_readable_reasoning(metadata),
                                reasoning_details=metadata.get("reasoning_details"),
                                working_trace=str(metadata.get("working_trace") or ""),
                                working_events=metadata.get("working_events"),
                                activity_items=metadata.get("activity_items"),
                                provider=str(metadata.get("provider") or ""),
                                model=str(metadata.get("model") or ""),
                            )
                            active_runs[session_id]["reply_saved"] = True
                    if assistant is None:
                        _publish_turn(broker.publish, session_id, run_id,
                                      {"type": "cancelled", "status": "stopped"}, seq=_current_seq())
                        _emit_sse(cancelled_event(event.get("metadata", {}).get("activity_items")))
                        return
                    runtime_log.log_assistant_reply(
                        assistant["content"], agent=current["mode"] == "agent"
                    )
                    message_event = {
                        "type": "message",
                        "message": assistant,
                        "session": _session_page(store.get_session(session_id)),
                    }
                    _publish_turn(broker.publish, session_id, run_id, message_event, seq=_current_seq())
                    broker.notify()
                    if current["mode"] == "agent" and app_config.load_config().get("notify", True):
                        notifier.push("Termux-AI: Agent reply ready", current["title"])
                    _emit_sse(message_event)
                    # The very first reply of a conversation replaces the
                    # question-as-title placeholder with a model-suggested
                    # phrase (in the background; the event above has already
                    # reached the browser with the old title).
                    if not any(message.get("role") == "assistant"
                               for message in (current.get("messages") or [])):
                        _spawn_title_naming(
                            str(user_message.get("content") or ""),
                            str(assistant.get("content") or ""),
                        )
                _publish_turn(broker.publish, session_id, run_id, {"type": "done"}, seq=_current_seq())
                _emit_sse({"type": "done"})
            except Exception as exc:
                runtime_log.log_note(f"web response stream failed: {exc}", "error")
                if cancel_event.is_set():
                    _publish_turn(broker.publish, session_id, run_id,
                                  {"type": "cancelled", "status": "stopped"}, seq=_current_seq())
                    _emit_sse(cancelled_event())
                else:
                    payload = {"type": "error", "error": str(exc)}
                    stopped = _attach_error_activity(
                        active_runs.get(session_id, {}).get("activity_items"))
                    if stopped is not None:
                        payload["message"] = stopped
                        payload["session"] = _session_page(store.get_session(session_id))
                    _publish_turn(broker.publish, session_id, run_id, payload, seq=_current_seq())
                    _emit_sse(payload)
            finally:
                release_reservation()
                sse_queue.put(None)

        producer = threading.Thread(
            target=_produce_turn, name=f"orion-web-turn-{session_id[:8]}", daemon=True)

        # Start the producer eagerly (inside the view, with an app context
        # copy): with buffered=False the SSE response is not iterated
        # until the client reads, but the run must already be visible in
        # /api/activity and a disconnect must not stop the turn.
        with app.app_context():
            producer.start()
        started.set()

        @stream_with_context
        def generate():
            # Once started, the producer owns the run; a client that
            # disconnects (reload/tab close) simply stops receiving.
            try:
                while True:
                    payload = sse_queue.get()
                    if payload is None:
                        break
                    yield _sse(payload)
            finally:
                pass

        response = Response(
            generate(),
            mimetype="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
        # If the response closes before iteration ever starts, the turn
        # would never run: release the reservation so a retry can proceed.
        # Once started, the producer thread owns the run.
        response.call_on_close(lambda: None if started.is_set() else release_reservation())
        return response

    return app


def _same_origin_request() -> bool:
    """Require the WebSocket upgrade to come from this exact web origin."""
    origin = str(request.headers.get("Origin") or "").strip()
    if not origin:
        return False
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    return (
        parsed.scheme in {"http", "https"}
        and parsed.scheme == str(request.scheme or "").casefold()
        and parsed.netloc.casefold() == str(request.host or "").casefold()
        and not parsed.username
        and not parsed.password
    )


def _request_hostname(host: str) -> str:
    """Split a Host header without confusing IPv6 colons with a port."""
    text = str(host or "").strip()
    if text.startswith("["):
        closing = text.find("]")
        return text[1:closing] if closing > 0 else ""
    if text.count(":") == 1:
        return text.rsplit(":", 1)[0]
    return text


def _is_loopback(host: str) -> bool:
    if host.casefold().rstrip(".") == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Termux-AI browser interface")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=5000)
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="Deprecated and no longer required: non-loopback binding works without it",
    )
    token_group = parser.add_mutually_exclusive_group()
    token_group.add_argument(
        "--token",
        help="Use this browser access token instead of ORION_WEB_TOKEN; include it in the launch URL",
    )
    token_group.add_argument(
        "--no-token",
        action="store_true",
        help="Run with no browser access token, even for remote connections",
    )
    parser.add_argument(
        "--trust-proxy",
        action="store_true",
        help="Trust X-Forwarded-For only from your configured reverse proxy",
    )
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    loopback = _is_loopback(args.host)
    if args.no_token:
        cli_token = env_token = ""
    else:
        cli_token = (args.token or "").strip()
        env_token = os.environ.get("ORION_WEB_TOKEN", "").strip()
    custom_token = cli_token or env_token
    # A configured token also enables authentication on loopback. Environment
    # tokens stay secret; an explicit CLI token is included in the launch URL.
    token = None if args.no_token else (
        custom_token or (None if loopback else secrets.token_urlsafe(32))
    )
    app = create_app(
        access_token=token,
        loopback_only=loopback,
        trust_proxy=args.trust_proxy,
    )
    shown_host = "127.0.0.1" if args.host in {"0.0.0.0", "::"} else args.host
    if ":" in shown_host and not shown_host.startswith("["):
        shown_host = f"[{shown_host}]"
    url = f"http://{shown_host}:{args.port}/"
    if token and (cli_token or not custom_token):
        url += f"?{urlencode({'token': token})}"
    if not loopback:
        if token:
            print("Remote access is token-protected. Use HTTP only on a trusted network; "
                  "an SSH tunnel is recommended.")
        else:
            print("WARNING: remote access without a token is unauthenticated; anyone who can "
                  "reach this port can use the interface.")
    print()
    print(f"Orion browser interface: {url}", flush=True)
    if args.no_token and os.environ.get("ORION_WEB_TOKEN", "").strip():
        print("ORION_WEB_TOKEN ignored because --no-token was passed.")
    if env_token and not cli_token:
        print("Custom web token configured. Enter the ORION_WEB_TOKEN value on the sign-in page.")
    if token and not custom_token:
        print(f"Token: {token}")
    print("\n\n")
    app.run(
        host=args.host,
        port=args.port,
        debug=False,
        threaded=True,
        use_reloader=False,
    )


if __name__ == "__main__":
    main()
