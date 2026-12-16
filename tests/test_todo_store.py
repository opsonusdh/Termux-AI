"""Session-local todo lists: sequential IDs, retention, import, thread safety.

``manage_todos`` keeps its lists in this process's memory under small
sequential IDs (1, 2, 3 …) and writes nothing to disk.  These tests pin the
contract that keeps that safe: no implicit current list, automatic deletion
exactly when a list finishes, retention that can be changed before the final
check, a one-time import of lists saved by the earlier disk-based store, and
updates that survive genuine thread races.
"""
import json
import os
import re
import sys
import threading
import time

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from core import todo_store  # noqa: E402

# IDs are searched inside multi-line tool output.
ID_LINE = re.compile(r"^list_id: ([1-9][0-9]*)$", re.MULTILINE)


# ── fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture
def store(tmp_path, monkeypatch):
    """A private disk location (import only) and fresh RAM state per test."""
    monkeypatch.setattr(todo_store, "_TODO_DIR", str(tmp_path / "todo_lists"))
    monkeypatch.setattr(todo_store, "_LEGACY_TODO_FILE",
                        str(tmp_path / "todos.json"))
    todo_store._LISTS.clear()
    monkeypatch.setattr(todo_store, "_NEXT_LIST_ID", 1)
    monkeypatch.setattr(todo_store, "_LOADED", False)
    monkeypatch.setattr(todo_store, "_IMPORT_NOTICE", None)
    return todo_store


def _list_id(output: str) -> str:
    match = ID_LINE.search(output)
    assert match, f"no list_id in output:\n{output}"
    return match.group(1)


def _stored(store, list_id: str) -> dict:
    return store._LISTS[list_id]


def _exists(store, list_id: str) -> bool:
    return list_id in store._LISTS


# ── the generated-ID contract ─────────────────────────────────────────────────

def test_create_returns_sequential_ids_and_never_writes_disk(store):
    first = _list_id(store.manage("create", title="Ship", tasks=["alpha", "beta"]))
    second = _list_id(store.manage("create", title="Second", tasks=["one"]))
    assert (first, second) == ("1", "2")
    data = _stored(store, first)
    assert data["list_id"] == first
    assert data["title"] == "Ship"
    assert [task["text"] for task in data["tasks"]] == ["alpha", "beta"]
    # New lists default to automatic deletion once complete.
    assert data["auto_delete"] is True
    # Nothing touched the disk: no list directory, no legacy file.
    assert not os.path.exists(store._TODO_DIR)
    assert not os.path.exists(store._LEGACY_TODO_FILE)


def test_lists_are_independent(store):
    first = _list_id(store.manage("create", title="A", tasks=["one"]))
    second = _list_id(store.manage("create", title="B", tasks=["one"]))
    assert first != second

    # Task IDs are local to a list: both lists have a task 1.
    assert "[1] [ ] one" in store.manage("list", list_id=first)
    assert "[1] [ ] one" in store.manage("list", list_id=second)

    # Updating one list never touches the other.
    store.manage("add", list_id=first, text="two")
    out_second = store.manage("list", list_id=second)
    assert "two" not in out_second
    assert len(_stored(store, second)["tasks"]) == 1


def test_missing_list_id_is_an_error_without_fallback(store):
    list_id = _list_id(store.manage("create", title="Only", tasks=["one"]))
    out = store.manage("list")
    assert out.startswith("[ERROR]")
    assert "list_id is required" in out
    # The existing list must not become an implicit fallback.
    assert "Only" not in out and "[1]" not in out
    assert _exists(store, list_id)


def test_unknown_and_malformed_list_ids_are_errors(store):
    assert "No todo list found" in store.manage("list", list_id="999")
    out = store.manage("list", list_id="not-an-id")
    assert out.startswith("[ERROR]") and "Invalid list_id" in out
    out = store.manage("list", list_id="../../etc/passwd")
    assert out.startswith("[ERROR]") and "Invalid list_id" in out
    out = store.manage("list", list_id="todo_" + "a" * 32)
    assert out.startswith("[ERROR]") and "Invalid list_id" in out
    # create refuses a caller-supplied ID rather than adopting it.
    out = store.manage("create", list_id="3")
    assert out.startswith("[ERROR]") and "own list_id" in out


# ── automatic deletion and retention ─────────────────────────────────────────

def test_final_check_deletes_automatically(store):
    list_id = _list_id(store.manage("create", tasks=["a", "b"]))
    out = store.manage("check", list_id=list_id, task_id=1)
    assert "automatically deleted" not in out
    assert _exists(store, list_id)

    out = store.manage("check", list_id=list_id, task_id=2)
    assert "All 2 tasks completed." in out
    assert f"Todo list {list_id} was automatically deleted." in out
    assert not _exists(store, list_id)

    # The deleted ID cannot be listed or resurrected with uncheck.
    assert "No todo list found" in store.manage("list", list_id=list_id)
    assert "No todo list found" in store.manage(
        "uncheck", list_id=list_id, task_id=2)


def test_new_empty_list_is_not_deleted(store):
    list_id = _list_id(store.manage("create", title="Empty"))
    assert _exists(store, list_id)
    out = store.manage("list", list_id=list_id)
    assert "(no tasks yet)" in out


def test_retained_list_survives_completion(store):
    list_id = _list_id(
        store.manage("create", tasks=["a", "b"], auto_delete=False))
    store.manage("check", list_id=list_id, task_id=1)
    out = store.manage("check", list_id=list_id, task_id=2)
    # Reaching 100% is shown, but nothing is deleted and the list stays.
    assert "Progress: 2/2 completed (100%)" in out
    assert "automatically deleted" not in out
    assert _exists(store, list_id)
    # A retained list stays reviewable, including unchecking.
    out = store.manage("uncheck", list_id=list_id, task_id=2)
    assert "[ ] b" in out


def test_retention_can_be_changed_before_the_final_check(store):
    list_id = _list_id(store.manage("create", tasks=["a", "b"]))
    store.manage("check", list_id=list_id, task_id=1)
    # Any update action may set retention; 'list' with auto_delete changes it
    # without adding a task.
    store.manage("list", list_id=list_id, auto_delete=False)
    assert _stored(store, list_id)["auto_delete"] is False
    out = store.manage("check", list_id=list_id, task_id=2)
    assert "automatically deleted" not in out
    assert _exists(store, list_id)


def test_auto_delete_accepts_string_values(store):
    # Models sometimes send booleans as strings; retention must still work.
    list_id = _list_id(store.manage("create", tasks=["a"], auto_delete="false"))
    assert _stored(store, list_id)["auto_delete"] is False
    out = store.manage("check", list_id=list_id, task_id=1)
    assert "automatically deleted" not in out

    list_id = _list_id(store.manage("create", tasks=["a"], auto_delete="true"))
    out = store.manage("check", list_id=list_id, task_id=1)
    assert "automatically deleted" in out


def test_auto_delete_rejects_non_boolean_garbage(store):
    out = store.manage("create", tasks=["a"], auto_delete="maybe")
    assert out.startswith("[ERROR]") and "auto_delete" in out


# ── task-level edges ─────────────────────────────────────────────────────────

def test_delete_last_task_is_not_completion(store):
    list_id = _list_id(store.manage("create", tasks=["only"]))
    out = store.manage("delete", list_id=list_id, task_id=1)
    assert "[DEL]" in out
    assert _exists(store, list_id)
    assert "(no tasks yet)" in store.manage("list", list_id=list_id)


def test_clear_keeps_the_list_and_its_setting(store):
    list_id = _list_id(
        store.manage("create", title="Keep", tasks=["a", "b"],
                     auto_delete=False))
    out = store.manage("clear", list_id=list_id)
    assert "[CLEAR]" in out
    assert _exists(store, list_id)
    data = _stored(store, list_id)
    assert data["tasks"] == [] and data["auto_delete"] is False


def test_task_validation_errors(store):
    list_id = _list_id(store.manage("create", tasks=["a"]))
    assert store.manage("check", list_id=list_id).startswith("[ERROR]")
    assert "No task found with ID 9" in store.manage(
        "check", list_id=list_id, task_id=9)
    assert "Unknown action" in store.manage("frobnicate", list_id=list_id)


# ── the one-time import of saved disk lists ──────────────────────────────────

def _write_list_file(store, name, payload, mtime=None):
    os.makedirs(store._TODO_DIR, exist_ok=True)
    path = os.path.join(store._TODO_DIR, f"{name}.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def test_saved_disk_lists_are_imported_once(store):
    old = time.time() - 7200
    _write_list_file(store, "todo_" + "a" * 32, {
        "title": "Older", "next_id": 2,
        "tasks": [{"id": 1, "text": "from disk", "done": False}],
    }, mtime=old)
    _write_list_file(store, "todo_" + "b" * 32, {
        "title": "Newer", "next_id": 2,
        "tasks": [{"id": 1, "text": "second", "done": True}],
    }, mtime=old + 60)

    # Any first call performs the import; this one addresses a stale ID.
    out = store.manage("list", list_id="42")
    assert out.startswith("[ERROR]")
    assert "Imported saved todo list(s)" in out
    assert f"todo_{'a' * 32} -> 1" in out
    assert f"todo_{'b' * 32} -> 2" in out

    # The imported lists work under their new numeric IDs.
    assert "from disk" in store.manage("list", list_id="1")
    assert _stored(store, "2")["tasks"][0]["done"] is True
    # The next created list continues the sequence.
    assert _list_id(store.manage("create", tasks=["fresh"])) == "3"

    # The disk files were left untouched, and nothing new was written.
    assert os.path.exists(os.path.join(store._TODO_DIR, "todo_" + "a" * 32 + ".json"))
    assert len(os.listdir(store._TODO_DIR)) == 2


def test_import_happens_once_per_process(store):
    _write_list_file(store, "todo_" + "c" * 32, {
        "title": "Once", "tasks": [{"id": 1, "text": "x", "done": False}],
    })
    store.manage("create", tasks=["trigger"])
    out = store.manage("create", tasks=["again"])
    assert "Imported saved todo list(s)" not in out


def test_corrupt_disk_lists_are_skipped(store):
    os.makedirs(store._TODO_DIR, exist_ok=True)
    with open(os.path.join(store._TODO_DIR, "todo_" + "d" * 32), "w",
              encoding="utf-8") as handle:
        handle.write("{not json")
    out = store.manage("create", tasks=["fresh"])
    # Creation still works; the unreadable file is simply not imported.
    assert "[OK] Created" in out
    assert "Imported saved todo list(s)" not in out


def test_legacy_single_file_is_imported_with_retention(store):
    with open(store._LEGACY_TODO_FILE, "w", encoding="utf-8") as handle:
        json.dump({
            "title": "Old Global", "next_id": 2,
            "tasks": [{"id": 1, "text": "legacy one", "done": False}],
        }, handle)
    out = store.manage("create", tasks=["fresh"])
    assert "Imported saved todo list(s)" in out
    assert "legacy -> 1" in out
    assert _stored(store, "1")["title"] == "Old Global"
    # Legacy data never expressed a deletion preference, so retention is
    # the only safe default.
    assert _stored(store, "1")["auto_delete"] is False


# ── thread safety ────────────────────────────────────────────────────────────

def test_concurrent_adds_across_threads(store):
    list_id = _list_id(store.manage("create", title="Race", tasks=["seed"]))

    def add(number):
        out = store.manage("add", list_id=list_id, text=f"task {number}")
        assert "ERROR" not in out

    threads = [threading.Thread(target=add, args=(n,)) for n in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    data = _stored(store, list_id)
    texts = [task["text"] for task in data["tasks"]]
    assert texts[0] == "seed"
    assert sorted(texts[1:]) == sorted(f"task {n}" for n in range(6))
    assert data["next_id"] == 8  # no ID was handed out twice


def test_concurrent_creates_get_distinct_ids(store):
    ids: list[str] = []
    lock = threading.Lock()

    def create():
        out = store.manage("create", tasks=["t"])
        got = _list_id(out)
        with lock:
            ids.append(got)

    threads = [threading.Thread(target=create) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert sorted(ids, key=int) == ["1", "2", "3", "4", "5"]


# ── schema and dispatch wiring ───────────────────────────────────────────────

def test_schema_advertises_list_id_and_auto_delete():
    from core import tools
    schema = next(tool["function"] for tool in tools.TOOLS_DESCRIPTION
                  if tool["function"]["name"] == "manage_todos")
    properties = schema["parameters"]["properties"]
    assert "list_id" in properties and "auto_delete" in properties
    assert properties["list_id"]["type"] == "integer"
    assert schema["parameters"]["required"] == ["action"]
    import inspect
    parameters = inspect.signature(tools.manage_todos).parameters
    assert "list_id" in parameters and "auto_delete" in parameters


def test_dispatch_passes_new_arguments(store, monkeypatch):
    from core import llm_client, runtime_log
    monkeypatch.setattr(runtime_log, "log_tool_result",
                        lambda *args, **kwargs: None)

    def call(action, **kwargs):
        return llm_client._dispatch_tool({"function": {
            "name": "manage_todos",
            "arguments": json.dumps({"action": action, **kwargs}),
        }})

    out = call("create", title="Via dispatch", tasks=["only"])
    list_id = _list_id(out)
    # Providers commonly decode the bare numeric ID as a JSON integer.
    out = call("list", list_id=int(list_id))
    assert "Via dispatch" in out
    out = call("check", list_id=int(list_id), task_id=1)
    assert "automatically deleted" in out
    assert not _exists(store, list_id)


def test_boolean_list_ids_are_not_accepted_as_numbers(store):
    _list_id(store.manage("create", tasks=["one"]))
    out = store.manage("list", list_id=True)
    assert out.startswith("[ERROR]") and "Invalid list_id" in out
