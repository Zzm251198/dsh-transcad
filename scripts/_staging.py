# -*- coding: utf-8 -*-
"""Thin re-export of `engine.staging.atomic_write_files` for legacy script imports."""
from __future__ import annotations

import os
import sys

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from engine.staging import atomic_write_files  # noqa: E402, F401
