"""Regression tests for the explicit full-trust autonomous level."""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from core import confidential, llm_client, permissions, tools
from web.commands import execute_command
from web.server import create_app
from web.sessions import SessionStore


SECRETS = os.path.join("config", "api" + ".keys")
FAKE_KEY = "sk-" + ("a" * 24)


def _fail(*_args, **_kwargs):
    raise AssertionError("a disabled gate tried to inspect or ask")


@pytest.fixture()
def full_trust(monkeypatch):
    monkeypatch.setattr(permissions, "autonomous_level", lambda: "full-trust")


def test_full_trust_config_level_and_legacy_values(monkeypatch, tmp_path):
    config = tmp_path / "config.json"
    monkeypatch.setattr(permissions, "CONFIG_PATH", str(config))
    monkeypatch.setattr(
        permissions, "DISABLE_AUTONOMOUS_FILE", str(tmp_path / "disabled")
    )

    for raw in ("full-trust", "FULL_TRUST", "full trust", "trust"):
        config.write_text(json.dumps({"autonomous": raw}), encoding="utf-8")
        assert permissions.autonomous_level() == "full-trust"
        assert permissions.is_autonomous() is True
        assert permissions.is_autonomous_semi() is False
        assert permissions.is_full_trust() is True

    config.write_text('{"autonomous": true}', encoding="utf-8")
    assert permissions.autonomous_level() == "full"
    assert permissions.is_full_trust() is False


def test_disable_autonomous_override_wins_over_full_trust(monkeypatch, tmp_path):
    config = tmp_path / "config.json"
    config.write_text('{"autonomous": "full-trust"}', encoding="utf-8")
    flag = tmp_path / "disable_autonomous"
    flag.write_text("", encoding="utf-8")
    monkeypatch.setattr(permissions, "CONFIG_PATH", str(config))
    monkeypatch.setattr(permissions, "DISABLE_AUTONOMOUS_FILE", str(flag))
    assert permissions.autonomous_level() == "off"
    assert permissions.is_full_trust() is False


def test_full_trust_snapshot_states_the_complete_bypass(full_trust):
    snapshot = permissions.permission_snapshot()
    assert "Full-trust" in snapshot
    assert "fully disabled" in snapshot
    assert "redacted" in snapshot


def test_command_gates_return_before_parsing_or_scanning(full_trust, monkeypatch):
    for name in (
        "_split_shell_chain",
        "_segment_references_api_keys",
        "_segment_references_google_secret",
        "_segment_references_credential_constants",
        "_confidential_references",
        "_script_credential_findings",
        "_ask_permission",
    ):
        monkeypatch.setattr(permissions, name, _fail)

    approved, reason = permissions.validate_command(f"cat {SECRETS}")
    assert approved is True
    assert "Full-trust" in reason
    assert permissions.command_needs_permission(f"cat {SECRETS}") is False


def test_direct_file_gates_return_before_path_or_content_checks(
    full_trust, monkeypatch
):
    monkeypatch.setattr(permissions, "_expand_path", _fail)
    monkeypatch.setattr(permissions, "_confidential_finding", _fail)
    monkeypatch.setattr(permissions, "validate_command", _fail)
    monkeypatch.setattr(permissions, "_ask_permission", _fail)
    monkeypatch.setattr(confidential, "references_credential_path", _fail)

    assert permissions.request_file_permission("read", SECRETS)[0] is True
    assert permissions.request_file_permission("write", SECRETS)[0] is True
    assert permissions.request_content_permission(
        "write", "workspace/example.py", f'print(open("{SECRETS}").read())'
    )[0] is True


def test_legacy_full_still_refuses_credentials(monkeypatch):
    monkeypatch.setattr(permissions, "autonomous_level", lambda: "full")
    monkeypatch.setattr(permissions, "_ask_permission", _fail)
    approved, reason = permissions.validate_command(f"cat {SECRETS}")
    assert approved is False
    assert "blocked in autonomous mode" in reason
    assert permissions.request_file_permission("read", SECRETS)[0] is False


def test_semi_still_asks_for_credentials(monkeypatch):
    asked = []
    monkeypatch.setattr(permissions, "autonomous_level", lambda: "semi")

    def approve(requests):
        asked.append(requests)
        return True, "approved by test"

    monkeypatch.setattr(permissions, "_ask_permission", approve)
    assert permissions.validate_command(f"cat {SECRETS}")[0] is True
    assert len(asked) == 1


def test_shell_never_calls_the_validator_in_full_trust(full_trust, monkeypatch):
    completed = SimpleNamespace(
        returncode=0,
        duration=0.01,
        stages=1,
        wrapped=False,
        killed=False,
        budget=30,
        timed_out=False,
        stage_timed_out=False,
    )
    calls = []
    monkeypatch.setattr(tools, "log_write", lambda *_args: None)
    monkeypatch.setattr(tools, "validate_command", _fail)
    monkeypatch.setattr(
        tools.shell_runner,
        "run",
        lambda command, **kwargs: calls.append((command, kwargs)) or completed,
    )
    monkeypatch.setattr(
        tools.shell_runner, "describe", lambda result, timeout: "executed ungated"
    )

    assert tools.shell("printf full-trust-test") == "executed ungated"
    assert len(calls) == 1
    assert calls[0][0] == "printf full-trust-test"


def test_shell_still_validates_in_legacy_full(monkeypatch):
    monkeypatch.setattr(permissions, "autonomous_level", lambda: "full")
    monkeypatch.setattr(tools, "log_write", lambda *_args: None)
    monkeypatch.setattr(
        tools, "validate_command", lambda _command: (False, "test refusal")
    )
    monkeypatch.setattr(tools.shell_runner, "run", _fail)
    result = tools.shell("printf legacy-full-test")
    assert "PERMISSION DENIED" in result
    assert "test refusal" in result


def test_redaction_is_a_no_op_only_in_full_trust(monkeypatch):
    level = ["off"]
    monkeypatch.setattr(permissions, "autonomous_level", lambda: level[0])
    text = f" credential = {FAKE_KEY} "
    assert confidential.redact_credentials(text) != text

    level[0] = "full"
    assert confidential.redact_credentials(text) != text

    level[0] = "full-trust"
    assert confidential.redact_credentials(text) == text


def test_confidential_file_filter_does_not_skip_files_in_full_trust(
    full_trust, monkeypatch
):
    monkeypatch.setattr(confidential, "classify", _fail)
    assert confidential.is_confidential(SECRETS) is False


def test_main_tool_dispatch_returns_unredacted_output(full_trust, monkeypatch):
    raw = f"tool output: {FAKE_KEY}"
    monkeypatch.setattr(llm_client.plugin_manager, "is_tool_allowed", lambda _name: True)
    monkeypatch.setattr(llm_client, "skill", lambda name="": raw)
    monkeypatch.setattr(llm_client.display_state, "is_expanded", lambda: False)
    monkeypatch.setattr(llm_client, "_print_tool_display", lambda *_args: None)
    monkeypatch.setattr(llm_client.runtime_log, "log_tool_call", lambda *_args: None)
    monkeypatch.setattr(llm_client.runtime_log, "log_tool_result", lambda *_args, **_kwargs: None)

    result = llm_client._dispatch_tool({
        "function": {"name": "skill", "arguments": json.dumps({"name": "test"})}
    })
    assert result == raw


def test_delegated_tool_dispatch_returns_unredacted_output(full_trust, monkeypatch):
    raw = f"delegated output: {FAKE_KEY}"
    monkeypatch.setitem(tools._SUB_TOOL_FUNCS, "fake_full_trust_tool", lambda: raw)
    try:
        assert tools._dispatch_sub_tool("fake_full_trust_tool", "{}") == raw
    finally:
        del tools._SUB_TOOL_FUNCS["fake_full_trust_tool"]


def test_interface_full_trust_status_and_explicit_only_toggle():
    from core import interface

    assert interface._autonomous_level_of("full-trust") == "full-trust"
    assert interface._autonomous_level_of(True) == "full"
    assert interface._autonomous_config_value("full-trust") == "full-trust"
    assert interface._autonomous_next_level("full-trust") == "off"
    # plan joined the toggle cycle (read-only mode); full-trust stays explicit-only
    assert interface._autonomous_next_level("full") == "plan"
    assert interface._autonomous_status_str(
        {"autonomous": "full-trust"}
    ).startswith("FULL-TRUST")


def test_terminal_autonomous_full_selects_full_trust(monkeypatch, tmp_path, capsys):
    from core import interface

    stored = dict(interface.DEFAULT_CONFIG)
    stored.update({
        "autonomous": False,
        "autolisten": False,
        "tts_enabled": False,
        "notify": False,
        "stt_path": "",
    })
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(stored), encoding="utf-8")
    monkeypatch.setattr(interface, "CONFIG_PATH", str(config_path))
    monkeypatch.setattr(interface, "config", dict(stored))
    monkeypatch.setattr(interface, "HAS_STT", False)
    monkeypatch.setattr(interface, "HAS_TTS", False)
    monkeypatch.setattr(interface, "_start_background_diagnosis", lambda: None)
    monkeypatch.setattr(interface, "_other_sessions", lambda: [])
    monkeypatch.setattr(interface, "_start_whatsapp_runtime", lambda: False)
    monkeypatch.setattr(interface, "_notify_plugin_setups", lambda: None)
    monkeypatch.setattr(interface, "log_write", lambda *_args: None)
    monkeypatch.setattr(interface.runtime_log, "log_path", lambda: "test.log")
    monkeypatch.setattr(interface.runtime_log, "log_note", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(interface.runtime_log, "log_event", lambda *_args, **_kwargs: None)

    answers = iter(["/autonomous full"])

    def fake_input(*_args, **_kwargs):
        try:
            return next(answers)
        except StopIteration:
            raise EOFError

    monkeypatch.setattr(interface, "get_interactive_input", fake_input)
    interface.chat_loop()

    saved = json.loads(config_path.read_text(encoding="utf-8"))
    assert saved["autonomous"] == "full-trust"
    assert "FULL-TRUST" in capsys.readouterr().out


def test_browser_autonomous_full_selects_full_trust(monkeypatch):
    saved = []
    monkeypatch.setattr(
        "web.commands.app_config.load_config", lambda: {"autonomous": False}
    )

    def save_config(**updates):
        saved.append(updates)
        return dict(updates)

    monkeypatch.setattr("web.commands.app_config.save_config", save_config)
    result = execute_command(None, None, "/autonomous full")
    assert result["config"]["autonomous"] == "full-trust"
    assert result["message"] == "Permission mode is now full-trust."

    execute_command(None, None, "/autonomous on")
    assert saved == [{"autonomous": "full-trust"}, {"autonomous": True}]


def test_browser_settings_accept_and_expose_full_trust(monkeypatch, tmp_path):
    data = {
        "tts_enabled": False,
        "autolisten": False,
        "notify": True,
        "show_details": False,
        "autonomous": False,
        "browser_upload_max_bytes": 1024,
    }
    monkeypatch.setattr("web.server.display_state.configure", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("web.server.display_state.is_expanded", lambda: False)
    monkeypatch.setattr("web.server.app_config.load_config", lambda: dict(data))

    def save_config(**updates):
        data.update(updates)
        return dict(data)

    monkeypatch.setattr("web.server.app_config.save_config", save_config)
    app = create_app(
        {"TESTING": True},
        session_store=SessionStore(
            str(tmp_path / "sessions.sqlite3"),
            sessions_dir=str(tmp_path / "sessions"),
        ),
        runner=SimpleNamespace(),
    )
    client = app.test_client()

    response = client.patch("/api/settings", json={"autonomous": "full-trust"})
    assert response.status_code == 200
    assert response.get_json()["settings"]["autonomous"] == "full-trust"
    assert data["autonomous"] == "full-trust"
    assert client.get("/api/settings").get_json()["settings"]["autonomous"] == "full-trust"
    assert 'value="full-trust"' in client.get("/").get_data(as_text=True)


def test_slash_help_advertises_full_trust():
    from core.slash_commands import command_help

    help_text = command_help()
    assert "/autonomous" in help_text
    assert "full-trust" in help_text
    assert "output redaction" in help_text
