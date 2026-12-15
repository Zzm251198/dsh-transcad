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

NO_DATA = (0.0, 0.0, 0.0, 0.0)
DEFAULT_AVOID_CLASSES = (
    "expressway", "freeway", "highway", "motorway", "interstate",
    "快速路", "高速", "高速公路",
)


# --------------------------------------------------------------------------- dbf / shp


def _dbf_bytes(fields, records):
    """dBASE III table with 20 reserved header bytes required by TransCAD."""
    rows = []
    for rec in records:
        raw = b""
        for name, kind, width, dec in fields:
            value = rec.get(name, "")
            if kind == "N":
                text = ("%.*f" % (dec, float(value))) if dec else str(int(round(float(value or 0))))
                raw += text.encode("ascii", "replace").rjust(width)[:width]
            else:
                raw += str(value).encode("gbk", "replace").ljust(width)[:width]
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
    from _staging import atomic_write_files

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
    lon1, lat1 = a
    lon2, lat2 = b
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
    """Local metric projection + shoelace formula."""
    r = ensure_closed(ring)
    if len(r) < 4:
        return 0.0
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


def faces_from_roads(roads, pois=None):
    """Blocks enclosed by the road network - one zone per bounded face."""
    raw_segs = []
    for line in roads:
        pts = line["pts"]
        for a, b in zip(pts, pts[1:]):
            raw_segs.append((a, b))
    if not raw_segs:
        return []
    planar = _planarize_segments(raw_segs)
    rings = _faces_from_segments(planar)
    zones = []
    for ring in rings:
        cx, cy = compute_zone_centroid(ring, pois)[0]
        area_km2 = round(ring_area_km2(ring), 6)
        if area_km2 <= 1e-8:
            continue
        zones.append({
            "id": len(zones) + 1,
            "row": 0,
            "col": 0,
            "ring": ring,
            "cx": cx,
            "cy": cy,
            "area_km2": area_km2,
            "vertices": len(ring) - 1,
            "is_external": False,
        })
    return zones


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


def _klass_rank(klass):
    k = str(klass or "").strip().lower()
    if any(t in k for t in ("expressway", "freeway", "motorway", "highway", "快速", "高速")):
        return 4.0
    if any(t in k for t in ("arterial", "primary", "trunk", "bridge", "主干", "桥梁")):
        return 3.0
    if any(t in k for t in ("collector", "secondary", "次干")):
        return 2.0
    return 1.0


def load_profile(name_or_path):
    """Load a scene profile JSON by bare name (profiles/<name>.json) or file path."""
    if not name_or_path:
        return None
    raw = str(name_or_path).strip()
    if os.path.isfile(raw):
        path = raw
    else:
        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        cand = os.path.join(repo_root, "profiles", raw if raw.endswith(".json") else f"{raw}.json")
        if not os.path.isfile(cand):
            raise SystemExit(f"profile not found: {raw} (checked {cand})")
        path = cand
    with open(path, "r", encoding="utf-8-sig") as fh:
        return json.load(fh)


def load_scorer(path):
    if not path:
        return None
    raw = str(path).strip()
    if not os.path.isfile(raw):
        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        cand = os.path.join(repo_root, raw)
        if os.path.isfile(cand):
            raw = cand
        else:
            raise SystemExit(f"scorer file not found: {path}")
    with open(raw, "r", encoding="utf-8-sig") as fh:
        return json.load(fh)


def _logistic_prob(vec, model, hard_shield_idx=None, hard_penalty=-100.0):
    mean = model["mean"]
    std = model["std"]
    w = model["weights"]
    z = float(model["bias"])
    for xi, mi, si, wi in zip(vec, mean, std, w):
        z += ((float(xi) - float(mi)) / (float(si) if abs(float(si)) > 1e-8 else 1.0)) * float(wi)
    if hard_shield_idx is not None and float(vec[hard_shield_idx]) >= 0.5:
        z += float(hard_penalty)
    z = max(-35.0, min(35.0, z))
    return 1.0 / (1.0 + math.exp(-z))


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
        kr = _klass_rank(rd.get("klass"))
        lanes = float(rd.get("lanes") or (6.0 if kr >= 4 else 4.0 if kr >= 3 else 2.0))
        sp = float(rd.get("speed") or (80.0 if kr >= 4 else 50.0 if kr >= 3 else 35.0 if kr >= 2 else 25.0))
        cap = float(rd.get("capacity") or (5200.0 if kr >= 4 else 2600.0 if kr >= 3 else 1400.0 if kr >= 2 else 900.0))
        len_km = line_length_km(pts)
        feat = [kr, lanes, sp, cap, len_km, float(deg.get(u_key, 2)), float(deg.get(v_key, 2)), max(0.0, dist_ratio)]
        prob = _logistic_prob(feat, model)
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
    """Select k=1..4 connectors from a zone centroid to road mid-links, avoiding expressways, junctions & barriers."""
    k = max(1, min(4, int(k or 2)))
    origin = (zone["cx"], zone["cy"])
    ring = zone.get("ring")
    preferred = []
    fallback = []
    node_model = (scorer or {}).get("connector_node_scorer")
    deg_map = _road_vertex_degrees(roads) if node_model else None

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
        is_minor = _class_matches(rd.get("klass"), MINOR_INTERIOR_CLASSES)
        inside_bonus = 0.65 if (ring and point_in_ring(best_pt, ring)) else (0.85 if is_minor else 1.0)
        score = best_d * inside_bonus
        if node_model is not None:
            kr = _klass_rank(rd.get("klass"))
            u_deg = deg_map.get((round(pts[0][0], 6), round(pts[0][1], 6)), 2)
            v_deg = deg_map.get((round(pts[-1][0], 6), round(pts[-1][1], 6)), 2)
            on_exp = 1.0 if kr >= 4.0 else 0.0
            nfeat = [kr, kr, 0.5 * (u_deg + v_deg), best_d, on_exp]
            prob = _logistic_prob(nfeat, node_model, hard_shield_idx=4,
                                  hard_penalty=float(node_model.get("expressway_hard_penalty", -100.0)))
            # Lower score is better: combine negative learned probability with distance tie-breaker
            score = -prob * 2.0 + best_d * 0.5
        angle = math.atan2(best_pt[1] - origin[1], best_pt[0] - origin[0])
        entry = {
            "score": score,
            "len_km": round(best_d, 4),
            "target": (round(best_pt[0], 9), round(best_pt[1], 9)),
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
    min_angle_sep = math.radians(35.0)
    for cand in pool:
        if len(chosen) >= k:
            break
        if any(str(c["link_id"]) == str(cand["link_id"]) for c in chosen):
            continue
        if chosen and len(pool) > k:
            ang_ok = all(
                abs((cand["angle"] - c["angle"] + math.pi) % (2 * math.pi) - math.pi) >= min_angle_sep
                for c in chosen
            )
            if not ang_ok:
                continue
        chosen.append(cand)
    # Fill remaining if angular filter was too strict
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
    if connectors_data:
        conn_shapes = []
        conn_rows = []
        for c in connectors_data:
            p_from = tuple(c["from"])
            p_to = tuple(c["to"])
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
        raise SystemExit(f"taz state JSON not found: {args.taz_json}")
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
        raise SystemExit("taz state JSON has no zones_data; regenerate TAZ with make_taz.py first")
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
            raise SystemExit("--edit merge requires --zone-ids (e.g. '1,2')")
        wanted = [int(x.strip()) for x in str(args.zone_ids).split(",") if x.strip()]
        if len(wanted) < 2:
            raise SystemExit("--zone-ids must list at least two zone IDs to merge")
        targets = [z for z in zones if z["id"] in wanted]
        if len(targets) < 2:
            raise SystemExit(f"could not find all requested zone_ids {wanted} in {[z['id'] for z in zones]}")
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
            raise SystemExit("--edit split requires --zone-id and --split-line 'lon1,lat1;lon2,lat2'")
        zid = int(args.zone_id)
        target = next((z for z in zones if z["id"] == zid), None)
        if target is None:
            raise SystemExit(f"zone_id {zid} not found")
        cut_pts = []
        for seg in str(args.split_line).split(";"):
            seg = seg.strip()
            if not seg:
                continue
            parts = [float(v) for v in seg.split(",")]
            if len(parts) >= 2:
                cut_pts.append((parts[0], parts[1]))
        if len(cut_pts) < 2:
            raise SystemExit("--split-line must contain at least two 'lon,lat' points separated by ';'")
        children = split_ring_by_polyline(target["ring"], cut_pts, extend_ends=True)
        if len(children) < 2:
            raise SystemExit(f"split_line did not bisect zone {zid} into two polygons")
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
            raise SystemExit("--edit rewire_connector requires --zone-id")
        zid = int(args.zone_id)
        target = next((z for z in zones if z["id"] == zid), None)
        if target is None:
            raise SystemExit(f"zone_id {zid} not found")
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
                raise SystemExit(f"target_link {args.target_link!r} not found in roads_data")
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
        raise SystemExit(f"unsupported --edit action {action!r}; use merge, split, or rewire_connector")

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
                raise SystemExit(f"no roads matched --boundary-classes {boundary_classes}")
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
            raise SystemExit(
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
            raise SystemExit("no polygon zones found in %s" % args.zones)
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
        raise SystemExit("bbox must be west,south,east,north with west<east and south<north")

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


def main(argv=None):
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Compile hierarchical TAZ zones, interior centroids and compliant connectors")
    ap.add_argument("--bbox", help="west,south,east,north")
    ap.add_argument("--zones", help="GeoJSON polygons to use as zone boundaries instead of a grid")
    ap.add_argument("--geo", help="mosaic JSON from fetch_tiles.py (uses its bounds)")
    ap.add_argument("--rows", type=int, default=4)
    ap.add_argument("--cols", type=int, default=4)
    ap.add_argument("--roads", help="road network JSON (links/via or polylines or GeoJSON)")
    ap.add_argument("--from-roads", dest="from_roads",
                    help="cut one zone per block enclosed by this road network")
    ap.add_argument("--boundary-classes", dest="boundary_classes",
                    help="comma-separated road/barrier classes used to form TAZ boundaries "
                         "(e.g. 'Expressway,Arterial,Water,Rail', or 'all'); auto-hierarchical when omitted")
    ap.add_argument("--barriers", dest="barriers",
                    help="GeoJSON of physical barriers (rivers, railways) to exclude void faces and forbid crossing connectors")
    ap.add_argument("--profile", dest="profile",
                    help="scene density profile name (cbd_high_density|urban_mixed|suburban_newtown|river_barrier_corridor) or JSON path")
    ap.add_argument("--scorer", dest="scorer",
                    help="learned edge/connector scorer JSON (e.g. profiles/learned_scorers.json)")
    ap.add_argument("--min-area-km2", dest="min_area_km2", type=float, default=None,
                    help="auto-merge sliver zones smaller than this area (km2); default 0.6 in --from-roads mode (0 disables)")
    ap.add_argument("--max-area-km2", dest="max_area_km2", type=float, default=0.0,
                    help="auto-subdivide oversized zones larger than this area (km2)")
    ap.add_argument("--poi-weights", dest="poi_weights",
                    help="JSON/GeoJSON of POI or building points with weights to pull centroids inside zones")
    ap.add_argument("--connectors-k", "--connectors-per-zone", dest="connectors_k", type=int, default=None,
                    help="number of compliant centroid connectors per internal zone (1..4); default 2")
    ap.add_argument("--avoid-classes", dest="avoid_classes", default="",
                    help="comma-separated road classes to avoid for connectors (default: expressway/highway/freeway)")
    ap.add_argument("--external-taz", dest="external_taz", action="store_true",
                    help="generate External TAZ zones at study-area perimeter road gateways")
    ap.add_argument("--gap", type=float, default=0.0)
    # Interactive incremental edits
    ap.add_argument("--edit", choices=["merge", "split", "rewire_connector"],
                    help="incremental edit primitive on an existing <stem>.json TAZ bundle")
    ap.add_argument("--taz-json", dest="taz_json", help="existing <stem>.json state file for --edit")
    ap.add_argument("--zone-ids", dest="zone_ids", help="comma-separated zone IDs for --edit merge")
    ap.add_argument("--zone-id", dest="zone_id", type=int, help="target zone ID for --edit split / rewire_connector")
    ap.add_argument("--split-line", dest="split_line", help="cut polyline 'lon1,lat1;lon2,lat2' for --edit split")
    ap.add_argument("--target-point", dest="target_point", help="'lon,lat' attachment point for --edit rewire_connector")
    ap.add_argument("--target-link", dest="target_link", help="link id for --edit rewire_connector")
    ap.add_argument("--out", help="output .shp stem (required except when --edit overwrites --taz-json)")
    args = ap.parse_args(argv)

    if not args.edit:
        if not args.out:
            raise SystemExit("--out is required")
        if not args.bbox and not args.geo and not args.zones and not args.from_roads:
            raise SystemExit("give --zones, --from-roads, --bbox, or --geo")

    report = run(args)
    # Keep stdout compact for MCP tool consumption (full geometry lives in <stem>.json)
    compact = {k: v for k, v in report.items() if k not in ("zones_data", "roads_data", "connectors_data")}
    print(json.dumps(compact, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
