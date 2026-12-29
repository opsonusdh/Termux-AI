"""Cron (/cron) — tests for core/cron.py over termux-job-scheduler.

The scheduler subprocess is faked (``_run_scheduler`` monkeypatched to a
recorder), so nothing here touches the device's real job list.  What is
verified: validation (id range, 15-minute Android floor, prompt, network),
file generation (prompt file, script with the prompt read from its file,
executable bit), the registry, replace-on-same-id, cleanup when the
scheduler refuses, remove/clear/list behavior, and that a prompt is never
interpolated into the script (it travels via its own file).
"""
import json
import os
import stat
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
CORE = os.path.join(REPO_ROOT, "core")
if CORE not in sys.path:
    sys.path.insert(0, CORE)

import paths
import pytest

from core import cron


@pytest.fixture()
def isolated(tmp_path, monkeypatch):
    """Temp dirs for every artifact + a fake scheduler subprocess."""
    data = tmp_path / "data"
    logs = tmp_path / "logs"
    data.mkdir()
    logs.mkdir()
    monkeypatch.setattr(cron, "CRON_DIR", str(data / "cron"))
    monkeypatch.setattr(cron, "JOBS_FILE", str(data / "cron" / "jobs.json"))
    monkeypatch.setattr(cron, "SCRIPTS_DIR", str(data / "cron" / "scripts"))
    monkeypatch.setattr(cron, "PROMPTS_DIR", str(data / "cron" / "prompts"))
    monkeypatch.setattr(cron, "LOG_DIR", str(logs / "cron"))
    calls = []

    def fake_scheduler(args):
        calls.append(list(args))
        return 0, "scheduled"

    monkeypatch.setattr(cron, "_run_scheduler", fake_scheduler)
    return {"calls": calls, "tmp": tmp_path}


def _read(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


# ── validation ────────────────────────────────────────────────────────────────

def test_add_refuses_period_below_android_floor(isolated):
    with pytest.raises(cron.CronError) as err:
        cron.add_job(1, 5, "hello")
    assert "15-minute" in str(err.value)
    assert isolated["calls"] == []


def test_add_refuses_bad_ids_and_empty_prompt(isolated):
    for bad in (0, 100, "abc", None):
        with pytest.raises(cron.CronError):
            cron.add_job(bad, 30, "hello")
    with pytest.raises(cron.CronError):
        cron.add_job(1, 30, "   ")
    assert isolated["calls"] == []


def test_add_refuses_bad_network(isolated):
    with pytest.raises(cron.CronError):
        cron.add_job(1, 30, "hello", network="wifi")
    assert isolated["calls"] == []


def test_add_refuses_when_scheduler_missing(isolated, monkeypatch):
    monkeypatch.setattr(cron, "scheduler_available", lambda: False)
    with pytest.raises(cron.CronError) as err:
        cron.add_job(1, 30, "hello")
    assert "pkg install termux-api" in str(err.value)


# ── scheduling ────────────────────────────────────────────────────────────────

def test_add_writes_prompt_script_and_registry(isolated):
    message = cron.add_job(7, 30, "check the inbox")
    assert "job 7 scheduled" in message
    prompt_file = os.path.join(cron.PROMPTS_DIR, "job_7.txt")
    script_file = os.path.join(cron.SCRIPTS_DIR, "job_7.sh")
    assert _read(prompt_file) == "check the inbox"
    script = _read(script_file)
    assert "core -p" in script
    assert "cat" in script and "job_7.txt" in script
    assert "check the inbox" not in script  # prompt never shell-interpolated
    mode = stat.S_IMODE(os.stat(script_file).st_mode)
    assert mode & 0o100  # executable
    jobs = json.loads(_read(cron.JOBS_FILE))
    assert jobs["7"]["period_minutes"] == 30
    assert jobs["7"]["prompt_preview"] == "check the inbox"


def test_add_passes_period_ms_and_flags_to_scheduler(isolated):
    cron.add_job(3, 20, "hello", network="unmetered", charging=False)
    args = isolated["calls"][0]
    assert "--period-ms" in args
    assert args[args.index("--period-ms") + 1] == str(20 * 60 * 1000)
    assert args[args.index("--network") + 1] == "unmetered"
    assert args[args.index("--charging") + 1] == "false"
    assert args[args.index("--persisted") + 1] == "true"


def test_same_id_replaces(isolated):
    cron.add_job(4, 30, "first prompt")
    message = cron.add_job(4, 45, "second prompt")
    assert "replaced" in message
    jobs = json.loads(_read(cron.JOBS_FILE))
    assert list(jobs) == ["4"]
    assert jobs["4"]["period_minutes"] == 45
    assert len(isolated["calls"]) == 2


def test_scheduler_refusal_cleans_up_files(isolated, monkeypatch):
    def refuse(args):
        return 1, "nope"

    monkeypatch.setattr(cron, "_run_scheduler", refuse)
    with pytest.raises(cron.CronError) as err:
        cron.add_job(5, 30, "hello")
    assert "refused the job" in str(err.value)
    assert not os.path.exists(os.path.join(cron.SCRIPTS_DIR, "job_5.sh"))
    assert not os.path.exists(os.path.join(cron.PROMPTS_DIR, "job_5.txt"))
    # The registry was never written for the refused job.
    assert cron._load_jobs() == {}


def test_prompt_with_shell_hostile_text_stays_in_the_file(isolated):
    nasty = 'he said "run $(rm -rf /)" && `boom`;\nmultiline'
    cron.add_job(6, 30, nasty)
    assert _read(os.path.join(cron.PROMPTS_DIR, "job_6.txt")) == nasty
    script = _read(os.path.join(cron.SCRIPTS_DIR, "job_6.sh"))
    assert "rm -rf" not in script and "`boom`" not in script


# ── remove / clear / list ─────────────────────────────────────────────────────

def test_remove_cancels_and_forgets(isolated):
    cron.add_job(2, 30, "hello")
    message = cron.remove_job(2)
    assert "cancelled" in message
    assert not os.path.exists(os.path.join(cron.SCRIPTS_DIR, "job_2.sh"))
    assert not os.path.exists(os.path.join(cron.PROMPTS_DIR, "job_2.txt"))
    assert json.loads(_read(cron.JOBS_FILE)) == {}


def test_remove_unknown_job_still_cancels(isolated):
    message = cron.remove_job(42)
    assert "no local record" in message
    args = isolated["calls"][0]
    assert args[args.index("--job-id") + 1] == "42"


def test_clear_all_wipes_everything(isolated):
    cron.add_job(1, 30, "one")
    cron.add_job(2, 30, "two")
    message = cron.clear_all()
    assert "cancelled" in message
    assert json.loads(_read(cron.JOBS_FILE)) == {}
    assert os.listdir(cron.SCRIPTS_DIR) == []
    assert os.listdir(cron.PROMPTS_DIR) == []
    assert "--cancel-all" in isolated["calls"][-1]


def test_list_empty_and_populated(isolated):
    empty = cron.list_jobs()
    assert "no scheduled jobs" in empty
    cron.add_job(9, 30, "water the plants")
    listing = cron.list_jobs()
    assert "job 9" in listing and "30 min" in listing
    assert "water the plants" in listing


def test_list_tolerates_scheduler_failure(isolated, monkeypatch):
    def broken(args):
        # Scheduling works; only the --pending listing fails.
        return (1, "") if "--pending" in args else (0, "ok")

    monkeypatch.setattr(cron, "_run_scheduler", broken)
    cron.add_job(9, 30, "hello")
    assert "job 9" in cron.list_jobs()


# ── terminal handler contract ─────────────────────────────────────────────────

def test_interface_handler_consumes_cron(monkeypatch, capsys):
    import importlib
    interface = importlib.import_module("interface")
    monkeypatch.setattr(cron, "list_jobs", lambda: "REGISTRY BODY")
    assert interface._handle_cron_command("/cron list") is True
    out = capsys.readouterr().out
    assert "REGISTRY BODY" in out
    assert interface._handle_cron_command("/notcron list") is False
