#!/usr/bin/env python
"""Compile traffic analysis zones (TAZ), centroids and centroid connectors to shapefiles.

Features
--------
* Hierarchical road-block cutting (--boundary-classes): build zones from major
  barriers (expressway/arterial/water/rail) while keeping local roads inside zones.
* Area governance: auto-merge slivers (--min-area-km2) and subdivide oversized
  zones via interior roads or orthogonal bisection (--max-area-km2).
* Guaranteed-interior centroids via Pole of Inaccessibility (quadtree polylabel)
  with optional POI / building density weighted pull (--poi-weights).
* Compliant centroid connectors: k=1..4 per zone (--connectors-k), avoiding
  expressways/highways (--avoid-classes) and snapping to mid-link interior points
  instead of junction endpoints; optional External TAZ generation (--external-taz).
* Interactive incremental editing (--edit merge | split | rewire_connector) over
  a previously saved <stem>.json state file.

Outputs next to --out: <stem>_zones.shp, <stem>_centroids.shp, <stem>_connectors.shp,
<stem>_roads.shp (plus .shx/.dbf/.cpg each via atomic staging) and <stem>.json.
"""

import argparse
import heapq
import json
import math
import os
import struct
import sys
from types import SimpleNamespace

from .features import (
    EDGE_FEATURE_NAMES,
    NODE_FEATURE_NAMES,
    extract_edge_feature,
    extract_midlink_node_feature,
    klass_rank as _klass_rank,
    load_profile,
    load_scorer,
    score_logistic_vec as _logistic_prob,
)
from .schema import _polyline_length_m as _schema_polyline_length_m, load_network as _load_network_bundle

NO_DATA = (0.0, 0.0, 0.0, 0.0)
DEFAULT_AVOID_CLASSES = (
    "expressway", "freeway", "highway", "motorway", "interstate",
    "快速路", "高速", "高速公路",
)


# --------------------------------------------------------------------------- dbf / shp


def _truncate_gbk_safe(text: str, width: int) -> bytes:
    """Encode `text` to GBK without ever slicing a multi-byte Chinese character in half."""
    out = bytearray()
    for ch in str(text):
        chunk = ch.encode("gbk", "replace")
        if len(out) + len(chunk) > width:
            break
        out.extend(chunk)
    return bytes(out).ljust(width, b" ")


def _format_dbf_numeric(value, width: int, dec: int) -> bytes:
    """Format a dBASE III numeric field without truncating significant digits."""
    num = float(value or 0.0)
    cur_dec = max(0, int(dec))
    while cur_dec >= 0:
        text = ("%.*f" % (cur_dec, num)) if cur_dec else str(int(round(num)))
        if len(text) <= width:
            return text.encode("ascii", "replace").rjust(width, b" ")
        cur_dec -= 1
    # Integer part exceeds field width: saturate cleanly rather than silently chopping least-significant digits
    if num < 0:
        sat = "-" + ("9" * max(1, width - 1))
    else:
        sat = "9" * width
    return sat[:width].encode("ascii").rjust(width, b" ")


def _dbf_bytes(fields, records):
    """dBASE III table with 20 reserved header bytes required by TransCAD."""
    rows = []
    for rec in records:
        raw = b""
        for name, kind, width, dec in fields:
            value = rec.get(name, "")
            if kind == "N":
                raw += _format_dbf_numeric(value, width, dec)
            else:
                raw += _truncate_gbk_safe(value, width)
        rows.append(b" " + raw)
    header_len = 32 + 32 * len(fields) + 1
    row_len = 1 + sum(f[2] for f in fields)
    head = struct.pack("<B3B", 0x03, 126, 12, 6) + struct.pack("<IHH", len(records), header_len, row_len)
    head += b"\0" * 20
    for name, kind, width, dec in fields:
        head += name.encode("ascii")[:11].ljust(11, b"\0") + kind.encode("ascii") + b"\0" * 4
        head += bytes([width, dec]) + b"\0" * 14
    head += b"\r"
    return head + b"".join(rows) + b"\x1a"


def _shp_bytes(shape_type, shapes):
    """shapes: list of dicts - point {x,y}, polyline/polygon {parts:[[(x,y)..]..], box:(...)}"""
    records = []
    for shape in shapes:
        if shape_type == 1:
            body = struct.pack("<i", 1) + struct.pack("<2d", shape["x"], shape["y"])
            box = (shape["x"], shape["y"], shape["x"], shape["y"])
        else:
            parts = shape["parts"]
            total = sum(len(p) for p in parts)
            body = struct.pack("<i", shape_type) + struct.pack("<4d", *shape["box"])
            body += struct.pack("<ii", len(parts), total)
            start = 0
            for part in parts:
                body += struct.pack("<i", start)
                start += len(part)
            for part in parts:
                for x, y in part:
                    body += struct.pack("<2d", x, y)
            box = shape["box"]
        records.append((box, body))

    xs0 = min(r[0][0] for r in records)
    ys0 = min(r[0][1] for r in records)
    xs1 = max(r[0][2] for r in records)
    ys1 = max(r[0][3] for r in records)
    head = struct.pack(">i", 9994) + b"\0" * 20 + struct.pack(">i", (100 + sum(len(r[1]) + 8 for r in records)) // 2)
    head += struct.pack("<2i", 1000, shape_type) + struct.pack("<4d", xs0, ys0, xs1, ys1) + struct.pack("<4d", *NO_DATA)

    body = b""
    index = b""
    offset = 50
    for rec_num, (box, rec) in enumerate(records, start=1):
        content_bytes = len(rec)
        words = content_bytes // 2
        body += struct.pack(">2i", rec_num, words) + rec
        index += struct.pack(">2i", offset, words)
        offset += 4 + words
    return head, head + body, index


def _cpg_bytes():
    return b"936"


def write_layer(path, shape_type, shapes, fields, records):
    from .staging import atomic_write_files

    shp = path
    stem, _ = os.path.splitext(shp)
    head, body, index = _shp_bytes(shape_type, shapes)
    shx_head = head[:24] + struct.pack(">i", (100 + len(index)) // 2) + head[28:]
    base_name = os.path.basename(stem)

    def _validate(stage):
        sp = os.path.join(stage, base_name + ".shp")
        xp = os.path.join(stage, base_name + ".shx")
        with open(sp, "rb") as fh:
            sb = fh.read()
        with open(xp, "rb") as fh:
            xb = fh.read()
        if len(xb) != 100 + 8 * len(shapes):
            raise RuntimeError(f"bad shx length {len(xb)} != {100 + 8 * len(shapes)}")
        if struct.unpack(">i", sb[:4])[0] != 9994 or struct.unpack(">i", xb[:4])[0] != 9994:
            raise RuntimeError("bad shapefile magic")

    file_map = {
        stem + ".shp": body,
        stem + ".shx": shx_head + index,
        stem + ".dbf": _dbf_bytes(fields, records),
        stem + ".cpg": _cpg_bytes(),
    }
    return atomic_write_files(file_map, validator=_validate)


# --------------------------------------------------------------------------- geometry core


def haversine_km(a, b):
    lon1, lat1 = float(a[0]), float(a[1])
    lon2, lat2 = float(b[0]), float(b[1])
    if abs(lon1) > 180.0 or abs(lat1) > 90.0 or abs(lon2) > 180.0 or abs(lat2) > 90.0:
        return math.hypot(lon2 - lon1, lat2 - lat1) / 1000.0
    r = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(max(0.0, h))))


def line_length_km(pts):
    total = 0.0
    for i in range(1, len(pts)):
        total += haversine_km(pts[i - 1], pts[i])
    return round(total, 4)


def box_of(ring):
    xs = [p[0] for p in ring]
    ys = [p[1] for p in ring]
    return (min(xs), min(ys), max(xs), max(ys))


def signed_area_2d(ring):
    area = 0.0
    for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
        area += x1 * y2 - x2 * y1
    return area / 2.0


def clockwise(ring):
    """Return ring wound clockwise (ESRI shapefile outer ring convention)."""
    r = ensure_closed(ring)
    return list(reversed(r)) if signed_area_2d(r) > 0 else list(r)


def counter_clockwise(ring):
    r = ensure_closed(ring)
    return list(reversed(r)) if signed_area_2d(r) < 0 else list(r)


def ensure_closed(ring):
    pts = [(float(p[0]), float(p[1])) for p in ring]
    if len(pts) >= 2 and pts[0] != pts[-1]:
        pts.append(pts[0])
    return pts


def ring_area_km2(ring):
    """Metric polygon area in km^2 (auto-detects WGS84 degrees vs projected planar meters)."""
    r = ensure_closed(ring)
    if len(r) < 4:
        return 0.0
    if any(abs(p[0]) > 180.0 or abs(p[1]) > 90.0 for p in r):
        area_m2 = 0.0
        for i in range(len(r) - 1):
            area_m2 += r[i][0] * r[i + 1][1] - r[i + 1][0] * r[i][1]
        return abs(area_m2) / 2.0 / 1_000_000.0
    lat0 = sum(p[1] for p in r[:-1]) / max(1, len(r) - 1)
    kx = 111.320 * math.cos(math.radians(lat0))
    ky = 110.574
    pts = [(p[0] * kx, p[1] * ky) for p in r]
    area = 0.0
    for i in range(len(pts) - 1):
        area += pts[i][0] * pts[i + 1][1] - pts[i + 1][0] * pts[i][1]
    return abs(area) / 2.0


def point_in_ring(pt, ring):
    """Ray-casting point-in-polygon test (strictly inside or on edge)."""
    x, y = pt
    r = ensure_closed(ring)
    inside = False
    for (x1, y1), (x2, y2) in zip(r, r[1:]):
        if _point_on_segment(pt, (x1, y1), (x2, y2)):
            return True
        if (y1 > y) != (y2 > y):
            x_int = x1 + (y - y1) * (x2 - x1) / (y2 - y1)
            if x < x_int:
                inside = not inside
    return inside


def _point_on_segment(pt, a, b, eps=1e-11):
    x, y = pt
    ax, ay = a
    bx, by = b
    cross = abs((bx - ax) * (y - ay) - (by - ay) * (x - ax))
    if cross > eps * max(1.0, math.hypot(bx - ax, by - ay)):
        return False
    return (min(ax, bx) - eps <= x <= max(ax, bx) + eps
            and min(ay, by) - eps <= y <= max(ay, by) + eps)


def project_point_to_segment(pt, a, b):
    """Return (proj_pt, t_clamped, dist_deg) in scaled lon/lat space."""
    px, py = pt
    ax, ay = a
    bx, by = b
    dx, dy = bx - ax, by - ay
    denom = dx * dx + dy * dy
    if denom <= 1e-24:
        return (ax, ay), 0.0, math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / denom))
    qx, qy = ax + t * dx, ay + t * dy
    return (qx, qy), t, math.hypot(px - qx, py - qy)


def _signed_dist_to_ring(pt, ring):
    """Positive if inside ring, negative if outside; magnitude is min Euclidean dist to boundary."""
    r = ensure_closed(ring)
    min_d = float("inf")
    for a, b in zip(r, r[1:]):
        _q, _t, d = project_point_to_segment(pt, a, b)
        if d < min_d:
            min_d = d
    return min_d if point_in_ring(pt, r) else -min_d


def polygon_centroid(ring):
    """Area-weighted centroid of a closed ring (used only as an initial seed)."""
    r = ensure_closed(ring)
    area = 0.0
    cx = 0.0
    cy = 0.0
    for (x1, y1), (x2, y2) in zip(r, r[1:]):
        cross = x1 * y2 - x2 * y1
        area += cross
        cx += (x1 + x2) * cross
        cy += (y1 + y2) * cross
    if abs(area) < 1e-18:
        xs = [p[0] for p in r[:-1]] or [0.0]
        ys = [p[1] for p in r[:-1]] or [0.0]
        return (sum(xs) / len(xs), sum(ys) / len(ys))
    return (cx / (3.0 * area), cy / (3.0 * area))


def pole_of_inaccessibility(ring, precision_frac=0.005):
    """Mapbox polylabel algorithm: finds the interior point maximally far from polygon edges.

    Guaranteed to lie strictly inside any simple polygon (including concave L/C/U shapes).
    """
    r = ensure_closed(ring)
    min_x, min_y, max_x, max_y = box_of(r)
    width = max_x - min_x
    height = max_y - min_y
    cell_size = min(width, height)
    if cell_size <= 1e-12:
        return (round((min_x + max_x) / 2.0, 9), round((min_y + max_y) / 2.0, 9))
    precision = max(cell_size * precision_frac, 1e-9)
    sqrt2 = math.sqrt(2.0)

    def make_cell(cx, cy, h):
        d = _signed_dist_to_ring((cx, cy), r)
        max_d = d + h * sqrt2
        return (-max_d, h, cx, cy, d)

    # Seed best with area centroid and bbox center
    c_pt = polygon_centroid(r)
    best = (c_pt[0], c_pt[1], _signed_dist_to_ring(c_pt, r))
    b_pt = ((min_x + max_x) / 2.0, (min_y + max_y) / 2.0)
    b_d = _signed_dist_to_ring(b_pt, r)
    if b_d > best[2]:
        best = (b_pt[0], b_pt[1], b_d)

    # Cover bbox with initial square cells
    h = cell_size / 2.0
    pq = []
    x = min_x
    while x < max_x:
        y = min_y
        while y < max_y:
            heapq.heappush(pq, make_cell(x + h, y + h, h))
            y += cell_size
        x += cell_size

    iters = 0
    while pq and iters < 4000:
        iters += 1
        neg_max_d, ch, cx, cy, d = heapq.heappop(pq)
        max_d = -neg_max_d
        if d > best[2]:
            best = (cx, cy, d)
        if max_d - best[2] <= precision:
            continue
        nh = ch / 2.0
        for dx in (-nh, nh):
            for dy in (-nh, nh):
                heapq.heappush(pq, make_cell(cx + dx, cy + dy, nh))

    return (round(best[0], 9), round(best[1], 9))


def load_poi_weights(path):
    """Load POI / building weights from JSON or GeoJSON: returns [(lon, lat, weight), ...]."""
    with open(path, "r", encoding="utf-8-sig") as fh:
        data = json.load(fh)
    pois = []
    if isinstance(data, dict) and data.get("type") in ("FeatureCollection", "Feature"):
        feats = data.get("features") or [] if data.get("type") == "FeatureCollection" else [data]
        for feat in feats:
            geom = (feat or {}).get("geometry") or {}
            if geom.get("type") != "Point":
                continue
            coords = geom.get("coordinates") or []
            if len(coords) < 2:
                continue
            props = (feat or {}).get("properties") or {}
            w = float(prop_of(props, "weight", "w", "pop", "area", "density", "floors", default=1.0) or 1.0)
            if w > 0:
                pois.append((float(coords[0]), float(coords[1]), w))
    elif isinstance(data, list):
        for item in data:
            if isinstance(item, dict) and "lon" in item and "lat" in item:
                w = float(item.get("weight", 1.0) or 1.0)
                if w > 0:
                    pois.append((float(item["lon"]), float(item["lat"]), w))
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                w = float(item[2]) if len(item) >= 3 else 1.0
                if w > 0:
                    pois.append((float(item[0]), float(item[1]), w))
    return pois


def compute_zone_centroid(ring, pois=None):
    """Pole of Inaccessibility centroid, optionally shifted toward interior POI density.

    Even when POI-weighted shift is applied on a concave polygon, the returned point is
    guaranteed to remain strictly inside the polygon.
    """
    r = ensure_closed(ring)
    pole = pole_of_inaccessibility(r)
    if not pois:
        return pole, {"method": "pole_of_inaccessibility", "poi_count": 0}
    inside_pois = [p for p in pois if point_in_ring((p[0], p[1]), r)]
    if not inside_pois:
        return pole, {"method": "pole_of_inaccessibility", "poi_count": 0}
    w_sum = sum(p[2] for p in inside_pois)
    if w_sum <= 0:
        return pole, {"method": "pole_of_inaccessibility", "poi_count": len(inside_pois)}
    wx = sum(p[0] * p[2] for p in inside_pois) / w_sum
    wy = sum(p[1] * p[2] for p in inside_pois) / w_sum
    pole_d = _signed_dist_to_ring(pole, r)
    min_clear = max(1e-7, pole_d * 0.25)
    if _signed_dist_to_ring((wx, wy), r) >= min_clear:
        return (round(wx, 9), round(wy, 9)), {"method": "poi_weighted_interior", "poi_count": len(inside_pois)}
    # Pull back along segment pole -> (wx, wy) keeping >= 25% of pole clearance from edges
    lo, hi = 0.0, 1.0
    for _ in range(20):
        mid = 0.5 * (lo + hi)
        cand = (pole[0] + mid * (wx - pole[0]), pole[1] + mid * (wy - pole[1]))
        if _signed_dist_to_ring(cand, r) >= min_clear:
            lo = mid
        else:
            hi = mid
    pt = (round(pole[0] + lo * (wx - pole[0]), 9), round(pole[1] + lo * (wy - pole[1]), 9))
    return pt, {"method": "poi_weighted_clamped", "poi_count": len(inside_pois)}


# --------------------------------------------------------------------------- planar graph: faces, merge, split


def _seg_intersection(a, b, c, d, eps=1e-11):
    """Segment intersection between AB and CD; returns (x, y, t_ab, t_cd) or None."""
    x1, y1 = a
    x2, y2 = b
    x3, y3 = c
    x4, y4 = d
    denom = (x1 - x2) * (y3 - y4) - (y1 - y2) * (x3 - x4)
    if abs(denom) < 1e-18:
        return None
    t = ((x1 - x3) * (y3 - y4) - (y1 - y3) * (x3 - x4)) / denom
    u = -((x1 - x2) * (y1 - y3) - (y1 - y2) * (x1 - x3)) / denom
    if -eps <= t <= 1.0 + eps and -eps <= u <= 1.0 + eps:
        t = max(0.0, min(1.0, t))
        u = max(0.0, min(1.0, u))
        return (x1 + t * (x2 - x1), y1 + t * (y2 - y1), t, u)
    return None


def _planarize_segments(raw_segments):
    """Split segments at every pairwise intersection so half-edge face walking is exact."""
    n = len(raw_segments)
    splits = [[] for _ in range(n)]
    for i in range(n):
        a, b = raw_segments[i]
        splits[i].append((0.0, a))
        splits[i].append((1.0, b))
    for i in range(n):
        a, b = raw_segments[i]
        for j in range(i + 1, n):
            c, d = raw_segments[j]
            hit = _seg_intersection(a, b, c, d)
            if hit is not None:
                ix, iy, t, u = hit
                pt = (round(ix, 9), round(iy, 9))
                splits[i].append((t, pt))
                splits[j].append((u, pt))
            else:
                # Collinear endpoint touching interior of the other segment
                for pt in (c, d):
                    if _point_on_segment(pt, a, b):
                        q, t, _ = project_point_to_segment(pt, a, b)
                        splits[i].append((t, (round(q[0], 9), round(q[1], 9))))
                for pt in (a, b):
                    if _point_on_segment(pt, c, d):
                        q, u, _ = project_point_to_segment(pt, c, d)
                        splits[j].append((u, (round(q[0], 9), round(q[1], 9))))

    out_segs = []
    for pts_with_t in splits:
        pts_with_t.sort(key=lambda item: item[0])
        dedup = []
        for _t, p in pts_with_t:
            pk = (round(p[0], 8), round(p[1], 8))
            if not dedup or dedup[-1] != pk:
                dedup.append(pk)
        for p1, p2 in zip(dedup, dedup[1:]):
            if p1 != p2:
                out_segs.append((p1, p2))
    return out_segs


def _faces_from_segments(segments):
    """Extract all bounded faces (as closed rings) from a planar set of segments."""
    coords = []
    index = {}

    def node_id(point):
        key = (round(float(point[0]), 8), round(float(point[1]), 8))
        if key not in index:
            index[key] = len(coords)
            coords.append(key)
        return index[key]

    adjacency = {}
    edges = set()
    for a, b in segments:
        u, v = node_id(a), node_id(b)
        if u == v:
            continue
        adjacency.setdefault(u, set()).add(v)
        adjacency.setdefault(v, set()).add(u)
        edges.add((min(u, v), max(u, v)))
    if not edges:
        return []

    def angle(u, v):
        (x1, y1), (x2, y2) = coords[u], coords[v]
        return math.atan2(y2 - y1, x2 - x1)

    order = {n: sorted(adjacency[n], key=lambda m: angle(n, m)) for n in adjacency}
    position = {n: {m: i for i, m in enumerate(order[n])} for n in adjacency}

    def step(u, v):
        neighbours = order[v]
        return (v, neighbours[(position[v][u] - 1) % len(neighbours)])

    seen = set()
    faces = []
    for u in adjacency:
        for v in adjacency[u]:
            if (u, v) in seen:
                continue
            walk = []
            current = (u, v)
            guard = 0
            while current not in seen and guard < 20000:
                seen.add(current)
                walk.append(current[0])
                current = step(*current)
                guard += 1
            if len(walk) < 3:
                continue
            ring = [coords[i] for i in walk]
            ring_closed = ring + [ring[0]]
            area = signed_area_2d(ring_closed)
            if abs(area) < 1e-12:
                continue
            faces.append({"ring": ring_closed, "area": area})
    if not faces:
        return []
    # Drop outer unbounded face(s): in clockwise half-edge walk, bounded faces have
    # negative signed area while outer envelope has positive signed area (largest abs).
    outer = max(faces, key=lambda f: abs(f["area"]))
    return [f["ring"] for f in faces if f is not outer]


def _snap_roads_segments(roads, snap_m):
    """Snap near-touching road endpoints and T-junction dangles within `snap_m` meters.

    Real-world digitized / raster-traced `.dbd` networks (e.g. `civic_roads.dbd`) often
    leave 1–15 m gaps at intersections, preventing exact `round(coord, 8)` polygonization.
    """
    lines = [list(map(tuple, r["pts"])) for r in roads if len(r.get("pts") or []) >= 2]
    if not lines or snap_m <= 0.0:
        return []
    avg_lat = sum(p[1] for l in lines for p in l) / sum(len(l) for l in lines)
    cos_lat = max(0.1, math.cos(math.radians(avg_lat)))
    deg_y = snap_m / 111320.0
    deg_x = snap_m / (111320.0 * cos_lat)

    endpoints = []
    for li, line in enumerate(lines):
        endpoints.append((li, 0, line[0]))
        endpoints.append((li, -1, line[-1]))
    parent = list(range(len(endpoints)))

    def _find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i in range(len(endpoints)):
        xi, yi = endpoints[i][2]
        for j in range(i + 1, len(endpoints)):
            xj, yj = endpoints[j][2]
            if math.hypot((xi - xj) / deg_x, (yi - yj) / deg_y) <= 1.0:
                ri, rj = _find(i), _find(j)
                if ri != rj:
                    parent[rj] = ri

    clusters = {}
    for i in range(len(endpoints)):
        clusters.setdefault(_find(i), []).append(endpoints[i])
    snapped = [list(line) for line in lines]
    for members in clusters.values():
        if len(members) < 2:
            continue
        cx = sum(m[2][0] for m in members) / len(members)
        cy = sum(m[2][1] for m in members) / len(members)
        for li, idx, _ in members:
            snapped[li][idx] = (cx, cy)

    raw_segs = [(a, b) for line in snapped for a, b in zip(line, line[1:]) if a != b]
    extra_segs = []
    for line in snapped:
        for ep in (line[0], line[-1]):
            best_d = 1.0
            best_q = None
            for a, b in raw_segs:
                if ep == a or ep == b:
                    continue
                q, _t, _ = project_point_to_segment(ep, a, b)
                d = math.hypot((ep[0] - q[0]) / deg_x, (ep[1] - q[1]) / deg_y)
                if 1e-6 < d <= best_d:
                    best_d = d
                    best_q = q
            if best_q is not None:
                extra_segs.append((ep, best_q))
    return raw_segs + extra_segs


def faces_from_roads(roads, pois=None, snap_m=0.0):
    """Blocks enclosed by the road network - one zone per bounded face.

    Tries exact planarization first (zero change on clean networks). If no closed blocks
    are found and `snap_m == 0.0`, falls back to progressive endpoint/T-junction snapping
    (15 m -> 30 m) so digitized `.dbd` / raster-traced networks still polygonize cleanly.
    """
    raw_segs = []
    for line in roads:
        pts = line["pts"]
        for a, b in zip(pts, pts[1:]):
            raw_segs.append((a, b))
    if not raw_segs:
        return []

    def _extract(segs):
        planar = _planarize_segments(segs)
        rings = _faces_from_segments(planar)
        out = []
        for ring in rings:
            cx, cy = compute_zone_centroid(ring, pois)[0]
            area_km2 = round(ring_area_km2(ring), 6)
            if area_km2 <= 1e-8:
                continue
            out.append({
                "id": len(out) + 1,
                "row": 0,
                "col": 0,
                "ring": ring,
                "cx": cx,
                "cy": cy,
                "area_km2": area_km2,
                "vertices": len(ring) - 1,
                "is_external": False,
            })
        return out

    if snap_m > 0.0:
        return _extract(_snap_roads_segments(roads, snap_m))

    zones = _extract(raw_segs)
    if zones:
        return zones

    for fallback_snap in (15.0, 30.0):
        snapped_segs = _snap_roads_segments(roads, fallback_snap)
        if snapped_segs:
            zones = _extract(snapped_segs)
            if zones:
                for z in zones:
                    z["_auto_snapped_m"] = fallback_snap
                return zones
    return []


def _shared_boundary_km(ring_a, ring_b):
    """Approximate shared boundary length in km between two closed rings."""
    ra, rb = ensure_closed(ring_a), ensure_closed(ring_b)
    # Quick bbox rejection
    ba, bb = box_of(ra), box_of(rb)
    tol = 1e-5
    if ba[2] + tol < bb[0] or bb[2] + tol < ba[0] or ba[3] + tol < bb[1] or bb[3] + tol < ba[1]:
        return 0.0
    total = 0.0
    for a1, a2 in zip(ra, ra[1:]):
        for b1, b2 in zip(rb, rb[1:]):
            # Check collinearity / overlap
            if _point_on_segment(a1, b1, b2, eps=1e-6) and _point_on_segment(a2, b1, b2, eps=1e-6):
                total += haversine_km(a1, a2)
            elif _point_on_segment(b1, a1, a2, eps=1e-6) and _point_on_segment(b2, a1, a2, eps=1e-6):
                total += haversine_km(b1, b2)
            else:
                # Partial collinear overlap
                pts_on = [p for p in (a1, a2) if _point_on_segment(p, b1, b2, eps=1e-6)]
                pts_on += [p for p in (b1, b2) if _point_on_segment(p, a1, a2, eps=1e-6)]
                if len(pts_on) >= 2:
                    # Pick furthest pair
                    dmax = 0.0
                    for i in range(len(pts_on)):
                        for j in range(i + 1, len(pts_on)):
                            dmax = max(dmax, haversine_km(pts_on[i], pts_on[j]))
                    total += dmax
    return total


def merge_rings(rings_list):
    """Merge 2+ adjacent rings by cancelling opposite directed shared edges.

    If rings share no boundary (disjoint polygons), falls back to convex hull so
    explicit user merges never fail.
    """
    norm_rings = [counter_clockwise(r) for r in rings_list]
    # Split every edge at any vertex from another ring that lies on it
    all_verts = []
    for r in norm_rings:
        for p in r[:-1]:
            all_verts.append((round(p[0], 7), round(p[1], 7)))

    directed_edges = {}
    for r in norm_rings:
        for a, b in zip(r, r[1:]):
            a = (round(a[0], 7), round(a[1], 7))
            b = (round(b[0], 7), round(b[1], 7))
            if a == b:
                continue
            # Subdivide AB at any vertex lying strictly inside AB
            mid_pts = [(0.0, a), (1.0, b)]
            for v in all_verts:
                if v != a and v != b and _point_on_segment(v, a, b, eps=1e-6):
                    _q, t, _d = project_point_to_segment(v, a, b)
                    if 1e-6 < t < 1.0 - 1e-6:
                        mid_pts.append((t, v))
            mid_pts.sort(key=lambda x: x[0])
            dedup = []
            for _t, p in mid_pts:
                if not dedup or dedup[-1] != p:
                    dedup.append(p)
            for u, v in zip(dedup, dedup[1:]):
                if u == v:
                    continue
                if directed_edges.get((v, u), 0) > 0:
                    directed_edges[(v, u)] -= 1
                    if directed_edges[(v, u)] == 0:
                        del directed_edges[(v, u)]
                else:
                    directed_edges[(u, v)] = directed_edges.get((u, v), 0) + 1

    # Walk remaining boundary edges to reconstruct outer loop
    adj = {}
    for (u, v), cnt in directed_edges.items():
        for _ in range(cnt):
            adj.setdefault(u, []).append(v)

    loops = []
    while adj:
        start = next(iter(adj))
        loop = [start]
        cur = start
        guard = 0
        while cur in adj and adj[cur] and guard < 10000:
            nxt = adj[cur].pop()
            if not adj[cur]:
                del adj[cur]
            loop.append(nxt)
            cur = nxt
            guard += 1
            if cur == start:
                break
        if len(loop) >= 4 and loop[0] == loop[-1]:
            loops.append(loop)

    if len(loops) == 1:
        return loops[0]
    if len(loops) > 1:
        # Outer boundary is the loop with largest absolute area
        best = max(loops, key=lambda lp: abs(signed_area_2d(lp)))
        if abs(signed_area_2d(best)) > sum(abs(signed_area_2d(r)) for r in norm_rings) * 0.55:
            return best
    # Disjoint fallback: Andrew's monotone chain convex hull
    pts = sorted(set(all_verts))
    if len(pts) < 3:
        return norm_rings[0]

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower, upper = [], []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    hull = lower[:-1] + upper[:-1]
    return hull + [hull[0]]


def split_ring_by_polyline(ring, cut_pts, extend_ends=True):
    """Split a polygon ring along a 2+ point polyline, returning list of child rings."""
    r = ensure_closed(ring)
    pts = [(float(p[0]), float(p[1])) for p in cut_pts]
    if len(pts) < 2:
        return [r]
    if extend_ends:
        bx0, by0, bx1, by1 = box_of(r)
        span = math.hypot(bx1 - bx0, by1 - by0) + 1e-4
        # Extend first and last ray slightly beyond bbox if endpoints lie near/inside ring
        d0x, d0y = pts[0][0] - pts[1][0], pts[0][1] - pts[1][1]
        l0 = math.hypot(d0x, d0y)
        if l0 > 1e-12:
            pts[0] = (pts[0][0] + d0x / l0 * span * 0.25, pts[0][1] + d0y / l0 * span * 0.25)
        d1x, d1y = pts[-1][0] - pts[-2][0], pts[-1][1] - pts[-2][1]
        l1 = math.hypot(d1x, d1y)
        if l1 > 1e-12:
            pts[-1] = (pts[-1][0] + d1x / l1 * span * 0.25, pts[-1][1] + d1y / l1 * span * 0.25)

    segs = list(zip(r, r[1:])) + list(zip(pts, pts[1:]))
    planar = _planarize_segments(segs)
    faces = _faces_from_segments(planar)
    # Keep only sub-faces whose pole lies inside the original ring
    parent_area = ring_area_km2(r)
    children = []
    for f in faces:
        a = ring_area_km2(f)
        if a < parent_area * 1e-4:
            continue
        pole = pole_of_inaccessibility(f)
        if point_in_ring(pole, r):
            children.append(f)
    return children if len(children) >= 2 else [r]


def merge_slivers(zones, min_area_km2, pois=None):
    """Auto-merge zones smaller than min_area_km2 into their longest-shared-edge neighbor."""
    if not min_area_km2 or min_area_km2 <= 0 or len(zones) <= 1:
        return zones, 0
    zones = list(zones)
    merges = 0
    guard = 0
    while len(zones) > 1 and guard < 500:
        guard += 1
        smallest_idx = min(range(len(zones)), key=lambda i: zones[i]["area_km2"])
        if zones[smallest_idx]["area_km2"] >= min_area_km2:
            break
        sliver = zones[smallest_idx]
        # Prefer neighbor with longest shared boundary
        best_j = None
        best_shared = 0.0
        for j, other in enumerate(zones):
            if j == smallest_idx:
                continue
            sb = _shared_boundary_km(sliver["ring"], other["ring"])
            if sb > best_shared:
                best_shared = sb
                best_j = j
        if best_j is None:
            # Isolated sliver: pick nearest centroid
            best_j = min(
                (j for j in range(len(zones)) if j != smallest_idx),
                key=lambda j: haversine_km((sliver["cx"], sliver["cy"]), (zones[j]["cx"], zones[j]["cy"])),
            )
        partner = zones[best_j]
        merged_ring = merge_rings([partner["ring"], sliver["ring"]])
        cx, cy = compute_zone_centroid(merged_ring, pois)[0]
        merged_zone = {
            "id": partner["id"],
            "row": partner.get("row", 0),
            "col": partner.get("col", 0),
            "ring": merged_ring,
            "cx": cx,
            "cy": cy,
            "area_km2": round(ring_area_km2(merged_ring), 6),
            "vertices": len(merged_ring) - 1,
            "is_external": False,
        }
        hi_i, lo_i = max(smallest_idx, best_j), min(smallest_idx, best_j)
        zones.pop(hi_i)
        zones.pop(lo_i)
        zones.append(merged_zone)
        merges += 1
    for i, z in enumerate(zones, start=1):
        z["id"] = i
    return zones, merges


def subdivide_oversized(zones, max_area_km2, interior_roads=None, pois=None):
    """Subdivide zones larger than max_area_km2 via interior roads or orthogonal bisection."""
    if not max_area_km2 or max_area_km2 <= 0:
        return zones, 0
    queue = list(zones)
    done = []
    splits = 0
    while queue:
        z = queue.pop(0)
        if z["area_km2"] <= max_area_km2 or splits >= 128:
            done.append(z)
            continue
        r = z["ring"]
        bx0, by0, bx1, by1 = box_of(r)
        children = []
        # 1. Try splitting using an interior secondary/collector road crossing this zone
        if interior_roads:
            for rd in interior_roads:
                pts = rd["pts"]
                rb = box_of(pts)
                if rb[2] < bx0 or rb[0] > bx1 or rb[3] < by0 or rb[1] > by1:
                    continue
                if any(point_in_ring(p, r) for p in pts):
                    cand = split_ring_by_polyline(r, pts, extend_ends=True)
                    if len(cand) >= 2 and all(ring_area_km2(c) >= z["area_km2"] * 0.08 for c in cand):
                        children = cand
                        break
        # 2. Orthogonal bisection along the longer bbox axis
        if len(children) < 2:
            lat0 = (by0 + by1) / 2.0
            span_x_km = (bx1 - bx0) * 111.320 * math.cos(math.radians(lat0))
            span_y_km = (by1 - by0) * 110.574
            if span_x_km >= span_y_km:
                mx = (bx0 + bx1) / 2.0
                cut = [(mx, by0), (mx, by1)]
            else:
                my = (by0 + by1) / 2.0
                cut = [(bx0, my), (bx1, my)]
            children = split_ring_by_polyline(r, cut, extend_ends=True)

        if len(children) < 2:
            done.append(z)
            continue
        splits += 1
        for cr in children:
            cx, cy = compute_zone_centroid(cr, pois)[0]
            queue.append({
                "id": 0,
                "row": 0,
                "col": 0,
                "ring": cr,
                "cx": cx,
                "cy": cy,
                "area_km2": round(ring_area_km2(cr), 6),
                "vertices": len(cr) - 1,
                "is_external": False,
            })
    for i, z in enumerate(done, start=1):
        z["id"] = i
    return done, splits


# --------------------------------------------------------------------------- data loaders


def prop_of(props, *names, default=None):
    lowered = {str(k).lower(): v for k, v in (props or {}).items()}
    for name in names:
        value = lowered.get(name.lower())
        if value not in (None, ""):
            return value
    return default


def geojson_lines(data):
    if data.get("type") == "FeatureCollection":
        features = data.get("features") or []
    elif data.get("type") == "Feature":
        features = [data]
    else:
        features = []
    out = []
    for feature in features:
        geom = feature.get("geometry") or {}
        gtype = geom.get("type")
        coords = geom.get("coordinates") or []
        if gtype == "LineString":
            parts = [coords]
        elif gtype == "MultiLineString":
            parts = coords
        elif gtype == "Polygon":
            parts = [coords[0]] if coords else []
        elif gtype == "MultiPolygon":
            parts = [poly[0] for poly in coords if poly]
        else:
            parts = []
        for part in parts:
            pts = [(float(p[0]), float(p[1])) for p in part if p and len(p) >= 2]
            if len(pts) >= 2:
                out.append({"pts": pts, "props": feature.get("properties") or {}})
    return out


def load_roads(path):
    if os.path.isdir(path) or str(path).lower().endswith((".sqlite", ".db", ".sqlite3")):
        bundle = _load_network_bundle(path)
        return [
            {
                "id": lk.link_id,
                "rid": idx + 1,
                "pts": [(float(p[0]), float(p[1])) for p in lk.points],
                "klass": lk.raw_klass,
                "lanes": lk.lanes,
                "volume": 0.0,
                "capacity": lk.capacity,
                "speed": lk.speed_kmh,
                "one_way": lk.one_way,
            }
            for idx, lk in enumerate(bundle.links)
        ]
    with open(path, "r", encoding="utf-8-sig") as fh:
        data = json.load(fh)
    lines = []
    if isinstance(data, dict) and data.get("type") in ("FeatureCollection", "Feature"):
        for item in geojson_lines(data):
            props = item["props"]
            lines.append({
                "id": prop_of(props, "id", "link_id", default=len(lines) + 1),
                "rid": len(lines) + 1,
                "pts": item["pts"],
                "klass": str(prop_of(props, "klass", "class", "road_class", default="Road")),
                "volume": float(prop_of(props, "volume", "flow", "vol", default=0) or 0),
                "capacity": float(prop_of(props, "capacity", "cap", default=1) or 1),
                "speed": float(prop_of(props, "speed", default=40) or 40),
            })
        return lines
    if isinstance(data, dict) and ("records" in data or "roads_data" in data):
        items = data.get("records") if "records" in data else data.get("roads_data")
        for idx, rec in enumerate(items or []):
            raw_pts = rec.get("points") or rec.get("pts") or []
            pts = [(float(p[0]), float(p[1])) for p in raw_pts if p and len(p) >= 2]
            if len(pts) < 2:
                continue
            lines.append({
                "id": prop_of(rec, "id", "ID", "link_id", "RID", default=idx + 1),
                "rid": idx + 1,
                "pts": pts,
                "klass": str(prop_of(rec, "klass", "class", "CLASS", "road_class", default="Road")),
                "volume": float(prop_of(rec, "volume", "flow", "FLOW", "vol", default=0) or 0),
                "capacity": prop_of(rec, "capacity", "cap", "CAP", default=None),
                "speed": prop_of(rec, "speed", "SPEED", default=None),
                "one_way": prop_of(rec, "one_way", "oneway", "dir", default=None),
            })
        return lines
    if "polylines" in data:
        for i, pts in enumerate(data["polylines"]):
            lines.append({"id": i + 1, "rid": i + 1, "pts": [(float(x), float(y)) for x, y in pts],
                          "klass": "Road", "volume": 0.0, "capacity": 1.0, "speed": 40})
        return lines
    nodes = data.get("nodes", {})
    for link in data.get("links", []):
        pts = []
        u, v = link.get("from"), link.get("to")
        if u in nodes:
            pts.append(tuple(nodes[u]))
        elif str(u) in nodes:
            pts.append(tuple(nodes[str(u)]))
        for p in link.get("via", []):
            pts.append(tuple(p))
        if v in nodes:
            pts.append(tuple(nodes[v]))
        elif str(v) in nodes:
            pts.append(tuple(nodes[str(v)]))
        lines.append({
            "id": link.get("id", len(lines) + 1),
            "rid": len(lines) + 1,
            "pts": pts,
            "klass": str(link.get("klass") or link.get("class") or "Road"),
            "volume": float(link.get("volume", 0) or 0),
            "capacity": float(link.get("capacity", 1) or 1),
            "speed": float(link.get("speed", 40) or 40),
        })
    return lines


def zones_from_geojson(path, pois=None):
    with open(path, "r", encoding="utf-8-sig") as fh:
        data = json.load(fh)
    if isinstance(data, dict) and data.get("type") == "FeatureCollection":
        features = data.get("features", [])
    elif isinstance(data, dict) and data.get("type") == "Feature":
        features = [data]
    elif isinstance(data, list):
        features = []
        for item in data:
            if isinstance(item, dict) and item.get("type") == "Feature":
                features.append(item)
            elif isinstance(item, dict) and "ring" in item:
                features.append({
                    "type": "Feature",
                    "properties": {k: v for k, v in item.items() if k != "ring"},
                    "geometry": {"type": "Polygon", "coordinates": [item["ring"]]},
                })
            else:
                features.append({"type": "Feature", "properties": {}, "geometry": {"type": "Polygon", "coordinates": item}})
    else:
        features = []
    zones = []
    for feature in features:
        geom = feature.get("geometry") or {}
        gtype = geom.get("type")
        if gtype == "Polygon":
            rings = [geom.get("coordinates") or []]
        elif gtype == "MultiPolygon":
            rings = geom.get("coordinates") or []
        else:
            continue
        for coords in rings:
            if not coords:
                continue
            ring = ensure_closed([(float(x), float(y)) for x, y in coords[0]])
            if len(ring) < 4:
                continue
            props = feature.get("properties") or {}
            cx, cy = compute_zone_centroid(ring, pois)[0]
            ztype = str(prop_of(props, "zone_type", "type", "land_use", default="internal")).strip().lower()
            is_ext = ztype in ("external", "external_station", "ext")
            raw_id = prop_of(props, "zone_id", "id", default=len(zones) + 1)
            try:
                zid = int(raw_id)
            except (TypeError, ValueError):
                zid = len(zones) + 1
            zones.append({
                "id": zid,
                "row": 0,
                "col": 0,
                "ring": ring,
                "cx": cx,
                "cy": cy,
                "area_km2": round(ring_area_km2(ring), 6),
                "vertices": len(ring) - 1,
                "is_external": is_ext,
                "name": str(props.get("name") or props.get("Name") or props.get("NAME") or f"zone {zid}"),
            })
    return zones


def grid_zones(west, south, east, north, rows, cols, gap=0.0, pois=None):
    dx = (east - west) / cols
    dy = (north - south) / rows
    gx, gy = dx * max(0.0, min(0.4, gap)) / 2.0, dy * max(0.0, min(0.4, gap)) / 2.0
    zones = []
    for r in range(rows):
        for c in range(cols):
            x0, x1 = west + c * dx + gx, west + (c + 1) * dx - gx
            y0, y1 = south + r * dy + gy, south + (r + 1) * dy - gy
            ring = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
            cx, cy = compute_zone_centroid(ring, pois)[0] if pois else ((x0 + x1) / 2.0, (y0 + y1) / 2.0)
            zones.append({
                "id": r * cols + c + 1,
                "row": r + 1,
                "col": c + 1,
                "ring": ring,
                "cx": cx,
                "cy": cy,
                "area_km2": round(ring_area_km2(ring), 6),
                "vertices": 4,
                "is_external": False,
            })
    return zones


def as_number(value, fallback=0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(fallback)


# --------------------------------------------------------------------------- connectors & external TAZ


DEFAULT_SKELETON_CLASSES = (
    "expressway", "freeway", "motorway", "highway",
    "arterial", "primary", "trunk", "bridge",
    "water", "river", "rail", "railway",
    "快速", "高速", "主干", "桥梁", "水系", "铁路",
)
MINOR_INTERIOR_CLASSES = (
    "collector", "secondary", "local", "branch",
    "residential", "tertiary", "street",
    "次干", "支路", "街巷",
)


def load_barriers(path):
    """Load physical barrier geometries (rivers, railways, closed corridors) from GeoJSON."""
    if not path:
        return []
    with open(path, "r", encoding="utf-8-sig") as fh:
        data = json.load(fh)
    feats = []
    if isinstance(data, dict) and data.get("type") == "FeatureCollection":
        feats = data.get("features") or []
    elif isinstance(data, dict) and data.get("type") == "Feature":
        feats = [data]
    barriers = []
    for feat in feats:
        geom = (feat or {}).get("geometry") or {}
        gt = geom.get("type")
        coords = geom.get("coordinates") or []
        if gt == "Polygon" and coords:
            ring = ensure_closed([(float(p[0]), float(p[1])) for p in coords[0]])
            if len(ring) >= 4:
                barriers.append({"is_poly": True, "pts": ring})
        elif gt == "MultiPolygon":
            for poly in coords:
                if poly:
                    ring = ensure_closed([(float(p[0]), float(p[1])) for p in poly[0]])
                    if len(ring) >= 4:
                        barriers.append({"is_poly": True, "pts": ring})
        elif gt == "LineString" and len(coords) >= 2:
            barriers.append({"is_poly": False, "pts": [(float(p[0]), float(p[1])) for p in coords]})
        elif gt == "MultiLineString":
            for part in coords:
                if len(part) >= 2:
                    barriers.append({"is_poly": False, "pts": [(float(p[0]), float(p[1])) for p in part]})
    return barriers


def _point_in_any_barrier(pt, barriers):
    for bar in barriers or ():
        if bar["is_poly"] and point_in_ring(pt, bar["pts"]):
            return True
    return False


def _segment_crosses_barriers(a, b, barriers):
    if not barriers:
        return False
    mid = ((a[0] + b[0]) * 0.5, (a[1] + b[1]) * 0.5)
    for bar in barriers:
        pts = bar["pts"]
        if bar["is_poly"]:
            if point_in_ring(mid, pts) or point_in_ring(a, pts) or point_in_ring(b, pts):
                return True
        for p1, p2 in zip(pts, pts[1:]):
            if _seg_intersection(a, b, p1, p2, eps=1e-12) is not None:
                return True
    return False


def _class_matches(klass, class_list):
    if not class_list:
        return False
    kl = str(klass or "").strip().lower()
    for token in class_list:
        t = str(token or "").strip().lower()
        if t and (t == kl or t in kl):
            return True
    return False


def classify_boundary_roads_with_scorer(roads, scorer):
    """Score every road edge using learned logistic regression and split into (boundary_roads, interior_roads)."""
    model = (scorer or {}).get("edge_boundary_classifier")
    if not model or not roads:
        return roads, []
    deg = _road_vertex_degrees(roads)
    all_x = [p[0] for rd in roads for p in rd["pts"]]
    all_y = [p[1] for rd in roads for p in rd["pts"]]
    min_x, max_x = min(all_x), max(all_x)
    min_y, max_y = min(all_y), max(all_y)
    span_x = max(max_x - min_x, 1e-9)
    span_y = max(max_y - min_y, 1e-9)
    thresh = float(model.get("threshold", 0.5))

    cut_roads, int_roads = [], []
    for rd in roads:
        pts = rd["pts"]
        u_key = (round(pts[0][0], 6), round(pts[0][1], 6))
        v_key = (round(pts[-1][0], 6), round(pts[-1][1], 6))
        mx = 0.5 * (pts[0][0] + pts[-1][0])
        my = 0.5 * (pts[0][1] + pts[-1][1])
        dist_ratio = min(
            (mx - min_x) / span_x, (max_x - mx) / span_x,
            (my - min_y) / span_y, (max_y - my) / span_y,
        )
        len_km = _schema_polyline_length_m(pts) / 1000.0
        feat = extract_edge_feature(
            rd.get("klass"),
            rd.get("lanes"),
            rd.get("speed"),
            rd.get("capacity"),
            len_km,
            float(deg.get(u_key, 2)),
            float(deg.get(v_key, 2)),
            dist_ratio,
        )
        prob = _logistic_prob(feat, model, expected_features=EDGE_FEATURE_NAMES)
        if prob >= thresh:
            cut_roads.append(rd)
        else:
            int_roads.append(rd)
    return cut_roads, int_roads


def _road_vertex_degrees(roads):
    deg = {}
    for rd in roads:
        pts = rd["pts"]
        for a, b in zip(pts, pts[1:]):
            ka = (round(a[0], 6), round(a[1], 6))
            kb = (round(b[0], 6), round(b[1], 6))
            if ka != kb:
                deg.setdefault(ka, set()).add(kb)
                deg.setdefault(kb, set()).add(ka)
    return {k: len(v) for k, v in deg.items()}


def select_compliant_connectors(zone, roads, k=2, avoid_classes=DEFAULT_AVOID_CLASSES, barriers=None, scorer=None):
    """Select k=1..4 connectors from a zone centroid to road mid-links, avoiding expressways, junctions & barriers.

    AR-16 fixes:
    1. External gateway zones attach directly to the nearest perimeter road portal endpoint (never skipping
       gateway arterials/expressways to jump >1 km onto interior local streets).
    2. Internal zones enforce distinct nearest-road-vertex dispersion (`snap_node_key`) so k=2..4 connectors
       never collapse onto the exact same corner node when mounted onto explicit-topology road networks.
    """
    k = max(1, min(4, int(k or 2)))
    origin = (zone["cx"], zone["cy"])
    ring = zone.get("ring")
    is_ext = bool(zone.get("is_external"))

    # External gateway zones: connect directly to nearest perimeter road portal endpoint
    if is_ext:
        ext_cands = []
        for rd in roads:
            pts = rd["pts"]
            if len(pts) < 2:
                continue
            for ep in (pts[0], pts[-1]):
                if _segment_crosses_barriers(origin, ep, barriers):
                    continue
                d_km = haversine_km(origin, ep)
                kr = _klass_rank(rd.get("klass"))
                ext_cands.append({
                    "d_km": d_km,
                    "kr": kr,
                    "len_km": round(d_km, 4),
                    "target": (round(ep[0], 9), round(ep[1], 9)),
                    "snap_key": (round(ep[0], 6), round(ep[1], 6)),
                    "link_id": rd.get("id"),
                    "link_rid": rd.get("rid", 0),
                    "link_klass": rd.get("klass", "Road"),
                    "angle": math.atan2(ep[1] - origin[1], ep[0] - origin[0]),
                    "avoided_fallback": False,
                    "mid_link": False,
                })
        if ext_cands:
            min_d = min(c["d_km"] for c in ext_cands)
            # Among near-tied gateway endpoints (within +50m / 1.05x), prefer higher-class portal road
            ext_cands.sort(key=lambda c: (0 if c["d_km"] <= max(min_d * 1.05, min_d + 0.05) else 1, -c["kr"] if c["d_km"] <= max(min_d * 1.05, min_d + 0.05) else 0, c["d_km"]))
            chosen_ext = []
            used_keys = set()
            for cand in ext_cands:
                if len(chosen_ext) >= k:
                    break
                if cand["snap_key"] in used_keys:
                    continue
                used_keys.add(cand["snap_key"])
                chosen_ext.append(cand)
            return chosen_ext

    preferred = []
    fallback = []
    node_model = (scorer or {}).get("connector_node_scorer")
    deg_map = _road_vertex_degrees(roads) if node_model else None
    vtx_ranks = None
    vtx_non_avoided: dict[tuple[float, float], bool] = {}
    for r_item in roads:
        rpts = r_item["pts"]
        if len(rpts) < 2:
            continue
        r_is_avoid = _class_matches(r_item.get("klass"), avoid_classes)
        rkr = _klass_rank(r_item.get("klass"))
        for end_pt in (rpts[0], rpts[-1]):
            ek = (round(end_pt[0], 6), round(end_pt[1], 6))
            if not r_is_avoid:
                vtx_non_avoided[ek] = True
            else:
                vtx_non_avoided.setdefault(ek, False)
            if node_model:
                if vtx_ranks is None:
                    vtx_ranks = {}
                vtx_ranks.setdefault(ek, []).append(rkr)

    for rd in roads:
        pts = rd["pts"]
        if len(pts) < 2:
            continue
        is_avoided = _class_matches(rd.get("klass"), avoid_classes)
        # Find best mid-link projection along this road (clamped to t in [0.2, 0.8] to avoid junctions!)
        best_pt = None
        best_d = float("inf")
        for a, b in zip(pts, pts[1:]):
            q, t, _ = project_point_to_segment(origin, a, b)
            t_mid = max(0.2, min(0.8, t))
            mid_pt = (a[0] + t_mid * (b[0] - a[0]), a[1] + t_mid * (b[1] - a[1]))
            if _segment_crosses_barriers(origin, mid_pt, barriers):
                continue
            d_km = haversine_km(origin, mid_pt)
            if d_km < best_d:
                best_d = d_km
                best_pt = mid_pt
        if best_pt is None:
            continue
        # Record nearest endpoint of this road so explicit-topology snapping never collapses k connectors to 1 node
        ep0, ep1 = pts[0], pts[-1]
        d0 = haversine_km(best_pt, ep0)
        d1 = haversine_km(best_pt, ep1)
        snap_ep = ep0 if d0 <= d1 else ep1
        alt_ep = ep1 if d0 <= d1 else ep0
        snap_key = (round(snap_ep[0], 6), round(snap_ep[1], 6))
        alt_key = (round(alt_ep[0], 6), round(alt_ep[1], 6))
        # Avoid snapping internal connector onto an expressway-only vertex if the other endpoint is compliant
        if not is_avoided and not vtx_non_avoided.get(snap_key, True) and vtx_non_avoided.get(alt_key, True):
            snap_ep, snap_key = alt_ep, alt_key

        is_minor = _class_matches(rd.get("klass"), MINOR_INTERIOR_CLASSES)
        in_or_on_ring = (not ring) or (_signed_dist_to_ring(best_pt, ring) >= -1.5e-4)
        inside_bonus = 0.65 if (ring and in_or_on_ring) else (0.85 if is_minor else 1.0)
        score = best_d * inside_bonus + (0.0 if in_or_on_ring else 0.8)
        if node_model is not None:
            u_key = (round(pts[0][0], 6), round(pts[0][1], 6))
            v_key = (round(pts[-1][0], 6), round(pts[-1][1], 6))
            u_deg = deg_map.get(u_key, 2)
            v_deg = deg_map.get(v_key, 2)
            inc_ranks = (vtx_ranks.get(u_key, []) + vtx_ranks.get(v_key, [])) if vtx_ranks else None
            nfeat = extract_midlink_node_feature(
                rd.get("klass"), u_deg, v_deg, best_d, incident_ranks=inc_ranks
            )
            prob = _logistic_prob(
                nfeat,
                node_model,
                hard_shield_idx=4,
                hard_penalty=float(node_model.get("expressway_hard_penalty", -100.0)),
                expected_features=NODE_FEATURE_NAMES,
            )
            # Lower score is better: combine learned probability, distance, and strict zone-boundary containment
            score = -prob * 2.0 + best_d * 0.6 + (0.0 if in_or_on_ring else 0.9)
        angle = math.atan2(best_pt[1] - origin[1], best_pt[0] - origin[0])
        entry = {
            "score": score,
            "len_km": round(best_d, 4),
            "target": (round(best_pt[0], 9), round(best_pt[1], 9)),
            "snap_key": snap_key,
            "alt_key": alt_key,
            "alt_target": (
                round(0.75 * alt_ep[0] + 0.25 * snap_ep[0], 9),
                round(0.75 * alt_ep[1] + 0.25 * snap_ep[1], 9),
            ),
            "link_id": rd.get("id"),
            "link_rid": rd.get("rid", 0),
            "link_klass": rd.get("klass", "Road"),
            "angle": angle,
            "avoided_fallback": is_avoided,
            "mid_link": True,
        }
        if is_avoided:
            fallback.append(entry)
        else:
            preferred.append(entry)

    pool = sorted(preferred, key=lambda e: e["score"])
    if len(pool) < k:
        pool.extend(sorted(fallback, key=lambda e: e["score"]))

    chosen = []
    used_snap_keys = set()
    min_angle_sep = math.radians(55.0)
    # Pass 1: distinct link_id + distinct snap_key + angular dispersion >= 55 deg
    for cand in pool:
        if len(chosen) >= k:
            break
        if any(str(c["link_id"]) == str(cand["link_id"]) for c in chosen):
            continue
        if cand["snap_key"] in used_snap_keys:
            continue
        if chosen and len(pool) > k:
            ang_ok = all(
                abs((cand["angle"] - c["angle"] + math.pi) % (2 * math.pi) - math.pi) >= min_angle_sep
                for c in chosen
            )
            if not ang_ok:
                continue
        chosen.append(cand)
        used_snap_keys.add(cand["snap_key"])
    # Pass 2: distinct link_id + distinct snap_key (relax angular filter)
    if len(chosen) < k:
        for cand in pool:
            if len(chosen) >= k:
                break
            if any(str(c["link_id"]) == str(cand["link_id"]) for c in chosen):
                continue
            if cand["snap_key"] in used_snap_keys:
                # If this link's opposite endpoint is unused and compliant, shift mid-link bias toward alt_ep
                if cand["alt_key"] not in used_snap_keys and not _segment_crosses_barriers(origin, cand["alt_target"], barriers):
                    shifted = dict(cand)
                    shifted["target"] = cand["alt_target"]
                    shifted["snap_key"] = cand["alt_key"]
                    shifted["len_km"] = round(haversine_km(origin, shifted["target"]), 4)
                    chosen.append(shifted)
                    used_snap_keys.add(shifted["snap_key"])
                continue
            chosen.append(cand)
            used_snap_keys.add(cand["snap_key"])
    # Pass 3: last-resort fill by distinct link_id only
    if len(chosen) < k:
        for cand in pool:
            if len(chosen) >= k:
                break
            if any(str(c["link_id"]) == str(cand["link_id"]) for c in chosen):
                continue
            chosen.append(cand)
    return chosen


def build_external_taz(internal_zones, roads, study_bbox):
    """Detect boundary gateway road stubs and create External TAZ zones outside the perimeter."""
    if not roads or not internal_zones:
        return [], []
    west, south, east, north = study_bbox
    lat0 = (south + north) / 2.0
    dx_deg = max(east - west, 1e-4)
    dy_deg = max(north - south, 1e-4)
    margin_x, margin_y = dx_deg * 0.04, dy_deg * 0.04
    deg = _road_vertex_degrees(roads)

    gateways = []
    for rd in roads:
        pts = rd["pts"]
        if len(pts) < 2:
            continue
        for end_idx, prev_idx in ((0, 1), (-1, -2)):
            pt = pts[end_idx]
            prev = pts[prev_idx]
            key = (round(pt[0], 6), round(pt[1], 6))
            on_edge = (
                pt[0] <= west + margin_x or pt[0] >= east - margin_x
                or pt[1] <= south + margin_y or pt[1] >= north - margin_y
            )
            if deg.get(key, 0) == 1 and on_edge:
                tx, ty = pt[0] - prev[0], pt[1] - prev[1]
                norm = math.hypot(tx, ty) or 1.0
                gateways.append({
                    "pt": pt,
                    "dir": (tx / norm, ty / norm),
                    "link_id": rd.get("id"),
                    "link_rid": rd.get("rid", 0),
                    "link_klass": rd.get("klass", "Road"),
                })

    # If no degree-1 stubs exist (purely closed perimeter), take cardinal mid-edge arterial portals on W/E/S/N
    if not gateways:
        all_endpts = []
        for rd in roads:
            for pt in (rd["pts"][0], rd["pts"][-1]):
                all_endpts.append((pt, rd))
        cx0, cy0 = (west + east) / 2.0, (south + north) / 2.0
        for label, side_filter, mid_dist, out_dir in (
            ("W", lambda p: p[0] <= west + margin_x, lambda p: abs(p[1] - cy0), (-1.0, 0.0)),
            ("E", lambda p: p[0] >= east - margin_x, lambda p: abs(p[1] - cy0), (1.0, 0.0)),
            ("S", lambda p: p[1] <= south + margin_y, lambda p: abs(p[0] - cx0), (0.0, -1.0)),
            ("N", lambda p: p[1] >= north - margin_y, lambda p: abs(p[0] - cx0), (0.0, 1.0)),
        ):
            cands = [(pt, rd) for pt, rd in all_endpts if side_filter(pt)]
            if not cands:
                continue
            # Prefer arterial portals near the side's midpoint (avoiding corners)
            art_cands = [(pt, rd) for pt, rd in cands if _class_matches(rd.get("klass"), ("arterial", "primary", "主干"))]
            pool = art_cands or cands
            pt, rd = min(pool, key=lambda item: mid_dist(item[0]))
            gateways.append({
                "pt": pt,
                "dir": out_dir,
                "link_id": rd.get("id"),
                "link_rid": rd.get("rid", 0),
                "link_klass": rd.get("klass", "Road"),
            })

    # Cluster nearby gateways (within 0.15 km)
    clustered = []
    for gw in gateways:
        if any(haversine_km(gw["pt"], c["pt"]) < 0.15 for c in clustered):
            continue
        clustered.append(gw)

    ext_zones = []
    ext_conns = []
    next_id = max((z["id"] for z in internal_zones), default=0) + 1
    push_deg = max(min(dx_deg, dy_deg) * 0.06, 0.001)
    pad = push_deg * 0.35
    for gw in clustered:
        gx, gy = gw["pt"]
        ux, uy = gw["dir"]
        ex = round(gx + ux * push_deg, 9)
        ey = round(gy + uy * push_deg, 9)
        ring = [
            (ex - pad, ey - pad), (ex + pad, ey - pad),
            (ex + pad, ey + pad), (ex - pad, ey + pad), (ex - pad, ey - pad),
        ]
        zid = next_id
        next_id += 1
        ext_zones.append({
            "id": zid,
            "row": 0,
            "col": 0,
            "ring": ring,
            "cx": ex,
            "cy": ey,
            "area_km2": round(ring_area_km2(ring), 6),
            "vertices": 4,
            "is_external": True,
            "name": f"EXT_{zid}",
        })
        ext_conns.append({
            "zone_id": zid,
            "from": [ex, ey],
            "to": [round(gx, 9), round(gy, 9)],
            "link_id": gw["link_id"],
            "link_rid": gw["link_rid"],
            "link_klass": gw["link_klass"],
            "len_km": round(haversine_km((ex, ey), (gx, gy)), 4),
            "is_external": True,
            "mid_link": False,
            "avoided_fallback": False,
        })
    return ext_zones, ext_conns


# --------------------------------------------------------------------------- emit & edit


def emit_taz_bundle(stem, zones, roads, connectors_data, meta_extra):
    """Write all shapefiles atomically and persist full editable state to <stem>.json."""
    # zones
    shapes = []
    for z in zones:
        ring = clockwise(z["ring"])
        shapes.append({"parts": [ring], "box": box_of(ring)})
    fields = [
        ("ZONE", "N", 6, 0), ("ROW", "N", 3, 0), ("COL", "N", 3, 0),
        ("AREA_KM2", "N", 10, 4), ("CX", "N", 12, 6), ("CY", "N", 12, 6),
        ("VERTS", "N", 4, 0), ("IS_EXT", "N", 2, 0),
    ]
    records = [{
        "ZONE": z["id"], "ROW": z.get("row", 0), "COL": z.get("col", 0),
        "AREA_KM2": z["area_km2"], "CX": z["cx"], "CY": z["cy"],
        "VERTS": int(z.get("vertices") or max(0, len(z["ring"]) - 1)),
        "IS_EXT": 1 if z.get("is_external") else 0,
    } for z in zones]
    zone_files = write_layer(stem + "_zones.shp", 5, shapes, fields, records)

    # centroids
    pt_shapes = [{"x": z["cx"], "y": z["cy"]} for z in zones]
    pt_fields = [("ZONE", "N", 6, 0), ("X", "N", 12, 6), ("Y", "N", 12, 6), ("IS_EXT", "N", 2, 0)]
    pt_records = [{"ZONE": z["id"], "X": z["cx"], "Y": z["cy"], "IS_EXT": 1 if z.get("is_external") else 0}
                  for z in zones]
    centroid_files = write_layer(stem + "_centroids.shp", 1, pt_shapes, pt_fields, pt_records)

    # connectors
    connector_files = []
    degenerate_nudged = 0
    if connectors_data:
        road_pts_by_id = {str(r["id"]): r["pts"] for r in (roads or []) if len(r.get("pts") or []) >= 2}
        conn_shapes = []
        conn_rows = []
        min_seg_span = 2.5e-5  # ~2.8 m in degrees; prevents TransCAD ImportShapefile silently dropping zero-length lines (AR-11)
        for c in connectors_data:
            p_from = (float(c["from"][0]), float(c["from"][1]))
            p_to = (float(c["to"][0]), float(c["to"][1]))
            if math.hypot(p_to[0] - p_from[0], p_to[1] - p_from[1]) < min_seg_span:
                # Nudge shapefile endpoint along the attached road tangent (preserving logical len_km & topology)
                dx, dy = 1.0, 0.0
                rpts = road_pts_by_id.get(str(c.get("link_id") or ""))
                if rpts:
                    best_seg_d = float("inf")
                    for sa, sb in zip(rpts, rpts[1:]):
                        q, _t, d2 = project_point_to_segment(p_from, sa, sb)
                        if d2 < best_seg_d and math.hypot(sb[0] - sa[0], sb[1] - sa[1]) > 1e-12:
                            best_seg_d = d2
                            sl = math.hypot(sb[0] - sa[0], sb[1] - sa[1])
                            dx, dy = (sb[0] - sa[0]) / sl, (sb[1] - sa[1]) / sl
                p_to = (round(p_from[0] + dx * min_seg_span, 9), round(p_from[1] + dy * min_seg_span, 9))
                degenerate_nudged += 1
            conn_shapes.append({"parts": [[p_from, p_to]], "box": box_of([p_from, p_to])})
            conn_rows.append({
                "ZONE": c["zone_id"],
                "LINK": as_number(c.get("link_id"), c.get("link_rid", 0)),
                "LINKTXT": str(c.get("link_id") or "")[:24],
                "LEN_KM": c["len_km"],
                "IS_EXT": 1 if c.get("is_external") else 0,
            })
        conn_fields = [
            ("ZONE", "N", 6, 0), ("LINK", "N", 8, 0), ("LINKTXT", "C", 24, 0),
            ("LEN_KM", "N", 8, 4), ("IS_EXT", "N", 2, 0),
        ]
        connector_files = write_layer(stem + "_connectors.shp", 3, conn_shapes, conn_fields, conn_rows)

    # roads
    road_files = []
    if roads:
        road_shapes, road_rows = [], []
        for line in roads:
            pts = line["pts"]
            if len(pts) < 2:
                continue
            road_shapes.append({"parts": [pts], "box": box_of(pts)})
            road_rows.append({
                "RID": len(road_rows) + 1,
                "RIDTXT": str(line["id"])[:24],
                "LEN_KM": line_length_km(pts),
                "CLASS": str(line.get("klass") or "")[:20],
            })
        if road_shapes:
            road_fields = [("RID", "N", 8, 0), ("RIDTXT", "C", 24, 0), ("LEN_KM", "N", 10, 4), ("CLASS", "C", 20, 0)]
            road_files = write_layer(stem + "_roads.shp", 3, road_shapes, road_fields, road_rows)

    xs = [p[0] for z in zones for p in z["ring"]]
    ys = [p[1] for z in zones for p in z["ring"]]
    bbox = {"west": min(xs), "south": min(ys), "east": max(xs), "north": max(ys)}
    internal_cnt = sum(1 for z in zones if not z.get("is_external"))
    external_cnt = len(zones) - internal_cnt
    connector_stats = {
        "total": len(connectors_data),
        "internal": sum(1 for c in connectors_data if not c.get("is_external")),
        "external": sum(1 for c in connectors_data if c.get("is_external")),
        "mid_link_count": sum(1 for c in connectors_data if c.get("mid_link")),
        "avoided_fallback_count": sum(1 for c in connectors_data if c.get("avoided_fallback")),
        "degenerate_nudged_count": degenerate_nudged,
    }

    summary = {
        "ok": True,
        **meta_extra,
        "bbox": bbox,
        "zones": len(zones),
        "internal_zones": internal_cnt,
        "external_zones": external_cnt,
        "centroids": len(zones),
        "connectors": len(connectors_data),
        "connector_stats": connector_stats,
        "files": {
            "zones": zone_files,
            "centroids": centroid_files,
            "connectors": connector_files,
            "roads": road_files,
        },
        "state_json": os.path.abspath(stem + ".json"),
        "zones_data": [
            {
                "id": z["id"],
                "cx": z["cx"],
                "cy": z["cy"],
                "area_km2": z["area_km2"],
                "is_external": bool(z.get("is_external")),
                "ring": [[round(p[0], 9), round(p[1], 9)] for p in z["ring"]],
            }
            for z in zones
        ],
        "connectors_data": connectors_data,
        "roads_data": [
            {
                "id": r["id"],
                "rid": r.get("rid", idx + 1),
                "klass": r.get("klass", "Road"),
                "capacity": r.get("capacity"),
                "speed": r.get("speed"),
                "one_way": r.get("one_way"),
                "pts": [[round(p[0], 9), round(p[1], 9)] for p in r["pts"]],
            }
            for idx, r in enumerate(roads or [])
        ],
    }
    os.makedirs(os.path.dirname(os.path.abspath(stem)) or ".", exist_ok=True)
    with open(stem + ".json", "w", encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=2)
    return summary


def build_connectors_for_zones(zones, roads, connectors_k=2, avoid_classes=DEFAULT_AVOID_CLASSES, barriers=None, scorer=None):
    conns = []
    if not roads:
        return conns
    for z in zones:
        is_ext = bool(z.get("is_external"))
        k_use = 1 if is_ext else connectors_k
        hits = select_compliant_connectors(z, roads, k=k_use, avoid_classes=avoid_classes, barriers=barriers, scorer=scorer)
        for h in hits:
            conns.append({
                "zone_id": z["id"],
                "from": [z["cx"], z["cy"]],
                "to": list(h["target"]),
                "link_id": h["link_id"],
                "link_rid": h["link_rid"],
                "link_klass": h["link_klass"],
                "len_km": h["len_km"],
                "is_external": is_ext,
                "mid_link": h["mid_link"],
                "avoided_fallback": h["avoided_fallback"],
            })
    return conns


def run_edit(args):
    """Execute incremental TAZ edits: merge | split | rewire_connector."""
    if not args.taz_json or not os.path.exists(args.taz_json):
        raise ValueError(f"taz state JSON not found: {args.taz_json}")
    with open(args.taz_json, "r", encoding="utf-8-sig") as fh:
        state = json.load(fh)
    zones = [
        {
            "id": int(z["id"]),
            "row": 0,
            "col": 0,
            "cx": float(z["cx"]),
            "cy": float(z["cy"]),
            "area_km2": float(z["area_km2"]),
            "is_external": bool(z.get("is_external")),
            "ring": ensure_closed(z["ring"]),
            "vertices": len(z["ring"]) - 1,
        }
        for z in (state.get("zones_data") or [])
    ]
    if not zones:
        raise ValueError("taz state JSON has no zones_data; regenerate TAZ with make_taz.py first")
    roads = [
        {
            "id": r["id"],
            "rid": r.get("rid", idx + 1),
            "klass": r.get("klass", "Road"),
            "capacity": r.get("capacity"),
            "speed": r.get("speed"),
            "one_way": r.get("one_way"),
            "pts": [(float(p[0]), float(p[1])) for p in r["pts"]],
        }
        for idx, r in enumerate(state.get("roads_data") or [])
    ]
    if args.roads and not roads:
        roads = load_roads(args.roads)
    connectors = list(state.get("connectors_data") or [])
    pois = load_poi_weights(args.poi_weights) if args.poi_weights else None
    barriers = load_barriers(getattr(args, "barriers", None))
    avoid_classes = [c.strip() for c in args.avoid_classes.split(",") if c.strip()] if args.avoid_classes else list(DEFAULT_AVOID_CLASSES)
    k = max(1, min(4, int(args.connectors_k or state.get("connectors_k") or 2)))
    action = args.edit.strip().lower()
    edit_report = {"action": action}

    if action == "merge":
        if not args.zone_ids:
            raise ValueError("--edit merge requires --zone-ids (e.g. '1,2')")
        wanted = [int(x.strip()) for x in str(args.zone_ids).split(",") if x.strip()]
        if len(wanted) < 2:
            raise ValueError("--zone-ids must list at least two zone IDs to merge")
        targets = [z for z in zones if z["id"] in wanted]
        if len(targets) < 2:
            raise ValueError(f"could not find all requested zone_ids {wanted} in {[z['id'] for z in zones]}")
        merged_ring = merge_rings([z["ring"] for z in targets])
        cx, cy = compute_zone_centroid(merged_ring, pois)[0]
        keep_id = min(wanted)
        new_zone = {
            "id": keep_id,
            "row": 0,
            "col": 0,
            "ring": merged_ring,
            "cx": cx,
            "cy": cy,
            "area_km2": round(ring_area_km2(merged_ring), 6),
            "vertices": len(merged_ring) - 1,
            "is_external": False,
        }
        zones = [z for z in zones if z["id"] not in wanted] + [new_zone]
        zones.sort(key=lambda z: z["id"])
        connectors = [c for c in connectors if int(c["zone_id"]) not in wanted]
        if roads:
            connectors.extend(build_connectors_for_zones([new_zone], roads, connectors_k=k, avoid_classes=avoid_classes, barriers=barriers))
        edit_report.update({"merged_ids": wanted, "resulting_zone_id": keep_id, "new_area_km2": new_zone["area_km2"]})

    elif action == "split":
        if args.zone_id is None or not args.split_line:
            raise ValueError("--edit split requires --zone-id and --split-line 'lon1,lat1;lon2,lat2'")
        zid = int(args.zone_id)
        target = next((z for z in zones if z["id"] == zid), None)
        if target is None:
            raise ValueError(f"zone_id {zid} not found")
        cut_pts = []
        for seg in str(args.split_line).split(";"):
            seg = seg.strip()
            if not seg:
                continue
            parts = [float(v) for v in seg.split(",")]
            if len(parts) >= 2:
                cut_pts.append((parts[0], parts[1]))
        if len(cut_pts) < 2:
            raise ValueError("--split-line must contain at least two 'lon,lat' points separated by ';'")
        children = split_ring_by_polyline(target["ring"], cut_pts, extend_ends=True)
        if len(children) < 2:
            raise ValueError(f"split_line did not bisect zone {zid} into two polygons")
        next_id = max(z["id"] for z in zones) + 1
        new_zones = []
        for idx, cr in enumerate(children):
            nz_id = zid if idx == 0 else next_id
            if idx > 0:
                next_id += 1
            cx, cy = compute_zone_centroid(cr, pois)[0]
            new_zones.append({
                "id": nz_id,
                "row": 0,
                "col": 0,
                "ring": cr,
                "cx": cx,
                "cy": cy,
                "area_km2": round(ring_area_km2(cr), 6),
                "vertices": len(cr) - 1,
                "is_external": False,
            })
        zones = [z for z in zones if z["id"] != zid] + new_zones
        zones.sort(key=lambda z: z["id"])
        connectors = [c for c in connectors if int(c["zone_id"]) != zid]
        if roads:
            connectors.extend(build_connectors_for_zones(new_zones, roads, connectors_k=k, avoid_classes=avoid_classes, barriers=barriers))
        edit_report.update({"split_zone_id": zid, "created_zone_ids": [z["id"] for z in new_zones]})

    elif action == "rewire_connector":
        if args.zone_id is None:
            raise ValueError("--edit rewire_connector requires --zone-id")
        zid = int(args.zone_id)
        target = next((z for z in zones if z["id"] == zid), None)
        if target is None:
            raise ValueError(f"zone_id {zid} not found")
        connectors = [c for c in connectors if int(c["zone_id"]) != zid]
        new_conns = []
        if args.target_point:
            px, py = [float(v) for v in str(args.target_point).split(",")[:2]]
            link_id = args.target_link or "manual"
            link_klass = "Manual"
            if roads:
                best_rd = min(roads, key=lambda r: min(haversine_km((px, py), p) for p in r["pts"]))
                if not args.target_link:
                    link_id = best_rd["id"]
                link_klass = best_rd.get("klass", "Road")
            new_conns.append({
                "zone_id": zid,
                "from": [target["cx"], target["cy"]],
                "to": [round(px, 9), round(py, 9)],
                "link_id": link_id,
                "link_rid": 0,
                "link_klass": link_klass,
                "len_km": round(haversine_km((target["cx"], target["cy"]), (px, py)), 4),
                "is_external": bool(target.get("is_external")),
                "mid_link": True,
                "avoided_fallback": False,
            })
        elif args.target_link:
            rd = next((r for r in roads if str(r["id"]) == str(args.target_link)), None)
            if rd is None:
                raise ValueError(f"target_link {args.target_link!r} not found in roads_data")
            # Attach to mid-point of target link
            mid_idx = len(rd["pts"]) // 2
            a, b = rd["pts"][max(0, mid_idx - 1)], rd["pts"][min(len(rd["pts"]) - 1, mid_idx)]
            mx, my = (a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0
            new_conns.append({
                "zone_id": zid,
                "from": [target["cx"], target["cy"]],
                "to": [round(mx, 9), round(my, 9)],
                "link_id": rd["id"],
                "link_rid": rd.get("rid", 0),
                "link_klass": rd.get("klass", "Road"),
                "len_km": round(haversine_km((target["cx"], target["cy"]), (mx, my)), 4),
                "is_external": bool(target.get("is_external")),
                "mid_link": True,
                "avoided_fallback": False,
            })
        else:
            new_conns = build_connectors_for_zones([target], roads, connectors_k=k, avoid_classes=avoid_classes, barriers=barriers)
        connectors.extend(new_conns)
        edit_report.update({"rewired_zone_id": zid, "new_connectors": len(new_conns)})
    else:
        raise ValueError(f"unsupported --edit action {action!r}; use merge, split, or rewire_connector")

    out_path = args.out or (os.path.splitext(args.taz_json)[0] + ".shp")
    stem = os.path.splitext(out_path)[0]
    meta_extra = {
        "source_image": state.get("source_image"),
        "zone_mode": f"edited ({action})",
        "connectors_k": k,
        "edit": edit_report,
    }
    return emit_taz_bundle(stem, zones, roads, connectors, meta_extra)


# --------------------------------------------------------------------------- main build


def run(args):
    if getattr(args, "edit", None):
        return run_edit(args)

    pois = load_poi_weights(args.poi_weights) if getattr(args, "poi_weights", None) else None
    barriers = load_barriers(getattr(args, "barriers", None))
    profile = load_profile(getattr(args, "profile", None))
    scorer = load_scorer(getattr(args, "scorer", None))

    raw_bc = str(getattr(args, "boundary_classes", None) or "").strip()
    explicit_all_bc = raw_bc.lower() == "all"
    if raw_bc and not explicit_all_bc:
        boundary_classes = [c.strip() for c in raw_bc.split(",") if c.strip()]
    elif not explicit_all_bc and profile and profile.get("boundary_classes"):
        boundary_classes = list(profile["boundary_classes"])
    else:
        boundary_classes = []

    if getattr(args, "avoid_classes", None):
        avoid_classes = [c.strip() for c in str(args.avoid_classes).split(",") if c.strip()]
    elif profile and profile.get("connector_forbidden_classes"):
        avoid_classes = list(profile["connector_forbidden_classes"])
    else:
        avoid_classes = list(DEFAULT_AVOID_CLASSES)

    raw_k = getattr(args, "connectors_k", None)
    if raw_k is not None:
        connectors_k = max(1, min(4, int(raw_k)))
    elif profile and profile.get("default_connectors_k"):
        connectors_k = max(1, min(4, int(profile["default_connectors_k"])))
    else:
        connectors_k = 2

    digitised = bool(getattr(args, "zones", None))
    roads = []
    interior_roads = []
    auto_hierarchy_applied = False
    scorer_edge_applied = False
    barrier_voids_dropped = 0
    if getattr(args, "from_roads", None):
        roads = load_roads(args.from_roads)
        if scorer and not raw_bc:
            cut_roads, interior_roads = classify_boundary_roads_with_scorer(roads, scorer)
            if cut_roads:
                scorer_edge_applied = True
            else:
                cut_roads = roads
        elif boundary_classes:
            cut_roads = [r for r in roads if _class_matches(r.get("klass"), boundary_classes)]
            interior_roads = [r for r in roads if not _class_matches(r.get("klass"), boundary_classes)]
            if not cut_roads:
                raise ValueError(f"no roads matched --boundary-classes {boundary_classes}")
        elif not explicit_all_bc:
            major_roads = [r for r in roads if _class_matches(r.get("klass"), DEFAULT_SKELETON_CLASSES)]
            minor_roads = [r for r in roads if _class_matches(r.get("klass"), MINOR_INTERIOR_CLASSES)]
            if major_roads and minor_roads:
                cut_roads = major_roads
                interior_roads = minor_roads
                boundary_classes = ["Expressway", "Arterial", "Bridge"]
                auto_hierarchy_applied = True
            else:
                cut_roads = roads
        else:
            cut_roads = roads
        zones = faces_from_roads(cut_roads, pois=pois)
        if not zones:
            if auto_hierarchy_applied or scorer_edge_applied:
                zones = faces_from_roads(roads, pois=pois)
                auto_hierarchy_applied = False
                scorer_edge_applied = False
                boundary_classes = []
                interior_roads = []
        if not zones:
            raise ValueError(
                "no enclosed blocks in %s - the network needs at least one closed loop"
                % args.from_roads)
        if barriers:
            kept = []
            for z in zones:
                if _point_in_any_barrier((z["cx"], z["cy"]), barriers):
                    barrier_voids_dropped += 1
                    continue
                kept.append(z)
            for idx, z in enumerate(kept, start=1):
                z["id"] = idx
            zones = kept
        digitised = True
        xs = [p[0] for z in zones for p in z["ring"]]
        ys = [p[1] for z in zones for p in z["ring"]]
        west, south, east, north = min(xs), min(ys), max(xs), max(ys)
        source = os.path.abspath(args.from_roads)
    elif digitised:
        zones = zones_from_geojson(args.zones, pois=pois)
        if not zones:
            raise ValueError("no polygon zones found in %s" % args.zones)
        xs = [p[0] for z in zones for p in z["ring"]]
        ys = [p[1] for z in zones for p in z["ring"]]
        west, south, east, north = min(xs), min(ys), max(xs), max(ys)
        source = os.path.abspath(args.zones)
    elif args.geo:
        with open(args.geo, "r", encoding="utf-8") as fh:
            meta = json.load(fh)
        b = meta["bounds"]
        west, south, east, north = b["west"], b["south"], b["east"], b["north"]
        source = meta.get("image")
    else:
        west, south, east, north = [float(v) for v in args.bbox.split(",")]
        source = None
    if not (west < east and south < north):
        raise ValueError("bbox must be west,south,east,north with west<east and south<north")

    if not digitised:
        zones = grid_zones(west, south, east, north, args.rows, args.cols,
                           gap=float(getattr(args, "gap", 0.0) or 0.0), pois=pois)

    if args.roads and not roads:
        roads = load_roads(args.roads)
        if not interior_roads and boundary_classes:
            interior_roads = [r for r in roads if not _class_matches(r.get("klass"), boundary_classes)]

    slivers_merged = 0
    oversized_split = 0
    raw_min_area = getattr(args, "min_area_km2", None)
    if raw_min_area is not None:
        eff_min_area = float(raw_min_area)
    elif profile and profile.get("min_area_km2_merge") and getattr(args, "from_roads", None):
        eff_min_area = float(profile["min_area_km2_merge"])
    elif getattr(args, "from_roads", None):
        eff_min_area = 0.6
    else:
        eff_min_area = 0.0
    if eff_min_area > 0.0:
        zones, slivers_merged = merge_slivers(zones, eff_min_area, pois=pois)

    raw_max_area = float(getattr(args, "max_area_km2", 0.0) or 0.0)
    if raw_max_area <= 0.0 and profile and profile.get("max_area_km2_split") and getattr(args, "from_roads", None):
        raw_max_area = float(profile["max_area_km2_split"])
    if raw_max_area > 0.0:
        zones, oversized_split = subdivide_oversized(zones, raw_max_area,
                                                     interior_roads=interior_roads or roads, pois=pois)

    # Guarantee Pole of Inaccessibility / POI-weighted centroids on final rings
    centroid_methods = {}
    for z in zones:
        (cx, cy), cmeta = compute_zone_centroid(z["ring"], pois=pois)
        z["cx"], z["cy"] = cx, cy
        m = cmeta["method"]
        centroid_methods[m] = centroid_methods.get(m, 0) + 1

    connectors_data = build_connectors_for_zones(
        zones, roads, connectors_k=connectors_k, avoid_classes=avoid_classes, barriers=barriers, scorer=scorer
    )

    ext_zones, ext_conns = [], []
    want_ext = bool(getattr(args, "external_taz", False)) or bool(
        profile and profile.get("external_stations_required") and getattr(args, "from_roads", None)
    )
    if want_ext and roads:
        ext_zones, ext_conns = build_external_taz(zones, roads, (west, south, east, north))
        zones.extend(ext_zones)
        connectors_data.extend(ext_conns)

    stem = os.path.splitext(args.out)[0]
    meta_extra = {
        "source_image": source,
        "zone_mode": ("learned scorer boundary skeleton" if scorer_edge_applied
                      else "hierarchical blocks by boundary_classes" if boundary_classes
                      else "blocks enclosed by the network" if getattr(args, "from_roads", None)
                      else "digitised polygons" if digitised else "rectangular grid"),
        "profile": profile.get("profile_name") if profile else None,
        "scorer_used": bool(scorer),
        "rows": args.rows,
        "cols": args.cols,
        "gap": float(getattr(args, "gap", 0.0) or 0.0),
        "boundary_classes": boundary_classes,
        "auto_hierarchy_applied": auto_hierarchy_applied,
        "scorer_edge_applied": scorer_edge_applied,
        "barrier_voids_dropped": barrier_voids_dropped,
        "avoid_classes": avoid_classes,
        "connectors_k": connectors_k,
        "min_area_km2_applied": eff_min_area,
        "slivers_merged": slivers_merged,
        "oversized_split": oversized_split,
        "centroid_methods": centroid_methods,
        "roads_input": os.path.abspath(args.roads or getattr(args, "from_roads", None) or "")
        if (args.roads or getattr(args, "from_roads", None)) else None,
        "note": ("TAZ generated with Pole of Inaccessibility interior centroids and mid-link "
                 "compliant connectors; full editable state saved in <stem>.json for merge/split/rewire"),
    }
    return emit_taz_bundle(stem, zones, roads, connectors_data, meta_extra)



def check_taz_od_parity(
    taz_zone_ids,
    od_zone_ids,
    *,
    coverage_threshold: float = 0.90,
) -> dict:
    """Audit TAZ zone-ID set against OD zone-ID set to catch AR-15 silent mis-binding."""
    taz_set = {int(z) if isinstance(z, (int, float)) and float(z).is_integer() else str(z) for z in (taz_zone_ids or [])}
    od_set = {int(z) if isinstance(z, (int, float)) and float(z).is_integer() else str(z) for z in (od_zone_ids or [])}
    if not taz_set or not od_set:
        return {
            "ok": True,
            "taz_count": len(taz_set),
            "od_count": len(od_set),
            "matched_count": 0,
            "od_coverage": 1.0 if not od_set else 0.0,
            "taz_coverage": 1.0 if not taz_set else 0.0,
            "missing_in_taz": [],
            "extra_in_taz": [],
            "warning": None,
        }
    matched = taz_set & od_set
    missing_in_taz = sorted(od_set - taz_set, key=lambda x: (0, x) if isinstance(x, int) else (1, str(x)))
    extra_in_taz = sorted(taz_set - od_set, key=lambda x: (0, x) if isinstance(x, int) else (1, str(x)))
    od_cov = len(matched) / len(od_set)
    taz_cov = len(matched) / len(taz_set)
    ok = (od_cov >= coverage_threshold) and (taz_cov >= coverage_threshold) and (len(missing_in_taz) == 0)
    warn = None
    if not ok:
        warn = (
            f"zone_id_mismatch: TAZ has {len(taz_set)} zones vs OD has {len(od_set)} zones "
            f"(matched={len(matched)}, od_coverage={od_cov:.2%}, taz_coverage={taz_cov:.2%}, "
            f"missing_in_taz={missing_in_taz[:8]}, extra_in_taz={extra_in_taz[:8]}); "
            "consider tc_project(action='remap_od') to spatially crosswalk OD onto the new TAZ polygons"
        )
    return {
        "ok": ok,
        "taz_count": len(taz_set),
        "od_count": len(od_set),
        "matched_count": len(matched),
        "od_coverage": round(od_cov, 4),
        "taz_coverage": round(taz_cov, 4),
        "missing_in_taz": missing_in_taz,
        "extra_in_taz": extra_in_taz,
        "warning": warn,
    }


def _load_zone_polygons_any(src) -> list[dict]:
    """Load zone polygons `{id, ring, cx, cy, bbox}` from GeoJSON, TAZ state JSON, or list of dicts."""
    if isinstance(src, str):
        with open(src, "r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
    else:
        data = src

    out: list[dict] = []
    if isinstance(data, dict) and data.get("type") == "FeatureCollection":
        for idx, feat in enumerate(data.get("features") or [], start=1):
            geom = feat.get("geometry") or {}
            props = feat.get("properties") or {}
            gtype = geom.get("type")
            coords = geom.get("coordinates") or []
            ring = None
            if gtype == "Polygon" and coords:
                ring = coords[0]
            elif gtype == "MultiPolygon" and coords and coords[0]:
                # Pick largest outer ring
                rings = [poly[0] for poly in coords if poly and poly[0]]
                ring = max(rings, key=lambda r: ring_area(r)) if rings else None
            raw_id = props.get("zone_id", props.get("id", props.get("ID", props.get("TAZ_ID", idx))))
            try:
                zid = int(float(raw_id)) if float(raw_id).is_integer() else str(raw_id)
            except (TypeError, ValueError):
                zid = str(raw_id)
            if ring and len(ring) >= 3:
                cl = ensure_closed([(float(p[0]), float(p[1])) for p in ring])
                cx, cy = pole_of_inaccessibility(cl)
                out.append({"id": zid, "ring": cl, "cx": cx, "cy": cy, "bbox": box_of(cl)})
            elif gtype == "Point" and len(coords) >= 2:
                cx, cy = float(coords[0]), float(coords[1])
                out.append({"id": zid, "ring": None, "cx": cx, "cy": cy, "bbox": (cx, cy, cx, cy)})
        return out

    items = []
    if isinstance(data, dict) and isinstance(data.get("zones_data"), list):
        items = data["zones_data"]
    elif isinstance(data, list):
        items = data

    for idx, z in enumerate(items, start=1):
        raw_id = z.get("id", z.get("zone_id", idx))
        try:
            zid = int(float(raw_id)) if float(raw_id).is_integer() else str(raw_id)
        except (TypeError, ValueError):
            zid = str(raw_id)
        ring = z.get("ring")
        if ring and len(ring) >= 3:
            cl = ensure_closed([(float(p[0]), float(p[1])) for p in ring])
            cx = float(z["cx"]) if z.get("cx") is not None else pole_of_inaccessibility(cl)[0]
            cy = float(z["cy"]) if z.get("cy") is not None else pole_of_inaccessibility(cl)[1]
            out.append({"id": zid, "ring": cl, "cx": cx, "cy": cy, "bbox": box_of(cl)})
        else:
            c = z.get("centroid") or [z.get("cx", 0.0), z.get("cy", 0.0)]
            cx, cy = float(c[0]), float(c[1])
            out.append({"id": zid, "ring": None, "cx": cx, "cy": cy, "bbox": (cx, cy, cx, cy)})
    return out


def remap_od_by_overlap(
    src_zones,
    dst_zones,
    od_source,
    *,
    matrix_name: str | None = None,
    grid_res: int = 24,
    zero_diagonal: bool = False,
) -> dict:
    """Spatially crosswalk an OD matrix from `src_zones` polygons onto `dst_zones` polygons (AR-15).

    Uses deterministic 2D sub-cell area-overlap integration (works on arbitrary concave polygons with
    zero external geometry dependency) and row-normalizes overlap weights W so total trips are strictly
    conserved: `T_dst = W^T @ T_src @ W`.
    """
    import numpy as np
    from .omx import OMXFile
    from .schema import load_od

    src_list = _load_zone_polygons_any(src_zones)
    dst_list = _load_zone_polygons_any(dst_zones)
    if not src_list or not dst_list:
        raise ValueError(f"remap_od_by_overlap requires non-empty src_zones ({len(src_list)}) and dst_zones ({len(dst_list)})")

    omx = od_source if isinstance(od_source, OMXFile) else load_od(od_source, matrix_name=matrix_name)
    mname = matrix_name or omx.list_matrices()[0]
    raw_mat = np.asarray(omx.get_matrix(mname), dtype=np.float64)
    raw_zones = omx.get_lookup()
    raw_idx = {z: i for i, z in enumerate(raw_zones)}

    # Build aligned source OD matrix over src_list (and fallback any OD zone not in src_list via nearest ID)
    src_ids = [z["id"] for z in src_list]
    dst_ids = [z["id"] for z in dst_list]
    ns, nd = len(src_list), len(dst_list)
    T_src = np.zeros((ns, ns), dtype=np.float64)
    unmapped_od_zones = [z for z in raw_zones if z not in set(src_ids)]
    for i, sz_i in enumerate(src_ids):
        ri = raw_idx.get(sz_i)
        if ri is None:
            continue
        for j, sz_j in enumerate(src_ids):
            rj = raw_idx.get(sz_j)
            if rj is not None:
                T_src[i, j] = float(raw_mat[ri, rj])

    # Compute area-overlap weights W[i, k] = Area(src_i cap dst_k) / sum_k' Area(src_i cap dst_k')
    res_n = max(8, int(grid_res))
    W = np.zeros((ns, nd), dtype=np.float64)
    centroid_fallback_zones: list = []

    for i, sz in enumerate(src_list):
        sb = sz["bbox"]
        sring = sz["ring"]
        if sring is not None and (sb[2] > sb[0] + 1e-12) and (sb[3] > sb[1] + 1e-12):
            dx = (sb[2] - sb[0]) / res_n
            dy = (sb[3] - sb[1]) / res_n
            cand_dsts = [
                k for k, dz in enumerate(dst_list)
                if dz["ring"] is not None
                and not (dz["bbox"][2] < sb[0] or dz["bbox"][0] > sb[2] or dz["bbox"][3] < sb[1] or dz["bbox"][1] > sb[3])
            ]
            if cand_dsts:
                for gx in range(res_n):
                    px = sb[0] + (gx + 0.5) * dx
                    for gy in range(res_n):
                        py = sb[1] + (gy + 0.5) * dy
                        if not point_in_ring((px, py), sring):
                            continue
                        for k in cand_dsts:
                            db = dst_list[k]["bbox"]
                            if db[0] <= px <= db[2] and db[1] <= py <= db[3] and point_in_ring((px, py), dst_list[k]["ring"]):
                                W[i, k] += 1.0
                                break
        row_sum = float(W[i].sum())
        if row_sum > 0.0:
            W[i] /= row_sum
        else:
            # Fallback: assign to dst zone containing src centroid, or nearest dst centroid
            sc = (sz["cx"], sz["cy"])
            hit_k = next((k for k, dz in enumerate(dst_list) if dz["ring"] is not None and point_in_ring(sc, dz["ring"])), None)
            if hit_k is None:
                hit_k = min(range(nd), key=lambda k: (dst_list[k]["cx"] - sc[0]) ** 2 + (dst_list[k]["cy"] - sc[1]) ** 2)
            W[i, hit_k] = 1.0
            centroid_fallback_zones.append(sz["id"])

    T_dst = W.T @ T_src @ W
    intrazonal_absorbed = float(np.trace(T_dst))
    if zero_diagonal:
        np.fill_diagonal(T_dst, 0.0)

    out_omx = OMXFile(shape=(nd, nd))
    out_omx.add_matrix(mname, T_dst)
    out_omx.add_lookup("zone_id", dst_ids)

    src_total = float(T_src.sum())
    dst_total = float(T_dst.sum())
    return {
        "ok": True,
        "omx": out_omx,
        "matrix_name": mname,
        "src_zones": len(src_ids),
        "dst_zones": len(dst_ids),
        "src_total_trips": round(src_total, 4),
        "dst_total_trips": round(dst_total, 4),
        "intrazonal_absorbed_trips": round(intrazonal_absorbed, 4),
        "conservation_error": round(abs(dst_total - (src_total - intrazonal_absorbed if zero_diagonal else src_total)), 6),
        "unmapped_od_zones": unmapped_od_zones,
        "centroid_fallback_zones": centroid_fallback_zones,
        "nonzero_overlap_pairs": int(np.count_nonzero(W > 1e-9)),
    }


def make_taz_namespace(**kwargs) -> SimpleNamespace:
    """Build a complete namespace with sensible defaults for in-process `run_taz()` execution."""
    defaults = {
        "bbox": None,
        "zones": None,
        "geo": None,
        "rows": 4,
        "cols": 4,
        "roads": None,
        "from_roads": None,
        "boundary_classes": None,
        "barriers": None,
        "profile": None,
        "scorer": None,
        "min_area_km2": None,
        "max_area_km2": 0.0,
        "poi_weights": None,
        "connectors_k": None,
        "avoid_classes": "",
        "external_taz": False,
        "gap": 0.0,
        "edit": None,
        "taz_json": None,
        "zone_ids": None,
        "zone_id": None,
        "split_line": None,
        "target_point": None,
        "target_link": None,
        "out": None,
    }
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


def run_taz(compact: bool = True, **kwargs) -> dict:
    """Pure in-process TAZ generation / incremental edit entry point (zero subprocess, zero print, zero SystemExit)."""
    ns = make_taz_namespace(**kwargs)
    if not ns.edit:
        if not ns.out:
            raise ValueError("out is required")
        if not ns.bbox and not ns.geo and not ns.zones and not ns.from_roads:
            raise ValueError("give zones, from_roads, bbox, or geo")
    report = run(ns)
    if compact:
        return {k: v for k, v in report.items() if k not in ("zones_data", "roads_data", "connectors_data")}
    return report
