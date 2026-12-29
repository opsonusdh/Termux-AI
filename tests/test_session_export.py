"""Session export (/export) — behavior tests for core/session_export.py.

The history comes from a stubbed ``context_manager.build_history`` and
the exports directory points at a temp dir, so neither the live chunk
store nor ``workspace/exports`` is touched.  Sanitization is verified by
monkeypatching ``confidential.redact_credentials`` with a marker — the
redaction engine itself has its own tests; here we verify the plumbing.
"""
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

from core import session_export


@pytest.fixture()
def isolated(tmp_path, monkeypatch):
    exports = tmp_path / "exports"
    monkeypatch.setattr(session_export, "EXPORTS_DIR", str(exports))
    return exports


def _fake_history(monkeypatch, history):
    import context_manager
    monkeypatch.setattr(context_manager, "build_history", lambda: history)


def _read(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


_HISTORY = [
    {"role": "system", "content": "[Chunk 1] machinery summary"},
    {"role": "user", "content": "what changed in core/ yesterday?"},
    {"role": "assistant", "content": "The dispatch loop moved to tool_pipeline."},
    {"role": "tool call", "content": "read_file(path='core/x.py')"},
    {"role": "tool result", "content": "1| def dispatch(): ..."},
]


# ── basics ────────────────────────────────────────────────────────────────────

def test_empty_history_is_an_error(isolated, monkeypatch):
    _fake_history(monkeypatch, [])
    with pytest.raises(session_export.ExportError) as err:
        session_export.export_transcript()
    assert "nothing to export" in str(err.value)


def test_default_export_lands_in_exports_dir(isolated, monkeypatch):
    _fake_history(monkeypatch, _HISTORY)
    message = session_export.export_transcript()
    assert "exported 4 messages" in message
    assert str(isolated) in message
    files = os.listdir(isolated)
    assert len(files) == 1 and files[0].startswith("session_")
    body = _read(os.path.join(isolated, files[0]))
    assert "## user" in body and "what changed in core/ yesterday?" in body
    assert "## assistant" in body
    assert "## tool result" in body


def test_system_summaries_are_skipped_but_counted(isolated, monkeypatch):
    _fake_history(monkeypatch, _HISTORY)
    message = session_export.export_transcript()
    body = _read(message.split(" to ", 1)[1].strip())
    assert "machinery summary" not in body
    assert "(+1 context-machinery summaries skipped)" in body


def test_explicit_path_is_honoured(isolated, monkeypatch, tmp_path):
    _fake_history(monkeypatch, _HISTORY)
    target = tmp_path / "transcript.md"
    message = session_export.export_transcript(out_path=str(target))
    assert str(target) in message
    assert target.exists()


def test_refuses_to_overwrite(isolated, monkeypatch, tmp_path):
    _fake_history(monkeypatch, _HISTORY)
    target = tmp_path / "transcript.md"
    target.write_text("precious", encoding="utf-8")
    with pytest.raises(session_export.ExportError) as err:
        session_export.export_transcript(out_path=str(target))
    assert "refusing to overwrite" in str(err.value)
    assert _read(str(target)) == "precious"


# ── sanitization ──────────────────────────────────────────────────────────────

def test_sanitize_routes_every_message_through_redaction(isolated, monkeypatch):
    _fake_history(monkeypatch, [
        {"role": "user", "content": "the key is SECRETVAL keep it safe"},
        {"role": "assistant", "content": "SECRETVAL noted, never printing it"},
    ])
    monkeypatch.setattr(
        "core.confidential.redact_credentials",
        lambda text: text.replace("SECRETVAL", "[REDACTED:key material]"))
    message = session_export.export_transcript(sanitize=True)
    assert "sanitized" in message
    body = _read(message.split(" to ", 1)[1].strip())
    assert "SECRETVAL" not in body
    assert "[REDACTED:key material]" in body


def test_without_sanitize_content_is_verbatim(isolated, monkeypatch):
    _fake_history(monkeypatch, [
        {"role": "user", "content": "the key is SECRETVAL keep it safe"}])
    message = session_export.export_transcript()
    body = _read(message.split(" to ", 1)[1].strip())
    assert "SECRETVAL" in body


# ── command surfaces ──────────────────────────────────────────────────────────

def test_interface_handler_consumes_export(isolated, monkeypatch, capsys):
    import importlib
    interface = importlib.import_module("interface")
    _fake_history(monkeypatch, _HISTORY)
    assert interface._handle_export_command("/export") is True
    assert "exported" in capsys.readouterr().out
    assert interface._handle_export_command("/notexport") is False


def test_web_handler_returns_message_and_raises_on_export_error(
        isolated, monkeypatch):
    from web.commands import execute_command
    _fake_history(monkeypatch, _HISTORY)
    result = execute_command(None, None, "/export sanitize")
    assert "exported" in result["message"] and "sanitized" in result["message"]

    _fake_history(monkeypatch, [])
    with pytest.raises(ValueError) as err:
        execute_command(None, None, "/export")
    assert "nothing to export" in str(err.value)
