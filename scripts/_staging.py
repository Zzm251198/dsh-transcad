# -*- coding: utf-8 -*-
"""Staging-then-commit atomic writer for multi-file GIS outputs (.shp/.shx/.dbf/.cpg).

Writes all sibling files into a temporary directory next to the destination, runs an
optional validator(stage_dir), and atomically moves/replaces them into place only on
PASS. On any failure or validation error, the staging folder is removed and no half-
written .shp/.dbf files are left behind to trigger TransCAD 'is already in use' locks.
"""
from __future__ import annotations

import os
import shutil
import tempfile
from typing import Callable, Dict, List, Optional


def atomic_write_files(
    file_map: Dict[str, bytes],
    validator: Optional[Callable[[str], None]] = None,
) -> List[str]:
    """Atomically write {dest_path: bytes} via a sibling staging directory."""
    if not file_map:
        return []
    first_dest = os.path.abspath(next(iter(file_map)))
    parent = os.path.dirname(first_dest) or "."
    os.makedirs(parent, exist_ok=True)
    stage_dir = tempfile.mkdtemp(prefix=".tc_stage_", dir=parent)
    try:
        staged_pairs = []
        for dest, payload in file_map.items():
            abs_dest = os.path.abspath(dest)
            os.makedirs(os.path.dirname(abs_dest) or ".", exist_ok=True)
            name = os.path.basename(abs_dest)
            stage_file = os.path.join(stage_dir, name)
            with open(stage_file, "wb") as fh:
                fh.write(payload)
            staged_pairs.append((stage_file, abs_dest))
        if validator is not None:
            validator(stage_dir)
        written = []
        for stage_file, abs_dest in staged_pairs:
            os.replace(stage_file, abs_dest)
            written.append(abs_dest)
        return sorted(written)
    finally:
        if os.path.exists(stage_dir):
            shutil.rmtree(stage_dir, ignore_errors=True)
