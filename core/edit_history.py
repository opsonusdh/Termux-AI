"""Edit history — the checkpoint store behind ``/undo``.

Every structured file mutation the runtime makes itself — ``write_file``
in any mode, ``find_replace`` with or without a segment — records the
file's pre-edit bytes here *before* the change is applied.  ``/undo``
pops the newest record and restores it, so the last structured edit can
be taken back exactly; repeated ``/undo`` walks further back.  (Aider's
``/undo``, Cline's checkpoints, Gemini's rewind — every harness has a
variant of this; ours works over the edits the file tools make.  Shell
commands are not recorded — a shell edit can touch arbitrary bytes and
the structured tools cover what the model edits.)

Storage, resolved through paths.py:

* ``data/edit_history/index.json`` — the record list, newest last;
  each entry: ``seq, path, tool, ts, backup, existed, size``.
* ``data/edit_history/edits/<seq>.bak`` — the file's exact pre-edit
  bytes.  Bytes, not text: a restore must be byte-faithful even for a
  file with a broken encoding.

Semantics:

* A file that did not exist before the edit is a *tombstone* — undoing
  it removes the file again.
* ``undo()`` restores through the same permission gate as a write, so a
  protected path is never restored without approval.
* The window is rolling (``MAX_EDITS``); older records and their
  backups are pruned on every record.
* Recording must never break the edit it guards: a failed backup is
  logged and skipped, and the edit proceeds without an undo point.
"""
import json
import os
import shutil
import sys
import threading
import time

_CORE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_CORE)
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)
if _ROOT not in sys.path:
    sys.path.insert(1, _ROOT)

import paths

#: How many undo records to keep.  The rest are pruned with their backups.
MAX_EDITS = 100

HISTORY_DIR = os.path.join(paths.DATA_DIR, "edit_history")
EDIT_BACKUPS_DIR = os.path.join(HISTORY_DIR, "edits")
INDEX_FILE = os.path.join(HISTORY_DIR, "index.json")

_lock = threading.Lock()


def _load_index() -> list:
    try:
        with open(INDEX_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _save_index(entries: list) -> None:
    os.makedirs(HISTORY_DIR, exist_ok=True)
    tmp = INDEX_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(entries, fh, indent=2)
    os.replace(tmp, INDEX_FILE)


def _prune(entries: list) -> None:
    """Delete the backups of records that fell out of the window."""
    os.makedirs(EDIT_BACKUPS_DIR, exist_ok=True)
    keep_seqs = {entry.get("seq") for entry in entries}
    for name in os.listdir(EDIT_BACKUPS_DIR):
        if not name.endswith(".bak"):
            continue
        try:
            if int(name[:-4]) not in keep_seqs:
                os.unlink(os.path.join(EDIT_BACKUPS_DIR, name))
        except ValueError:
            continue


def record_original(path: str, tool: str) -> None:
    """Snapshot *path* before a mutation; never raises.

    Called by the file tools after the permission approvals and before
    the write, so a record only exists for an edit that is really about
    to happen.  A file that does not exist yet is recorded as a
    tombstone — undo then removes it again.
    """
    path = os.path.abspath(path)
    if path.startswith(HISTORY_DIR):
        # Never record the store's own files.
        return
    with _lock:
        # The seq has to be strictly monotone: two edits inside one
        # millisecond would otherwise overwrite each other's backup file.
        entries = _load_index()
        last_seq = max((e.get("seq", 0) for e in entries), default=0)
        seq = max(int(time.time() * 1000), last_seq + 1)
        entry = {
            "seq": seq,
            "path": path,
            "tool": tool,
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "existed": os.path.exists(path),
            "size": 0,
            "backup": None,
        }
        try:
            if entry["existed"]:
                os.makedirs(EDIT_BACKUPS_DIR, exist_ok=True)
                backup_name = f"{seq}.bak"
                backup_path = os.path.join(EDIT_BACKUPS_DIR, backup_name)
                with open(path, "rb") as src, open(backup_path, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                entry["backup"] = backup_name
                entry["size"] = os.path.getsize(backup_path)
        except OSError:
            # No undo point for this edit — but the edit itself must
            # proceed.
            return
        entries.append(entry)
        entries = entries[-MAX_EDITS:]
        try:
            _save_index(entries)
            _prune(entries)
        except OSError:
            pass


def _rel(path: str) -> str:
    """A display path: relative to the repo root when possible."""
    try:
        rel = os.path.relpath(path, paths.ROOT)
        if not rel.startswith(".."):
            return rel
    except ValueError:
        pass
    return path


def undo() -> str:
    """Restore the file state before the newest recorded edit.

    The record is consumed — repeated ``/undo`` steps further back.
    Returns a human-readable result for the command interfaces.
    """
    from core import permissions

    with _lock:
        entries = _load_index()
        if not entries:
            return ("Nothing to undo — no structured edits recorded in "
                    f"this session's history window (last {MAX_EDITS} edits).")
        entry = entries.pop()
        try:
            _save_index(entries)
        except OSError as exc:
            return f"[ERROR] Could not update the edit history: {exc}"

    path = entry.get("path", "")
    tool = entry.get("tool", "edit")
    ts = entry.get("ts", "")

    # The restore is a write: it goes through the same gate as any write,
    # so a protected path is never restored without approval.
    approved, reason = permissions.request_file_permission("write", path)
    if not approved:
        # Put the record back — an unapproved undo did not consume it.
        with _lock:
            restored = _load_index()
            restored.append(entry)
            _save_index(restored)
        return f"Undo denied: {reason}"

    if not entry.get("existed"):
        # Tombstone: the file was created by the edit being undone.
        try:
            if os.path.exists(path):
                os.unlink(path)
            return f"Undone: removed {_rel(path)} (created by {tool} at {ts})."
        except OSError as exc:
            return f"[ERROR] Could not remove {_rel(path)}: {exc}"

    backup_name = entry.get("backup")
    backup_path = os.path.join(EDIT_BACKUPS_DIR, backup_name) if backup_name else None
    if not backup_path or not os.path.exists(backup_path):
        return (f"[ERROR] The backup for {_rel(path)} is gone — the edit "
                "cannot be undone.")
    try:
        with open(backup_path, "rb") as src, open(path, "wb") as dst:
            shutil.copyfileobj(src, dst)
    except OSError as exc:
        return f"[ERROR] Could not restore {_rel(path)}: {exc}"
    return f"Undone: restored {_rel(path)} to its state before the {tool} at {ts}."


def list_edits(limit: int = 10) -> str:
    """The newest recorded edits, for ``/undo list``."""
    with _lock:
        entries = _load_index()
    if not entries:
        return ("No structured edits recorded — the history window is "
                f"empty (last {MAX_EDITS} edits are kept).")
    lines = []
    for entry in reversed(entries[-limit:]):
        existed = "" if entry.get("existed") else " (new file)"
        lines.append(
            f"  [{entry.get('ts', '?')}] {entry.get('tool', '?'):12s} "
            f"{_rel(entry.get('path', '?'))}{existed}"
        )
    return ("Recorded edits, newest first:\n" + "\n".join(lines) +
            f"\n('/undo' restores the newest one.)")
