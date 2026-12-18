"""Transport modeling tools: in-process TAZ/UE/SQLite/OMX/BFW and vector network authoring."""


from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from typing import Any

from server.context import (
    GENERATOR,
    GEOJSON_TO_SHP,
    REPO_ROOT,
    _is_within,
    resolve_path,
)
from server.driver.com import DRIVER, GisdkError, geofile_layout
from server.driver.helpers import (
    _require,
    _run_py_script,
    _validate_network_spec,
    fail,
)
from server.registry import A, DEFAULT_REGISTRY, N, O, S
from server.tools.map_layers import (
    tool_add_layer,
    tool_frame_layer,
    tool_import_shapefile,
    tool_open_map,
    tool_save_map,
)
from server.tools.matrix import tool_export_table


def _resolve_profile_or_scorer(raw: Any, *, allow_bare_name: bool = False) -> str:
    """Resolve a scene profile or learned scorer path without bypassing the workspace sandbox."""
    val = str(raw).strip()
    if allow_bare_name and re.fullmatch(r"[A-Za-z0-9_-]+", val):
        return val
    profiles_dir = os.path.join(REPO_ROOT, "profiles")
    if not os.path.isabs(val):
        cand = os.path.normpath(os.path.join(REPO_ROOT, val))
        if _is_within(cand, profiles_dir) and os.path.exists(cand):
            resolved, _ = resolve_path(cand, kind="in")
            return resolved
    resolved, _ = resolve_path(val, kind="in")
    return resolved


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


@DEFAULT_REGISTRY.tool(
    'tc_draw_network',
    "Draw a route network from a JSON spec: compile it to shapefiles (one file set per value of split_by, so classes can be styled apart), import each set with ImportShapefile, and optionally stack the layers on a map. This is how geometry gets into TransCAD from code - the build has no direct drawing primitive.",
    {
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
)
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


@DEFAULT_REGISTRY.tool(
    'tc_draw_features',
    "Draw the geometry a user supplies: GeoJSON points, lines and polygons become shapefiles, get imported, and are stacked as layers on a map. One layer per geometry family, because a shapefile cannot mix them.",
    {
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
)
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


@DEFAULT_REGISTRY.tool(
    'tc_make_taz',
    "Cut hierarchical traffic analysis zones (with Pole of Inaccessibility + POI interior centroids, compliant mid-link k=1..4 connectors, sliver merge, oversized subdivision, and External TAZs) OR apply incremental interactive edits (merge, split, rewire_connector) on an existing <stem>.json TAZ bundle.",
    {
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
)
def tool_make_taz(args: dict[str, Any]) -> dict[str, Any]:
    """In-process TAZ cutting, interior centroids, compliant connectors, and incremental edits (zero subprocess)."""
    from engine.taz import run_taz

    kw: dict[str, Any] = {}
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
        default_out = os.path.splitext(taz_json)[0] + ".shp"
        out, out_info = resolve_path(str(args.get("out") or default_out), kind="out")
        kw.update({"edit": edit_action, "taz_json": taz_json, "out": out})
        if args.get("zone_ids") is not None:
            zids = args["zone_ids"]
            kw["zone_ids"] = ",".join(str(z) for z in zids) if isinstance(zids, (list, tuple)) else str(zids)
        if args.get("zone_id") is not None:
            kw["zone_id"] = int(args["zone_id"])
        if args.get("split_line") is not None:
            sl = args["split_line"]
            kw["split_line"] = ";".join(f"{p[0]},{p[1]}" for p in sl) if isinstance(sl, (list, tuple)) else str(sl)
        if args.get("target_point") is not None:
            tp = args["target_point"]
            kw["target_point"] = f"{tp[0]},{tp[1]}" if isinstance(tp, (list, tuple)) else str(tp)
        if args.get("target_link") is not None:
            kw["target_link"] = str(args["target_link"])
    else:
        zones_path = None
        from_roads = None
        if args.get("from_roads"):
            from_roads, _ = resolve_path(str(args["from_roads"]), kind="in")
            if not os.path.exists(from_roads):
                return fail({"kind": "missing_file", "message": f"road network not found: {from_roads}"})
            kw["from_roads"] = from_roads
        if args.get("zones"):
            zones_path, _ = resolve_path(str(args["zones"]), kind="in")
            if not os.path.exists(zones_path):
                return fail({"kind": "missing_file", "message": f"zone polygons not found: {zones_path}"})
            kw["zones"] = zones_path
        if args.get("geo"):
            geo, _ = resolve_path(str(args["geo"]), kind="in")
            if not os.path.exists(geo):
                return {"ok": False, "kind": "missing_file", "message": f"mosaic JSON not found: {geo}"}
            kw["geo"] = geo
        elif args.get("bbox"):
            kw["bbox"] = str(args["bbox"])
        elif not zones_path and not from_roads:
            return {"ok": False, "kind": "missing_required_argument",
                    "message": "give from_roads (one zone per enclosed block), zones (GeoJSON "
                               "polygons), geo (mosaic JSON), bbox 'west,south,east,north', or edit + taz_json"}
        out, out_info = resolve_path(str(args.get("out") or "taz/taz.shp"), kind="out")
        kw.update({"out": out, "rows": int(args.get("rows", 4)), "cols": int(args.get("cols", 4))})
        if args.get("gap") is not None:
            kw["gap"] = float(args["gap"])

    if args.get("roads"):
        roads, _ = resolve_path(str(args["roads"]), kind="in")
        if not os.path.exists(roads):
            return {"ok": False, "kind": "missing_file", "message": f"road network not found: {roads}"}
        kw["roads"] = roads
    if args.get("boundary_classes") is not None:
        bc = args["boundary_classes"]
        bc_str = ",".join(str(c) for c in bc) if isinstance(bc, (list, tuple)) else str(bc)
        if bc_str.strip():
            kw["boundary_classes"] = bc_str
    if args.get("min_area_km2") is not None:
        kw["min_area_km2"] = float(args["min_area_km2"])
    if args.get("max_area_km2") is not None:
        kw["max_area_km2"] = float(args["max_area_km2"])
    if args.get("barriers"):
        bar_p, _ = resolve_path(str(args["barriers"]), kind="in")
        if not os.path.exists(bar_p):
            return {"ok": False, "kind": "missing_file", "message": f"barriers GeoJSON not found: {bar_p}"}
        kw["barriers"] = bar_p
    if args.get("profile"):
        kw["profile"] = _resolve_profile_or_scorer(args["profile"], allow_bare_name=True)
    if args.get("scorer"):
        kw["scorer"] = _resolve_profile_or_scorer(args["scorer"], allow_bare_name=False)
    if args.get("poi_weights"):
        poi_p, _ = resolve_path(str(args["poi_weights"]), kind="in")
        if not os.path.exists(poi_p):
            return {"ok": False, "kind": "missing_file", "message": f"POI weights file not found: {poi_p}"}
        kw["poi_weights"] = poi_p
    ck = args.get("connectors_k") if args.get("connectors_k") is not None else args.get("connectors_per_zone")
    if ck is not None:
        kw["connectors_k"] = int(ck)
    if args.get("avoid_classes") is not None:
        ac = args["avoid_classes"]
        ac_str = ",".join(str(c) for c in ac) if isinstance(ac, (list, tuple)) else str(ac)
        if ac_str.strip():
            kw["avoid_classes"] = ac_str
    if args.get("external_taz"):
        kw["external_taz"] = True

    try:
        report = run_taz(compact=True, **kw)
    except (ValueError, FileNotFoundError) as exc:
        return {"ok": False, "kind": "generator_failed", "message": str(exc), "path_info": out_info}
    return dict(report, ok=True, path_info=out_info)


@DEFAULT_REGISTRY.tool(
    'tc_analysis',
    "TAZ-OD-Fratar-UE traffic assignment and anomaly diagnostics: integrates TAZ centroid connectors as directed virtual-impedance edges, accepts zone_id OD tables (.csv/.json/.mtx), optionally runs doubly-constrained Fratar OD balancing (pre-step or standalone), applies per-road-class BPR parameters in AON or Frank-Wolfe UE, and returns structured diagnostics (V/C > 1.5 hotspots, overloaded connectors, disconnected OD pairs, tuning actions).",
    {
            "type": "object",
            "properties": {
                "network": S("network JSON/GeoJSON (optional if taz embeds roads_data or only_balance=true)"),
                "taz": S("TAZ state JSON (<stem>.json from tc_make_taz) to load zone centroids and connectors"),
                "od": S("OD demand file: .omx (Open Matrix v0.2), .json (coord/zone pairs or matrix), .csv (square matrix or long table), or native TransCAD .mtx"),
                "matrix_name": S("matrix name inside an .omx file (defaults to first matrix)"),
                "export_omx": S("optional output path to export the active or Fratar-balanced OD matrix as Open Matrix (.omx)"),
                "save_project": S("optional output path to persist network, TAZ & assignment results into a SQLite TrafficProject (.sqlite)"),
                "backend": {"type": "string", "enum": ["auto", "scipy", "python_csr"],
                            "description": "shortest-path kernel backend: auto (SciPy C csgraph if available, else flat-array Python CSR)"},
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
                "method": {"type": "string", "enum": ["aon", "msa", "fw", "cfw", "bfw", "ue"],
                           "description": "aon | msa | fw | cfw | bfw | ue (ue defaults to Bi-conjugate Frank-Wolfe BFW on CSR arrays)"},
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
)
def tool_analysis(args: dict[str, Any]) -> dict[str, Any]:
    """In-process TAZ-OD-Fratar-BFW/UE traffic assignment & anomaly diagnostics (zero subprocess)."""
    from engine.pipeline import run_analysis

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
    kw: dict[str, Any] = {
        "out": out,
        "speed": float(args.get("speed", 40)),
        "capacity": float(args.get("capacity", 200)),
        "trips": float(args.get("trips", 50)),
        "snap_m": float(args.get("snap_m", 15)),
        "method": str(args.get("method") or "aon"),
        "only_balance": only_balance,
        "one_way": bool(args.get("one_way", False)),
    }
    if network:
        kw["network"] = network
    if taz_path:
        kw["taz"] = taz_path
    if args.get("connector_speed") is not None:
        kw["connector_speed"] = float(args["connector_speed"])
    if args.get("connector_penalty_min") is not None:
        kw["connector_penalty_min"] = float(args["connector_penalty_min"])
    if args.get("connector_capacity") is not None:
        kw["connector_capacity"] = float(args["connector_capacity"])
    if args.get("first_thru_node") is not None:
        kw["first_thru_node"] = int(args["first_thru_node"])
    if args.get("profile"):
        kw["profile"] = _resolve_profile_or_scorer(args["profile"], allow_bare_name=True)
    if args.get("backend"):
        kw["backend"] = str(args["backend"])
    if args.get("matrix_name"):
        kw["matrix_name"] = str(args["matrix_name"])
    if args.get("export_omx"):
        omx_out, _ = resolve_path(str(args["export_omx"]), kind="out")
        kw["export_omx"] = omx_out
    if args.get("save_project"):
        proj_out, _ = resolve_path(str(args["save_project"]), kind="out")
        kw["save_project"] = proj_out
    if args.get("max_iter") is not None:
        kw["max_iter"] = int(args["max_iter"])
    if args.get("rel_gap") is not None:
        kw["rel_gap"] = float(args["rel_gap"])
    if args.get("bpr_alpha") is not None:
        kw["bpr_alpha"] = float(args["bpr_alpha"])
    if args.get("bpr_beta") is not None:
        kw["bpr_beta"] = float(args["bpr_beta"])
    if args.get("bpr_params") is not None:
        bp = args["bpr_params"]
        if isinstance(bp, dict):
            kw["bpr_params"] = json.dumps(bp, ensure_ascii=False)
        else:
            bp_s = str(bp).strip()
            if not bp_s.startswith("{"):
                bp_s, _ = resolve_path(bp_s, kind="in")
            kw["bpr_params"] = bp_s
    if args.get("fratar_targets") is not None:
        ft = args["fratar_targets"]
        if isinstance(ft, dict):
            kw["fratar_targets"] = json.dumps(ft, ensure_ascii=False)
        else:
            ft_s = str(ft).strip()
            if not ft_s.startswith("{"):
                ft_s, _ = resolve_path(ft_s, kind="in")
            kw["fratar_targets"] = ft_s

    temp_mtx_csv = None
    od_source_mtx = None
    if args.get("od"):
        od, _ = resolve_path(str(args["od"]), kind="in")
        if not os.path.exists(od):
            return {"ok": False, "kind": "missing_file", "message": f"OD file not found: {od}"}
        if od.lower().endswith(".mtx"):
            zone_ids = args.get("od_zone_ids")
            if not zone_ids and taz_path:
                try:
                    with open(taz_path, "r", encoding="utf-8-sig") as fh:
                        tjson = json.load(fh)
                    zone_ids = [z["id"] for z in (tjson.get("zones_data") or [])]
                except Exception:
                    zone_ids = None
            if not zone_ids:
                try:
                    ok_m, m_handle = DRIVER.try_call("OpenMatrix", od, True)
                    if ok_m and m_handle is not None:
                        ok_r, r_ids = DRIVER.try_call("GetMatrixRowLabels", m_handle)
                        if ok_r and isinstance(r_ids, (list, tuple)) and r_ids:
                            zone_ids = list(r_ids)
                except Exception:
                    zone_ids = None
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
            kw["od"] = temp_mtx_csv
        else:
            kw["od"] = od
    elif args.get("auto_od"):
        kw["auto_od"] = int(args["auto_od"])

    if args.get("geo"):
        geo, _ = resolve_path(str(args["geo"]), kind="in")
        kw["geo"] = geo
        if args.get("base"):
            base, _ = resolve_path(str(args["base"]), kind="in")
            kw["base"] = base
            kw["width"] = int(args.get("line_width", 3))

    try:
        report = run_analysis(compact=True, **kw)
    except (ValueError, FileNotFoundError) as exc:
        return {"ok": False, "kind": "generator_failed", "message": str(exc), "path_info": out_info}
    finally:
        if temp_mtx_csv and os.path.exists(temp_mtx_csv):
            try:
                os.remove(temp_mtx_csv)
            except OSError:
                pass

    res = dict(report, ok=True, path_info=out_info)
    if od_source_mtx:
        res["od_source_mtx"] = od_source_mtx
    return res


@DEFAULT_REGISTRY.tool(
    'tc_project',
    "In-process high-performance transport modeling backend (zero subprocess) with TransCAD .dbd/.mtx bridge: build/validate SQLite TrafficProject with topology triggers, clean networks, export GMNS/OMX/flows, bridge .dbd/.shp and .mtx<->.omx, run 4-step demand+BFW, run metered Quasi-DTA, trace proportional Select-Link bottlenecks, and poll async compute jobs.",
    {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "info", "build", "validate", "export_omx", "export_gmns",
                        "export_flows", "import_dbd", "import_mtx", "export_mtx",
                        "clean_network", "remap_od", "odme", "four_step", "assign", "dta", "select_link", "job_status",
                    ],
                    "description": "backend operation (all in-process); assign/four_step/dta support async_mode=true returning a job_id polled via job_status",
                },
                "project": S("SQLite TrafficProject path (.sqlite)"),
                "network": S("road network JSON/GeoJSON/SHP/GMNS dir/SQLite path"),
                "dbd": S("import_dbd: TransCAD .dbd file path, .shp path, or open layer name"),
                "base_map": S("import_dbd: optional base .map file used to mount .dbd temporarily when no map window is open"),
                "layer": S("import_dbd: open TransCAD layer name when exporting directly from active map"),
                "coord_mode": {"type": "string", "enum": ["auto", "wgs84", "planar"],
                               "description": "import_dbd/build: coordinate interpretation for length calculation (default auto)"},
                "length_unit": {"type": "string", "enum": ["auto", "m", "km"],
                                "description": "import_dbd/build: unit of attribute LENGTH field when present (default auto)"},
                "mtx": S("import_mtx/export_mtx: TransCAD native .mtx matrix path"),
                "core": S("import_mtx/export_mtx: specific .mtx core name (e.g. 'HBNW') or 'all' for all cores"),
                "template": S("export_mtx: optional existing .mtx template (omit to create arbitrary-ID .mtx dynamically via CreateMatrixFromView)"),
                "od_zone_ids": A("import_mtx: optional explicit zone IDs when reading .mtx without TAZ (auto-probed via tc_matrix_meta when omitted)"),
                "taz": S("TAZ state JSON path from tc_make_taz"),
                "omx": S("Open Matrix (.omx) path (input for assign/dta/select_link/export_mtx, output for export_omx/import_mtx/four_step)"),
                "od": S("OD CSV/JSON/OMX path"),
                "out": S("output file or directory path (for export_omx / export_gmns / export_flows / clean_network)"),
                "run_id": N("export_flows: specific assignment_runs.run_id to export (default latest run)"),
                "matrix_name": S("OMX matrix name (default 'trips')"),
                "omx_format": {"type": "string", "enum": ["auto", "hdf5", "zip-npy"],
                               "description": "OMX serialization backend (default auto)"},
                "profile": S("scene density profile name or JSON path"),
                "method": {"type": "string", "enum": ["aon", "msa", "fw", "cfw", "bfw", "ue"],
                           "description": "assignment algorithm (default bfw)"},
                "backend": {"type": "string", "enum": ["auto", "scipy", "python_csr"],
                            "description": "shortest-path kernel backend (default auto)"},
                "directional_bpr": {"type": "boolean", "description": "evaluate BPR independently per travel direction (AB/BA) on two-way links; default false"},
                "run_name": S("label stored in assignment_runs table"),
                "max_iter": N("max equilibrium iterations; adaptive default (200 for >=2000 links, 120 otherwise)"),
                "rel_gap": N("relative gap tolerance; default 0.0001 (FHWA 1e-4)"),
                "warm_start_run_id": N("assign: optional prior run_id from assignment_runs to warm-start BFW flows"),
                "classes": A("assign: multi-class vehicle specs [{name, core, pce, vot, toll_per_km, excluded_classes}] for simultaneous Multi-Class UE"),
                "turns": A("assign: static turn penalties / prohibited turns [{from_link, to_link, penalty_sec, prohibited}]"),
                "first_thru_node": N("TNTP first through-node ID (auto-detected from Connector-only nodes / meta.json when omitted)"),
                "snap_m": N("import_dbd/build/clean_network: endpoint topology snap tolerance in meters (e.g. 15); default 0"),
                "auto_snap": {"type": "boolean", "description": "import_dbd/build: auto-snap gapped endpoints at 15m when network connectivity is fragmented"},
                "src_zones": S("remap_od: source zone polygons GeoJSON or TAZ JSON matching the input OD"),
                "dst_zones": S("remap_od: target zone polygons GeoJSON or TAZ JSON to spatially crosswalk OD onto"),
                "zero_diagonal": {"type": "boolean", "description": "remap_od: zero out absorbed intrazonal diagonal trips (default false)"},
                "counts": S("validate/odme: observed link counts CSV/JSON path (columns: link_id, count/observed/ref_flow, optional screenline)"),
                "screenlines": O("validate/odme: optional {screenline_name: [link_id, ...]} mapping for FHWA screenline checks"),
                "prior_weight": N("odme: prior OD regularization weight (default 0.02)"),
                "max_outer_iter": N("odme: max bi-level outer iterations (default 12)"),
                "damping": N("odme: outer OD update damping factor in (0, 1]; default 0.65"),
                "min_scale": N("odme: minimum cell scale relative to prior OD; default 0.15"),
                "max_scale": N("odme: maximum cell scale relative to prior OD; default 4.0"),
                "one_way": {"type": "boolean", "description": "treat links as directional during build/four_step"},
                "speed": N("default link speed km/h; default 40"),
                "capacity": N("default link capacity pcu/h; default 1000"),
                "bpr_alpha": N("default BPR alpha; default 0.15"),
                "bpr_beta": N("default BPR beta; default 4.0"),
                "connector_speed": N("connector speed km/h; default 20"),
                "connector_capacity": N("connector capacity; default 1500"),
                "connector_penalty_min": N("connector penalty minutes; default 0"),
                "min_stub_m": N("clean_network: prune dangling stubs shorter than this (m); default 15"),
                "consolidate_radius_m": N("clean_network/four_step: merge micro-intersection clusters within radius (m); default 0"),
                "protect_grade_separated": {"type": "boolean", "description": "clean_network: protect bridges/tunnels from planar split; default true"},
                "gamma": N("four_step gravity impedance decay parameter; default 0.12"),
                "feedback_iters": N("four_step MSA congested-skim feedback iterations; default 3"),
                "period_factors": A("dta: demand multipliers per time slice (e.g. [0.75, 1.15, 1.30, 0.80])"),
                "period_minutes": N("dta: minutes per time slice; default 15"),
                "target_links": A("select_link: list of link_ids to trace contributing OD pairs"),
                "top_n": N("select_link: max OD pairs / zones to return; default 20"),
                "async_mode": {"type": "boolean", "description": "submit assign/four_step/dta to background JobManager and return job_id immediately"},
                "job_id": S("job_status: job_id returned by async_mode=true (omit to list recent jobs)"),
            },
            "required": ["action"],
            "additionalProperties": False,
        },
)
def tool_project(args: dict[str, Any]) -> dict[str, Any]:
    """In-process high-performance backend: SQLite, OMX, GMNS, 4-Step, BFW, Quasi-DTA, Select-Link & async jobs."""
    import sqlite3
    from engine import (
        OMXFile,
        TrafficProject,
        assign_project,
        assign_project_multiclass,
        audit_topology_connectivity,
        backend_info,
        build_clean_network,
        calibrate_od_matrix,
        export_gmns,
        has_path4gmns,
        load_network,
        load_od,
        open_omx,
        remap_od_by_overlap,
        run_four_step,
        run_quasi_dta,
        select_link_analysis,
        snap_bundle_endpoints,
        validate_bundle,
        validate_project_run,
    )
    from server.registry import DEFAULT_JOBS

    action = str(args.get("action") or "info").strip().lower()
    if action == "info":
        return {
            "ok": True,
            "sqlite3": sqlite3.sqlite_version,
            "path4gmns": has_path4gmns(),
            "recent_jobs": len(DEFAULT_JOBS.list_jobs(limit=50)),
            **backend_info(),
        }

    if action == "job_status":
        jid = args.get("job_id")
        if jid:
            return DEFAULT_JOBS.status(str(jid))
        return {"ok": True, "jobs": DEFAULT_JOBS.list_jobs()}

    if action == "export_omx":
        if not args.get("od"):
            return {"ok": False, "kind": "missing_required_argument", "message": "od (CSV or JSON path) is required for action='export_omx'"}
        od_p, od_info = resolve_path(str(args["od"]), kind="in")
        if not os.path.exists(od_p):
            return {"ok": False, "kind": "missing_file", "message": f"OD file not found: {od_p}", "path_info": od_info}
        out_p, out_info = resolve_path(str(args.get("omx") or args.get("out") or "analysis/od.omx"), kind="out")
        mname = str(args.get("matrix_name") or "trips")
        omx = load_od(od_p, matrix_name=mname)
        fmt = str(args.get("omx_format") or "auto")
        saved = omx.save(out_p, format=fmt)
        return {**saved, "summary": omx.summary(), "path_info": out_info}

    if action == "export_gmns":
        src = args.get("project") or args.get("network")
        if not src:
            return {"ok": False, "kind": "missing_required_argument", "message": "project or network is required for action='export_gmns'"}
        src_p, _ = resolve_path(str(src), kind="in")
        if not os.path.exists(src_p):
            return {"ok": False, "kind": "missing_file", "message": f"source not found: {src_p}"}
        taz_p = None
        if args.get("taz"):
            taz_p, _ = resolve_path(str(args["taz"]), kind="in")
        out_dir, out_info = resolve_path(str(args.get("out") or "analysis/gmns"), kind="out")
        bundle = load_network(src_p, taz_source=taz_p, one_way=bool(args.get("one_way", False)))
        res = export_gmns(bundle, out_dir)
        return {**res, "path_info": out_info}

    if action == "export_flows":
        if not args.get("project"):
            return {"ok": False, "kind": "missing_required_argument", "message": "project (.sqlite) is required for action='export_flows'"}
        proj_p, proj_info = resolve_path(str(args["project"]), kind="in")
        if not os.path.exists(proj_p):
            return {"ok": False, "kind": "missing_file", "message": f"project not found: {proj_p}", "path_info": proj_info}
        out_csv, out_info = resolve_path(str(args.get("out") or "analysis/link_flows.csv"), kind="out")
        if not out_csv.lower().endswith(".csv"):
            out_csv = out_csv + ".csv"
        out_geojson = os.path.splitext(out_csv)[0] + ".geojson"
        import csv as _csv
        with TrafficProject(proj_p) as proj:
            req_rid = args.get("run_id")
            if req_rid is not None:
                run_row = proj.conn.execute("SELECT * FROM assignment_runs WHERE run_id = ?", (int(req_rid),)).fetchone()
            else:
                run_row = proj.conn.execute("SELECT * FROM assignment_runs ORDER BY run_id DESC LIMIT 1").fetchone()
            if not run_row:
                return {"ok": False, "kind": "missing_file", "message": "no assignment runs stored in project"}
            rid = int(run_row["run_id"])
            rows = proj.conn.execute(
                """
                SELECT f.link_id, f.flow_ab, f.flow_ba, f.flow_tot, f.vc, f.congested_time_min, f.los,
                       l.a_node, l.b_node, l.klass, l.capacity, l.speed_kmh, l.length_m, l.geometry_json
                FROM link_flows f
                JOIN links l ON l.link_id = f.link_id
                WHERE f.run_id = ?
                ORDER BY l.rowid
                """,
                (rid,),
            ).fetchall()
        os.makedirs(os.path.dirname(os.path.abspath(out_csv)) or ".", exist_ok=True)
        features: list[dict[str, Any]] = []
        with open(out_csv, "w", encoding="utf-8", newline="") as fh:
            w = _csv.writer(fh)
            w.writerow(["ID", "LINK_ID", "A_NODE", "B_NODE", "KLASS", "CAPACITY", "FLOW_AB", "FLOW_BA", "FLOW_TOT", "VC", "TIME_MIN", "LOS"])
            for idx, r in enumerate(rows, start=1):
                w.writerow([
                    idx, r["link_id"], r["a_node"], r["b_node"], r["klass"], round(float(r["capacity"]), 2),
                    round(float(r["flow_ab"]), 4), round(float(r["flow_ba"]), 4), round(float(r["flow_tot"]), 4),
                    round(float(r["vc"]), 6), round(float(r["congested_time_min"]), 4), r["los"],
                ])
                pts = json.loads(r["geometry_json"]) if r["geometry_json"] else []
                if len(pts) >= 2:
                    features.append({
                        "type": "Feature",
                        "properties": {
                            "ID": r["link_id"],
                            "KLASS": r["klass"],
                            "CAPACITY": round(float(r["capacity"]), 2),
                            "FLOW": round(float(r["flow_tot"]), 4),
                            "FLOW_AB": round(float(r["flow_ab"]), 4),
                            "FLOW_BA": round(float(r["flow_ba"]), 4),
                            "VC": round(float(r["vc"]), 6),
                            "TIME_MIN": round(float(r["congested_time_min"]), 4),
                            "LOS": r["los"],
                        },
                        "geometry": {"type": "LineString", "coordinates": pts},
                    })
        with open(out_geojson, "w", encoding="utf-8") as fh:
            json.dump({"type": "FeatureCollection", "features": features}, fh, ensure_ascii=False)
        return {
            "ok": True,
            "run_id": rid,
            "run_name": run_row["run_name"],
            "method": run_row["method"],
            "links_exported": len(rows),
            "csv": os.path.abspath(out_csv),
            "geojson": os.path.abspath(out_geojson),
            "hint": "Join csv to TransCAD .dbd via LINK_ID or pass geojson directly to tc_style_overlay / tc_draw_features",
            "path_info": out_info,
        }

    if action == "import_dbd":
        if not args.get("project"):
            return {"ok": False, "kind": "missing_required_argument", "message": "project (.sqlite) is required for action='import_dbd'"}
        proj_p, proj_info = resolve_path(str(args["project"]), kind="out")
        src_dbd = args.get("dbd") or args.get("network")
        layer_name = args.get("layer")
        if not src_dbd and not layer_name:
            return {"ok": False, "kind": "missing_required_argument", "message": "give dbd (.dbd/.shp path) or layer (open TransCAD layer) for action='import_dbd'"}
        shp_p = None
        attr_csv = None
        ffb_columns: list[str] = []
        opened_temp_map = None
        mounted_temp_layer = None
        active_map = None

        def _discover_base_map() -> str | None:
            import glob as _glob
            cands: list[str] = []
            if args.get("base_map"):
                bm, _ = resolve_path(str(args["base_map"]), kind="in")
                cands.append(bm)
            home = os.path.expanduser("~")
            cands.extend([
                os.path.join(home, "TransCAD", "wtest", "NESOUTH.MAP"),
                os.path.join(home, "Documents", "Caliper", "TransCAD Demo 6.0", "Tutorial", "BESTROUT.MAP"),
                os.path.join(home, "Documents", "Caliper", "TransCAD Demo 6.0", "Tutorial", "AshLanduse.map"),
            ])
            docs_cal = os.path.join(home, "Documents", "Caliper")
            if os.path.isdir(docs_cal):
                cands.extend(sorted(_glob.glob(os.path.join(docs_cal, "**", "*.map"), recursive=True))[:10])
            for c in cands:
                if c and os.path.isfile(c):
                    return c
            return None

        try:
            if src_dbd:
                cand_p, _ = resolve_path(str(src_dbd), kind="in")
                if cand_p.lower().endswith(".shp"):
                    if not os.path.exists(cand_p):
                        return {"ok": False, "kind": "missing_file", "message": f"shapefile not found: {cand_p}"}
                    shp_p = cand_p
                elif cand_p.lower().endswith(".dbd"):
                    if not os.path.exists(cand_p):
                        return {"ok": False, "kind": "missing_file", "message": f"TransCAD .dbd not found: {cand_p}"}
                    from server.tools.map_layers import (
                        tool_add_layer,
                        tool_close_map,
                        tool_export_shapefile,
                        tool_open_map,
                    )
                    temp_dir = os.path.join(os.path.dirname(proj_p) or ".", "_dbd_bridge")
                    os.makedirs(temp_dir, exist_ok=True)
                    exp_shp = os.path.join(temp_dir, f"dbd_{int(time.time() * 1000) % 1000000}.shp")
                    cand_csv = os.path.splitext(exp_shp)[0] + "_attrs.csv"
                    # Step 1: Export native FFB (.bin/.DCB) attributes directly (ExportShapefile omits .dbf on TransCAD 6.0)
                    sibling_bin = os.path.splitext(cand_p)[0] + ".bin"
                    if os.path.exists(sibling_bin) or os.path.exists(os.path.splitext(cand_p)[0] + ".BIN"):
                        try:
                            ffb_res = tool_export_table({"kind": "ffb", "source": cand_p, "path": cand_csv})
                            if ffb_res.get("ok") and os.path.isfile(cand_csv):
                                attr_csv = cand_csv
                                ffb_columns = list(ffb_res.get("columns") or [])
                        except Exception:
                            attr_csv = None
                    # Step 2: Mount .dbd onto a map window (opening a temporary neutral base map if needed) & ExportShapefile
                    ok_maps, live_maps = DRIVER.try_call("GetMapNames")
                    live_list = [str(m) for m in live_maps] if (ok_maps and isinstance(live_maps, (list, tuple))) else []
                    active_map = live_list[0] if live_list else None
                    if not active_map:
                        bm = _discover_base_map()
                        if not bm:
                            return {
                                "ok": False,
                                "kind": "missing_file",
                                "message": "no map window is open and no neutral base .map was found; pass base_map or open a .map first",
                            }
                        om = tool_open_map({"path": bm})
                        if not om.get("ok") or not om.get("map"):
                            return {"ok": False, "kind": "dbd_export_failed", "message": f"failed to open base_map {bm}: {om}"}
                        active_map = str(om["map"])
                        opened_temp_map = active_map
                    alias = f"DSH_DBD_{int(time.time() * 1000) % 100000}"
                    al = tool_add_layer({"map": active_map, "layer": alias, "file": cand_p})
                    if not al.get("ok"):
                        # If the currently open map already contains this .dbd ("Duplicate layer."), retry on a fresh neutral base map
                        bm = _discover_base_map()
                        if bm and opened_temp_map is None:
                            om = tool_open_map({"path": bm})
                            if om.get("ok") and om.get("map"):
                                active_map = str(om["map"])
                                opened_temp_map = active_map
                                al = tool_add_layer({"map": active_map, "layer": alias, "file": cand_p})
                    if not al.get("ok") or not al.get("layer"):
                        return {"ok": False, "kind": "dbd_export_failed", "message": f"failed to mount .dbd layer: {al.get('message') or al}", "detail": al}
                    mounted_temp_layer = str(al["layer"])
                    exp_res = tool_export_shapefile({"layer": mounted_temp_layer, "path": exp_shp})
                    if not exp_res.get("ok"):
                        return {"ok": False, "kind": "dbd_export_failed", "message": f"ExportShapefile failed: {exp_res.get('message') or exp_res}", "detail": exp_res}
                    shp_p = exp_shp
                else:
                    return {"ok": False, "kind": "invalid_argument", "message": f"expected .dbd or .shp path, got: {cand_p}"}
            else:
                from server.tools.map_layers import tool_export_shapefile
                temp_dir = os.path.join(os.path.dirname(proj_p) or ".", "_dbd_bridge")
                os.makedirs(temp_dir, exist_ok=True)
                exp_shp = os.path.join(temp_dir, f"layer_{int(time.time() * 1000) % 1000000}.shp")
                exp_res = tool_export_shapefile({"layer": str(layer_name), "path": exp_shp})
                if not exp_res.get("ok"):
                    return {"ok": False, "kind": "dbd_export_failed", "message": f"failed to export layer via TransCAD COM: {exp_res.get('message') or exp_res}", "detail": exp_res}
                shp_p = exp_shp

            bundle = load_network(
                shp_p,
                attr_csv=attr_csv,
                default_speed=float(args.get("speed", 40.0)),
                default_capacity=float(args.get("capacity", 1000.0)),
                one_way=bool(args.get("one_way", False)),
                coord_mode=str(args.get("coord_mode") or "auto"),
                length_unit=str(args.get("length_unit") or "auto"),
            )
            from engine.network_builder import auto_snap_bundle_if_fragmented
            bundle, snap_report = auto_snap_bundle_if_fragmented(
                bundle,
                snap_m=float(args.get("snap_m") or 0.0),
                auto_snap=bool(args.get("auto_snap", False)),
            )
            ftn_arg = int(args["first_thru_node"]) if args.get("first_thru_node") is not None else None
            with TrafficProject(proj_p) as proj:
                imp = proj.import_bundle(
                    bundle,
                    default_alpha=float(args.get("bpr_alpha", 0.15)),
                    default_beta=float(args.get("bpr_beta", 4.0)),
                    first_thru_node=ftn_arg,
                )
                topo = proj.validate_topology()
            res_dbd = {
                "ok": True,
                "source_dbd": os.path.abspath(str(src_dbd)) if src_dbd else None,
                "source_shp": os.path.abspath(shp_p),
                "attributes_merged_from_ffb": bool(attr_csv),
                "ffb_columns": ffb_columns,
                "length_sources": bundle.metadata.get("length_sources", []),
                **imp,
                "topology": topo,
                "path_info": proj_info,
            }
            if snap_report is not None:
                res_dbd["snapping"] = snap_report
            return res_dbd
        finally:
            if opened_temp_map:
                try:
                    from server.tools.map_layers import tool_close_map
                    tool_close_map({"map": opened_temp_map})
                except Exception:
                    pass
            elif mounted_temp_layer and active_map:
                try:
                    DRIVER.try_call("DropLayer", active_map, mounted_temp_layer)
                except Exception:
                    pass

    if action == "import_mtx":
        mtx_raw = args.get("mtx") or args.get("od")
        if not mtx_raw:
            return {"ok": False, "kind": "missing_required_argument", "message": "mtx (.mtx path) is required for action='import_mtx'"}
        mtx_p, _ = resolve_path(str(mtx_raw), kind="in")
        if not os.path.exists(mtx_p):
            return {"ok": False, "kind": "missing_file", "message": f"TransCAD .mtx not found: {mtx_p}"}
        omx_out, out_info = resolve_path(str(args.get("omx") or args.get("out") or (os.path.splitext(mtx_p)[0] + ".omx")), kind="out")
        row_ids = [str(z) for z in (args.get("od_zone_ids") or [])]
        col_ids = list(row_ids)
        matrix_cores: list[str] = []
        req_core = str(args.get("core") or "").strip()

        if not row_ids and args.get("taz"):
            taz_p, _ = resolve_path(str(args["taz"]), kind="in")
            with open(taz_p, "r", encoding="utf-8-sig") as fh:
                tjson = json.load(fh)
            row_ids = [str(z["id"]) for z in (tjson.get("zones_data") or [])]
            col_ids = list(row_ids)

        if not row_ids or req_core.lower() == "all":
            # Native GISDK macro tc_matrix_meta reads row/col labels & core names via CreateMatrixCurrency
            from server.tools.plan import ensure_macro_db, rebuild_macro_db
            try:
                meta = DRIVER.macro("tc_matrix_meta", ensure_macro_db(), os.path.abspath(mtx_p))
            except GisdkError as exc:
                if "couldn't find macro" in exc.message.lower():
                    meta = DRIVER.macro("tc_matrix_meta", rebuild_macro_db(), os.path.abspath(mtx_p))
                else:
                    meta = None
            if isinstance(meta, (list, tuple)) and len(meta) >= 3 and meta[0] == 1:
                if not row_ids and isinstance(meta[1], (list, tuple)) and meta[1]:
                    row_ids = [str(v) for v in meta[1]]
                if not col_ids and isinstance(meta[2], (list, tuple)) and meta[2]:
                    col_ids = [str(v) for v in meta[2]]
                if len(meta) >= 4 and isinstance(meta[3], (list, tuple)):
                    matrix_cores = [str(v) for v in meta[3]]
        if not row_ids or not col_ids:
            return {
                "ok": False,
                "kind": "missing_required_argument",
                "message": "could not auto-read .mtx labels via tc_matrix_meta; pass od_zone_ids or taz",
            }

        # Determine target core list: 'all' imports every core into /data/<core>; otherwise a single requested or default core
        if req_core.lower() == "all":
            target_cores = list(matrix_cores) if matrix_cores else [""]
        elif req_core:
            target_cores = [req_core]
        else:
            target_cores = [""]

        tmp_csv = os.path.splitext(omx_out)[0] + ".__mtx_import.csv"
        try:
            omx_combined: OMXFile | None = None
            imported_cores: list[str] = []
            for c_idx, cname in enumerate(target_cores):
                exp_args: dict[str, Any] = {
                    "kind": "matrix",
                    "source": mtx_p,
                    "rows": row_ids,
                    "columns": col_ids,
                    "path": tmp_csv,
                }
                if cname:
                    exp_args["core"] = cname
                exp = tool_export_table(exp_args)
                if not exp.get("ok"):
                    return {"ok": False, "kind": "mtx_export_failed", "message": f"failed to bridge .mtx (core={cname or 'default'}): {exp.get('message') or exp}", "detail": exp}
                mname = (
                    cname
                    if cname
                    else str(args.get("matrix_name") or (matrix_cores[0] if matrix_cores else "trips"))
                )
                if len(target_cores) == 1 and args.get("matrix_name"):
                    mname = str(args["matrix_name"])
                part = OMXFile.from_csv(tmp_csv, matrix_name=mname)
                if omx_combined is None:
                    omx_combined = part
                else:
                    omx_combined.add_matrix(mname, part.get_matrix(mname))
                imported_cores.append(mname)
            assert omx_combined is not None
            saved = omx_combined.save(omx_out, format=str(args.get("omx_format") or "auto"))
            return {
                **saved,
                "source_mtx": mtx_p,
                "matrix_cores": matrix_cores,
                "imported_cores": imported_cores,
                "summary": omx_combined.summary(),
                "path_info": out_info,
            }
        finally:
            if os.path.exists(tmp_csv):
                try:
                    os.remove(tmp_csv)
                except OSError:
                    pass

    if action == "export_mtx":
        omx_raw = args.get("omx") or args.get("od")
        if not omx_raw:
            return {"ok": False, "kind": "missing_required_argument", "message": "omx or od path is required for action='export_mtx'"}
        omx_p, _ = resolve_path(str(omx_raw), kind="in")
        if not os.path.exists(omx_p):
            return {"ok": False, "kind": "missing_file", "message": f"OD/OMX not found: {omx_p}"}
        mtx_out, out_info = resolve_path(str(args.get("mtx") or args.get("out") or (os.path.splitext(omx_p)[0] + ".mtx")), kind="out")
        from server.tools.matrix import _create_matrix_from_csv_dynamic, tool_matrix_create, tool_matrix_values
        req_core = str(args.get("core") or "").strip()
        mname = args.get("matrix_name") or (None if req_core.lower() == "all" else (req_core or None))
        omx = load_od(omx_p, matrix_name=mname)
        zones = [str(z) for z in omx.get_lookup()]

        # Multi-core or arbitrary-ID dynamic creation via CreateMatrixFromView (default when no explicit template)
        if not args.get("template"):
            if req_core.lower() == "all":
                mat_names = omx.list_matrices()
            else:
                mat_names = [mname if (mname and mname in omx.matrices) else omx.list_matrices()[0]]
            core_dict = {
                mn: [round(float(v), 6) for v in omx.get_matrix(mn).reshape(-1)]
                for mn in mat_names
            }
            dyn = _create_matrix_from_csv_dynamic(mtx_out, zones, core_dict)
            if dyn["ok"]:
                check = zones[: min(2, len(zones))]
                rb_vals = None
                rb_ok = False
                try:
                    back = tool_matrix_values({"path": mtx_out, "rows": check, "columns": check, "core": dyn["cores"][0]})
                    rb_vals = back.get("values")
                    rb_ok = bool(back.get("ok"))
                except Exception:
                    rb_ok = False
                return {
                    "ok": True,
                    "method": "CreateMatrixFromView",
                    "mtx": dyn["matrix"],
                    "template": None,
                    "zones": len(zones),
                    "cores": dyn["cores"],
                    "cells_written": dyn["cells_written"],
                    "readback": rb_vals,
                    "readback_ok": rb_ok,
                    "path_info": out_info,
                }

        mat = omx.get_matrix(mname)
        flat_vals = [round(float(v), 6) for v in mat.reshape(-1)]
        create_args: dict[str, Any] = {
            "ids": zones,
            "out": mtx_out,
            "values": flat_vals,
        }
        if args.get("template"):
            create_args["template"] = str(args["template"])
        cr = tool_matrix_create(create_args)
        if not cr.get("ok"):
            return {
                "ok": False,
                "kind": "mtx_create_failed",
                "message": f"failed to write .mtx via tc_matrix_create: {cr.get('hint') or cr.get('message') or cr}",
                "detail": cr,
                "path_info": out_info,
            }
        return {
            "ok": True,
            "method": cr.get("method", "template_fill"),
            "mtx": cr.get("matrix") or mtx_out,
            "template": cr.get("template"),
            "zones": len(zones),
            "cores": cr.get("cores"),
            "cells_written": cr.get("cells_written", len(flat_vals)),
            "readback": cr.get("readback"),
            "readback_ok": cr.get("readback_ok"),
            "path_info": out_info,
        }

    if action == "clean_network":
        src = args.get("network") or args.get("project")
        if not src:
            return {"ok": False, "kind": "missing_required_argument", "message": "network or project is required for action='clean_network'"}
        src_p, _ = resolve_path(str(src), kind="in")
        if not os.path.exists(src_p):
            return {"ok": False, "kind": "missing_file", "message": f"network not found: {src_p}"}
        bundle = load_network(src_p, one_way=bool(args.get("one_way", False)))
        prof_arg = _resolve_profile_or_scorer(args["profile"], allow_bare_name=True) if args.get("profile") else None
        cleaned, rep = build_clean_network(
            bundle,
            profile=prof_arg,
            split_intersections=True,
            protect_grade_separated=bool(args.get("protect_grade_separated", True)),
            min_stub_m=float(args.get("min_stub_m", 15.0)),
            consolidate_radius_m=float(args.get("consolidate_radius_m", 0.0)),
            snap_m=float(args.get("snap_m") or 0.0),
        )
        rep["validation"] = validate_bundle(cleaned)
        if args.get("out"):
            out_dir, _ = resolve_path(str(args["out"]), kind="out")
            rep["gmns_exported"] = export_gmns(cleaned, out_dir)
        if args.get("project") and args.get("network"):
            proj_p, _ = resolve_path(str(args["project"]), kind="out")
            with TrafficProject(proj_p) as proj:
                rep["project_saved"] = proj.import_bundle(cleaned)
        return rep

    if action == "remap_od":
        if not args.get("src_zones") or not args.get("dst_zones"):
            return {"ok": False, "kind": "missing_required_argument", "message": "src_zones and dst_zones are required for action='remap_od'"}
        od_raw = args.get("omx") or args.get("od")
        if not od_raw:
            return {"ok": False, "kind": "missing_required_argument", "message": "od or omx is required for action='remap_od'"}
        src_z, _ = resolve_path(str(args["src_zones"]), kind="in")
        dst_z, _ = resolve_path(str(args["dst_zones"]), kind="in")
        od_p, _ = resolve_path(str(od_raw), kind="in")
        for label, fp in (("src_zones", src_z), ("dst_zones", dst_z), ("od", od_p)):
            if not os.path.exists(fp):
                return {"ok": False, "kind": "missing_file", "message": f"{label} not found: {fp}"}
        out_raw = str(args.get("out") or args.get("omx") or "analysis/remapped_od.json")
        out_p, out_info = resolve_path(out_raw, kind="out")
        try:
            rem = remap_od_by_overlap(
                src_z,
                dst_z,
                od_p,
                matrix_name=args.get("matrix_name"),
                zero_diagonal=bool(args.get("zero_diagonal", False)),
            )
        except ValueError as exc:
            return {"ok": False, "kind": "invalid_od", "message": str(exc)}
        out_omx = rem.pop("omx")
        os.makedirs(os.path.dirname(os.path.abspath(out_p)) or ".", exist_ok=True)
        ext = os.path.splitext(out_p)[1].lower()
        if ext in (".omx", ".omxz"):
            saved = out_omx.save(out_p, format=str(args.get("omx_format") or "auto"))
            rem["out"] = saved["path"]
            rem["omx_saved"] = saved
        elif ext == ".csv":
            rem["out"] = out_omx.to_csv(out_p, matrix_name=rem["matrix_name"])
        else:
            pairs, zids = out_omx.to_od_pairs(rem["matrix_name"])
            with open(out_p, "w", encoding="utf-8") as fh:
                json.dump({"zones": zids, "pairs": pairs}, fh, ensure_ascii=False, indent=2)
            rem["out"] = os.path.abspath(out_p)
            rem["pairs"] = len(pairs)
        rem["path_info"] = out_info
        return rem

    if action == "four_step":
        if not args.get("network"):
            return {"ok": False, "kind": "missing_required_argument", "message": "network is required for action='four_step'"}
        net_p, _ = resolve_path(str(args["network"]), kind="in")
        if not os.path.exists(net_p):
            return {"ok": False, "kind": "missing_file", "message": f"network not found: {net_p}"}
        taz_p = None
        if args.get("taz"):
            taz_p, _ = resolve_path(str(args["taz"]), kind="in")
        proj_p = ":memory:"
        if args.get("project"):
            proj_p, _ = resolve_path(str(args["project"]), kind="out")
        omx_out = None
        if args.get("omx") or args.get("out"):
            omx_out, _ = resolve_path(str(args.get("omx") or args.get("out")), kind="out")

        prof_arg = _resolve_profile_or_scorer(args["profile"], allow_bare_name=True) if args.get("profile") else None

        def _exec_four_step() -> dict[str, Any]:
            return run_four_step(
                net_p,
                taz_source=taz_p,
                project_path=proj_p,
                omx_out=omx_out,
                profile=prof_arg,
                consolidate_radius_m=float(args.get("consolidate_radius_m", 0.0)),
                gamma=float(args.get("gamma", 0.12)),
                method=str(args.get("method") or "bfw"),
                max_iter=int(args.get("max_iter", 100)),
                rel_gap_tol=float(args.get("rel_gap", 1e-3)),
                one_way=bool(args.get("one_way", False)),
                feedback_iters=int(args.get("feedback_iters", 3)),
            )

        if args.get("async_mode"):
            return DEFAULT_JOBS.submit("four_step", _exec_four_step)
        return _exec_four_step()

    if not args.get("project"):
        return {"ok": False, "kind": "missing_required_argument", "message": "project (.sqlite path) is required"}

    if action == "build":
        proj_p, proj_info = resolve_path(str(args["project"]), kind="out")
        net_p = None
        if args.get("network"):
            net_p, net_info = resolve_path(str(args["network"]), kind="in")
            if not os.path.exists(net_p):
                return {"ok": False, "kind": "missing_file", "message": f"network not found: {net_p}", "path_info": net_info}
        taz_p = None
        if args.get("taz"):
            taz_p, taz_info = resolve_path(str(args["taz"]), kind="in")
            if not os.path.exists(taz_p):
                return {"ok": False, "kind": "missing_file", "message": f"TAZ JSON not found: {taz_p}", "path_info": taz_info}
        if not net_p and not taz_p:
            return {"ok": False, "kind": "missing_required_argument", "message": "give network and/or taz for action='build'"}
        try:
            with TrafficProject(proj_p) as proj:
                imp = proj.import_from_network_and_taz(
                    network_path=net_p,
                    taz_path=taz_p,
                    one_way=bool(args.get("one_way", False)),
                    default_speed=float(args.get("speed", 40.0)),
                    default_capacity=float(args.get("capacity", 1000.0)),
                    default_alpha=float(args.get("bpr_alpha", 0.15)),
                    default_beta=float(args.get("bpr_beta", 4.0)),
                    connector_speed=float(args.get("connector_speed", 20.0)),
                    connector_capacity=float(args.get("connector_capacity", 1500.0)),
                    connector_penalty_min=float(args.get("connector_penalty_min", 0.0)),
                    first_thru_node=int(args["first_thru_node"]) if args.get("first_thru_node") is not None else None,
                    snap_m=float(args.get("snap_m") or 0.0),
                    auto_snap=bool(args.get("auto_snap", False)),
                )
                topo = proj.validate_topology()
            return {"ok": True, **imp, "topology": topo, "path_info": proj_info}
        except sqlite3.IntegrityError as exc:
            return {"ok": False, "kind": "topology_violation", "message": str(exc), "path_info": proj_info}

    if action == "validate":
        proj_p, proj_info = resolve_path(str(args["project"]), kind="in")
        if not os.path.exists(proj_p):
            return {"ok": False, "kind": "missing_file", "message": f"project not found: {proj_p}", "path_info": proj_info}
        with TrafficProject(proj_p) as proj:
            val = proj.validate_topology()
            if args.get("counts"):
                cnt_p, _ = resolve_path(str(args["counts"]), kind="in")
                if not os.path.exists(cnt_p):
                    return {"ok": False, "kind": "missing_file", "message": f"observed counts file not found: {cnt_p}"}
                fhwa_val = validate_project_run(
                    proj,
                    cnt_p,
                    run_id=int(args["run_id"]) if args.get("run_id") is not None else None,
                    screenline_map=args.get("screenlines"),
                )
                val["fhwa_validation"] = fhwa_val
                if not fhwa_val.get("ok"):
                    val["ok"] = False
        return {**val, "db_path": proj_p, "path_info": proj_info}

    if action == "odme":
        proj_p, proj_info = resolve_path(str(args["project"]), kind="rw")
        if not os.path.exists(proj_p):
            return {"ok": False, "kind": "missing_file", "message": f"project not found: {proj_p}", "path_info": proj_info}
        od_src = args.get("omx") or args.get("od")
        if not od_src:
            return {"ok": False, "kind": "missing_required_argument", "message": "omx or od path is required for action='odme'"}
        if not args.get("counts"):
            return {"ok": False, "kind": "missing_required_argument", "message": "counts (observed CSV/JSON path) is required for action='odme'"}
        od_p, _ = resolve_path(str(od_src), kind="in")
        cnt_p, _ = resolve_path(str(args["counts"]), kind="in")
        for lbl, fp in (("od", od_p), ("counts", cnt_p)):
            if not os.path.exists(fp):
                return {"ok": False, "kind": "missing_file", "message": f"{lbl} not found: {fp}"}
        mname = args.get("matrix_name")
        try:
            omx = load_od(od_p, matrix_name=mname)
        except ValueError as exc:
            return {"ok": False, "kind": "invalid_od", "message": str(exc)}
        dir_bpr = bool(args.get("directional_bpr", False))
        run_name = str(args.get("run_name") or f"odme_{int(time.time())}")
        with TrafficProject(proj_p) as proj:
            g = proj.to_csr_graph(directional_bpr=dir_bpr)
            cal = calibrate_od_matrix(
                g,
                omx,
                cnt_p,
                matrix_name=mname,
                max_outer_iter=int(args.get("max_outer_iter", 12)),
                inner_max_iter=int(args.get("max_iter", 60)),
                inner_rel_gap=float(args.get("rel_gap", 1e-3)),
                prior_weight=float(args.get("prior_weight", 0.02)),
                damping=float(args.get("damping", 0.65)),
                min_scale=float(args.get("min_scale", 0.15)),
                max_scale=float(args.get("max_scale", 4.0)),
                backend=str(args.get("backend") or "auto"),
                screenline_map=args.get("screenlines"),
            )
            if not cal.get("ok"):
                return {**cal, "db_path": proj_p, "path_info": proj_info}
            cal_omx = cal.pop("calibrated_omx")
            assign_res = cal.pop("assignment_result")
            cal["run_id"] = proj.save_assignment_result(run_name, assign_res)
            cal["run_name"] = run_name
            cal["assignment_relative_gap"] = assign_res.get("relative_gap")
            cal["assignment_total_flow"] = assign_res.get("total_flow")
        if args.get("out"):
            out_p, out_info = resolve_path(str(args["out"]), kind="out")
            os.makedirs(os.path.dirname(os.path.abspath(out_p)) or ".", exist_ok=True)
            ext = os.path.splitext(out_p)[1].lower()
            if ext in (".omx", ".omxz"):
                saved = cal_omx.save(out_p, format=str(args.get("omx_format") or "auto"))
                cal["out"] = saved["path"]
                cal["omx_saved"] = saved
            elif ext == ".csv":
                cal["out"] = cal_omx.to_csv(out_p, matrix_name=cal["matrix_name"])
            else:
                pairs, zids = cal_omx.to_od_pairs(cal["matrix_name"])
                with open(out_p, "w", encoding="utf-8") as fh:
                    json.dump({"zones": zids, "pairs": pairs}, fh, ensure_ascii=False, indent=2)
                cal["out"] = os.path.abspath(out_p)
            cal["out_path_info"] = out_info
        cal["db_path"] = proj_p
        cal["path_info"] = proj_info
        return cal

    if action in ("assign", "dta", "select_link"):
        proj_kind = "rw" if action == "assign" else "in"
        proj_p, proj_info = resolve_path(str(args["project"]), kind=proj_kind)
        if not os.path.exists(proj_p):
            return {"ok": False, "kind": "missing_file", "message": f"project not found: {proj_p}", "path_info": proj_info}
        od_src = args.get("omx") or args.get("od")
        if not od_src:
            return {"ok": False, "kind": "missing_required_argument", "message": f"omx or od path is required for action={action!r}"}
        od_p, od_info = resolve_path(str(od_src), kind="in")
        if not os.path.exists(od_p):
            return {"ok": False, "kind": "missing_file", "message": f"OD/OMX file not found: {od_p}", "path_info": od_info}
        mname = args.get("matrix_name")
        try:
            omx = load_od(od_p, matrix_name=mname)
        except ValueError as exc:
            msg = str(exc)
            return {
                "ok": False,
                "kind": "od_zero_matched_demand" if "od_zero_matched_demand" in msg else "invalid_od",
                "message": msg,
                "path_info": od_info,
            }

        dir_bpr = bool(args.get("directional_bpr", False))

        if action == "dta":
            factors = args.get("period_factors") or [0.75, 1.15, 1.30, 0.80]
            p_min = float(args.get("period_minutes", 15.0))

            def _exec_dta() -> dict[str, Any]:
                with TrafficProject(proj_p) as proj:
                    g = proj.to_csr_graph(directional_bpr=dir_bpr)
                res = run_quasi_dta(
                    g,
                    omx.get_matrix(mname),
                    omx.get_lookup(),
                    period_factors=factors,
                    period_minutes=p_min,
                    method=str(args.get("method") or "bfw"),
                    max_iter=int(args.get("max_iter", 60)),
                    rel_gap_tol=float(args.get("rel_gap", 1e-3)),
                    backend=str(args.get("backend") or "auto"),
                )
                res["db_path"] = proj_p
                res["path_info"] = proj_info
                return res

            if args.get("async_mode"):
                return DEFAULT_JOBS.submit("quasi_dta", _exec_dta)
            return _exec_dta()

        if action == "select_link":
            tlinks = args.get("target_links")
            if not tlinks:
                return {"ok": False, "kind": "missing_required_argument", "message": "target_links is required for action='select_link'"}
            with TrafficProject(proj_p) as proj:
                g = proj.to_csr_graph(directional_bpr=dir_bpr)
            sl = select_link_analysis(
                g,
                tlinks,
                omx.get_matrix(mname),
                omx.get_lookup(),
                backend=str(args.get("backend") or "auto"),
                top_n=int(args.get("top_n", 20)),
                mode="ue_proportional",
                method=str(args.get("method") or "bfw"),
                max_iter=int(args.get("max_iter", 80)),
                rel_gap_tol=float(args.get("rel_gap", 1e-3)),
            )
            sl["db_path"] = proj_p
            sl["path_info"] = proj_info
            return sl

        # action == "assign"
        method = str(args.get("method") or "bfw")
        run_name = str(args.get("run_name") or f"{method}_{int(time.time())}")
        req_max_iter = int(args["max_iter"]) if args.get("max_iter") is not None else None
        req_rel_gap = float(args.get("rel_gap", 1e-4))
        req_warm = int(args["warm_start_run_id"]) if args.get("warm_start_run_id") is not None else None
        req_turns = args.get("turns")
        req_classes = args.get("classes")

        def _exec_assign() -> dict[str, Any]:
            try:
                with TrafficProject(proj_p) as proj:
                    if req_classes:
                        res = assign_project_multiclass(
                            proj,
                            omx,
                            req_classes,
                            method=method,
                            max_iter=req_max_iter,
                            rel_gap_tol=req_rel_gap,
                            backend=str(args.get("backend") or "auto"),
                            directional_bpr=dir_bpr,
                            save_run_name=run_name,
                            turns=req_turns,
                        )
                    else:
                        res = assign_project(
                            proj,
                            omx,
                            matrix_name=mname,
                            method=method,
                            max_iter=req_max_iter,
                            rel_gap_tol=req_rel_gap,
                            backend=str(args.get("backend") or "auto"),
                            directional_bpr=dir_bpr,
                            save_run_name=run_name,
                            warm_start_run_id=req_warm,
                            turns=req_turns,
                        )
            except ValueError as exc:
                msg = str(exc)
                return {
                    "ok": False,
                    "kind": "od_zero_matched_demand" if "od_zero_matched_demand" in msg else "invalid_od",
                    "message": msg,
                    "db_path": proj_p,
                    "path_info": proj_info,
                }
            compact = {k: v for k, v in res.items() if k not in ("arc_flows", "edge_flows", "arc_costs", "link_records")}
            if isinstance(compact.get("classes"), dict):
                compact["classes"] = {
                    cname: {ck: cv for ck, cv in cmeta.items() if ck != "per_link_veh"}
                    for cname, cmeta in compact["classes"].items()
                }
            compact["links_persisted"] = len(res.get("link_records") or [])
            compact["top_links"] = sorted(
                res.get("link_records") or [],
                key=lambda r: -r["vc"],
            )[:15]
            compact["db_path"] = proj_p
            compact["path_info"] = proj_info
            return compact

        if args.get("async_mode"):
            return DEFAULT_JOBS.submit(f"assign_{method}", _exec_assign)
        return _exec_assign()

    return {"ok": False, "kind": "invalid_argument", "message": f"unsupported action: {action}"}

