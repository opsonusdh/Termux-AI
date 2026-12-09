"""Flask adapter between the browser UI and Termux-AI's real LLM client."""
from __future__ import annotations

import argparse
import hmac
import importlib
import ipaddress
import json
import os
import secrets
import threading
import time
from urllib.parse import urlsplit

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
from core import display_state
from core import notifier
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
    if raw_autonomous is True or raw_autonomous == "full":
        autonomous = "full"
    elif isinstance(raw_autonomous, str) and raw_autonomous.casefold() == "semi":
        autonomous = "semi"
    else:
        autonomous = "off"
    return {
        "speak": bool(config.get("tts_enabled", False)),
        "autolisten": bool(config.get("autolisten", False)),
        "notify": bool(config.get("notify", True)),
        "show_details": display_state.is_expanded(),
        "autonomous": autonomous,
        "upload_cap_bytes": app_config.browser_upload_limit_bytes(config),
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


class ChatRunner:
    """Serialize the synchronous production LLM path and emit web events.

    ``ask_ai`` is deliberately not wrapped or reimplemented.  Inference
    receives ``voice=False`` so the terminal never starts MPV; browser audio is
    streamed separately through the shared speech engine.  Native reasoning is
    kept separate from the answer.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._client = None

    def _get_client(self):
        if self._client is None:
            self._client = importlib.import_module("core.llm_client")
        return self._client

    def stream(
        self,
        prompt: str | list[dict],
        history: list[dict],
        mode: str,
        cancel_event: threading.Event | None = None,
    ):
        """Run one turn, honoring cooperative cancellation at safe boundaries."""
        if self._lock.locked():
            yield {"type": "status", "status": "queued"}
        while True:
            if cancel_event is not None and cancel_event.is_set():
                yield {"type": "cancelled", "status": "stopped"}
                return
            if self._lock.acquire(timeout=0.1):
                break
        try:
            if cancel_event is not None and cancel_event.is_set():
                yield {"type": "cancelled", "status": "stopped"}
                return
            yield {"type": "status", "status": "thinking"}
            try:
                client = self._get_client()
                history = _web_history(history)
                if mode == "agent":
                    answer = client.ask_agent(prompt, history=history, voice=False)
                else:
                    answer = client.ask_ai(prompt, history=history, voice=False)
                if cancel_event is not None and cancel_event.is_set():
                    yield {"type": "cancelled", "status": "stopped"}
                    return
                metadata = client.get_last_response_metadata()
                yield {"type": "reply", "content": answer, "metadata": metadata}
            except Exception as exc:  # inference failures belong in the event stream
                if cancel_event is not None and cancel_event.is_set():
                    yield {"type": "cancelled", "status": "stopped"}
                    return
                runtime_log.log_note(f"web inference failed: {exc}", "error")
                yield {"type": "error", "error": str(exc)}
        finally:
            self._lock.release()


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
        return run["stopped_message"]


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
        "sessions": app.config["SESSION_STORE"].list_sessions(),
    }


def _live_fingerprint(app: Flask) -> tuple:
    """Cheap local change detection; no HTTP requests or transcript parsing."""
    with app.config["ACTIVE_SESSIONS_LOCK"]:
        active = tuple(sorted(
            (session_id, run["started_at"], run["cancel"].is_set(), bool(run.get("reply_saved")))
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
        if not token or request.blueprint == "static" or request.path.startswith("/static/"):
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
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com data:; "
            "img-src 'self' data: blob:; connect-src 'self'; "
            "media-src 'self' blob:; object-src 'none'; base-uri 'none'; "
            "frame-src 'self'; frame-ancestors 'none'; form-action 'self'"
        )
        if request.method in {"POST", "PATCH", "PUT", "DELETE"} and request.path.startswith("/api/"):
            broker.notify()
        if request.path.startswith("/api/") or request.path in {"/", "/expand", "/auth"}:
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
            if level not in {"off", "semi", "full"}:
                return jsonify(error="autonomous must be off, semi, or full"), 400
            updates["autonomous"] = {"off": False, "semi": "semi", "full": True}[level]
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
            command_session = store.get_session(session_id)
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
            return jsonify(session=store.get_session(session_id))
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
        return jsonify(session=updated)

    @app.get("/api/activity")
    def activity():
        """Compatibility endpoint; normal browser updates arrive over /ws."""
        _cleanup_stale_uploads(app)
        return jsonify(**_activity_snapshot(app))

    @app.post("/api/sessions/<session_id>/cancel")
    def cancel_message(session_id: str):
        """Cooperatively stop a turn and suppress any late assistant reply.

        The production provider call is synchronous and has no abort token.
        Queued turns stop before inference; an in-flight SDK call stops at the
        next runner boundary rather than risking asynchronous thread killing.
        """
        stopped = _record_stopped_message(app, session_id)
        if stopped is None:
            return jsonify(error="This chat has no reply in progress"), 409
        return jsonify(
            session_id=session_id,
            status="stopping",
            message=stopped,
            session=app.config["SESSION_STORE"].get_session(session_id),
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

        started = threading.Event()

        def cancelled_event() -> dict:
            stopped = _record_stopped_message(app, session_id)
            event = {"type": "cancelled", "status": "stopped"}
            if stopped is not None:
                event["message"] = stopped
                event["session"] = store.get_session(session_id)
            return event

        @stream_with_context
        def generate():
            started.set()
            try:
                yield _sse({"type": "status", "status": "received", "message": user_message})
                if cancel_event.is_set():
                    yield _sse(cancelled_event())
                    return
                runner = app.config["CHAT_RUNNER"]
                if isinstance(runner, ChatRunner):
                    events = runner.stream(
                        inference_prompt, history, current["mode"],
                        cancel_event=cancel_event,
                    )
                else:
                    # Preserve the existing custom-runner contract.  The SSE
                    # boundary below still honors cancellation before writes.
                    events = runner.stream(inference_prompt, history, current["mode"])
                for event in events:
                    if cancel_event.is_set() and event.get("type") != "cancelled":
                        yield _sse(cancelled_event())
                        return
                    if event.get("type") == "cancelled":
                        yield _sse(event)
                        return
                    if event.get("type") != "reply":
                        yield _sse(event)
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
                                provider=str(metadata.get("provider") or ""),
                                model=str(metadata.get("model") or ""),
                            )
                            active_runs[session_id]["reply_saved"] = True
                    if assistant is None:
                        yield _sse(cancelled_event())
                        return
                    runtime_log.log_assistant_reply(
                        assistant["content"], agent=current["mode"] == "agent"
                    )
                    broker.notify()
                    if current["mode"] == "agent" and app_config.load_config().get("notify", True):
                        notifier.push("Termux-AI: Agent reply ready", current["title"])
                    yield _sse(
                        {
                            "type": "message",
                            "message": assistant,
                            "session": store.get_session(session_id),
                        }
                    )
                yield _sse({"type": "done"})
            except Exception as exc:
                runtime_log.log_note(f"web response stream failed: {exc}", "error")
                if cancel_event.is_set():
                    yield _sse(cancelled_event())
                else:
                    yield _sse({"type": "error", "error": str(exc)})
            finally:
                release_reservation()

        response = Response(
            generate(),
            mimetype="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
        # If the response closes before iteration, no generator finally block
        # exists yet.  Once started, only the matching run's finally releases
        # the reservation, avoiding premature release during an SDK call.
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
        help="Allow non-loopback binding with a random access token",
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
    if not loopback and not args.allow_remote:
        parser.error("non-loopback binding requires --allow-remote and token authentication")
    token = None if loopback else secrets.token_urlsafe(32)
    app = create_app(
        access_token=token,
        loopback_only=loopback,
        trust_proxy=args.trust_proxy,
    )
    shown_host = "127.0.0.1" if args.host in {"0.0.0.0", "::"} else args.host
    if ":" in shown_host and not shown_host.startswith("["):
        shown_host = f"[{shown_host}]"
    url = f"http://{shown_host}:{args.port}/"
    if token:
        url += f"?token={token}"
        print("Remote access is token-protected. Use HTTP only on a trusted network; "
              "an SSH tunnel is recommended.")
    print()
    print(f"Orion browser interface: {url}", flush=True)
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
