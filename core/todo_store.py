"""Session-local, in-memory storage for the ``manage_todos`` tool.

Each list lives in RAM for the life of the process and carries a small
sequential ID — ``1``, ``2``, ``3`` … — instead of a JSON file under
``logs/todo_lists/``.  Nothing the tool does writes to disk: a todo list is
a scratchpad for the session that created it, and the tool result already
carries the full state to whoever needs it afterwards.

The trade-off is accepted deliberately: lists do not survive a restart and
are not shared between processes (the terminal CLI and the web server each
hold their own store).  On first use, lists left behind by earlier
disk-based versions are imported once, so work created before the switch
keeps working under its new numeric ID; the disk copies are then never
read or written again by the store.
"""
import json
import os
import re
import sys
import threading
import time

# Path bootstrap: core first, repository root second.
_CORE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_CORE)
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)
if _ROOT not in sys.path:
    sys.path.insert(1, _ROOT)

import paths


_LISTS: dict[str, dict] = {}
_LOCK = threading.RLock()
_LOADED = False
_NEXT_LIST_ID = 1
_IMPORT_NOTICE: str | None = None

_LEGACY_TODO_FILE = paths.TODO_FILE
_TODO_DIR = paths.TODO_DIR
_ID_PATTERN = re.compile(r"[1-9][0-9]*\Z")
_VALID_ACTIONS = ("create", "add", "list", "check", "uncheck", "delete", "clear")


class TodoStoreError(ValueError):
    """An expected todo storage or argument error safe to return to the model."""


def _normalize_data(data, list_id: str) -> dict:
    """Validate one imported list the same way the disk store once did."""
    if not isinstance(data, dict):
        raise TodoStoreError(f"Todo list '{list_id}' does not contain a JSON object.")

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


def _allocate_list_id() -> str:
    """Hand out the next sequential list ID (1, 2, 3 …)."""
    global _NEXT_LIST_ID
    list_id = str(_NEXT_LIST_ID)
    _NEXT_LIST_ID += 1
    return list_id


def _import_disk_lists() -> None:
    """Import lists saved by the earlier disk-based store, once per process.

    Files are read oldest-first so IDs follow the order the lists were
    created in.  A file that cannot be parsed is skipped: this is a
    courtesy import of optional continuity data, not a migration the
    runtime may fail on.  The files stay on disk untouched.
    """
    global _LOADED, _IMPORT_NOTICE
    imported: list[tuple[str, str]] = []  # (old id or path, new id)

    candidates: list[tuple[float, str, str]] = []  # (mtime, path, kind)
    if os.path.isfile(_LEGACY_TODO_FILE):
        try:
            candidates.append((os.path.getmtime(_LEGACY_TODO_FILE),
                               _LEGACY_TODO_FILE, "legacy"))
        except OSError:
            pass
    if os.path.isdir(_TODO_DIR):
        for name in os.listdir(_TODO_DIR):
            if not name.endswith(".json"):
                continue
            path = os.path.join(_TODO_DIR, name)
            if not os.path.isfile(path):
                continue
            try:
                candidates.append((os.path.getmtime(path), path, "list"))
            except OSError:
                continue

    for _mtime, path, kind in sorted(candidates):
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            continue
        old_id = os.path.basename(path)[:-5] if kind == "list" else "legacy"
        try:
            normalized = _normalize_data(data, "pending")
        except TodoStoreError:
            continue
        # The legacy single list never expressed a deletion preference, so
        # it keeps the safe retention default it always had.
        if kind == "legacy":
            normalized["auto_delete"] = False
        list_id = _allocate_list_id()
        normalized["list_id"] = list_id
        _LISTS[list_id] = normalized
        imported.append((old_id, list_id))

    _LOADED = True
    if imported:
        lines = ["[OK] Imported saved todo list(s) into session memory "
                 "(old disk ID -> new ID):"]
        lines.extend(f"  {old} -> {new}" for old, new in imported)
        _IMPORT_NOTICE = "\n".join(lines) + "\n"


def _validate_list_id(list_id) -> str:
    if list_id is None or (isinstance(list_id, str) and not list_id.strip()):
        raise TodoStoreError(
            "list_id is required for this action. Use the ID returned by 'create'; "
            "there is no implicit current todo list."
        )
    if isinstance(list_id, bool):
        raise TodoStoreError("Invalid list_id. Expected the numeric ID returned by 'create'.")
    if isinstance(list_id, int):
        list_id = str(list_id)
    if not isinstance(list_id, str) or not _ID_PATTERN.fullmatch(list_id.strip()):
        raise TodoStoreError(
            "Invalid list_id. Expected the numeric ID returned by 'create'."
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


def _create_list(title, tasks, text, auto_delete) -> str:
    if title is not None and not isinstance(title, str):
        raise TodoStoreError("title must be a string when provided.")
    new_title = title.strip() if title and title.strip() else "My Tasks"
    descriptions = _task_entries(tasks, text)
    new_tasks = [
        {"id": index, "text": description, "done": False}
        for index, description in enumerate(descriptions, start=1)
    ]

    list_id = _allocate_list_id()
    data = {
        "list_id": list_id,
        "title": new_title,
        "auto_delete": True if auto_delete is None else auto_delete,
        "tasks": new_tasks,
        "next_id": len(new_tasks) + 1,
    }
    _LISTS[list_id] = data
    return (
        f"[OK] Created new todo list '{new_title}' with "
        f"{len(new_tasks)} task(s).\n" + _format_todos(data)
    )


def _update_list(list_id, action, title, tasks, task_id, text, auto_delete) -> str:
    if action in ("check", "uncheck", "delete"):
        task_id = _validate_task_id(task_id, action)
    descriptions = _task_entries(tasks, text) if action == "add" else []
    if title is not None and not isinstance(title, str):
        raise TodoStoreError("title must be a string when provided.")

    data = _LISTS.get(list_id)
    if data is None:
        raise TodoStoreError(
            f"No todo list found with ID '{list_id}'. It may have been completed "
            "and automatically deleted, or it belongs to another session — "
            "lists live in this process's memory only."
        )
    if auto_delete is not None:
        data["auto_delete"] = auto_delete

    if action == "list":
        return _format_todos(data)

    if action == "add":
        if not descriptions:
            return "No task text provided. Nothing was added.\n" + _format_todos(data)
        for description in descriptions:
            new_id = data["next_id"]
            data["tasks"].append(
                {"id": new_id, "text": description, "done": False}
            )
            data["next_id"] = new_id + 1
        if title and title.strip():
            data["title"] = title.strip()
        message = f"Added {len(descriptions)} task(s) to '{data['title']}'."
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
                del _LISTS[list_id]
                return (
                    f"[OK] Checked task {task_id}: {target['text']}\n"
                    f"All {total} tasks completed.\n"
                    f"Todo list {list_id} was automatically deleted.\n"
                    f"list_id: {list_id}\n"
                )
            return (
                f"[OK] Checked task {task_id}: {target['text']}\n"
                + _format_todos(data)
            )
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
        return (
            f"[DEL] Deleted task {task_id}: {target['text']}\n"
            + _format_todos(data)
        )

    # clear removes tasks, not the independently addressable list itself.
    data["tasks"] = []
    data["next_id"] = 1
    data["title"] = "My Tasks"
    return (
        "[CLEAR] All tasks cleared. The todo list is now empty.\n"
        + _format_todos(data)
    )


def manage(action: str, title=None, tasks=None, task_id=None, text=None,
           list_id=None, auto_delete=None) -> str:
    """Implement ``manage_todos`` while keeping its result a plain string."""
    global _IMPORT_NOTICE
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

        with _LOCK:
            if not _LOADED:
                _import_disk_lists()
            if normalized_action == "create":
                result = _create_list(title, tasks, text, retention)
            else:
                result = _update_list(
                    list_id, normalized_action, title, tasks, task_id, text, retention
                )
    except TodoStoreError as exc:
        result = f"[ERROR] {exc}\n"

    # The one-time import notice is reported with whichever result carried
    # the first store access — even when that call itself was an error.
    with _LOCK:
        notice, _IMPORT_NOTICE = _IMPORT_NOTICE, None
    if notice:
        separator = "" if result.endswith("\n") else "\n"
        result = result + separator + notice
    return result
