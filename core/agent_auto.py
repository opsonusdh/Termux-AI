"""Shared legacy ``/agent auto`` runner used by terminal and browser."""
from __future__ import annotations

import sys
from typing import Callable


def run_agent_steps(
    *, voice: bool = False, on_result: Callable[[str], None] | None = None
) -> list[str]:
    """Run pending project steps with the existing production agent loop."""
    runtime = sys.modules.get("llm_client")
    if runtime is None:
        from core import llm_client as runtime

    results: list[str] = []
    while True:
        result = str(runtime.run_agent_step(voice=voice))
        results.append(result)
        if on_result is not None:
            on_result(result)
        if "No pending" in result or "failed" in result.casefold():
            break
    return results
