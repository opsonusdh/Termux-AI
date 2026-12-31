"""Canonical JSON conversations shared by the terminal and browser.

Every record lives at ``logs/session_<id>.json``, the same location used by
``core.session_memory``.  Existing terminal fields remain intact.  Ordered
messages are stored at the top level so neither interface needs a separate
transcript database, source prefix, or browser-only session wrapper.
"""
from __future__ import annotations

from datetime import datetime, timezone
import glob
import json
import logging
import os
import threading
import uuid

import paths
from .attachments import multimodal_prompt, normalize_attachments
from .rendering import render_markdown_html


_VALID_MODES = {"chat", "agent"}
_LEGACY_TERMINAL_PREFIX = "terminal-"
_LOGGER = logging.getLogger(__name__)
_STORE_LOCK = threading.RLock()


def _public_working_events(value) -> list[dict]:
    """Normalize optional display events from a shared message record."""
    if not isinstance(value, list):
        return []
    events = []
    for item in value:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        events.append({
            "name": name,
            "summary": str(item.get("summary") or ""),
            "output": str(item.get("output") or ""),
            "complete": item.get("complete") is not False,
        })
    return events


def _public_activity_items(value) -> list[dict]:
    """Normalize the ordered live-activity timeline for one assistant turn.

    Items keep their chronological kind — ``thinking`` (native reasoning),
    ``working`` (mid-turn narration) or ``tool`` (a real call plus its
    output) — so the browser can render one interleaved "Working…" blob
    instead of the old grouped reasoning/trace/tool blocks.  Malformed
    entries are dropped; tool items never carry raw arguments.
    """
    if not isinstance(value, list):
        return []
    items = []
    for item in value:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "").strip()
        if kind in {"thinking", "working"}:
            text = str(item.get("text") or "")
            if not text.strip():
                continue
            items.append({
                "kind": kind,
                "text": text,
                "model": str(item.get("model") or ""),
            })
        elif kind == "tool":
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            normalized = {
                "kind": "tool",
                "name": name,
                "summary": str(item.get("summary") or ""),
                "output": str(item.get("output") or ""),
                "complete": item.get("complete") is not False,
            }
            if name == "shell" and item.get("command") is not None:
                normalized["command"] = str(item.get("command") or "")
            elif name == "find_replace":
                if item.get("find") is not None:
                    normalized["find"] = str(item.get("find") or "")
                if item.get("replace") is not None:
                    normalized["replace"] = str(item.get("replace") or "")
            items.append(normalized)
    return items


class SessionNotFoundError(KeyError):
    """Raised when a caller refers to a conversation that does not exist."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _timestamp(value, fallback: str = "") -> str:
    candidate = value or fallback
    if candidate:
        try:
            parsed = datetime.fromisoformat(str(candidate).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.astimezone()
            return parsed.astimezone(timezone.utc).isoformat()
        except (TypeError, ValueError):
            pass
    return _now()


def _file_timestamp(path: str) -> str:
    try:
        return datetime.fromtimestamp(os.path.getmtime(path), timezone.utc).isoformat()
    except OSError:
        return _now()


def _title_from(message: str) -> str:
    text = " ".join(str(message or "").split()).strip()
    if len(text) > 72:
        return text[:71].rstrip() + "…"
    return text or "New chat"


def _list_section(lines: list[str], title: str, values) -> None:
    items = [str(value).strip() for value in values or [] if str(value).strip()]
    if not items:
        return
    lines.extend(["", f"### {title}", ""])
    lines.extend(f"- {value}" for value in items)


def _saved_context(data: dict) -> str:
    """Turn a compressed terminal artifact into resumable conversation context."""
    lines = [
        "## Saved session context",
        "",
        str(data.get("summary") or "No summary was recorded."),
    ]
    _list_section(lines, "Key outcomes", data.get("key_outcomes"))
    _list_section(lines, "Decisions", data.get("decisions"))
    _list_section(lines, "Open questions", data.get("open_questions"))
    _list_section(lines, "Files modified", data.get("files_modified"))
    _list_section(lines, "Tools used", data.get("tools_used"))
    chunk_range = data.get("chunk_range")
    if (
        isinstance(chunk_range, list)
        and len(chunk_range) == 2
        and any(value is not None for value in chunk_range)
    ):
        lines.extend(["", "### Chunk range", "", f"{chunk_range[0]} to {chunk_range[1]}"])
    steps = [step for step in data.get("steps", []) if isinstance(step, dict)]
    if steps:
        lines.extend(["", "### Recorded activity", ""])
        for step in steps:
            kind = str(step.get("type") or "note").replace("_", " ")
            content = str(step.get("content") or "").strip()
            if content:
                lines.append(f"- **{kind}:** {content}")
            metadata = step.get("metadata")
            if isinstance(metadata, dict):
                assistant = str(metadata.get("assistant_preview") or "").strip()
                if assistant:
                    lines.append(f"  - Reply preview: {assistant}")
    return "\n".join(lines).strip()


def _record_title(data: dict) -> str:
    legacy = data.get("web") if isinstance(data.get("web"), dict) else {}
    for candidate in (data.get("title"), legacy.get("title"), data.get("summary")):
        clean = " ".join(str(candidate or "").split()).strip()
        if clean and clean != "Session completed.":
            return _title_from(clean)
    for step in data.get("steps", []):
        if not isinstance(step, dict):
            continue
        metadata = step.get("metadata") if isinstance(step.get("metadata"), dict) else {}
        for candidate in (metadata.get("user_input"), metadata.get("user_preview"), step.get("content")):
            clean = " ".join(str(candidate or "").split()).strip()
            if clean:
                return _title_from(clean)
    return "New chat"


def _safe_id(session_id: str) -> str:
    value = str(session_id or "")
    if value.startswith(_LEGACY_TERMINAL_PREFIX):
        value = value[len(_LEGACY_TERMINAL_PREFIX):]
    if value.startswith("session_") and value.endswith(".json"):
        value = value[len("session_"):-len(".json")]
    if not value or value in {".", ".."} or "/" in value or "\\" in value:
        raise ValueError("session id must be a safe filename")
    if any(ord(character) < 32 for character in value):
        raise ValueError("session id must not contain control characters")
    return value


class SessionStore:
    """Thread-safe JSON store; ``database`` is a ignored legacy argument."""

    def __init__(self, database: str | None = None, *, sessions_dir: str | None = None):
        # Keep the old constructor source-compatible while removing the forked
        # SQLite transcript.  The JSON folder is the only source of truth.
        del database
        self.sessions_dir = os.path.abspath(sessions_dir or paths.LOGS_DIR)
        os.makedirs(self.sessions_dir, exist_ok=True)

    def _path(self, session_id: str) -> str:
        return os.path.join(self.sessions_dir, f"session_{_safe_id(session_id)}.json")

    @staticmethod
    def _load_path(path: str) -> dict | None:
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
            if not isinstance(data, dict):
                raise ValueError("session record must be a JSON object")
            return data
        except (OSError, ValueError, json.JSONDecodeError):
            _LOGGER.exception("Could not read shared session record %s", path)
            return None

    def _read(self, session_id: str) -> tuple[str, dict]:
        path = self._path(session_id)
        if not os.path.isfile(path):
            raise SessionNotFoundError(session_id)
        data = self._load_path(path)
        if data is None:
            raise ValueError("The session record could not be read")
        return path, data

    @staticmethod
    def _messages(data: dict) -> list[dict]:
        messages = data.get("messages")
        if not isinstance(messages, list):
            legacy = data.get("web") if isinstance(data.get("web"), dict) else {}
            messages = legacy.get("messages")
        if isinstance(messages, list):
            return [dict(message) for message in messages if isinstance(message, dict)]
        context = _saved_context(data)
        if not context:
            return []
        return [{
            "id": 1,
            "role": "assistant",
            "content": context,
            "created_at": data.get("updated") or data.get("ended") or data.get("started") or "",
        }]

    @staticmethod
    def _public_message(message: dict, index: int, fallback: str) -> dict:
        content = str(message.get("content") or "")
        attachments = normalize_attachments(message.get("attachments"))
        result = {
            "id": message.get("id", index),
            "role": message.get("role"),
            "content": content,
            "attachments": attachments,
            "reasoning": str(message.get("reasoning") or ""),
            "working_trace": str(message.get("working_trace") or ""),
            "working_events": _public_working_events(message.get("working_events")),
            "activity_items": _public_activity_items(message.get("activity_items")),
            "provider": str(message.get("provider") or ""),
            "model": str(message.get("model") or ""),
            "created_at": _timestamp(message.get("created_at"), fallback),
            "display_only": message.get("display_only") is True,
        }
        if result["role"] == "assistant":
            result["content_html"] = render_markdown_html(content)
        return result

    def _session_dict(self, session_id: str, data: dict, path: str, *, full: bool) -> dict:
        file_time = _file_timestamp(path)
        legacy = data.get("web") if isinstance(data.get("web"), dict) else {}
        created_at = _timestamp(
            data.get("started") or legacy.get("created_at"), file_time
        )
        updated_at = _timestamp(
            data.get("updated") or legacy.get("updated_at") or data.get("ended"),
            file_time,
        )
        internal = self._messages(data)
        messages = [
            self._public_message(message, index, updated_at)
            for index, message in enumerate(internal, 1)
            if message.get("role") in {"user", "assistant", "status"}
            and (str(message.get("content") or "").strip()
                 or normalize_attachments(message.get("attachments"))
                 or _public_activity_items(message.get("activity_items")))
        ]
        preview = messages[-1]["content"] if messages else str(data.get("summary") or "")
        if not preview and messages and messages[-1]["attachments"]:
            count = len(messages[-1]["attachments"])
            preview = f"{count} file {'reference' if count == 1 else 'references'}"
        result = {
            "id": _safe_id(session_id),
            "title": _record_title(data),
            "mode": data.get("mode") if data.get("mode") in _VALID_MODES else (
                legacy.get("mode") if legacy.get("mode") in _VALID_MODES else "chat"
            ),
            "created_at": created_at,
            "updated_at": updated_at,
            "message_count": len(messages),
            "preview": preview,
            "last_message_id": messages[-1]["id"] if messages else None,
            "last_message_role": messages[-1]["role"] if messages else "",
            "last_message_display_only": messages[-1].get("display_only", False) if messages else False,
        }
        if full:
            result["messages"] = messages
        return result

    def list_sessions(self) -> list[dict]:
        with _STORE_LOCK:
            sessions = []
            pattern = os.path.join(self.sessions_dir, "session_*.json")
            for path in sorted(glob.glob(pattern)):
                session_id = os.path.basename(path)[len("session_"):-len(".json")]
                try:
                    session_id = _safe_id(session_id)
                except ValueError:
                    _LOGGER.warning("Skipping unsafe session filename %s", path)
                    continue
                data = self._load_path(path)
                if data is not None:
                    sessions.append(self._session_dict(session_id, data, path, full=False))
            sessions.sort(
                key=lambda item: (item["updated_at"], item["created_at"], item["id"]),
                reverse=True,
            )
            return sessions

    def live_fingerprint(self) -> tuple:
        """Stat shared JSON files without rendering every transcript each second."""
        with _STORE_LOCK:
            result = []
            pattern = os.path.join(self.sessions_dir, "session_*.json")
            for path in glob.glob(pattern):
                try:
                    stat = os.stat(path)
                except OSError:
                    continue
                result.append((os.path.basename(path), stat.st_mtime_ns, stat.st_size))
            return tuple(sorted(result))

    def get_session(self, session_id: str) -> dict:
        with _STORE_LOCK:
            canonical = _safe_id(session_id)
            path, data = self._read(canonical)
            return self._session_dict(canonical, data, path, full=True)

    def create_session(self, mode: str = "chat") -> dict:
        if mode not in _VALID_MODES:
            raise ValueError("mode must be 'chat' or 'agent'")
        with _STORE_LOCK:
            session_id = uuid.uuid4().hex[:16]
            timestamp = _now()
            path = self._path(session_id)
            record = {
                "session_id": session_id,
                "title": "New chat",
                "mode": mode,
                "started": timestamp,
                "updated": timestamp,
                "ended": "",
                "chunk_range": [None, None],
                "summary": "",
                "steps": [],
                "key_outcomes": [],
                "decisions": [],
                "open_questions": [],
                "files_modified": [],
                "tools_used": [],
                "token_estimate": 0,
                "messages": [],
            }
            self._write(path, record)
            return self._session_dict(session_id, record, path, full=True)

    @staticmethod
    def _write(path: str, record: dict) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        temporary = f"{path}.{uuid.uuid4().hex}.tmp"
        try:
            with open(temporary, "w", encoding="utf-8") as handle:
                json.dump(record, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def update_session(
        self, session_id: str, *, title: str | None = None, mode: str | None = None
    ) -> dict:
        with _STORE_LOCK:
            canonical = _safe_id(session_id)
            path, record = self._read(canonical)
            if title is not None:
                clean_title = " ".join(str(title).split()).strip()
                if not clean_title:
                    raise ValueError("title cannot be blank")
                if len(clean_title) > 120:
                    raise ValueError("title cannot exceed 120 characters")
                record["title"] = clean_title
                # A rename typed by a person locks the title: the model
                # suggestion route (auto_title) must never overwrite it.
                record["title_locked"] = True
            if mode is not None:
                if mode not in _VALID_MODES:
                    raise ValueError("mode must be 'chat' or 'agent'")
                record["mode"] = mode
            if title is None and mode is None:
                return self._session_dict(canonical, record, path, full=True)
            self._migrate(record)
            record["updated"] = _now()
            self._write(path, record)
            return self._session_dict(canonical, record, path, full=True)

    def auto_title(self, session_id: str, title: str) -> dict | None:
        """Apply a model-suggested title unless the user renamed the chat.

        The web conversation-naming route calls this in the background after
        a session's first reply.  A manual rename goes through
        ``update_session``, which locks the title; a locked title is never
        replaced here — ``None`` tells the caller the suggestion was
        declined, and the session keeps its current title.
        """
        clean_title = " ".join(str(title or "").split()).strip()
        if not clean_title:
            return None
        if len(clean_title) > 120:
            clean_title = clean_title[:120].rstrip() or clean_title[:120]
        with _STORE_LOCK:
            canonical = _safe_id(session_id)
            path, record = self._read(canonical)
            if record.get("title_locked"):
                return None
            self._migrate(record)
            record["title"] = clean_title
            record["updated"] = _now()
            self._write(path, record)
            return self._session_dict(canonical, record, path, full=True)

    def _migrate(self, record: dict) -> list[dict]:
        """Move legacy nested messages into the shared top-level transcript."""
        messages = self._messages(record)
        normalized = []
        for index, message in enumerate(messages, 1):
            item = dict(message)
            item.setdefault("id", index)
            item["content"] = str(item.get("content") or "")
            item["created_at"] = _timestamp(
                item.get("created_at"),
                record.get("updated") or record.get("started") or "",
            )
            normalized.append(item)
        record["messages"] = normalized
        record.pop("web", None)
        record.setdefault("steps", [])
        record.setdefault("key_outcomes", [])
        record.setdefault("decisions", [])
        record.setdefault("open_questions", [])
        record.setdefault("files_modified", [])
        record.setdefault("tools_used", [])
        record.setdefault("chunk_range", [None, None])
        return normalized

    def add_message(
        self,
        session_id: str,
        role: str,
        content: str | None = None,
        *,
        reasoning: str = "",
        reasoning_details=None,
        working_trace: str = "",
        working_events=None,
        activity_items=None,
        attachments=None,
        provider: str = "",
        model: str = "",
        display_only: bool = False,
    ) -> dict:
        if role not in {"user", "assistant", "status"}:
            raise ValueError("role must be 'user', 'assistant', or 'status'")
        text = str(content or "")
        references = normalize_attachments(attachments)
        if not text.strip() and not references and content is not None:
            raise ValueError("message content cannot be blank")
        with _STORE_LOCK:
            canonical = _safe_id(session_id)
            path, record = self._read(canonical)
            messages = self._migrate(record)
            timestamp = _now()
            numeric_ids = [
                message["id"] for message in messages
                if isinstance(message.get("id"), int) and not isinstance(message.get("id"), bool)
            ]
            message = {
                "id": max(numeric_ids, default=0) + 1,
                "role": role,
                "content": text,
                "reasoning": str(reasoning or ""),
                "working_trace": str(working_trace or ""),
                "working_events": _public_working_events(working_events),
                "activity_items": _public_activity_items(activity_items),
                "attachments": references,
                "provider": str(provider or ""),
                "model": str(model or ""),
                "created_at": timestamp,
                "display_only": bool(display_only),
            }
            if reasoning_details:
                message["reasoning_details"] = reasoning_details
            messages.append(message)
            record["session_id"] = canonical
            record["started"] = _timestamp(record.get("started"), timestamp)
            record["updated"] = timestamp
            record["ended"] = ""
            record["title"] = _record_title(record)
            if role == "user" and record["title"] == "New chat":
                record["title"] = _title_from(text or (references[0]["name"] if references else ""))
            record.setdefault("mode", "chat")
            record.setdefault("summary", "")
            record["steps"].append({
                "ts": timestamp,
                "type": "summary",
                "content": f"{role.title()}: {text[:180]}",
                "metadata": {"event": "conversation_message", "role": role},
            })
            if role == "assistant" and not record.get("summary"):
                record["summary"] = _title_from(text)
            record["token_estimate"] = len(json.dumps(record, ensure_ascii=False)) // 4
            self._write(path, record)
            return self._public_message(message, len(messages), timestamp)

    def attach_activity(self, session_id: str, message_id, activity_items=None) -> dict | None:
        """Attach a partial activity timeline to an existing message.

        Used when a turn is stopped or errors after its status line was
        already saved: the trace gathered so far is kept on that message
        instead of vanishing.  Returns the updated public message, or
        ``None`` when the session/message is gone.
        """
        items = _public_activity_items(activity_items)
        if not items:
            return None
        with _STORE_LOCK:
            canonical = _safe_id(session_id)
            path, record = self._read(canonical)
            messages = self._migrate(record)
            for index, message in enumerate(messages):
                if str(message.get("id")) == str(message_id):
                    message["activity_items"] = items
                    record["token_estimate"] = (
                        len(json.dumps(record, ensure_ascii=False)) // 4)
                    self._write(path, record)
                    return self._public_message(
                        message, index + 1, message.get("created_at") or "")
            return None

    def delete_session(self, session_id: str) -> None:
        with _STORE_LOCK:
            path, record = self._read(session_id)
            messages = self._messages(record)
            os.unlink(path)
        # Never remove ordinary device references; only private staged copies.
        from .attachments import cleanup_temporary_attachments
        cleanup_temporary_attachments(messages)

    def history(self, session_id: str) -> list[dict]:
        """Build model history, including only compatible reasoning metadata."""
        with _STORE_LOCK:
            _path, record = self._read(session_id)
            history = []
            for message in self._messages(record):
                role = message.get("role")
                if role not in {"user", "assistant"} or message.get("display_only") is True:
                    continue
                content = str(message.get("content") or "")
                references = normalize_attachments(message.get("attachments"))
                if not content.strip() and not references:
                    continue
                item = {
                    "role": role,
                    "content": multimodal_prompt(content, references) if role == "user" else content,
                }
                if role == "assistant":
                    if message.get("reasoning_details") is not None:
                        item["reasoning_details"] = message["reasoning_details"]
                    if message.get("reasoning"):
                        item["reasoning_content"] = str(message["reasoning"])
                    if message.get("provider"):
                        item["_reasoning_provider"] = str(message["provider"])
                    if message.get("model"):
                        item["_reasoning_model"] = str(message["model"])
                history.append(item)
            return history
