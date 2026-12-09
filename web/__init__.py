"""Termux-AI's no-build browser interface."""

import os
import sys

# Cross-package convention: core/ first for flat core imports, root second.
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CORE = os.path.join(_ROOT, "core")
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)
if _ROOT not in sys.path:
    sys.path.insert(1, _ROOT)

from .server import create_app  # noqa: E402

__all__ = ["create_app"]
