"""Isolated todo lists: generated IDs, retention, migration, concurrency.

``manage_todos`` used to keep one global list in ``logs/todos.json``, so two
concurrent sessions overwrote each other and ``create`` destroyed whatever
existed before.  The store now keeps one generated ID — and one JSON file —
per list under ``logs/todo_lists/``.  These tests pin the contract that made
that change safe: no implicit current list, automatic deletion exactly when a
list finishes, retention that can be changed before the final check, a
one-time migration of the legacy file, and updates that survive genuine
cross-process races.
"""
import json
import os
import re
import subprocess
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from core import todo_store  # noqa: E402

# \b, not \Z: IDs are searched inside multi-line tool output.
ID_PATTERN = re.compile(r"todo_[0-9a-f]{32}\b")


# ── fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture
def store(tmp_path, monkeypatch):
    """Point the todo store at a private directory for this test."""
    todo_dir = tmp_path / "todo_lists"
    legacy = tmp_path / "todos.json"
    monkeypatch.setattr(todo_store, "_TODO_DIR", str(todo_dir))
    monkeypatch.setattr(todo_store, "_LEGACY_TODO_FILE", str(legacy))
    return todo_store


def _list_id(output: str) -> str:
    match = ID_PATTERN.search(output)
    assert match, f"no generated list_id in output:\n{output}"
    return match.group(0)


def _stored(store, list_id: str) -> dict:
    with open(os.path.join(store._TODO_DIR, f"{list_id}.json"),
              encoding="utf-8") as handle:
        return json.load(handle)


def _exists(store, list_id: str) -> bool:
    return os.path.exists(os.path.join(store._TODO_DIR, f"{list_id}.json"))


# ── the generated-ID contract ─────────────────────────────────────────────────

def test_create_returns_generated_id_and_persists(store):
    out = store.manage("create", title="Ship", tasks=["alpha", "beta"])
    list_id = _list_id(out)
    assert f"list_id: {list_id}" in out
    data = _stored(store, list_id)
    assert data["list_id"] == list_id
    assert data["title"] == "Ship"
    assert [task["text"] for task in data["tasks"]] == ["alpha", "beta"]
    # New lists default to automatic deletion once complete.
    assert data["auto_delete"] is True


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
    assert "No todo list found" in store.manage(
        "list", list_id=f"todo_{'0' * 32}")
    out = store.manage("list", list_id="not-an-id")
    assert out.startswith("[ERROR]") and "Invalid list_id" in out
    out = store.manage("list", list_id="../../etc/passwd")
    assert out.startswith("[ERROR]") and "Invalid list_id" in out
    # create refuses a caller-supplied ID rather than adopting it.
    out = store.manage("create", list_id="todo_" + "a" * 32)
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


# ── legacy migration ─────────────────────────────────────────────────────────

def _write_legacy(store, payload):
    with open(store._LEGACY_TODO_FILE, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)


def test_legacy_list_migrates_once_with_retention(store):
    _write_legacy(store, {
        "title": "Old Global", "next_id": 3,
        "tasks": [{"id": 1, "text": "legacy one", "done": False},
                  {"id": 2, "text": "legacy two", "done": True}],
    })
    out = store.manage("add", tasks=["x"],
                       list_id=f"todo_{'1' * 32}")  # any action triggers it
    assert out.startswith("[ERROR]")  # that ID does not exist…
    # …but the migration still ran first and is reported.
    assert "legacy_list_id:" in out

    migrated = _list_id(out.split("legacy_list_id:")[1])
    data = _stored(store, migrated)
    assert data["title"] == "Old Global"
    assert [task["text"] for task in data["tasks"]] == ["legacy one", "legacy two"]
    assert data["auto_delete"] is False  # legacy data never chose deletion
    assert not os.path.exists(store._LEGACY_TODO_FILE)

    # A second call must not migrate anything again.
    out2 = store.manage("list", list_id=migrated)
    assert "legacy_list_id:" not in out2


def test_corrupt_legacy_list_is_not_migrated(store):
    with open(store._LEGACY_TODO_FILE, "w", encoding="utf-8") as handle:
        handle.write("{not json")
    out = store.manage("create", tasks=["fresh"])
    # Creation is refused while the legacy file is unreadable — the user's
    # data is never silently abandoned, and no new list quietly appeared.
    assert out.startswith("[ERROR]") and "corrupted" in out
    assert not ID_PATTERN.search(out)
    assert os.path.exists(store._LEGACY_TODO_FILE)  # left untouched


# ── real cross-process concurrency ───────────────────────────────────────────

DRIVER = """import json, os, sys
for p in (os.environ["CORE_DIR"], os.environ["ROOT_DIR"]):
    if p not in sys.path:
        sys.path.insert(0, p)
import paths
paths.TODO_DIR = os.environ["TODO_DIR"]
paths.TODO_FILE = os.environ["LEGACY_FILE"]
import todo_store
kwargs = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
print(todo_store.manage(sys.argv[1], **kwargs))
"""


@pytest.fixture
def driver(tmp_path, monkeypatch):
    """Run store calls in fresh subprocesses against a shared directory."""
    todo_dir = tmp_path / "todo_lists"
    script = tmp_path / "driver.py"
    script.write_text(DRIVER, encoding="utf-8")
    env = dict(os.environ,
               CORE_DIR=os.path.join(REPO_ROOT, "core"),
               ROOT_DIR=REPO_ROOT,
               TODO_DIR=str(todo_dir),
               LEGACY_FILE=str(tmp_path / "todos.json"))

    def run(action, kwargs=None, wait=True):
        argv = [sys.executable, str(script), action,
                json.dumps(kwargs or {})]
        process = subprocess.Popen(argv, env=env, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True)
        if not wait:
            return process
        out, err = process.communicate(timeout=60)
        return out

    return run


def test_concurrent_adds_across_processes(store, driver):
    list_id = _list_id(driver("create", {"title": "Race", "tasks": ["seed"]}))

    processes = [driver("add", {"list_id": list_id, "text": f"task {n}"},
                        wait=False)
                 for n in range(6)]
    for process in processes:
        out, _err = process.communicate(timeout=60)
        assert "ERROR" not in out, out

    data = _stored(store, list_id)
    texts = [task["text"] for task in data["tasks"]]
    assert texts[0] == "seed"
    assert sorted(texts[1:]) == sorted(f"task {n}" for n in range(6))
    assert data["next_id"] == 8  # no ID was handed out twice


def test_concurrent_final_check_is_atomic(store, driver):
    list_id = _list_id(driver("create", {"tasks": ["last one"]}))

    processes = [driver("check", {"list_id": list_id, "task_id": 1},
                        wait=False) for _ in range(2)]
    outputs = [process.communicate(timeout=60)[0] for process in processes]

    # The confirmation sentence ("was automatically deleted") only appears in
    # a winning result; the loser's error mentions deletion too, so match it
    # exactly — otherwise the race could look like two winners.
    deleted = [out for out in outputs if "was automatically deleted." in out]
    errors = [out for out in outputs if out.startswith("[ERROR]")]
    assert len(deleted) == 1, outputs
    assert len(errors) == 1, outputs
    assert not _exists(store, list_id)


# ── schema and dispatch wiring ───────────────────────────────────────────────

def test_schema_advertises_list_id_and_auto_delete():
    from core import tools
    schema = next(tool["function"] for tool in tools.TOOLS_DESCRIPTION
                  if tool["function"]["name"] == "manage_todos")
    properties = schema["parameters"]["properties"]
    assert "list_id" in properties and "auto_delete" in properties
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
    out = call("check", list_id=list_id, task_id=1)
    assert "automatically deleted" in out
    assert not _exists(store, list_id)
