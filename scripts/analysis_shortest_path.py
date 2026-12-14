#!/usr/bin/env python
"""Traffic analysis on a road network: shortest paths, AON / Frank-Wolfe BPR UE, Fratar OD balancing, and diagnostics.

Supports:
  --network          road network JSON (GeoJSON / polylines / links+nodes / records / roads_data)
                     (optional if --taz provides roads_data or --only-balance is used)
  --taz              TAZ state JSON (<stem>.json from make_taz.py): integrates centroid connectors
                     as directed virtual-impedance edges and splits road links at mid-link attachments
  --od               OD demand in JSON (coord pairs, zone_id pairs, zone matrix) or CSV (square matrix
                     matching tc_export_table(kind='matrix') or long table from_zone,to_zone,trips)
  --fratar-targets   optional JSON file or inline JSON {"productions":..., "attractions":...} to run
                     doubly-constrained Fratar OD balancing before assignment (or standalone with --only-balance)
  --bpr-params       optional JSON file or inline JSON of per-road-class (alpha, beta) BPR parameters
  --method           aon | ue (Frank-Wolfe BPR User Equilibrium with Beckmann golden-section line search)
  --out              JSON output with per-link records, connector_records, fratar audit, and diagnostics
"""

import argparse
import csv
import heapq
import itertools
import json
import math
import os
import sys

import numpy as np
from PIL import Image, ImageDraw

EARTH_R = 6371000.0
SNAP = 1e-7

# Per-road-class BPR defaults (alpha, beta) matched case-insensitively on road `klass`
DEFAULT_BPR_BY_CLASS = {
    "expressway": (0.15, 4.0),
    "arterial": (0.20, 4.0),
    "collector": (0.25, 3.5),
    "local": (0.30, 3.0),
    "connector": (0.0, 1.0),
}

_CLASS_KEYWORDS = (
    ("connector", ("connector", "centroid", "连杆")),
    ("expressway", ("expressway", "freeway", "motorway", "highway", "快速", "高速", "主线")),
    ("arterial", ("arterial", "primary", "trunk", "major", "主干")),
    ("collector", ("collector", "secondary", "subarterial", "次干")),
    ("local", ("local", "branch", "residential", "tertiary", "street", "支路", "街巷")),
)


def haversine_m(a, b):
    lon1, lat1 = math.radians(a[0]), math.radians(a[1])
    lon2, lat2 = math.radians(b[0]), math.radians(b[1])
    dlon, dlat = lon2 - lon1, lat2 - lat1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * EARTH_R * math.asin(math.sqrt(min(1.0, max(0.0, h))))


def _prop(props, *names, default=None):
    lowered = {str(k).lower(): v for k, v in (props or {}).items()}
    for name in names:
        val = lowered.get(name.lower())
        if val not in (None, ""):
            return val
    return default


def _is_zone_node(node):
    return isinstance(node, tuple) and len(node) == 2 and node[0] == "zone"


def _project_point_to_segment(pt, a, b):
    px, py = pt
    ax, ay = a
    bx, by = b
    dx, dy = bx - ax, by - ay
    denom = dx * dx + dy * dy
    if denom <= 1e-24:
        return (ax, ay), 0.0, haversine_m(pt, a)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / denom))
    q = (ax + t * dx, ay + t * dy)
    return q, t, haversine_m(pt, q)


def load_lines(path):
    """Polylines from network JSON, GeoJSON, records JSON, or make_taz <stem>.json."""
    with open(path, "r", encoding="utf-8-sig") as fh:
        data = json.load(fh)
    if isinstance(data, dict) and data.get("type") in ("FeatureCollection", "Feature"):
        features = (data.get("features") or [] if data.get("type") == "FeatureCollection"
                    else [data])
        out, attrs = [], []
        for feature in features:
            geom = feature.get("geometry") or {}
            gtype = geom.get("type")
            coords = geom.get("coordinates") or []
            props = feature.get("properties") or {}
            parts = ([coords] if gtype == "LineString"
                     else coords if gtype == "MultiLineString" else [])
            for part in parts:
                pts = [(float(p[0]), float(p[1])) for p in part if p and len(p) >= 2]
                if len(pts) >= 2:
                    out.append(pts)
                    attrs.append({
                        "id": _prop(props, "id", "ID", "link_id", "RID", default=len(out)),
                        "speed": _prop(props, "speed", "free_speed", "spd"),
                        "capacity": _prop(props, "capacity", "cap"),
                        "one_way": _prop(props, "one_way", "oneway", "dir"),
                        "klass": _prop(props, "klass", "class", "road_class"),
                    })
        return out, attrs
    if isinstance(data, dict) and ("records" in data or "roads_data" in data):
        items = data.get("records") if "records" in data else data.get("roads_data")
        out, attrs = [], []
        for idx, rec in enumerate(items or []):
            raw_pts = rec.get("points") or rec.get("pts") or []
            pts = [(float(p[0]), float(p[1])) for p in raw_pts if p and len(p) >= 2]
            if len(pts) >= 2:
                out.append(pts)
                attrs.append({
                    "id": _prop(rec, "id", "ID", "link_id", "RID", default=idx + 1),
                    "speed": _prop(rec, "speed", "SPEED", "free_speed"),
                    "capacity": _prop(rec, "capacity", "cap", "CAP"),
                    "one_way": _prop(rec, "one_way", "oneway", "dir"),
                    "klass": _prop(rec, "klass", "class", "CLASS", "road_class"),
                })
        return out, attrs
    if "polylines" in data:
        lines = [[(float(x), float(y)) for x, y in line] for line in data["polylines"]]
        return lines, [{"id": i + 1} for i in range(len(lines))]
    nodes = data.get("nodes", {})
    out, attrs = [], []
    for link in data.get("links", []):
        pts = []
        if link.get("from") in nodes:
            pts.append(tuple(nodes[link["from"]]))
        elif str(link.get("from")) in nodes:
            pts.append(tuple(nodes[str(link["from"])]))
        pts.extend(tuple(p) for p in link.get("via", []))
        if link.get("to") in nodes:
            pts.append(tuple(nodes[link["to"]]))
        elif str(link.get("to")) in nodes:
            pts.append(tuple(nodes[str(link["to"])]))
        if len(pts) >= 2:
            out.append(pts)
            attrs.append({
                "id": link.get("id", len(out)),
                "speed": link.get("speed"),
                "capacity": link.get("capacity") or link.get("cap"),
                "one_way": link.get("one_way"),
                "klass": link.get("klass") or link.get("class"),
            })
    return out, attrs


def key(pt):
    return (round(pt[0] / SNAP) * SNAP, round(pt[1] / SNAP) * SNAP)


def snap_endpoints(lines, tol_m):
    """Fuse polyline ends that meet within tol_m so the traced segments form one graph."""
    if not lines:
        return [], 0
    ends = [(i, 0) for i in range(len(lines))] + [(i, len(lines[i]) - 1) for i in range(len(lines))]
    parent = list(range(len(ends)))

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    pts = []
    for li, vi in ends:
        pt = lines[li][vi]
        for j, other in enumerate(pts):
            if haversine_m(pt, other) <= tol_m:
                union(len(pts), j)
        pts.append(pt)

    merged = {}
    for idx, (li, vi) in enumerate(ends):
        root = find(idx)
        merged.setdefault(root, []).append(pts[idx])
    centres = {root: (sum(p[0] for p in group) / len(group), sum(p[1] for p in group) / len(group))
               for root, group in merged.items()}

    out = [list(lines[i]) for i in range(len(lines))]
    for idx, (li, vi) in enumerate(ends):
        target = out[li]
        centre = centres[find(idx)]
        if vi == 0:
            target[0] = centre
        else:
            target[-1] = centre
    fused = sum(1 for root, group in merged.items() if len(group) > 1)
    return out, fused


def split_t_junctions(lines, tol_m):
    """Insert vertices where one road's endpoint touches the interior of another road within tol_m."""
    if len(lines) < 2 or tol_m <= 0:
        return lines, 0
    endpoints = []
    for li, pts in enumerate(lines):
        if len(pts) >= 2:
            endpoints.append((li, 0, pts[0]))
            endpoints.append((li, len(pts) - 1, pts[-1]))

    inserts = {}  # (li, seg_idx) -> [(t, q_pt), ...]
    replaces = {}  # (li, end_vi) -> q_pt
    for src_li, src_vi, pt in endpoints:
        best = None
        for tgt_li, pts in enumerate(lines):
            if tgt_li == src_li:
                continue
            for si in range(len(pts) - 1):
                q, t, d_m = _project_point_to_segment(pt, pts[si], pts[si + 1])
                if d_m <= tol_m and 1e-4 < t < 1.0 - 1e-4:
                    if best is None or d_m < best[0]:
                        best = (d_m, tgt_li, si, t, q)
        if best is not None:
            _d, tgt_li, si, t, q = best
            inserts.setdefault((tgt_li, si), []).append((t, q))
            replaces[(src_li, src_vi)] = q

    if not inserts:
        return lines, 0

    out = []
    for li, pts in enumerate(lines):
        cur = list(pts)
        if (li, 0) in replaces:
            cur[0] = replaces[(li, 0)]
        if (li, len(cur) - 1) in replaces:
            cur[-1] = replaces[(li, len(cur) - 1)]
        rebuilt = [cur[0]]
        for si in range(len(cur) - 1):
            extra = inserts.get((li, si))
            if extra:
                for _t, q in sorted(extra, key=lambda item: item[0]):
                    if key(q) != key(rebuilt[-1]):
                        rebuilt.append(q)
            if key(cur[si + 1]) != key(rebuilt[-1]):
                rebuilt.append(cur[si + 1])
        out.append(rebuilt if len(rebuilt) >= 2 else cur)
    return out, len(replaces)


def insert_connector_attachments(lines, attrs, connectors):
    """Project each TAZ connector's attachment point onto its target road and split the road polyline there.

    Returns (updated_lines, attachment_points) where attachment_points[ci] is the exact snapped
    road coordinate (lon, lat) guaranteed to appear as a vertex in updated_lines.
    """
    if not lines or not connectors:
        return lines, []

    id_to_li = {}
    for li, meta in enumerate(attrs):
        lid = meta.get("id")
        if lid is not None:
            id_to_li[str(lid)] = li

    inserts = {}  # (li, seg_idx) -> [(t, q), ...]
    attachments = []
    for c in connectors:
        target = (float(c["to"][0]), float(c["to"][1]))
        cand_indices = []
        lid = c.get("link_id")
        if lid is not None and str(lid) in id_to_li:
            cand_indices = [id_to_li[str(lid)]]
        else:
            cand_indices = list(range(len(lines)))

        best = None
        for li in cand_indices:
            pts = lines[li]
            for si in range(len(pts) - 1):
                q, t, d_m = _project_point_to_segment(target, pts[si], pts[si + 1])
                if best is None or d_m < best[0]:
                    best = (d_m, li, si, t, q)
        # If matched link_id is far (> 500m), fall back to global nearest road
        if best is not None and best[0] > 500.0 and len(cand_indices) == 1 and len(lines) > 1:
            for li in range(len(lines)):
                pts = lines[li]
                for si in range(len(pts) - 1):
                    q, t, d_m = _project_point_to_segment(target, pts[si], pts[si + 1])
                    if d_m < best[0]:
                        best = (d_m, li, si, t, q)

        if best is None:
            attachments.append(None)
            continue
        _d, li, si, t, q = best
        if 1e-5 < t < 1.0 - 1e-5:
            inserts.setdefault((li, si), []).append((t, q))
            attachments.append((li, q))
        elif t <= 1e-5:
            attachments.append((li, lines[li][si]))
        else:
            attachments.append((li, lines[li][si + 1]))

    if not inserts:
        return lines, attachments

    out = []
    for li, pts in enumerate(lines):
        rebuilt = [pts[0]]
        for si in range(len(pts) - 1):
            extra = inserts.get((li, si))
            if extra:
                for _t, q in sorted(extra, key=lambda item: item[0]):
                    if key(q) != key(rebuilt[-1]):
                        rebuilt.append(q)
            if key(pts[si + 1]) != key(rebuilt[-1]):
                rebuilt.append(pts[si + 1])
        out.append(rebuilt if len(rebuilt) >= 2 else list(pts))
    return out, attachments


def build_graph(lines, speed_kmh, one_way=False, attrs=None):
    """Vertex-keyed graph. Each polyline contributes edges along its vertices."""
    nodes = {}
    edges = []          # (u, v, metres, speed, link_index, is_one_way)
    attrs = attrs or [{} for _ in lines]
    for idx, pts in enumerate(lines):
        meta = attrs[idx] if idx < len(attrs) else {}
        try:
            sp = float(meta.get("speed")) if meta.get("speed") not in (None, "", 0, "0") else float(speed_kmh)
        except (TypeError, ValueError):
            sp = float(speed_kmh)
        if sp <= 0:
            sp = float(speed_kmh)
        ow_raw = meta.get("one_way")
        is_ow = bool(one_way) if ow_raw is None else (str(ow_raw).strip().lower() in ("1", "true", "yes", "ft"))
        for i in range(1, len(pts)):
            a, b = key(pts[i - 1]), key(pts[i])
            if a == b:
                continue
            nodes.setdefault(a, len(nodes))
            nodes.setdefault(b, len(nodes))
            edges.append((a, b, haversine_m(pts[i - 1], pts[i]), sp, idx, is_ow))
    adj = {}
    for u, v, d, sp, li, is_ow in edges:
        t0 = d / (sp * 1000 / 3600.0)
        adj.setdefault(u, []).append((v, t0, li))
        if not is_ow:
            adj.setdefault(v, []).append((u, t0, li))
    return nodes, edges, adj


def dijkstra(adj, source):
    """Shortest path tree from source, forbidding pass-through via intermediate TAZ zone nodes."""
    dist = {source: 0.0}
    prev = {}
    seq = itertools.count()
    pq = [(0.0, next(seq), source)]
    while pq:
        d, _ord, u = heapq.heappop(pq)
        if d > dist.get(u, float("inf")):
            continue
        # Traffic engineering invariant: never route through-traffic across another zone's centroid
        if u != source and _is_zone_node(u):
            continue
        for v, w, li in adj.get(u, ()):
            nd = d + w
            if nd < dist.get(v, float("inf")):
                dist[v] = nd
                prev[v] = (u, li)
                heapq.heappush(pq, (nd, next(seq), v))
    return dist, prev


def path_links(prev, source, target, link_dir=None):
    """[(link_index, forward)] along the path; forward is True when it runs a->b."""
    out = []
    node = target
    while node != source and node in prev:
        u, li = prev[node]
        forward = None
        if link_dir and li in link_dir:
            a, b = link_dir[li]
            forward = (u == a and node == b)
        out.append((li, forward))
        node = u
    out.reverse()
    return out if node == source else []


def nearest_node(nodes, pt):
    best, bestd = None, float("inf")
    for k in nodes:
        if _is_zone_node(k):
            continue
        d = haversine_m(k, pt)
        if d < bestd:
            best, bestd = k, d
    return best, bestd


# --------------------------------------------------------------------------- BPR class table


def parse_bpr_table(bpr_params_arg, default_alpha=0.15, default_beta=4.0):
    """Load per-road-class BPR (alpha, beta) table from defaults + optional JSON path/string."""
    table = dict(DEFAULT_BPR_BY_CLASS)
    if bpr_params_arg:
        raw = str(bpr_params_arg).strip()
        if os.path.isfile(raw):
            with open(raw, "r", encoding="utf-8-sig") as fh:
                user_cfg = json.load(fh)
        else:
            user_cfg = json.loads(raw)
        if isinstance(user_cfg, dict):
            for k, v in user_cfg.items():
                ck = str(k).strip().lower()
                if isinstance(v, (list, tuple)) and len(v) >= 2:
                    table[ck] = (float(v[0]), float(v[1]))
                elif isinstance(v, dict):
                    a = float(v.get("alpha", default_alpha))
                    b = float(v.get("beta", default_beta))
                    table[ck] = (a, b)
    return table


def resolve_bpr_for_class(klass, bpr_table, default_alpha=0.15, default_beta=4.0):
    """Match a link's `klass` to a canonical road class and return (class_key, alpha, beta)."""
    raw = str(klass or "").strip().lower()
    if raw:
        if raw in bpr_table:
            a, b = bpr_table[raw]
            return raw, a, b
        for canonical, keywords in _CLASS_KEYWORDS:
            if any(kw in raw for kw in keywords):
                if canonical in bpr_table:
                    a, b = bpr_table[canonical]
                    return canonical, a, b
    return "default", float(default_alpha), float(default_beta)


# --------------------------------------------------------------------------- OD loader & Fratar


def _parse_zone_id(raw):
    s = str(raw).strip()
    try:
        f = float(s)
        if f.is_integer():
            return int(f)
    except ValueError:
        pass
    return s


def load_od_file(path):
    """Load OD demand from JSON (coord pairs / zone_id pairs / matrix) or CSV (square matrix / long table).

    Returns dict:
      mode: "coords" | "zones"
      pairs: list of {"from": ..., "to": ..., "trips": float} (coord mode)
             or {"from_zone": id, "to_zone": id, "trips": float} (zone mode)
      zones: ordered list of zone IDs (zone mode only)
    """
    ext = os.path.splitext(path)[1].lower()
    if ext == ".csv":
        with open(path, "r", encoding="utf-8-sig", newline="") as fh:
            rows = [r for r in csv.reader(fh) if any(cell.strip() for cell in r)]
        if not rows:
            return {"mode": "zones", "pairs": [], "zones": []}
        header = [c.strip() for c in rows[0]]
        lower_h = [c.lower() for c in header]

        # Detect long-table CSV (from_zone, to_zone, trips)
        orig_cols = ("from_zone", "origin", "orig", "from", "o", "o_zone", "i")
        dest_cols = ("to_zone", "destination", "dest", "to", "d", "d_zone", "j")
        trip_cols = ("trips", "flow", "volume", "demand", "vol", "value", "od")
        oi = next((i for i, h in enumerate(lower_h) if h in orig_cols), None)
        di = next((i for i, h in enumerate(lower_h) if h in dest_cols), None)
        ti = next((i for i, h in enumerate(lower_h) if h in trip_cols), None)
        if oi is not None and di is not None and ti is not None:
            pairs = []
            zset = []
            seen = set()
            for r in rows[1:]:
                if max(oi, di, ti) >= len(r):
                    continue
                oz = _parse_zone_id(r[oi])
                dz = _parse_zone_id(r[di])
                tr = float(r[ti] or 0.0)
                for z in (oz, dz):
                    if z not in seen:
                        seen.add(z)
                        zset.append(z)
                if tr > 0:
                    pairs.append({"from_zone": oz, "to_zone": dz, "trips": tr})
            return {"mode": "zones", "pairs": pairs, "zones": zset}

        # Square matrix CSV (matches tc_export_table(kind="matrix"): row,1,2,3...)
        col_zones = [_parse_zone_id(c) for c in header[1:]]
        zset = list(col_zones)
        seen = set(zset)
        pairs = []
        for r in rows[1:]:
            if not r:
                continue
            oz = _parse_zone_id(r[0])
            if oz not in seen:
                seen.add(oz)
                zset.append(oz)
            for ci, dz in enumerate(col_zones):
                if ci + 1 >= len(r):
                    continue
                cell = r[ci + 1].strip()
                if not cell:
                    continue
                tr = float(cell)
                if tr > 0:
                    pairs.append({"from_zone": oz, "to_zone": dz, "trips": tr})
        return {"mode": "zones", "pairs": pairs, "zones": zset}

    # JSON formats
    with open(path, "r", encoding="utf-8-sig") as fh:
        data = json.load(fh)

    if isinstance(data, dict) and ("matrix" in data or "od_matrix" in data):
        mat = data.get("matrix") if "matrix" in data else data.get("od_matrix")
        zones = [_parse_zone_id(z) for z in (data.get("zones") or list(range(1, len(mat) + 1)))]
        pairs = []
        for i, row in enumerate(mat):
            if i >= len(zones):
                break
            for j, val in enumerate(row):
                if j >= len(zones):
                    break
                tr = float(val or 0.0)
                if tr > 0:
                    pairs.append({"from_zone": zones[i], "to_zone": zones[j], "trips": tr})
        return {"mode": "zones", "pairs": pairs, "zones": zones}

    if isinstance(data, dict) and "pairs" in data:
        items = data["pairs"]
    elif isinstance(data, list):
        items = data
    else:
        items = []

    if not items:
        return {"mode": "coords", "pairs": [], "zones": []}

    sample = items[0]
    is_zone_list = (
        "from_zone" in sample or "to_zone" in sample
        or "origin" in sample or "destination" in sample
        or ("from" in sample and not isinstance(sample["from"], (list, tuple)))
    )
    if is_zone_list:
        pairs = []
        zset = []
        seen = set()
        for item in items:
            oz = _parse_zone_id(
                item.get("from_zone") if "from_zone" in item
                else item.get("origin") if "origin" in item
                else item.get("from")
            )
            dz = _parse_zone_id(
                item.get("to_zone") if "to_zone" in item
                else item.get("destination") if "destination" in item
                else item.get("to")
            )
            tr = float(item.get("trips", item.get("flow", item.get("volume", 1.0))) or 0.0)
            for z in (oz, dz):
                if z not in seen:
                    seen.add(z)
                    zset.append(z)
            if tr > 0:
                pairs.append({"from_zone": oz, "to_zone": dz, "trips": tr})
        return {"mode": "zones", "pairs": pairs, "zones": zset}

    return {"mode": "coords", "pairs": items, "zones": []}


def balance_od_fratar(base_od, target_p, target_a, epsilon=1e-6, max_iter=1000, tol=1e-6):
    """Doubly-constrained Fratar OD balancing with explicit epsilon & empty-row/col seed audit."""
    mat = np.array(base_od, dtype=np.float64, copy=True)
    p = np.array(target_p, dtype=np.float64, copy=True)
    a = np.array(target_a, dtype=np.float64, copy=True)
    if abs(float(p.sum()) - float(a.sum())) > 1e-3 and float(a.sum()) > 0:
        a = a * (float(p.sum()) / float(a.sum()))
    zero_cells = int(np.sum(mat <= 0.0))
    # Seed structurally empty rows/cols (e.g. newly split zones) proportionally so IPF converges cleanly
    empty_rows = [i for i in range(mat.shape[0]) if p[i] > 0.0 and float(mat[i, :].sum()) <= 0.0]
    empty_cols = [j for j in range(mat.shape[1]) if a[j] > 0.0 and float(mat[:, j].sum()) <= 0.0]
    pos_vals = mat[mat > 0.0]
    seed_scale = float(np.median(pos_vals)) * 0.05 if pos_vals.size > 0 else 1.0
    a_norm = a / max(float(a.sum()), 1e-12)
    p_norm = p / max(float(p.sum()), 1e-12)
    for i in empty_rows:
        mat[i, :] = np.maximum(a_norm * seed_scale, epsilon)
    for j in empty_cols:
        mat[:, j] = np.maximum(mat[:, j], np.maximum(p_norm * seed_scale, epsilon))
    empty_rows_seeded = len(empty_rows)
    empty_cols_seeded = len(empty_cols)
    if epsilon > 0.0:
        mat = mat + epsilon
    max_err = 1.0
    iters = 0
    for it in range(1, max_iter + 1):
        iters = it
        row_sums = np.maximum(mat.sum(axis=1), 1e-12)
        mat *= (p / row_sums)[:, None]
        col_sums = np.maximum(mat.sum(axis=0), 1e-12)
        mat *= (a / col_sums)[None, :]
        max_err = max(float(np.max(np.abs(mat.sum(axis=1) - p))),
                      float(np.max(np.abs(mat.sum(axis=0) - a))))
        if max_err <= tol:
            break
    return {
        "ok": max_err <= 1e-3 and bool(np.all(mat >= 0.0)),
        "od_matrix": mat.tolist(),
        "iterations": iters,
        "max_residual": round(max_err, 8),
        "total_trips": round(float(mat.sum()), 4),
        "epsilon_applied": epsilon,
        "zero_cells_perturbed": zero_cells,
        "empty_rows_seeded": empty_rows_seeded,
        "empty_cols_seeded": empty_cols_seeded,
    }


def _load_fratar_config(arg_val):
    raw = str(arg_val).strip()
    if os.path.isfile(raw):
        with open(raw, "r", encoding="utf-8-sig") as fh:
            return json.load(fh)
    return json.loads(raw)


def _apply_fratar_prestep(od_info, fratar_cfg, taz_zones=None):
    """Build zone matrix from od_info + fratar_cfg, run balance_od_fratar, return (new_pairs, zones, fratar_report)."""
    cfg_zones = fratar_cfg.get("zones")
    prod_raw = fratar_cfg.get("productions")
    attr_raw = fratar_cfg.get("attractions")
    if prod_raw is None or attr_raw is None:
        raise SystemExit("fratar_targets must contain 'productions' and 'attractions'")

    if cfg_zones:
        zones = [_parse_zone_id(z) for z in cfg_zones]
    elif isinstance(prod_raw, dict):
        zones = [_parse_zone_id(z) for z in prod_raw.keys()]
    elif od_info["zones"]:
        zones = list(od_info["zones"])
    elif taz_zones:
        zones = [_parse_zone_id(z["id"]) for z in taz_zones]
    else:
        zones = list(range(1, len(prod_raw) + 1))

    z_index = {z: i for i, z in enumerate(zones)}
    n = len(zones)
    if isinstance(prod_raw, dict):
        target_p = [float(prod_raw.get(str(z), prod_raw.get(z, 0.0))) for z in zones]
    else:
        target_p = [float(v) for v in prod_raw]
    if isinstance(attr_raw, dict):
        target_a = [float(attr_raw.get(str(z), attr_raw.get(z, 0.0))) for z in zones]
    else:
        target_a = [float(v) for v in attr_raw]
    if len(target_p) != n or len(target_a) != n:
        raise SystemExit(f"Fratar target length mismatch: zones={n}, P={len(target_p)}, A={len(target_a)}")

    base = np.zeros((n, n), dtype=np.float64)
    if "base_matrix" in fratar_cfg:
        base = np.array(fratar_cfg["base_matrix"], dtype=np.float64)
    elif od_info["mode"] == "zones" and od_info["pairs"]:
        for p in od_info["pairs"]:
            i = z_index.get(p["from_zone"])
            j = z_index.get(p["to_zone"])
            if i is not None and j is not None:
                base[i, j] += float(p["trips"])
    else:
        # Uniform off-diagonal seed when no base OD provided
        base = np.ones((n, n), dtype=np.float64) - np.eye(n, dtype=np.float64)

    res = balance_od_fratar(
        base,
        target_p,
        target_a,
        epsilon=float(fratar_cfg.get("epsilon", 1e-6)),
        max_iter=int(fratar_cfg.get("max_iter", 1000)),
        tol=float(fratar_cfg.get("tol", 1e-6)),
    )
    res["zones"] = zones
    new_pairs = []
    mat = res["od_matrix"]
    for i, oz in enumerate(zones):
        for j, dz in enumerate(zones):
            val = float(mat[i][j])
            if val > 1e-6:
                new_pairs.append({"from_zone": oz, "to_zone": dz, "trips": round(val, 4)})
    return new_pairs, zones, res


def _write_od_matrix_csv(csv_path, zones, mat):
    os.makedirs(os.path.dirname(os.path.abspath(csv_path)) or ".", exist_ok=True)
    with open(csv_path, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["row"] + [str(z) for z in zones])
        for i, oz in enumerate(zones):
            w.writerow([str(oz)] + [round(float(v), 4) for v in mat[i]])
    return os.path.abspath(csv_path)


# --------------------------------------------------------------------------- Frank-Wolfe UE


def solve_frank_wolfe_ue(
    edges,
    link_caps,
    od_resolved,
    alpha=0.15,
    beta=4.0,
    max_iter=60,
    rel_gap_tol=1e-3,
    link_alphas=None,
    link_betas=None,
    edge_penalties=None,
):
    """Frank-Wolfe User Equilibrium assignment with per-link BPR impedance and golden-section line search."""
    # Expand each segment edge into directed arcs: (u, v, t0_sec, cap_arc, link_idx, is_fwd)
    arcs = []
    for eidx, edge in enumerate(edges):
        u, v, d, sp, li, is_ow = edge[:6]
        pen = float(edge_penalties[eidx]) if edge_penalties is not None else 0.0
        t0 = d / (sp * 1000.0 / 3600.0) + pen
        cap_dir = max(float(link_caps[li]) / (1.0 if is_ow else 2.0), 1.0)
        arcs.append((u, v, t0, cap_dir, li, True))
        if not is_ow:
            arcs.append((v, u, t0, cap_dir, li, False))
    m = len(arcs)
    if m == 0:
        return np.zeros(0), arcs, {
            "iterations": 0, "relative_gap": 0.0, "converged": True,
            "assigned_links": 0, "disconnected_indices": [],
        }
    t0_vec = np.array([a[2] for a in arcs], dtype=np.float64)
    cap_vec = np.array([a[3] for a in arcs], dtype=np.float64)
    if link_alphas is not None and link_betas is not None:
        alpha_vec = np.array([float(link_alphas[a[4]]) for a in arcs], dtype=np.float64)
        beta_vec = np.array([float(link_betas[a[4]]) for a in arcs], dtype=np.float64)
    else:
        alpha_vec = np.full(m, float(alpha), dtype=np.float64)
        beta_vec = np.full(m, float(beta), dtype=np.float64)

    def bpr(x_vec):
        return t0_vec * (1.0 + alpha_vec * np.power(np.maximum(x_vec, 0.0) / cap_vec, beta_vec))

    def beckmann(x_vec):
        r = np.maximum(x_vec, 0.0) / cap_vec
        return float(np.sum(
            t0_vec * x_vec
            + t0_vec * alpha_vec * cap_vec / (beta_vec + 1.0) * np.power(r, beta_vec + 1.0)
        ))

    def aon(costs):
        adj_c = {}
        for idx, (u, v, _t0, _c, _li, _f) in enumerate(arcs):
            adj_c.setdefault(u, []).append((v, float(costs[idx]), idx))
        y = np.zeros(m, dtype=np.float64)
        origins = []
        seen_o = set()
        for s, _t, tr in od_resolved:
            if tr > 0 and s not in seen_o:
                seen_o.add(s)
                origins.append(s)
        prev_map = {o: dijkstra(adj_c, o)[1] for o in origins}
        hits = 0
        disconnected_indices = []
        for od_idx, (s, t, trips) in enumerate(od_resolved):
            if trips <= 0 or s == t:
                continue
            prev = prev_map.get(s, {})
            cur = t
            chain = []
            while cur != s and cur in prev:
                pu, aidx = prev[cur]
                chain.append(aidx)
                cur = pu
            if cur == s:
                for aidx in chain:
                    y[aidx] += trips
                    hits += 1
            else:
                disconnected_indices.append(od_idx)
        return y, hits, disconnected_indices

    x, hits, disc = aon(t0_vec)
    rg = 1.0
    iters = 0
    gr = (math.sqrt(5.0) - 1.0) / 2.0
    for it in range(1, max_iter + 1):
        iters = it
        c = bpr(x)
        y, hits, disc = aon(c)
        tstt = float(np.dot(c, x))
        sptt = float(np.dot(c, y))
        rg = abs(tstt - sptt) / max(tstt, 1e-9)
        if rg <= rel_gap_tol:
            break
        lo, hi = 0.0, 1.0
        for _ in range(25):
            l1 = hi - gr * (hi - lo)
            l2 = lo + gr * (hi - lo)
            if beckmann(x + l1 * (y - x)) < beckmann(x + l2 * (y - x)):
                hi = l2
            else:
                lo = l1
        lam = 0.5 * (lo + hi)
        x = x + lam * (y - x)
    return x, arcs, {
        "iterations": iters,
        "relative_gap": round(float(rg), 6),
        "converged": bool(rg <= rel_gap_tol),
        "assigned_links": hits,
        "disconnected_indices": disc,
    }


# --------------------------------------------------------------------------- main run


def build_diagnostics(records, connector_records, disconnected_pairs, unassigned_trips, assigned_trips, taz_zones=None):
    """Build structured anomaly diagnostics & actionable tuning suggestions for Agent iteration."""
    vc_hotspots = [
        {
            "ID": r["ID"],
            "klass": r.get("klass", "Road"),
            "FLOW": r["FLOW"],
            "CAP": r["CAP"],
            "VC": r["VC"],
            "LOS": r["LOS"],
        }
        for r in records
        if r["VC"] > 1.5
    ]
    vc_hotspots.sort(key=lambda item: -item["VC"])

    # Connector overload & single-connector dominance checks
    overloaded_connectors = []
    by_zone = {}
    for cr in connector_records:
        by_zone.setdefault(cr["zone_id"], []).append(cr)
    for zid, clist in by_zone.items():
        z_total = sum(c["FLOW"] for c in clist)
        for cr in clist:
            reasons = []
            if cr["VC"] > 1.0:
                reasons.append(f"connector_vc>{1.0} ({cr['VC']})")
            if len(clist) >= 2 and z_total > 10.0 and (cr["FLOW"] / z_total) > 0.85:
                reasons.append(f"flow_share={round(cr['FLOW'] / z_total, 2)}>0.85")
            if reasons:
                overloaded_connectors.append({
                    "zone_id": zid,
                    "link_id": cr.get("link_id"),
                    "link_klass": cr.get("link_klass", "Road"),
                    "FLOW": cr["FLOW"],
                    "CAP": cr["CAP"],
                    "VC": cr["VC"],
                    "reasons": reasons,
                })
    overloaded_connectors.sort(key=lambda item: -item["VC"])

    zero_flow_zone_ids = []
    if taz_zones and connector_records:
        for z in taz_zones:
            zid = _parse_zone_id(z["id"])
            clist = by_zone.get(zid, [])
            if sum(c["FLOW"] for c in clist) <= 1e-6:
                zero_flow_zone_ids.append(zid)

    actions = []
    if disconnected_pairs:
        bad_zones = sorted({
            str(p.get("from_zone", p.get("from")))
            for p in disconnected_pairs
        } | {
            str(p.get("to_zone", p.get("to")))
            for p in disconnected_pairs
        })
        actions.append({
            "issue": "disconnected_od_pairs",
            "severity": "high",
            "summary": f"{len(disconnected_pairs)} OD pairs ({round(unassigned_trips, 1)} trips) have no path",
            "suggestion": "Run tc_make_taz(edit='rewire_connector', zone_id=...) on disconnected zones or increase snap_m",
            "zones": bad_zones[:20],
        })
    if overloaded_connectors:
        top_z = sorted({c["zone_id"] for c in overloaded_connectors})
        actions.append({
            "issue": "overloaded_connectors",
            "severity": "high" if any(c["VC"] > 1.5 for c in overloaded_connectors) else "medium",
            "summary": f"{len(overloaded_connectors)} connectors overloaded or unbalanced across zones {top_z[:10]}",
            "suggestion": "Run tc_make_taz(edit='rewire_connector', zone_id=..., connectors_k=3) or tc_make_taz(edit='split', zone_id=...) to distribute zone loading",
            "zones": top_z[:20],
        })
    if vc_hotspots:
        top_links = [h["ID"] for h in vc_hotspots[:10]]
        actions.append({
            "issue": "vc_hotspots_gt_1_5",
            "severity": "high",
            "summary": f"{len(vc_hotspots)} road links exceed V/C > 1.5 (max V/C={vc_hotspots[0]['VC']})",
            "suggestion": "Inspect hotspot links, verify road capacity/class, or split/rewire adjacent high-demand TAZs",
            "link_ids": top_links,
        })
    if not actions:
        actions.append({
            "issue": "none",
            "severity": "info",
            "summary": "No V/C > 1.5 hotspots, overloaded connectors, or disconnected OD pairs detected",
            "suggestion": "network_healthy",
        })

    return {
        "vc_hotspot_count": len(vc_hotspots),
        "vc_hotspots": vc_hotspots[:30],
        "overloaded_connector_count": len(overloaded_connectors),
        "overloaded_connectors": overloaded_connectors[:30],
        "disconnected_od_count": len(disconnected_pairs),
        "disconnected_od_pairs": disconnected_pairs[:50],
        "assigned_trips": round(float(assigned_trips), 2),
        "unassigned_trips": round(float(unassigned_trips), 2),
        "zero_flow_zone_ids": zero_flow_zone_ids[:40],
        "recommended_actions": actions,
    }


def run(args):
    taz_data = None
    taz_zones = []
    taz_connectors = []
    if getattr(args, "taz", None):
        with open(args.taz, "r", encoding="utf-8-sig") as fh:
            taz_data = json.load(fh)
        taz_zones = taz_data.get("zones_data") or []
        taz_connectors = taz_data.get("connectors_data") or []

    # Load OD demand
    od_info = {"mode": "coords", "pairs": [], "zones": []}
    if getattr(args, "od", None):
        od_info = load_od_file(args.od)

    # Optional Fratar pre-step (also supports --only-balance standalone)
    fratar_report = None
    balanced_csv_path = None
    if getattr(args, "fratar_targets", None):
        fratar_cfg = _load_fratar_config(args.fratar_targets)
        balanced_pairs, balanced_zones, fratar_report = _apply_fratar_prestep(
            od_info, fratar_cfg, taz_zones=taz_zones
        )
        od_info = {"mode": "zones", "pairs": balanced_pairs, "zones": balanced_zones}
        if getattr(args, "only_balance", False):
            stem = os.path.splitext(args.out)[0]
            balanced_csv_path = _write_od_matrix_csv(stem + "_balanced_od.csv", balanced_zones, fratar_report["od_matrix"])
            payload = {
                "ok": bool(fratar_report["ok"]),
                "mode": "fratar_only",
                "od_input": os.path.abspath(args.od) if getattr(args, "od", None) else None,
                "balanced_od_csv": balanced_csv_path,
                "zones": balanced_zones,
                "od_pairs": len(balanced_pairs),
                "fratar": fratar_report,
            }
            os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".", exist_ok=True)
            with open(args.out, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2, allow_nan=False)
            return payload

    # Load road network (allow fallback to --taz's embedded roads_data)
    network_path = getattr(args, "network", None) or getattr(args, "taz", None)
    if not network_path:
        raise SystemExit("--network is required unless --taz (with roads_data) or --only-balance is given")
    raw, attrs = load_lines(network_path)
    lines, fused = snap_endpoints(raw, args.snap_m)
    lines, t_splits = split_t_junctions(lines, args.snap_m)

    # Insert TAZ connector mid-link attachment vertices BEFORE building road graph
    connector_attachments = []
    if taz_connectors:
        lines, connector_attachments = insert_connector_attachments(lines, attrs, taz_connectors)

    nodes, edges, adj = build_graph(lines, args.speed, one_way=getattr(args, "one_way", False), attrs=attrs)
    n_roads = len(lines)
    edge_penalties = [0.0] * len(edges)

    # Per-road-class BPR table
    default_alpha = float(getattr(args, "bpr_alpha", 0.15))
    default_beta = float(getattr(args, "bpr_beta", 4.0))
    bpr_table = parse_bpr_table(getattr(args, "bpr_params", None), default_alpha, default_beta)

    default_cap = float(args.capacity)
    link_caps = []
    link_speeds = []
    link_alphas = []
    link_betas = []
    link_bpr_classes = []
    for idx in range(n_roads):
        meta = attrs[idx] if idx < len(attrs) else {}
        try:
            cap = float(meta.get("capacity")) if meta.get("capacity") not in (None, "", 0, "0") else default_cap
        except (TypeError, ValueError):
            cap = default_cap
        link_caps.append(cap if cap > 0 else default_cap)
        try:
            sp = float(meta.get("speed")) if meta.get("speed") not in (None, "", 0, "0") else float(args.speed)
        except (TypeError, ValueError):
            sp = float(args.speed)
        link_speeds.append(sp if sp > 0 else float(args.speed))
        cls_key, a_val, b_val = resolve_bpr_for_class(meta.get("klass"), bpr_table, default_alpha, default_beta)
        link_bpr_classes.append(cls_key)
        link_alphas.append(a_val)
        link_betas.append(b_val)

    # Integrate TAZ zone virtual nodes and directed centroid connectors into graph
    conn_speed = float(getattr(args, "connector_speed", 15.0) or 15.0)
    conn_penalty_sec = max(0.0, float(getattr(args, "connector_penalty_min", 0.5) or 0.0)) * 60.0
    conn_cap = float(getattr(args, "connector_capacity", 1500.0) or 1500.0)
    _, conn_alpha, conn_beta = resolve_bpr_for_class("connector", bpr_table, 0.0, 1.0)

    zone_nodes = {}  # zone_id -> ("zone", zone_id)
    zone_coords = {}
    for z in taz_zones:
        zid = _parse_zone_id(z["id"])
        zn = ("zone", zid)
        zone_nodes[zid] = zn
        zone_coords[zid] = (float(z["cx"]), float(z["cy"]))
        nodes.setdefault(zn, len(nodes))

    active_connectors = []
    for ci, c in enumerate(taz_connectors):
        att = connector_attachments[ci] if ci < len(connector_attachments) else None
        if att is None:
            continue
        _road_li, snapped_pt = att
        zid = _parse_zone_id(c["zone_id"])
        zn = ("zone", zid)
        zone_nodes.setdefault(zid, zn)
        nodes.setdefault(zn, len(nodes))
        rn = key(snapped_pt)
        nodes.setdefault(rn, len(nodes))

        li = n_roads + len(active_connectors)
        dist_m = max(haversine_m(c["from"], snapped_pt), 1.0)
        t0_sec = dist_m / (conn_speed * 1000.0 / 3600.0) + conn_penalty_sec
        edges.append((zn, rn, dist_m, conn_speed, li, False))
        edge_penalties.append(conn_penalty_sec)
        adj.setdefault(zn, []).append((rn, t0_sec, li))
        adj.setdefault(rn, []).append((zn, t0_sec, li))

        link_caps.append(conn_cap)
        link_speeds.append(conn_speed)
        link_alphas.append(conn_alpha)
        link_betas.append(conn_beta)
        link_bpr_classes.append("connector")
        active_connectors.append({
            "li": li,
            "zone_id": zid,
            "link_id": c.get("link_id"),
            "link_klass": c.get("link_klass", "Road"),
            "from": c["from"],
            "to": [round(snapped_pt[0], 7), round(snapped_pt[1], 7)],
            "dist_m": dist_m,
            "is_external": bool(c.get("is_external")),
        })

    n_total = n_roads + len(active_connectors)
    link_dir = {}
    for a, b, _d, _sp, li, _ow in edges:
        link_dir.setdefault(li, (a, b))
    lengths = {li: sum(haversine_m(l[i - 1], l[i]) for i in range(1, len(l))) for li, l in enumerate(lines)}

    # Auto-OD fallback if no --od given
    if not od_info["pairs"] and args.auto_od:
        if zone_nodes:
            zids = list(zone_nodes.keys())[: max(2, args.auto_od)]
            od_info = {
                "mode": "zones",
                "zones": zids,
                "pairs": [
                    {"from_zone": a, "to_zone": b, "trips": args.trips}
                    for i, a in enumerate(zids) for b in zids[i + 1:]
                ],
            }
        else:
            ks = [k for k in nodes if not _is_zone_node(k)]
            step = max(1, len(ks) // max(1, args.auto_od))
            seeds = ks[::step][: args.auto_od]
            od_info = {
                "mode": "coords",
                "zones": [],
                "pairs": [
                    {"from": list(a), "to": list(b), "trips": args.trips}
                    for i, a in enumerate(seeds) for b in seeds[i + 1:]
                ],
            }

    # Resolve OD pairs to graph nodes
    od_resolved = []
    od_meta = []
    disconnected_pairs = []
    unassigned_trips = 0.0
    assigned_trips = 0.0

    for item in od_info["pairs"]:
        trips = float(item.get("trips", 1.0) or 0.0)
        if trips <= 0:
            continue
        if od_info["mode"] == "zones":
            oz, dz = item["from_zone"], item["to_zone"]
            if oz == dz:
                continue
            s = zone_nodes.get(oz)
            t = zone_nodes.get(dz)
            if s is None or t is None:
                disconnected_pairs.append({"from_zone": oz, "to_zone": dz, "trips": trips, "reason": "zone_not_in_taz"})
                unassigned_trips += trips
                continue
            od_resolved.append((s, t, trips))
            od_meta.append({"from_zone": oz, "to_zone": dz, "trips": trips})
        else:
            s, _ = nearest_node(nodes, item["from"])
            t, _ = nearest_node(nodes, item["to"])
            if s is None or t is None or s == t:
                continue
            od_resolved.append((s, t, trips))
            od_meta.append({"from": item["from"], "to": item["to"], "trips": trips})

    flow = [0.0] * n_total
    flow_fwd = [0.0] * n_total
    flow_bwd = [0.0] * n_total
    used_dir = [set() for _ in range(n_total)]

    method = str(getattr(args, "method", "aon") or "aon").strip().lower()
    ue_meta = None
    assigned = 0
    if method == "ue":
        x_arc, arcs, ue_meta = solve_frank_wolfe_ue(
            edges, link_caps, od_resolved,
            alpha=default_alpha,
            beta=default_beta,
            max_iter=int(getattr(args, "max_iter", 60)),
            rel_gap_tol=float(getattr(args, "rel_gap", 1e-3)),
            link_alphas=link_alphas,
            link_betas=link_betas,
            edge_penalties=edge_penalties,
        )
        assigned = ue_meta["assigned_links"]
        disc_set = set(ue_meta.pop("disconnected_indices", []))
        for idx_od, meta_od in enumerate(od_meta):
            if idx_od in disc_set:
                disconnected_pairs.append({**meta_od, "reason": "no_path"})
                unassigned_trips += meta_od["trips"]
            else:
                assigned_trips += meta_od["trips"]

        seg_fwd = [0.0] * n_total
        seg_bwd = [0.0] * n_total
        for aidx, (_u, _v, _t0, _c, li, is_fwd) in enumerate(arcs):
            val = float(x_arc[aidx])
            if is_fwd:
                if val > seg_fwd[li]:
                    seg_fwd[li] = val
                if val > 1e-6:
                    used_dir[li].add("fwd")
            else:
                if val > seg_bwd[li]:
                    seg_bwd[li] = val
                if val > 1e-6:
                    used_dir[li].add("bwd")
        for li in range(n_total):
            flow_fwd[li] = seg_fwd[li]
            flow_bwd[li] = seg_bwd[li]
            flow[li] = seg_fwd[li] + seg_bwd[li]
    else:
        prev_cache = {}
        for idx_od, (s, t, trips) in enumerate(od_resolved):
            if s not in prev_cache:
                prev_cache[s] = dijkstra(adj, s)[1]
            chain = path_links(prev_cache[s], s, t, link_dir)
            if not chain:
                disconnected_pairs.append({**od_meta[idx_od], "reason": "no_path"})
                unassigned_trips += trips
                continue
            assigned_trips += trips
            # Avoid double-counting multi-segment polylines in AON by taking unique link visits
            seen_li = set()
            for li, forward in chain:
                if (li, forward) in seen_li:
                    continue
                seen_li.add((li, forward))
                flow[li] += trips
                if forward:
                    flow_fwd[li] += trips
                    used_dir[li].add("fwd")
                elif forward is False:
                    flow_bwd[li] += trips
                    used_dir[li].add("bwd")
                assigned += 1

    # Road link records (kept road-only for full tc_style_overlay compatibility)
    records = []
    for idx, line in enumerate(lines):
        meta = attrs[idx] if idx < len(attrs) else {}
        cap = link_caps[idx]
        sp = link_speeds[idx]
        a_val = link_alphas[idx]
        b_val = link_betas[idx]
        km = max(lengths[idx], 1e-6) / 1000.0
        v = flow[idx]
        vc = v / cap
        minutes = (km * 1000) / (sp * 1000 / 3600.0) * (1.0 + a_val * (vc ** b_val)) / 60.0
        rec = {
            "ID": meta.get("id", idx + 1),
            "LEN_KM": round(km, 4),
            "FLOW": round(v, 1),
            "FWD": round(flow_fwd[idx], 1),
            "BWD": round(flow_bwd[idx], 1),
            "DIRS": len(used_dir[idx]),
            "SPEED": round(sp, 1),
            "CAP": round(cap, 1),
            "VC": round(vc, 3),
            "MIN": round(minutes, 3),
            "BPR_ALPHA": round(a_val, 3),
            "BPR_BETA": round(b_val, 2),
            "BPR_CLASS": link_bpr_classes[idx],
            "LOS": "A" if vc < 0.35 else "B" if vc < 0.55 else "C" if vc < 0.75
            else "D" if vc < 0.9 else "E" if vc < 1.0 else "F",
            "points": [[round(p[0], 7), round(p[1], 7)] for p in line],
        }
        if meta.get("klass"):
            rec["klass"] = str(meta["klass"])
        records.append(rec)

    # Connector records
    connector_records = []
    for ac in active_connectors:
        li = ac["li"]
        v = flow[li]
        cap = link_caps[li]
        vc = v / cap
        t_min = (ac["dist_m"] / (conn_speed * 1000.0 / 3600.0) + conn_penalty_sec) * (
            1.0 + conn_alpha * (vc ** conn_beta)
        ) / 60.0
        connector_records.append({
            "zone_id": ac["zone_id"],
            "link_id": ac["link_id"],
            "link_klass": ac["link_klass"],
            "is_external": ac["is_external"],
            "LEN_KM": round(ac["dist_m"] / 1000.0, 4),
            "FLOW": round(v, 1),
            "EGRESS": round(flow_fwd[li], 1),
            "ACCESS": round(flow_bwd[li], 1),
            "CAP": round(cap, 1),
            "VC": round(vc, 3),
            "MIN": round(t_min, 3),
            "from": ac["from"],
            "to": ac["to"],
        })

    diagnostics = build_diagnostics(
        records, connector_records, disconnected_pairs, unassigned_trips, assigned_trips, taz_zones=taz_zones
    )

    zero = [r["ID"] for r in records if r["FLOW"] <= 0]
    payload = {
        "ok": True,
        "method": method,
        "network": os.path.abspath(network_path),
        "taz": os.path.abspath(args.taz) if getattr(args, "taz", None) else None,
        "od_mode": od_info["mode"],
        "links": len(lines),
        "connectors": len(active_connectors),
        "vertices": sum(len(l) for l in lines),
        "nodes": len(nodes),
        "edges": len(edges),
        "t_junction_splits": t_splits,
        "speed_kmh": args.speed,
        "capacity": default_cap,
        "one_way": bool(getattr(args, "one_way", False)),
        "bpr_table_used": {k: list(v) for k, v in bpr_table.items()},
        "od_pairs": len(od_info["pairs"]),
        "link_trips_assigned": assigned,
        "total_flow": round(sum(flow[:n_roads]), 1),
        "total_km": round(sum(lengths.values()) / 1000.0, 3),
        "max_vc": round(max((r["VC"] for r in records), default=0.0), 3),
        "links_with_flow": len(records) - len(zero),
        "links_zero_flow": len(zero),
        "zero_flow_ids": zero[:40],
        "diagnostics": diagnostics,
        "records": records,
        "connector_records": connector_records,
        "note": ("TAZ-connected Frank-Wolfe class-BPR UE assignment with diagnostics"
                 if method == "ue" and active_connectors else
                 "Frank-Wolfe class-BPR User Equilibrium assignment (Beckmann golden-section line search)"
                 if method == "ue" else
                 "TAZ-connected all-or-nothing assignment with diagnostics"
                 if active_connectors else
                 "all-or-nothing assignment on the traced network; pass --method ue for Frank-Wolfe BPR User Equilibrium"),
    }
    if ue_meta is not None:
        payload["ue"] = ue_meta
    if fratar_report is not None:
        payload["fratar"] = {k: v for k, v in fratar_report.items() if k != "od_matrix"}
    os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2, allow_nan=False)

    if args.geo and args.base:
        payload["image"] = draw_overlay(args, lines, records)
    return payload


def draw_overlay(args, lines, records):
    with open(args.geo, "r", encoding="utf-8") as fh:
        meta = json.load(fh)
    b = meta["bounds"]
    width, height = meta["pixel_size"]
    canvas = Image.open(args.base).convert("RGB").resize((width, height))
    draw = ImageDraw.Draw(canvas)
    vmax = max([r["VC"] for r in records] or [1.0]) or 1.0

    def px(lon, lat):
        return ((lon - b["west"]) / (b["east"] - b["west"]) * width,
                (b["north"] - lat) / (b["north"] - b["south"]) * height)

    for line, rec in zip(lines, records):
        t = min(1.0, rec["VC"] / vmax)
        colour = (int(30 + 225 * t), int(200 - 160 * t), 60 if t < 0.5 else 40)
        draw.line([px(lon, lat) for lon, lat in line], fill=colour, width=args.width)

    out = args.out.replace(".json", "_traffic.png")
    canvas.save(out)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="TAZ-OD-UE traffic assignment, Fratar balancing, and diagnostics")
    ap.add_argument("--network", help="road network JSON/GeoJSON (optional when --taz has roads_data or --only-balance)")
    ap.add_argument("--taz", help="TAZ state JSON (<stem>.json from make_taz.py) to load centroid connectors")
    ap.add_argument("--od", help="OD demand file (.json coord/zone pairs/matrix or .csv square matrix / long table)")
    ap.add_argument("--auto-od", type=int, default=0, help="generate this many seed nodes/zones as OD")
    ap.add_argument("--trips", type=float, default=50.0)
    ap.add_argument("--speed", type=float, default=40.0)
    ap.add_argument("--capacity", type=float, default=200.0)
    ap.add_argument("--connector-speed", dest="connector_speed", type=float, default=15.0)
    ap.add_argument("--connector-penalty-min", dest="connector_penalty_min", type=float, default=0.5)
    ap.add_argument("--connector-capacity", dest="connector_capacity", type=float, default=1500.0)
    ap.add_argument("--one-way", dest="one_way", action="store_true",
                    help="treat every link as directional; default is two-way")
    ap.add_argument("--geo")
    ap.add_argument("--base")
    ap.add_argument("--width", type=int, default=3)
    ap.add_argument("--out", required=True)
    ap.add_argument("--snap-m", type=float, default=15.0,
                    help="fuse polyline ends and T-junctions within this distance")
    ap.add_argument("--method", default="aon", choices=["aon", "ue"],
                    help="aon = all-or-nothing (default); ue = Frank-Wolfe BPR User Equilibrium")
    ap.add_argument("--max-iter", type=int, default=60)
    ap.add_argument("--rel-gap", type=float, default=1e-3)
    ap.add_argument("--bpr-alpha", type=float, default=0.15)
    ap.add_argument("--bpr-beta", type=float, default=4.0)
    ap.add_argument("--bpr-params", dest="bpr_params",
                    help="JSON file or inline JSON of per-road-class (alpha, beta) BPR parameters")
    ap.add_argument("--fratar-targets", dest="fratar_targets",
                    help="JSON file or inline JSON {'productions':..., 'attractions':...} for Fratar pre-step")
    ap.add_argument("--only-balance", dest="only_balance", action="store_true",
                    help="run Fratar balancing only and emit balanced OD JSON/CSV without assignment")
    args = ap.parse_args(argv)
    result = run(args)
    compact = {k: v for k, v in result.items() if k not in ("records", "connector_records")}
    print(json.dumps(compact, ensure_ascii=False, allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
