"""Plan (read-only) permission profile — behavior tests.

Verifies the new permission level end to end:

* ``normalize_autonomous_level`` maps plan/read/read-only/ro and keeps
  legacy levels intact;
* ``is_plan_mode()`` is true only for plan, and plan is NOT autonomous;
* the permission snapshot announces plan mode;
* reads pass in plan mode; writes (file permission, content permission,
  shell mutations) are refused without asking;
* the toggle cycles off -> semi -> full -> plan -> off;
* the interface status string shows PLAN.

The tests monkeypatch config reads through autonomous_level() — they
patch ``permissions.CONFIG_PATH`` to a temp file so the user's real
config.json is never touched.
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

import pytest

from core import permissions
from core.permissions import (
    normalize_autonomous_level, is_plan_mode, is_autonomous,
)


@pytest.fixture
def gate_config(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"autonomous": "plan"}))
    monkeypatch.setattr(permissions, "CONFIG_PATH", str(cfg))
    # Re-read caches nothing: autonomous_level() opens CONFIG_PATH each call.
    return cfg


def _set_level(cfg, value):
    cfg.write_text(json.dumps({"autonomous": value}))


def test_normalize_levels():
    assert normalize_autonomous_level("plan") == "plan"
    assert normalize_autonomous_level("read") == "plan"
    assert normalize_autonomous_level("read-only") == "plan"
    assert normalize_autonomous_level("ro") == "plan"
    assert normalize_autonomous_level("READ_ONLY") == "plan"
    # Legacy levels unchanged.
    assert normalize_autonomous_level("semi") == "semi"
    assert normalize_autonomous_level("full-trust") == "full-trust"
    assert normalize_autonomous_level(True) == "full"
    assert normalize_autonomous_level(False) == "off"
    assert normalize_autonomous_level("typo") == "off"


def test_plan_is_plan_not_autonomous(gate_config):
    assert is_plan_mode() is True
    assert is_autonomous() is False


def test_snapshot_announces_plan(gate_config):
    snapshot = permissions.permission_snapshot()
    assert "Plan mode (read-only)" in snapshot
    assert "refused without asking" in snapshot


def test_read_commands_pass_in_plan(gate_config):
    approved, reason = permissions.validate_command("grep -rn foo core/")
    assert approved is True
    approved, reason = permissions.validate_command("ls -la")
    assert approved is True
    approved, reason = permissions.validate_command("cat README.md")
    assert approved is True


def test_mutation_refused_without_asking(gate_config, monkeypatch):
    # The refusal must not reach _ask_permission — prove it by making an
    # approval impossible (a prompter that would answer yes is never called).
    calls = {"asked": False}

    def _boom(requests):
        calls["asked"] = True
        return True, "OK"

    monkeypatch.setattr(permissions, "_ask_permission", _boom)
    approved, reason = permissions.validate_command("echo hi > file.txt")
    assert approved is False
    assert calls["asked"] is False
    assert "plan (read-only)" in reason


def test_confidential_write_refused_in_plan(gate_config, monkeypatch):
    approved, reason = permissions.request_file_permission(
        "write", "/data/data/com.termux/files/home/Termux-AI/config/api.keys")
    assert approved is False


def test_file_read_pass_in_plan(gate_config):
    approved, reason = permissions.request_file_permission(
        "read", os.path.join(REPO_ROOT, "README.md"))
    assert approved is True


def test_content_permission_refused_in_plan(gate_config):
    approved, reason = permissions.request_content_permission(
        "write", "/tmp/x.py", "print(1)")
    assert approved is False
    assert "plan" in reason


def test_toggle_cycle(gate_config):
    cfg = gate_config
    level = normalize_autonomous_level(json.loads(cfg.read_text())["autonomous"])
    assert level == "plan"
    # Import the interface helper directly.
    import core.interface as interface
    next_level = interface._autonomous_next_level(level)
    assert next_level == "off"
    assert interface._autonomous_next_level("off") == "semi"
    assert interface._autonomous_next_level("semi") == "full"
    assert interface._autonomous_next_level("full") == "plan"
    assert interface._autonomous_config_value("plan") == "plan"
    assert "PLAN" in interface._autonomous_status_str({"autonomous": "plan"})


def test_non_plan_levels_untouched(gate_config):
    cfg = gate_config
    _set_level(cfg, "semi")
    assert is_plan_mode() is False
    assert is_autonomous() is True
    _set_level(cfg, "off")
    assert is_plan_mode() is False
