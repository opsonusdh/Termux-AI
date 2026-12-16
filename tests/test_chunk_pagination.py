"""Pagination contract for the list_chunks context-navigation tool."""
import json
import os
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
if os.path.join(REPO_ROOT, "core") not in sys.path:
    sys.path.insert(0, os.path.join(REPO_ROOT, "core"))

from core import context_manager as cm  # noqa: E402
from core import llm_client  # noqa: E402
from core import tools as tools_mod  # noqa: E402


@pytest.fixture
def chunk_store(monkeypatch):
    """Use an isolated in-memory store; never touch the real chunk logs."""
    index = {}
    for cid in range(1, 46):
        ts = f"2026-01-01T00:00:{cid:02d}"
        if cid == 44:
            index[cid] = {
                "id": cid,
                "ts": ts,
                "subchunks": ["44.1", "44.2"],
            }
            index["44.1"] = {
                "id": "44.1",
                "parent_id": cid,
                "ts": ts,
                "messages": [{"role": "user", "content": "split question"}],
            }
            index["44.2"] = {
                "id": "44.2",
                "parent_id": cid,
                "ts": ts,
                "messages": [{"role": "assistant", "content": "split answer"}],
            }
        else:
            index[cid] = {
                "id": cid,
                "ts": ts,
                "messages": [{"role": "user", "content": f"question {cid}"}],
            }

    monkeypatch.setattr(cm, "_parent_ids", list(range(1, 46)))
    monkeypatch.setattr(cm, "_chunk_index", index)
    monkeypatch.setattr(
        cm,
        "_summaries",
        {cid: {"oneline": f"summary {cid}"} for cid in range(1, 46)},
    )


def test_default_page_contains_only_the_newest_twenty_chunks(chunk_store):
    payload = json.loads(cm.list_chunks())

    assert [item["id"] for item in payload["chunks"]] == list(range(45, 25, -1))
    assert payload["page"] == 1
    assert payload["page_size"] == 20
    assert payload["total_chunks"] == 45
    assert payload["total_pages"] == 3
    assert payload["has_older"] is True
    assert payload["next_older_page"] == 2
    assert payload["chunks"][0]["oneline"] == "summary 45"
    assert payload["chunks"][1]["subchunks"] == ["44.1", "44.2"]


def test_increasing_pages_move_through_older_chunks_without_overlap(chunk_store):
    page2 = json.loads(cm.list_chunks(page=2))
    page3 = json.loads(cm.list_chunks(page=3))

    assert [item["id"] for item in page2["chunks"]] == list(range(25, 5, -1))
    assert page2["next_older_page"] == 3
    assert [item["id"] for item in page3["chunks"]] == list(range(5, 0, -1))
    assert page3["has_older"] is False
    assert page3["next_older_page"] is None

    beyond_end = json.loads(cm.list_chunks(page=4))
    assert beyond_end["chunks"] == []
    assert beyond_end["total_pages"] == 3
    assert beyond_end["has_older"] is False


def test_page_size_is_validated_and_capped(chunk_store):
    custom = json.loads(cm.list_chunks(page=2, page_size=3))
    assert [item["id"] for item in custom["chunks"]] == [42, 41, 40]
    assert custom["total_pages"] == 15

    capped = json.loads(cm.list_chunks(page_size=500))
    assert capped["page_size"] == cm.MAX_CHUNK_PAGE_SIZE
    assert len(capped["chunks"]) == 45

    clamped = json.loads(cm.list_chunks(page=0, page_size=0))
    assert clamped["page"] == 1
    assert clamped["page_size"] == 1
    assert [item["id"] for item in clamped["chunks"]] == [45]

    fallback = json.loads(cm.list_chunks(page="bad", page_size="bad"))
    assert fallback["page"] == 1
    assert fallback["page_size"] == cm.DEFAULT_CHUNK_PAGE_SIZE


def test_an_empty_store_returns_an_empty_first_page(monkeypatch):
    monkeypatch.setattr(cm, "_parent_ids", [])
    monkeypatch.setattr(cm, "_chunk_index", {})
    monkeypatch.setattr(cm, "_summaries", {})

    payload = json.loads(cm.list_chunks())
    assert payload["chunks"] == []
    assert payload["page"] == 1
    assert payload["total_chunks"] == 0
    assert payload["total_pages"] == 0
    assert payload["has_older"] is False
    assert payload["next_older_page"] is None


def test_the_schema_advertises_bounded_newest_first_pagination():
    schema = next(
        entry["function"]
        for entry in tools_mod.TOOLS_DESCRIPTION
        if entry["function"]["name"] == "list_chunks"
    )
    properties = schema["parameters"]["properties"]

    assert "newest first" in schema["description"]
    assert "next_older_page" in schema["description"]
    assert properties["page"]["default"] == 1
    assert properties["page"]["minimum"] == 1
    assert properties["page_size"]["default"] == cm.DEFAULT_CHUNK_PAGE_SIZE
    assert properties["page_size"]["minimum"] == 1
    assert properties["page_size"]["maximum"] == cm.MAX_CHUNK_PAGE_SIZE


def test_dispatch_forwards_page_arguments_to_the_real_store(chunk_store):
    result = llm_client._dispatch_tool({
        "function": {
            "name": "list_chunks",
            "arguments": json.dumps({"page": 2, "page_size": 3}),
        }
    })

    payload = json.loads(result)
    assert payload["page"] == 2
    assert payload["page_size"] == 3
    assert [item["id"] for item in payload["chunks"]] == [42, 41, 40]
