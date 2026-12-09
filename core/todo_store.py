"""Isolated, persistent storage for the ``manage_todos`` tool.

Each list has a generated ID and its own JSON file.  Updates to one list are
serialized across processes, written atomically, and never fall back to a
"current" list owned by another session.
"""
import errno
import json
import os
import re
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager

# Path bootstrap: core first, repository root second.
_CORE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_CORE)
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)
if _ROOT not in sys.path:
    sys.path.insert(1, _ROOT)

import paths


_TODO_DIR = paths.TODO_DIR
_LEGACY_TODO_FILE = paths.TODO_FILE
_LOCK_TIMEOUT = 30.0
_ID_PATTERN = re.compile(r"todo_[0-9a-f]{32}\Z")
_VALID_ACTIONS = ("create", "add", "list", "check", "uncheck", "delete", "clear")


class TodoStoreError(ValueError):
    """An expected todo storage or argument error safe to return to the model."""


def _list_path(list_id: str) -> str:
    return os.path.join(_TODO_DIR, f"{list_id}.json")


def _lock_path(name: str) -> str:
    return os.path.join(_TODO_DIR, ".locks", f"{name}.lock")


def _new_list_id() -> str:
    return f"todo_{uuid.uuid4().hex}"


@contextmanager
def _exclusive_lock(name: str):
    """Hold a cross-process lock without letting a stalled owner hang forever."""
    path = _lock_path(name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a+b") as handle:
        if os.name == "nt":
            import msvcrt

            # msvcrt locks a byte range, so lock files need their first byte.
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
        else:
            import fcntl

        deadline = time.monotonic() + _LOCK_TIMEOUT
        acquired = False
        while not acquired:
            try:
                if os.name == "nt":
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except OSError as exc:
                if os.name != "nt" and exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Timed out waiting for todo lock '{name}' after "
                        f"{_LOCK_TIMEOUT:g} seconds."
                    ) from exc
                time.sleep(0.05)
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _atomic_write(list_id: str, data: dict) -> None:
    """Write one list beside its destination, then atomically replace it."""
    os.makedirs(_TODO_DIR, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        dir=_TODO_DIR, prefix=f".{list_id}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, _list_path(list_id))
    finally:
        # After os.replace the temporary name no longer exists.  On an earlier
        # failure, remove only our own temporary file, never the list itself.
        try:
            os.remove(temporary)
        except FileNotFoundError:
            pass


def _normalize_data(data: dict, list_id: str) -> dict:
    if not isinstance(data, dict):
        raise TodoStoreError(f"Todo list '{list_id}' does not contain a JSON object.")
    stored_id = data.get("list_id")
    if stored_id is not None and stored_id != list_id:
        raise TodoStoreError(f"Todo list '{list_id}' has mismatched stored ID metadata.")

    title = data.get("title", "My Tasks")
    if not isinstance(title, str) or not title.strip():
        title = "My Tasks"
    auto_delete = data.get("auto_delete", False)
    if not isinstance(auto_delete, bool):
        raise TodoStoreError(f"Todo list '{list_id}' has an invalid auto_delete value.")

    raw_tasks = data.get("tasks", [])
    if not isinstance(raw_tasks, list):
        raise TodoStoreError(f"Todo list '{list_id}' has an invalid tasks collection.")
    tasks = []
    seen_ids = set()
    for entry in raw_tasks:
        if not isinstance(entry, dict):
            raise TodoStoreError(f"Todo list '{list_id}' contains an invalid task.")
        task_id = entry.get("id")
        text = entry.get("text")
        done = entry.get("done", False)
        if (isinstance(task_id, bool) or not isinstance(task_id, int)
                or task_id < 1 or task_id in seen_ids):
            raise TodoStoreError(f"Todo list '{list_id}' contains an invalid task ID.")
        if not isinstance(text, str) or not text.strip() or not isinstance(done, bool):
            raise TodoStoreError(f"Todo list '{list_id}' contains an invalid task.")
        seen_ids.add(task_id)
        tasks.append({"id": task_id, "text": text, "done": done})

    highest_id = max(seen_ids, default=0)
    next_id = data.get("next_id", highest_id + 1)
    if isinstance(next_id, bool) or not isinstance(next_id, int) or next_id < 1:
        next_id = highest_id + 1
    next_id = max(next_id, highest_id + 1)
    return {
        "list_id": list_id,
        "title": title,
        "auto_delete": auto_delete,
        "tasks": tasks,
        "next_id": next_id,
    }


def _load_list(list_id: str) -> dict:
    try:
        with open(_list_path(list_id), "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError as exc:
        raise TodoStoreError(
            f"No todo list found with ID '{list_id}'. It may have been completed "
            "and automatically deleted."
        ) from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise TodoStoreError(
            f"Todo list '{list_id}' is corrupted; its stored data was not changed."
        ) from exc
    return _normalize_data(data, list_id)


def _validate_list_id(list_id) -> str:
    if list_id is None or (isinstance(list_id, str) and not list_id.strip()):
        raise TodoStoreError(
            "list_id is required for this action. Use the ID returned by 'create'; "
            "there is no implicit current todo list."
        )
    if not isinstance(list_id, str) or not _ID_PATTERN.fullmatch(list_id.strip()):
        raise TodoStoreError(
            "Invalid list_id. Expected the 'todo_' ID returned by 'create'."
        )
    return list_id.strip()


def _validate_retention(value):
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().casefold()
        if normalized in {"true", "1", "yes", "on"}:
            return True
        if normalized in {"false", "0", "no", "off"}:
            return False
    raise TodoStoreError("auto_delete must be a boolean when provided.")


def _validate_task_id(task_id, action: str) -> int:
    if task_id is None:
        raise TodoStoreError(f"task_id is required for '{action}' action.")
    if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id < 1:
        raise TodoStoreError("task_id must be a positive integer.")
    return task_id


def _todo_text(entry) -> str:
    """Normalize model-supplied task entries without failing on dictionaries."""
    if entry is None:
        return ""
    if isinstance(entry, str):
        return entry.strip()
    if isinstance(entry, dict):
        for key in ("description", "text", "task", "content", "title"):
            value = entry.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""
    return str(entry).strip()


def _task_entries(tasks, text) -> list:
    if tasks is not None and not isinstance(tasks, list):
        raise TodoStoreError("tasks must be an array when provided.")
    entries = tasks if tasks else ([text] if text is not None else [])
    return [description for entry in entries
            if (description := _todo_text(entry))]


def _format_todos(data: dict) -> str:
    title = data["title"]
    tasks = data["tasks"]
    lines = [
        f"[TODO] {title}",
        f"list_id: {data['list_id']}",
        f"auto_delete: {str(data['auto_delete']).lower()}",
    ]
    if not tasks:
        lines.extend(("─" * 40, "  (no tasks yet)"))
        return "\n".join(lines) + "\n"

    total = len(tasks)
    done = sum(1 for task in tasks if task["done"])
    lines.extend((
        f"   Progress: {done}/{total} completed ({round(done / total * 100)}%)",
        "─" * 40,
    ))
    for task in tasks:
        box = "[OK]" if task["done"] else "[ ]"
        lines.append(f"  [{task['id']}] {box} {task['text']}")
    return "\n".join(lines) + "\n"


def _migrate_legacy() -> str | None:
    """Move the old single global list once, retaining it after completion."""
    with _exclusive_lock("legacy-migration"):
        if not os.path.exists(_LEGACY_TODO_FILE):
            return None
        try:
            with open(_LEGACY_TODO_FILE, "r", encoding="utf-8") as handle:
                legacy = json.load(handle)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise TodoStoreError(
                "The legacy global todo list is corrupted and was not migrated."
            ) from exc

        for _ in range(20):
            list_id = _new_list_id()
            destination = _list_path(list_id)
            if os.path.exists(destination):
                continue
            data = _normalize_data(legacy, list_id)
            # Legacy data never expressed a deletion preference.  Retention is
            # therefore the only safe default, including for completed tasks.
            data["auto_delete"] = False
            os.makedirs(_TODO_DIR, exist_ok=True)
            os.replace(_LEGACY_TODO_FILE, destination)
            try:
                _atomic_write(list_id, data)
            except Exception:
                # The ID has not been returned yet, so moving the original file
                # back cannot race a caller that already knows the list.
                os.replace(destination, _LEGACY_TODO_FILE)
                raise
            return list_id
        raise TodoStoreError("Could not allocate an ID for the legacy todo list.")


def _migration_notice(result: str, legacy_list_id: str | None) -> str:
    if legacy_list_id is None:
        return result
    separator = "" if result.endswith("\n") else "\n"
    return (
        result + separator
        + "[OK] Migrated the legacy global todo list; it will be retained "
          "after completion (auto_delete=false).\n"
        + f"legacy_list_id: {legacy_list_id}\n"
    )


def _create_list(title, tasks, text, auto_delete) -> str:
    if title is not None and not isinstance(title, str):
        raise TodoStoreError("title must be a string when provided.")
    new_title = title.strip() if title and title.strip() else "My Tasks"
    descriptions = _task_entries(tasks, text)
    new_tasks = [
        {"id": index, "text": description, "done": False}
        for index, description in enumerate(descriptions, start=1)
    ]

    for _ in range(20):
        list_id = _new_list_id()
        with _exclusive_lock(list_id):
            if os.path.exists(_list_path(list_id)):
                continue
            data = {
                "list_id": list_id,
                "title": new_title,
                "auto_delete": True if auto_delete is None else auto_delete,
                "tasks": new_tasks,
                "next_id": len(new_tasks) + 1,
            }
            _atomic_write(list_id, data)
            return (
                f"[OK] Created new todo list '{new_title}' with "
                f"{len(new_tasks)} task(s).\n" + _format_todos(data)
            )
    raise TodoStoreError("Could not allocate a unique todo list ID.")


def _update_list(list_id, action, title, tasks, task_id, text, auto_delete) -> str:
    if action in ("check", "uncheck", "delete"):
        task_id = _validate_task_id(task_id, action)
    descriptions = _task_entries(tasks, text) if action == "add" else []
    if title is not None and not isinstance(title, str):
        raise TodoStoreError("title must be a string when provided.")

    with _exclusive_lock(list_id):
        data = _load_list(list_id)
        if auto_delete is not None:
            data["auto_delete"] = auto_delete

        if action == "list":
            if auto_delete is not None:
                _atomic_write(list_id, data)
            return _format_todos(data)

        if action == "add":
            for description in descriptions:
                new_id = data["next_id"]
                data["tasks"].append(
                    {"id": new_id, "text": description, "done": False}
                )
                data["next_id"] = new_id + 1
            if title and title.strip():
                data["title"] = title.strip()
            _atomic_write(list_id, data)
            message = f"Added {len(descriptions)} task(s) to '{data['title']}'."
            if not descriptions:
                message = "No task text provided. Nothing was added."
            return message + "\n" + _format_todos(data)

        if action in ("check", "uncheck"):
            target = next(
                (task for task in data["tasks"] if task["id"] == task_id), None
            )
            if target is None:
                raise TodoStoreError(
                    f"No task found with ID {task_id} in todo list '{list_id}'."
                )
            target["done"] = action == "check"
            if action == "check":
                if (data["tasks"] and data["auto_delete"]
                        and all(task["done"] for task in data["tasks"])):
                    total = len(data["tasks"])
                    # The final state transition and deletion are protected by
                    # this list's lock; a waiting process sees no list afterwards.
                    os.remove(_list_path(list_id))
                    return (
                        f"[OK] Checked task {task_id}: {target['text']}\n"
                        f"All {total} tasks completed.\n"
                        f"Todo list {list_id} was automatically deleted.\n"
                        f"list_id: {list_id}\n"
                    )
                _atomic_write(list_id, data)
                return (
                    f"[OK] Checked task {task_id}: {target['text']}\n"
                    + _format_todos(data)
                )
            _atomic_write(list_id, data)
            return (
                f"[ ] Unchecked task {task_id}: {target['text']}\n"
                + _format_todos(data)
            )

        if action == "delete":
            target = next(
                (task for task in data["tasks"] if task["id"] == task_id), None
            )
            if target is None:
                raise TodoStoreError(
                    f"No task found with ID {task_id} in todo list '{list_id}'."
                )
            data["tasks"] = [
                task for task in data["tasks"] if task["id"] != task_id
            ]
            _atomic_write(list_id, data)
            return (
                f"[DEL] Deleted task {task_id}: {target['text']}\n"
                + _format_todos(data)
            )

        # clear removes tasks, not the independently addressable list itself.
        data["tasks"] = []
        data["next_id"] = 1
        data["title"] = "My Tasks"
        _atomic_write(list_id, data)
        return (
            "[CLEAR] All tasks cleared. The todo list is now empty.\n"
            + _format_todos(data)
        )


def manage(action: str, title=None, tasks=None, task_id=None, text=None,
           list_id=None, auto_delete=None) -> str:
    """Implement ``manage_todos`` while keeping its result a plain string."""
    legacy_list_id = None
    try:
        normalized_action = action.strip().lower() if isinstance(action, str) else ""
        if normalized_action not in _VALID_ACTIONS:
            return (
                f"[ERROR] Unknown action '{action}'. Valid: "
                + ", ".join(_VALID_ACTIONS) + "."
            )
        retention = _validate_retention(auto_delete)
        if normalized_action == "create" and list_id is not None:
            raise TodoStoreError(
                "create generates its own list_id; do not provide one."
            )
        if normalized_action != "create":
            list_id = _validate_list_id(list_id)

        legacy_list_id = _migrate_legacy()
        if normalized_action == "create":
            result = _create_list(title, tasks, text, retention)
        else:
            result = _update_list(
                list_id, normalized_action, title, tasks, task_id, text, retention
            )
    except (TodoStoreError, TimeoutError, OSError) as exc:
        result = f"[ERROR] {exc}\n"
    return _migration_notice(result, legacy_list_id)
