"""The /spill command controls age-based spill retention in both interfaces."""
import json
import os
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
if REPO_ROOT + "/core" not in sys.path:
    sys.path.insert(0, REPO_ROOT + "/core")

from core import app_config


@pytest.fixture
def spill_config(monkeypatch):
    config = {"spill_retention_days": 7}
    monkeypatch.setattr(app_config, "load_config", lambda: dict(config))
    monkeypatch.setattr(
        app_config, "save_config",
        lambda **updates: config.update(updates) or dict(config),
    )
    return config


def test_spill_retention_defaults_and_cleans_values():
    assert app_config.spill_retention_days(dict(app_config.DEFAULT_CONFIG)) == 7
    assert app_config.spill_retention_days({"spill_retention_days": "30"}) == 30
    assert app_config.spill_retention_days({"spill_retention_days": -2}) == 0
    assert app_config.spill_retention_days({"spill_retention_days": "bad"}) == 7


def test_spill_command_sets_days_status_and_disable(spill_config):
    stored, message = app_config.configure_spill_retention("14")
    assert stored["spill_retention_days"] == 14
    assert message == "Spill retention is now 14 days."

    _stored, message = app_config.configure_spill_retention("status")
    assert message == "Spill retention 14 days."

    stored, message = app_config.configure_spill_retention("0")
    assert stored["spill_retention_days"] == 0
    assert "age-based cleanup disabled" in message
    assert "size cap still applies" in message

    with pytest.raises(ValueError):
        app_config.configure_spill_retention("soon")
    with pytest.raises(ValueError):
        app_config.configure_spill_retention("-1")


def test_spill_pruner_reads_the_changed_config(monkeypatch, tmp_path):
    from core import spill

    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps({"spill_retention_days": 21}), encoding="utf-8")
    monkeypatch.setattr(app_config.paths, "CONFIG_FILE", str(config_file))
    monkeypatch.setattr(spill, "_retention_cache", None)
    assert spill._retention_settings()[0] == 21


def test_spill_is_in_shared_help_and_browser_commands(spill_config):
    from core.slash_commands import command_help
    from web import commands as web_commands

    assert "/spill [days|status]" in command_help()
    result = web_commands.execute_command(None, None, "/spill 30")
    assert result["config"]["spill_retention_days"] == 30
    assert "30 days" in result["message"]
    result = web_commands.execute_command(None, None, "/spill status")
    assert "30 days" in result["message"]


def test_terminal_spill_handler_uses_the_shared_command(monkeypatch, capsys):
    from core import interface

    seen = []
    monkeypatch.setattr(
        app_config, "configure_spill_retention",
        lambda argument: seen.append(argument) or ({}, "Spill retention is now 9 days."),
    )
    assert interface._handle_spill_retention_command("/spill 9") is True
    assert seen == ["9"]
    assert "9 days" in capsys.readouterr().out
    assert interface._handle_spill_retention_command("/spillage 9") is False
