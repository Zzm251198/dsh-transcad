"""Rewrite a shapefile into a fresh, importable set (.shp/.shx/.dbf/.cpg).

TransCAD's ExportShapefile writes geometry without a .dbf, and this build's own importer
then refuses its output ("Invalid ESRI Shapefile."). Our own writer produces sets that the
importer does accept, so the fix is a rewrite step: read the exported shapes, write them
again with an attribute table attached.

Usage:
    python shp_rewrite.py SRC.shp OUT.shp [--field NAME]
"""
from __future__ import annotations

import json
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import json_to_shp as S  # noqa: E402  (same-directory helper module)

POLYLINE = {3, 13, 23}
POLYGON = {5, 15, 25}
POINT = {1, 11, 21}


def read_shapes(path):
    """Return (group, shapes) where shapes are lists of rings of (x, y) like json_to_shp."""
    group = None
    shapes = []
    with open(path, "rb") as handle:
        handle.read(100)
        while True:
            head = handle.read(8)
            if len(head) < 8:
                break
            body = handle.read(struct.unpack(">i", head[4:8])[0] * 2)
            if len(body) < 4:
                break
            stype, = struct.unpack("<i", body[0:4])
            if stype == 0:
                continue
            if stype in POINT:
                x, y = struct.unpack("<dd", body[4:20])
                shapes.append([[(x, y)]])
                group = "point"
                continue
            if stype not in POLYLINE and stype not in POLYGON:
                raise SystemExit("unsupported record type %d in %s" % (stype, path))
            nparts, npoints = struct.unpack("<ii", body[36:44])
            parts = list(struct.unpack("<%di" % nparts, body[44:44 + 4 * nparts]))
            base = 44 + 4 * nparts
            points = [struct.unpack("<dd", body[base + 16 * i: base + 16 * (i + 1)])
                      for i in range(npoints)]
            rings = []
            for index, start in enumerate(parts):
                end = parts[index + 1] if index + 1 < len(parts) else npoints
                rings.append(points[start:end])
            ring_group = "line" if stype in POLYLINE else "area"
            if group and group != ring_group:
                raise SystemExit("mixed geometry families in %s" % path)
            group = ring_group
            shapes.append(rings)
    return group, shapes


def _length_km(shape):
    """Great-circle length of every ring, in kilometres."""
    import math
    total = 0.0
    for ring in shape:
        for (x1, y1), (x2, y2) in zip(ring, ring[1:]):
            p1, p2 = math.radians(y1), math.radians(y2)
            dp, dl = p2 - p1, math.radians(x2 - x1)
            a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
            total += 2 * 6371.0 * math.asin(min(1.0, math.sqrt(a)))
    return total


def _area_km2(shape):
    """Area of every ring, in square kilometres, on a local equirectangular tangent."""
    import math
    total = 0.0
    for ring in shape:
        if len(ring) < 3:
            continue
        mean_lat = sum(point[1] for point in ring) / float(len(ring))
        kx = 111.320 * math.cos(math.radians(mean_lat))
        ky = 110.574
        acc = 0.0
        for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]):
            acc += (x1 * kx) * (y2 * ky) - (x2 * kx) * (y1 * ky)
        total += abs(acc) / 2.0
    return total


def _spec(name, ftype, size, dec):
    return (name.upper()[:10].ljust(10), ftype, size, dec)


def write_set(stem, group, shapes, field="GID"):
    """Write shp/shx/dbf/cpg with one measured row per shape.

    The metrics are computed from the same loop that writes the geometry, so a row can never be
    attached to the wrong shape. TransCAD's own attribute table cannot be copied across positionally:
    measured on the Highway layer, table/geometry length ratios were 1.613, 4.249, 1.494 against
    geometry ratios 1.542, 0.184, 1.345 - the row order does not follow the shape order.
    """
    records = []
    for index, shape in enumerate(shapes, start=1):
        record = {field: index,
                  "PARTS": len(shape),
                  "POINTS": sum(len(ring) for ring in shape)}
        if group == "point":
            record["X"] = shape[0][0][0]
            record["Y"] = shape[0][0][1]
        else:
            record["LENGTH_KM"] = _length_km(shape)
            if group == "area":
                record["AREA_KM2"] = _area_km2(shape)
        records.append(record)
    specs = [_spec(field, "N", 10, 0), _spec("PARTS", "N", 6, 0), _spec("POINTS", "N", 8, 0)]
    if group == "point":
        specs += [_spec("X", "N", 18, 7), _spec("Y", "N", 18, 7)]
    else:
        specs += [_spec("LENGTH_KM", "N", 14, 3)]
    if group == "area":
        specs += [_spec("AREA_KM2", "N", 16, 4)]
    payload = {
        "shp": S.shp_bytes(group, shapes),
        "shx": S.shx_bytes(group, shapes),
        "dbf": S.dbf_bytes(records, specs),
        "cpg": b"UTF-8",
    }
    written = []
    os.makedirs(os.path.dirname(os.path.abspath(stem)) or ".", exist_ok=True)
    for suffix, data in payload.items():
        target = "%s.%s" % (stem, suffix)
        with open(target, "wb") as handle:
            handle.write(data)
        written.append({"path": target, "bytes": len(data)})
    return written, [name.strip() for name, _t, _s, _d in specs]


def main(argv):
    if len(argv) < 3:
        raise SystemExit(__doc__)
    source, target = argv[1], argv[2]
    field = "GID"
    if "--field" in argv:
        field = argv[argv.index("--field") + 1]
    group, shapes = read_shapes(source)
    if not shapes:
        print(json.dumps({"ok": False, "reason": "no shapes in %s" % source}))
        return 1
    written, fields = write_set(target[:-4] if target.lower().endswith(".shp") else target,
                                group, shapes, field)
    print(json.dumps({
        "ok": True,
        "source": source,
        "group": group,
        "shapes": len(shapes),
        "vertices": sum(len(ring) for shape in shapes for ring in shape),
        "fields": fields,
        "files": written,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
