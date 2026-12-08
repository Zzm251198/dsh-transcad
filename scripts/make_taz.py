#!/usr/bin/env python
"""Compile traffic analysis zones (TAZ), centroids and centroid connectors to shapefiles.

Why a script instead of drawing in the desktop UI: TransCAD's automation surface has no
CreateLine/CreatePoint/CreatePolygon and CreateMap needs a native Scope, so the only way to
produce new geometry from code is to write it as a geographic file and let the plugin import
it. This build stays inside that constraint on purpose.

Geometry formats written here (all ESRI shapefile, byte layouts measured against files this
TransCAD build accepts):
  * polygon  type 5, one part per zone
  * point    type 1
  * polyline type 3

Usage
  python scripts/make_taz.py --bbox 114.225,22.700,114.270,22.740 --rows 4 --cols 4 ^
      --roads _sandbox/roads.json --out _sandbox/taz/longgang_taz.shp

Outputs next to --out: <stem>_zones.shp, <stem>_centroids.shp, <stem>_connectors.shp (plus
.shx/.dbf/.cpg each) and <stem>.json summarising what was produced.
"""

import argparse
import json
import math
import os
import struct
import sys

NO_DATA = (0.0, 0.0, 0.0, 0.0)


# --------------------------------------------------------------------------- dbf / shp


def _dbf_bytes(fields, records):
    """dBASE III table. The 20 reserved bytes are load bearing: writing 17 shifts every
    field descriptor by three bytes and TransCAD answers a bare 'returned an error. (0)'."""
    rows = []
    for rec in records:
        raw = b""
        for name, kind, width, dec in fields:
            value = rec.get(name, "")
            if kind == "N":
                text = ("%.*f" % (dec, float(value))) if dec else str(int(round(float(value or 0))))
                raw += text.encode("ascii", "replace").rjust(width)[:width]
            else:
                raw += str(value).encode("ascii", "replace").ljust(width)[:width]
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
    """shapes: list of dicts - point {x,y}, polyline/polygon {parts:[[(x,y)..]..]}"""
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
    for box, rec in records:
        content_bytes = len(rec)
        words = content_bytes // 2
        body += struct.pack(">2i", 1, words) + rec
        index += struct.pack(">2i", offset, words)
        offset += 4 + content_bytes
    return head + body, index


def _cpg_bytes():
    return b"UTF-8"


def write_layer(path, shape_type, shapes, fields, records):
    shp = path
    stem, _ = os.path.splitext(shp)
    os.makedirs(os.path.dirname(os.path.abspath(shp)) or ".", exist_ok=True)
    body, index = _shp_bytes(shape_type, shapes)
    with open(shp, "wb") as fh:
        fh.write(body)
    with open(stem + ".shx", "wb") as fh:
        fh.write(struct.pack(">i", 9994) + b"\0" * 20 + struct.pack(">i", (100 + len(index)) // 2))
        fh.write(struct.pack("<2i", 1000, shape_type) + struct.pack("<4d", *NO_DATA))
        fh.write(index)
    with open(stem + ".dbf", "wb") as fh:
        fh.write(_dbf_bytes(fields, records))
    with open(stem + ".cpg", "wb") as fh:
        fh.write(_cpg_bytes())
    return sorted(os.path.abspath(stem + ext) for ext in (".shp", ".shx", ".dbf", ".cpg"))


# --------------------------------------------------------------------------- geometry


def haversine_km(a, b):
    lon1, lat1 = a
    lon2, lat2 = b
    r = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def zones_from_geojson(path):
    """Zones the user actually drew: polygons become zones, their centroid the centroid.

    The grid is a stand-in; real TAZ boundaries come from a plan or a digitised boundary. Accepts a
    FeatureCollection, a single Feature, or a bare list of polygons, in lon/lat.
    """
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if isinstance(data, dict) and data.get("type") == "FeatureCollection":
        features = data.get("features", [])
    elif isinstance(data, dict) and data.get("type") == "Feature":
        features = [data]
    elif isinstance(data, list):
        features = [{"type": "Feature", "properties": {}, "geometry": {"type": "Polygon", "coordinates": c}}
                    for c in data]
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
            ring = [(float(x), float(y)) for x, y in coords[0]]
            if len(ring) >= 2 and ring[0] != ring[-1]:
                ring.append(ring[0])
            if len(ring) < 4:
                continue
            props = feature.get("properties") or {}
            box = box_of(ring)
            zones.append({
                "id": len(zones) + 1,
                "row": 0,
                "col": 0,
                "ring": ring,
                "cx": round((box[0] + box[2]) / 2.0, 9),
                "cy": round((box[1] + box[3]) / 2.0, 9),
                "area_km2": round(ring_area_km2(ring), 6),
                "name": str(props.get("name") or props.get("Name") or props.get("NAME") or f"zone {len(zones) + 1}"),
            })
    return zones


def ring_area_km2(ring):
    """Spherical-excess-free area: project to a local metre grid and use the shoelace formula."""
    lat0 = sum(p[1] for p in ring) / len(ring)
    kx = 111.320 * math.cos(math.radians(lat0))
    ky = 110.574
    pts = [((p[0]) * kx, (p[1]) * ky) for p in ring]
    area = 0.0
    for i in range(len(pts) - 1):
        area += pts[i][0] * pts[i + 1][1] - pts[i + 1][0] * pts[i][1]
    return abs(area) / 2.0


def grid_zones(west, south, east, north, rows, cols, gap=0.0):
    """Rectangular grid of zones.

    ``gap`` insets every cell by that fraction of the cell size, so neighbouring cells do
    not share an edge. It is a drafting choice, not a workaround: the 12-of-16 records that
    used to arrive came from ring winding (see ``clockwise``), not from shared edges, and a
    counter-clockwise gapless grid merely hid that behind the engine's overlap merge.
    """
    dx = (east - west) / cols
    dy = (north - south) / rows
    gx, gy = dx * max(0.0, min(0.4, gap)) / 2.0, dy * max(0.0, min(0.4, gap)) / 2.0
    zones = []
    for r in range(rows):
        for c in range(cols):
            x0, x1 = west + c * dx + gx, west + (c + 1) * dx - gx
            y0, y1 = south + r * dy + gy, south + (r + 1) * dy - gy
            ring = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
            zone = {
                "id": r * cols + c + 1,
                "row": r + 1,
                "col": c + 1,
                "ring": ring,
                "cx": (x0 + x1) / 2.0,
                "cy": (y0 + y1) / 2.0,
                "area_km2": haversine_km((x0, y0), (x1, y0)) * haversine_km((x0, y0), (x0, y1)),
            }
            zones.append(zone)
    return zones


def line_length_km(pts):
    total = 0.0
    for i in range(1, len(pts)):
        total += haversine_km(pts[i - 1], pts[i])
    return round(total, 4)


def clockwise(ring):
    """Return ``ring`` wound clockwise, as ESRI requires for an outer ring.

    Measured on TransCAD 6.0 build 6030: a counter-clockwise outer ring makes
    ImportShapefile log "Detected inside-out topology for area(s) ..." and then treat the
    ring as a hole. With the cells sharing edges the overlap merges rescue 12 of 16
    records; with a gap the whole layer imports as 0 records and a 0-byte .pts table.
    """
    area = 0.0
    for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
        area += x1 * y2 - x2 * y1
    return list(reversed(ring)) if area > 0 else list(ring)


def box_of(ring):
    xs = [p[0] for p in ring]
    ys = [p[1] for p in ring]
    return (min(xs), min(ys), max(xs), max(ys))


def load_roads(path):
    """Accepts either {"links":[{from,to,via,...}], "nodes":{...}} or {"polylines":[[[lon,lat]..]]}"""
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    lines = []
    if "polylines" in data:
        for i, pts in enumerate(data["polylines"]):
            lines.append({"id": i + 1, "pts": [(float(x), float(y)) for x, y in pts],
                          "klass": "Road", "volume": 0.0, "capacity": 1.0, "speed": 40})
        return lines
    nodes = data.get("nodes", {})
    for link in data.get("links", []):
        pts = []
        if link.get("from") in nodes:
            pts.append(tuple(nodes[link["from"]]))
        for p in link.get("via", []):
            pts.append(tuple(p))
        if link.get("to") in nodes:
            pts.append(tuple(nodes[link["to"]]))
        lines.append({"id": link.get("id", len(lines) + 1), "pts": pts,
                      "klass": link.get("klass", "Road"), "volume": float(link.get("volume", 0) or 0),
                      "capacity": float(link.get("capacity", 1) or 1), "speed": float(link.get("speed", 40) or 40)})
    return lines


def nearest_vertex(lines, point):
    best = None
    for line in lines:
        for idx, v in enumerate(line["pts"]):
            d = haversine_km(point, v)
            if best is None or d < best[0]:
                best = (d, v, line["id"], idx)
    return best


# --------------------------------------------------------------------------- build


def run(args):
    digitised = bool(getattr(args, "zones", None))
    if digitised:
        zones = zones_from_geojson(args.zones)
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
                           gap=float(getattr(args, "gap", 0.0) or 0.0))
    stem = os.path.splitext(args.out)[0]

    # zones: polygon, one ring per zone
    shapes = []
    for z in zones:
        ring = clockwise(z["ring"])
        shapes.append({"parts": [ring], "box": box_of(ring)})
    fields = [("ZONE", "N", 6, 0), ("ROW", "N", 3, 0), ("COL", "N", 3, 0),
              ("AREA_KM2", "N", 10, 4), ("CX", "N", 12, 6), ("CY", "N", 12, 6)]
    records = [{"ZONE": z["id"], "ROW": z["row"], "COL": z["col"], "AREA_KM2": z["area_km2"],
                "CX": z["cx"], "CY": z["cy"]} for z in zones]
    zone_files = write_layer(stem + "_zones.shp", 5, shapes, fields, records)

    # centroids: points
    pt_shapes = [{"x": z["cx"], "y": z["cy"]} for z in zones]
    pt_fields = [("ZONE", "N", 6, 0), ("X", "N", 12, 6), ("Y", "N", 12, 6)]
    pt_records = [{"ZONE": z["id"], "X": z["cx"], "Y": z["cy"]} for z in zones]
    centroid_files = write_layer(stem + "_centroids.shp", 1, pt_shapes, pt_fields, pt_records)

    # connectors: centroid -> nearest vertex of the road network (only with --roads)
    connector_files = []
    connector_rows = []
    roads = []
    if args.roads:
        roads = load_roads(args.roads)
        conn_shapes = []
        for z in zones:
            hit = nearest_vertex(roads, (z["cx"], z["cy"]))
            if not hit:
                continue
            d, v, line_id, idx = hit
            conn_shapes.append({"parts": [[(z["cx"], z["cy"]), v]],
                                "box": box_of([(z["cx"], z["cy"]), v])})
            connector_rows.append({"ZONE": z["id"], "LINK": line_id, "LEN_KM": d})
        if conn_shapes:
            conn_fields = [("ZONE", "N", 6, 0), ("LINK", "N", 8, 0), ("LEN_KM", "N", 8, 4)]
            connector_files = write_layer(stem + "_connectors.shp", 3, conn_shapes, conn_fields, connector_rows)

    # roads: write the network itself so TransCAD receives the same geometry that the
    # connectors were snapped to (one shapefile, one layer, no theme needed for styling)
    road_files = []
    if roads:
        road_shapes, road_rows = [], []
        for line in roads:
            pts = line["pts"]
            if len(pts) < 2:
                continue
            road_shapes.append({"parts": [pts], "box": box_of(pts)})
            road_rows.append({"ID": line["id"], "LEN_KM": line_length_km(pts)})
        if road_shapes:
            road_fields = [("ID", "N", 8, 0), ("LEN_KM", "N", 10, 4)]
            road_files = write_layer(stem + "_roads.shp", 3, road_shapes, road_fields, road_rows)

    summary = {
        "ok": True,
        "source_image": source,
        "zone_mode": "digitised polygons" if digitised else "rectangular grid",
        "bbox": {"west": west, "south": south, "east": east, "north": north},
        "rows": args.rows,
        "cols": args.cols,
        "gap": float(getattr(args, "gap", 0.0) or 0.0),
        "zones": len(zones),
        "centroids": len(zones),
        "connectors": len(connector_rows),
        "roads_input": os.path.abspath(args.roads) if args.roads else None,
        "files": {"zones": zone_files, "centroids": centroid_files,
                  "connectors": connector_files, "roads": road_files},
        "note": ("zones are a rectangular grid over the requested extent; pass --zones with drawn "
                 "boundaries to use real zone geometry" if not digitised else
                 "zones come from the supplied polygons; each centroid is the box centre of its zone"),
    }
    os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".", exist_ok=True)
    with open(stem + ".json", "w", encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=2)
    return summary


def main(argv=None):
    ap = argparse.ArgumentParser(description="Compile TAZ zones, centroids and connectors to shapefiles")
    ap.add_argument("--bbox", help="west,south,east,north")
    ap.add_argument("--zones", help="GeoJSON polygons to use as zone boundaries instead of a grid")
    ap.add_argument("--geo", help="mosaic JSON from fetch_tiles.py (uses its bounds)")
    ap.add_argument("--rows", type=int, default=4)
    ap.add_argument("--cols", type=int, default=4)
    ap.add_argument("--roads", help="road network JSON (links/via or polylines)")
    ap.add_argument("--gap", type=float, default=0.0,
                    help="inset each grid cell by this fraction of the cell size (0.006 works); "
                         "TransCAD's ImportShapefile dissolves adjacent polygons that share an edge")
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    if not args.bbox and not args.geo and not args.zones:
        raise SystemExit("give --zones, or --bbox, or --geo")
    print(json.dumps(run(args), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
