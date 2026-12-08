#!/usr/bin/env python
"""Convert GeoJSON (or a plain JSON coordinate list) into an ESRI shapefile set.

This is the bridge for geometry a user brings themselves: coordinates typed by hand, a traced
line, a polygon drawn on a screenshot. TransCAD's COM surface has no geometry writer at all, so
every drawn object has to arrive as a shapefile and go through ImportShapefile.

Supported geometry: Point, MultiPoint, LineString, MultiLineString, Polygon, MultiPolygon,
GeometryCollection (flattened). Properties become DBF fields; strings > 254 chars are truncated
because that is dBASE's record limit.

Output: <out>.shp / .shx / .dbf / .cpg, one shapefile per geometry family so each can be styled
independently - a single shapefile cannot mix points, lines and areas.
"""

import argparse
import json
import os
import struct
import sys
from datetime import date

GEOM_GROUPS = {
    "Point": "point", "MultiPoint": "point",
    "LineString": "line", "MultiLineString": "line",
    "Polygon": "area", "MultiPolygon": "area",
}
TYPE_CODE = {"point": 1, "line": 3, "area": 5}


def iter_features(data):
    if isinstance(data, list):
        for item in data:
            yield item
        return
    kind = data.get("type")
    if kind == "FeatureCollection":
        for feature in data.get("features", []):
            yield feature
    elif kind == "Feature":
        yield data
    elif kind in GEOM_GROUPS:
        yield {"type": "Feature", "geometry": data, "properties": {}}


def parts_of(geom):
    """Normalise any supported geometry to a list of shapes; a shape is a list of rings,
    a ring is a list of (lon, lat), and a point is a single coordinate pair."""
    gtype = geom.get("type")
    coords = geom.get("coordinates")
    if gtype == "Point":
        return [[[(float(coords[0]), float(coords[1]))]]]
    if gtype == "MultiPoint":
        return [[[(float(c[0]), float(c[1]))]] for c in coords]
    if gtype == "LineString":
        return [[[(float(p[0]), float(p[1])) for p in coords]]]
    if gtype == "MultiLineString":
        return [[[(float(p[0]), float(p[1])) for p in line]] for line in coords]
    if gtype == "Polygon":
        return [[[(float(p[0]), float(p[1])) for p in ring] for ring in coords]]
    if gtype == "MultiPolygon":
        return [[[(float(p[0]), float(p[1])) for p in ring] for ring in poly] for poly in coords]
    if gtype == "GeometryCollection":
        out = []
        for sub in geom.get("geometries", []):
            out.extend(parts_of(sub))
        return out
    raise ValueError(f"unsupported geometry type: {gtype}")


def box(points):
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return (min(xs), min(ys), max(xs), max(ys))


def signed_area(ring):
    total = 0.0
    for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
        total += x1 * y2 - x2 * y1
    return total / 2.0


def orient_rings(shape):
    """ESRI winding: first ring clockwise, holes counter-clockwise.

    GeoJSON (RFC 7946) asks for the opposite, so a standard polygon written straight out
    reaches TransCAD as an *inside-out* area. Measured on build 6030: TransCAD logs
    "Detected inside-out topology", and with no gap between neighbours the layer imports
    as 0 records with a 0-byte .pts table; with shared edges it silently merges cells
    (a 4x4 grid arrived as 12 records). Normalising here keeps both cases honest.
    """
    fixed = []
    for index, ring in enumerate(shape):
        if len(ring) < 4:
            fixed.append(ring)
            continue
        clockwise = signed_area(ring) < 0
        want_clockwise = index == 0
        fixed.append(list(reversed(ring)) if clockwise != want_clockwise else list(ring))
    return fixed


def shape_bytes(group, shape):
    """Type-specific record body.

    PolyLine and Polygon records carry their own bounding box before the part table - leaving it
    out makes TransCAD refuse the file with a modal, which surfaces as a hung import rather than
    an error, so it is computed here rather than assumed.
    """
    if group == "point":
        x, y = shape[0][0]
        return struct.pack("<idd", 1, x, y)
    if group == "area":
        shape = orient_rings(shape)
    flat = [p for ring in shape for p in ring]
    body = struct.pack("<4d", *box(flat))
    # ESRI record layout: <type><box><numparts><numpoints><parts><points>. The numpoints field
    # used to be missing here, so every writer-produced polyline claimed zero vertices and
    # TransCAD imported it as an empty table (measured 2026-12-07: .bin 10632 B for a 208 KB
    # export, 0 records). Keep both counts ahead of the part table.
    parts = len(shape)
    body += struct.pack("<ii", parts, len(flat))
    # the part table is a list of start indices only, one per ring/line - not (length, start)
    # pairs. Writing one part for a multi-ring shape joins the rings with a straight segment.
    starts = []
    start = 0
    for ring in shape:
        starts.append(start)
        start += len(ring)
    body += struct.pack("<%di" % parts, *starts)
    for ring in shape:
        for x, y in ring:
            body += struct.pack("<dd", x, y)
    return struct.pack("<i", TYPE_CODE[group]) + body


def shp_bytes(group, shapes):
    allp = []
    records = []
    for shape in shapes:
        flat = [p for ring in shape for p in ring]
        allp.extend(flat)
        records.append(shape_bytes(group, shape))
    west, south, east, north = box(allp)
    body = bytearray()
    offset = 50                                        # header occupies 100 bytes = 50 words
    for number, payload in enumerate(records, start=1):
        body += struct.pack(">ii", number, len(payload) // 2)
        body += payload
        offset += 4 + len(payload) // 2
    total = 100 + len(body)
    header = struct.pack(">i", 9994) + b"\0" * 20 + struct.pack(">i", total // 2)
    header += struct.pack("<i", 1000) + struct.pack("<i", TYPE_CODE[group])
    header += struct.pack("<4d", west, south, east, north) + struct.pack("<4d", 0, 0, 0, 0)
    return bytes(header.ljust(100, b"\0")) + bytes(body)


def shx_bytes(group, shapes):
    total = 100 + 8 * len(shapes)
    out = bytearray(struct.pack(">i", 9994) + b"\0" * 20 + struct.pack(">i", total // 2))
    out += struct.pack("<i", 1000) + struct.pack("<i", TYPE_CODE[group])
    if shapes:
        flat = [p for shape in shapes for ring in shape for p in ring]
        out += struct.pack("<4d", *box(flat)) + struct.pack("<4d", 0, 0, 0, 0)
    else:
        out += b"\0" * 64
    offset = 50
    for shape in shapes:
        payload = shape_bytes(group, shape)
        out += struct.pack(">ii", offset, len(payload) // 2)
        offset += 4 + len(payload) // 2
    return bytes(out)


def field_specs(records):
    """One DBF field per property key, typed from the first non-null value seen."""
    specs = []
    keys = []
    for rec in records:
        for key in rec:
            if key not in keys:
                keys.append(key)
    for key in keys[:24]:                                # dBASE allows 255; keep it readable
        sample = next((rec[key] for rec in records if rec.get(key) is not None), None)
        name = str(key).upper()[:10].ljust(10)
        if isinstance(sample, bool):
            specs.append((name, "L", 1, 0))
        elif isinstance(sample, (int, float)):
            specs.append((name, "N", 18, 6 if isinstance(sample, float) else 0))
        else:
            specs.append((name, "C", 254, 0))
    return specs


def dbf_bytes(records, specs):
    reclen = 1 + sum(size for _n, _t, size, _d in specs)
    today = date.today()
    head = struct.pack("<BBBBLHH", 0x03, today.year - 1900, today.month, today.day,
                       len(records), 32 + 32 * len(specs) + 1, reclen)
    head += b"\0" * 20                                   # dBASE reserved bytes
    for name, ftype, size, dec in specs:
        head += name.encode("ascii", "replace")[:11].ljust(11, b"\0") + ftype.encode()
        head += b"\0" * 4 + struct.pack("<BB", size, dec) + b"\0" * 14
    head += b"\r"
    body = b""
    for rec in records:
        body += b" "
        for name, ftype, size, dec in specs:
            key = [k for k in rec if str(k).upper()[:10].ljust(10) == name]
            value = rec.get(key[0]) if key else None
            if ftype == "N":
                text = "" if value is None else (f"{value:.{dec}f}" if dec else str(int(value)))
            elif ftype == "L":
                text = "T" if value else "F"
            else:
                text = "" if value is None else str(value)
            body += text.encode("gbk", "replace")[:size].ljust(size, b" ")
    return head + body + b"\x1a"


def write_set(stem, group, shapes, records):
    os.makedirs(os.path.dirname(os.path.abspath(stem)) or ".", exist_ok=True)
    specs = field_specs(records)
    files = []
    for ext, payload in (("shp", shp_bytes(group, shapes)), ("shx", shx_bytes(group, shapes)),
                         ("dbf", dbf_bytes(records, specs)), ("cpg", b"UTF-8")):
        path = f"{stem}.{ext}"
        with open(path, "wb") as fh:
            fh.write(payload)
        files.append(path)
    return files


def run(args):
    with open(args.input, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    buckets = {"point": [], "line": [], "area": []}
    records = {"point": [], "line": [], "area": []}
    for feature in iter_features(data):
        geom = feature.get("geometry") or {}
        gtype = geom.get("type")
        group = GEOM_GROUPS.get(gtype)
        if not group:
            continue
        for shape in parts_of(geom):
            buckets[group].append(shape)
            records[group].append(dict(feature.get("properties") or {}))
    stem = os.path.splitext(args.out)[0]
    files = {}
    for group, shapes in buckets.items():
        if not shapes:
            continue
        name = f"{stem}_{group}" if args.split else stem
        files[group] = write_set(name, group, shapes, records[group])
    if not files:
        return {"ok": False, "message": "no point, line or area geometry found in the input"}
    return {
        "ok": True,
        "input": os.path.abspath(args.input),
        "counts": {k: len(v) for k, v in buckets.items()},
        "files": files,
        "note": "one shapefile per geometry family; import each and stack it as its own layer",
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="GeoJSON to shapefile")
    ap.add_argument("input")
    ap.add_argument("--out", required=True)
    ap.add_argument("--split", action="store_true", default=True)
    ap.add_argument("--no-split", dest="split", action="store_false")
    args = ap.parse_args(argv)
    result = run(args)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
