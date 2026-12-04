"""Regression tests: termux-* subprocesses must die as a whole tree.

Bug (the interface-hang incident): ``termux-battery-status`` and friends are
sh wrappers that spawn the Termux:API ``termux-api`` binary.  A plain
``subprocess.run/check_output(..., timeout=...)`` kills only the sh wrapper
when the Termux:API service stalls; the ``termux-api`` child survives,
reparented to PID 1, still holding the caller's inherited stderr pipe.  Those
orphaned pipes are what wedged ``core/shell_runner``'s ``stream.close()`` in
an uninterruptible futex wait and froze the whole agent interface.

The fix: every termux-* launch runs in its own session
(``start_new_session=True``) so the whole tree shares one process group, and
a timeout kills the group.  Covered here:

* ``tools/wrapper_termux_battery_status._run_termux_command``
* ``tools/wrapper_termux_wifi_scaninfo._run_termux_command``
* ``core/tools._run_termux_session_isolated`` (the direct fallback calls in
  ``_check_battery`` / ``_check_network``)
"""
import importlib.util
import os
import signal
import subprocess
import sys
import time

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX process groups"
)

MARKER = "termuxsessionmark"
SLEEPER_CODE = f"import time; time.sleep(300)  # {MARKER}"
#: The incident shape: an sh wrapper that exits immediately while a spawned
#: child keeps the caller's stdout pipe open for a long time.
WRAP_CMD = ["sh", "-c", f'python3 -c "{SLEEPER_CODE}" & echo wrapper-exited']


def _load_wrapper(name: str):
    """Load a platform wrapper by path.

    ``import tools.wrapper_x`` is not reliable here: the ``tools`` name is
    shadowed by ``core/tools.py`` in some import paths, so the file is loaded
    directly — the same way ``core/tools.py`` loads them.
    """
    path = os.path.join(REPO_ROOT, "tools", f"wrapper_{name}.py")
    spec = importlib.util.spec_from_file_location(f"test_wrapper_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _alive_leaked():
    """PIDs of surviving marker sleepers (the termux-api stand-in)."""
    pids = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return pids
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as fh:
                cmd = fh.read().decode("utf-8", "replace").replace("\x00", " ").strip()
        except OSError:
            continue
        if MARKER in cmd:
            pids.append(int(entry))
    return pids


def _kill_leaked():
    for pid in _alive_leaked():
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


@pytest.fixture(autouse=True)
def _no_leftovers():
    _kill_leaked()
    yield
    _kill_leaked()


# ── the helpers keep subprocess semantics on the happy path ─────────────────

@pytest.mark.parametrize("loader,name", [
    (lambda: _load_wrapper("termux_battery_status"), "battery"),
    (lambda: _load_wrapper("termux_wifi_scaninfo"), "wifi"),
])
def test_wrapper_helper_returns_stdout_on_success(loader, name):
    out = loader()._run_termux_command(["sh", "-c", "echo wrapper-exited"], timeout=5)
    assert "wrapper-exited" in out


@pytest.mark.parametrize("loader,name", [
    (lambda: _load_wrapper("termux_battery_status"), "battery"),
    (lambda: _load_wrapper("termux_wifi_scaninfo"), "wifi"),
])
def test_wrapper_helper_raises_called_process_error_on_nonzero_exit(loader, name):
    with pytest.raises(subprocess.CalledProcessError) as exc:
        loader()._run_termux_command(["sh", "-c", "exit 3"], timeout=5)
    assert exc.value.returncode == 3


def test_tools_helper_returns_completed_process_on_success():
    from core import tools as ct

    result = ct._run_termux_session_isolated(["sh", "-c", "echo helper-ok"], timeout=5)
    assert isinstance(result, subprocess.CompletedProcess)
    assert result.returncode == 0
    assert "helper-ok" in result.stdout


def test_tools_helper_does_not_raise_on_nonzero_exit():
    """``subprocess.run`` without ``check`` reports; the callers parse stdout."""
    from core import tools as ct

    result = ct._run_termux_session_isolated(
        ["sh", "-c", "echo boom >&2; exit 3"], timeout=5
    )
    assert result.returncode == 3
    assert "boom" in result.stderr


# ── the group kill: a stalled termux-api tree must not survive ──────────────

@pytest.mark.parametrize("loader,name", [
    (lambda: _load_wrapper("termux_battery_status"), "battery"),
    (lambda: _load_wrapper("termux_wifi_scaninfo"), "wifi"),
])
def test_wrapper_helper_kills_the_whole_group_on_timeout(loader, name):
    with pytest.raises(subprocess.TimeoutExpired):
        loader()._run_termux_command(WRAP_CMD, timeout=1)
    time.sleep(0.5)
    assert _alive_leaked() == [], (
        f"the {name} wrapper's spawned child survived the timeout — "
        "it is orphaned and still holds the caller's pipe"
    )


def test_tools_helper_kills_the_whole_group_on_timeout():
    from core import tools as ct

    with pytest.raises(subprocess.TimeoutExpired):
        ct._run_termux_session_isolated(WRAP_CMD, timeout=1)
    time.sleep(0.5)
    assert _alive_leaked() == [], (
        "the direct call's spawned child survived the timeout — "
        "it is orphaned and still holds the caller's pipe"
    )
