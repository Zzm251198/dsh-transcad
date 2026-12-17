"""Shared runtime context, strict workspace sandbox, and path resolution for dsh-transcad MCP server."""
from __future__ import annotations

import os
from typing import Any

VERSION = "0.31.1"
SERVER_NAME = "dsh-transcad"  # keep ASCII; reported in initialize

REPO_ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
SCRIPTS = os.path.join(REPO_ROOT, "scripts")
GENERATOR = os.path.join(SCRIPTS, "make_routes.py")
RASTER_TO_LINES = os.path.join(SCRIPTS, "raster_to_lines.py")
PLACE_RESOLVE = os.path.join(SCRIPTS, "place_resolve.py")
FETCH_TILES = os.path.join(SCRIPTS, "fetch_tiles.py")
CALIBRATE_IMAGE = os.path.join(SCRIPTS, "calibrate_image.py")
MAKE_TAZ = os.path.join(SCRIPTS, "make_taz.py")
STYLE_OVERLAY = os.path.join(SCRIPTS, "style_overlay.py")
GEOJSON_TO_SHP = os.path.join(SCRIPTS, "json_to_shp.py")
ANALYSIS = os.path.join(SCRIPTS, "analysis_shortest_path.py")

#: Tools resolve every relative path against this directory - the session
#: workspace - never against the process cwd, which for the MCP server is the
#: profile directory. Writing output into an unexpected folder is worse than
#: failing, so the resolution is reported back to the caller.
WORKDIR = os.path.abspath(os.environ.get("TRANSCAD_WORKDIR") or os.getcwd())
OUTPUT_KINDS = (".png", ".bmp", ".jpg", ".jpeg", ".gif", ".tif", ".tiff", ".map", ".json")


def strict_workdir_enabled() -> bool:
    """When TRANSCAD_STRICT_WORKDIR=1/true, reject any path resolving outside WORKDIR."""
    return (os.environ.get("TRANSCAD_STRICT_WORKDIR") or "").strip().lower() in ("1", "true", "yes", "strict")


def _is_within(path: str, root: str) -> bool:
    try:
        path_l = os.path.normcase(os.path.realpath(os.path.abspath(path)))
        root_l = os.path.normcase(os.path.realpath(os.path.abspath(root)))
        return os.path.commonpath([path_l, root_l]) == root_l
    except (ValueError, OSError):
        return False


def resolve_path(value: str, *, kind: str = "file", workdir: str | None = None) -> tuple[str, dict[str, Any]]:
    """Make a path absolute inside WORKDIR and report where it really points (enforcing sandbox when strict)."""
    base_dir = workdir or WORKDIR
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("path must not be empty")
    expanded = os.path.expandvars(os.path.expanduser(raw))
    if os.path.isabs(expanded):
        resolved = os.path.normpath(expanded)
        outside = not _is_within(resolved, base_dir)
    else:
        resolved = os.path.normpath(os.path.join(base_dir, expanded))
        outside = not _is_within(resolved, base_dir)

    if outside and strict_workdir_enabled():
        raise PermissionError(
            f"SANDBOX_VIOLATION: path {resolved!r} resolves outside TRANSCAD_WORKDIR ({base_dir})"
        )

    info: dict[str, Any] = {
        "requested": raw,
        "resolved": resolved,
        "base": base_dir,
    }
    if resolved != expanded or not os.path.isabs(raw):
        info["rebased_from_cwd"] = True
    if outside:
        info["outside_workdir"] = True
        info["warning"] = (
            f"path resolves outside the work directory ({base_dir}); "
            "the file will be written where the absolute path points"
        )
    if kind == "out":
        parent = os.path.dirname(resolved) or base_dir
        os.makedirs(parent, exist_ok=True)
        info["directory_created"] = True
    return resolved, info
