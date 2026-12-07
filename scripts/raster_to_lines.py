#!/usr/bin/env python
"""Turn a raster map layer into polylines, georeferenced from the tile mosaic bounds.

Why: TransCAD's automation surface cannot draw a line (no CreateLine/AddFeature), and no
vector road feed is reachable from this machine (Overpass 502, Baidu vtile is a 1x1
placeholder, OSM tiles time out). Amap's raster road layer is reachable, and a mosaic of it
carries its own lon/lat bounds, so raster -> mask -> skeleton -> trace -> lon/lat gives real
line geometry without hand-digitising.

Pipeline
  1. colour mask       keep the road paint, drop labels/icons (roads are saturated orange
                       and pale grey; text is dark navy with a white halo)
  2. Zhang-Suen thin   reduce strokes to one-pixel centrelines (numpy only, no scipy)
  3. graph trace       walk the skeleton, break at junctions and dead ends
  4. Douglas-Peucker   simplify each polyline to a metre-scale tolerance
  5. georeference      pixel -> lon/lat via the mosaic bounds in the --geo JSON

Usage
  python scripts/raster_to_lines.py --image _sandbox/tiles/lg_roadnet.png ^
      --geo _sandbox/tiles/lg_roadnet.json --out _sandbox/tiles/lg_roads.json --mask roads
"""

import argparse
import json
import math
import os
import sys

import numpy as np
from PIL import Image

NEIGHBOURS = [(-1, -1), (-1, 0), (-1, 1), (0, -1), (0, 1), (1, -1), (1, 0), (1, 1)]


def load_rgb(path):
    img = Image.open(path)
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        bg = Image.new("RGBA", img.size, (255, 255, 255, 255))
        bg.alpha_composite(img)
        img = bg
    return np.asarray(img.convert("RGB"), dtype=np.int16)


def mask_roads(rgb):
    """Saturated warm strokes = the road casing/paint. Pale grey secondary roads and the
    white label halos are excluded on purpose; keeping them glues every label to a line."""
    r, g, b = rgb[:, :, 0], rgb[:, :, 1], rgb[:, :, 2]
    mx = rgb.max(axis=2)
    mn = rgb.min(axis=2)
    sat = (mx - mn)
    warm = (r >= g) & (g >= b)
    road = warm & (sat > 40) & (mx > 120)
    return road


def mask_dark(rgb):
    r, g, b = rgb[:, :, 0], rgb[:, :, 1], rgb[:, :, 2]
    return (r < 120) & (g < 120) & (b < 140)


def binary_close(mask, radius):
    """Dilate then erode with a square element: fuses the two casing edges of one road into a
    single stroke so thinning yields one centreline instead of a ladder of parallel lines."""
    if radius <= 0:
        return mask
    img = mask.copy()
    for _ in range(radius):                     # dilate
        padded = np.pad(img, 1, constant_values=False)
        acc = np.zeros_like(img)
        for dy, dx in NEIGHBOURS + [(0, 0)]:
            acc |= padded[1 + dy:1 + dy + img.shape[0], 1 + dx:1 + dx + img.shape[1]]
        img = acc
    for _ in range(radius):                     # erode
        padded = np.pad(img, 1, constant_values=False)
        acc = np.ones_like(img)
        for dy, dx in NEIGHBOURS + [(0, 0)]:
            acc &= padded[1 + dy:1 + dy + img.shape[0], 1 + dx:1 + dx + img.shape[1]]
        img = acc
    return img


def neighbours_count(skel):
    padded = np.pad(skel.astype(np.uint8), 1)
    total = np.zeros_like(skel, dtype=np.uint8)
    for dy, dx in NEIGHBOURS:
        total += padded[1 + dy:1 + dy + skel.shape[0], 1 + dx:1 + dx + skel.shape[1]]
    return total


def zhang_suen(mask, max_iter=80):
    img = mask.astype(np.uint8).copy()
    for _ in range(max_iter):
        changed = False
        for step in (0, 1):
            p = np.pad(img, 1)
            p2 = p[0:-2, 1:-1]
            p3 = p[0:-2, 2:]
            p4 = p[1:-1, 2:]
            p5 = p[2:, 2:]
            p6 = p[2:, 1:-1]
            p7 = p[2:, 0:-2]
            p8 = p[1:-1, 0:-2]
            p9 = p[0:-2, 0:-2]
            seq = [p2, p3, p4, p5, p6, p7, p8, p9, p2]
            b = p2 + p3 + p4 + p5 + p6 + p7 + p8 + p9
            a = sum(((seq[i] == 0) & (seq[i + 1] == 1)).astype(np.uint8) for i in range(8))
            if step == 0:
                c1 = (p2 * p4 * p6) == 0
                c2 = (p4 * p6 * p8) == 0
            else:
                c1 = (p2 * p4 * p8) == 0
                c2 = (p2 * p6 * p8) == 0
            kill = (img == 1) & (b >= 2) & (b <= 6) & (a == 1) & c1 & c2
            if kill.any():
                img[kill] = 0
                changed = True
        if not changed:
            break
    return img.astype(bool)


def trace(skel, min_len=6):
    """Walk one-pixel centrelines into polylines, splitting at junctions (degree >= 3)."""
    h, w = skel.shape
    deg = neighbours_count(skel)
    pts = {(y, x) for y, x in zip(*np.nonzero(skel))}

    def nbrs(node):
        y, x = node
        out = []
        for dy, dx in NEIGHBOURS:
            ny, nx = y + dy, x + dx
            if 0 <= ny < h and 0 <= nx < w and skel[ny, nx]:
                out.append((ny, nx))
        return out

    nodes = {n for n in pts if deg[n[0], n[1]] != 2}
    if not nodes:                                   # a closed loop
        nodes = {next(iter(pts))} if pts else set()
    visited_edges = set()
    lines = []

    def walk(start, first):
        path = [start, first]
        prev, cur = start, first
        while True:
            if cur in nodes:
                break
            options = [n for n in nbrs(cur) if n != prev]
            if not options:
                break
            nxt = options[0]
            path.append(nxt)
            prev, cur = cur, nxt
            if (prev, cur) in visited_edges:
                break
        return path

    for node in sorted(nodes):
        for nb in nbrs(node):
            edge = (node, nb)
            if edge in visited_edges:
                continue
            path = walk(node, nb)
            for i in range(len(path) - 1):
                visited_edges.add((path[i], path[i + 1]))
                visited_edges.add((path[i + 1], path[i]))
            if len(path) >= min_len:
                lines.append(path)

    # anything left is an isolated loop the junction pass never entered
    covered = {p for line in lines for p in line}
    leftover = pts - covered
    while leftover:
        start = leftover.pop()
        path = [start]
        prev, cur = None, start
        while True:
            options = [n for n in nbrs(cur) if n != prev and n in leftover]
            if not options:
                break
            nxt = options[0]
            leftover.discard(nxt)
            path.append(nxt)
            prev, cur = cur, nxt
        if len(path) >= min_len:
            lines.append(path)
    return lines


def rdp(points, eps):
    if len(points) < 3:
        return points
    (x1, y1), (x2, y2) = points[0], points[-1]
    dx, dy = x2 - x1, y2 - y1
    norm = math.hypot(dx, dy) or 1e-12
    best_i, best_d = 0, -1.0
    for i in range(1, len(points) - 1):
        px, py = points[i]
        d = abs(dy * px - dx * py + x2 * y1 - y2 * x1) / norm
        if d > best_d:
            best_i, best_d = i, d
    if best_d <= eps:
        return [points[0], points[-1]]
    left = rdp(points[:best_i + 1], eps)
    right = rdp(points[best_i:], eps)
    return left[:-1] + right


def to_lonlat(polylines, bounds, size):
    west, south, east, north = bounds["west"], bounds["south"], bounds["east"], bounds["north"]
    width, height = size
    out = []
    for line in polylines:
        conv = []
        for y, x in line:
            lon = west + (x + 0.5) / width * (east - west)
            lat = north - (y + 0.5) / height * (north - south)
            conv.append((round(lon, 7), round(lat, 7)))
        if len(conv) >= 2:
            out.append(conv)
    return out


def run(args):
    rgb = load_rgb(args.image)
    mask = mask_dark(rgb) if args.mask == "dark" else mask_roads(rgb)
    raw_coverage = float(mask.mean())
    mask = binary_close(mask, args.close)
    coverage = float(mask.mean())
    skel = zhang_suen(mask, max_iter=args.max_iter)
    paths = trace(skel, min_len=args.min_len)
    simplified = [rdp([(float(p[1]), float(p[0])) for p in path], args.epsilon) for path in paths]
    simplified = [s for s in simplified if len(s) >= 2]

    with open(args.geo, "r", encoding="utf-8") as fh:
        meta = json.load(fh)
    lonlat = to_lonlat([[(p[1], p[0]) for p in line] for line in simplified], meta["bounds"], meta["pixel_size"])

    payload = {"polylines": lonlat}
    os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False)

    lengths = []
    for line in lonlat:
        total = 0.0
        for a, b in zip(line, line[1:]):
            total += math.hypot((b[0] - a[0]) * 111.32 * math.cos(math.radians(a[1])), (b[1] - a[1]) * 110.57)
        lengths.append(total)

    summary = {
        "ok": True,
        "image": os.path.abspath(args.image),
        "mask": args.mask,
        "close_radius": args.close,
        "raw_mask_coverage": round(raw_coverage, 4),
        "mask_coverage": round(coverage, 4),
        "skeleton_pixels": int(skel.sum()),
        "polylines": len(lonlat),
        "vertices": sum(len(l) for l in lonlat),
        "total_km": round(sum(lengths), 2),
        "longest_km": round(max(lengths), 2) if lengths else 0.0,
        "out": os.path.abspath(args.out),
        "note": ("geometry is traced from map paint, so it follows the drawn casing, not survey "
                 "centre lines; junction connectivity is approximate"),
    }
    return summary


def main(argv=None):
    ap = argparse.ArgumentParser(description="Vectorise a raster road layer into lon/lat polylines")
    ap.add_argument("--image", required=True)
    ap.add_argument("--geo", required=True, help="mosaic JSON with bounds + pixel_size")
    ap.add_argument("--out", required=True)
    ap.add_argument("--mask", default="roads", choices=["roads", "dark"])
    ap.add_argument("--epsilon", type=float, default=1.6, help="RDP tolerance in pixels")
    ap.add_argument("--min-len", type=int, default=6, help="discard paths shorter than this many pixels")
    ap.add_argument("--max-iter", type=int, default=80)
    ap.add_argument("--close", type=int, default=2, help="morphological closing radius that fuses road casings")
    args = ap.parse_args(argv)
    print(json.dumps(run(args), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
