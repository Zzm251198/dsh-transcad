"""Chain traced segments into long strokes.

The tracer cuts a path wherever the skeleton branches, so one road arrives as many short pieces, and a
straight run gets drawn as several separate strokes. This pass rebuilds the node graph from the segment
endpoints (endpoints closer than --snap are the same node) and then walks the graph: wherever a node has
exactly two incident segments, the walk continues straight through it. The result is chain-decomposed
geometry - a straight run between two junctions is a single stroke, no matter how many tracer pieces it
used to be.

Input/output is the line JSON the tracer writes: {"polylines": [[[lon, lat], ...], ...]}.
"""
from __future__ import annotations

import argparse
import json
import math


def _nodes(lines: list[list], snap: float) -> tuple[list[tuple[float, float]], list[tuple[int, int]]]:
    """Snap every endpoint to a node id (grid buckets so nearby points share a node)."""
    buckets: dict[tuple[int, int], list[int]] = {}
    nodes: list[tuple[float, float]] = []

    def node_for(pt: tuple[float, float]) -> int:
        bx, by = int(pt[0] // snap), int(pt[1] // snap)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for candidate in buckets.get((bx + dx, by + dy), ()):
                    cx, cy = nodes[candidate]
                    if abs(cx - pt[0]) <= snap and abs(cy - pt[1]) <= snap:
                        return candidate
        nodes.append(pt)
        buckets.setdefault((bx, by), []).append(len(nodes) - 1)
        return len(nodes) - 1

    edges: list[tuple[int, int]] = []
    for line in lines:
        edges.append((node_for((line[0][0], line[0][1])), node_for((line[-1][0], line[-1][1]))))
    return nodes, edges


def chain(lines: list[list], snap: float) -> tuple[list[list], dict]:
    nodes, ends = _nodes(lines, snap)
    incident: list[list[int]] = [[] for _ in nodes]
    for idx, (a, b) in enumerate(ends):
        incident[a].append(idx)
        incident[b].append(idx)

    used = [False] * len(lines)
    strokes: list[list] = []

    def walk(edge: int, node: int) -> list[tuple[float, float]]:
        """Walk from `node` through `edge`, continuing while the far node has degree two."""
        pts: list[tuple[float, float]] = []
        current_edge, current_node = edge, node
        while True:
            used[current_edge] = True
            line = lines[current_edge]
            a, b = ends[current_edge]
            if a == current_node:
                piece = line
                far = b
            else:
                piece = line[::-1]
                far = a
            pts.extend(piece if not pts else piece[1:])
            ahead = [e for e in incident[far] if not used[e]]
            if len(incident[far]) != 2 or not ahead:
                return pts
            current_edge, current_node = ahead[0], far

    starts = [i for i in range(len(lines)) if len(incident[ends[i][0]]) != 2]
    for edge in starts:
        if used[edge]:
            continue
        strokes.append(walk(edge, ends[edge][0]))
    for edge in range(len(lines)):
        if used[edge]:
            continue
        strokes.append(walk(edge, ends[edge][0]))

    report = {
        "segments_in": len(lines),
        "strokes_out": len(strokes),
        "nodes": len(nodes),
        "note": "chain decomposition: a straight run between two junctions is now one stroke",
    }
    return strokes, report


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Chain traced segments into long single strokes")
    ap.add_argument("lines", help="line JSON written by raster_to_lines.py")
    ap.add_argument("-o", "--out", required=True)
    ap.add_argument("--snap", type=float, default=4.0e-05,
                    help="endpoint matching tolerance in degrees (default 4e-05 ~ 4 m)")
    args = ap.parse_args(argv)

    data = json.load(open(args.lines, encoding="utf-8"))
    rows = data.get("polylines", [])
    raw = [row.get("pts") if isinstance(row, dict) else row for row in rows]
    raw = [[(float(p[0]), float(p[1])) for p in line] for line in raw if len(line) >= 2]

    strokes, report = chain(raw, args.snap)

    total_km = 0.0
    for s in strokes:
        for p, q in zip(s, s[1:]):
            dlat = (q[1] - p[1]) * 110.574
            dlon = (q[0] - p[0]) * 111.320 * math.cos(math.radians((p[1] + q[1]) / 2))
            total_km += math.hypot(dlat, dlon)

    payload = dict(data)
    payload["polylines"] = [[[round(x, 8), round(y, 8)] for x, y in s] for s in strokes]
    payload["strokes"] = report
    payload["polylines_count"] = len(strokes)
    payload["vertices"] = sum(len(s) for s in strokes)
    payload["total_km"] = round(total_km, 3)
    with open(args.out, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, ensure_ascii=False))
    print(json.dumps({"ok": True, "out": args.out, "strokes": report,
                      "vertices": payload["vertices"], "total_km": payload["total_km"]},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(__import__("sys").argv[1:]))
