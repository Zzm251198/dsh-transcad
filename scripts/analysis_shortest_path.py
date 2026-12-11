#!/usr/bin/env python
"""Traffic analysis on a digitised network: shortest paths, all-or-nothing assignment, congestion.

TransCAD's own network builder (createNetwork) is refused by this build - it answers
"Cannot create file <layer>, location might be read-only" - so the analysis runs here and the
results come back as attributes on the same geometry, which TransCAD can then symbolise.

Input
  --network  road network JSON: {"polylines":[[[lon,lat],..],..]} or {"links":[{from,to,via}],"nodes":{}}
  --od       optional OD pairs: [{"from":[lon,lat],"to":[lon,lat],"trips":120}, ..]
             without it every centroid-ish node pair is skipped and only free-flow speeds are reported

Output
  --out      JSON with per-link flow/length/time, plus a rendered overlay when --geo/--base given

The graph is built from polyline endpoints and shared vertices (a 1e-7 degree snap), so a traced
network is connected where the drawing touches - the same limitation the vectoriser documents.
"""

import argparse
import heapq
import json
import math
import os
import sys

import numpy as np
from PIL import Image, ImageDraw

EARTH_R = 6371000.0
SNAP = 1e-7


def haversine_m(a, b):
    lon1, lat1 = math.radians(a[0]), math.radians(a[1])
    lon2, lat2 = math.radians(b[0]), math.radians(b[1])
    dlon, dlat = lon2 - lon1, lat2 - lat1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * EARTH_R * math.asin(math.sqrt(h))


def _prop(props, *names, default=None):
    lowered = {str(k).lower(): v for k, v in (props or {}).items()}
    for name in names:
        val = lowered.get(name.lower())
        if val not in (None, ""):
            return val
    return default


def load_lines(path):
    """Polylines from a network JSON or from GeoJSON, with optional per-link attributes."""
    with open(path, "r", encoding="utf-8") as fh:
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
                        "speed": _prop(props, "speed", "free_speed", "spd"),
                        "capacity": _prop(props, "capacity", "cap"),
                        "one_way": _prop(props, "one_way", "oneway", "dir"),
                        "klass": _prop(props, "klass", "class", "road_class"),
                    })
        return out, attrs
    if "polylines" in data:
        lines = [[(float(x), float(y)) for x, y in line] for line in data["polylines"]]
        return lines, [{} for _ in lines]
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
                "speed": link.get("speed"),
                "capacity": link.get("capacity") or link.get("cap"),
                "one_way": link.get("one_way"),
                "klass": link.get("klass") or link.get("class"),
            })
    return out, attrs


def key(pt):
    return (round(pt[0] / SNAP) * SNAP, round(pt[1] / SNAP) * SNAP)


def build_graph(lines, speed_kmh, one_way=False, attrs=None):
    """Vertex-keyed graph. Each polyline contributes edges along its vertices.

    Per-link speed / one_way attributes override the global CLI defaults when present.
    """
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
            nodes.setdefault(a, len(nodes))
            nodes.setdefault(b, len(nodes))
            edges.append((a, b, haversine_m(pts[i - 1], pts[i]), sp, idx, is_ow))
    adj = {}
    for u, v, d, sp, li, is_ow in edges:
        adj.setdefault(u, []).append((v, d / (sp * 1000 / 3600.0), li))
        if not is_ow:
            adj.setdefault(v, []).append((u, d / (sp * 1000 / 3600.0), li))
    return nodes, edges, adj


def dijkstra(adj, source):
    dist = {source: 0.0}
    prev = {}
    pq = [(0.0, source)]
    while pq:
        d, u = heapq.heappop(pq)
        if d > dist.get(u, float("inf")):
            continue
        for v, w, li in adj.get(u, ()):
            nd = d + w
            if nd < dist.get(v, float("inf")):
                dist[v] = nd
                prev[v] = (u, li)
                heapq.heappush(pq, (nd, v))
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
        d = haversine_m(k, pt)
        if d < bestd:
            best, bestd = k, d
    return best, bestd


def snap_endpoints(lines, tol_m):
    """Fuse polyline ends that meet within tol_m so the traced segments form one graph.

    A raster tracer cuts the network at every junction, so without this step each segment is its
    own component and no route can cross it - which is exactly what an assignment would report as
    "0 trips assigned" while looking like a finished analysis.
    """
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

    out = []
    for idx, (li, vi) in enumerate(ends):
        if vi == 0:
            out.append(list(lines[li]))
    for idx, (li, vi) in enumerate(ends):
        target = out[li]
        centre = centres[find(idx)]
        if vi == 0:
            target[0] = centre
        else:
            target[-1] = centre
    fused = sum(1 for root, group in merged.items() if len(group) > 1)
    return out, fused


def balance_od_fratar(base_od, target_p, target_a, epsilon=1e-6, max_iter=200, tol=1e-6):
    """Doubly-constrained Fratar OD balancing with explicit epsilon audit."""
    mat = np.array(base_od, dtype=np.float64, copy=True)
    p = np.array(target_p, dtype=np.float64, copy=True)
    a = np.array(target_a, dtype=np.float64, copy=True)
    if abs(float(p.sum()) - float(a.sum())) > 1e-3 and float(a.sum()) > 0:
        a = a * (float(p.sum()) / float(a.sum()))
    zero_cells = int(np.sum(mat <= 0.0))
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
    }


def solve_frank_wolfe_ue(edges, link_caps, od_resolved, alpha=0.15, beta=4.0, max_iter=60, rel_gap_tol=1e-3):
    """Frank-Wolfe User Equilibrium assignment with BPR impedance and golden-section line search."""
    # Expand each segment edge into directed arcs: (u, v, t0_sec, cap_arc, link_idx, is_fwd)
    arcs = []
    for u, v, d, sp, li, is_ow in edges:
        t0 = d / (sp * 1000.0 / 3600.0)
        cap_dir = max(float(link_caps[li]) / (1.0 if is_ow else 2.0), 1.0)
        arcs.append((u, v, t0, cap_dir, li, True))
        if not is_ow:
            arcs.append((v, u, t0, cap_dir, li, False))
    m = len(arcs)
    if m == 0:
        return np.zeros(0), arcs, {"iterations": 0, "relative_gap": 0.0, "converged": True, "assigned_links": 0}
    t0_vec = np.array([a[2] for a in arcs], dtype=np.float64)
    cap_vec = np.array([a[3] for a in arcs], dtype=np.float64)

    def bpr(x_vec):
        return t0_vec * (1.0 + alpha * np.power(np.maximum(x_vec, 0.0) / cap_vec, beta))

    def beckmann(x_vec):
        r = np.maximum(x_vec, 0.0) / cap_vec
        return float(np.sum(t0_vec * x_vec + t0_vec * alpha * cap_vec / (beta + 1.0) * np.power(r, beta + 1.0)))

    def aon(costs):
        adj_c = {}
        for idx, (u, v, _t0, _c, _li, _f) in enumerate(arcs):
            adj_c.setdefault(u, []).append((v, float(costs[idx]), idx))
        y = np.zeros(m, dtype=np.float64)
        origins = sorted({s for s, _t, tr in od_resolved if tr > 0})
        prev_map = {o: dijkstra(adj_c, o)[1] for o in origins}
        hits = 0
        for s, t, trips in od_resolved:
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
        return y, hits

    x, hits = aon(t0_vec)
    rg = 1.0
    iters = 0
    gr = (math.sqrt(5.0) - 1.0) / 2.0
    for it in range(1, max_iter + 1):
        iters = it
        c = bpr(x)
        y, hits = aon(c)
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
    }


def run(args):
    raw, attrs = load_lines(args.network)
    lines, fused = snap_endpoints(raw, args.snap_m)
    nodes, edges, adj = build_graph(lines, args.speed, one_way=getattr(args, "one_way", False), attrs=attrs)
    link_dir = {}
    for a, b, _d, _sp, li, _ow in edges:
        link_dir.setdefault(li, (a, b))
    lengths = {li: sum(haversine_m(l[i - 1], l[i]) for i in range(1, len(l))) for li, l in enumerate(lines)}
    flow = [0.0] * len(lines)
    flow_fwd = [0.0] * len(lines)
    flow_bwd = [0.0] * len(lines)
    used_dir = [set() for _ in lines]

    default_cap = args.capacity
    link_caps = []
    link_speeds = []
    for idx in range(len(lines)):
        meta = attrs[idx] if idx < len(attrs) else {}
        try:
            cap = float(meta.get("capacity")) if meta.get("capacity") not in (None, "", 0, "0") else float(default_cap)
        except (TypeError, ValueError):
            cap = float(default_cap)
        link_caps.append(cap if cap > 0 else float(default_cap))
        try:
            sp = float(meta.get("speed")) if meta.get("speed") not in (None, "", 0, "0") else float(args.speed)
        except (TypeError, ValueError):
            sp = float(args.speed)
        link_speeds.append(sp if sp > 0 else float(args.speed))

    od = []
    if args.od:
        with open(args.od, "r", encoding="utf-8") as fh:
            od = json.load(fh)
    elif args.auto_od:
        ks = list(nodes)
        step = max(1, len(ks) // max(1, args.auto_od))
        seeds = ks[::step][: args.auto_od]
        od = [{"from": list(a), "to": list(b), "trips": args.trips}
              for i, a in enumerate(seeds) for b in seeds[i + 1:]]

    od_resolved = []
    for trio in od:
        s, _ = nearest_node(nodes, trio["from"])
        t, _ = nearest_node(nodes, trio["to"])
        if s is not None and t is not None and s != t:
            od_resolved.append((s, t, float(trio.get("trips", 1))))

    method = str(getattr(args, "method", "aon") or "aon").strip().lower()
    ue_meta = None
    assigned = 0
    if method == "ue":
        x_arc, arcs, ue_meta = solve_frank_wolfe_ue(
            edges, link_caps, od_resolved,
            alpha=float(getattr(args, "bpr_alpha", 0.15)),
            beta=float(getattr(args, "bpr_beta", 4.0)),
            max_iter=int(getattr(args, "max_iter", 60)),
            rel_gap_tol=float(getattr(args, "rel_gap", 1e-3)),
        )
        assigned = ue_meta["assigned_links"]
        # Aggregate per-link flow (take max across sub-segments of the same polyline per direction)
        seg_fwd = [0.0] * len(lines)
        seg_bwd = [0.0] * len(lines)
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
        for li in range(len(lines)):
            flow_fwd[li] = seg_fwd[li]
            flow_bwd[li] = seg_bwd[li]
            flow[li] = seg_fwd[li] + seg_bwd[li]
    else:
        for s, t, trips in od_resolved:
            _dist, prev = dijkstra(adj, s)
            for li, forward in path_links(prev, s, t, link_dir):
                flow[li] += trips
                if forward:
                    flow_fwd[li] += trips
                    used_dir[li].add("fwd")
                elif forward is False:
                    flow_bwd[li] += trips
                    used_dir[li].add("bwd")
                assigned += 1

    records = []
    for idx, line in enumerate(lines):
        meta = attrs[idx] if idx < len(attrs) else {}
        cap = link_caps[idx]
        sp = link_speeds[idx]
        km = max(lengths[idx], 1e-6) / 1000.0
        v = flow[idx]
        vc = v / cap
        minutes = (km * 1000) / (sp * 1000 / 3600.0) * (1 + float(getattr(args, "bpr_alpha", 0.15)) * (vc ** float(getattr(args, "bpr_beta", 4.0)))) / 60.0
        rec = {"ID": idx + 1, "LEN_KM": round(km, 4), "FLOW": round(v, 1),
               "FWD": round(flow_fwd[idx], 1), "BWD": round(flow_bwd[idx], 1),
               "DIRS": len(used_dir[idx]), "SPEED": round(sp, 1),
               "CAP": round(cap, 1), "VC": round(vc, 3), "MIN": round(minutes, 3),
               "LOS": "A" if vc < 0.35 else "B" if vc < 0.55 else "C" if vc < 0.75
               else "D" if vc < 0.9 else "E" if vc < 1.0 else "F",
               "points": [[round(p[0], 7), round(p[1], 7)] for p in line]}
        if meta.get("klass"):
            rec["klass"] = str(meta["klass"])
        records.append(rec)

    zero = [r["ID"] for r in records if r["FLOW"] <= 0]
    payload = {
        "ok": True,
        "method": method,
        "network": os.path.abspath(args.network),
        "links": len(lines),
        "vertices": sum(len(l) for l in lines),
        "nodes": len(nodes),
        "edges": len(edges),
        "speed_kmh": args.speed,
        "capacity": default_cap,
        "one_way": bool(getattr(args, "one_way", False)),
        "od_pairs": len(od),
        "link_trips_assigned": assigned,
        "total_flow": round(sum(flow), 1),
        "total_km": round(sum(lengths.values()) / 1000.0, 3),
        "max_vc": round(max((r["VC"] for r in records), default=0.0), 3),
        "links_with_flow": len(records) - len(zero),
        "links_zero_flow": len(zero),
        "zero_flow_ids": zero[:40],
        "records": records,
        "note": ("Frank-Wolfe BPR User Equilibrium assignment (Beckmann golden-section line search)"
                 if method == "ue" else
                 "all-or-nothing assignment on the traced network; pass --method ue for Frank-Wolfe BPR User Equilibrium"),
    }
    if ue_meta is not None:
        payload["ue"] = ue_meta
    os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)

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
    ap = argparse.ArgumentParser(description="Shortest paths and all-or-nothing assignment")
    ap.add_argument("--network", required=True)
    ap.add_argument("--od")
    ap.add_argument("--auto-od", type=int, default=0, help="generate this many seed nodes as OD")
    ap.add_argument("--trips", type=float, default=50.0)
    ap.add_argument("--speed", type=float, default=40.0)
    ap.add_argument("--capacity", type=float, default=200.0)
    ap.add_argument("--one-way", dest="one_way", action="store_true",
                    help="treat every link as directional; default is two-way, which is what a "
                         "road link does and what makes FWD/BWD meaningful")
    ap.add_argument("--geo")
    ap.add_argument("--base")
    ap.add_argument("--width", type=int, default=3)
    ap.add_argument("--out", required=True)
    ap.add_argument("--snap-m", type=float, default=15.0,
                    help="fuse polyline ends within this distance so segments form one graph")
    ap.add_argument("--method", default="aon", choices=["aon", "ue"],
                    help="aon = all-or-nothing (default); ue = Frank-Wolfe BPR User Equilibrium")
    ap.add_argument("--max-iter", type=int, default=60)
    ap.add_argument("--rel-gap", type=float, default=1e-3)
    ap.add_argument("--bpr-alpha", type=float, default=0.15)
    ap.add_argument("--bpr-beta", type=float, default=4.0)
    args = ap.parse_args(argv)
    result = run(args)
    print(json.dumps({k: v for k, v in result.items() if k != "records"}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
