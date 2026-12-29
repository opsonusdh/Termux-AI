"""Usage ledger (/usage) — behavior tests.

Verifies core/usage_ledger.py:

* measured usage (a provider ``usage`` block) is recorded as-is;
* streamed responses (no raw JSON) are recorded as chars//4 estimates
  and flagged ``estimated``;
* aggregation per mode and model for today/7d/30d/all;
* unknown modes are recorded as chat, so a caller cannot corrupt the
  file with an unexpected label;
* the day window prunes old records;
* the report renders counts, per-mode and per-model lines;
* record_from_response never raises on junk input.

The tests point LEDGER_FILE at a temp path, so the device's real ledger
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

import core.usage_ledger as ul


@pytest.fixture(autouse=True)
def isolated_ledger(tmp_path, monkeypatch):
    ledger = tmp_path / "usage_ledger.json"
    monkeypatch.setattr(ul, "LEDGER_FILE", str(ledger))
    monkeypatch.setattr(paths, "DATA_DIR", str(tmp_path))
    return ledger


def test_measured_usage_recorded(isolated_ledger):
    ul.record_usage("openrouter", "model-a", "chat",
                    prompt_tokens=100, completion_tokens=50, total_tokens=150)
    data = json.loads(open(isolated_ledger, encoding="utf-8").read())
    day = list(data.keys())[0]
    entry = data[day]["chat"]["openrouter/model-a"]
    assert entry == {"calls": 1, "prompt": 100, "completion": 50,
                     "total": 150, "estimated": 0}


def test_estimated_streamed_response(isolated_ledger):
    ul.record_from_response(
        "nvidia", "model-b", "agent",
        raw_json=None,
        messages_payload=[{"role": "user", "content": "x" * 400}],
        reply_text="y" * 200,
    )
    summary = ul.usage_summary("today")
    assert summary["calls"] == 1
    assert summary["estimated_calls"] == 1
    # chars//4 estimates over the full JSON payload and the reply.
    expected_prompt = len(json.dumps([{"role": "user",
                                       "content": "x" * 400}])) // 4
    assert summary["prompt"] == expected_prompt
    assert summary["completion"] == 50


def test_measured_response_uses_provider_block(isolated_ledger):
    ul.record_from_response(
        "openrouter", "model-c", "delegate",
        raw_json={"usage": {"prompt_tokens": 10, "completion_tokens": 5,
                            "total_tokens": 15}},
        messages_payload=[{"role": "user", "content": "ignored"}],
        reply_text="ignored too",
    )
    summary = ul.usage_summary("today")
    assert summary["estimated_calls"] == 0
    assert summary["total"] == 15
    assert summary["per_mode"]["delegate"]["calls"] == 1


def test_unknown_mode_recorded_as_chat(isolated_ledger):
    ul.record_usage("p", "m", "weird-mode", 1, 1, 2)
    summary = ul.usage_summary("today")
    assert "chat" in summary["per_mode"]
    assert "weird-mode" not in summary["per_mode"]


def test_junk_never_raises(isolated_ledger):
    ul.record_from_response("p", "m", "chat", raw_json={"usage": "junk"},
                            messages_payload=None, reply_text=None)
    ul.record_from_response("p", "m", "chat", raw_json=42,
                            messages_payload=object(), reply_text=None)
    assert ul.usage_summary("today")["calls"] == 2


def test_aggregation_per_mode_and_model(isolated_ledger):
    ul.record_usage("p1", "m1", "chat", 10, 5, 15)
    ul.record_usage("p1", "m1", "chat", 10, 5, 15)
    ul.record_usage("p2", "m2", "agent", 100, 50, 150)
    summary = ul.usage_summary("today")
    assert summary["calls"] == 3
    assert summary["total"] == 180
    assert summary["per_mode"]["chat"]["total"] == 30
    assert summary["per_mode"]["agent"]["total"] == 150
    assert summary["per_model"]["p1/m1"]["calls"] == 2
    assert summary["per_model"]["p2/m2"]["total"] == 150


def test_report_renders(isolated_ledger):
    assert "No token usage recorded" in ul.usage_report("today")
    ul.record_usage("openrouter", "model-x", "chat", 1000, 500, 1500)
    report = ul.usage_report("today")
    assert "1,500" in report
    assert "chat" in report
    assert "openrouter/model-x" in report


def test_day_window_prunes(isolated_ledger, monkeypatch):
    monkeypatch.setattr(ul, "MAX_DAYS", 2)
    # Forge an old record by writing the ledger directly with old days.
    data = {"2020-01-01": {"chat": {"old/m": {"calls": 1, "prompt": 1,
                                              "completion": 1, "total": 2,
                                              "estimated": 0}}},
            "2020-01-02": {"chat": {"old2/m": {"calls": 1, "prompt": 1,
                                               "completion": 1, "total": 2,
                                               "estimated": 0}}}}
    with open(isolated_ledger, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    ul.record_usage("p", "new", "chat", 5, 5, 10)
    data = json.loads(open(isolated_ledger, encoding="utf-8").read())
    assert "2020-01-01" not in data
    assert "2020-01-02" in data
