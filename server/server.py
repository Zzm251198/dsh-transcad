# -*- coding: utf-8 -*-
"""dsh-transcad MCP server.

A stdio MCP server that drives the installed TransCAD desktop application
through its COM automation server (``TransCAD.AutomationServer``) and the GISDK
function library behind it.

Why this shape:

* The COM object exposes late-bound ``Function(name, *args)``. TransCAD's own
  Python sample uses a ``caliper`` Py2 extension that does not load on Python 3,
  and the OLE type library only publishes a handful of methods (``Function``,
  ``RunMacro``, ``Coord``, ``Circle``, ``Scope``, ``Lock`` ...). So the driver
  calls GISDK functions by name on a late-bound dispatch, the same way
  Caliper's .NET ``CaliperForm.Connection.DoFunction`` does.
* Every call is verified the way a person would verify a drawing: by rendering
  the map and looking at the image. ``tc_plan_run`` executes an ordered list of
  steps and checks each one against a snapshot, so a task instruction becomes a
  sequence that either produced pixels or did not.

No third-party protocol library is used: MCP stdio is newline-delimited
JSON-RPC 2.0, implemented below.
"""

from __future__ import annotations

import ctypes
import glob
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import struct
import threading
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Callable

VERSION = "0.30.0"
SERVER_NAME = "dsh-transcad"  # keep ASCII; reported in initialize

#: The vector authoring step. TransCAD cannot be handed a geometry from code, so
#: the drawing is compiled here first and imported afterwards.
GENERATOR = os.path.normpath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts", "make_routes.py")
)

#: The rest of the pipeline. Each helper owns one file format and prints a JSON report; the
#: server only shells out, so a broken writer fails with its own traceback instead of a COM code.
SCRIPTS = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
RASTER_TO_LINES = os.path.join(SCRIPTS, "raster_to_lines.py")
PLACE_RESOLVE = os.path.join(SCRIPTS, "place_resolve.py")
FETCH_TILES = os.path.join(SCRIPTS, "fetch_tiles.py")
CALIBRATE_IMAGE = os.path.join(SCRIPTS, "calibrate_image.py")
MAKE_TAZ = os.path.join(SCRIPTS, "make_taz.py")
STYLE_OVERLAY = os.path.join(SCRIPTS, "style_overlay.py")
GEOJSON_TO_SHP = os.path.join(SCRIPTS, "json_to_shp.py")
ANALYSIS = os.path.join(SCRIPTS, "analysis_shortest_path.py")

# ---------------------------------------------------------------------------
# COM bridge
# ---------------------------------------------------------------------------

try:
    import pythoncom
    import win32com.client as win32
except Exception as exc:  # pragma: no cover - reported through tc_status
    pythoncom = None
    win32 = None
    _COM_IMPORT_ERROR = str(exc)
else:
    _COM_IMPORT_ERROR = ""

try:
    from PIL import Image
    from PIL import ImageDraw, ImageFont
    from PIL import ImageGrab
except Exception:  # pragma: no cover
    Image = None
    ImageDraw = None
    ImageFont = None
    ImageGrab = None


#: Every GISDK failure is sorted into one of these kinds. The COM code alone is
#: useless: -2147352567 carried "Parameter 4 has wrong type", "Query has
#: incorrect syntax" and "AddLayer returned an error. (1)" at the same time.
#: The kind is what a caller can branch on, the hint is what a human needs.
ERROR_KINDS: dict[str, str] = {
    "undefined_function": "this build has no such GISDK function",
    "wrong_arity": "wrong number of arguments",
    "wrong_argument_type": "an argument has the wrong COM type",
    "missing_required_argument": "a named argument that GISDK requires was not supplied",
    "missing_scope": "the call needs a native scope object that this bridge cannot build",
    "unsupported_file_type": "the file extension is not accepted by that function",
    "missing_file": "a file the call needs was not found",
    "file_locked": "another process or map has the data file open",
    "query_syntax": "the query string was parsed and rejected",
    "invalid_row_handle": "the row handle does not belong to a selection",
    "engine_rejected": "the arguments were accepted and the engine still refused",
    "engine_error": "unclassified engine failure",
    "generator_failed": "the shapefile generator could not build the geometry",
    "invalid_network": "the network spec failed pre-flight topology or physical invariants",
    "not_connected": "no automation connection",
}

ERROR_HINTS: dict[str, str] = {
    "undefined_function": "tc_signature on a sibling name shows what exists; tc_call is the escape hatch for everything else.",
    "wrong_arity": "The message names the accepted range; tc_signature returns it as min/max.",
    "wrong_argument_type": "Coordinates must be [x, y] arrays, names plain strings. A COM object is never produced by this bridge.",
    "missing_required_argument": "This function takes GISDK named arguments, which a positional COM call cannot supply.",
    "missing_scope": (
        "Scope(...) answers 'The Python instance can not be converted to a COM object' for every "
        "argument form, so an empty map cannot be created. Compose instead: open a base .map, "
        "add .dbd layers, save as a new .map."
    ),
    "unsupported_file_type": "AddLayer accepts .dbd only. Convert .bin/.shp first, or pass layer_in_file for a .dbd.",
    "missing_file": "Check the path and call tc_set_search_path for data the .map references.",
    "file_locked": (
        "The engine refuses to touch a data set that is already open, and it reports that "
        "before it validates the format: close the map that holds it (tc_close_map / "
        "tc_close_all_maps) or work on a copy in another folder. 'is already in use' is the "
        "same message after a stale TransCAD instance has kept a table handle - restart "
        "TransCAD, then tc_reset, and the identical call succeeds."
    ),
    "query_syntax": "SelectByQuery is type-accepted on this build but refuses every query body tried; record handles are unreachable.",
    "invalid_row_handle": "Row handles come from a selection, and selections are rejected by this build.",
    "engine_rejected": "The call shape was right; the engine refused the operation. tc_inspect lists what was actually observed to work.",
    "engine_error": "Reproduce with tc_call and read the engine sentence.",
    "generator_failed": "make_routes.py writes plain shapefiles; check the spec (an unknown node id is a hard error) and the output directory.",
    "invalid_network": "fix dangling node references, negative capacity/speed/volume, or out-of-range coordinates before importing or running assignment.",
    "not_connected": "Call tc_status, then tc_reset if TransCAD was restarted.",
}


def classify(message: str) -> str:
    """Map TransCAD's own sentence onto one of ERROR_KINDS."""
    text = message or ""
    if "Function undefined" in text:
        return "undefined_function"
    if "Wrong number of arguments" in text:
        return "wrong_arity"
    if "Required argument" in text and "missing" in text:
        return "missing_required_argument"
    if "initial scope must be specified" in text:
        return "missing_scope"
    if "has wrong type" in text:
        return "wrong_argument_type"
    if text.startswith("Unknown type:"):
        return "unsupported_file_type"
    if "Invalid row handle" in text:
        return "invalid_row_handle"
    if "incorrect syntax" in text:
        return "query_syntax"
    if "being written to by another user" in text or "is being written" in text or "is already in use" in text:
        return "file_locked"
    if "was not found" in text or "not found" in text or "Cannot find" in text:
        return "missing_file"
    if "returned an error" in text:
        return "engine_rejected"
    return "engine_error"


class GisdkError(RuntimeError):
    """A GISDK call failed. Carries the function name, the arguments and a kind."""

    def __init__(
        self,
        function: str,
        message: str,
        code: int | None = None,
        call_args: tuple[Any, ...] | None = None,
        kind_override: str | None = None,
    ):
        super().__init__(f"{function}: {message}")
        self.function = function
        self.message = message
        self.code = code
        self.call_args = call_args
        self.kind = kind_override or classify(message)
        self.hint = ERROR_HINTS.get(self.kind)

    def as_dict(self) -> dict[str, Any]:
        out = {
            "ok": False,
            "kind": self.kind,
            "function": self.function,
            "message": self.message,
            "code": self.code,
        }
        if self.call_args is not None:
            out["arguments"] = _arg_summary(self.call_args)
        if self.hint:
            out["hint"] = self.hint
        return out


def _arg_summary(args: tuple[Any, ...], limit: int = 6) -> list[str]:
    """Short, JSON-safe rendering of what was actually sent to the engine."""
    out: list[str] = []
    for value in args[:limit]:
        if value is None:
            out.append("null")
        elif isinstance(value, str):
            shown = value if len(value) <= 60 else value[:57] + "..."
            out.append(f"str({shown!r})")
        elif isinstance(value, bool):
            out.append(f"bool({value})")
        elif isinstance(value, (int, float)):
            out.append(f"num({value})")
        elif isinstance(value, (list, tuple)):
            out.append(f"array[{len(value)}]")
        else:
            out.append(f"obj({type(value).__name__})")
    if len(args) > limit:
        out.append(f"... {len(args) - limit} more")
    return out


#: Where a Caliper descriptor keeps the names AddLayer cares about. Two descriptor
#: flavours exist: line/point files land in .des (feature table at 1659, node table at
#: 1243), while area files land in .dsc with only the layer name at 1140 and the
#: feature table ('Area') at 1243. Reading the wrong one leaves the name unsolved.
DES_NAME_SLOTS: dict[str, int] = {
    "layer_name": 1140,
    "secondary_table": 1243,
    "primary_table": 1659,
}
DESCRIPTOR_EXTENSIONS = (".des", ".dsc")
#: Names TransCAD itself gives the feature table of an imported shapefile, by geometry.
IMPORTED_TABLE_NAMES = ("Line", "Area", "Point")
DES_SLOT_WIDTH = 512


def _des_string(blob: bytes, offset: int) -> str | None:
    """Pull one length-prefixed name out of a .des image."""
    if offset >= len(blob):
        return None
    start = offset
    # The slot opens with a quote character (' or ") that is not part of the name.
    if blob[start : start + 1] in (b"'", b'"'):
        start += 1
    end = start
    while end < len(blob) and 32 <= blob[end] < 127:
        end += 1
    text = blob[start:end].decode("ascii", "replace").strip()
    return text or None


def geofile_layout(geo_file: str) -> dict[str, Any]:
    """Describe a .dbd from its side files: names, lock state, layer_in_file.

    TransCAD's own importer writes the feature table name to DES_NAME_SLOTS
    'feature_table' - an imported shapefile lands there as 'Line', which is why
    AddLayer(map, layer, file, "Roads", None) answers 'returned an error. (1)'.
    """
    base, ext = os.path.splitext(geo_file)
    des_path = base + ".des"
    descriptor = None
    for candidate_ext in DESCRIPTOR_EXTENSIONS:
        if os.path.exists(base + candidate_ext):
            descriptor = base + candidate_ext
            break
    info: dict[str, Any] = {
        "file": geo_file,
        "exists": os.path.exists(geo_file),
        "descriptor": descriptor,
        "locked": os.path.exists(base + ".lok"),
        "side_files": [],
        "names": {},
    }
    folder = os.path.dirname(geo_file) or "."
    stem = os.path.basename(base).lower()
    try:
        for entry in sorted(os.listdir(folder)):
            name = entry.lower()
            if name.startswith(stem + ".") :
                info["side_files"].append(entry)
    except OSError as exc:  # pragma: no cover - permission problems only
        info["side_files_error"] = str(exc)
    if descriptor:
        try:
            with open(descriptor, "rb") as handle:
                blob = handle.read()
        except OSError as exc:  # pragma: no cover
            info["descriptor_error"] = str(exc)
        else:
            for slot, offset in DES_NAME_SLOTS.items():
                info["names"][slot] = _des_string(blob, offset)
            info["descriptor_bytes"] = len(blob)
    # The feature table is the primary slot, or the secondary one when the primary is
    # empty - that is exactly the .dsc case, where a polygon import writes 'Area' at 1243.
    feature_table = info["names"].get("primary_table") or info["names"].get("secondary_table")
    info["names"]["feature_table"] = feature_table
    stem_name = os.path.basename(base)
    candidates: list[str] = []
    for value in (
        feature_table,
        info["names"].get("layer_name"),
        stem_name,
        stem_name.upper(),
        *IMPORTED_TABLE_NAMES,
        "Roads",
    ):
        if value and value not in candidates:
            candidates.append(value)
    info["candidates"] = candidates
    info["layer_in_file"] = candidates[0] if candidates else None
    return info


def _repair(text: str) -> str:
    """Undo the ANSI -> Latin-1 mis-decoding that COM error text arrives with.

    TransCAD is an ANSI application: a path containing non-ASCII characters comes
    back as mojibake once pywin32 has decoded it with the wrong code page. A
    round trip through Latin-1 and then GBK restores it when the original was
    GBK, and leaves the string untouched when it was not.
    """
    if not text or text.isascii():
        return text
    try:
        candidate = text.encode("latin-1").decode("gbk")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text
    if "\ufffd" in candidate:
        return text
    return candidate


def _com_message(exc: BaseException) -> tuple[str, int | None]:
    """Pull TransCAD's own sentence out of a pywin32 com_error."""
    args = getattr(exc, "args", ())
    code = None
    if args and isinstance(args[0], int):
        code = args[0]
    if len(args) >= 3 and isinstance(args[2], tuple) and len(args[2]) >= 3:
        text = args[2][2]
        if isinstance(text, bytes):
            try:
                text = text.decode("gbk", "replace")
            except Exception:
                text = repr(text)
        return _repair(str(text)), code
    return _repair(str(exc)), code


class Driver:
    """One late-bound connection to TransCAD.AutomationServer."""

    PROG_IDS = ("TransCAD.AutomationServer", "TransCAD.AutomationServer2")

    def __init__(self) -> None:
        self._app = None
        self._prog_id = None
        self._connected_at = None
        self.search_path = ""
        self.units = "Miles"
        self.maps: list[str] = []
        self.calls = 0

    # -- lifecycle ---------------------------------------------------------
    def connect(self, prog_id: str | None = None) -> Any:
        if self._app is not None:
            return self._app
        if win32 is None:
            raise GisdkError("connect", f"pywin32 is unavailable: {_COM_IMPORT_ERROR}")
        errors = []
        for candidate in ([prog_id] if prog_id else list(self.PROG_IDS)):
            try:
                self._app = win32.dynamic.Dispatch(candidate)
                self._prog_id = candidate
                self._connected_at = time.time()
                return self._app
            except Exception as exc:  # try the next ProgID
                errors.append(f"{candidate}: {_com_message(exc)[0]}")
        raise GisdkError("connect", "; ".join(errors) or "no automation server")

    @property
    def connected(self) -> bool:
        return self._app is not None

    def reset(self) -> None:
        self._app = None
        self._prog_id = None
        self._connected_at = None
        self.maps = []

    # -- calls -------------------------------------------------------------
    def call(self, function: str, *args: Any) -> Any:
        app = self.connect()
        self.calls += 1
        try:
            return app.Function(function, *[_marshal(a) for a in args])
        except Exception as exc:
            message, code = _com_message(exc)
            raise GisdkError(function, message, code, args) from None

    def try_call(self, function: str, *args: Any) -> tuple[bool, Any]:
        try:
            return True, self.call(function, *args)
        except GisdkError as exc:
            return False, exc

    def program(self) -> dict[str, Any]:
        """GetProgram as a dict, so callers can find the install directory."""
        try:
            values = self.call("GetProgram")
        except GisdkError:
            return {}
        keys = ("executable", "product", "edition", "build", "version", "major", "bits")
        return {k: v for k, v in zip(keys, values)} if isinstance(values, (list, tuple)) else {}

    def macro(self, name: str, ui_database: str, *args: Any) -> Any:
        """Run a macro from a compiled UI database.

        Measured on this build: RunMacro is not a callable entry point (it answers
        'Function undefined.'), while the Macro method takes (name, ui_database, *args).
        """
        start_watchdog()
        app = self.connect()
        self.calls += 1
        try:
            return app.Macro(name, ui_database, *[_marshal(a) for a in args])
        except Exception as exc:
            message, code = _com_message(exc)
            raise GisdkError(f"Macro({name})", message, code, args) from None

    def signature(self, function: str) -> dict[str, Any]:
        """Ask the engine for a function's arity using its own argument check.

        GISDK answers a bad call with either 'Function undefined.' or
        'Wrong number of arguments ... Expected A to B, found 0.', which is the
        only signature documentation available at runtime on this build. The raw
        '4 to 5,' text is not usable by a caller, so it is parsed into min/max.
        """
        try:
            self.call(function)
            return {
                "function": function,
                "exists": True,
                "min": 0,
                "max": None,
                "max_is_open": True,
                "note": "accepted zero arguments",
            }
        except GisdkError as exc:
            text = exc.message
            if exc.kind == "undefined_function":
                return {"function": function, "exists": False, "kind": exc.kind, "message": text}
            if exc.kind == "missing_required_argument":
                # arity is not knowable from this sentence, but the function exists
                return {
                    "function": function,
                    "exists": True,
                    "min": None,
                    "max": None,
                    "kind": exc.kind,
                    "message": text,
                    "note": "takes GISDK named arguments; a positional COM call cannot supply them",
                }
            if exc.kind == "wrong_arity":
                raw = text.split("Expected", 1)[1].split("found", 1)[0].strip().rstrip(".")
                low, high = _parse_arity(raw)
                return {
                    "function": function,
                    "exists": True,
                    "min": low,
                    "max": high,
                    "kind": exc.kind,
                    "expected_args": raw,
                    "message": text,
                }
            return {
                "function": function,
                "exists": True,
                "min": None,
                "max": None,
                "kind": exc.kind,
                "message": text,
            }


def _marshal(value: Any) -> Any:
    """JSON -> COM. Lists become tuples (SAFEARRAY); everything else passes."""
    if isinstance(value, list):
        return tuple(_marshal(v) for v in value)
    if isinstance(value, dict):
        if set(value) == {"x", "y"}:
            return (value["x"], value["y"])
        return json.dumps(value, ensure_ascii=False)
    return value


def _parse_arity(raw: str) -> tuple[int | None, int | None]:
    """'4 to 5,' -> (4, 5); '2,' -> (2, 2). Anything else -> (None, None)."""
    text = (raw or "").strip().strip(",").strip()
    if not text:
        return None, None
    if " to " in text:
        low, high = text.split(" to ", 1)
        try:
            return int(low.strip()), int(high.strip())
        except ValueError:
            return None, None
    try:
        value = int(text)
    except ValueError:
        return None, None
    return value, value


#: Tools resolve every relative path against this directory - the session
#: workspace - never against the process cwd, which for the MCP server is the
#: profile directory. Writing output into an unexpected folder is worse than
#: failing, so the resolution is reported back to the caller.
WORKDIR = os.path.abspath(os.environ.get("TRANSCAD_WORKDIR") or os.getcwd())
OUTPUT_KINDS = (".png", ".bmp", ".jpg", ".jpeg", ".gif", ".tif", ".tiff", ".map", ".json")


def resolve_path(value: str, *, kind: str = "file") -> tuple[str, dict[str, Any]]:
    """Make a path absolute inside WORKDIR and report where it really points."""
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("path must not be empty")
    expanded = os.path.expandvars(os.path.expanduser(raw))
    if os.path.isabs(expanded):
        resolved = os.path.normpath(expanded)
        outside = not _is_within(resolved, WORKDIR)
    else:
        resolved = os.path.normpath(os.path.join(WORKDIR, expanded))
        outside = False
    info: dict[str, Any] = {
        "requested": raw,
        "resolved": resolved,
        "base": WORKDIR,
    }
    if resolved != expanded or not os.path.isabs(raw):
        info["rebased_from_cwd"] = True
    if outside:
        info["outside_workdir"] = True
        info["warning"] = (
            f"path resolves outside the work directory ({WORKDIR}); "
            "the file will be written where the absolute path points"
        )
    if kind == "out":
        parent = os.path.dirname(resolved) or WORKDIR
        os.makedirs(parent, exist_ok=True)
        info["directory_created"] = True
    return resolved, info


def _is_within(path: str, root: str) -> bool:
    try:
        path_l = os.path.normcase(os.path.abspath(path))
        root_l = os.path.normcase(os.path.abspath(root))
        return os.path.commonpath([path_l, root_l]) == root_l
    except (ValueError, OSError):
        return False



DRIVER = Driver()


# ---------------------------------------------------------------------------
# Image verification
# ---------------------------------------------------------------------------


def image_stats(path: str, max_colors: int = 2_000_000) -> dict[str, Any]:
    if not os.path.exists(path):
        return {"ok": False, "error": f"no such file: {path}"}
    size = os.path.getsize(path)
    out: dict[str, Any] = {"ok": True, "path": path, "bytes": size}
    if Image is None:
        out["note"] = "Pillow is unavailable; only file size was checked"
        return out
    try:
        with Image.open(path) as raw:
            im = raw.convert("RGB")
            out["width"], out["height"] = im.size
            colors = im.getcolors(maxcolors=max_colors)
            if colors is None:
                out["distinct_colors"] = f">{max_colors}"
                out["blank_ratio"] = None
            else:
                total = im.size[0] * im.size[1]
                top = max(colors)[0]
                out["distinct_colors"] = len(colors)
                out["blank_ratio"] = round(top / total, 4) if total else None
                out["dominant_color"] = max(colors)[1]
            # A coarse mean, computed from raw bytes: enough to tell "white page"
            # from "a map was drawn", and stable across Pillow versions.
            raw = im.resize((64, 64)).tobytes()
            count = max(1, len(raw) // 3)
            out["mean_rgb"] = [round(sum(raw[i::3]) / count, 2) for i in range(3)]
    except Exception as exc:
        out["ok"] = False
        out["error"] = f"could not decode image: {exc}"
    return out


def image_diff(a: str, b: str) -> dict[str, Any]:
    if Image is None:
        return {"ok": False, "error": "Pillow is unavailable"}
    if not (os.path.exists(a) and os.path.exists(b)):
        return {"ok": False, "error": "both images must exist"}
    try:
        with Image.open(a) as ra, Image.open(b) as rb:
            pa = ra.convert("RGB").resize((320, 240)).tobytes()
            pb = rb.convert("RGB").resize((320, 240)).tobytes()
    except Exception as exc:
        return {"ok": False, "error": f"could not decode: {exc}"}
    # Compare whole pixels: one differing sample in any channel counts the pixel.
    changed = sum(1 for i in range(0, len(pa), 3) if pa[i:i + 3] != pb[i:i + 3])
    total = max(1, len(pa) // 3)
    return {"ok": True, "changed_pixels": changed, "changed_ratio": round(changed / total, 4)}


def verify(path: str, expect: dict[str, Any], previous: str | None = None) -> dict[str, Any]:
    """Check an artifact against an expectation block from a plan step."""
    checks: list[dict[str, Any]] = []
    image_exts = (".bmp", ".png", ".jpg", ".jpeg", ".gif", ".tif", ".tiff")
    if path and os.path.exists(path):
        stats = image_stats(path) if path.lower().endswith(image_exts) else {"ok": True, "path": path}
        # Byte size is meaningful for every artifact, image or not: a saved .map
        # that verification never measured would pass a min_bytes check by luck.
        stats["bytes"] = os.path.getsize(path)
    else:
        stats = {"ok": False, "path": path, "bytes": 0}

    def check(name: str, passed: bool, detail: Any = None) -> None:
        checks.append({"check": name, "ok": bool(passed), "detail": detail})

    if "file_exists" in expect:
        check("file_exists", os.path.exists(path or ""), path)
    if "min_bytes" in expect:
        check("min_bytes", (stats.get("bytes") or 0) >= expect["min_bytes"], stats.get("bytes"))
    if "min_colors" in expect:
        value = stats.get("distinct_colors")
        check("min_colors", isinstance(value, int) and value >= expect["min_colors"], value)
    if "non_blank_ratio" in expect and stats.get("blank_ratio") is not None:
        check(
            "non_blank_ratio",
            (1 - stats["blank_ratio"]) >= expect["non_blank_ratio"],
            round(1 - stats["blank_ratio"], 4),
        )
    if "min_size" in expect:
        # TransCAD sizes a map window to the client area, which can land one or
        # two pixels under the requested frame; the tolerance is stated here so a
        # plan does not fail on a rounding difference.
        w, h = stats.get("width", 0), stats.get("height", 0)
        want_w, want_h = expect["min_size"]
        check("min_size", w >= want_w - 2 and h >= want_h - 2, [w, h])
    if expect.get("changed") and previous:
        diff = image_diff(previous, path)
        check("changed", diff.get("changed_ratio", 0) > 0, diff)
        stats["diff_vs_previous"] = diff
    return {"ok": all(c["ok"] for c in checks) if checks else True, "checks": checks, "stats": stats}


ARTIFACT_CHECKS = ("file_exists", "min_bytes", "min_colors", "non_blank_ratio", "min_size", "changed")


def verify_step(result: dict[str, Any], expect: dict[str, Any], previous: str | None = None) -> dict[str, Any]:
    """Validate one plan step against its expectation block.

    The block is a contract: an unknown key is a failed check, not something to
    skip, because a typo in a plan would otherwise read as a pass. Steps that
    only touch session state declare {"ok": true} and are not forced to produce
    a file.
    """
    result = result if isinstance(result, dict) else {"ok": False}
    artifact = (
        result.get("path")
        or result.get("image")
        or result.get("out")
        or result.get("matrix")
        or result.get("geojson")
    )
    checks: list[dict[str, Any]] = []
    stats: dict[str, Any] = {}

    if "ok" in expect:
        checks.append(
            {"check": "ok", "ok": bool(result.get("ok")) == bool(expect["ok"]), "detail": result.get("ok")}
        )
    for key in [k for k in expect if k not in ARTIFACT_CHECKS and k != "ok"]:
        checks.append(
            {
                "check": f"expect_key:{key}",
                "ok": False,
                "detail": "unsupported expectation key; supported: ok, " + ", ".join(ARTIFACT_CHECKS),
            }
        )

    wanted = {k: expect[k] for k in expect if k in ARTIFACT_CHECKS}
    if wanted:
        if artifact:
            inner = verify(artifact, wanted, previous)
            checks.extend(inner["checks"])
            stats = inner.get("stats", {})
        else:
            checks.append(
                {
                    "check": "artifact",
                    "ok": False,
                    "detail": "expectation asks about a file, but the step produced no path",
                }
            )
    return {
        "ok": all(c["ok"] for c in checks) if checks else True,
        "checks": checks,
        "stats": stats,
        "artifact": artifact,
    }


# ---------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------


def _require(value: Any, name: str) -> Any:
    if value in (None, ""):
        raise GisdkError(name, f"missing required argument: {name}")
    return value


def _process_privilege() -> dict[str, Any]:
    """Report current Windows user and UAC elevation for COM integrity diagnostics."""
    elevated = None
    try:
        elevated = bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        elevated = None
    return {
        "user": os.environ.get("USERNAME") or os.environ.get("USER") or "",
        "elevated": elevated,
        "integrity_note": (
            "COM requires the agent host and tcw.exe to run as the same Windows user "
            "and UAC integrity level (both standard or both administrator)."
        ),
    }


def tool_status(args: dict[str, Any]) -> dict[str, Any]:
    priv = _process_privilege()
    out: dict[str, Any] = {
        "server_version": VERSION,
        "discovery_mode": _discovery_mode(),
        "privilege": priv,
        "com": {
            "pywin32": win32 is not None,
            "pillow": Image is not None,
            "python": sys.version.split()[0],
            "error": _COM_IMPORT_ERROR or None,
        },
        "connected": DRIVER.connected,
        "prog_id": DRIVER._prog_id,
        "calls": DRIVER.calls,
    }
    try:
        program = DRIVER.call("GetProgram")
        out["program"] = {
            "executable": program[0] if isinstance(program, tuple) else program,
            "product": program[1] if isinstance(program, tuple) and len(program) > 1 else None,
            "edition": program[2] if isinstance(program, tuple) and len(program) > 2 else None,
            "build": program[3] if isinstance(program, tuple) and len(program) > 3 else None,
            "version": program[4] if isinstance(program, tuple) and len(program) > 4 else None,
        }
        out["connected"] = True
        out["prog_id"] = DRIVER._prog_id
    except GisdkError as exc:
        err = exc.as_dict()
        err["uac_hint"] = (
            "If TransCAD is already running, check that both this host and tcw.exe "
            f"run at the same elevation level (current elevated={priv['elevated']})."
        )
        out["program"] = err
    ok, layers = DRIVER.try_call("GetLayerNames")
    out["current_layers"] = list(layers) if ok and layers else []
    live, names = DRIVER.try_call("GetMapNames")
    # An empty tuple is a real answer ("no map window is open"), not a failure:
    # only a rejected call falls back to the list this process remembers.
    if live:
        out["maps"] = [str(n) for n in names] if isinstance(names, (list, tuple)) else []
        out["maps_source"] = "GetMapNames"
    else:
        out["maps"] = list(DRIVER.maps)
        out["maps_source"] = "tracked"
        out["maps_error"] = names.as_dict()
    out["search_path"] = DRIVER.search_path
    out["units"] = DRIVER.units
    out["workdir"] = WORKDIR
    return out


def _cleanup_transcad_temp() -> int:
    """Clean %LOCALAPPDATA%\\Temp\\TransCAD\\~* temp artifacts left by tcw.exe."""
    local_app = os.environ.get("LOCALAPPDATA")
    if not local_app:
        return 0
    tdir = os.path.join(local_app, "Temp", "TransCAD")
    if not os.path.isdir(tdir):
        return 0
    removed = 0
    for entry in glob.glob(os.path.join(tdir, "~*")):
        try:
            if os.path.isdir(entry):
                shutil.rmtree(entry, ignore_errors=True)
            else:
                os.remove(entry)
            removed += 1
        except OSError:
            pass
    return removed


def _validate_network_spec(spec_path: str) -> dict[str, Any]:
    """Pre-flight topology and physical invariant check for network JSON / GeoJSON."""
    try:
        with open(spec_path, "r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except Exception as exc:
        return {"ok": False, "errors": [f"cannot parse JSON: {exc}"]}
    if not isinstance(data, dict):
        return {"ok": False, "errors": ["network JSON root must be an object"]}
    errors: list[str] = []
    if data.get("type") in ("FeatureCollection", "Feature"):
        feats = data.get("features") or [] if data.get("type") == "FeatureCollection" else [data]
        if not feats:
            errors.append("GeoJSON contains no features")
        for idx, feat in enumerate(feats[:2000], start=1):
            props = (feat or {}).get("properties") or {}
            for k in ("capacity", "cap", "speed", "volume", "flow"):
                for pk, pv in props.items():
                    if str(pk).lower() == k and pv not in (None, ""):
                        try:
                            if float(pv) < 0:
                                errors.append(f"feature {idx}: negative {pk}={pv}")
                        except (TypeError, ValueError):
                            pass
    elif "links" in data:
        nodes = {str(k): v for k, v in (data.get("nodes") or {}).items()}
        links = data.get("links") or []
        if not links:
            errors.append("network spec contains no links")
        for nk, nv in nodes.items():
            if not isinstance(nv, (list, tuple)) or len(nv) < 2:
                errors.append(f"node {nk!r}: invalid coordinate")
                continue
            try:
                x, y = float(nv[0]), float(nv[1])
                if not (abs(x) <= 180.0 and abs(y) <= 90.0):
                    errors.append(f"node {nk!r}: coordinate ({x}, {y}) outside WGS84/GCJ02 degree bounds")
            except (TypeError, ValueError):
                errors.append(f"node {nk!r}: non-numeric coordinate")
        for idx, lk in enumerate(links, start=1):
            u, v = str(lk.get("from", "")), str(lk.get("to", ""))
            if u not in nodes:
                errors.append(f"link {lk.get('id', idx)}: references unknown from-node {u!r}")
            if v not in nodes:
                errors.append(f"link {lk.get('id', idx)}: references unknown to-node {v!r}")
            for field_name in ("capacity", "speed", "volume", "lanes"):
                val = lk.get(field_name)
                if val not in (None, ""):
                    try:
                        if float(val) < 0:
                            errors.append(f"link {lk.get('id', idx)}: negative {field_name}={val}")
                    except (TypeError, ValueError):
                        errors.append(f"link {lk.get('id', idx)}: non-numeric {field_name}={val!r}")
    return {"ok": len(errors) == 0, "error_count": len(errors), "errors": errors[:25]}


def tool_reset(args: dict[str, Any]) -> dict[str, Any]:
    DRIVER.reset()
    cleaned = _cleanup_transcad_temp() if args.get("clean_temp", True) is not False else 0
    return {
        "ok": True,
        "temp_cleaned": cleaned,
        "note": "COM reference released; next call reconnects",
    }


def tool_signature(args: dict[str, Any]) -> dict[str, Any]:
    return DRIVER.signature(_require(args.get("function"), "function"))


# Functions measured to take the whole TransCAD process down instead of answering.
# Calling them would kill the session and any unsaved map, so they are refused with an
# explanation rather than attempted.
CRASHY_FUNCTIONS = {
    "CreateFigure": "measured 2026-12-07: CreateLayout + CreateFigure + SaveLayout answers 0x80010105 (server busy) and wedges every later macro until tc_reset; draw with tc_draw_features / tc_style_overlay and label with tc_image_text instead.",
    "AddRecord": "measured 2026-12-07: the layer + field-pair shape reaches the database layer and answers 'dberr, 901' (workspace error), after which even tc_ping fails until TransCAD is restarted. Read with tc_layer_records; create features through ImportShapefile instead.",
    "AddRecords": "measured 2026-12-07: same workspace error (dberr, 901) as AddRecord; the instance has to be restarted afterwards.",
    "SaveLayoutToImage": (
        "crashed the TransCAD process on this build: the call never returned and every "
        "later call failed with 'RPC server unavailable' (0x800706BA). Save the drawing "
        "with tc_save_map and export it with tc_export_image instead."
    ),
}


def tool_call(args: dict[str, Any]) -> dict[str, Any]:
    function = _require(args.get("function"), "function")
    blocked = CRASHY_FUNCTIONS.get(function)
    if blocked:
        return fail(GisdkError(function, blocked, kind_override="engine_rejected"))
    call_args = args.get("args") or []
    if not isinstance(call_args, list):
        raise GisdkError(function, "args must be a JSON array")
    try:
        result = DRIVER.call(function, *call_args)
    except GisdkError as exc:
        return fail(exc)
    return {"ok": True, "function": function, "result": _jsonable(result)}


def _matrix_templates() -> list[str]:
    """Locate shipped ASSIGN.MTX templates dynamically without hardcoding a user profile."""
    candidates: list[str] = [os.path.join(WORKDIR, "ASSIGN.MTX")]
    home = os.path.expanduser("~")
    docs_caliper = os.path.join(home, "Documents", "Caliper")
    if os.path.isdir(docs_caliper):
        candidates.extend(sorted(glob.glob(os.path.join(docs_caliper, "**", "ASSIGN.MTX"), recursive=True)))
    exe = (DRIVER.program() or {}).get("executable") if DRIVER.connected else None
    if exe:
        prog_dir = os.path.dirname(str(exe))
        candidates.extend([
            os.path.join(prog_dir, "Tutorial", "ASSIGN.MTX"),
            os.path.join(prog_dir, "ASSIGN.MTX"),
        ])
    seen: list[str] = []
    for p in candidates:
        norm = os.path.normpath(p)
        if norm not in seen:
            seen.append(norm)
    return seen


def tool_matrix_create(args: dict[str, Any]) -> dict[str, Any]:
    """Create an .mtx by copying a template and filling the whole grid in one call.

    Measured 2026-12-09: CreateMatrix rejects its first argument in every shape, so a
    matrix cannot be born from nothing. A copy of a shipped matrix can be filled - the
    tc_matrix_fill macro writes the n x n block through a single Matrix Currency and
    answered [1, 36, 6] for a 6x6 OD table, values reading back identical. The ids must
    already exist in the template: they are labels, not positions.
    """
    ids = [str(v) for v in (args.get("ids") or [])]
    if not ids:
        raise GisdkError("tc_matrix_create",
                         'give ids, for example ["1","2","3"] - the matrix id grid',
                         kind_override="missing_required_argument")
    n = len(ids)
    out, out_info = resolve_path(str(args.get("out") or "matrix/matrix.mtx"), kind="out")
    template = args.get("template")
    if template:
        source, source_info = resolve_path(str(template), kind="in")
        if not os.path.exists(source):
            raise GisdkError("tc_matrix_create", "template not found: %s" % source,
                             kind_override="missing_file")
    else:
        source = next((p for p in _matrix_templates() if os.path.exists(p)), "")
        source_info = None
    if not source or not os.path.exists(source):
        raise GisdkError("tc_matrix_create",
                         "no matrix template found; pass template=<an existing .mtx>",
                         kind_override="missing_file")

    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    shutil.copyfile(source, out)

    fill = float(args.get("fill") or 0.0)
    values = args.get("values")
    if values is None:
        values = [fill] * (n * n)
    try:
        values = [float(v) for v in values]
    except (TypeError, ValueError):
        raise GisdkError("tc_matrix_create", "values must be numbers",
                         kind_override="wrong_argument_type")
    if len(values) < n * n:
        values = list(values) + [fill] * (n * n - len(values))
    values = list(values)[: n * n]

    db = ensure_macro_db()
    start_watchdog()
    before = len(DIALOG_LOG)
    result = DRIVER.macro("tc_matrix_fill", db, out, ids, values)
    payload: dict[str, Any] = {
        "ok": True,
        "matrix": out,
        "template": source,
        "ids": ids,
        "cells": n * n,
        "fill": fill,
        "engine": _jsonable(result),
        "path_info": out_info,
        "template_path_info": source_info,
        "note": ("the file is a copy of a shipped matrix; its cell ids come from that "
                 "template, and every requested id must already exist in it"),
    }
    if isinstance(result, (list, tuple)) and result and result[0] == 1 and len(result) > 1:
        payload["cells_written"] = _jsonable(result[1])
    with DIALOG_LOCK:
        dialogs = DIALOG_LOG[before:]
    if dialogs:
        payload["dialogs"] = dialogs
        payload["ok"] = False
        payload["hint"] = dialogs[-1]["text"][0].split("\n")[0]
    if payload["ok"]:
        check = ids[: min(2, n)]
        try:
            back = tool_matrix_values({"path": out, "rows": check, "columns": check})
            payload["readback"] = back.get("values")
            payload["readback_ok"] = back.get("ok")
        except GisdkError as exc:
            payload["readback_error"] = exc.message
    return payload


def tool_matrix_values(args: dict[str, Any]) -> dict[str, Any]:
    """Read a block of cells: rows x columns, both given as id arrays.

    Measured: GetMatrixValues(currency, rows, columns) wants BOTH arguments as arrays -
    a single row id as a String answers "Parameter 2 has wrong type ... Expected Array,
    found String". The result is a nested array, one inner array per row.
    """
    path, info = resolve_path(_require(args.get("path"), "path"))
    if not os.path.exists(path):
        raise GisdkError("tc_matrix_values", "matrix file not found: %s" % path, kind_override="missing_file")
    rows = args.get("rows")
    columns = args.get("columns")
    if not rows or not columns:
        raise GisdkError(
            "tc_matrix_values",
            "rows and columns must both be non-empty arrays of ids",
            kind_override="missing_required_argument",
        )
    rows = [str(r) for r in rows]
    columns = [str(c) for c in columns]
    db = ensure_macro_db()
    start_watchdog()
    before = len(DIALOG_LOG)
    result = DRIVER.macro("tc_matrix_rows", db, os.path.abspath(path), rows, columns)
    payload: dict[str, Any] = {
        "ok": True,
        "matrix": os.path.abspath(path),
        "rows": rows,
        "columns": columns,
        "path_info": info,
        "ui_database": db,
    }
    if isinstance(result, (list, tuple)) and result:
        if result[0] == 1 and len(result) == 2:
            payload["values"] = _jsonable(result[1])
        else:
            payload["ok"] = False
            payload["kind"] = "engine_rejected"
            payload["hint"] = "one of the ids is not in this matrix; ids are labels, not positions"
    with DIALOG_LOCK:
        dialogs = DIALOG_LOG[before:]
    if dialogs:
        payload["dialogs"] = dialogs
        payload["ok"] = False
        payload["hint"] = dialogs[-1]["text"][0].split("\n")[0]
    return payload

def tool_matrix_set(args: dict[str, Any]) -> dict[str, Any]:
    """Write one cell of a .mtx matrix and read it back.

    Measured: the currency object is writable. SetMatrixValue(currency, row, column,
    value) changes the cell, and a later GetMatrixValue on a freshly opened matrix
    returns the new value, so the write reaches the matrix itself. There is no SaveMatrix
    in this build, which does not matter while the engine keeps the file authoritative.
    """
    path, info = resolve_path(_require(args.get("path"), "path"))
    if not os.path.exists(path):
        raise GisdkError("tc_matrix_set", "matrix file not found: %s" % path, kind_override="missing_file")
    row = args.get("row")
    column = args.get("column")
    value = args.get("value")
    if row is None or column is None or value is None:
        raise GisdkError(
            "tc_matrix_set",
            "row, column and value are required",
            kind_override="missing_required_argument",
        )
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        raise GisdkError(
            "tc_matrix_set",
            "value must be a number, got %r" % (value,),
            kind_override="wrong_argument_type",
        )
    db = ensure_macro_db()
    start_watchdog()
    before = len(DIALOG_LOG)
    result = DRIVER.macro("tc_matrix_write", db, os.path.abspath(path), str(row), str(column), numeric)
    payload: dict[str, Any] = {
        "ok": True,
        "matrix": os.path.abspath(path),
        "row": str(row),
        "column": str(column),
        "value": numeric,
        "path_info": info,
        "ui_database": db,
    }
    if isinstance(result, (list, tuple)) and result:
        payload["macro"] = _jsonable(list(result))
        if result[0] == 1 and len(result) == 3:
            payload["previous"] = _jsonable(result[1])
            payload["now"] = _jsonable(result[2])
        else:
            payload["ok"] = False
            payload["kind"] = "engine_rejected"
            payload["hint"] = "the row or column id is not in this matrix; ids are labels, not positions"
    with DIALOG_LOCK:
        dialogs = DIALOG_LOG[before:]
    if dialogs:
        payload["dialogs"] = dialogs
        payload["ok"] = False
        payload["hint"] = dialogs[-1]["text"][0].split("\n")[0]
    return payload


def _jsonable(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    try:
        return repr(value)
    except Exception:
        return "<unrepresentable>"


def _hint_for(exc: GisdkError) -> str | None:
    """Kept as the single accessor for the classified hint."""
    return exc.hint


def fail(error: Any, **extra: Any) -> dict[str, Any]:
    """One failure shape for every tool.

    Several engineering failures carried `kind` at the top level while engine
    failures nested it under `error`, which forces a caller to branch on shape
    before it can branch on cause. Everything now lands flat: ok, kind, message,
    hint, function, arguments, code, plus whatever context the tool adds.
    """
    payload = error.as_dict() if isinstance(error, GisdkError) else dict(error or {})
    out: dict[str, Any] = {"ok": False}
    for key in ("kind", "message", "hint", "function", "code", "arguments"):
        if payload.get(key) is not None:
            out[key] = payload[key]
    out.update(extra)
    return out


def tool_run_macro(args: dict[str, Any]) -> dict[str, Any]:
    macro = _require(args.get("macro"), "macro")
    resource = args.get("resource")
    extra = args.get("args") or []
    app = DRIVER.connect()
    try:
        if resource:
            result = app.RunMacro(macro, resource, *[_marshal(a) for a in extra])
        else:
            result = app.RunMacro(macro, *[_marshal(a) for a in extra])
    except Exception as exc:
        message, code = _com_message(exc)
        return fail(GisdkError(macro, message, code))
    return {"ok": True, "macro": macro, "result": _jsonable(result)}


def tool_set_search_path(args: dict[str, Any]) -> dict[str, Any]:
    raw = args.get("paths")
    if isinstance(raw, list):
        path = ";".join(str(p) for p in raw if p)
    else:
        path = str(raw or "")
    path = _require(path, "paths")
    DRIVER.call("SetSearchPath", path)
    DRIVER.search_path = path
    return {"ok": True, "search_path": path}


def tool_set_units(args: dict[str, Any]) -> dict[str, Any]:
    units = _require(args.get("units"), "units")
    DRIVER.call("SetMapUnits", units)
    DRIVER.units = units
    return {"ok": True, "units": units}


MAP_EXTENSIONS = (".map",)

#: path (lowercased) -> the map window name TransCAD gave it. Opening the same
#: .map twice produces 'U.S. Counties:2', ':3' ... so a second open is avoided
#: unless the caller asks for it.
OPENED_PATHS: dict[str, str] = {}


def _live_maps() -> list[str] | None:
    ok, names = DRIVER.try_call("GetMapNames")
    if ok and isinstance(names, (list, tuple)):
        return [str(n) for n in names]
    return None


def tool_open_map(args: dict[str, Any]) -> dict[str, Any]:
    raw = _require(args.get("path"), "path")
    path, path_info = resolve_path(raw, kind="in")
    ext = os.path.splitext(path)[1].lower()
    if ext not in MAP_EXTENSIONS:
        return {
            "ok": False,
            "kind": "unsupported_file_type",
            "path": path,
            "message": f"OpenMap on this build opens .map files only; got '{ext or 'no extension'}'",
            "hint": (
                "OpenMap was measured to fail with 'OpenMap returned an error. (0)' for .shp, "
                ".dbd and .bin. Add a .dbd to an existing map with tc_add_layer, save it as a "
                ".map with tc_save_map, then open that."
            ),
            "path_info": path_info,
        }
    if not os.path.exists(path):
        # A bare file name resolves against the work directory, but callers who just
        # called tc_set_search_path reasonably expect the data directory to be searched
        # too. Look there before reporting the file missing, and say which path won.
        wanted = os.path.basename(path)
        for folder in [p.strip() for p in str(DRIVER.search_path or "").split(";") if p.strip()]:
            candidate = os.path.join(folder, wanted)
            if os.path.exists(candidate):
                path = candidate
                path_info = dict(path_info)
                path_info["resolved_from_search_path"] = folder
                path_info["resolved"] = candidate
                break
        else:
            return {
                "ok": False,
                "kind": "missing_file",
                "message": f"map file not found: {path}",
                "path": path,
                "path_info": path_info,
        }
    if args.get("search_path"):
        tool_set_search_path({"paths": args["search_path"]})
    if args.get("units"):
        tool_set_units({"units": args["units"]})
    if DRIVER.search_path:
        DRIVER.call("SetSearchPath", DRIVER.search_path)

    reuse = args.get("reuse")
    reuse = True if reuse is None else bool(reuse)
    if reuse:
        previous = OPENED_PATHS.get(path.lower())
        if previous:
            # The tracked map can outlive the window: after TransCAD restarts (or a
            # workspace error wedges the engine) the name is stale, and handing it back
            # makes every later SetLayer fail with "Cannot find view X".
            live = _live_maps()
            if live is not None:
                still_open = previous in live
            else:
                ok_probe, _ = DRIVER.try_call("GetMapLayers", previous, None)
                still_open = bool(ok_probe)
            if still_open:
                ok, layers = DRIVER.try_call("GetMapLayers", previous, None)
                return {
                    "ok": True,
                    "map": previous,
                    "view": f"Map|{previous}",
                    "reused": True,
                    "layer_count": len(layers[0]) if ok and isinstance(layers, tuple) and layers and isinstance(layers[0], tuple) else None,
                    "layers": _jsonable(layers[0]) if ok and isinstance(layers, tuple) and layers and isinstance(layers[0], tuple) else [],
                    "path": path,
                    "path_info": path_info,
                }
            OPENED_PATHS.pop(path.lower(), None)

    try:
        name = DRIVER.call("OpenMap", path, None)
    except GisdkError as exc:
        return fail(exc, path=path, path_info=path_info)
    name = str(name) if name is not None else os.path.splitext(os.path.basename(path))[0]
    OPENED_PATHS[path.lower()] = name
    if name not in DRIVER.maps:
        DRIVER.maps.append(name)
    ok, layers = DRIVER.try_call("GetMapLayers", name, None)
    return {
        "ok": True,
        "map": name,
        "view": f"Map|{name}",
        "reused": False,
        "layer_count": len(layers[0]) if ok and isinstance(layers, tuple) and layers and isinstance(layers[0], tuple) else None,
        "layers": _jsonable(layers[0]) if ok and isinstance(layers, tuple) and layers and isinstance(layers[0], tuple) else [],
        "path": path,
        "path_info": path_info,
    }


def tool_close_map(args: dict[str, Any]) -> dict[str, Any]:
    name = _require(args.get("map"), "map")
    try:
        DRIVER.call("CloseMap", name)
    except GisdkError as exc:
        return fail(exc)
    if name in DRIVER.maps:
        DRIVER.maps.remove(name)
    for key, value in list(OPENED_PATHS.items()):
        if value == name:
            OPENED_PATHS.pop(key, None)
    return {"ok": True, "closed": name}


def tool_close_all_maps(args: dict[str, Any]) -> dict[str, Any]:
    live = _live_maps()
    targets = live if live is not None else list(DRIVER.maps)
    closed: list[str] = []
    failed: list[dict[str, Any]] = []
    for name in targets:
        ok, result = DRIVER.try_call("CloseMap", name)
        if ok:
            closed.append(name)
        else:
            failed.append({"map": name, "error": result.as_dict()})
    OPENED_PATHS.clear()
    DRIVER.maps = []
    return {
        "ok": not failed,
        "closed": closed,
        "failed": failed,
        "open_after": _live_maps() or [],
    }


def tool_list_layers(args: dict[str, Any]) -> dict[str, Any]:
    name = args.get("map")
    if name:
        ok, layers = DRIVER.try_call("GetMapLayers", name, None)
        if not ok:
            return fail(layers)
        names = layers[0] if isinstance(layers, tuple) and layers else []
        return {"ok": True, "map": name, "layers": _jsonable(names)}
    ok, layers = DRIVER.try_call("GetLayerNames")
    if not ok:
        return fail(layers)
    return {"ok": True, "layers": _jsonable(layers)}


def tool_set_layer_visibility(args: dict[str, Any]) -> dict[str, Any]:
    """Show or hide one layer, and redraw so the change reaches the next export.

    Measured 2026-12-09 (NESOUTH.MAP, Highway layer): SetLayerVisibility(layer, "No")
    answers null and the export drops from 213 317 B / 3 145 colours to 92 737 B / 1 323
    colours - but only after RedrawMap. Without the redraw the export is byte-identical,
    which is why this read as "the call does nothing". The second argument must be the
    string "No" or "Yes": integers answer "Parameter 2 has wrong type".
    """
    layer = _require(args.get("layer"), "layer")
    visible = args.get("visible")
    word = "Yes" if (visible is None or bool(visible)) else "No"
    map_name = args.get("map")
    result = DRIVER.call("SetLayerVisibility", layer, word)
    redrawn = False
    if map_name and args.get("redraw", True) is not False:
        DRIVER.call("RedrawMap", str(map_name))
        redrawn = True
    return {
        "ok": True,
        "layer": layer,
        "visible": word == "Yes",
        "argument": word,
        "engine": _jsonable(result),
        "redrawn": redrawn,
        "note": ("the picture only changes after a redraw; without one the next export is "
                 "byte-identical to the previous one. DropLayer exists but refuses every "
                 "second argument, so hiding is the way to get a clean figure"),
    }


def tool_layer_info(args: dict[str, Any]) -> dict[str, Any]:
    layer = _require(args.get("layer"), "layer")
    info = DRIVER.call("GetLayerInfo", layer)
    ok, fields = DRIVER.try_call("GetFields", layer, None)
    count_ok, count = DRIVER.try_call("GetRecordCount", layer, None)
    return {
        "ok": True,
        "layer": layer,
        "info": _jsonable(info),
        "fields": _jsonable(fields) if ok else None,
        "record_count": _jsonable(count) if count_ok else None,
    }


def tool_add_layer(args: dict[str, Any]) -> dict[str, Any]:
    """AddLayer(map, layer, geo_file, layer_in_file, None).

    Measured contract on this build: argument 3 must be a .dbd (a .bin answers
    'Unknown type: .BIN.', a .shp answers 'Unknown type: .shp.'), argument 4 is
    the name of a table *inside* that .dbd - not the layer name and not the file
    stem - and argument 5 must be null: true, false, 0, 1 and "yes" all answer
    'Parameter 5 has wrong type'.

    Which name argument 4 wants is written in the .des companion file, so it is
    read from there instead of guessed: an imported shapefile keeps its feature
    table as 'Line', and passing the file stem answers 'returned an error. (1)'.
    """
    name = _require(args.get("map"), "map")
    layer = _require(args.get("layer"), "layer")
    raw_source = _require(args.get("file"), "file")
    source, path_info = resolve_path(raw_source, kind="in")
    ext = os.path.splitext(source)[1].lower()
    if ext != ".dbd":
        return {
            "ok": False,
            "kind": "unsupported_file_type",
            "file": source,
            "message": f"AddLayer accepts .dbd only; got '{ext or 'no extension'}'",
            "hint": (
                "A .bin or .shp answers 'Unknown type'. Convert the source to .dbd "
                "(tc_import_shapefile, or TransCAD: File > Import) before adding it."
            ),
            "path_info": path_info,
        }
    if not os.path.exists(source):
        return {
            "ok": False,
            "kind": "missing_file",
            "message": f"geographic file not found: {source}",
            "file": source,
            "path_info": path_info,
        }
    layout = geofile_layout(source)
    explicit = args.get("layer_in_file")
    attempts = [str(explicit)] if explicit else list(layout["candidates"])
    failures: list[dict[str, Any]] = []
    added: Any = None
    used: str | None = None
    for candidate in attempts:
        try:
            added = DRIVER.call("AddLayer", name, layer, source, candidate, None)
        except GisdkError as exc:
            failures.append({"layer_in_file": candidate, "kind": exc.kind, "message": exc.message})
            if exc.kind == "engine_rejected" and not explicit:
                continue
            return fail(exc, file=source, tried=[f["layer_in_file"] for f in failures], path_info=path_info)
        used = candidate
        break
    if used is None:
        return {
            "ok": False,
            "kind": "engine_rejected",
            "file": source,
            "message": "AddLayer refused every table name found in the .dbd",
            "hint": "tc_geofile_info lists the names the descriptor advertises; pass the one that matches the feature table.",
            "tried": failures,
            "path_info": path_info,
        }
    ok, layers = DRIVER.try_call("GetMapLayers", name, None)
    names = layers[0] if ok and isinstance(layers, tuple) and layers and isinstance(layers[0], tuple) else ()
    actual = str(added) if added is not None else layer
    found = [str(n) for n in names]
    record_ok, records = DRIVER.try_call("GetRecordCount", actual, None)

    # Measured: for a .dbd that arrived through ImportShapefile the engine ignores
    # the requested layer name and reuses the table name inside the file, then
    # disambiguates a second mount as "name:2". The layer really is on the map, so
    # report both names instead of calling the add unconfirmed.
    result: dict[str, Any] = {
        "ok": True,
        "map": name,
        "layer": actual,
        "requested_layer": layer,
        "renamed_by_engine": actual != layer,
        "layers": _jsonable(names),
        "confirmed": actual in found or layer in found,
        "file": source,
        "layer_in_file": used,
        "layer_in_file_source": "explicit" if explicit else ".des feature table",
        "candidates_tried": [f["layer_in_file"] for f in failures] + [used],
        "locked": layout["locked"],
        "path_info": path_info,
    }
    if record_ok:
        result["record_count"] = records
        if records == 0:
            # Measured: a window made by tc_create_map carries no coordinate system,
            # and an imported .dbd carries none either, so the pair reads 0 records
            # and paints nothing. The same .dbd on a map that does have one (any
            # shipped .map) reads its rows normally.
            result["rendering"] = "empty"
            result["hint"] = (
                "the layer is registered but reads 0 records: this window has no "
                "coordinate system, and neither does a .dbd made by ImportShapefile. "
                "Open a base .map that has one (tc_open_map) and add the layer there, "
                "or mount it on a map that already draws data."
            )
        else:
            result["rendering"] = "ok"
    if actual != layer:
        result["rename_hint"] = f"tc_rename_layer(map='{name}', layer='{actual}', name='{layer}')"
    return result


def tool_geofile_info(args: dict[str, Any]) -> dict[str, Any]:
    """Read a .dbd's side files and descriptor instead of guessing its names."""
    raw = _require(args.get("file"), "file")
    path, path_info = resolve_path(raw, kind="in")
    info = geofile_layout(path)
    info["path_info"] = path_info
    if not info["exists"]:
        info.update({"ok": False, "kind": "missing_file", "message": f"geographic file not found: {path}"})
        return info
    info["ok"] = True
    ok, file_info = DRIVER.try_call("GetFileInfo", path)
    if ok:
        info["engine"] = _jsonable(file_info)
    return info


def tool_coord_distance(args: dict[str, Any]) -> dict[str, Any]:
    """Distance between two points, measured by the engine itself.

    Coord takes integers in 1e-7 degrees (Coord(37757563, -122437162) is
    37.757563, -122.437162), and GetDistance(Coord, Coord) returns a number in
    the current map units. This is the one geometry call that works without a
    view object, so it is the honest way to measure a link.
    """
    try:
        pairs = [
            (args.get("x1"), args.get("y1")),
            (args.get("x2"), args.get("y2")),
        ]
        coords = []
        for x, y in pairs:
            if x is None or y is None:
                return {"ok": False, "kind": "missing_required_argument", "message": "x1, y1, x2, y2 are all required"}
            coords.append(DRIVER.call("Coord", int(round(float(x))), int(round(float(y)))))
        distance = DRIVER.call("GetDistance", coords[0], coords[1])
    except GisdkError as exc:
        return fail(exc)
    except (TypeError, ValueError) as exc:
        return {"ok": False, "kind": "wrong_argument_type", "message": str(exc)}
    unit = args.get("unit") or DRIVER.units or None
    return {
        "ok": True,
        "distance": distance,
        "unit": unit,
        "points": [[int(round(float(args.get("x1")))), int(round(float(args.get("y1"))))], [int(round(float(args.get("x2")))), int(round(float(args.get("y2"))))]],
        "note": (
            "coordinates are integers in 1e-7 degrees; GetDistance returns raw coordinate "
            "units, so on lat/long data divide by 1e7 to get degrees. The unit label is "
            "echoed from the session and is not applied to the number."
        ),
    }


def tool_import_shapefile(args: dict[str, Any]) -> dict[str, Any]:
    """ImportShapefile(shp, out.dbd, null), then read back the names it created."""
    raw_shp = _require(args.get("shp"), "shp")
    raw_out = _require(args.get("dbd"), "dbd")
    shp, shp_info = resolve_path(raw_shp, kind="in")
    dbd, dbd_info = resolve_path(raw_out, kind="out")
    if not os.path.exists(shp):
        return {"ok": False, "kind": "missing_file", "message": f"shapefile not found: {shp}", "path_info": shp_info}
    os.makedirs(os.path.dirname(dbd) or ".", exist_ok=True)
    try:
        DRIVER.call("ImportShapefile", shp, dbd, None)
    except GisdkError as exc:
        return fail(exc, shp=shp, dbd=dbd)
    layout = geofile_layout(dbd)
    produced = [n for n in layout["side_files"]]
    return {
        "ok": True,
        "shp": shp,
        "dbd": dbd,
        "files_written": produced,
        "names": layout["names"],
        "layer_in_file": layout["layer_in_file"],
        "next": {
            "tool": "tc_add_layer",
            "args": {"map": "<map name>", "layer": "<new layer name>", "file": dbd, "layer_in_file": layout["layer_in_file"]},
        },
        "hint": (
            "AddLayer's 4th argument is the feature table name from the .des, not the layer "
            "name and not the file stem; tc_add_layer now resolves it automatically."
        ),
        # Measured on both a generated shapefile (10 .dbf columns) and the shipped
        # Roads.shp: the imported layer exposes ID, Length and Dir only, and the third
        # argument that might ask for more ("Attributes", 1, true) answers
        # 'Parameter 3 has wrong type'. AddRecords is the only writer of extra fields
        # and it is blocked here with 'dberr, 901'. So say this plainly instead of
        # letting a caller hunt for attributes that were never carried over.
        "attributes": {
            "kept": ["ID", "Length", "Dir"],
            "source_columns_dropped": True,
            "reason": (
                "ImportShapefile on this build keeps three columns of its own and does not "
                "copy the .dbf attributes; its third argument accepts only null, and "
                "AddRecords (the only writer of extra fields) fails with 'dberr, 901' and "
                "leaves the session needing a restart"
            ),
        },
        "path_info": dbd_info,
    }


def tool_draw_network(args: dict[str, Any]) -> dict[str, Any]:
    """Compile a JSON network into shapefiles, import them, and stack them on a map.

    TransCAD's COM surface has no geometry writer: CreateMap needs a native Scope
    this bridge cannot build, and there is no CreateLine / AddFeature to call. So
    drawing from code happens the way a real project does it - the geometry is
    authored as a shapefile first, then imported and added as a layer. This tool
    is that whole pipeline: scripts/make_routes.py compiles the spec,
    ImportShapefile converts each file set, AddLayer stacks the result.

    Args:
        spec: network JSON - {"nodes": {id: [lon, lat]}, "links": [...]}.
        out: output .shp path (or a directory); defaults to routes/<spec>.shp.
        split_by: record attribute to split into one file set per value, so each
            class can be styled separately ("klass" by default, "" for one file).
        map: optional map name to stack the layers onto.
        layer_prefix: prefix for the layer names created on that map.
        dbd_dir: where the imported .dbd files go (default: next to the .shp).
    """
    raw_spec = _require(args.get("spec"), "spec")
    spec, spec_info = resolve_path(raw_spec, kind="in")
    if not os.path.exists(spec):
        return {
            "ok": False,
            "kind": "missing_file",
            "message": f"network spec not found: {spec}",
            "path_info": spec_info,
        }
    if not args.get("allow_scaled"):
        inv = _validate_network_spec(spec)
        if not inv["ok"]:
            return {
                "ok": False,
                "kind": "invalid_network",
                "message": "; ".join(inv["errors"][:5]),
                "errors": inv["errors"],
                "path_info": spec_info,
            }
    stem_name = os.path.splitext(os.path.basename(spec))[0]
    raw_out = str(args.get("out") or os.path.join("routes", stem_name + ".shp"))
    out, out_info = resolve_path(raw_out, kind="out")
    if not os.path.splitext(out)[1]:
        out = os.path.join(out, stem_name + ".shp")
    split_by = args.get("split_by", "klass")
    cmd = [sys.executable, GENERATOR, spec, "-o", out]
    if split_by:
        cmd += ["--split-by", str(split_by)]
    if args.get("coord_scale") not in (None, ""):
        raw_scale = str(args["coord_scale"]).strip().lower()
        if raw_scale not in ("auto", "1", "1.0"):
            try:
                scale_val = float(raw_scale)
            except ValueError:
                scale_val = 0.0
            if scale_val >= 1e5 and not args.get("allow_scaled"):
                return {
                    "ok": False,
                    "kind": "wrong_argument_type",
                    "message": f"refused coord_scale={raw_scale}: scaling degrees by >=1e5 yields 1e9-scale coordinates that import as 0 records and crash SaveMapToImage (-2147417851)",
                    "hint": "omit coord_scale (default writes degrees unchanged), or pass allow_scaled=true only if you intentionally target a non-degree grid",
                }
        cmd += ["--coord-scale", str(args["coord_scale"])]
    if not os.path.exists(GENERATOR):
        return {"ok": False, "kind": "missing_file", "message": f"generator not found: {GENERATOR}"}
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    except OSError as exc:
        return {"ok": False, "kind": "generator_failed", "message": str(exc), "command": cmd}
    if proc.returncode != 0:
        return {
            "ok": False,
            "kind": "generator_failed",
            "message": (proc.stderr or proc.stdout or "").strip()[-800:],
            "command": cmd,
        }
    try:
        report = json.loads((proc.stdout or "").strip().splitlines()[-1])
    except (IndexError, ValueError):
        return {
            "ok": False,
            "kind": "generator_failed",
            "message": "the generator printed no JSON report",
            "stdout": (proc.stdout or "")[:400],
        }
    groups = report.get("groups") or {"(all)": report.get("files") or []}
    map_name = args.get("map")
    prefix = str(args.get("layer_prefix") or "")
    dbd_root = ""
    if args.get("dbd_dir"):
        dbd_root, _ = resolve_path(str(args["dbd_dir"]), kind="out")
    drawn: list[dict[str, Any]] = []
    for key, files in groups.items():
        shp = next((f for f in files if str(f).lower().endswith(".shp")), None)
        if not shp:
            continue
        shp_stem = os.path.splitext(shp)[0]
        dbd = os.path.join(dbd_root or os.path.dirname(shp_stem), os.path.basename(shp_stem) + ".dbd")
        imported = tool_import_shapefile({"shp": shp, "dbd": dbd})
        entry: dict[str, Any] = {"group": key, "shp": shp, "dbd": dbd, "import": imported}
        if imported.get("ok") and map_name:
            layer = prefix + str(key)
            entry["layer"] = layer
            entry["add_layer"] = tool_add_layer(
                {
                    "map": map_name,
                    "layer": layer,
                    "file": dbd,
                    "layer_in_file": imported.get("layer_in_file"),
                }
            )
        drawn.append(entry)
    ok = bool(drawn) and all(
        entry["import"].get("ok") and (not map_name or entry.get("add_layer", {}).get("ok"))
        for entry in drawn
    )
    added_layers = [str(e.get("layer")) for e in drawn if e.get("add_layer", {}).get("ok")]
    framed = _maybe_frame(map_name, added_layers, args)
    return {
        "ok": ok,
        "spec": spec,
        "links": report.get("links"),
        "out": out,
        "map": map_name,
        "coordinate_scale": report.get("coord_factor", args.get("coord_scale") or 1.0),
        "drawn": drawn,
        "framed": framed,
        "note": (
            "Geometry is authored as a shapefile, imported to .dbd and stacked as a layer: "
            "this build exposes no direct drawing primitive (CreateMap needs a native Scope, "
            "and there is no CreateLine/AddFeature). "
            "Coordinates are written unchanged (whole degrees); a 1e7 factor makes "
            "ImportShapefile keep 0 records."
        ),
        "path_info": out_info,
    }


def _run_py_script(script: str, argv: list[str], timeout: int = 240) -> tuple[dict[str, Any] | None, str | None]:
    """Run one of the bundled helpers and return its JSON report, or an error string.

    The helpers do the file work; this server never writes geometry itself. Keeping the split
    explicit means a broken writer reports its own traceback instead of a COM error.
    """
    if not os.path.exists(script):
        return None, f"helper script not found: {script}"
    cmd = [sys.executable, script] + argv
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, f"{os.path.basename(script)} did not finish within {timeout}s"
    except OSError as exc:
        return None, str(exc)
    if proc.returncode != 0:
        return None, (proc.stderr or proc.stdout or "").strip()[-700:]
    try:
        return json.loads((proc.stdout or "").strip().splitlines()[-1]), None
    except (IndexError, ValueError):
        return None, f"{os.path.basename(script)} printed no JSON report: {(proc.stdout or '')[:300]}"


def tool_raster_to_lines(args: dict[str, Any]) -> dict[str, Any]:
    """Trace road centrelines out of a screenshot or map tile.

    This is the "draw over an image the user brought" path: a raster is masked by colour,
    closed so road casings fuse, thinned to one-pixel centre lines, cut into polylines at
    junctions and simplified. Coordinates come from the mosaic JSON written by the tile fetcher,
    so the result is already georeferenced.
    """
    image, image_info = resolve_path(_require(args.get("image"), "image"), kind="in")
    if not os.path.exists(image):
        return {"ok": False, "kind": "missing_file", "message": f"image not found: {image}", "path_info": image_info}
    out, out_info = resolve_path(str(args.get("out") or "draw/lines.json"), kind="out")
    argv = ["--image", image, "--out", out]
    if args.get("geo"):
        geo, _ = resolve_path(str(args["geo"]), kind="in")
        if not os.path.exists(geo):
            return {"ok": False, "kind": "missing_file", "message": f"mosaic JSON not found: {geo}"}
        argv += ["--geo", geo]
    argv += ["--mask", str(args.get("mask") or "roads")]
    argv += ["--close", str(int(args.get("close", 2)))]
    argv += ["--epsilon", str(float(args.get("epsilon", 1.5)))]
    report, error = _run_py_script(RASTER_TO_LINES, argv)
    if error:
        return {"ok": False, "kind": "generator_failed", "message": error, "path_info": out_info}
    return dict(report, ok=True, path_info=out_info)


def tool_fetch_tiles(args: dict[str, Any]) -> dict[str, Any]:
    """Fetch and stitch map tiles into a georeferenced mosaic.

    This is the "bring the imagery in" step: it writes the PNG the user then draws on, plus a JSON
    that records the bounds and the pixel size. That JSON is the georeference - every later step
    (tc_geo_pixels, tc_raster_to_lines, tc_make_taz) reads it instead of asking for control points.
    """
    lon = args.get("lon")
    lat = args.get("lat")
    if lon is None or lat is None:
        return fail({"kind": "missing_required_argument", "message": "give lon and lat (GCJ-02; see tc_place_resolve)"})
    out, out_info = resolve_path(str(args.get("out") or "tiles/area.png"), kind="out")
    argv = [f"--lon={float(lon)}", f"--lat={float(lat)}",
            "--zoom", str(int(args.get("zoom") or 16)),
            "--grid", str(int(args.get("grid") or 5)),
            "--provider", str(args.get("provider") or "amap"),
            "--out", out]
    report, error = _run_py_script(FETCH_TILES, argv, timeout=300)
    if error:
        return fail({"kind": "generator_failed", "message": error, "path_info": out_info})
    payload = dict(report, ok=True, path=out, path_info=out_info)
    if os.path.exists(out):
        payload["stats"] = image_stats(out)
    return payload

def tool_calibrate_image(args: dict[str, Any]) -> dict[str, Any]:
    """Georeference an image the user brought: a screenshot, a scan, a photo of a plan.

    The tile fetcher already produces the JSON every later step reads; this makes the same JSON for
    an arbitrary picture, either from its four edges or from two or more control points. That is what
    lets tracing, zones and analysis run on the user's own material instead of only on tiles.
    """
    image = args.get("image")
    if not image:
        return fail({"kind": "missing_required_argument", "message": "give image (png/jpg path)"})
    path, path_info = resolve_path(str(image), kind="in")
    if not os.path.isfile(path):
        return fail({"kind": "missing_file", "message": f"image not found: {path}", "path_info": path_info})
    bounds = args.get("bounds")
    pixels = args.get("pixels") or []
    if not bounds and len(pixels) < 2:
        return fail({"kind": "missing_required_argument",
                     "message": "give bounds='west,south,east,north', or at least two pixels [{lon,lat,px,py}]"})
    if args.get("out"):
        out, out_info = resolve_path(str(args["out"]), kind="out")
    else:
        out, out_info = os.path.splitext(path)[0] + ".json", path_info
    argv = [path, "-o", out]
    if bounds:
        argv += [f"--bounds={bounds}"]
    for point in pixels:
        try:
            argv += [f"--pixel={float(point['lon'])},{float(point['lat'])},{float(point['px'])},{float(point['py'])}"]
        except (KeyError, TypeError, ValueError):
            return fail({"kind": "wrong_argument_type",
                         "message": "each pixel control point needs lon, lat, px, py numbers"})
    if args.get("provider"):
        argv += ["--provider", str(args["provider"])]
    if args.get("source"):
        argv += ["--source", str(args["source"])]
    report, error = _run_py_script(CALIBRATE_IMAGE, argv, timeout=120)
    if error:
        return fail({"kind": "generator_failed", "message": error, "path_info": out_info})
    return dict(report, ok=True, path_info=out_info)


def tool_place_resolve(args: dict[str, Any]) -> dict[str, Any]:
    """Turn what a browser session can hand over into coordinates the tile fetcher accepts.

    Two inputs work, because those are what a search page actually exposes: the address bar URL
    (Baidu keeps the view centre as BD-09 Mercator in `@x,y,z`, Amap keeps `lnglat=lng,lat`), or
    an explicit `lng,lat`. Everything is reported in GCJ-02 (Amap tiles), WGS-84 (GPS/OSM) and
    BD-09 (Baidu), because mixing them shifts a study area by hundreds of metres.
    """
    url = args.get("url")
    lonlat = args.get("lonlat")
    query = args.get("query")
    if not url and not lonlat and not query:
        return fail({"kind": "missing_required_argument",
                     "message": "give query (place name), a url (browser address bar) or lonlat='lng,lat'"})
    argv: list[str] = []
    if query:
        argv += ["--query", str(query), "--limit", str(int(args.get("limit") or 5)),
                 "--pick", str(int(args.get("pick") or 0))]
    elif url:
        argv += ["--url", str(url)]
    else:
        argv += [f"--lonlat={lonlat}", "--datum", str(args.get("datum") or "gcj02")]
    if args.get("out"):
        out, out_info = resolve_path(str(args["out"]), kind="out")
        argv += ["-o", out]
    else:
        out_info = None
    report, error = _run_py_script(PLACE_RESOLVE, argv, timeout=60)
    if error:
        return fail({"kind": "generator_failed", "message": error})
    payload = dict(report, ok=True)
    if out_info:
        payload["path_info"] = out_info
    gcj = payload.get("gcj02")
    if gcj:
        payload["next"] = ("fetch_tiles.py --lon %s --lat %s --zoom 16 --grid 5 --out tiles/<name>.png"
                           % (round(gcj[0], 6), round(gcj[1], 6)))
    return payload


def tool_make_taz(args: dict[str, Any]) -> dict[str, Any]:
    """Cut hierarchical traffic analysis zones, interior centroids, compliant connectors, or run incremental edits.

    Supports:
    - Hierarchical block cutting via from_roads + boundary_classes (leaving minor roads inside zones),
      sliver auto-merge (min_area_km2), and oversized zone subdivision (max_area_km2).
    - Pole of Inaccessibility interior centroids with optional POI/building density weighting (poi_weights).
    - Compliant mid-link centroid connectors (connectors_k=1..4, avoid_classes) and perimeter External TAZs.
    - Incremental human-like edit primitives: edit='merge' | 'split' | 'rewire_connector' on <stem>.json.
    """
    argv: list[str] = []
    edit_action = str(args.get("edit") or "").strip().lower()

    if edit_action:
        if edit_action not in ("merge", "split", "rewire_connector"):
            return {"ok": False, "kind": "wrong_argument_type",
                    "message": f"edit must be merge, split, or rewire_connector; got {edit_action!r}"}
        raw_taz = _require(args.get("taz_json"), "taz_json")
        taz_json, taz_info = resolve_path(str(raw_taz), kind="in")
        if not os.path.exists(taz_json):
            return {"ok": False, "kind": "missing_file",
                    "message": f"TAZ state JSON not found: {taz_json}", "path_info": taz_info}
        argv += ["--edit", edit_action, "--taz-json", taz_json]
        default_out = os.path.splitext(taz_json)[0] + ".shp"
        out, out_info = resolve_path(str(args.get("out") or default_out), kind="out")
        argv += ["--out", out]
        if args.get("zone_ids") is not None:
            zids = args["zone_ids"]
            zids_str = ",".join(str(z) for z in zids) if isinstance(zids, (list, tuple)) else str(zids)
            argv += ["--zone-ids", zids_str]
        if args.get("zone_id") is not None:
            argv += ["--zone-id", str(int(args["zone_id"]))]
        if args.get("split_line") is not None:
            sl = args["split_line"]
            if isinstance(sl, (list, tuple)):
                sl_str = ";".join(f"{p[0]},{p[1]}" for p in sl)
            else:
                sl_str = str(sl)
            argv += [f"--split-line={sl_str}"]
        if args.get("target_point") is not None:
            tp = args["target_point"]
            tp_str = f"{tp[0]},{tp[1]}" if isinstance(tp, (list, tuple)) else str(tp)
            argv += [f"--target-point={tp_str}"]
        if args.get("target_link") is not None:
            argv += ["--target-link", str(args["target_link"])]
    else:
        zones_path = None
        from_roads = None
        if args.get("from_roads"):
            from_roads, _ = resolve_path(str(args["from_roads"]), kind="in")
            if not os.path.exists(from_roads):
                return fail({"kind": "missing_file",
                             "message": f"road network not found: {from_roads}"})
            argv += ["--from-roads", from_roads]
        if args.get("zones"):
            zones_path, _ = resolve_path(str(args["zones"]), kind="in")
            if not os.path.exists(zones_path):
                return fail({"kind": "missing_file", "message": f"zone polygons not found: {zones_path}"})
            argv += ["--zones", zones_path]
        if args.get("geo"):
            geo, _ = resolve_path(str(args["geo"]), kind="in")
            if not os.path.exists(geo):
                return {"ok": False, "kind": "missing_file", "message": f"mosaic JSON not found: {geo}"}
            argv += ["--geo", geo]
        elif args.get("bbox"):
            argv += [f"--bbox={args['bbox']}"]
        elif not zones_path and not from_roads:
            return {"ok": False, "kind": "missing_required_argument",
                    "message": "give from_roads (one zone per enclosed block), zones (GeoJSON "
                               "polygons), geo (mosaic JSON), bbox 'west,south,east,north', or edit + taz_json"}
        out, out_info = resolve_path(str(args.get("out") or "taz/taz.shp"), kind="out")
        argv += ["--out", out, "--rows", str(int(args.get("rows", 4))), "--cols", str(int(args.get("cols", 4)))]
        if args.get("gap") is not None:
            argv += ["--gap", str(float(args["gap"]))]

    # Shared options for both creation and incremental edit
    if args.get("roads"):
        roads, _ = resolve_path(str(args["roads"]), kind="in")
        if not os.path.exists(roads):
            return {"ok": False, "kind": "missing_file", "message": f"road network not found: {roads}"}
        argv += ["--roads", roads]
    if args.get("boundary_classes") is not None:
        bc = args["boundary_classes"]
        bc_str = ",".join(str(c) for c in bc) if isinstance(bc, (list, tuple)) else str(bc)
        if bc_str.strip():
            argv += ["--boundary-classes", bc_str]
    if args.get("min_area_km2") is not None:
        argv += ["--min-area-km2", str(float(args["min_area_km2"]))]
    if args.get("max_area_km2") is not None:
        argv += ["--max-area-km2", str(float(args["max_area_km2"]))]
    if args.get("barriers"):
        bar_p, _ = resolve_path(str(args["barriers"]), kind="in")
        if not os.path.exists(bar_p):
            return {"ok": False, "kind": "missing_file", "message": f"barriers GeoJSON not found: {bar_p}"}
        argv += ["--barriers", bar_p]
    if args.get("profile"):
        argv += ["--profile", str(args["profile"])]
    if args.get("scorer"):
        sc_raw = str(args["scorer"])
        sc_p = sc_raw if os.path.exists(sc_raw) else os.path.join(os.path.dirname(os.path.dirname(__file__)), sc_raw)
        if not os.path.exists(sc_p):
            sc_p, _ = resolve_path(sc_raw, kind="in")
        argv += ["--scorer", sc_p]
    if args.get("poi_weights"):
        poi_p, _ = resolve_path(str(args["poi_weights"]), kind="in")
        if not os.path.exists(poi_p):
            return {"ok": False, "kind": "missing_file", "message": f"POI weights file not found: {poi_p}"}
        argv += ["--poi-weights", poi_p]
    ck = args.get("connectors_k") if args.get("connectors_k") is not None else args.get("connectors_per_zone")
    if ck is not None:
        argv += ["--connectors-k", str(int(ck))]
    if args.get("avoid_classes") is not None:
        ac = args["avoid_classes"]
        ac_str = ",".join(str(c) for c in ac) if isinstance(ac, (list, tuple)) else str(ac)
        if ac_str.strip():
            argv += ["--avoid-classes", ac_str]
    if args.get("external_taz"):
        argv += ["--external-taz"]

    report, error = _run_py_script(MAKE_TAZ, argv)
    if error:
        return {"ok": False, "kind": "generator_failed", "message": error, "path_info": out_info}
    return dict(report, ok=True, path_info=out_info)


def _maybe_frame(map_name: str | None, layer_names: list[str], args: dict[str, Any]) -> dict[str, Any] | None:
    """Move the window onto the layer that was just added.

    Measured 2026-12-08: AddLayer leaves the window at the map's own scope, so exporting
    right after drawing returns the basemap and none of the new geometry - 12 records,
    rendering ok, and a byte-identical image. Framing the new layer is what puts it in the
    picture. Callers can pass ``frame: false`` to keep the original scope.
    """
    if not map_name or not layer_names or args.get("frame") is False:
        return None
    try:
        return tool_frame_layer({"layer": layer_names[-1]})
    except GisdkError as exc:
        return {"ok": False, "kind": exc.kind, "message": exc.message}


def tool_style_overlay(args: dict[str, Any]) -> dict[str, Any]:
    """Draw a thematic picture from the network's own attributes.

    Measured on this build: styling a layer is closed (SetLineStyle rejects every second
    argument, SetLineWidth answers 'returned an error. (1)'), and ImportShapefile keeps
    only ID/Length/Dir, so a layer carries neither a style nor the attributes to derive
    one. What remains is composition: the network JSON holds klass / lanes / volume /
    capacity, so width, colour and legend are painted onto an optional base image here.
    """
    network, network_info = resolve_path(_require(args.get("network"), "network"), kind="in")
    if not os.path.exists(network):
        return {"ok": False, "kind": "missing_file",
                "message": f"network JSON not found: {network}", "path_info": network_info}
    out, out_info = resolve_path(str(args.get("out") or "map/thematic.png"), kind="out")
    argv = ["--network", network, "--out", out,
            "--style", str(args.get("style") or "class"),
            "--line-width", str(int(args.get("line_width") or 3)),
            "--width", str(int(args.get("width") or 1400)),
            "--height", str(int(args.get("height") or 1000))]
    for key, flag in (("base", "--base"), ("geo", "--geo"), ("title", "--title")):
        if args.get(key):
            value, info = resolve_path(str(args[key]), kind="in") if key != "title" else (str(args[key]), None)
            if key != "title" and not os.path.exists(value):
                return {"ok": False, "kind": "missing_file",
                        "message": f"{key} not found: {value}", "path_info": info}
            argv += [flag, value]
    if args.get("bbox"):
        argv += [f"--bbox={args['bbox']}"]
    if args.get("nodes"):
        argv += ["--nodes"]
    report, error = _run_py_script(STYLE_OVERLAY, argv)
    if error:
        return {"ok": False, "kind": "generator_failed", "message": error, "path_info": out_info}
    payload = dict(report, ok=True, path=out, path_info=out_info)
    if os.path.exists(out):
        payload["stats"] = image_stats(out)
    return payload


def tool_draw_features(args: dict[str, Any]) -> dict[str, Any]:
    """Turn GeoJSON - coordinates the user typed or traced - into layers on a map.

    One shapefile per geometry family (point/line/area) because a shapefile cannot mix them, then
    each is imported and, when a map is given, stacked as its own layer. This is the closest thing
    to drawing that this build allows: there is no CreateLine/AddFeature to call.
    """
    source, source_info = resolve_path(_require(args.get("source"), "source"), kind="in")
    if not os.path.exists(source):
        return {"ok": False, "kind": "missing_file", "message": f"GeoJSON not found: {source}", "path_info": source_info}
    out, out_info = resolve_path(str(args.get("out") or "draw/features.shp"), kind="out")
    report, error = _run_py_script(GEOJSON_TO_SHP, [source, "--out", out])
    if error:
        return {"ok": False, "kind": "generator_failed", "message": error, "path_info": out_info}

    map_name = args.get("map")
    prefix = str(args.get("layer_prefix") or "")
    dbd_root = ""
    if args.get("dbd_dir"):
        dbd_root, _ = resolve_path(str(args["dbd_dir"]), kind="out")
    drawn: list[dict[str, Any]] = []
    for group, files in (report.get("files") or {}).items():
        shp = next((f for f in files if str(f).lower().endswith(".shp")), None)
        if not shp:
            continue
        stem = os.path.splitext(shp)[0]
        dbd = os.path.join(dbd_root or os.path.dirname(stem), os.path.basename(stem) + ".dbd")
        imported = tool_import_shapefile({"shp": shp, "dbd": dbd})
        entry: dict[str, Any] = {"family": group, "shp": shp, "dbd": dbd, "import": imported}
        if imported.get("ok") and map_name:
            layer = f"{prefix}{group}"
            entry["layer"] = layer
            entry["add_layer"] = tool_add_layer(
                {"map": map_name, "layer": layer, "file": dbd,
                 "layer_in_file": imported.get("layer_in_file")}
            )
        drawn.append(entry)
    ok = bool(drawn) and all(e["import"].get("ok") and (not map_name or e.get("add_layer", {}).get("ok"))
                             for e in drawn)
    added_layers = [str(e.get("layer")) for e in drawn if e.get("add_layer", {}).get("ok")]
    framed = _maybe_frame(map_name, added_layers, args)
    return {
        "ok": ok,
        "source": source,
        "out": out,
        "counts": report.get("counts"),
        "map": map_name,
        "drawn": drawn,
        "framed": framed,
        "note": "one shapefile per geometry family; each becomes its own layer so it can be styled",
        "path_info": out_info,
    }


def tool_analysis(args: dict[str, Any]) -> dict[str, Any]:
    """TAZ-OD-Fratar-UE traffic assignment and anomaly diagnostics.

    Supports:
    - Direct TAZ state JSON (`taz`) integrating centroid connectors as directed virtual-impedance edges
    - Zone-ID OD tables in `.csv` (square matrix or long table), `.json`, or native TransCAD `.mtx`
      (auto-bridged via `tc_export_table(kind='matrix')`)
    - Doubly-constrained Fratar OD balancing (`fratar_targets`, plus standalone `only_balance`)
    - Per-road-class BPR `(alpha, beta)` parameter table (`bpr_params`)
    - Structured `diagnostics` (V/C > 1.5 hotspots, overloaded connectors, disconnected OD pairs, tuning actions)
    """
    only_balance = bool(args.get("only_balance"))
    taz_path = None
    if args.get("taz"):
        taz_path, taz_info = resolve_path(str(args["taz"]), kind="in")
        if not os.path.exists(taz_path):
            return {"ok": False, "kind": "missing_file", "message": f"TAZ state JSON not found: {taz_path}", "path_info": taz_info}

    network = None
    network_info = None
    if args.get("network"):
        network, network_info = resolve_path(str(args["network"]), kind="in")
        if not os.path.exists(network):
            return {"ok": False, "kind": "missing_file", "message": f"network not found: {network}", "path_info": network_info}
        inv = _validate_network_spec(network)
        if not inv["ok"]:
            return {
                "ok": False,
                "kind": "invalid_network",
                "message": "; ".join(inv["errors"][:5]),
                "errors": inv["errors"],
                "path_info": network_info,
            }
    elif not taz_path and not only_balance:
        return {"ok": False, "kind": "missing_required_argument",
                "message": "give network, taz (with embedded roads_data), or only_balance=true with fratar_targets"}

    out, out_info = resolve_path(str(args.get("out") or "analysis/assignment.json"), kind="out")
    argv = ["--out", out,
            "--speed", str(float(args.get("speed", 40))),
            "--capacity", str(float(args.get("capacity", 200))),
            "--trips", str(float(args.get("trips", 50))),
            "--snap-m", str(float(args.get("snap_m", 15))),
            "--method", str(args.get("method") or "aon")]
    if network:
        argv += ["--network", network]
    if taz_path:
        argv += ["--taz", taz_path]
    if args.get("connector_speed") is not None:
        argv += ["--connector-speed", str(float(args["connector_speed"]))]
    if args.get("connector_penalty_min") is not None:
        argv += ["--connector-penalty-min", str(float(args["connector_penalty_min"]))]
    if args.get("connector_capacity") is not None:
        argv += ["--connector-capacity", str(float(args["connector_capacity"]))]
    if args.get("first_thru_node") is not None:
        argv += ["--first-thru-node", str(int(args["first_thru_node"]))]
    if args.get("profile"):
        argv += ["--profile", str(args["profile"])]
    if args.get("max_iter") is not None:
        argv += ["--max-iter", str(int(args["max_iter"]))]
    if args.get("rel_gap") is not None:
        argv += ["--rel-gap", str(float(args["rel_gap"]))]
    if args.get("bpr_alpha") is not None:
        argv += ["--bpr-alpha", str(float(args["bpr_alpha"]))]
    if args.get("bpr_beta") is not None:
        argv += ["--bpr-beta", str(float(args["bpr_beta"]))]
    if args.get("bpr_params") is not None:
        bp = args["bpr_params"]
        if isinstance(bp, dict):
            argv += ["--bpr-params", json.dumps(bp, ensure_ascii=False)]
        else:
            bp_s = str(bp).strip()
            if not bp_s.startswith("{"):
                bp_s, _ = resolve_path(bp_s, kind="in")
            argv += ["--bpr-params", bp_s]
    if args.get("fratar_targets") is not None:
        ft = args["fratar_targets"]
        if isinstance(ft, dict):
            argv += ["--fratar-targets", json.dumps(ft, ensure_ascii=False)]
        else:
            ft_s = str(ft).strip()
            if not ft_s.startswith("{"):
                ft_s, _ = resolve_path(ft_s, kind="in")
            argv += ["--fratar-targets", ft_s]
    if only_balance:
        argv += ["--only-balance"]
    if args.get("one_way"):
        argv += ["--one-way"]

    temp_mtx_csv = None
    od_source_mtx = None
    if args.get("od"):
        od, _ = resolve_path(str(args["od"]), kind="in")
        if not os.path.exists(od):
            return {"ok": False, "kind": "missing_file", "message": f"OD file not found: {od}"}
        if od.lower().endswith(".mtx"):
            # Bridge native TransCAD .mtx into a square-matrix CSV via tc_export_table(kind='matrix')
            zone_ids = args.get("od_zone_ids")
            if not zone_ids and taz_path:
                try:
                    with open(taz_path, "r", encoding="utf-8-sig") as fh:
                        tjson = json.load(fh)
                    zone_ids = [z["id"] for z in (tjson.get("zones_data") or [])]
                except Exception:
                    zone_ids = None
            if not zone_ids:
                minfo = tool_matrix_info({"file": od})
                if minfo.get("ok") and minfo.get("rows"):
                    zone_ids = list(range(1, int(minfo["rows"]) + 1))
            if not zone_ids:
                return {"ok": False, "kind": "missing_required_argument",
                        "message": "pass taz or od_zone_ids when reading a native .mtx OD matrix"}
            temp_mtx_csv = os.path.splitext(out)[0] + ".__mtx_bridge.csv"
            exp = tool_export_table({
                "kind": "matrix",
                "source": od,
                "rows": [str(z) for z in zone_ids],
                "columns": [str(z) for z in zone_ids],
                "path": temp_mtx_csv,
            })
            if not exp.get("ok"):
                return {"ok": False, "kind": "mtx_export_failed",
                        "message": f"failed to bridge .mtx OD file: {exp.get('message') or exp}",
                        "export_detail": exp}
            od_source_mtx = od
            argv += ["--od", temp_mtx_csv]
        else:
            argv += ["--od", od]
    elif args.get("auto_od"):
        argv += ["--auto-od", str(int(args["auto_od"]))]

    if args.get("geo"):
        geo, _ = resolve_path(str(args["geo"]), kind="in")
        argv += ["--geo", geo]
        if args.get("base"):
            base, _ = resolve_path(str(args["base"]), kind="in")
            argv += ["--base", base, "--width", str(int(args.get("line_width", 3)))]

    try:
        report, error = _run_py_script(ANALYSIS, argv, timeout=900)
    finally:
        if temp_mtx_csv and os.path.exists(temp_mtx_csv):
            try:
                os.remove(temp_mtx_csv)
            except OSError:
                pass

    if error:
        return {"ok": False, "kind": "generator_failed", "message": error, "path_info": out_info}
    res = dict(report, ok=True, path_info=out_info)
    if od_source_mtx:
        res["od_source_mtx"] = od_source_mtx
    return res


def tool_geo_pixels(args: dict[str, Any]) -> dict[str, Any]:
    """Convert between mosaic pixel coordinates and lon/lat using the tile JSON.

    A screenshot has no coordinate system of its own; the mosaic JSON recorded the bounds of the
    tile grid, so a pixel maps linearly onto degrees. That is what lets a line drawn on an image
    become a layer in a real projection.
    """
    geo, geo_info = resolve_path(_require(args.get("geo"), "geo"), kind="in")
    if not os.path.exists(geo):
        return {"ok": False, "kind": "missing_file", "message": f"mosaic JSON not found: {geo}", "path_info": geo_info}
    with open(geo, "r", encoding="utf-8") as fh:
        meta = json.load(fh)
    bounds = meta["bounds"]
    width, height = meta["pixel_size"]
    dx = (bounds["east"] - bounds["west"]) / float(width)
    dy = (bounds["north"] - bounds["south"]) / float(height)
    converted = []
    for item in args.get("points") or []:
        if isinstance(item, dict) and "px" in item:
            x, y = float(item["px"][0]), float(item["px"][1])
            converted.append({"px": [x, y], "lonlat": [bounds["west"] + (x + 0.5) * dx,
                                                       bounds["north"] - (y + 0.5) * dy]})
        elif isinstance(item, dict) and "lonlat" in item:
            lon, lat = float(item["lonlat"][0]), float(item["lonlat"][1])
            converted.append({"lonlat": [lon, lat], "px": [(lon - bounds["west"]) / dx - 0.5,
                                                           (bounds["north"] - lat) / dy - 0.5]})

    def to_lonlat(node):
        if isinstance(node, dict):
            x, y = float(node["px"][0]), float(node["px"][1])
        else:
            x, y = float(node[0]), float(node[1])
        return [bounds["west"] + (x + 0.5) * dx, bounds["north"] - (y + 0.5) * dy]

    # Hand-drawn routes: the caller traces a line over their own image in pixels, this turns it into
    # geometry the importer can take. Automatic tracing covers map paint; this covers everything a
    # person knows that the paint does not show.
    features = []
    for line in args.get("lines") or []:
        if not isinstance(line, list) or len(line) < 2:
            return fail({"kind": "wrong_argument_type",
                         "message": "each line must be a list of at least two {px:[x,y]} or [x,y] points"})
        try:
            coords = [to_lonlat(node) for node in line]
        except (KeyError, TypeError, ValueError, IndexError):
            return fail({"kind": "wrong_argument_type",
                         "message": "each point needs px:[x,y] or [x,y] numbers"})
        features.append({"type": "Feature", "properties": {}, "geometry": {"type": "LineString", "coordinates": coords}})

    payload = {
        "ok": True,
        "geo": geo,
        "bounds": bounds,
        "pixel_size": [width, height],
        "degrees_per_pixel": [dx, dy],
        "points": converted,
        "path_info": geo_info,
    }
    if features:
        payload["lines"] = len(features)
        payload["vertices"] = sum(len(f["geometry"]["coordinates"]) for f in features)
        if args.get("out"):
            out, out_info = resolve_path(str(args["out"]), kind="out")
            with open(out, "w", encoding="utf-8") as fh:
                json.dump({"type": "FeatureCollection", "features": features}, fh, ensure_ascii=False, indent=2)
            payload["geojson"] = out
            payload["geojson_path_info"] = out_info
            payload["next"] = f"tc_draw_features(source={json.dumps(out)}, map=<map>, layer_prefix='Hand ')"
    return payload


def tool_zoom(args: dict[str, Any]) -> dict[str, Any]:
    name = _require(args.get("map"), "map")
    factor = args.get("factor", 0.5)
    try:
        DRIVER.call("ZoomMap", name, float(factor))
    except GisdkError as exc:
        return fail(exc)
    DRIVER.call("RedrawMap", name)
    return {"ok": True, "map": name, "factor": factor}


def tool_frame_layer(args: dict[str, Any]) -> dict[str, Any]:
    """Frame the window on a layer's extent.

    `GetLayerScope(layer)` + `SetMapScope(, scope)` is the only framing route that
    needs no projection maths: coordinates in a projected map are feet or metres,
    in a lat/long map they are 1e-7 degrees, and the engine rejects anything that
    falls outside the current projection with "you have entered a point that is not
    valid". A layer scope is always inside its own map.
    """
    layer = _require(args.get("layer"), "layer")
    db = ensure_macro_db()
    try:
        result = DRIVER.macro("tc_zoom_layer", db, layer)
    except GisdkError as exc:
        return fail(exc, layer=layer, ui_database=db)
    if not (isinstance(result, (list, tuple)) and result and result[0] == 1):
        return {
            "ok": False,
            "kind": "engine_rejected",
            "layer": layer,
            "result": result,
            "hint": "GetLayerScope needs a layer that is open in a map window; call tc_open_map and tc_list_layers first",
            "ui_database": db,
        }
    return {"ok": True, "layer": layer, "framed": True, "ui_database": db}


def tool_route_between(args: dict[str, Any]) -> dict[str, Any]:
    """Route between two caller-supplied points, drawing the path.

    Two measured facts make this work: macro arguments arrive as Reals and `Coord`
    wants Integers, so each coordinate is converted with `R2I`; and
    `LocateNearestRecords` with a huge radius returns every node in storage order
    (the point chooses nothing), so the snapping radius is 5 miles expressed in map
    units through `GetUnitSize`.
    """
    layer = _require(args.get("layer"), "layer")
    node_layer = _require(args.get("node_layer"), "node_layer")
    try:
        x1, y1 = int(round(float(args["x1"]))), int(round(float(args["y1"])))
        x2, y2 = int(round(float(args["x2"]))), int(round(float(args["y2"])))
    except (KeyError, TypeError, ValueError):
        return {
            "ok": False,
            "kind": "wrong_argument_type",
            "message": "x1, y1, x2, y2 are coordinates in map units (the same units tc_zoom_scope takes)",
        }
    map_name = args.get("map")
    netfile = args.get("netfile")
    netfile, path_info = resolve_path(netfile) if netfile else (os.path.join(WORKDIR, "route_between.net"), None)
    if not map_name:
        live = _live_maps()
        map_name = live[0] if live else None
    if not map_name:
        return {"ok": False, "kind": "engine_rejected", "message": "no map window is open", "hint": "call tc_open_map first"}
    db = ensure_macro_db()
    try:
        result = DRIVER.macro("tc_route_between", db, map_name, layer, node_layer, netfile, x1, y1, x2, y2)
    except GisdkError as exc:
        return fail(exc, map=map_name, layer=layer, node_layer=node_layer, ui_database=db)
    if not (isinstance(result, (list, tuple)) and result and result[0] == 1):
        return {
            "ok": False,
            "kind": "engine_rejected",
            "map": map_name,
            "layer": layer,
            "node_layer": node_layer,
            "requested": [x1, y1, x2, y2],
            "result": result,
            "hint": "the points must lie within a few miles of the node layer; call tc_macro('tc_nodes_probe', [node_layer]) to inspect valid coordinates",
            "ui_database": db,
        }
    return {
        "ok": True,
        "map": map_name,
        "layer": layer,
        "node_layer": node_layer,
        "requested": [x1, y1, x2, y2],
        "distance": result[1],
        "links": result[2],
        "from_node": result[3],
        "to_node": result[4],
        "start_candidates": result[5],
        "end_candidates": result[6],
        "snap_radius": result[7],
        "netfile": netfile,
        "path_info": path_info,
        "drawn": True,
        "ui_database": db,
    }


def tool_zoom_scope(args: dict[str, Any]) -> dict[str, Any]:
    """Set the window scope from a centre point and a size, both in map units."""
    try:
        x = int(args["x"])
        y = int(args["y"])
        width = float(args["width"])
        height = float(args["height"])
    except (KeyError, TypeError, ValueError):
        return {"ok": False, "kind": "wrong_argument_type", "message": "x and y are integers in map units; width and height are reals in map units"}
    name = args.get("map")
    db = ensure_macro_db()
    macro = "tc_set_map_scope" if name else "tc_set_map_scope_null"
    call_args = (name, x, y, width, height) if name else (x, y, width, height)
    try:
        result = DRIVER.macro(macro, db, *call_args)
    except GisdkError as exc:
        return fail(exc, ui_database=db)
    if not (isinstance(result, (list, tuple)) and result and result[0] == 1):
        diag = "tc_diag_set_scope"
        payload = {
            "ok": False,
            "kind": "engine_rejected",
            "map": name,
            "result": result,
            "hint": "a point outside the current projection answers 'you have entered a point that is not valid'; pass coordinates in the map's own units, or use tc_frame_layer",
        }
        try:
            DRIVER.macro(diag, db, x, y, width, height)
        except GisdkError as exc:
            payload["engine_message"] = exc.message
            payload["dialogs"] = sweep_dialogs()
        else:
            payload["dialogs"] = sweep_dialogs()
        return payload
    return {"ok": True, "map": name, "scope": {"x": x, "y": y, "width": width, "height": height}, "units": "map units"}


def tool_redraw(args: dict[str, Any]) -> dict[str, Any]:
    name = _require(args.get("map"), "map")
    DRIVER.call("RedrawMap", name)
    return {"ok": True, "map": name}


def tool_save_map(args: dict[str, Any]) -> dict[str, Any]:
    name = _require(args.get("map"), "map")
    path, path_info = resolve_path(_require(args.get("path"), "path"), kind="out")
    try:
        DRIVER.call("SaveMap", name, path, None)
    except GisdkError as exc:
        return fail(exc, path=path, path_info=path_info)
    return {
        "ok": True,
        "map": name,
        "path": path,
        "bytes": os.path.getsize(path) if os.path.exists(path) else 0,
        "path_info": path_info,
    }


def desktop_size() -> list[int]:
    """Primary screen size in pixels, used to explain a clamped export."""
    try:
        user32 = ctypes.windll.user32
        return [int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))]
    except Exception:
        return [0, 0]


# SaveMapToImage takes the format as its third argument and this build writes more than BITMAP:
# measured on a 1200x800 map window, the same pixels come out as BITMAP 2 876 454 B, PNG 13 586 B,
# JPEG 22 062 B, GIF 5 874 B, TIFF 13 590 B. EMF answers "Unknown type: EMF." Writing the requested
# format directly also drops a whole BMP round trip through Pillow.
IMAGE_FORMATS = {".bmp": "BITMAP", ".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG",
                 ".gif": "GIF", ".tif": "TIFF", ".tiff": "TIFF"}


def tool_export_image(args: dict[str, Any]) -> dict[str, Any]:
    name = _require(args.get("map"), "map")
    path, path_info = resolve_path(_require(args.get("path"), "path"), kind="out")
    width = int(args.get("width") or 0)
    height = int(args.get("height") or 0)
    extension = os.path.splitext(path)[1].lower()
    image_format = IMAGE_FORMATS.get(extension)
    if not image_format:
        raise GisdkError(
            "SaveMapToImage",
            "unsupported image extension %r; this build writes %s"
            % (extension or "(none)", ", ".join(sorted(set(IMAGE_FORMATS)))),
            kind_override="unsupported_file_type")
    if width and height:
        DRIVER.call("SetWindowSizePixels", f"Map|{name}", width, height)
    if args.get("redraw", True):
        DRIVER.call("RedrawMap", name)
    DRIVER.call("SaveMapToImage", name, path, image_format, None)
    stats = image_stats(path)
    stats.pop("path", None)
    out = {"ok": stats.get("ok", False), "map": name, "path": path, "path_info": path_info,
           "image_format": image_format, **stats}
    if width and height:
        actual_w, actual_h = int(stats.get("width") or 0), int(stats.get("height") or 0)
        # A map window cannot grow past the desktop, so a request taller than the
        # screen comes back shorter. Report the real size instead of letting the
        # caller discover it through a failing min_size check.
        if actual_w and actual_h and (actual_w < width - 2 or actual_h < height - 2):
            out["clamped"] = {
                "requested": [width, height],
                "actual": [actual_w, actual_h],
                "desktop": desktop_size(),
                "reason": "the map window is bounded by the desktop work area",
            }
    return out


# ---------------------------------------------------------------------------
# GUI fallback: raise the TransCAD window, capture what it shows
# ---------------------------------------------------------------------------
# TransCAD needs the desktop for the operations the automation server refuses
# (importing a shapefile, for instance). Clicking by coordinates is not reliable
# here: the harness chat window takes the foreground and a SetCursorPos +
# mouse_event pair landed on the chat instead of the map. These two tools give a
# deterministic fallback instead - raise the window, prove it is in front, and
# capture its client area so a human can see what is actually on screen.

WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
SW_RESTORE = 9
SW_SHOW = 5
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TRANSCAD_IMAGE = "tcw.exe"
TRANSCAD_FRAME_CLASS = "tcFrame"


def _window_class(user32: Any, hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def _window_title(user32: Any, hwnd: int) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    if not length:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def _process_image_name(pid: int) -> str:
    """Executable name that owns a pid, or "" when it cannot be queried."""
    if not pid:
        return ""
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_bool, ctypes.c_ulong]
        kernel32.QueryFullProcessImageNameW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_wchar_p,
            ctypes.POINTER(ctypes.c_ulong),
        ]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ""
        try:
            size = ctypes.c_ulong(2048)
            buf = ctypes.create_unicode_buffer(2048)
            if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return ""
            return os.path.basename(buf.value)
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return ""


def _transcad_windows(include_hidden: bool = False) -> list[dict[str, Any]]:
    """Top-level windows owned by tcw.exe.

    include_hidden also reports the tcFrame window, which TransCAD keeps hidden
    when the process was started by the automation server. That window is the
    real GUI: showing it is what lets a person click through dialogs the GISDK
    surface cannot reach.
    

    Identified by owning process, not by title: a document titled
    "TransCAD ..." makes an unrelated window match a substring test, which is
    how the first version of this helper aimed at the harness chat window.
    """
    try:
        user32 = ctypes.windll.user32
        user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    except Exception:
        return []
    found: list[dict[str, Any]] = []

    def callback(hwnd: Any, _lparam: Any) -> bool:
        handle = int(hwnd) if hwnd else 0
        if not handle:
            return True
        visible = bool(user32.IsWindowVisible(handle))
        if not visible and not include_hidden:
            return True
        pid = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(handle, ctypes.byref(pid))
        image = _process_image_name(int(pid.value))
        if image.lower() != TRANSCAD_IMAGE:
            return True
        title = _window_title(user32, handle)
        found.append({
            "hwnd": handle,
            "title": title,
            "pid": int(pid.value),
            "process": image,
            "visible": visible,
            "class": _window_class(user32, handle),
        })
        return True

    try:
        user32.EnumWindows(WNDENUMPROC(callback), 0)
    except Exception:
        return found
    return found


def _pick_window(args: dict[str, Any], include_hidden: bool = False) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    windows = _transcad_windows(include_hidden=include_hidden)
    if not windows:
        return None, windows
    want_hwnd = args.get("hwnd")
    if want_hwnd is not None:
        try:
            target = int(want_hwnd)
        except (TypeError, ValueError):
            target = 0
        for window in windows:
            if window["hwnd"] == target:
                return window, windows
        return None, windows
    want = str(args.get("title") or "").strip().lower()
    if want:
        for window in windows:
            if want in window["title"].lower():
                return window, windows
    for window in windows:
        if window.get("class") == TRANSCAD_FRAME_CLASS:
            return window, windows
    return windows[0], windows


def _no_window_payload(windows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "ok": False,
        "kind": "window_not_found",
        "message": f"no visible top-level window is owned by {TRANSCAD_IMAGE}",
        "windows": windows,
        "hint": (
            "TransCAD has no window here, or it runs fully behind the automation server. "
            "The GISDK tools do not need a window; only tc_activate and tc_screenshot do."
        ),
    }


def tool_activate(args: dict[str, Any]) -> dict[str, Any]:
    window, windows = _pick_window(args)
    if window is None:
        return _no_window_payload(windows)
    user32 = ctypes.windll.user32
    try:
        user32.ShowWindow(window["hwnd"], SW_RESTORE)
        user32.SetForegroundWindow(window["hwnd"])
    except Exception as exc:
        return {"ok": False, "kind": "window_error", "message": str(exc), "windows": windows}
    time.sleep(0.4)
    foreground = int(user32.GetForegroundWindow() or 0)
    front = foreground == window["hwnd"]
    out: dict[str, Any] = {
        "ok": front,
        "hwnd": window["hwnd"],
        "title": window["title"],
        "foreground": front,
        "windows": windows,
    }
    if not front:
        out["message"] = "the window was shown but another process still holds the foreground"
        out["hint"] = (
            "Windows only lets the focused process raise itself, so a click script may hit the "
            "wrong window. Prefer the automation tools; take a screenshot to confirm state instead."
        )
    return out


def tool_screenshot(args: dict[str, Any]) -> dict[str, Any]:
    if Image is None:
        return {"ok": False, "kind": "missing_dependency", "message": "Pillow is unavailable"}
    window, windows = _pick_window(args, include_hidden=True)
    if window is None:
        return _no_window_payload(windows)

    path, path_info = resolve_path(_require(args.get("path"), "path"), kind="out")
    user32 = ctypes.windll.user32

    class RECT(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_long),
            ("top", ctypes.c_long),
            ("right", ctypes.c_long),
            ("bottom", ctypes.c_long),
        ]

    rect = RECT()
    if not user32.GetWindowRect(window["hwnd"], ctypes.byref(rect)):
        return {"ok": False, "kind": "window_error", "message": "GetWindowRect failed", "title": window["title"]}
    box = (rect.left, rect.top, rect.right, rect.bottom)
    foreground = int(user32.GetForegroundWindow() or 0) == window["hwnd"]
    method = "ImageGrab"
    if not foreground or not window.get("visible") or ImageGrab is None:
        pw = _print_window_png(window["hwnd"], path)
        if pw.get("ok"):
            method = "PrintWindow"
        elif ImageGrab is not None and window.get("visible"):
            try:
                with ImageGrab.grab(bbox=box, all_screens=True) as shot:
                    shot.save(path)
            except Exception as exc:
                return {"ok": False, "kind": "capture_failed", "message": str(exc), "box": list(box)}
        else:
            return {**pw, "window": {"hwnd": window["hwnd"], "title": window["title"]}, "box": list(box)}
    else:
        try:
            with ImageGrab.grab(bbox=box, all_screens=True) as shot:
                shot.save(path)
        except Exception as exc:
            pw = _print_window_png(window["hwnd"], path)
            if not pw.get("ok"):
                return {"ok": False, "kind": "capture_failed", "message": str(exc), "box": list(box)}
            method = "PrintWindow"
    stats = image_stats(path)
    stats.pop("path", None)
    return {
        "ok": stats.get("ok", False),
        "window": {"hwnd": window["hwnd"], "title": window["title"]},
        "capture_method": method,
        "box": list(box),
        "path": path,
        "path_info": path_info,
        **stats,
    }


def _print_window_png(hwnd: int, path: str) -> dict[str, Any]:
    """PrintWindow capture: works while the window is covered or not focused."""
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    user32.GetDC.argtypes = [ctypes.c_void_p]
    user32.GetDC.restype = ctypes.c_void_p
    user32.PrintWindow.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
    user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
    gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
    gdi32.CreateCompatibleBitmap.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    gdi32.CreateCompatibleBitmap.restype = ctypes.c_void_p
    gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    gdi32.SelectObject.restype = ctypes.c_void_p
    gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
    gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
    gdi32.GetDIBits.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint,
    ]

    class RECT(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_long),
            ("top", ctypes.c_long),
            ("right", ctypes.c_long),
            ("bottom", ctypes.c_long),
        ]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", ctypes.c_ulong),
            ("biWidth", ctypes.c_long),
            ("biHeight", ctypes.c_long),
            ("biPlanes", ctypes.c_ushort),
            ("biBitCount", ctypes.c_ushort),
            ("biCompression", ctypes.c_ulong),
            ("biSizeImage", ctypes.c_ulong),
            ("biXPelsPerMeter", ctypes.c_long),
            ("biYPelsPerMeter", ctypes.c_long),
            ("biClrUsed", ctypes.c_ulong),
            ("biClrImportant", ctypes.c_ulong),
        ]

    class BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", ctypes.c_ulong * 3)]

    user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(RECT)]
    user32.GetWindowRect.restype = ctypes.c_int

    if Image is None:
        return {"ok": False, "kind": "missing_dependency", "message": "Pillow is unavailable"}
    rect = RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return {"ok": False, "kind": "window_error", "message": "GetWindowRect failed"}
    width = int(rect.right - rect.left)
    height = int(rect.bottom - rect.top)
    if width <= 0 or height <= 0:
        return {"ok": False, "kind": "window_error", "message": f"window rect is empty ({width}x{height})"}
    screen = user32.GetDC(hwnd)
    mem = gdi32.CreateCompatibleDC(screen)
    bmp = gdi32.CreateCompatibleBitmap(screen, width, height)
    old = gdi32.SelectObject(mem, bmp)
    printed = bool(user32.PrintWindow(hwnd, mem, 0))
    gdi32.SelectObject(mem, old)
    info: dict[str, Any] = {"print_window": printed, "size": [width, height]}
    header = BITMAPINFO()
    header.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    header.bmiHeader.biWidth = width
    header.bmiHeader.biHeight = -height
    header.bmiHeader.biPlanes = 1
    header.bmiHeader.biBitCount = 32
    header.bmiHeader.biCompression = 0
    buffer = ctypes.create_string_buffer(width * height * 4)
    rows = gdi32.GetDIBits(mem, bmp, 0, height, buffer, ctypes.byref(header), 0)
    gdi32.DeleteObject(bmp)
    gdi32.DeleteDC(mem)
    user32.ReleaseDC(hwnd, screen)
    if not rows:
        return {**info, "ok": False, "kind": "capture_failed", "message": "GetDIBits returned no rows"}
    image = Image.frombuffer("RGBA", (width, height), buffer, "raw", "BGRA", 0, 1).convert("RGB")
    path_obj = Path(path)
    if path_obj.parent:
        path_obj.parent.mkdir(parents=True, exist_ok=True)
    image.save(path_obj)
    return {**info, "ok": True, "pixels": [width, height]}


QUERY_DIALECTS = (
    "ID > 10",
    "ID>10",
    "ID >= 10",
    "[ID]>10",
    "ID = 10",
    "select * where ID>10",
    "State = 'RI'",
    "[State] = 'RI'",
)


# ---------------------------------------------------------------------------
# Plan execution: the "follow the drawing steps" tool
# ---------------------------------------------------------------------------

# Labels never reach the pixels through TransCAD: AddAnnotation text takes 8 rejected size
# keys and the one accepted font string draws nothing, and CreateFigure options cannot be
# passed in from outside as an array. So the labelling step happens on the file that was
# already written - the tool composites text onto the exported PNG/JPEG/TIFF.
FONT_FAMILIES = {
    "msyh": ("C:\\Windows\\Fonts\\msyh.ttc", "C:\\Windows\\Fonts\\msyhbd.ttc"),
    "simhei": ("C:\\Windows\\Fonts\\simhei.ttf",),
    "arial": ("C:\\Windows\\Fonts\\arial.ttf", "C:\\Windows\\Fonts\\arialbd.ttf"),
    "times": ("C:\\Windows\\Fonts\\times.ttf", "C:\\Windows\\Fonts\\timesbd.ttf"),
    "consolas": ("C:\\Windows\\Fonts\\consola.ttf", "C:\\Windows\\Fonts\\consolab.ttf"),
}


def _resolve_font(family: Any, size: int):
    """Pick a real font file; the family keyword never fails silently.

    Returns (font, path). A keyword that is not in FONT_FAMILIES falls back to the
    first family that exists on this machine, and the reply names the file used so a
    caller can see that its request was not honoured.
    """
    if ImageFont is None:
        return None, None
    order = []
    key = (family or "arial").strip().lower()
    if key in FONT_FAMILIES:
        order.extend(FONT_FAMILIES[key])
    for name in ("arial", "msyh", "simhei", "times", "consolas"):
        order.extend(FONT_FAMILIES[name])
    for path in order:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size), path
            except Exception:
                continue
    return ImageFont.load_default(), None


def tool_image_text(args: dict[str, Any]) -> dict[str, Any]:
    path, path_info = resolve_path(_require(args.get("path"), "path"), kind="file")
    text = _require(args.get("text"), "text")
    if Image is None or ImageDraw is None:
        raise GisdkError("ImageDraw", "Pillow is required to draw on an exported image",
                         kind_override="not_connected")
    if not os.path.exists(path):
        raise GisdkError("Image.open", "image not found: %s" % path, kind_override="missing_file")
    x = int(args.get("x") or 0)
    y = int(args.get("y") or 0)
    size = int(args.get("size") or 18)
    color = args.get("color") or [0, 0, 0]
    if not isinstance(color, (list, tuple)) or len(color) != 3:
        raise GisdkError("ImageDraw.text", "color must be an [r, g, b] array of 0-255",
                         kind_override="wrong_argument_type")
    channels = []
    for value in color:
        try:
            channels.append(max(0, min(255, int(value))))
        except Exception:
            raise GisdkError("ImageDraw.text", "color channels must be integers",
                             kind_override="wrong_argument_type")
    font, font_file = _resolve_font(args.get("font"), size)
    if font is None:
        raise GisdkError("ImageFont", "no usable font file found on this machine",
                         kind_override="not_connected")
    with Image.open(path) as base:
        frame = base.convert("RGB")
        ImageDraw.Draw(frame).text((x, y), text, font=font, fill=tuple(channels))
        frame.save(path)
    stats = image_stats(path)
    stats.pop("path", None)
    return {"ok": stats.get("ok", False), "path": path, "path_info": path_info,
            "text": text, "drawn_at": [x, y], "size": size, "color": channels,
            "font_file": font_file, **stats}


def tool_functions(args: dict[str, Any]) -> dict[str, Any]:
    """Serve the swept GISDK coverage matrix so a caller can see what exists.

    The matrix is produced offline by the resource compiler (see docs/COVERAGE.md);
    this tool only reads it. `status` narrows to one bucket, `name` to one function.
    """
    catalog = os.path.join(PKG_ROOT, "docs", "coverage.json")
    if not os.path.exists(catalog):
        raise GisdkError("coverage.json", "coverage matrix not found: %s" % catalog,
                         kind_override="missing_file")
    with open(catalog, "r", encoding="utf-8") as fh:
        payload = json.load(fh)
    rows = payload.get("functions") or []
    status = args.get("status")
    if status:
        wanted = str(status).strip().lower()
        if wanted not in ("ready", "macro", "blocked", "untested", "undefined"):
            raise GisdkError(
                "tc_functions",
                "unknown status %r; use ready, macro, blocked, untested or undefined" % status,
                kind_override="wrong_argument_type")
        rows = [r for r in rows if r.get("status") == wanted]
    name = args.get("name")
    if name:
        needle = str(name).strip().lower()
        rows = [r for r in rows if r.get("name", "").lower() == needle]
        if not rows:
            raise GisdkError("tc_functions", "no function named %r in the matrix" % name,
                             kind_override="missing_file")
    return {"ok": True, "catalog": catalog, "counts": payload.get("counts", {}),
            "total": payload.get("total"), "returned": len(rows),
            "status_filter": status, "name_filter": name, "functions": rows,
            "note": "status comes from the compiler sweep plus the calls recorded in docs/COVERAGE.md; "
                    "'untested' means it compiled but was never called"}


def tool_area_draw(args: dict[str, Any]) -> dict[str, Any]:
    """Draw one area record's own polygon geometry, or clear a prior annotation handle.

    `GetArea(id)` answers `{1, {parts}, {Coord, ...}}` on this build, so an area
    record can hand back its rings - the one geometry channel that is not missing
    (`GetRecordCoords` and friends do not exist). Pass `clear_handle` (the integer
    handle returned by an earlier call) to drop that annotation without needing a
    separate tool.
    """
    mapname = _require(args.get("map"), "map")
    db = ensure_macro_db()
    if args.get("clear_handle") is not None:
        try:
            handle = int(args["clear_handle"])
        except (TypeError, ValueError):
            raise GisdkError("tc_area_draw", "clear_handle must be an integer annotation handle",
                             kind_override="wrong_argument_type")
        try:
            result = DRIVER.macro("tc_area_drop", db, mapname, handle)
        except GisdkError as exc:
            return fail(exc, map=mapname, handle=handle, ui_database=db)
        ok = isinstance(result, (list, tuple)) and bool(result) and result[0] == 1
        return {"ok": ok, "map": mapname, "cleared_handle": handle, "result": _jsonable(result), "ui_database": db}
    layer = _require(args.get("layer"), "layer")
    if args.get("id") is None:
        raise GisdkError("tc_area_draw", "an area record id is required (or pass clear_handle to drop an annotation)",
                         kind_override="missing_required_argument")
    rid = args.get("id")
    frame = 1 if args.get("frame") else 0
    try:
        result = DRIVER.macro("tc_area_draw", db, mapname, layer, rid, frame)
    except GisdkError as exc:
        return fail(exc, map=mapname, layer=layer, id=rid, ui_database=db)
    if not (isinstance(result, (list, tuple)) and result and result[0] == 1):
        return {
            "ok": False,
            "kind": "engine_rejected",
            "map": mapname,
            "layer": layer,
            "id": rid,
            "result": result,
            "hint": "GetArea answers rings for area layers only; a line or point layer will refuse",
            "ui_database": db,
        }
    points = result[1] if len(result) > 1 else None
    handle = result[2] if len(result) > 2 else None
    count = len(points) if isinstance(points, (list, tuple)) else None
    payload = {
        "ok": True,
        "map": mapname,
        "layer": layer,
        "id": rid,
        "points": count,
        "handle": handle,
        "framed": bool(frame),
        "ui_database": db,
    }
    if count == 0:
        payload["ok"] = False
        payload["kind"] = "engine_rejected"
        payload["hint"] = "the record answered no vertices; check that the id belongs to an area layer"
    return payload


def tool_rename_layer(args: dict[str, Any]) -> dict[str, Any]:
    """Rename a layer inside an open map.

    `RenameLayer(layer, new, {})` is the one shape that works: the third argument is an
    options array, and an integer there answers `Expected Array, found Integer`. The
    rename applies to the map in memory - save the map afterwards to keep it, and call
    this again with the old name to undo.
    """
    mapname = _require(args.get("map"), "map")
    layer = _require(args.get("layer"), "layer")
    newname = _require(args.get("name"), "name")
    db = ensure_macro_db()
    try:
        result = DRIVER.macro("tc_rename_layer", db, mapname, layer, newname)
    except GisdkError as exc:
        return fail(exc, map=mapname, layer=layer, name=newname, ui_database=db)
    if not (isinstance(result, (list, tuple)) and result and result[0] == 1):
        return {
            "ok": False,
            "kind": "engine_rejected",
            "map": mapname,
            "layer": layer,
            "name": newname,
            "result": result,
            "hint": "the layer must be open in that map; check tc_list_layers first",
            "ui_database": db,
        }
    try:
        layers = DRIVER.call("GetMapLayers", mapname, None)
        live = list(layers[0]) if isinstance(layers, (list, tuple)) and layers else []
    except GisdkError as exc:
        return fail(exc, map=mapname, layer=layer, name=newname, ui_database=db)
    return {
        "ok": True,
        "map": mapname,
        "layer": layer,
        "name": newname,
        "confirmed": newname in live,
        "layers": live,
        "ui_database": db,
    }


PLAN_TOOLS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "status": tool_status,
    "reset": tool_reset,
    "signature": tool_signature,
    "call": tool_call,
    "run_macro": tool_run_macro,
    "set_search_path": tool_set_search_path,
    "set_units": tool_set_units,
    "open_map": tool_open_map,
    "close_map": tool_close_map,
    "close_all_maps": tool_close_all_maps,
    "list_layers": tool_list_layers,
    "layer_info": tool_layer_info,
    "add_layer": tool_add_layer,
    "geofile_info": tool_geofile_info,
    "coord_distance": tool_coord_distance,
    "import_shapefile": tool_import_shapefile,
    "draw_network": tool_draw_network,
    "raster_to_lines": tool_raster_to_lines,
    "place_resolve": tool_place_resolve,
    "fetch_tiles": tool_fetch_tiles,
    "calibrate_image": tool_calibrate_image,
    "make_taz": tool_make_taz,
    "style_overlay": tool_style_overlay,
    "draw_features": tool_draw_features,
    "analysis": tool_analysis,
    "geo_pixels": tool_geo_pixels,
    "zoom": tool_zoom,
    "route_between": tool_route_between,
    "redraw": tool_redraw,
    "save_map": tool_save_map,
    "export_image": tool_export_image,
    "activate": tool_activate,
    "screenshot": tool_screenshot,
}


def _subst(value: Any, state: dict[str, Any]) -> Any:
    """Replace $name / ${name} in step arguments with values from the run state.

    Opening a map that is already open yields a suffixed name ("U.S. Counties:2"),
    so a plan cannot hardcode the map name it read from the file. Writing
    {"map": "$map"} lets the run use whatever the previous step actually got.
    """
    if isinstance(value, str):

        def repl(match: re.Match[str]) -> str:
            key = match.group(1) or match.group(2)
            replacement = state.get(key)
            return str(replacement) if replacement is not None else match.group(0)

        return re.sub(r"\$\{(\w+)\}|\$(\w+)", repl, value)
    if isinstance(value, list):
        return [_subst(v, state) for v in value]
    if isinstance(value, dict):
        return {k: _subst(v, state) for k, v in value.items()}
    return value


def _step_fingerprint(step_id: str, tool: str, step_args: Any, cache_inputs: list[str]) -> str:
    """Recursive SHA-256 fingerprint over step args and optional input files/directories."""
    h = hashlib.sha256()
    h.update(step_id.encode("utf-8"))
    h.update(tool.encode("utf-8"))
    h.update(_strict_dumps(step_args, sort_keys=True).encode("utf-8"))
    for raw in sorted(cache_inputs or []):
        resolved, _ = resolve_path(str(raw), kind="in")
        h.update(str(raw).encode("utf-8"))
        if os.path.isfile(resolved):
            h.update(b"<file>")
            with open(resolved, "rb") as fh:
                h.update(hashlib.sha256(fh.read()).digest())
        elif os.path.isdir(resolved):
            h.update(b"<dir>")
            files = sorted(
                os.path.join(dp, fn)
                for dp, _dn, fns in os.walk(resolved)
                for fn in fns
            )
            if not files:
                h.update(b"<empty_dir>")
            for fpath in files:
                h.update(os.path.relpath(fpath, resolved).replace("\\", "/").encode("utf-8"))
                with open(fpath, "rb") as fh:
                    h.update(hashlib.sha256(fh.read()).digest())
        else:
            h.update(b"<absent>")
    return h.hexdigest()


def _load_plan_checkpoint(ckpt_path: str, plan_id: str, quarantined: list[str]) -> dict[str, Any]:
    if not os.path.exists(ckpt_path):
        return {"schema_version": "1", "plan_id": plan_id, "completed": {}}
    try:
        with open(ckpt_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if not isinstance(raw, dict) or raw.get("plan_id") != plan_id or not isinstance(raw.get("completed"), dict):
            raise ValueError("checkpoint schema mismatch")
        return raw
    except Exception:
        bak = f"{ckpt_path}.corrupt.{int(time.time() * 1000)}.bak"
        try:
            os.replace(ckpt_path, bak)
            quarantined.append(bak)
        except OSError:
            pass
        return {"schema_version": "1", "plan_id": plan_id, "completed": {}}


def _save_plan_checkpoint(ckpt_path: str, data: dict[str, Any]) -> None:
    tmp = ckpt_path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(_strict_dumps(data, indent=2) + "\n")
    os.replace(tmp, ckpt_path)


def tool_plan_run(args: dict[str, Any]) -> dict[str, Any]:
    steps = args.get("steps")
    if not isinstance(steps, list) or not steps:
        return {"ok": False, "error": {"message": "steps must be a non-empty array"}}
    stop_on_error = bool(args.get("stop_on_error", True))
    resume = bool(args.get("resume", False))
    use_cache = bool(args.get("use_cache", resume))
    plan_id = re.sub(r"[^A-Za-z0-9._-]+", "_", str(args.get("plan_id") or "default")).strip("_") or "default"
    journal_dir = os.path.abspath(
        args.get("journal_dir")
        or os.environ.get("TRANSCAD_JOURNAL_DIR")
        or os.path.join(WORKDIR, ".transcad-runs")
    )
    os.makedirs(journal_dir, exist_ok=True)
    run_id = time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"
    quarantined: list[str] = []
    ckpt_path = os.path.join(journal_dir, f"{plan_id}_checkpoint.json")
    ckpt = _load_plan_checkpoint(ckpt_path, plan_id, quarantined) if use_cache else {"schema_version": "1", "plan_id": plan_id, "completed": {}}
    completed = ckpt["completed"]
    journal: dict[str, Any] = {
        "run_id": run_id,
        "plan_id": plan_id,
        "use_cache": use_cache,
        "started": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "steps": [],
        "quarantined_checkpoints": quarantined,
    }
    previous_image: str | None = None
    any_failed = False
    state: dict[str, Any] = {}

    for index, raw in enumerate(steps, start=1):
        if not isinstance(raw, dict):
            journal["steps"].append({"index": index, "ok": False, "error": "step must be an object"})
            any_failed = True
            if stop_on_error:
                break
            continue
        step_id = str(raw.get("id") or f"step{index}")
        tool = str(raw.get("tool") or "").removeprefix("tc_").removeprefix("transcad_")
        step_args = _subst(raw.get("args") or {}, state)
        expect = raw.get("expect") or {}
        cache_inputs = raw.get("cache_inputs") or []
        fp = _step_fingerprint(step_id, tool, step_args, cache_inputs) if use_cache else None
        record: dict[str, Any] = {"index": index, "id": step_id, "tool": tool, "args": step_args}

        if use_cache and step_id in completed and isinstance(completed[step_id], dict) and completed[step_id].get("fingerprint") == fp:
            cached_entry = completed[step_id]
            cached_art = cached_entry.get("artifact")
            if not cached_art or os.path.exists(str(cached_art)):
                record.update({
                    "ok": True,
                    "cached": True,
                    "status": "CACHED_PASS",
                    "ms": 0,
                    "result": cached_entry.get("result") or {"ok": True, "cached": True},
                })
                for k, v in (cached_entry.get("state_patch") or {}).items():
                    state[k] = v
                if cached_art:
                    previous_image = str(cached_art)
                journal["steps"].append(record)
                continue

        started = time.time()
        handler = PLAN_TOOLS.get(tool)
        if handler is None:
            record.update({"ok": False, "error": f"unknown step tool {tool!r}", "known": sorted(PLAN_TOOLS)})
            any_failed = True
            record["ms"] = int((time.time() - started) * 1000)
            journal["steps"].append(record)
            if stop_on_error:
                break
            continue
        try:
            result = handler(step_args)
        except GisdkError as exc:
            result = fail(exc)
        except Exception as exc:  # a step must never kill the run
            result = {"ok": False, "error": {"message": f"{type(exc).__name__}: {exc}"}}
        record["result"] = result
        record["ok"] = bool(result.get("ok"))
        record["cached"] = False
        record["ms"] = int((time.time() - started) * 1000)
        state_patch: dict[str, Any] = {}
        if isinstance(result, dict):
            for key in ("map", "view", "layer", "path", "layers", "search_path", "units"):
                if result.get(key):
                    state[key] = result[key]
                    state_patch[key] = result[key]
            artifact = (
                result.get("path")
                or result.get("image")
                or result.get("out")
                or result.get("matrix")
                or result.get("geojson")
            )
            if artifact:
                state["artifact"] = artifact
                state_patch["artifact"] = artifact
            if step_id:
                step_val = artifact or result.get("map") or result.get("layer") or state.get(step_id)
                state[step_id] = step_val
                state_patch[step_id] = step_val
        else:
            artifact = None
        if expect:
            record["verification"] = verify_step(result, expect, previous_image)
            record["ok"] = record["ok"] and record["verification"]["ok"]
        if record["ok"] and artifact:
            previous_image = artifact
        if record["ok"] and use_cache and fp:
            completed[step_id] = {
                "fingerprint": fp,
                "artifact": artifact,
                "state_patch": state_patch,
                "completed_at": time.time(),
            }
            _save_plan_checkpoint(ckpt_path, ckpt)
        if not record["ok"]:
            any_failed = True
        journal["steps"].append(record)
        if not record["ok"] and stop_on_error:
            break

    journal["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    journal["ok"] = not any_failed
    journal["state"] = state
    journal_path = os.path.join(journal_dir, f"run-{run_id}.json")
    with open(journal_path, "w", encoding="utf-8") as fh:
        fh.write(_strict_dumps(journal, indent=2))
    journal["journal_path"] = journal_path
    if use_cache:
        journal["checkpoint_path"] = ckpt_path
    return journal


def tool_verify_image(args: dict[str, Any]) -> dict[str, Any]:
    path, path_info = resolve_path(_require(args.get("path"), "path"), kind="in")
    expect = args.get("expect") or {}
    previous = args.get("previous")
    prev_resolved, _ = resolve_path(previous, kind="in") if previous else (None, None)
    out = verify(path, expect, prev_resolved)
    out["path_info"] = path_info
    return out


def tool_inspect(args: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": True,
        "capabilities": CAPABILITIES,
        "tools": sorted(PLAN_TOOLS),
        "error_kinds": ERROR_KINDS,
    }


# --------------------------------------------------------------------------- #
# GISDK macros: the way past the late-bound COM wall.
#
# The automation server exposes Macro(name, ui_database, *args), not RunMacro. A macro runs
# inside TransCAD, so it can call the functions COM cannot: Scope, CreateMap, CreateNetwork,
# ShortestPath, GetFieldValues, AddAnnotation and the rest. Two traps shaped this code:
#   1. A failing call opens a modal "Note" box on the hidden window and blocks the caller
#      forever, so every macro body must use `on Error goto failed` - and even then a *type*
#      error still raises the box, which is why there is a watchdog that clicks No for us.
#   2. rscc (the resource compiler shipped with TransCAD) is the cheapest oracle: it warns
#      "Unknown function X" and prints the real arity for everything else.
# --------------------------------------------------------------------------- #

PKG_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MACRO_LIB = os.path.join(PKG_ROOT, "gisdk", "tc_lib.rsc")
UI_DIR = os.path.join(WORKDIR, "_trcad_ui")
UI_DB = os.path.join(UI_DIR, "tc_lib.dbd")
BM_CLICK = 0x00F5
DIALOG_LOG: list[dict[str, Any]] = []
DIALOG_LOCK = threading.Lock()
WATCHDOG: dict[str, Any] = {"started": False, "dismissed": 0, "stop": False}


def _tcw_pid() -> int:
    """Process id of the tcw.exe this session is driving (dialogs belong to it)."""
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq tcw.exe", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=15,
        ).stdout
    except Exception:
        return 0
    for line in out.splitlines():
        parts = [p.strip('"') for p in line.split(",")]
        if parts and parts[0].lower() == "tcw.exe" and len(parts) > 1:
            try:
                return int(parts[1])
            except ValueError:
                continue
    return 0


def _dialog_texts(hwnd: int) -> list[str]:
    texts: list[str] = []
    user32 = ctypes.WinDLL("user32", use_last_error=True)

    def child_cb(child, _):
        buf = ctypes.create_unicode_buffer(2048)
        user32.SendMessageW(child, 0x000D, 2048, ctypes.byref(buf))
        value = buf.value.strip()
        if value and not value.startswith(("\u662f(", "\u5426(", "Yes", "No")):
            texts.append(value)
        return True

    proc = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)(child_cb)
    user32.EnumChildWindows(hwnd, proc, 0)
    return texts


def _dialog_buttons(hwnd: int) -> list[tuple[int, str]]:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    found: list[tuple[int, str]] = []

    def child_cb(child, _):
        text = ctypes.create_unicode_buffer(256)
        user32.SendMessageW(child, 0x000D, 256, ctypes.byref(text))
        cls = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(child, cls, 64)
        if cls.value == "Button":
            found.append((child, text.value.strip()))
        return True

    proc = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)(child_cb)
    user32.EnumChildWindows(hwnd, proc, 0)
    return found


def _dismiss(hwnd: int, buttons: list[tuple[int, str]]) -> str:
    """Click the safest button: No on a debugger prompt, OK on a plain message.

    The button captions are localised, so both the CJK and ASCII spellings are matched.
    """
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    no_words = ("\u5426", "No")
    cancel_words = ("\u53d6\u6d88", "Cancel")
    ok_words = ("\u786e\u5b9a", "OK")
    pick = None
    for handle, text in buttons:
        if text.startswith(no_words) or text.startswith(cancel_words):
            pick = (handle, text)
    if pick is None:
        for handle, text in buttons:
            if text.startswith(ok_words):
                pick = (handle, text)
    if pick is None and buttons:
        pick = buttons[-1]
    if pick is None:
        user32.PostMessageW(hwnd, 0x0010, 0, 0)
        return ""
    user32.PostMessageW(pick[0], BM_CLICK, 0, 0)
    return pick[1]


def sweep_dialogs(pid: int | None = None) -> list[dict[str, Any]]:
    """Read every TransCAD modal box, record its text, and click it away."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    target = _tcw_pid() if pid is None else pid
    captured: list[dict[str, Any]] = []

    def cb(hwnd, _):
        owner = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if target and owner.value != target:
            return True
        cls = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(hwnd, cls, 64)
        if cls.value != "#32770":
            return True
        title = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(hwnd, title, 256)
        entry = {
            "title": title.value,
            "text": _dialog_texts(hwnd),
            "clicked": _dismiss(hwnd, _dialog_buttons(hwnd)),
            "at": time.strftime("%H:%M:%S"),
        }
        captured.append(entry)
        return True

    proc = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)(cb)
    user32.EnumWindows(proc, 0)
    if captured:
        with DIALOG_LOCK:
            DIALOG_LOG.extend(captured)
            DIALOG_LOG[:] = DIALOG_LOG[-40:]
            WATCHDOG["dismissed"] = WATCHDOG.get("dismissed", 0) + len(captured)
    return captured


def _watchdog_loop() -> None:
    while not WATCHDOG.get("stop"):
        try:
            sweep_dialogs()
        except Exception:
            pass
        time.sleep(0.5)


def start_watchdog() -> None:
    """Dismiss TransCAD modal boxes in the background so no call can hang forever."""
    if WATCHDOG.get("started"):
        return
    WATCHDOG["started"] = True
    threading.Thread(target=_watchdog_loop, daemon=True, name="transcad-dialog-watchdog").start()


def rscc_path() -> str:
    program = DRIVER.program() if hasattr(DRIVER, "program") else {}
    exe = (program or {}).get("executable") if isinstance(program, dict) else None
    if exe:
        candidate = os.path.join(os.path.dirname(exe), "rscc.exe")
        if os.path.exists(candidate):
            return candidate
    return ""


def tool_macro_build(args: dict[str, Any]) -> dict[str, Any]:
    """Compile gisdk/tc_lib.rsc into a private UI database the macros can run from."""
    compiler = rscc_path()
    if not compiler:
        return fail({
            "kind": "missing_file",
            "message": "rscc.exe was not found next to the TransCAD executable",
            "hint": "rscc ships with TransCAD; if the program moved, set the path by hand",
        })
    os.makedirs(UI_DIR, exist_ok=True)
    # A UI database that TransCAD has loaded cannot be replaced: its .taf stays locked, so
    # rscc answers from a message box and prints nothing at all. Compiling into a fresh
    # name every time sidesteps the lock entirely, and each new path is a fresh library to
    # TransCAD, so the macros on disk are the macros that run.
    global UI_DB
    name = f"tclib{int(time.time()) % 1000000}"
    UI_DB = os.path.join(UI_DIR, name + ".dbd")
    for stale in sorted(glob.glob(os.path.join(UI_DIR, "tclib*.dbd")))[:-4]:
        try:
            os.remove(stale)
        except OSError:
            pass
    log_path = os.path.join(UI_DIR, name + ".log")
    with open(log_path, "w", encoding="utf-8", errors="replace") as sink:
        proc = subprocess.run(
            [compiler, "-u", name, MACRO_LIB],
            cwd=UI_DIR, stdout=sink, stderr=subprocess.STDOUT, timeout=180,
        )
    try:
        with open(log_path, encoding="utf-8", errors="replace") as fh:
            output = fh.read().strip()
    except OSError:
        output = ""
    # rscc exits 1 when it only prints warnings ("File generated warnings, but
    # compilation succeeded.") - a name scan relies on exactly those warnings, so a
    # non-zero exit is not a failure when the database was written and the compiler
    # says it succeeded.
    succeeded = "compilation succeeded" in output.lower()
    # rscc is unreliable at reporting through a pipe: launched from a process without a
    # console it can exit 1 having printed nothing at all, even though the database was
    # written. A database that appeared and is not empty is the durable evidence.
    wrote_db = os.path.exists(UI_DB) and os.path.getsize(UI_DB) > 0
    ok = wrote_db and (proc.returncode == 0 or succeeded or not output)
    warnings = [line.strip() for line in output.splitlines() if "Warning:" in line]
    silence = "" if output else "rscc printed nothing (no console to write to); success is judged by the database it wrote"
    return {
        "ok": ok,
        "compiler": compiler,
        "library": MACRO_LIB,
        "ui_database": UI_DB,
        "exit_code": proc.returncode,
        "warnings": warnings[:40],
        "output": output[-4000:],
        "note": silence or None,
        "kind": None if ok else "engine_rejected",
        "hint": None if ok else "rscc prints the exact line for every warning; fix and rebuild",
    }


def ensure_macro_db() -> str:
    """Return a UI database that matches the macro library on disk.

    A database built before the last edit is stale: the macro simply would not be in
    it, and the engine answers "Couldn't find macro" instead of anything useful. So the
    library mtime decides, not just the file's existence.
    """
    stale = False
    if os.path.exists(UI_DB):
        try:
            stale = os.path.getmtime(MACRO_LIB) > os.path.getmtime(UI_DB)
        except OSError:
            stale = True
    if os.path.exists(UI_DB) and not stale:
        return UI_DB
    built = tool_macro_build({})
    if not built.get("ok"):
        raise GisdkError("tc_macro", "macro library not built: " + str(built.get("output"))[-300:])
    return UI_DB


def tool_macro(args: dict[str, Any]) -> dict[str, Any]:
    """Run a GISDK macro from gisdk/tc_lib.rsc with the arguments given."""
    name = _require(args.get("name"), "name")
    values = args.get("arguments") or []
    if not isinstance(values, list):
        return fail({
            "kind": "engine_rejected",
            "message": "arguments must be a list",
            "hint": "pass positional values in order, e.g. [\"County\", \"ID\"]",
        })
    db = ensure_macro_db()
    start_watchdog()
    before = len(DIALOG_LOG)
    started = time.time()
    try:
        result = DRIVER.macro(name, db, *values)
    except GisdkError as err:
        payload = fail(err)
        payload["dialogs"] = DIALOG_LOG[before:]
        payload["ui_database"] = db
        return payload
    elapsed = round(time.time() - started, 3)
    out = {
        "ok": not (isinstance(result, (list, tuple)) and len(result) == 2 and result[0] == 0),
        "macro": name,
        "arguments": _arg_summary(values),
        "result": _jsonable(result),
        "seconds": elapsed,
        "ui_database": db,
    }
    with DIALOG_LOCK:
        dialogs = DIALOG_LOG[before:]
    if dialogs:
        out["dialogs"] = dialogs
        out["hint"] = "a dialog was dismissed while running; the macro hit an error it did not catch"
    return out


def tool_matrix_cell(args: dict[str, Any]) -> dict[str, Any]:
    """Read one cell of a .mtx matrix.

    Measured: OpenMatrix gives a Matrix, CreateMatrixCurrency turns it into the Matrix
    Currency that GetMatrixValue accepts, and the row and column arguments are String
    ids - integers answer "Parameter 2 has wrong type ... Expected String, found
    Integer".
    """
    path, info = resolve_path(_require(args.get("path"), "path"))
    if not os.path.exists(path):
        raise GisdkError("tc_matrix_cell", "matrix file not found: %s" % path, kind_override="missing_file")
    row = args.get("row")
    column = args.get("column")
    if row is None or column is None:
        raise GisdkError(
            "tc_matrix_cell",
            "row and column ids are required",
            kind_override="missing_required_argument",
        )
    db = ensure_macro_db()
    start_watchdog()
    before = len(DIALOG_LOG)
    result = DRIVER.macro("tc_matrix_cell", db, os.path.abspath(path), str(row), str(column))
    payload = {
        "ok": True,
        "matrix": os.path.abspath(path),
        "row": str(row),
        "column": str(column),
        "value": _jsonable(result[1]) if isinstance(result, (list, tuple)) and len(result) == 2 else _jsonable(result),
        "path_info": info,
        "ui_database": db,
    }
    if isinstance(result, (list, tuple)) and len(result) == 2 and result[0] == 0:
        payload["ok"] = False
        payload["kind"] = "engine_rejected"
        payload["hint"] = "the row or column id is not in this matrix; ids are labels, not positions"
    with DIALOG_LOCK:
        dialogs = DIALOG_LOG[before:]
    if dialogs:
        payload["dialogs"] = dialogs
        payload["ok"] = False
        payload["hint"] = dialogs[-1]["text"][0].split("\n")[0]
    return payload


def tool_dialogs(args: dict[str, Any]) -> dict[str, Any]:
    """List (and optionally dismiss) TransCAD modal dialogs."""
    action = (args.get("action") or "list").lower()
    if action == "clear":
        with DIALOG_LOCK:
            DIALOG_LOG.clear()
        return {"ok": True, "cleared": True}
    found = sweep_dialogs() if action in ("sweep", "dismiss") else []
    with DIALOG_LOCK:
        log = list(DIALOG_LOG)
    return {
        "ok": True,
        "dismissed_now": found,
        "watchdog_running": bool(WATCHDOG.get("started")),
        "dismissed_total": WATCHDOG.get("dismissed", 0),
        "log": log[-12:],
        "windows": [w.get("title") for w in _transcad_windows()],
    }


def tool_layer_records(args):
    """Read record values, not just field names.

    Row handles come from LocateNearestRecords, which is why this has to go through a
    macro: the COM path has no way to obtain one. With x/y the search starts at that
    point, otherwise at the centre of the layer's own scope, so callers do not need to
    know the map projection.
    """
    layer = args.get("layer")
    if not layer:
        return fail({"kind": "missing_required_argument", "message": "layer is required", "hint": "pass a layer name exactly as tc_list_layers reports it"})
    limit = int(args.get("limit") or 10)
    if limit < 1:
        return fail({"kind": "engine_rejected", "message": "limit must be at least 1"})
    x = args.get("x")
    y = args.get("y")
    from_point = x is not None and y is not None
    macro = "tc_layer_values" if from_point else "tc_layer_rows"
    db = ensure_macro_db()
    try:
        if from_point:
            result = DRIVER.macro(macro, db, layer, x, y, limit)
        else:
            result = DRIVER.macro(macro, db, layer, limit)
    except GisdkError as mac_err:
        if "couldn't find macro" not in mac_err.message.lower():
            raise
        # The library on disk knows this macro but the loaded UI database predates it:
        # rebuild once and retry, instead of telling the caller to run tc_macro_build.
        tool_macro_build({})
        db = UI_DB
        if from_point:
            result = DRIVER.macro(macro, db, layer, x, y, limit)
        else:
            result = DRIVER.macro(macro, db, layer, limit)
    code = result[0] if isinstance(result, (list, tuple)) and result else None
    if code != 1:
        return fail({
            "kind": "engine_rejected",
            "message": "the macro could not read records from %r" % str(layer),
            "hint": "a layer needs an open map window that carries it; check tc_list_layers",
            "function": "Macro(tc_layer_values)",
        })
    count = int(result[1]) if len(result) > 1 else 0
    rows = result[2] if len(result) > 2 and result[2] else []
    fields = [pair[0] for pair in rows[0]] if rows else []
    return {
        "ok": True,
        "layer": layer,
        "record_count": count,
        "field_count": len(fields),
        "fields": fields,
        "records": [[pair[1] for pair in row] for row in rows],
        "searched_from": "x/y" if from_point else "layer scope centre",
        "ui_database": db,
    }


def _shapefile_survey(path: str) -> dict[str, Any]:
    """Read a .shp header and count records, so an export is judged by its bytes."""
    survey: dict[str, Any] = {"exists": os.path.exists(path), "bytes": 0, "shapes": None,
                              "shape_type": None, "bbox": None, "error": None}
    if not survey["exists"]:
        return survey
    survey["bytes"] = os.path.getsize(path)
    try:
        with open(path, "rb") as handle:
            head = handle.read(100)
            if len(head) < 100:
                survey["error"] = "file shorter than a shapefile header"
                return survey
            # the ESRI header stores the shape type little-endian (a big-endian read
            # of type 5 shows up as 83886080, which is how this was caught)
            survey["shape_type"] = struct.unpack("<i", head[32:36])[0]
            survey["bbox"] = [round(v, 6) for v in struct.unpack("<4d", head[36:68])]
            shapes = 0
            while True:
                record_header = handle.read(8)
                if len(record_header) < 8:
                    break
                content_words = struct.unpack(">i", record_header[4:8])[0]
                handle.seek(content_words * 2, os.SEEK_CUR)
                shapes += 1
            survey["shapes"] = shapes
    except OSError as exc:  # a truncated file is still worth reporting, not raising
        survey["error"] = "%s: %s" % (type(exc).__name__, exc)
    return survey


def _rewrite_shapefile(path: str) -> dict[str, Any]:
    """Hand the exported shapes to scripts/shp_rewrite.py so the set carries a .dbf.

    TransCAD's importer refuses the files ExportShapefile writes, and our own writer used to
    emit record bodies without the numpoints field, which imported as an empty table. Both are
    covered now, so a rewritten set is the way geometry can leave and come back.
    """
    script = os.path.join(PKG_ROOT, "scripts", "shp_rewrite.py")
    target = path[:-4] + "_rw.shp"
    if not os.path.exists(script):
        return {"ok": False, "reason": "shp_rewrite.py is missing", "script": script}
    proc = subprocess.run([sys.executable, script, path, target],
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=180)
    payload: dict[str, Any] = {"ok": False, "script": script, "target": target,
                               "returncode": proc.returncode}
    text = (proc.stdout or "").strip().splitlines()
    if text:
        try:
            payload.update(json.loads(text[-1]))
        except ValueError:
            payload["stdout"] = (proc.stdout or "")[-400:]
    if proc.stderr:
        payload["stderr"] = proc.stderr.strip()[-400:]
    if payload.get("ok"):
        payload["note"] = ("imported back with ImportShapefile during testing: 1329 records; "
                          "use this set, not the raw export, for a round trip. The .dbf carries "
                          "GID/PARTS/POINTS/LENGTH_KM computed from the same shapes; TransCAD's "
                          "importer rebuilds its own ID/Length/Dir table, so those columns serve "
                          "external GIS consumers, not a re-import")
    return payload


def tool_export_shapefile(args: dict[str, Any]) -> dict[str, Any]:
    layer = args.get("layer")
    if not layer:
        raise GisdkError("ExportShapefile", "required argument 'layer' is missing",
                         kind_override="missing_required_argument")
    if not args.get("path"):
        raise GisdkError("ExportShapefile", "required argument 'path' is missing",
                         kind_override="missing_required_argument")
    path, info = resolve_path(args["path"], kind="file")
    if not path.lower().endswith(".shp"):
        raise GisdkError("ExportShapefile", "path must end in .shp; got %r" % path,
                         kind_override="unsupported_file_type",
                         hint="TransCAD appends .shp and .shx itself and writes no .dbf")
    # ExportShapefile writes nothing at all when the folder is missing (measured), so the
    # caller should not have to create it first.
    parent = os.path.dirname(path)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
        info = dict(info or {})
        info["directory_created"] = True
    db = ensure_macro_db()
    try:
        result = DRIVER.macro("tc_export_shp", db, layer, path)
    except GisdkError as mac_err:
        if "couldn't find macro" not in mac_err.message.lower():
            raise
        tool_macro_build({})
        db = UI_DB
        result = DRIVER.macro("tc_export_shp", db, layer, path)
    code = result[0] if isinstance(result, (list, tuple)) and result else None
    if code != 1:
        return fail({
            "kind": "engine_rejected",
            "message": "ExportShapefile refused layer %r" % str(layer),
            "hint": "the layer has to be open in a map window; check tc_list_layers",
            "function": "ExportShapefile",
        })
    base = path[:-4]
    files = []
    for suffix in (".shp", ".shx", ".dbf"):
        candidate = base + suffix
        if os.path.exists(candidate):
            files.append({"path": candidate, "bytes": os.path.getsize(candidate)})
    survey = _shapefile_survey(path)
    payload: dict[str, Any] = {
        "ok": survey["exists"] and (survey["shapes"] or 0) > 0,
        "layer": layer,
        "path": path,
        "path_info": info,
        "files": files,
        "shapes": survey["shapes"],
        "shape_type": survey["shape_type"],
        "bbox": survey["bbox"],
        "attributes_written": any(f["path"].endswith(".dbf") for f in files),
        "ui_database": db,
    }
    if not payload["attributes_written"]:
        payload["note"] = ("measured on this build: ExportShapefile writes .shp + .shx only. "
                          "An attribute table has to be attached by the caller.")
    if survey["error"]:
        payload["read_error"] = survey["error"]
    if args.get("rewrite"):
        payload["rewritten"] = _rewrite_shapefile(path)
    return payload


def _verify_csv_integrity(csv_path: str) -> dict[str, Any]:
    """Validate exported FFB CSV has real rows and no >1e15 alignment garbage."""
    import csv as _csv

    if not os.path.exists(csv_path) or os.path.getsize(csv_path) == 0:
        return {"data_integrity_ok": False, "rows": 0, "columns": 0, "garbage_hits": 0}
    with open(csv_path, "r", encoding="utf-8-sig", errors="replace") as fh:
        reader = _csv.reader(fh)
        header = next(reader, [])
        rows = [r for r in reader if any(cell.strip() for cell in r)]
    garbage_hits = 0
    for row in rows[:50]:
        for cell in row:
            try:
                if abs(float(cell)) > 1e15:
                    garbage_hits += 1
            except ValueError:
                pass
    return {
        "data_integrity_ok": len(rows) > 0 and garbage_hits == 0,
        "rows": len(rows),
        "columns": len(header),
        "header": header,
        "garbage_hits": garbage_hits,
    }


def tool_export_table(args: dict[str, Any]) -> dict[str, Any]:
    """Write attribute values, matrix cells, or a native FFB (.bin/.DCB) table to UTF-8 CSV.

    kind="layer"  -> layer, limit (default 200), optional x/y search point
    kind="matrix" -> source (a .mtx file), rows[], columns[]
    kind="ffb"    -> source (a .bin or sibling .dbd file); opens via COM OpenTable("FFB")
                     and exports the full table with ExportView("CSV") without a map window.
    The CSV is UTF-8 with a BOM so Excel opens CJK column headers correctly.
    """
    import csv

    kind = (args.get("kind") or "layer").strip().lower()
    path, path_info = resolve_path(_require(args.get("path"), "path"), kind="out")

    if kind == "ffb":
        raw_src = _require(args.get("source"), "source")
        src, src_info = resolve_path(str(raw_src), kind="in")
        if src.lower().endswith(".dbd"):
            sibling_bin = os.path.splitext(src)[0] + ".bin"
            if os.path.exists(sibling_bin):
                src = sibling_bin
            elif os.path.exists(os.path.splitext(src)[0] + ".BIN"):
                src = os.path.splitext(src)[0] + ".BIN"
        if not os.path.exists(src):
            raise GisdkError("OpenTable", f"FFB table file not found: {src}", kind_override="missing_file")
        folder = os.path.dirname(path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        raw_out = path + ".raw.csv"
        view = None
        try:
            view = DRIVER.call("OpenTable", "DSH_FFB_Export", "FFB", [src, None])
            if not view:
                raise GisdkError("OpenTable", f"OpenTable returned null for {src}", kind_override="engine_rejected")
            DRIVER.call("ExportView", f"{view}|", "CSV", raw_out, None, [["CSV Header", "True"]])
        finally:
            if view:
                DRIVER.try_call("CloseView", view)
        # Re-encode to UTF-8 with BOM for consistent Excel/CJK handling
        with open(raw_out, "r", encoding="gbk", errors="replace") as src_fh:
            text = src_fh.read()
        try:
            os.remove(raw_out)
        except OSError:
            pass
        with open(path, "w", encoding="utf-8-sig", newline="") as dst_fh:
            dst_fh.write(text)
        integrity = _verify_csv_integrity(path)
        return {
            "ok": bool(integrity["data_integrity_ok"]),
            "kind": "ffb",
            "source": src,
            "path": path,
            "path_info": path_info,
            "source_path_info": src_info,
            "columns": integrity.get("header") or [],
            "rows_written": integrity["rows"],
            "bytes": os.path.getsize(path) if os.path.exists(path) else 0,
            "integrity": integrity,
        }

    def _run_macro(name: str, *call_args: Any) -> Any:
        try:
            return DRIVER.macro(name, ensure_macro_db(), *call_args)
        except GisdkError as exc:
            if "couldn't find macro" not in exc.message.lower():
                raise
            tool_macro_build({})
            return DRIVER.macro(name, ensure_macro_db(), *call_args)

    if kind == "layer":
        layer = _require(args.get("layer"), "layer")
        limit = int(args.get("limit") or 200)
        if args.get("x") is not None and args.get("y") is not None:
            px, py = int(args["x"]), int(args["y"])
            result = _run_macro("tc_layer_values", layer, px, py, limit)
        else:
            # Use the layer's own scope centre (tc_layer_rows) rather than Coord(0, 0),
            # which can return null when map units or projection exclude (0, 0).
            result = _run_macro("tc_layer_rows", layer, limit)
        # Measured shape: [1, row_count, rows] where each row is a list of
        # [field_name, value] pairs -- not a flat value list.
        if not isinstance(result, (list, tuple)) or len(result) < 3 or result[0] != 1:
            return fail(GisdkError("tc_layer_values", "macro returned no rows",
                                   kind_override="engine_rejected"))
        records = [r for r in (result[2] or []) if isinstance(r, (list, tuple)) and r]
        columns = [str(pair[0]) for pair in records[0]] if records else []
        rows = [[pair[1] for pair in row] for row in records]
    elif kind == "matrix":
        source = _require(args.get("source"), "source")
        row_ids = [str(r) for r in (args.get("rows") or [])]
        col_ids = [str(c) for c in (args.get("columns") or [])]
        if not row_ids or not col_ids:
            raise GisdkError("tc_export_table", "kind=matrix needs rows and columns",
                             kind_override="missing_required_argument")
        result = _run_macro("tc_matrix_rows", source, row_ids, col_ids)
        if not isinstance(result, (list, tuple)) or len(result) < 2 or result[0] != 1:
            return fail(GisdkError("tc_matrix_rows", "macro returned no values",
                                   kind_override="engine_rejected"))
        columns = ["row"] + col_ids
        rows = []
        for index, row_id in enumerate(row_ids):
            values = result[1][index] if index < len(result[1]) else []
            rows.append([row_id, *(values or [])])
    else:
        raise GisdkError("tc_export_table", "kind must be 'layer' or 'matrix'",
                         kind_override="unsupported_file_type")

    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(columns)
        writer.writerows(rows)
    return {
        "ok": True,
        "kind": kind,
        "path": path,
        "path_info": path_info,
        "columns": columns,
        "rows_written": len(rows),
        "bytes": os.path.getsize(path),
        "ui_database": UI_DB,
    }


PLAN_TOOLS.update({
    "export_table": tool_export_table,
    "style_overlay": tool_style_overlay,
    "matrix_create": tool_matrix_create,
    "set_layer_visibility": tool_set_layer_visibility,
    # registered after their definitions: the literal above is built at import time
    "macro_build": tool_macro_build,
    "macro": tool_macro,
    "dialogs": tool_dialogs,
    "frame_layer": tool_frame_layer,
    "zoom_scope": tool_zoom_scope,
    "matrix_cell": tool_matrix_cell,
    "matrix_create": tool_matrix_create,
    "matrix_set": tool_matrix_set,
    "matrix_values": tool_matrix_values,
    "set_layer_visibility": tool_set_layer_visibility,
    "layer_records": tool_layer_records,
    "export_shapefile": tool_export_shapefile,
    "image_text": tool_image_text,
    "functions": tool_functions,
    "area_draw": tool_area_draw,
    "rename_layer": tool_rename_layer,
})


CAPABILITIES = {
    "verified_on_this_machine": {
        "connect": "TransCAD.AutomationServer late-bound dispatch",
        "GetProgram": "returns (exe, product, edition, build, version, ...)",
        "GetMapNames": "() -> every open map window, including suffixed duplicates",
        "SetSearchPath": "single string, ';'-separated directories",
        "SetMapUnits": "e.g. Miles",
        "OpenMap": "(path, null) -> map name. Measured: .map only",
        "GetMapLayers": "(map, null) -> (layers..., ?, ?)",
        "GetLayerNames": "() -> open layer names",
        "GetLayerInfo": "(layer) -> (type, viewtype, path, ... fields)",
        "GetFields": "(layer, null) -> field names",
        "GetRecordCount": "(layer, null) -> integer",
        "AddLayer": "(map, layer, geo_file.dbd, layer_in_file, null) -> added layer name",
        "ImportShapefile": "(shp, out.dbd, null) -> writes a .dbd family; the only working .shp entry point",
        "GetViewNames": "() -> every open view name, including added layers",
        "GetFileInfo": "(path) -> (name, kind, access, hidden, system, bytes, date, time)",
        "GetTableNames": "(arg) -> (None,) for a .dbd path; this build exposes no table list",
        "SetProjection": "(view, 'LatLong') -> 'SetProjection returned an error. (0)'; projection control is unproven",
        "GetDistance": "(Coord, Coord) -> a number in raw coordinate units: GetDistance(Coord(0,0), Coord(34000000,29000000)) returned 190278283.32, i.e. 19.03 degrees of the 1e-7 grid, not a distance in miles",
        "SetRecord": "(view, row handle) is type-accepted and answers null; the row still has to come from a selection",
        "ZoomMap": "(map, numeric factor)",
        "RedrawMap": "(map)",
        "SetWindowSizePixels": "('Map|<name>', w, h)",
        "SaveMapToImage": "(map, out.<ext>, format, null) -> real pixels. Formats measured: BITMAP, PNG, JPEG, GIF, TIFF (EMF answers 'Unknown type: EMF.')",
        "SaveMap": "(map, out.map, null)",
        "CloseMap": "(map)",
    },
    "argument_contracts_measured": {
        "AddLayer": "arg3 must be .dbd (a .bin answers 'Unknown type: .BIN.'), arg4 is a table name inside the .dbd, arg5 must be null (true/false/0/1/'yes' answer 'Parameter 5 has wrong type')",
        "AddLayer arg4": "must be the feature table name recorded in the .des descriptor at byte 1659, not the layer name and not the file stem: an imported shapefile keeps 'Line' there, so passing 'Roads' answers 'AddLayer returned an error. (1)' - the same sentence a wrong name always gets, which is why the failure looked like it happened before name lookup",
        "where names live": ".dbd header (256 bytes, then fixed slots) holds only companion file names; the layer name, node table and feature table are in the .des at bytes 1140 / 1243 / 1659 (measured on MAHighways, Amarillo Streets and an imported Roads)",
        "OpenMap": "opens .map only; .shp/.dbd answer 'OpenMap returned an error. (0)'. A locked data set answers 'is being written to by another user' first, so a lock can masquerade as a format problem",
        "Coord": "takes integers in 1e-7 degrees: Coord(37757563, -122437162) works, Coord(1.7, 1.45) answers 'Parameter 1 has wrong type'",
        "CreateMap": "arg2 must be a native Scope object; strings, ints, paths and units all answer 'Parameter 2 has wrong type'",
        "SelectByQuery": "arg3 must be a string; any string then answers 'SelectByQuery returned an error. (0)'",
        "GetRecordValues": "arg2 must be a row handle from a selection; a row number answers 'Invalid row handle: 1.'",
        "GetFieldValues": "arg1 is not a layer name; every string form answers 'Parameter 1 has wrong type'",
    },
    "rejected_by_this_build": {
        "creating a map from scratch": "CreateMap needs a native Scope; Scope(...) answers 'The Python instance can not be converted to a COM object' for 9 argument forms, CreateObject is undefined, and CreateGeoFile does not exist",
        "SelectByQuery": "'returned an error. (0)' for all 9 bodies tried (bare, bracketed, SQL-like, quoted values)",
        "record bodies": "GetRecordValues needs a handle from a selection, and selections are rejected - so fields and counts work, rows do not",
        "AddAnnotation": "(view, text, coord) passes argument checks then fails with error (0)",
        "CreateLegend": "argument types not resolvable",
        "CreateTheme": "classification-method code rejected for 0..12",
        "CreateTable": "requires GISDK named arguments ('Required argument Type is missing'), unreachable positionally",
        "geometry primitives": "no CreatePoint/CreateLine/CreateFeature; AddPoints/AddLink/DrawLine exist but need a COM view object",
        "style functions": "SetLineStyle needs a non-string arg2; SetLineWidth answers error (1)",
        "network and matrix construction": (
            "createNetwork (6 args) and CreateRouteSystem (4) exist but stop at 'Cannot create file "
            "<layer>, location might be read-only'; CreateMatrix rejects its first argument whatever "
            "form it takes, so an OD matrix cannot be made through this bridge. ShortestPath (4 args), "
            "LocateNearestRecords (3), rh2id (1), GetPoint (1) and AddNode/AddLink exist but every one "
            "needs a view or point object this bridge cannot build"
        ),
    },
    "composition_path": (
        "A new drawing is made by composing existing data instead of creating an empty map: "
        "tc_open_map on a base .map, tc_add_layer with a .dbd, tc_redraw, tc_export_image, "
        "tc_save_map to a new file. This path is end-to-end verified."
    ),
    "drawing_path": (
        "Geometry is authored outside the application and imported, because this build exposes no "
        "drawing primitive of its own. tc_draw_network does the whole chain in one call: "
        "scripts/make_routes.py compiles a JSON network into shapefiles (one file set per class "
        "when split_by is set), ImportShapefile converts each set to a .dbd, geofile_layout reads "
        "the feature table name out of the .des, and AddLayer stacks it on the target map. "
        "Verified end to end: 12 links -> 3 file sets -> 3 .dbd -> 3 layers."
    ),
    "image_drawing_path": (
        "Drawing over imagery: tc_raster_to_lines traces centrelines from a tile or screenshot "
        "(mask -> close -> thin -> split at junctions -> simplify), tc_geo_pixels converts between "
        "mosaic pixels and lon/lat, tc_make_taz cuts zones with centroids and connectors, "
        "tc_draw_features turns user GeoJSON into layers, and tc_analysis runs shortest paths plus "
        "all-or-nothing assignment. Verified: 1280x1280 tile -> 866 polylines / 35.61 km -> "
        "16 zones / 16 centroids / 16 connectors -> 4 layers confirmed -> 941 nodes, 45 OD pairs, "
        "179 loaded links. Two rules learned from failures: PolyLine/Polygon records need their own "
        "bbox or ImportShapefile raises a modal (the call times out instead of erroring), and "
        "tc_analysis must fuse segment ends (snap_m) or it reports 0 trips assigned."
    ),
    "gui_fallback": {
        "the window exists": "tcw.exe owns a tcFrame window even when the automation server started it; it is only hidden, so tc_activate brings the real GUI window forward and reports whether it reached the foreground",
        "capture": "tc_screenshot uses ImageGrab when focused and automatically falls back to PrintWindow + GetDIBits when covered or hidden, returning real pixels and pixel stats",
        "what the GUI adds": "dialogs the GISDK surface refuses: per-view selection queries, CreateNetwork, CreateMap, thematic maps, style editors. A person clicks them; the plugin reads the result back with GetViewNames / GetMapLayers / tc_export_image",
        "measured_limits": "the frame has no menu bar (GetMenu is null), ShowDbox answers 0x80010105 'RPC server is busy' from this COM client, RunUIMacro/RunMacro are not reachable as GISDK Functions, and createNetwork answers 'Cannot create file <layer>, location might be read-only' while the layer file is locked by an open map",
        "clicking": "coordinate clicking is not dependable here: the harness chat window takes the foreground, so SetCursorPos + mouse_event landed on the chat, not the map",
    },
    "workaround": "tc_call reaches every other GISDK function by name; tc_signature reveals min/max arity from the engine's own error text; errors carry a kind, the arguments sent, and a hint.",
}


# ---------------------------------------------------------------------------
# Tool schemas
# ---------------------------------------------------------------------------

S = lambda desc: {"type": "string", "description": desc}  # noqa: E731
N = lambda desc: {"type": "number", "description": desc}  # noqa: E731
A = lambda desc: {"type": "array", "items": {"type": "object"}, "description": desc}  # noqa: E731
O = lambda desc: {"type": "object", "description": desc}  # noqa: E731

TOOLS: list[dict[str, Any]] = [
    {
        "name": "tc_status",
        "description": "Report the TransCAD connection: automation ProgID, executable, version, every open map (from GetMapNames), current layers, search path, units and the workspace that relative paths resolve against. Call this first in a session.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "handler": tool_status,
    },
    {
        "name": "tc_inspect",
        "description": "Return this server's capability manifest: which GISDK functions were verified by real calls on this machine, which are rejected by this build, and the step tools available to tc_plan_run.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "handler": tool_inspect,
    },
    {
        "name": "tc_reset",
        "description": "Release the COM reference so the next call reconnects to TransCAD, and clean stale %LOCALAPPDATA%\\Temp\\TransCAD\\~* temp locks. Use after TransCAD was restarted or crashed.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "clean_temp": {"type": "boolean", "description": "clean stale TransCAD temp artifacts, default true"},
            },
            "additionalProperties": False,
        },
        "handler": tool_reset,
    },
    {
        "name": "tc_signature",
        "description": "Ask the engine for a GISDK function's argument arity. Returns exists=false for unknown names, or min/max integers parsed from TransCAD's own error text (the raw '4 to 5,' string is also included).",
        "inputSchema": {
            "type": "object",
            "properties": {"function": S("GISDK function name, e.g. SaveMapToImage")},
            "required": ["function"],
            "additionalProperties": False,
        },
        "handler": tool_signature,
    },
    {
        "name": "tc_call",
        "description": "Call any GISDK function by name with positional arguments. This is the escape hatch for everything the named tools do not wrap; coordinates are [x, y] arrays.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "function": S("GISDK function name"),
                "args": {"type": "array", "description": "Positional arguments; use null for omitted optional positions"},
            },
            "required": ["function"],
            "additionalProperties": False,
        },
        "handler": tool_call,
    },
    {
        "name": "tc_run_macro",
        "description": "Run a GISDK macro through AutomationServer.RunMacro. The macro must already exist in a loaded resource, otherwise TransCAD answers 'Function undefined'.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "macro": S("macro name"),
                "resource": S("resource name, optional"),
                "args": {"type": "array", "description": "Macro arguments"},
            },
            "required": ["macro"],
            "additionalProperties": False,
        },
        "handler": tool_run_macro,
    },
    {
        "name": "tc_macro_build",
        "description": "Compile gisdk/tc_lib.rsc into a private UI database with rscc. Every tc_macro call needs this database; rebuilding picks up edits to the library.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "handler": tool_macro_build,
    },
    {
        "name": "tc_macro",
        "description": "Run a GISDK macro from the compiled library through AutomationServer.Macro(name, database, *arguments). This is the route to what the late-bound COM surface refuses: Scope, CreateMap, CreateNetwork, ShortestPath, GetFieldValues, AddAnnotation and the rest run inside TransCAD.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": S("macro name, e.g. tc_ping or tc_rec_count"),
                "arguments": {"type": "array", "description": "Positional arguments in macro order", "items": {}},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
        "handler": tool_macro,
    },
    {
        "name": "tc_dialogs",
        "description": "List or dismiss TransCAD's modal dialogs. A failing GISDK call opens a 'Note' box on the hidden window and blocks the caller; the server runs a watchdog that reads and clicks these away, and this tool shows what it caught.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "sweep", "dismiss", "clear"], "description": "list (default) reports the log, sweep also dismisses anything pending, clear empties the log"},
            },
            "additionalProperties": False,
        },
        "handler": tool_dialogs,
    },
    {
        "name": "tc_set_search_path",
        "description": "Set the directory search path used to resolve the data files a .map references. A map that opens with 'Cannot find geographic file' needs this.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "paths": {"type": ["array", "string"], "items": {"type": "string"}, "description": "Directories, as an array or a ';'-separated string"},
            },
            "required": ["paths"],
            "additionalProperties": False,
        },
        "handler": tool_set_search_path,
    },
    {
        "name": "tc_set_units",
        "description": "Set the working map units (Miles, Kilometers, Feet, Meters ...).",
        "inputSchema": {
            "type": "object",
            "properties": {"units": S("unit name as TransCAD spells it")},
            "required": ["units"],
            "additionalProperties": False,
        },
        "handler": tool_set_units,
    },
    {
        "name": "tc_open_map",
        "description": "Open a .map file and return its name, view id and layer list. Relative paths resolve against the work directory reported by tc_status.workdir. Opening the same file twice is avoided unless reuse is false, because TransCAD appends ':2', ':3' to the map name each time.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": S("path to the .map file; relative paths resolve against tc_status.workdir"),
                "search_path": {"type": ["array", "string"], "description": "optional directories to set before opening"},
                "units": S("optional map units to set before opening"),
                "reuse": {"type": "boolean", "description": "default true: return the already-open window instead of opening a duplicate"},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
        "handler": tool_open_map,
    },
    {
        "name": "tc_close_map",
        "description": "Close an open map window by map name.",
        "inputSchema": {
            "type": "object",
            "properties": {"map": S("map name returned by tc_open_map")},
            "required": ["map"],
            "additionalProperties": False,
        },
        "handler": tool_close_map,
    },
    {
        "name": "tc_close_all_maps",
        "description": "Close every map window GetMapNames reports, so a run starts from a clean state and no ':2', ':3' duplicates pile up.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "handler": tool_close_all_maps,
    },
    {
        "name": "tc_list_layers",
        "description": "List the layers of one map, or the layers currently loaded in the session when map is omitted.",
        "inputSchema": {
            "type": "object",
            "properties": {"map": S("map name; omit for the whole session")},
            "additionalProperties": False,
        },
        "handler": tool_list_layers,
    },
    {
        "name": "tc_layer_info",
        "description": "Describe a layer: geographic type, backing file, field names and record count.",
        "inputSchema": {
            "type": "object",
            "properties": {"layer": S("layer name")},
            "required": ["layer"],
            "additionalProperties": False,
        },
        "handler": tool_layer_info,
    },
    {
        "name": "tc_set_layer_visibility",
        "description": "Show or hide one layer and redraw, so the change actually reaches the next export. Measured: hiding Highway drops the export from 213 317 B / 3 145 colours to 92 737 B / 1 323 colours - the picture only changes after RedrawMap, which is why the same call looked inert before. The engine argument must be the string 'No' or 'Yes'.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "layer": S("layer name, exactly as tc_list_layers reports it"),
                "visible": {"type": "boolean",
                            "description": "true shows the layer, false hides it; default true"},
                "map": S("map name to redraw; omit to change the flag without redrawing"),
                "redraw": {"type": "boolean",
                           "description": "redraw after the change (default true)"},
            },
            "required": ["layer"],
            "additionalProperties": False,
        },
        "handler": tool_set_layer_visibility,
    },
    {
        "name": "tc_add_layer",
        "description": "Add a .dbd geographic file to a map as a named layer. Measured contract: the file must be .dbd and the engine's trailing flag must be null. layer_in_file is the feature table name inside the .dbd, which is read from the .des descriptor; omit it and the server resolves it (an imported shapefile keeps 'Line' there, which is why the file stem answers 'returned an error. (1)').",
        "inputSchema": {
            "type": "object",
            "properties": {
                "map": S("map name"),
                "layer": S("layer name to create"),
                "file": S("path to a .dbd file (relative paths resolve against tc_status.workdir)"),
                "layer_in_file": S("feature table name inside the .dbd; omit to read it from the .des descriptor"),
            },
            "required": ["map", "layer", "file"],
            "additionalProperties": False,
        },
        "handler": tool_add_layer,
    },
    {
        "name": "tc_coord_distance",
        "description": "Measure between two points with the engine's own GetDistance. Coordinates are integers in 1e-7 degrees (Coord(37757563, -122437162) means 37.757563, -122.437162). The result is in raw coordinate units, so on lat/long data divide by 1e7 for degrees; the session's unit label is echoed but not applied. This is the only geometry call that works without a view object.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "x1": N("first point x, integer in 1e-7 degrees"),
                "y1": N("first point y, integer in 1e-7 degrees"),
                "x2": N("second point x, integer in 1e-7 degrees"),
                "y2": N("second point y, integer in 1e-7 degrees"),
                "unit": S("unit label to echo back; defaults to the current map units"),
            },
            "required": ["x1", "y1", "x2", "y2"],
            "additionalProperties": False,
        },
        "handler": tool_coord_distance,
    },
    {
        "name": "tc_geofile_info",
        "description": "Inspect a .dbd without opening it: side files, lock state, and the layer name, node table and feature table recorded in its .des descriptor, plus the layer_in_file to pass to tc_add_layer.",
        "inputSchema": {
            "type": "object",
            "properties": {"file": S("path to a .dbd file")},
            "required": ["file"],
            "additionalProperties": False,
        },
        "handler": tool_geofile_info,
    },
    {
        "name": "tc_import_shapefile",
        "description": "ImportShapefile(shp, out.dbd, null) and read back what it created, including the feature table name tc_add_layer needs. This is the only working way to get a .shp into TransCAD from code.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "shp": S("path to the .shp to import"),
                "dbd": S("path of the .dbd to create"),
            },
            "required": ["shp", "dbd"],
            "additionalProperties": False,
        },
        "handler": tool_import_shapefile,
    },
    {
        "name": "tc_draw_network",
        "description": "Draw a route network from a JSON spec: compile it to shapefiles (one file set per value of split_by, so classes can be styled apart), import each set with ImportShapefile, and optionally stack the layers on a map. This is how geometry gets into TransCAD from code - the build has no direct drawing primitive.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "spec": S("network JSON: {nodes: {id: [lon, lat]}, links: [{id, from, to, klass, lanes, volume, capacity, speed, via}]}"),
                "out": S("output .shp path or directory; default routes/<spec>.shp"),
                "split_by": S("link attribute to split into one file set per value; default 'klass', empty string for a single file"),
                "map": S("optional map name to stack the new layers onto"),
                "layer_prefix": S("prefix for the created layer names"),
                "dbd_dir": S("directory for the imported .dbd files; default next to the .shp"),
                "coord_scale": S("coordinate factor applied before writing the shapefile; default "
                                 "auto writes whole degrees unchanged. Values >= 1e5 are refused "
                                 "unless allow_scaled=true because 1e9-scale coordinates import as "
                                 "0 records and crash SaveMapToImage (-2147417851)"),
                "allow_scaled": {"type": "boolean", "description": "override the coord_scale >= 1e5 safety guard"},
                "frame": {"type": "boolean",
                          "description": "frame the window on the last added layer (default true); "
                                         "without it an export shows the basemap only, because "
                                         "AddLayer keeps the map's own scope"},
            },
            "required": ["spec"],
            "additionalProperties": False,
        },
        "handler": tool_draw_network,
    },
    {
        "name": "tc_raster_to_lines",
        "description": "Trace road centrelines from a screenshot or a map tile. The image is masked by colour, closed so the two edges of a road casing fuse, thinned to one-pixel lines, split into polylines at junctions and simplified. Pass the mosaic JSON from the tile fetcher so the output is georeferenced.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image": S("raster to trace (screenshot or downloaded tile mosaic)"),
                "geo": S("mosaic JSON holding bounds + pixel size; omit for pixel-space output"),
                "out": S("output JSON of polylines; default draw/lines.json"),
                "mask": S("'roads' (warm saturated pixels) or 'dark' (ink on paper)"),
                "close": N("morphological closing radius that fuses road casings; default 2"),
                "epsilon": N("Douglas-Peucker tolerance in pixels; default 1.5"),
            },
            "required": ["image"],
            "additionalProperties": False,
        },
        "handler": tool_raster_to_lines,
    },
    {
        "name": "tc_make_taz",
        "description": "Cut hierarchical traffic analysis zones (with Pole of Inaccessibility + POI interior centroids, compliant mid-link k=1..4 connectors, sliver merge, oversized subdivision, and External TAZs) OR apply incremental interactive edits (merge, split, rewire_connector) on an existing <stem>.json TAZ bundle.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "zones": S("GeoJSON polygons to use as zone boundaries instead of a grid"),
                "from_roads": S("road network JSON; cut one zone per block enclosed by it"),
                "boundary_classes": {
                    "oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}],
                    "description": "road/barrier classes used to cut TAZ faces (e.g. 'Expressway,Arterial,Water,Rail' or 'all'); auto-hierarchical when omitted",
                },
                "barriers": S("GeoJSON of physical barriers (rivers, railways) to drop barrier void faces and forbid barrier-crossing connectors"),
                "profile": S("scene density profile name (cbd_high_density|urban_mixed|suburban_newtown|river_barrier_corridor) or JSON path"),
                "scorer": S("learned logistic edge/connector scorer JSON (e.g. profiles/learned_scorers.json)"),
                "min_area_km2": N("auto-merge sliver zones smaller than this area (km2); default 0.6 in from_roads mode (0 disables)"),
                "max_area_km2": N("auto-subdivide oversized zones larger than this area (km2) via interior roads or orthogonal bisection"),
                "poi_weights": S("JSON/GeoJSON of POI or building points with weights to pull centroids strictly inside zones"),
                "connectors_k": N("compliant mid-link centroid connectors per internal zone (1..4); default 2"),
                "connectors_per_zone": N("alias of connectors_k (1..4; default 2)"),
                "avoid_classes": {
                    "oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}],
                    "description": "road classes to avoid for centroid connectors (default avoids expressway/highway/freeway)",
                },
                "external_taz": {"type": "boolean", "description": "auto-generate External TAZ zones at study-area perimeter gateways"},
                "geo": S("mosaic JSON whose bounds become the study extent"),
                "bbox": S("alternative extent: 'west,south,east,north'"),
                "rows": N("grid rows; default 4"),
                "cols": N("grid columns; default 4"),
                "roads": S("road network JSON for centroid connectors and the road layer"),
                "gap": N("inset each grid cell by this fraction of the cell size (0.006 prevents ImportShapefile dissolving grid cells)"),
                "edit": {"type": "string", "enum": ["merge", "split", "rewire_connector"],
                         "description": "incremental interactive edit primitive on an existing <stem>.json TAZ bundle"},
                "taz_json": S("existing <stem>.json state file for edit='merge'|'split'|'rewire_connector'"),
                "zone_ids": {
                    "oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "integer"}}],
                    "description": "2+ zone IDs to merge when edit='merge'",
                },
                "zone_id": N("target zone ID when edit='split' or edit='rewire_connector'"),
                "split_line": {
                    "oneOf": [{"type": "string"}, {"type": "array"}],
                    "description": "cut polyline 'lon1,lat1;lon2,lat2' or [[lon,lat],...] for edit='split'",
                },
                "target_point": {
                    "oneOf": [{"type": "string"}, {"type": "array"}],
                    "description": "attachment point 'lon,lat' or [lon,lat] for edit='rewire_connector'",
                },
                "target_link": S("road link ID to attach connector to when edit='rewire_connector'"),
                "out": S("output .shp stem; default taz/taz.shp (or in-place overwrite of taz_json during edit)"),
            },
            "additionalProperties": False,
        },
        "handler": tool_make_taz,
    },
    {
        "name": "tc_style_overlay",
        "description": "Draw a thematic picture (class colours, or volume / V-C grading with a legend) from a network JSON's own attributes, onto an optional base image. This is the working substitute for layer styling: SetLineStyle and SetLineWidth are refused by this build, and an imported layer keeps only ID/Length/Dir, so width and colour are composited in pixels.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "network": S("network JSON (nodes+links, or polylines), or analysis/assignment.json"),
                "out": S("output PNG; default map/thematic.png"),
                "base": S("optional background image (tile mosaic or an exported map)"),
                "geo": S("mosaic/calibration JSON giving the base image's bounds and pixel size"),
                "bbox": S("west,south,east,north when there is no base image"),
                "style": {"type": "string", "enum": ["class", "volume", "vc", "free"],
                          "description": "class = one colour per klass (default); volume = blue->red "
                                         "by volume with width by volume; vc = capacity figure by "
                                         "volume/capacity; free = single colour"},
                "line_width": N("base line width in pixels; default 3"),
                "width": N("canvas width when no base image; default 1400"),
                "height": N("canvas height when no base image; default 1000"),
                "title": S("legend heading"),
                "nodes": {"type": "boolean", "description": "mark link endpoints"},
            },
            "required": ["network"],
            "additionalProperties": False,
        },
        "handler": tool_style_overlay,
    },
    {
        "name": "tc_draw_features",
        "description": "Draw the geometry a user supplies: GeoJSON points, lines and polygons become shapefiles, get imported, and are stacked as layers on a map. One layer per geometry family, because a shapefile cannot mix them.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": S("GeoJSON file (FeatureCollection, Feature or bare geometry)"),
                "out": S("output .shp stem; default draw/features.shp"),
                "map": S("optional map name to stack the new layers onto"),
                "layer_prefix": S("prefix for the created layer names"),
                "dbd_dir": S("directory for the imported .dbd files; default next to the .shp"),
                "frame": {"type": "boolean",
                          "description": "frame the window on the last added layer (default true); "
                                         "without it an export shows the basemap only, because "
                                         "AddLayer keeps the map's own scope"},
            },
            "required": ["source"],
            "additionalProperties": False,
        },
        "handler": tool_draw_features,
    },
    {
        "name": "tc_analysis",
        "description": "TAZ-OD-Fratar-UE traffic assignment and anomaly diagnostics: integrates TAZ centroid connectors as directed virtual-impedance edges, accepts zone_id OD tables (.csv/.json/.mtx), optionally runs doubly-constrained Fratar OD balancing (pre-step or standalone), applies per-road-class BPR parameters in AON or Frank-Wolfe UE, and returns structured diagnostics (V/C > 1.5 hotspots, overloaded connectors, disconnected OD pairs, tuning actions).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "network": S("network JSON/GeoJSON (optional if taz embeds roads_data or only_balance=true)"),
                "taz": S("TAZ state JSON (<stem>.json from tc_make_taz) to load zone centroids and connectors"),
                "od": S("OD demand file: .json (coord/zone pairs or matrix), .csv (square matrix or long table), or native TransCAD .mtx"),
                "od_zone_ids": A("optional ordered zone IDs when reading a native .mtx without taz"),
                "auto_od": N("generate this many seed zones/nodes as OD pairs when no od file is given"),
                "trips": N("trips per generated OD pair; default 50"),
                "speed": N("default free-flow speed km/h; default 40"),
                "capacity": N("default link capacity (pcu/h) for V/C; default 200"),
                "connector_speed": N("centroid connector virtual speed km/h; default 20"),
                "connector_penalty_min": N("centroid connector virtual access/egress penalty in minutes; default 0.5"),
                "connector_capacity": N("centroid connector nominal capacity (pcu/h) for overload diagnostics; default 1500"),
                "first_thru_node": N("first node ID allowed for through-traffic (TNTP FIRST THRU NODE; default 1)"),
                "profile": S("scene density profile name (cbd_high_density|urban_mixed|suburban_newtown|river_barrier_corridor) or JSON path for fitted per-class BPR"),
                "snap_m": N("fuse polyline ends and T-junctions within this distance (m); default 15"),
                "one_way": {"type": "boolean", "description": "treat links as directional; default is two-way"},
                "geo": S("mosaic JSON, enables the overlay image"),
                "base": S("background image for the overlay"),
                "line_width": N("overlay line width; default 3"),
                "method": {"type": "string", "enum": ["aon", "ue"],
                           "description": "aon = all-or-nothing (default); ue = Frank-Wolfe class-BPR User Equilibrium"},
                "max_iter": N("Frank-Wolfe UE max iterations; default 60"),
                "rel_gap": N("Frank-Wolfe UE relative gap tolerance; default 0.001"),
                "bpr_alpha": N("fallback BPR alpha for unclassified links; default 0.15"),
                "bpr_beta": N("fallback BPR beta for unclassified links; default 4.0"),
                "bpr_params": {
                    "oneOf": [{"type": "string"}, {"type": "object"}],
                    "description": "per-road-class BPR (alpha, beta) overrides as JSON object or file path (defaults: expressway 0.15/4.0, arterial 0.20/4.0, collector 0.25/3.5, local 0.30/3.0, connector 0.0/1.0)",
                },
                "fratar_targets": {
                    "oneOf": [{"type": "string"}, {"type": "object"}],
                    "description": "Fratar balancing targets {'productions':..., 'attractions':..., 'zones':..., 'epsilon':1e-6} (object or JSON file) run as pre-step before assignment",
                },
                "only_balance": {"type": "boolean", "description": "run Fratar OD balancing only and emit balanced OD JSON + CSV without assignment"},
                "out": S("output JSON; default analysis/assignment.json"),
            },
            "additionalProperties": False,
        },
        "handler": tool_analysis,
    },
    {
        "name": "tc_geo_pixels",
        "description": "Convert between mosaic pixels and lon/lat: the bridge that turns a line drawn on a screenshot into coordinates TransCAD can store.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "geo": S("mosaic JSON written by the tile fetcher or the image calibrator"),
                "points": A("list of {px:[x,y]} or {lonlat:[lon,lat]} objects"),
                "lines": A("hand-drawn routes: a list of polylines, each a list of {px:[x,y]} or [x,y] points"),
                "out": S("optional GeoJSON path for the converted lines, ready for tc_draw_features"),
            },
            "required": ["geo"],
            "additionalProperties": False,
        },
        "handler": tool_geo_pixels,
    },
    {
        "name": "tc_fetch_tiles",
        "description": "Fetch and stitch map tiles into a georeferenced mosaic (amap satellite by default). Writes the PNG plus a JSON with bounds and pixel size; that JSON is what makes later pixel/coordinate conversion exact.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "lon": N("centre longitude, GCJ-02"),
                "lat": N("centre latitude, GCJ-02"),
                "zoom": N("tile zoom, default 16"),
                "grid": N("tiles per side, default 5"),
                "provider": S("amap (satellite) | amap_roadnet | osm"),
                "out": S("output PNG path"),
            },
            "required": ["lon", "lat"],
            "additionalProperties": False,
        },
        "handler": tool_fetch_tiles,
    },
    {
        "name": "tc_calibrate_image",
        "description": "Georeference any image the user brought (screenshot, scan, photo of a plan): give its four edges or two or more control points. Writes the same geo JSON a tile mosaic gets, so tracing, zones and analysis run on it unchanged.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "image": S("the picture to georeference (png/jpg)"),
                "bounds": S("'west,south,east,north' of the image edges"),
                "pixels": {"type": "array", "items": {"type": "object"},
                           "description": "control points [{lon,lat,px,py}], two or more, used when bounds is absent"},
                "provider": S("label kept in the record: screenshot | scan | photo | tile"),
                "source": S("where the image came from, for the record"),
                "out": S("output geo JSON path (default: alongside the image)"),
            },
            "required": ["image"],
            "additionalProperties": False,
        },
        "handler": tool_calibrate_image,
    },
    {
        "name": "tc_place_resolve",
        "description": "Resolve a place to coordinates from what the browser gives you: a search URL (Baidu keeps the centre as BD-09 Mercator in @x,y,z, Amap as lnglat=) or an explicit lonlat. Returns GCJ-02 / WGS-84 / BD-09 plus the tile-fetch command to run next.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": S("address bar URL after searching a place (Baidu or Amap)"),
                "query": S("place name to search without a browser (keyless OSM search; returns candidates)"),
                "pick": N("which candidate index to use, default 0"),
                "limit": N("how many candidates to return, default 5"),
                "lonlat": S("'lng,lat' as an alternative to url"),
                "datum": {"type": "string", "enum": ["gcj02", "wgs84", "bd09ll", "bd09mc"], "description": "datum of lonlat, default gcj02"},
                "out": S("optional JSON output path"),
            },
            "additionalProperties": False,
        },
        "handler": tool_place_resolve,
    },
    {
        "name": "tc_zoom",
        "description": "Zoom a map by a numeric factor and redraw it. Factor below 1 zooms in.",
        "inputSchema": {
            "type": "object",
            "properties": {"map": S("map name"), "factor": N("zoom factor, default 0.5")},
            "required": ["map"],
            "additionalProperties": False,
        },
        "handler": tool_zoom,
    },
    {
        "name": "tc_route_between",
        "description": "Route between two caller-supplied points and draw the path. Each point is snapped to the nearest node within a 5 mile radius (converted to map units through GetUnitSize), then createNetwork -> ShortestPath -> PathCoords -> a polyline annotation.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "layer": S("link layer carrying the network, e.g. Highway"),
                "node_layer": S("point layer holding the network's nodes, e.g. CDF Node Layer"),
                "x1": N("start x in map units"),
                "y1": N("start y in map units"),
                "x2": N("end x in map units"),
                "y2": N("end y in map units"),
                "map": S("map name; defaults to the first open map window"),
                "netfile": S("path for the .net file; defaults to <workdir>/route_between.net"),
            },
            "required": ["layer", "node_layer", "x1", "y1", "x2", "y2"],
            "additionalProperties": False,
        },
        "handler": tool_route_between,
    },
    {
        "name": "tc_frame_layer",
        "description": "Frame the window on one layer's extent (GetLayerScope + SetMapScope). This is the reliable way to bring a layer into view: coordinates in a projected map are feet or metres and in a lat/long map 1e-7 degrees, so guessing a centre is fragile while a layer scope is always valid inside its own map.",
        "inputSchema": {
            "type": "object",
            "properties": {"layer": S("layer name as reported by tc_list_layers")},
            "required": ["layer"],
            "additionalProperties": False,
        },
        "handler": tool_frame_layer,
    },
    {
        "name": "tc_zoom_scope",
        "description": "Set the window scope from a centre and a size, both in the map's own units. Omit `map` to act on the default map window.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "map": S("map name; omit for the default map window"),
                "x": N("centre x in map units (integer)"),
                "y": N("centre y in map units (integer)"),
                "width": N("scope width in map units"),
                "height": N("scope height in map units"),
            },
            "required": ["x", "y", "width", "height"],
            "additionalProperties": False,
        },
        "handler": tool_zoom_scope,
    },
    {
        "name": "tc_matrix_create",
        "description": "Create a TransCAD matrix (.mtx) by copying a shipped template and filling the whole grid in one call. CreateMatrix cannot create one on this build, so the copy-plus-fill route is what works: the tc_matrix_fill macro writes n x n cells through one Matrix Currency and the values read back identical.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ids": {"type": "array", "items": {"type": "string"},
                        "description": "matrix ids, e.g. [\"1\",\"2\",\"3\"] - they must already exist in the template"},
                "out": S("output .mtx path; default matrix/matrix.mtx"),
                "template": S("an existing .mtx to copy; defaults to the shipped ASSIGN.MTX"),
                "values": {"type": "array", "items": {"type": "number"},
                           "description": "row-major n*n numbers; omitted means every cell gets fill"},
                "fill": N("value for every cell when values is omitted; default 0"),
            },
            "required": ["ids"],
            "additionalProperties": False,
        },
        "handler": tool_matrix_create,
    },
    {
        "name": "tc_matrix_cell",
        "description": "Read one cell of a TransCAD matrix (.mtx). Row and column are String ids from the file, not positions; the value is what the matrix stores for that pair.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": S("path to a .mtx file"),
                "row": {"type": "string", "description": "row id as it appears in the matrix"},
                "column": {"type": "string", "description": "column id as it appears in the matrix"},
            },
            "required": ["path", "row", "column"],
            "additionalProperties": False,
        },
        "handler": tool_matrix_cell,
    },
    {
        "name": "tc_matrix_set",
        "description": "Write one cell of a TransCAD matrix (.mtx) and read it back. Row and column are String ids from the file; the returned previous/now pair proves the write landed.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": S("path to a .mtx file"),
                "row": {"type": "string", "description": "row id as it appears in the matrix"},
                "column": {"type": "string", "description": "column id as it appears in the matrix"},
                "value": {"type": "number", "description": "new numeric value for that cell"},
            },
            "required": ["path", "row", "column", "value"],
            "additionalProperties": False,
        },
        "handler": tool_matrix_set,
    },
    {
        "name": "tc_matrix_values",
        "description": "Read a block of cells from a matrix (.mtx): rows and columns are both arrays of ids, and the result nests one array per row.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": S("path to a .mtx file"),
                "rows": {"type": "array", "items": {"type": "string"}, "description": "row ids as they appear in the matrix"},
                "columns": {"type": "array", "items": {"type": "string"}, "description": "column ids as they appear in the matrix"},
            },
            "required": ["path", "rows", "columns"],
            "additionalProperties": False,
        },
        "handler": tool_matrix_values,
    },
    {
        "name": "tc_layer_records",
        "description": "Read record values from a layer, not just field names: returns the field list and one value row per record. Without x/y the search starts at the layer's scope centre, so no projection maths is needed.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "layer": S("layer name exactly as tc_list_layers reports it"),
                "limit": {"type": "number", "description": "how many records to read; default 10"},
                "x": {"type": "number", "description": "optional search point x, in map units"},
                "y": {"type": "number", "description": "optional search point y, in map units"},
            },
            "required": ["layer"],
            "additionalProperties": False,
        },
        "handler": tool_layer_records,
    },
    {
        "name": "tc_export_shapefile",
        "description": "Write a layer out as an ESRI shapefile. Measured: this build writes .shp + .shx only, with no .dbf, so geometry travels but attributes do not. The result reports the shape count, shape type and bounding box read back from the file.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "layer": S("layer name exactly as tc_list_layers reports it"),
                "path": S("destination .shp path; .shx is written beside it"),
                "rewrite": {"type": "boolean",
                            "description": "also write <name>_rw.shp with a .dbf attached; that set is the one TransCAD can import back"},
            },
            "required": ["layer", "path"],
            "additionalProperties": False,
        },
        "handler": tool_export_shapefile,
    },
    {
        "name": "tc_redraw",
        "description": "Redraw a map window after style or data changes.",
        "inputSchema": {
            "type": "object",
            "properties": {"map": S("map name")},
            "required": ["map"],
            "additionalProperties": False,
        },
        "handler": tool_redraw,
    },
    {
        "name": "tc_save_map",
        "description": "Save a map to a .map file.",
        "inputSchema": {
            "type": "object",
            "properties": {"map": S("map name"), "path": S("output .map path")},
            "required": ["map", "path"],
            "additionalProperties": False,
        },
        "handler": tool_save_map,
    },
    {
        "name": "tc_export_image",
        "description": "Render a map to an image file (bmp/png/jpg) and return its pixel statistics. This is the check that a drawing step actually drew.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "map": S("map name"),
                "path": S("output image path"),
                "width": {"type": "integer", "description": "optional window width in pixels"},
                "height": {"type": "integer", "description": "optional window height in pixels"},
                "redraw": {"type": "boolean", "description": "redraw before saving, default true"},
            },
            "required": ["map", "path"],
            "additionalProperties": False,
        },
        "handler": tool_export_image,
    },
    {
        "name": "tc_image_text",
        "description": "Draw text onto an already exported image (PNG/JPEG/TIFF) with PIL. Text annotation inside TransCAD never reaches the pixels on this build, so titles and labels are composited here instead; font is picked by keyword (msyh/arial/times/consolas/simhei) and the reply names the file actually used.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": S("image file to write on, e.g. the PNG tc_export_image produced"),
                "text": S("the string to draw"),
                "x": {"type": "integer", "description": "pixel offset from the left, default 0"},
                "y": {"type": "integer", "description": "pixel offset from the top, default 0"},
                "size": {"type": "integer", "description": "font size in pixels, default 18"},
                "color": {"type": "array", "items": {"type": "integer"}, "description": "[r, g, b], 0-255, default black"},
                "font": S("family keyword: msyh (CJK), arial, times, consolas, simhei; default arial"),
            },
            "required": ["path", "text"],
            "additionalProperties": False,
        },
        "handler": tool_image_text,
    },
    {
        "name": "tc_verify_image",
        "description": "Check an image against expectations: min_colors, min_size, non_blank_ratio, min_bytes, changed versus a previous image.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": S("image to check"),
                "expect": O("expectation block, e.g. {\"min_colors\": 100, \"non_blank_ratio\": 0.05}"),
                "previous": S("optional earlier image to diff against"),
            },
            "required": ["path"],
            "additionalProperties": False,
        },
        "handler": tool_verify_image,
    },
    {
        "name": "tc_activate",
        "description": "Bring an existing TransCAD window to the foreground and report whether it actually reached it. The deterministic fallback when automation refuses an operation.",
        "inputSchema": {
            "type": "object",
            "properties": {"title": S("optional window title substring to pick among several TransCAD windows")},
            "additionalProperties": False,
        },
        "handler": tool_activate,
    },
    {
        "name": "tc_screenshot",
        "description": "Capture the TransCAD window rectangle to a PNG and return its pixel statistics, so a human can see the state automation cannot read.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": S("output image path; relative paths resolve against tc_status.workdir"),
                "title": S("optional window title substring"),
            },
            "required": ["path"],
            "additionalProperties": False,
        },
        "handler": tool_screenshot,
    },
    {
        "name": "tc_plan_run",
        "description": "Execute an ordered drawing plan: [{id, tool, args, expect}] where tool is a step tool (open_map, add_layer, set_search_path, layer_info, zoom, redraw, export_image, save_map, close_all_maps, activate, screenshot ...). Step arguments may use $map / $view / $artifact to pull values produced by earlier steps. Each step is verified against its expect block, the run is journalled to a JSON file, and execution stops on the first failure unless stop_on_error is false.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "steps": {
                    "type": "array",
                    "description": "ordered steps; each is {id, tool, args, expect?}",
                    "items": {"type": "object"},
                },
                "stop_on_error": {"type": "boolean", "description": "default true"},
                "journal_dir": S("where to write run-<id>.json, default <workdir>/.transcad-runs"),
                "plan_id": S("stable plan identifier for checkpoint caching; default 'default'"),
                "resume": {"type": "boolean", "description": "skip already-completed steps whose input fingerprint matches the checkpoint"},
                "use_cache": {"type": "boolean", "description": "enable SHA-256 input fingerprint caching and checkpoint persistence"},
            },
            "required": ["steps"],
            "additionalProperties": False,
        },
        "handler": tool_plan_run,
    },
    {
        "name": "tc_functions",
        "description": "Serve the swept GISDK coverage matrix (92 names, produced offline by the resource compiler): per function it reports whether this build has it, the arity it wants, and a status - ready (a tool wraps it and it was verified), macro (measured inside a macro, no tool yet), blocked (measured negative), untested (compiles, never called) or undefined. Filter by status or by exact name.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["ready", "macro", "blocked", "untested", "undefined"],
                    "description": "only return functions in this bucket",
                },
                "name": S("exact function name, e.g. CreateTheme"),
            },
            "additionalProperties": False,
        },
        "handler": tool_functions,
    },
    {
        "name": "tc_area_draw",
        "description": "Draw one area record's own polygon geometry as an annotation and optionally frame on it, or clear a previously drawn annotation by passing clear_handle. GetArea(id) returns the rings on this build, so an area record can be shown without exporting.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "map": S("map name, e.g. New England Counties"),
                "layer": S("area layer, e.g. County (required when drawing)"),
                "id": {"type": ["integer", "string"], "description": "record id, e.g. 8325 (required when drawing)"},
                "frame": {"type": "boolean", "description": "also set the map scope to the polygon extent"},
                "clear_handle": {"type": "integer", "description": "drop an earlier annotation handle instead of drawing"},
            },
            "required": ["map"],
            "additionalProperties": False,
        },
        "handler": tool_area_draw,
    },
    {
        "name": "tc_rename_layer",
        "description": "Rename a layer in an open map. The change lives in the map, so save it with tc_save_map to keep it, and call this again with the old name to undo. Returns the live layer list so the rename is confirmed, not assumed.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "map": S("map name, e.g. New England Counties"),
                "layer": S("current layer name"),
                "name": S("new layer name"),
            },
            "required": ["map", "layer", "name"],
            "additionalProperties": False,
        },
        "handler": tool_rename_layer,
    },
    {
        "name": "tc_export_table",
        "description": (
            "Write values to a UTF-8 CSV. kind='layer' dumps a layer's records "
            "(layer, limit, optional x/y); kind='matrix' dumps chosen matrix cells "
            "(source .mtx, rows[], columns[]); kind='ffb' opens a native .bin/.DCB "
            "(or sibling .dbd) via COM OpenTable('FFB') and exports the full table."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["layer", "matrix", "ffb"]},
                "path": {"type": "string"},
                "layer": {"type": "string"},
                "limit": {"type": "integer"},
                "x": {"type": "integer"},
                "y": {"type": "integer"},
                "source": {"type": "string"},
                "rows": {"type": "array", "items": {"type": "string"}},
                "columns": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["path"],
        },
        "handler": tool_export_table,
    },
]

TOOL_INDEX = {t["name"]: t for t in TOOLS}

# ---------------------------------------------------------------------------
# On-demand tool discovery (TRANSCAD_DISCOVERY=search)
# ---------------------------------------------------------------------------
# Keeps idle MCP context under ~500 tokens (4 entry tools instead of 53 schemas)
# while preserving full compatibility with direct 53-tool mode by default.

_SEARCH_SYNONYMS: dict[str, list[str]] = {
    "路网": ["network", "route", "links", "road", "draw_network", "draw_features"],
    "小区": ["taz", "zone", "centroid", "make_taz"],
    "矩阵": ["matrix", "mtx", "od", "matrix_create", "matrix_cell", "matrix_set", "matrix_values"],
    "分配": ["analysis", "assignment", "ue", "frank", "wolfe", "shortest", "vc"],
    "出图": ["export_image", "image_text", "style_overlay", "verify_image", "png"],
    "专题": ["style_overlay", "vc", "volume", "class", "legend"],
    "瓦片": ["fetch_tiles", "tile", "mosaic", "place_resolve", "calibrate_image"],
    "地名": ["place_resolve", "gcj", "wgs", "bd09"],
    "图层": ["layer", "add_layer", "list_layers", "layer_info", "layer_records", "rename_layer", "set_layer_visibility", "frame_layer"],
    "缩放": ["zoom", "zoom_scope", "frame_layer"],
    "表": ["export_table", "ffb", "csv", "layer_records"],
    "宏": ["macro", "macro_build", "dialogs", "run_macro"],
    "窗口": ["activate", "screenshot", "dialogs"],
    "导入": ["import_shapefile", "draw_network", "draw_features"],
    "导出": ["export_image", "export_shapefile", "export_table"],
    "计划": ["plan_run", "cache", "resume"],
}


def _discovery_mode() -> str:
    val = (os.environ.get("TRANSCAD_DISCOVERY") or "full").strip().lower()
    return "search" if val in ("search", "discovery", "compact", "1", "true") else "full"


def tool_search_tools(args: dict[str, Any]) -> dict[str, Any]:
    raw_q = str(args.get("query") or "").strip()
    limit = max(1, min(int(args.get("limit") or 10), len(TOOLS)))
    tokens = [tok for tok in re.split(r"[\s,;/|]+", raw_q.lower()) if tok]
    expanded: list[str] = list(tokens)
    for tok in tokens:
        for cn, syns in _SEARCH_SYNONYMS.items():
            if cn in tok or tok in cn:
                expanded.extend(syns)
    scored: list[tuple[int, dict[str, Any]]] = []
    for t in TOOLS:
        name = t["name"].lower()
        desc = t["description"].lower()
        props = " ".join((t.get("inputSchema") or {}).get("properties", {}).keys()).lower()
        if not expanded:
            score = 1
        else:
            score = 0
            for tok in expanded:
                if tok == name or tok == name.removeprefix("tc_"):
                    score += 20
                elif tok in name:
                    score += 8
                if tok in props:
                    score += 4
                if tok in desc:
                    score += 2
        if score > 0:
            scored.append((score, t))
    scored.sort(key=lambda pair: (-pair[0], pair[1]["name"]))
    hits = [
        {
            "name": t["name"],
            "score": sc,
            "summary": t["description"].split(".")[0].strip(),
            "required": (t.get("inputSchema") or {}).get("required") or [],
        }
        for sc, t in scored[:limit]
    ]
    return {"ok": True, "query": raw_q, "total_catalog": len(TOOLS), "returned": len(hits), "tools": hits}


def tool_describe_tool(args: dict[str, Any]) -> dict[str, Any]:
    name = str(_require(args.get("name"), "name")).strip()
    tool = TOOL_INDEX.get(name) or TOOL_INDEX.get("tc_" + name)
    if tool is None:
        return fail(GisdkError("tc_describe_tool", f"unknown tool: {name}", kind_override="missing_file"))
    return {
        "ok": True,
        "name": tool["name"],
        "description": tool["description"],
        "inputSchema": tool["inputSchema"],
    }


def tool_call_tool(args: dict[str, Any]) -> dict[str, Any]:
    name = str(_require(args.get("name"), "name")).strip()
    inner_args = args.get("arguments") or {}
    if not isinstance(inner_args, dict):
        return fail(GisdkError("tc_call_tool", "arguments must be a JSON object", kind_override="wrong_argument_type"))
    tool = TOOL_INDEX.get(name) or TOOL_INDEX.get("tc_" + name)
    if tool is None:
        return fail(GisdkError("tc_call_tool", f"unknown tool: {name}", kind_override="undefined_function"))
    return tool["handler"](inner_args)


DISCOVERY_META_TOOLS: list[dict[str, Any]] = [
    {
        "name": "tc_search_tools",
        "description": "Search the 53-tool TransCAD catalog by English or Chinese keywords (e.g. 'open_map', 'ue', 'ffb', '矩阵', '出图') before calling tc_describe_tool / tc_call_tool.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": S("keywords to match tool names, parameters, or descriptions; omit to list top tools"),
                "limit": {"type": "integer", "description": "max matches to return (default 10)"},
            },
            "additionalProperties": False,
        },
        "handler": tool_search_tools,
    },
    {
        "name": "tc_describe_tool",
        "description": "Return the full description and inputSchema of one tc_* tool by exact name.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": S("tool name, e.g. tc_open_map or tc_analysis")},
            "required": ["name"],
            "additionalProperties": False,
        },
        "handler": tool_describe_tool,
    },
    {
        "name": "tc_call_tool",
        "description": "Invoke any of the 53 tc_* tools by name with its JSON arguments object.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": S("target tool name, e.g. tc_status"),
                "arguments": O("arguments object matching tc_describe_tool's inputSchema"),
            },
            "required": ["name"],
            "additionalProperties": False,
        },
        "handler": tool_call_tool,
    },
]

DISCOVERY_TOOLS: list[dict[str, Any]] = DISCOVERY_META_TOOLS + [TOOL_INDEX["tc_plan_run"]]
ALL_CALLABLE_INDEX: dict[str, dict[str, Any]] = {**TOOL_INDEX, **{t["name"]: t for t in DISCOVERY_META_TOOLS}}


# ---------------------------------------------------------------------------
# JSON-RPC over stdio
# ---------------------------------------------------------------------------


def _sanitize_json(value: Any) -> Any:
    """Replace non-finite floats (NaN/Inf) with None so JSON-RPC never emits invalid JSON."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _sanitize_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_json(v) for v in value]
    return value


def _strict_dumps(obj: Any, *, indent: int | None = None, sort_keys: bool = False) -> str:
    return json.dumps(_sanitize_json(obj), ensure_ascii=False, allow_nan=False, indent=indent, sort_keys=sort_keys)


def _write(message: dict[str, Any]) -> None:
    data = _strict_dumps(message)
    sys.stdout.write(data + "\n")
    sys.stdout.flush()


def _error(msg_id: Any, code: int, message: str) -> None:
    _write({"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}})


def _result(msg_id: Any, result: Any) -> None:
    _write({"jsonrpc": "2.0", "id": msg_id, "result": result})


def handle(request: dict[str, Any]) -> None:
    method = request.get("method")
    msg_id = request.get("id")
    params = request.get("params") or {}

    if method == "initialize":
        _result(
            msg_id,
            {
                "protocolVersion": params.get("protocolVersion") or "2024-11-05",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": VERSION},
                "instructions": (
                    "TransCAD GISDK driver. Start with tc_status, then tc_inspect for the verified "
                    "surface and the measured argument contracts. Errors carry a kind, the arguments "
                    "sent, and a hint. Compose drawing tasks as tc_plan_run steps and verify with "
                    "tc_export_image; relative output paths resolve against the work directory reported by tc_status.workdir."
                ),
            },
        )
        return
    if method in ("notifications/initialized", "initialized"):
        return
    if method == "ping":
        _result(msg_id, {})
        return
    if method == "tools/list":
        listed = DISCOVERY_TOOLS if _discovery_mode() == "search" else TOOLS
        _result(
            msg_id,
            {
                "tools": [
                    {"name": t["name"], "description": t["description"], "inputSchema": t["inputSchema"]}
                    for t in listed
                ]
            },
        )
        return
    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        tool = ALL_CALLABLE_INDEX.get(name)
        if tool is None:
            _error(msg_id, -32602, f"unknown tool: {name}")
            return
        try:
            payload = tool["handler"](arguments)
            ok = bool(payload.get("ok", True)) if isinstance(payload, dict) else True
            text = _strict_dumps(payload, indent=2)
        except GisdkError as exc:
            ok = False
            text = _strict_dumps(fail(exc), indent=2)
        except Exception as exc:
            ok = False
            text = _strict_dumps(
                {"ok": False, "error": {"message": f"{type(exc).__name__}: {exc}"}, "trace": traceback.format_exc(limit=3)},
                indent=2,
            )
        _result(msg_id, {"content": [{"type": "text", "text": text}], "isError": not ok})
        return
    if method == "resources/list":
        _result(msg_id, {"resources": []})
        return
    if method == "prompts/list":
        _result(msg_id, {"prompts": []})
        return
    if method in ("shutdown",):
        _result(msg_id, None)
        return
    _error(msg_id, -32601, f"method not found: {method}")


def main() -> int:
    # MCP stdio is UTF-8 on the wire regardless of the console code page.
    for stream, kwargs in ((sys.stdin, {"errors": "replace"}), (sys.stdout, {"errors": "replace"})):
        try:
            stream.reconfigure(encoding="utf-8", **kwargs)  # type: ignore[attr-defined]
        except Exception:
            pass
    if pythoncom is not None:
        pythoncom.CoInitialize()
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                request = json.loads(line)
            except json.JSONDecodeError as exc:
                _error(None, -32700, f"parse error: {exc}")
                continue
            if isinstance(request, list):
                for item in request:
                    handle(item)
                continue
            handle(request)
    finally:
        if pythoncom is not None:
            try:
                pythoncom.CoUninitialize()
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main())



