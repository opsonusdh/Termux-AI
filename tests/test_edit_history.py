"""Edit history (/undo) — behavior tests through the real file tools.

Exercises the full chain: ``write_file``/``find_replace`` record the
pre-edit state, ``/undo`` (``edit_history.undo()``) restores it, tombstones
remove created files, the permission gate can deny a restore, and the
window prunes old records.

The store lives in ``data/edit_history`` — the tests point it at a temp
directory (paths.DATA_DIR monkeypatch) so the device's real undo history
is never touched.
"""
import json
import os
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
CORE = os.path.join(REPO_ROOT, "core")
if CORE not in sys.path:
    sys.path.insert(0, CORE)

import paths
import pytest

import core.edit_history as edit_history
from core.tools import write_file, find_replace


@pytest.fixture(autouse=True)
def isolated_store(tmp_path, monkeypatch):
    """Isolate the store, the permission gate and the workspace."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setattr(paths, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(edit_history, "HISTORY_DIR",
                        str(data_dir / "edit_history"))
    monkeypatch.setattr(edit_history, "EDIT_BACKUPS_DIR",
                        str(data_dir / "edit_history" / "edits"))
    monkeypatch.setattr(edit_history, "INDEX_FILE",
                        str(data_dir / "edit_history" / "index.json"))
    monkeypatch.setattr(paths, "ROOT", str(tmp_path))

    from core import permissions
    # Approve every permission request — the gate's own behavior is
    # verified by its tests; here it would only prompt.
    monkeypatch.setattr(
        permissions, "request_file_permission",
        lambda action, p: (True, "OK"))
    monkeypatch.setattr(
        permissions, "request_content_permission",
        lambda action, p, content: (True, "OK"))

    yield tmp_path


def _read(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def test_write_then_undo_restores_content(isolated_store):
    target = isolated_store / "file.txt"
    target.write_text("original content\n")

    result = write_file(str(target), "overwritten content\n")
    assert "Successfully wrote" in result
    assert _read(target) == "overwritten content\n"

    message = edit_history.undo()
    assert "Undone" in message
    assert _read(target) == "original content\n"


def test_undo_removes_created_file(isolated_store):
    target = isolated_store / "new_file.txt"
    write_file(str(target), "fresh\n")
    assert target.exists()

    message = edit_history.undo()
    assert "removed" in message
    assert not target.exists()


def test_find_replace_undo_roundtrip(isolated_store):
    target = isolated_store / "code.py"
    target.write_text("value = 1\nvalue = 1\n")

    result = find_replace(str(target), "value = 1", "value = 2")
    assert "Successfully replaced 2" in result
    assert _read(target) == "value = 2\nvalue = 2\n"

    message = edit_history.undo()
    assert "Undone" in message
    assert _read(target) == "value = 1\nvalue = 1\n"


def test_repeated_undo_walks_back(isolated_store):
    target = isolated_store / "file.txt"
    target.write_text("v1\n")
    write_file(str(target), "v2\n")
    write_file(str(target), "v3\n")
    assert _read(target) == "v3\n"

    assert "Undone" in edit_history.undo()
    assert _read(target) == "v2\n"
    assert "Undone" in edit_history.undo()
    assert _read(target) == "v1\n"


def test_undo_restores_exact_bytes(isolated_store):
    target = isolated_store / "blob.bin"
    payload = bytes([0, 159, 146, 150, 255]) + b"tail"
    target.write_bytes(payload)

    write_file(str(target), "text now")
    edit_history.undo()
    assert target.read_bytes() == payload


def test_undo_empty_history(isolated_store):
    message = edit_history.undo()
    assert "Nothing to undo" in message


def test_list_edits_reports_records(isolated_store):
    target = isolated_store / "file.txt"
    target.write_text("a\n")
    write_file(str(target), "b\n")
    listing = edit_history.list_edits()
    assert "write:overwrite" in listing
    assert "file.txt" in listing


def test_no_record_for_failed_edit(isolated_store):
    # An invalid mode must not grow the history — no edit happens.
    target = isolated_store / "file.txt"
    target.write_text("stay\n")
    result = write_file(str(target), "x", mode="bogus")
    assert "[ERROR]" in result
    message = edit_history.undo()
    assert "Nothing to undo" in message
    assert _read(target) == "stay\n"


def test_undo_denied_by_permission_keeps_record(isolated_store, monkeypatch):
    target = isolated_store / "file.txt"
    target.write_text("original\n")
    write_file(str(target), "changed\n")

    from core import permissions
    monkeypatch.setattr(
        permissions, "request_file_permission",
        lambda action, p: (False, "Denied: protected path"))

    message = edit_history.undo()
    assert "Undo denied" in message
    assert _read(target) == "changed\n"

    # The record survives a denied undo: re-enable approval and undo again.
    monkeypatch.setattr(
        permissions, "request_file_permission", lambda action, p: (True, "OK"))
    assert "Undone" in edit_history.undo()
    assert _read(target) == "original\n"


def test_window_prunes_old_records(isolated_store, monkeypatch):
    monkeypatch.setattr(edit_history, "MAX_EDITS", 3)
    target = isolated_store / "file.txt"
    for i in range(5):
        write_file(str(target), f"v{i}\n")

    entries = json.loads(
        open(edit_history.INDEX_FILE, encoding="utf-8").read())
    assert len(entries) == 3
    backups = [f for f in os.listdir(edit_history.EDIT_BACKUPS_DIR)
               if f.endswith(".bak")]
    assert len(backups) == 3
