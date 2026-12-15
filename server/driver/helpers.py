"""Shared helper functions, pre-flight validators, and capability metadata for MCP tools."""
from __future__ import annotations

import ctypes
import glob
import json
import os
import shutil
import subprocess
import sys
from typing import Any

from server.context import REPO_ROOT, WORKDIR, resolve_path
from server.driver.com import DRIVER, ERROR_HINTS, GisdkError, _arg_summary, _com_message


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
    """Pre-flight topology and physical invariant check for JSON/GeoJSON/GMNS/SQLite networks."""
    if os.path.isdir(spec_path) or spec_path.lower().endswith((".sqlite", ".db", ".sqlite3")):
        try:
            from engine.schema import load_network, validate_bundle
            return validate_bundle(load_network(spec_path))
        except Exception as exc:
            return {"ok": False, "errors": [f"cannot load network bundle: {exc}"]}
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


MAP_EXTENSIONS = (".map",)


OPENED_PATHS: dict[str, str] = {}


def _live_maps() -> list[str] | None:
    ok, names = DRIVER.try_call("GetMapNames")
    if ok and isinstance(names, (list, tuple)):
        return [str(n) for n in names]
    return None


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

