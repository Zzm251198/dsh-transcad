"""Shared runtime context, strict-by-default workspace sandbox, and path resolution for dsh-transcad MCP server.

Security model (aligned with @modelcontextprotocol/server-filesystem):
- Default-deny outside `TRANSCAD_WORKDIR` (strict workspace sandbox is ON by default).
- Canonical `os.path.realpath` containment checks defeat `..` traversal and symlink escapes.
- Extra roots can be granted explicitly via:
  - `TRANSCAD_ALLOWED_DIRS`      (`os.pathsep`-separated read+write directories)
  - `TRANSCAD_ALLOWED_READ_DIRS` (`os.pathsep`-separated read-only directories; writes still denied)
- Built-in plugin `profiles/` directory is always read-only accessible so scene profiles work out-of-the-box.
- Power users may opt out via `TRANSCAD_ALLOW_OUTSIDE_WORKDIR=1` (or `TRANSCAD_STRICT_WORKDIR=0`).
"""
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

#: Initial default workspace; prefer `get_workdir()` so runtime `TRANSCAD_WORKDIR` overrides take effect.
WORKDIR = os.path.abspath(os.environ.get("TRANSCAD_WORKDIR") or os.getcwd())
OUTPUT_KINDS = (".png", ".bmp", ".jpg", ".jpeg", ".gif", ".tif", ".tiff", ".map", ".json")
BUILTIN_READ_DIRS = (os.path.join(REPO_ROOT, "profiles"),)


def get_workdir() -> str:
    """Return current session workspace, honoring dynamic `TRANSCAD_WORKDIR` env overrides."""
    env_dir = (os.environ.get("TRANSCAD_WORKDIR") or "").strip()
    return os.path.abspath(os.path.expandvars(os.path.expanduser(env_dir))) if env_dir else WORKDIR


def _parse_dir_list(env_name: str) -> list[str]:
    raw = (os.environ.get(env_name) or "").strip()
    if not raw:
        return []
    out: list[str] = []
    for part in raw.split(os.pathsep):
        p = part.strip()
        if not p:
            continue
        out.append(os.path.normpath(os.path.abspath(os.path.expandvars(os.path.expanduser(p)))))
    return out


def allowed_dirs() -> list[str]:
    """Extra read+write root directories granted via `TRANSCAD_ALLOWED_DIRS`."""
    return _parse_dir_list("TRANSCAD_ALLOWED_DIRS")


def allowed_read_dirs() -> list[str]:
    """Extra read-only root directories granted via `TRANSCAD_ALLOWED_READ_DIRS` plus built-in `profiles/`."""
    dirs = _parse_dir_list("TRANSCAD_ALLOWED_READ_DIRS")
    for builtin in BUILTIN_READ_DIRS:
        nb = os.path.normpath(os.path.abspath(builtin))
        if nb not in dirs:
            dirs.append(nb)
    return dirs


def strict_workdir_enabled() -> bool:
    """Strict-by-default: reject paths outside allowed directories unless explicitly opted out.

    Precedence:
      1. Explicit `TRANSCAD_STRICT_WORKDIR` (`0/false/no/off` disables; `1/true/yes/strict` enables).
      2. Explicit `TRANSCAD_ALLOW_OUTSIDE_WORKDIR` (`1/true/yes` disables strict sandbox).
      3. Default: True (strict workspace sandbox ON).
    """
    explicit = (os.environ.get("TRANSCAD_STRICT_WORKDIR") or "").strip().lower()
    if explicit:
        return explicit not in ("0", "false", "no", "off")
    allow_out = (os.environ.get("TRANSCAD_ALLOW_OUTSIDE_WORKDIR") or "").strip().lower()
    if allow_out in ("1", "true", "yes"):
        return False
    return True


def _is_within(path: str, root: str) -> bool:
    try:
        path_l = os.path.normcase(os.path.realpath(os.path.abspath(path)))
        root_l = os.path.normcase(os.path.realpath(os.path.abspath(root)))
        return os.path.commonpath([path_l, root_l]) == root_l
    except (ValueError, OSError):
        return False


def _matches_any(path: str, roots: list[str]) -> bool:
    return any(_is_within(path, r) for r in roots)


def resolve_path(value: str, *, kind: str = "file", workdir: str | None = None) -> tuple[str, dict[str, Any]]:
    """Make a path absolute inside WORKDIR and enforce strict-by-default directory confinement.

    `kind` semantics:
      - `"out"`: write output path (creates parent directory); requires `workdir` or `TRANSCAD_ALLOWED_DIRS`.
      - `"rw"` : mutate existing path in place (does not auto-create parent); requires `workdir` or `TRANSCAD_ALLOWED_DIRS`.
      - `"in"` / `"read"` / `"file"`: read-only path; allowed in `workdir`, `TRANSCAD_ALLOWED_DIRS`,
        `TRANSCAD_ALLOWED_READ_DIRS`, or built-in `profiles/`.
    """
    base_dir = os.path.abspath(workdir) if workdir else get_workdir()
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("path must not be empty")
    expanded = os.path.expandvars(os.path.expanduser(raw))
    if os.path.isabs(expanded):
        resolved = os.path.normpath(expanded)
    else:
        resolved = os.path.normpath(os.path.join(base_dir, expanded))

    is_write = kind in ("out", "rw")
    rw_roots = [base_dir, *allowed_dirs()]
    ro_roots = allowed_read_dirs()
    in_base = _is_within(resolved, base_dir)
    in_rw = _matches_any(resolved, rw_roots)
    in_ro = (not is_write) and _matches_any(resolved, ro_roots)
    permitted = in_rw or in_ro
    outside = not in_base

    if not permitted and strict_workdir_enabled():
        mode_hint = (
            "write/mutate access requires TRANSCAD_WORKDIR or TRANSCAD_ALLOWED_DIRS"
            if is_write
            else "grant read access via TRANSCAD_ALLOWED_READ_DIRS (or TRANSCAD_ALLOWED_DIRS)"
        )
        raise PermissionError(
            f"SANDBOX_VIOLATION: path {resolved!r} (kind={kind!r}) resolves outside TRANSCAD_WORKDIR "
            f"({base_dir}); {mode_hint}, or set TRANSCAD_ALLOW_OUTSIDE_WORKDIR=1 to opt out"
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
        if in_rw:
            info["allowed_via"] = "TRANSCAD_ALLOWED_DIRS"
        elif in_ro:
            info["allowed_via"] = "TRANSCAD_ALLOWED_READ_DIRS"
        else:
            info["warning"] = (
                f"path resolves outside the work directory ({base_dir}); "
                "strict sandbox is explicitly disabled"
            )
    if kind == "out":
        parent = os.path.dirname(resolved) or base_dir
        os.makedirs(parent, exist_ok=True)
        info["directory_created"] = True
    return resolved, info
