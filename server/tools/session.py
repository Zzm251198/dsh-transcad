"""Session, status, GISDK introspection, and Windows UI control tools."""


from __future__ import annotations

import ctypes
import json
import os
import sys
import time
from typing import Any

from server.context import (
    OUTPUT_KINDS,
    REPO_ROOT as PKG_ROOT,
    VERSION,
    WORKDIR,
    allowed_dirs,
    allowed_read_dirs,
    get_workdir,
    resolve_path,
    strict_workdir_enabled,
)
from server.driver.com import (
    DRIVER,
    ERROR_HINTS,
    ERROR_KINDS,
    GisdkError,
    _COM_IMPORT_ERROR,
    _com_message,
    _marshal,
    win32,
)
from server.driver.helpers import (
    CAPABILITIES,
    CRASHY_FUNCTIONS,
    OPENED_PATHS,
    _cleanup_transcad_temp,
    _jsonable,
    _live_maps,
    _process_privilege,
    _require,
    fail,
)
from server.driver.media import Image, ImageGrab, image_stats
from server.driver.ui import (
    DIALOG_LOCK,
    DIALOG_LOG,
    SW_RESTORE,
    SW_SHOW,
    SWP_NOACTIVATE,
    SWP_NOMOVE,
    SWP_NOSIZE,
    SWP_SHOWWINDOW,
    WATCHDOG,
    _no_window_payload,
    _pick_window,
    _print_window_png,
    _transcad_windows,
    sweep_dialogs,
)
from server.registry import A, DEFAULT_REGISTRY, N, O, S, discovery_mode as _discovery_mode, safe_mode_enabled


def _has_module(name: str) -> bool:
    import importlib.util
    return importlib.util.find_spec(name) is not None


@DEFAULT_REGISTRY.tool(
    'tc_status',
    "Report the TransCAD connection: automation ProgID, executable, version, every open map (from GetMapNames), current layers, search path, units and the workspace that relative paths resolve against. Call this first in a session.",
    {"type": "object", "properties": {}, "additionalProperties": False},
)
def tool_status(args: dict[str, Any]) -> dict[str, Any]:
    priv = _process_privilege()
    out: dict[str, Any] = {
        "server_version": VERSION,
        "discovery_mode": _discovery_mode(),
        "safe_mode": safe_mode_enabled(),
        "strict_workdir": strict_workdir_enabled(),
        "com_sta_thread": DRIVER._use_sta,
        "com_sta_active": DRIVER.sta_active,
        "com_reconnects": DRIVER.reconnects,
        "privilege": priv,
        "com": {
            "pywin32": win32 is not None,
            "pillow": Image is not None,
            "numpy": _has_module("numpy"),
            "scipy": _has_module("scipy"),
            "h5py": _has_module("h5py"),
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
        out["com_sta_active"] = DRIVER.sta_active
        out["calls"] = DRIVER.calls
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
    out["workdir"] = get_workdir()
    out["allowed_dirs"] = allowed_dirs()
    out["allowed_read_dirs"] = allowed_read_dirs()
    return out


@DEFAULT_REGISTRY.tool(
    'tc_reset',
    "Release the COM reference so the next call reconnects to TransCAD, and clean stale %LOCALAPPDATA%\\Temp\\TransCAD\\~* temp locks. Use after TransCAD was restarted or crashed.",
    {
            "type": "object",
            "properties": {
                "clean_temp": {"type": "boolean", "description": "clean stale TransCAD temp artifacts, default true"},
            },
            "additionalProperties": False,
        },
)
def tool_reset(args: dict[str, Any]) -> dict[str, Any]:
    DRIVER.reset()
    cleaned = _cleanup_transcad_temp() if args.get("clean_temp", True) is not False else 0
    return {
        "ok": True,
        "temp_cleaned": cleaned,
        "note": "COM reference released; next call reconnects",
    }


@DEFAULT_REGISTRY.tool(
    'tc_signature',
    "Ask the engine for a GISDK function's argument arity. Returns exists=false for unknown names, or min/max integers parsed from TransCAD's own error text (the raw '4 to 5,' string is also included).",
    {
            "type": "object",
            "properties": {"function": S("GISDK function name, e.g. SaveMapToImage")},
            "required": ["function"],
            "additionalProperties": False,
        },
)
def tool_signature(args: dict[str, Any]) -> dict[str, Any]:
    return DRIVER.signature(_require(args.get("function"), "function"))


@DEFAULT_REGISTRY.tool(
    'tc_call',
    "Call any GISDK function by name with positional arguments. This is the escape hatch for everything the named tools do not wrap; coordinates are [x, y] arrays.",
    {
            "type": "object",
            "properties": {
                "function": S("GISDK function name"),
                "args": {"type": "array", "description": "Positional arguments; use null for omitted optional positions"},
            },
            "required": ["function"],
            "additionalProperties": False,
        },
)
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


@DEFAULT_REGISTRY.tool(
    'tc_run_macro',
    "Run a GISDK macro through AutomationServer.RunMacro. The macro must already exist in a loaded resource, otherwise TransCAD answers 'Function undefined'.",
    {
            "type": "object",
            "properties": {
                "macro": S("macro name"),
                "resource": S("resource name, optional"),
                "args": {"type": "array", "description": "Macro arguments"},
            },
            "required": ["macro"],
            "additionalProperties": False,
        },
)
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


@DEFAULT_REGISTRY.tool(
    'tc_set_search_path',
    "Set the directory search path used to resolve the data files a .map references. A map that opens with 'Cannot find geographic file' needs this.",
    {
            "type": "object",
            "properties": {
                "paths": {"type": ["array", "string"], "items": {"type": "string"}, "description": "Directories, as an array or a ';'-separated string"},
            },
            "required": ["paths"],
            "additionalProperties": False,
        },
)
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


@DEFAULT_REGISTRY.tool(
    'tc_set_units',
    "Set the working map units (Miles, Kilometers, Feet, Meters ...).",
    {
            "type": "object",
            "properties": {"units": S("unit name as TransCAD spells it")},
            "required": ["units"],
            "additionalProperties": False,
        },
)
def tool_set_units(args: dict[str, Any]) -> dict[str, Any]:
    units = _require(args.get("units"), "units")
    DRIVER.call("SetMapUnits", units)
    DRIVER.units = units
    return {"ok": True, "units": units}


@DEFAULT_REGISTRY.tool(
    'tc_functions',
    "Serve the swept GISDK coverage matrix (93 names, produced offline by the resource compiler): per function it reports whether this build has it, the arity it wants, and a status - ready (a tool wraps it and it was verified), macro (measured inside a macro, no tool yet), blocked (measured negative), untested (compiles, never called) or undefined. Filter by status or by exact name.",
    {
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
)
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


@DEFAULT_REGISTRY.tool(
    'tc_inspect',
    "Return this server's capability manifest: which GISDK functions were verified by real calls on this machine, which are rejected by this build, and the step tools available to tc_plan_run.",
    {"type": "object", "properties": {}, "additionalProperties": False},
)
def tool_inspect(args: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": True,
        "capabilities": CAPABILITIES,
        "tools": sorted(DEFAULT_REGISTRY.index),
        "error_kinds": ERROR_KINDS,
    }


@DEFAULT_REGISTRY.tool(
    'tc_activate',
    "Bring an existing TransCAD window to the foreground and report whether it actually reached it. The deterministic fallback when automation refuses an operation.",
    {
            "type": "object",
            "properties": {"title": S("optional window title substring to pick among several TransCAD windows")},
            "additionalProperties": False,
        },
)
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


@DEFAULT_REGISTRY.tool(
    'tc_screenshot',
    "Capture the TransCAD window rectangle to a PNG and return its pixel statistics, so a human can see the state automation cannot read.",
    {
            "type": "object",
            "properties": {
                "path": S("output image path; relative paths resolve against tc_status.workdir"),
                "title": S("optional window title substring"),
            },
            "required": ["path"],
            "additionalProperties": False,
        },
)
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


@DEFAULT_REGISTRY.tool(
    'tc_dialogs',
    "List or dismiss TransCAD's modal dialogs. A failing GISDK call opens a 'Note' box on the hidden window and blocks the caller; the server runs a watchdog that reads and clicks these away, and this tool shows what it caught.",
    {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "sweep", "dismiss", "clear"], "description": "list (default) reports the log, sweep also dismisses anything pending, clear empties the log"},
            },
            "additionalProperties": False,
        },
)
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

