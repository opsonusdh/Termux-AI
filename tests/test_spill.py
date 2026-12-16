"""Oversized tool results go to disk — and a spill file can be read back.

The two rules that make spilling safe are tested here explicitly:

* a read of a spill file is never spilled again (otherwise the model would
  follow a pointer to another pointer and never see what it asked for);
* a failed write leaves the original result inline (the spill is an
  optimisation; it must never turn a working tool call into a lost one).
"""
import json
import os
import stat
import sys
import time

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
if os.path.join(REPO_ROOT, "core") not in sys.path:
    sys.path.insert(0, os.path.join(REPO_ROOT, "core"))

import paths  # noqa: E402
from core import spill  # noqa: E402


@pytest.fixture
def spill_home(tmp_path, monkeypatch):
    """Point the spill directory and the config at a temporary place."""
    monkeypatch.setattr(paths, "SPILL_DIR", str(tmp_path / "spill"))
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps({"spill_trigger_tokens": 100}), encoding="utf-8"
    )
    monkeypatch.setattr(paths, "CONFIG_FILE", str(config))
    monkeypatch.setattr(spill, "_trigger_cache", None)
    monkeypatch.setattr(spill, "_retention_cache", None)
    monkeypatch.setattr(
        spill, "_session_label", f"20261213-000000-p{os.getpid()}")
    monkeypatch.setattr(
        spill, "_pid_is_alive", lambda pid: pid == os.getpid())
    return tmp_path


def _big(marker: str = "x", size: int = 5000) -> str:
    return (marker * size)


# ── the trigger ───────────────────────────────────────────────────────────────

def test_a_small_result_is_returned_unchanged(spill_home):
    text = "a short command output"
    assert spill.spill_result("shell", text, {"bash": "ls"}) == text
    assert not os.path.exists(paths.SPILL_DIR)


def test_a_big_result_is_spilled(spill_home):
    text = _big()
    out = spill.spill_result("browse_web", text, {"url": "https://example.com"})

    assert out != text
    assert "[SPILLED]" in out
    assert len(out) < len(text)
    # The beginning and the end survive: they are the part a reader needs.
    assert out.startswith("x")
    assert out.rstrip().endswith("x")


def test_the_full_text_is_on_disk(spill_home):
    text = _big("y", 5000)
    out = spill.spill_result("browse_web", text, {"url": "https://example.com"})

    path = _path_from_notice(out)
    assert os.path.isfile(path)
    with open(path, "r", encoding="utf-8") as handle:
        assert handle.read() == text


def test_the_notice_names_the_file_and_how_to_read_it(spill_home):
    out = spill.spill_result("browse_web", _big(), {"url": "https://x"})
    assert "read_file(path=" in out
    assert "shell(bash=" in out
    assert "grep -n" in out
    assert "search_in_files" not in out
    assert "Full output:" in out
    assert ".txt" in out


def test_the_spill_file_is_private(spill_home):
    out = spill.spill_result("shell", _big(), {"bash": "cat big"})
    path = _path_from_notice(out)

    file_mode = stat.S_IMODE(os.stat(path).st_mode)
    dir_mode = stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode)
    assert file_mode == 0o600
    assert dir_mode == 0o700


# ── the exemption: a read of a spill file is never spilled ────────────────────

def test_reading_a_spill_file_is_exempt(spill_home):
    out = spill.spill_result("browse_web", _big(), {"url": "https://x"})
    path = _path_from_notice(out)
    relative = os.path.relpath(path, REPO_ROOT)

    assert spill.reads_spill_dir("read_file", {"path": relative})
    assert not spill.should_spill("read_file", {"path": relative}, _big("z", 9000))

    # And the call really does come through untouched.
    content = _big("z", 9000)
    assert spill.spill_result("read_file", content, {"path": relative}) == content


def test_a_read_outside_the_spill_directory_is_not_exempt(spill_home):
    assert not spill.reads_spill_dir("read_file", {"path": "core/tools.py"})
    assert not spill.reads_spill_dir("read_file", {"path": ""})


def test_an_absolute_spill_path_is_exempt(spill_home):
    out = spill.spill_result("browse_web", _big(), {"url": "https://x"})
    path = _path_from_notice(out)
    assert spill.reads_spill_dir("read_file", {"path": path})


# ── the failure path: the result is never lost ───────────────────────────────

def test_a_failed_write_leaves_the_result_inline(spill_home, monkeypatch):
    def _boom(*_args, **_kwargs):
        raise OSError("no space left on device")

    monkeypatch.setattr(spill, "_write_spill_file", _boom)
    text = _big()
    assert spill.spill_result("browse_web", text, {"url": "https://x"}) == text


def test_spilling_can_be_switched_off(spill_home, monkeypatch):
    config = spill_home / "config.json"
    config.write_text(
        json.dumps({"spill_trigger_tokens": 100, "spill_enabled": False}),
        encoding="utf-8",
    )
    monkeypatch.setattr(spill, "_trigger_cache", None)

    text = _big()
    assert spill.spill_result("browse_web", text, {"url": "https://x"}) == text


def test_the_threshold_follows_the_config(spill_home, monkeypatch):
    config = spill_home / "config.json"
    config.write_text(
        json.dumps({"spill_trigger_tokens": 100000}), encoding="utf-8"
    )
    monkeypatch.setattr(spill, "_trigger_cache", None)

    text = _big()
    assert spill.spill_result("browse_web", text, {"url": "https://x"}) == text


# ── the cleanup: stale directories leave, the live one stays ──────────────────

def _make_session_dir(home, name, size_bytes=1000, age_days=0):
    """One spill session directory with ``size_bytes`` of payload inside."""
    directory = home / "spill" / name
    directory.mkdir(parents=True, exist_ok=True)
    payload = directory / "result.txt"
    payload.write_text("x" * size_bytes, encoding="utf-8")
    if age_days:
        stamp = time.time() - (age_days * 86400) - 10
        os.utime(payload, (stamp, stamp))
        os.utime(directory, (stamp, stamp))
    return directory


def test_prune_removes_only_stale_directories(spill_home):
    stale = _make_session_dir(spill_home, "20260101-000000-p900001", age_days=8)
    fresh = _make_session_dir(spill_home, "20260102-000000-p900002")
    current = _make_session_dir(spill_home, spill._session_label, age_days=30)

    spill.prune_old_sessions()

    assert not stale.exists()
    assert fresh.exists()
    # The live directory survives, but its stale files still age out.
    assert current.exists()
    assert not (current / "result.txt").exists()


def test_prune_enforces_the_total_size_cap(spill_home):
    config = spill_home / "config.json"
    config.write_text(json.dumps({
        "spill_trigger_tokens": 100,
        "spill_retention_days": 0,   # age rule off: size decides alone
        "spill_max_mb": 1,
    }), encoding="utf-8")
    monkey_none = None
    spill._retention_cache = monkey_none

    oldest = _make_session_dir(spill_home, "20260101-000000-p900003", size_bytes=700_000)
    middle = _make_session_dir(spill_home, "20260102-000000-p900004", size_bytes=700_000)
    newest = _make_session_dir(spill_home, "20260103-000000-p900005", size_bytes=700_000)
    # s1 is the oldest by modification time.
    order = [(oldest, 3000), (middle, 2000), (newest, 1000)]
    for directory, stamp in order:
        os.utime(directory, (time.time() - stamp, time.time() - stamp))

    spill.prune_old_sessions()

    # 2.1 MB over a 1 MB cap: the two oldest directories leave.
    assert not oldest.exists()
    assert not middle.exists()
    assert newest.exists()


def test_prune_disabled_when_both_rules_are_zero(spill_home):
    stale = _make_session_dir(spill_home, "20250101-000000-p900006", age_days=400)
    spill.prune_old_sessions(max_age_days=0, max_total_mb=0)
    assert stale.exists()


def test_a_session_start_sweeps_old_spill_directories(spill_home, monkeypatch):
    stale = _make_session_dir(spill_home, "20251201-000000-p900007", age_days=30)
    monkeypatch.setattr(spill, "_session_label", None)

    label = spill.session_label()

    assert label
    assert not stale.exists()
    # The fresh label is set for the process that follows.
    assert spill.session_dir().endswith(label)


# ── helpers ───────────────────────────────────────────────────────────────────

def _path_from_notice(out: str) -> str:
    """The absolute path of the spill file a notice names."""
    for line in out.splitlines():
        if line.startswith("Full output: "):
            relative = line[len("Full output: "):].strip()
            return os.path.join(REPO_ROOT, relative)
    raise AssertionError("no spill notice in:\n" + out[:500])


def test_prune_never_touches_unrelated_directories(spill_home):
    unrelated = _make_session_dir(spill_home, "user-backup", age_days=400)
    spill.prune_old_sessions()
    assert unrelated.exists()
    assert (unrelated / "result.txt").exists()


def test_size_prune_preserves_another_live_session(spill_home, monkeypatch):
    live_pid = 900010
    monkeypatch.setattr(
        spill, "_pid_is_alive",
        lambda pid: pid in {os.getpid(), live_pid},
    )
    live = _make_session_dir(
        spill_home, f"20260101-000000-p{live_pid}", size_bytes=2_000_000)
    inactive = _make_session_dir(
        spill_home, "20260102-000000-p900011", size_bytes=700_000)
    spill.prune_old_sessions(max_age_days=0, max_total_mb=1)
    assert live.exists() and (live / "result.txt").exists()
    assert not inactive.exists()


def test_spill_size_accounting_is_recursive(spill_home):
    session = _make_session_dir(spill_home, "20260101-000000-p900012")
    nested = session / "nested"
    nested.mkdir()
    (nested / "large.txt").write_text("x" * 2000, encoding="utf-8")
    assert spill._dir_size(str(session)) == 3000
