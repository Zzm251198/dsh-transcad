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


def load_lines(path):
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if "polylines" in data:
        return [[(float(x), float(y)) for x, y in line] for line in data["polylines"]]
    nodes = data.get("nodes", {})
    out = []
    for link in data.get("links", []):
        pts = []
        if link.get("from") in nodes:
            pts.append(tuple(nodes[link["from"]]))
        pts.extend(tuple(p) for p in link.get("via", []))
        if link.get("to") in nodes:
            pts.append(tuple(nodes[link["to"]]))
        if len(pts) >= 2:
            out.append(pts)
    return out


def key(pt):
    return (round(pt[0] / SNAP) * SNAP, round(pt[1] / SNAP) * SNAP)


def build_graph(lines, speed_kmh):
    """Vertex-keyed graph. Each polyline contributes edges along its vertices plus
    an edge from its last vertex to the next polyline's first vertex when they touch."""
    nodes = {}
    edges = []          # (u, v, metres, speed, link_index)
    for idx, pts in enumerate(lines):
        for i in range(1, len(pts)):
            a, b = key(pts[i - 1]), key(pts[i])
            nodes.setdefault(a, len(nodes))
            nodes.setdefault(b, len(nodes))
            edges.append((a, b, haversine_m(pts[i - 1], pts[i]), speed_kmh, idx))
    adj = {}
    for u, v, d, sp, li in edges:
        adj.setdefault(u, []).append((v, d / (sp * 1000 / 3600.0), li))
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


def path_links(prev, source, target):
    out = []
    node = target
    while node != source and node in prev:
        u, li = prev[node]
        out.append(li)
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


def run(args):
    raw = load_lines(args.network)
    lines, fused = snap_endpoints(raw, args.snap_m)
    nodes, edges, adj = build_graph(lines, args.speed)
    lengths = {li: sum(haversine_m(l[i - 1], l[i]) for i in range(1, len(l))) for li, l in enumerate(lines)}
    flow = [0.0] * len(lines)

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

    assigned = 0
    for trio in od:
        s, _ = nearest_node(nodes, trio["from"])
        t, _ = nearest_node(nodes, trio["to"])
        if s is None or t is None or s == t:
            continue
        _dist, prev = dijkstra(adj, s)
        for li in path_links(prev, s, t):
            flow[li] += float(trio.get("trips", 1))
            assigned += 1

    capacity = args.capacity
    records = []
    for idx, line in enumerate(lines):
        km = max(lengths[idx], 1e-6) / 1000.0
        v = flow[idx]
        vc = v / capacity
        minutes = (km * 1000) / (args.speed * 1000 / 3600.0) * (1 + 0.15 * (vc ** 4)) / 60.0
        records.append({"ID": idx + 1, "LEN_KM": round(km, 4), "FLOW": round(v, 1),
                        "CAP": capacity, "VC": round(vc, 3), "MIN": round(minutes, 3),
                        "LOS": "A" if vc < 0.35 else "B" if vc < 0.55 else "C" if vc < 0.75
                        else "D" if vc < 0.9 else "E" if vc < 1.0 else "F"})

    payload = {
        "ok": True,
        "network": os.path.abspath(args.network),
        "links": len(lines),
        "vertices": sum(len(l) for l in lines),
        "nodes": len(nodes),
        "edges": len(edges),
        "speed_kmh": args.speed,
        "capacity": capacity,
        "od_pairs": len(od),
        "link_trips_assigned": assigned,
        "total_flow": round(sum(flow), 1),
        "total_km": round(sum(lengths.values()) / 1000.0, 3),
        "max_vc": round(max((r["VC"] for r in records), default=0.0), 3),
        "records": records,
        "note": ("all-or-nothing assignment on the traced network; speeds are free-flow constants, "
                 "so the numbers show relative loading, not a calibrated model"),
    }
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
    ap.add_argument("--geo")
    ap.add_argument("--base")
    ap.add_argument("--width", type=int, default=3)
    ap.add_argument("--out", required=True)
    ap.add_argument("--snap-m", type=float, default=15.0,
                    help="fuse polyline ends within this distance so segments form one graph")
    args = ap.parse_args(argv)
    result = run(args)
    print(json.dumps({k: v for k, v in result.items() if k != "records"}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
