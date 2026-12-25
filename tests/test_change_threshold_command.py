"""Tests for /changethreshold and the agent-routing of run_agent_step calls.

The threshold split itself (ask_ai=chat threshold, ask_agent=agent threshold)
is covered by tests/test_llm_client_exhaustion.py; these tests cover the
command surface, the shared command catalogue, and the worker/critic routing
introduced with it.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from core import app_config, llm_client, slash_commands
from web.commands import execute_command
import paths  # noqa: E402


@pytest.fixture()
def isolated_config(tmp_path, monkeypatch):
    """Point the config file at a temporary path so tests never touch the real one."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    config_file = config_dir / "config.json"
    monkeypatch.setattr(paths, "CONFIG_FILE", str(config_file))
    monkeypatch.setattr(paths, "CONFIG_DIR", str(config_dir))
    return config_file


def _run(command: str) -> dict:
    return execute_command(None, None, command)


def _stored(config_file) -> dict:
    return json.loads(config_file.read_text(encoding="utf-8"))


# --- setting values ---------------------------------------------------------

def test_set_chat_threshold(isolated_config):
    result = _run("/changethreshold chat 3")
    assert result["message"] == "chat failure threshold is now 3."
    assert _stored(isolated_config)["chat_failure_threshold"] == 3


def test_set_agent_threshold(isolated_config):
    result = _run("/changethreshold agent 6")
    assert result["message"] == "agent failure threshold is now 6."
    assert _stored(isolated_config)["agent_failure_threshold"] == 6


def test_command_result_survives_reload(isolated_config):
    _run("/changethreshold chat 5")
    assert app_config.load_config()["chat_failure_threshold"] == 5


# --- status -----------------------------------------------------------------

def test_status_shows_both_thresholds(isolated_config):
    result = _run("/changethreshold status")
    assert "chat failure threshold: 2" in result["message"]
    assert "agent failure threshold: 10" in result["message"]


def test_bare_command_shows_status(isolated_config):
    assert _run("/changethreshold")["message"] == _run("/changethreshold status")["message"]


def test_status_of_one_mode(isolated_config):
    _run("/changethreshold agent 4")
    result = _run("/changethreshold agent status")
    assert result["message"] == "agent failure threshold: 4."


# --- validation -------------------------------------------------------------

def test_invalid_mode_rejected(isolated_config):
    with pytest.raises(ValueError, match="Mode must be 'agent' or 'chat'"):
        _run("/changethreshold foo 3")


def test_non_numeric_value_rejected(isolated_config):
    with pytest.raises(ValueError, match="whole number"):
        _run("/changethreshold chat abc")


def test_zero_and_negative_rejected(isolated_config):
    with pytest.raises(ValueError, match="at least 1"):
        _run("/changethreshold chat 0")
    with pytest.raises(ValueError, match="at least 1"):
        _run("/changethreshold chat -2")


def test_trailing_garbage_rejected(isolated_config):
    with pytest.raises(ValueError, match="Usage"):
        _run("/changethreshold chat 5 extra")


def test_status_with_trailing_garbage_rejected(isolated_config):
    with pytest.raises(ValueError, match="Usage"):
        _run("/changethreshold status now")


def test_invalid_writes_nothing(isolated_config):
    with pytest.raises(ValueError):
        _run("/changethreshold chat abc")
    assert not isolated_config.exists()


# --- discovery --------------------------------------------------------------

def test_command_in_shared_catalogue():
    assert any(item["name"] == "changethreshold" for item in slash_commands.public_commands())
    assert "/changethreshold" in slash_commands.command_help()
    assert "/changethreshold" in slash_commands.completion_commands()


# --- worker/critic routing --------------------------------------------------

def test_run_agent_step_worker_critic_use_ask_agent(monkeypatch, isolated_config):
    """run_agent_step's internal worker/critic calls must go through ask_agent
    (agent threshold and AGENT_MODEL_SLOTS), not ask_ai (chat threshold)."""
    calls: list[str] = []

    def fake_ask_agent(prompt, **_kwargs):
        calls.append(prompt)
        return "VERIFIED" if "CRITIC" in prompt else "work done"

    monkeypatch.setattr(llm_client, "ask_agent", fake_ask_agent)
    state = {
        "status": "active",
        "goal": "goal",
        "subtasks": [{"id": 1, "description": "do it", "status": "pending"}],
        "active_task_id": 1,
    }
    stub = SimpleNamespace(
        load_state=lambda: state,
        update_subtask=lambda *_a, **_k: None,
    )
    monkeypatch.setattr(llm_client, "state_manager", stub)

    result = llm_client.run_agent_step(voice=False)

    assert "completed" in result
    assert len(calls) == 2
    assert calls[0].startswith("AGENT WORKER MODE")
    assert calls[1].startswith("AGENT CRITIC MODE")
