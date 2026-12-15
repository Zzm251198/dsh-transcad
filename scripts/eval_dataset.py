#!/usr/bin/env python
"""Offline evaluator for datasets/taz-od-v1 (and Hold-out cases) against dsh-transcad.

Evaluates:
1. TAZ generation quality via scripts/make_taz.py (--from-roads and --zones):
   - internal_zones, external_zones, sliver_count (<0.6 km2), barrier_void_zones
   - clockwise_ring_rate (verified directly from written ESRI .shp binary!)
   - interior_centroid_rate (strict point-in-polygon on every internal zone)
   - expressway_connector_violations, barrier_crossing_connectors, connectors_per_internal_zone
2. UE assignment calibration via scripts/analysis_shortest_path.py:
   - ue_relative_gap, ue_iterations, ue_converged
   - GEH < 5 rate, mean GEH, R^2 against reference_ue_flows.csv
   - disconnected_od_count, bottleneck_vc_gt_1, overloaded_connectors
3. Optional npm test status check.
"""
import argparse
import csv
import json
import math
import os
import shutil
import struct
import subprocess
import sys
import tempfile

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
MAKE_TAZ = os.path.join(REPO_ROOT, "scripts", "make_taz.py")
ANALYSIS = os.path.join(REPO_ROOT, "scripts", "analysis_shortest_path.py")

EXPRESSWAY_TOKENS = ("expressway", "freeway", "motorway", "highway", "高速", "快速")


def script_supports_flag(script_path, flag):
    r = subprocess.run(
        [sys.executable, script_path, "--help"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return flag in (r.stdout or "") + (r.stderr or "")


def signed_area_2d(ring):
    if len(ring) < 3:
        return 0.0
    pts = list(ring)
    if pts[0] != pts[-1]:
        pts.append(pts[0])
    s = 0.0
    for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
        s += x1 * y2 - x2 * y1
    return 0.5 * s


def point_in_ring(pt, ring):
    x, y = pt
    pts = list(ring)
    if len(pts) < 3:
        return False
    if pts[0] != pts[-1]:
        pts.append(pts[0])
    inside = False
    for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
        if (y1 > y) != (y2 > y):
            x_int = x1 + (y - y1) * (x2 - x1) / (y2 - y1)
            if x < x_int:
                inside = not inside
    return inside


def _orient(a, b, c):
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _segs_intersect(a, b, c, d):
    o1 = _orient(a, b, c)
    o2 = _orient(a, b, d)
    o3 = _orient(c, d, a)
    o4 = _orient(c, d, b)
    if (o1 > 0) != (o2 > 0) and (o3 > 0) != (o4 > 0):
        return True
    return False


def segment_crosses_polygon(a, b, ring):
    pts = list(ring)
    if pts[0] != pts[-1]:
        pts.append(pts[0])
    mid = ((a[0] + b[0]) * 0.5, (a[1] + b[1]) * 0.5)
    if point_in_ring(mid, pts) or point_in_ring(a, pts) or point_in_ring(b, pts):
        return True
    for p1, p2 in zip(pts, pts[1:]):
        if _segs_intersect(a, b, p1, p2):
            return True
    return False


def read_shp_polygon_rings(shp_path):
    """Read outer rings directly from an ESRI polygon shapefile to verify true CW winding."""
    rings = []
    if not os.path.exists(shp_path):
        return rings
    raw = open(shp_path, "rb").read()
    pos = 100
    while pos + 8 <= len(raw):
        _rec_no, content_words = struct.unpack(">ii", raw[pos:pos + 8])
        pos += 8
        end = pos + content_words * 2
        if end > len(raw):
            break
        stype = struct.unpack("<i", raw[pos:pos + 4])[0]
        if stype == 5:
            num_parts, num_pts = struct.unpack("<ii", raw[pos + 36:pos + 44])
            parts = list(struct.unpack(f"<{num_parts}i", raw[pos + 44:pos + 44 + 4 * num_parts]))
            pts_off = pos + 44 + 4 * num_parts
            pts = [struct.unpack("<dd", raw[pts_off + i * 16:pts_off + (i + 1) * 16]) for i in range(num_pts)]
            if parts:
                p0 = parts[0]
                p1 = parts[1] if len(parts) > 1 else num_pts
                rings.append(pts[p0:p1])
        pos = end
    return rings


def load_barrier_rings(case_dir):
    bp = os.path.join(case_dir, "barriers.geojson")
    if not os.path.exists(bp):
        return [], None
    data = json.load(open(bp, "r", encoding="utf-8-sig"))
    rings = []
    for feat in data.get("features") or []:
        geom = feat.get("geometry") or {}
        gt = geom.get("type")
        if gt == "Polygon":
            rings.append([(float(p[0]), float(p[1])) for p in geom["coordinates"][0]])
        elif gt == "MultiPolygon":
            for poly in geom["coordinates"]:
                rings.append([(float(p[0]), float(p[1])) for p in poly[0]])
        elif gt == "LineString":
            # Keep line barriers as thin polyline list too
            rings.append([(float(p[0]), float(p[1])) for p in geom["coordinates"]])
    return rings, bp


def is_expressway_klass(klass):
    k = str(klass or "").strip().lower()
    return any(tok in k for tok in EXPRESSWAY_TOKENS)


def segment_crosses_barrier(a, b, barrier_geom):
    # Distinguish closed polygon vs open polyline
    if len(barrier_geom) >= 4 and barrier_geom[0] == barrier_geom[-1]:
        return segment_crosses_polygon(a, b, barrier_geom)
    for p1, p2 in zip(barrier_geom, barrier_geom[1:]):
        if _segs_intersect(a, b, p1, p2):
            return True
    return False


def evaluate_taz_output(stem, barriers, roads_geo_path, sliver_thresh=0.6):
    state_p = stem + ".json"
    shp_p = stem + "_zones.shp"
    state = json.load(open(state_p, "r", encoding="utf-8"))
    zones = state.get("zones_data") or []
    conns = state.get("connectors_data") or []

    # Verify ESRI clockwise winding directly from the written .shp binary
    shp_rings = read_shp_polygon_rings(shp_p)
    cw_count = sum(1 for r in shp_rings if signed_area_2d(r) < 0)
    cw_rate = round(cw_count / len(shp_rings), 4) if shp_rings else 0.0

    int_zones = [z for z in zones if not z.get("is_external")]
    ext_zones = [z for z in zones if z.get("is_external")]
    int_ids = {z["id"] for z in int_zones}

    interior_ok = sum(1 for z in int_zones if point_in_ring((z["cx"], z["cy"]), z["ring"]))
    interior_rate = round(interior_ok / len(int_zones), 4) if int_zones else 0.0

    slivers = [z["id"] for z in int_zones if float(z.get("area_km2", 0.0)) < sliver_thresh]

    # Barrier void zones: generated internal zone whose centroid lies inside a polygon barrier
    void_zones = []
    for z in int_zones:
        for b in barriers:
            if len(b) >= 4 and b[0] == b[-1] and point_in_ring((z["cx"], z["cy"]), b):
                void_zones.append(z["id"])
                break

    # Connector checks
    exp_violations = 0
    barrier_crossings = 0
    per_int_zone = {zid: 0 for zid in int_ids}
    for c in conns:
        zid = c["zone_id"]
        if zid in per_int_zone:
            per_int_zone[zid] += 1
        if not c.get("is_external") and is_expressway_klass(c.get("link_klass")):
            exp_violations += 1
        a = (float(c["from"][0]), float(c["from"][1]))
        b = (float(c["to"][0]), float(c["to"][1]))
        if any(segment_crosses_barrier(a, b, bar) for bar in barriers):
            barrier_crossings += 1

    counts = list(per_int_zone.values())
    return {
        "total_zones": len(zones),
        "internal_zones": len(int_zones),
        "external_zones": len(ext_zones),
        "sliver_count": len(slivers),
        "barrier_void_zones": len(void_zones),
        "clockwise_ring_rate": cw_rate,
        "interior_centroid_rate": interior_rate,
        "expressway_connector_violations": exp_violations,
        "barrier_crossing_connectors": barrier_crossings,
        "connectors_total": len(conns),
        "connectors_per_internal_zone_min": min(counts) if counts else 0,
        "connectors_per_internal_zone_avg": round(sum(counts) / len(counts), 2) if counts else 0.0,
        "connectors_per_internal_zone_max": max(counts) if counts else 0,
    }


def build_ref_taz_state(case_dir, out_json):
    """Assemble a TAZ state JSON from taz_reference.geojson + connectors_reference.geojson + roads.geojson."""
    taz_geo = json.load(open(os.path.join(case_dir, "taz_reference.geojson"), "r", encoding="utf-8-sig"))
    conn_geo = json.load(open(os.path.join(case_dir, "connectors_reference.geojson"), "r", encoding="utf-8-sig"))
    zones_data = []
    for f in taz_geo.get("features") or []:
        p = f["properties"]
        c = p["centroid"]
        zones_data.append({
            "id": int(p["zone_id"]),
            "cx": float(c[0]),
            "cy": float(c[1]),
            "area_km2": float(p.get("area_km2", 1.0)),
            "is_external": p.get("zone_type") == "external",
            "ring": f["geometry"]["coordinates"][0],
        })
    connectors_data = []
    for f in conn_geo.get("features") or []:
        p = f["properties"]
        coords = f["geometry"]["coordinates"]
        connectors_data.append({
            "zone_id": int(p["zone_id"]),
            "from": coords[0],
            "to": coords[-1],
            "to_node": p.get("to_node"),
            "link_id": None,
            "link_klass": p.get("target_klass", "Road"),
            "is_external": False,
        })
    with open(out_json, "w", encoding="utf-8") as fh:
        json.dump({"zones_data": zones_data, "connectors_data": connectors_data}, fh)
    return out_json


def compute_geh_r2(ref_csv, ue_json_path):
    ue = json.load(open(ue_json_path, "r", encoding="utf-8"))
    rec_by_id = {str(r["ID"]): float(r["FLOW"]) for r in (ue.get("records") or [])}

    ref_vals = []
    mod_vals = []
    gehs = []
    with open(ref_csv, "r", encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            lid = str(row["link_id"])
            c = float(row["ref_flow"])
            m = rec_by_id.get(lid, 0.0)
            ref_vals.append(c)
            mod_vals.append(m)
            if m + c <= 1e-9:
                gehs.append(0.0)
            else:
                gehs.append(math.sqrt(2.0 * (m - c) ** 2 / (m + c)))

    n = len(ref_vals)
    geh_lt_5 = sum(1 for g in gehs if g < 5.0)
    mean_c = sum(ref_vals) / n if n else 0.0
    ss_res = sum((m - c) ** 2 for m, c in zip(mod_vals, ref_vals))
    ss_tot = sum((c - mean_c) ** 2 for c in ref_vals)
    r2 = 1.0 - (ss_res / ss_tot) if ss_tot > 1e-12 else 1.0

    ue_info = ue.get("ue") or {}
    diag = ue.get("diagnostics") or {}
    bottlenecks_gt_1 = sum(1 for r in (ue.get("records") or []) if float(r.get("VC", 0.0)) > 1.0)
    return {
        "ue_iterations": ue_info.get("iterations"),
        "ue_relative_gap": ue_info.get("relative_gap"),
        "ue_converged": ue_info.get("converged"),
        "links_compared": n,
        "geh_lt_5_count": geh_lt_5,
        "geh_lt_5_rate": round(geh_lt_5 / n, 4) if n else 0.0,
        "mean_geh": round(sum(gehs) / n, 3) if n else 0.0,
        "r2": round(r2, 4),
        "max_vc": ue.get("max_vc"),
        "bottleneck_vc_gt_1": bottlenecks_gt_1,
        "disconnected_od_count": diag.get("disconnected_od_count", 0),
        "overloaded_connector_count": diag.get("overloaded_connector_count", 0),
    }


def eval_case(case_dir, tmp_root, use_planner_defaults=True):
    meta = json.load(open(os.path.join(case_dir, "meta.json"), "r", encoding="utf-8-sig"))
    cid = meta["case_id"]
    roads_p = os.path.join(case_dir, "roads.geojson")
    od_p = os.path.join(case_dir, "od_pairs.json")
    ref_csv = os.path.join(case_dir, "reference_ue_flows.csv")
    c_tmp = os.path.join(tmp_root, cid)
    os.makedirs(c_tmp, exist_ok=True)

    result = {"case_id": cid, "kind": meta["kind"], "reference": {
        "zones": meta.get("zones"),
        "internal_zones": meta.get("internal_zones", meta.get("zones")),
        "external_zones": meta.get("external_zones", 0),
        "links": meta.get("links"),
        "od_pairs": meta.get("od_pairs"),
    }}

    has_barriers_flag = script_supports_flag(MAKE_TAZ, "--barriers")
    has_first_thru_flag = script_supports_flag(ANALYSIS, "--first-thru-node")
    has_conn_speed_flag = script_supports_flag(ANALYSIS, "--connector-speed")
    barriers, barriers_p = load_barrier_rings(case_dir)

    if meta["kind"] == "planner_workflow":
        # 1. Auto TAZ from roads (exact default planner invocation!)
        stem_auto = os.path.join(c_tmp, "taz_auto")
        cmd_auto = [sys.executable, MAKE_TAZ, "--from-roads", roads_p, "--out", stem_auto]
        if barriers_p and has_barriers_flag:
            cmd_auto += ["--barriers", barriers_p]
        r_auto = subprocess.run(cmd_auto, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r_auto.returncode == 0:
            result["taz_auto"] = evaluate_taz_output(stem_auto, barriers, roads_p)
        else:
            result["taz_auto"] = {"error": (r_auto.stderr or r_auto.stdout).strip()}

        # 2. Reference polygon TAZ (tests concave interior centroid + compliant connectors + barrier respect)
        ref_taz_geo = os.path.join(case_dir, "taz_reference.geojson")
        stem_ref = os.path.join(c_tmp, "taz_ref_polys")
        cmd_ref = [sys.executable, MAKE_TAZ, "--zones", ref_taz_geo, "--roads", roads_p, "--out", stem_ref]
        if barriers_p and has_barriers_flag:
            cmd_ref += ["--barriers", barriers_p]
        r_ref = subprocess.run(cmd_ref, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r_ref.returncode == 0:
            result["taz_on_ref_polygons"] = evaluate_taz_output(stem_ref, barriers, roads_p)
        else:
            result["taz_on_ref_polygons"] = {"error": (r_ref.stderr or r_ref.stdout).strip()}

        # 3. UE calibration using reference TAZ/connectors topology
        ref_state = build_ref_taz_state(case_dir, os.path.join(c_tmp, "ref_state.json"))
        ue_out = os.path.join(c_tmp, "ue.json")
        cmd_ue = [
            sys.executable, ANALYSIS,
            "--network", roads_p,
            "--taz", ref_state,
            "--od", od_p,
            "--method", "ue",
            "--max-iter", "150",
            "--rel-gap", "0.001",
            "--snap-m", "5",
            "--out", ue_out,
        ]
        if has_conn_speed_flag:
            cmd_ue += ["--connector-penalty-min", "0.0", "--connector-capacity", "99999"]
        r_ue = subprocess.run(cmd_ue, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r_ue.returncode == 0:
            result["ue_calibration"] = compute_geh_r2(ref_csv, ue_out)
        else:
            result["ue_calibration"] = {"error": (r_ue.stderr or r_ue.stdout).strip()}
    else:
        # International standard UE benchmark (Sioux Falls / Anaheim)
        ue_out = os.path.join(c_tmp, "ue.json")
        cmd_ue = [
            sys.executable, ANALYSIS,
            "--network", roads_p,
            "--od", od_p,
            "--method", "ue",
            "--one-way",
            "--max-iter", "150",
            "--rel-gap", "0.001",
            "--snap-m", "1",
            "--out", ue_out,
        ]
        if has_first_thru_flag and meta.get("first_thru_node", 1) > 1:
            cmd_ue += ["--first-thru-node", str(meta["first_thru_node"])]
        r_ue = subprocess.run(cmd_ue, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r_ue.returncode == 0:
            result["ue_calibration"] = compute_geh_r2(ref_csv, ue_out)
        else:
            result["ue_calibration"] = {"error": (r_ue.stderr or r_ue.stdout).strip()}

    return result


def main():
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Evaluate dsh-transcad against datasets/taz-od-v1")
    ap.add_argument("--dataset", default=os.path.join(REPO_ROOT, "datasets", "taz-od-v1"))
    ap.add_argument("--cases", help="comma-separated subset of case IDs")
    ap.add_argument("--out", help="optional path to write JSON evaluation report")
    ap.add_argument("--run-npm-test", action="store_true")
    args = ap.parse_args()

    manifest = json.load(open(os.path.join(args.dataset, "manifest.json"), "r", encoding="utf-8-sig"))
    case_ids = [c.strip() for c in args.cases.split(",") if c.strip()] if args.cases else manifest["cases"]

    tmp_root = tempfile.mkdtemp(prefix="dsh_eval_")
    try:
        report = {
            "dataset": manifest["dataset_id"],
            "cases": {},
        }
        for cid in case_ids:
            cdir = os.path.join(args.dataset, "cases", cid)
            report["cases"][cid] = eval_case(cdir, tmp_root)

        if args.run_npm_test:
            r = subprocess.run("npm test", cwd=REPO_ROOT, shell=True, capture_output=True, text=True, encoding="utf-8", errors="replace")
            report["npm_test"] = {
                "exit_code": r.returncode,
                "ok": r.returncode == 0,
            }

        if args.out:
            os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".", exist_ok=True)
            with open(args.out, "w", encoding="utf-8") as fh:
                json.dump(report, fh, ensure_ascii=False, indent=2)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
