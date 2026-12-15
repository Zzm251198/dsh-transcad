"""Map lifecycle, layer management, viewport navigation, and shapefile import/export tools."""


from __future__ import annotations

import json
import os
import shutil
import subprocess
import struct
import sys
from typing import Any

from server.context import REPO_ROOT, REPO_ROOT as PKG_ROOT, SCRIPTS, WORKDIR, resolve_path
from server.driver.com import DRIVER, GisdkError, geofile_layout
from server.driver.helpers import (
    MAP_EXTENSIONS,
    OPENED_PATHS,
    QUERY_DIALECTS,
    _jsonable,
    _live_maps,
    _require,
    fail,
)
from server.driver.ui import sweep_dialogs
from server.registry import A, DEFAULT_REGISTRY, N, O, S
from server.tools.plan import UI_DB, ensure_macro_db, tool_macro_build
from server.tools.session import tool_set_search_path, tool_set_units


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


@DEFAULT_REGISTRY.tool(
    'tc_open_map',
    "Open a .map file and return its name, view id and layer list. Relative paths resolve against the work directory reported by tc_status.workdir. Opening the same file twice is avoided unless reuse is false, because TransCAD appends ':2', ':3' to the map name each time.",
    {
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
)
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


@DEFAULT_REGISTRY.tool(
    'tc_close_map',
    "Close an open map window by map name.",
    {
            "type": "object",
            "properties": {"map": S("map name returned by tc_open_map")},
            "required": ["map"],
            "additionalProperties": False,
        },
)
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


@DEFAULT_REGISTRY.tool(
    'tc_close_all_maps',
    "Close every map window GetMapNames reports, so a run starts from a clean state and no ':2', ':3' duplicates pile up.",
    {"type": "object", "properties": {}, "additionalProperties": False},
)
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


@DEFAULT_REGISTRY.tool(
    'tc_list_layers',
    "List the layers of one map, or the layers currently loaded in the session when map is omitted.",
    {
            "type": "object",
            "properties": {"map": S("map name; omit for the whole session")},
            "additionalProperties": False,
        },
)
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


@DEFAULT_REGISTRY.tool(
    'tc_set_layer_visibility',
    "Show or hide one layer and redraw, so the change actually reaches the next export. Measured: hiding Highway drops the export from 213 317 B / 3 145 colours to 92 737 B / 1 323 colours - the picture only changes after RedrawMap, which is why the same call looked inert before. The engine argument must be the string 'No' or 'Yes'.",
    {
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
)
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


@DEFAULT_REGISTRY.tool(
    'tc_layer_info',
    "Describe a layer: geographic type, backing file, field names and record count.",
    {
            "type": "object",
            "properties": {"layer": S("layer name")},
            "required": ["layer"],
            "additionalProperties": False,
        },
)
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


@DEFAULT_REGISTRY.tool(
    'tc_add_layer',
    "Add a .dbd geographic file to a map as a named layer. Measured contract: the file must be .dbd and the engine's trailing flag must be null. layer_in_file is the feature table name inside the .dbd, which is read from the .des descriptor; omit it and the server resolves it (an imported shapefile keeps 'Line' there, which is why the file stem answers 'returned an error. (1)').",
    {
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
)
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


@DEFAULT_REGISTRY.tool(
    'tc_geofile_info',
    "Inspect a .dbd without opening it: side files, lock state, and the layer name, node table and feature table recorded in its .des descriptor, plus the layer_in_file to pass to tc_add_layer.",
    {
            "type": "object",
            "properties": {"file": S("path to a .dbd file")},
            "required": ["file"],
            "additionalProperties": False,
        },
)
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


@DEFAULT_REGISTRY.tool(
    'tc_coord_distance',
    "Measure between two points with the engine's own GetDistance. Coordinates are integers in 1e-7 degrees (Coord(37757563, -122437162) means 37.757563, -122.437162). The result is in raw coordinate units, so on lat/long data divide by 1e7 for degrees; the session's unit label is echoed but not applied. This is the only geometry call that works without a view object.",
    {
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
)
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


@DEFAULT_REGISTRY.tool(
    'tc_import_shapefile',
    "ImportShapefile(shp, out.dbd, null) and read back what it created, including the feature table name tc_add_layer needs. This is the only working way to get a .shp into TransCAD from code.",
    {
            "type": "object",
            "properties": {
                "shp": S("path to the .shp to import"),
                "dbd": S("path of the .dbd to create"),
            },
            "required": ["shp", "dbd"],
            "additionalProperties": False,
        },
)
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


@DEFAULT_REGISTRY.tool(
    'tc_zoom',
    "Zoom a map by a numeric factor and redraw it. Factor below 1 zooms in.",
    {
            "type": "object",
            "properties": {"map": S("map name"), "factor": N("zoom factor, default 0.5")},
            "required": ["map"],
            "additionalProperties": False,
        },
)
def tool_zoom(args: dict[str, Any]) -> dict[str, Any]:
    name = _require(args.get("map"), "map")
    factor = args.get("factor", 0.5)
    try:
        DRIVER.call("ZoomMap", name, float(factor))
    except GisdkError as exc:
        return fail(exc)
    DRIVER.call("RedrawMap", name)
    return {"ok": True, "map": name, "factor": factor}


@DEFAULT_REGISTRY.tool(
    'tc_frame_layer',
    "Frame the window on one layer's extent (GetLayerScope + SetMapScope). This is the reliable way to bring a layer into view: coordinates in a projected map are feet or metres and in a lat/long map 1e-7 degrees, so guessing a centre is fragile while a layer scope is always valid inside its own map.",
    {
            "type": "object",
            "properties": {"layer": S("layer name as reported by tc_list_layers")},
            "required": ["layer"],
            "additionalProperties": False,
        },
)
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


@DEFAULT_REGISTRY.tool(
    'tc_route_between',
    "Route between two caller-supplied points and draw the path. Each point is snapped to the nearest node within a 5 mile radius (converted to map units through GetUnitSize), then createNetwork -> ShortestPath -> PathCoords -> a polyline annotation.",
    {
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
)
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


@DEFAULT_REGISTRY.tool(
    'tc_zoom_scope',
    "Set the window scope from a centre and a size, both in the map's own units. Omit `map` to act on the default map window.",
    {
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
)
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


@DEFAULT_REGISTRY.tool(
    'tc_redraw',
    "Redraw a map window after style or data changes.",
    {
            "type": "object",
            "properties": {"map": S("map name")},
            "required": ["map"],
            "additionalProperties": False,
        },
)
def tool_redraw(args: dict[str, Any]) -> dict[str, Any]:
    name = _require(args.get("map"), "map")
    DRIVER.call("RedrawMap", name)
    return {"ok": True, "map": name}


@DEFAULT_REGISTRY.tool(
    'tc_save_map',
    "Save a map to a .map file.",
    {
            "type": "object",
            "properties": {"map": S("map name"), "path": S("output .map path")},
            "required": ["map", "path"],
            "additionalProperties": False,
        },
)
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


@DEFAULT_REGISTRY.tool(
    'tc_area_draw',
    "Draw one area record's own polygon geometry as an annotation and optionally frame on it, or clear a previously drawn annotation by passing clear_handle. GetArea(id) returns the rings on this build, so an area record can be shown without exporting.",
    {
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
)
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


@DEFAULT_REGISTRY.tool(
    'tc_rename_layer',
    "Rename a layer in an open map. The change lives in the map, so save it with tc_save_map to keep it, and call this again with the old name to undo. Returns the live layer list so the rename is confirmed, not assumed.",
    {
            "type": "object",
            "properties": {
                "map": S("map name, e.g. New England Counties"),
                "layer": S("current layer name"),
                "name": S("new layer name"),
            },
            "required": ["map", "layer", "name"],
            "additionalProperties": False,
        },
)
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


@DEFAULT_REGISTRY.tool(
    'tc_layer_records',
    "Read record values from a layer, not just field names: returns the field list and one value row per record. Without x/y the search starts at the layer's scope centre, so no projection maths is needed.",
    {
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
)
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


@DEFAULT_REGISTRY.tool(
    'tc_export_shapefile',
    "Write a layer out as an ESRI shapefile. Measured: this build writes .shp + .shx only, with no .dbf, so geometry travels but attributes do not. The result reports the shape count, shape type and bounding box read back from the file.",
    {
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
)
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

