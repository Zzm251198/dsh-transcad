#!/usr/bin/env python
"""Compile a route network description into ESRI shapefiles.

This is the drawing entry point that works on this TransCAD build: geometry is
built here, in a file, and TransCAD renders it after tc_import_shapefile +
tc_add_layer.  Hand-writing the three shapefile members avoids a dependency on
pyshp/geopandas, which are not installed on the target machine.

Input JSON
----------
{
  "name": "newengland_corridors",
  "nodes": {"PROV": [-71.4136, 41.8236], "BOS": [-71.0589, 42.3601]},
  "links": [
    {"id": 1, "from": "PROV", "to": "BOS",
     "via": [[-71.34, 41.9]],            # optional intermediate vertices
     "klass": "Interstate", "lanes": 4,
     "volume": 78000, "capacity": 96000, "speed": 65}
  ]
}

Outputs (name.shp / .shx / .dbf, plus a .cpg marker)
  --split-by klass   one file set per distinct value of that field
                     (so each traffic class can be added as its own layer,
                      because tc_theme is rejected on this build)

Fields written: ID, FROM, TO, KLASS, LANES, VOLUME, CAP, VC, SPEED, LENMI
"""

import argparse
import json
import math
import os
import struct

SHAPE_POLYLINE = 3


def haversine_miles(a, b):
    """Great-circle distance in statute miles (good enough for a schematic net)."""
    lat1, lon1 = math.radians(a[1]), math.radians(a[0])
    lat2, lon2 = math.radians(b[1]), math.radians(b[0])
    dlat, dlon = lat2 - lat1, lon2 - lon1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * 3958.8 * math.asin(min(1.0, math.sqrt(h)))


def path_of(link, nodes):
    """Full vertex list for a link: from-node, optional via points, to-node.

    Node keys are matched both ways: a spec that writes "from": 1 against nodes
    keyed "1" used to die with "references unknown node 1", which said nothing
    about the real cause (a type mismatch, not a missing node).
    """
    try:
        start = nodes[link["from"]]
        end = nodes[link["to"]]
    except KeyError:
        try:
            start = nodes[str(link["from"])]
            end = nodes[str(link["to"])]
        except KeyError as exc:
            raise SystemExit("link %r references unknown node %s" % (link.get("id"), exc))
    via = [[float(p[0]), float(p[1])] for p in link.get("via") or []]
    return [[float(start[0]), float(start[1])]] + via + [[float(end[0]), float(end[1])]]


def build(links, nodes, inv=1.0):
    """Attach geometry, length and volume/capacity ratio to every link.

    ``inv`` is 1/coord_factor: the vertices have already been scaled into TransCAD's
    1e-7 degree grid, but haversine wants whole degrees. Without it a 1 km link
    reported 3 385 miles, because 114.23e7 was read as a latitude.
    """
    out = []
    for index, link in enumerate(links, start=1):
        pts = path_of(link, nodes)
        length = sum(
            haversine_miles([pts[i][0] * inv, pts[i][1] * inv], [pts[i + 1][0] * inv, pts[i + 1][1] * inv])
            for i in range(len(pts) - 1)
        )
        cap = float(link.get("capacity") or 0) or 1.0
        vol = float(link.get("volume") or 0)
        # A readable id ("Longxiang Ave 1") used to crash int(); the numeric column
        # cannot hold it anyway, so the number falls back to the ordinal and the
        # text lands in NAME instead.
        raw_id = link.get("id")
        try:
            number = int(raw_id)
        except (TypeError, ValueError):
            number = int(link.get("link_id") or index)
        out.append({
            "id": number,
            "name": str(link.get("name") or raw_id or ""),
            "from": str(link.get("from") or ""),
            "to": str(link.get("to") or ""),
            "klass": str(link.get("klass") or "Arterial"),
            "lanes": int(link.get("lanes") or 1),
            "volume": vol,
            "capacity": cap,
            "vc": round(vol / cap, 3),
            "speed": float(link.get("speed") or 0),
            "lenmi": round(length, 3),
            "points": pts,
        })
    return out


def shp_bytes(records):
    """Assemble a PolyLine .shp payload (header + records)."""
    xs = [p[0] for r in records for p in r["points"]]
    ys = [p[1] for r in records for p in r["points"]]
    body = b""
    for index, rec in enumerate(records, start=1):
        pts = rec["points"]
        content = struct.pack("<i", SHAPE_POLYLINE)
        content += struct.pack("<4d", min(p[0] for p in pts), min(p[1] for p in pts),
                               max(p[0] for p in pts), max(p[1] for p in pts))
        content += struct.pack("<ii", 1, len(pts))          # 1 part, n points
        content += struct.pack("<i", 0)                     # that part starts at 0
        for x, y in pts:
            content += struct.pack("<2d", x, y)
        body += struct.pack(">2i", index, len(content) // 2) + content
    header = _shp_header(len(records), min(xs), min(ys), max(xs), max(ys),
                         total_words=50 + len(body) // 2)
    return header + body, header


def _shp_header(count, xmin, ymin, xmax, ymax, total_words):
    head = struct.pack(">i", 9994) + b"\0" * 20 + struct.pack(">i", total_words)
    head += struct.pack("<2i", 1000, SHAPE_POLYLINE)
    head += struct.pack("<4d", xmin, ymin, xmax, ymax)
    head += struct.pack("<4d", 0.0, 0.0, 0.0, 0.0)
    return head


def shx_bytes(records):
    """Index records: byte offset and content length, both in 16-bit words.

    The content length must include the 4-byte part index, so a one-part polyline
    is (4 type + 32 box + 8 parts/points + 4 part index + 16n points) / 2 words.
    Dropping those 4 bytes shifted every later offset, and ImportShapefile
    answered 'returned an error. (0)' for the whole file.
    """
    offset = 50
    body = b""
    for rec in records:
        pts = rec["points"]
        content_bytes = 4 + 32 + 8 + 4 + 16 * len(pts)
        body += struct.pack(">2i", offset, content_bytes // 2)
        offset += 4 + content_bytes // 2
    xs = [p[0] for r in records for p in r["points"]]
    ys = [p[1] for r in records for p in r["points"]]
    header = _shp_header_layout(min(xs), min(ys), max(xs), max(ys),
                                total_words=50 + len(body) // 2)
    return header + body


def check_set(stem, records):
    """Read the written files back and prove the index agrees with the geometry."""
    shp_path, shx_path = stem + ".shp", stem + ".shx"
    with open(shp_path, "rb") as fh:
        shp = fh.read()
    with open(shx_path, "rb") as fh:
        shx = fh.read()
    if struct.unpack(">i", shp[:4])[0] != 9994:
        raise SystemExit("%s: bad .shp magic" % shp_path)
    if struct.unpack(">i", shx[:4])[0] != 9994:
        raise SystemExit("%s: bad .shx magic" % shx_path)
    if len(shx) != 100 + 8 * len(records):
        raise SystemExit("%s: index holds %d entries, expected %d"
                         % (shx_path, (len(shx) - 100) // 8, len(records)))
    for i, rec in enumerate(records):
        off, words = struct.unpack(">2i", shx[100 + 8 * i: 108 + 8 * i])
        if off * 2 + 8 > len(shp):
            raise SystemExit("%s: record %d offset %d runs past the .shp"
                             % (shx_path, i + 1, off))
        number, length = struct.unpack(">2i", shp[off * 2: off * 2 + 8])
        if number != i + 1 or length != words:
            raise SystemExit("%s: record %d disagrees (index %d words, file %d)"
                             % (shx_path, i + 1, words, length))
        want = (4 + 32 + 8 + 4 + 16 * len(rec["points"])) // 2
        if words != want:
            raise SystemExit("%s: record %d has %d words, geometry needs %d"
                             % (shx_path, i + 1, words, want))
    return True


def _shp_header_layout(xmin, ymin, xmax, ymax, total_words):
    head = struct.pack(">i", 9994) + b"\0" * 20 + struct.pack(">i", total_words)
    head += struct.pack("<2i", 1000, SHAPE_POLYLINE)
    head += struct.pack("<4d", xmin, ymin, xmax, ymax)
    head += struct.pack("<4d", 0.0, 0.0, 0.0, 0.0)
    return head


DBF_FIELDS = [
    ("ID", "N", 6, 0), ("NAME", "C", 24, 0), ("FROM", "C", 8, 0), ("TO", "C", 8, 0),
    ("KLASS", "C", 16, 0), ("LANES", "N", 3, 0), ("VOLUME", "N", 10, 0),
    ("CAP", "N", 10, 0), ("VC", "N", 7, 3), ("SPEED", "N", 6, 0),
    ("LENMI", "N", 10, 3),
]

# Field name -> key in the record dict. A plain name.lower() lookup is wrong for
# CAP, which build() stores as "capacity"; that mismatch raised KeyError after
# the .shp and .shx were already on disk, leaving a 0-byte .dbf behind.
DBF_KEYS = {
    "ID": "id", "NAME": "name", "FROM": "from", "TO": "to", "KLASS": "klass",
    "LANES": "lanes", "VOLUME": "volume", "CAP": "capacity", "VC": "vc",
    "SPEED": "speed", "LENMI": "lenmi",
}


def dbf_bytes(records):
    """dBASE III table: stub header, field descriptors, fixed-width records."""
    date = struct.pack("<3B", 26, 12, 6)                   # placeholder y/m/d
    nfields = len(DBF_FIELDS)
    header_len = 32 + 32 * nfields + 1
    row_len = 1 + sum(f[2] for f in DBF_FIELDS)
    head = struct.pack("<B3B", 0x03, *date) + struct.pack("<IHH", len(records), header_len, row_len)
    head += b"\0" * 20                                      # dBASE puts 20 reserved bytes here
    for name, kind, width, dec in DBF_FIELDS:
        head += name.encode("ascii").ljust(11, b"\0")[:11]
        head += kind.encode("ascii") + b"\0" * 4 + struct.pack("<2B", width, dec) + b"\0" * 14
    head += b"\x0d"
    body = b""
    for rec in records:
        body += b" "
        for name, kind, width, dec in DBF_FIELDS:
            value = rec[DBF_KEYS[name]]
            if kind == "N":
                text = ("%.*f" % (dec, float(value))) if dec else str(int(float(value)))
                body += text.encode("ascii", "replace")[:width].rjust(width)
            else:
                # GBK, matching the .cpg: road names here are Chinese, and ascii
                # turned every one of them into a row of question marks.
                body += str(value).encode("gbk", "replace")[:width].ljust(width)
    return head + body + b"\x1a"


def write_set(path, records):
    """Write name.shp/.shx/.dbf/.cpg for one record list."""
    stem, ext = os.path.splitext(path)
    if ext.lower() != ".shp":
        path = path + ".shp"
        stem = os.path.splitext(path)[0]
    shp, _ = shp_bytes(records)
    parent = os.path.dirname(os.path.abspath(stem))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(stem + ".shp", "wb") as fh:
        fh.write(shp)
    with open(stem + ".shx", "wb") as fh:
        fh.write(shx_bytes(records))
    with open(stem + ".dbf", "wb") as fh:
        fh.write(dbf_bytes(records))
    with open(stem + ".cpg", "w", encoding="ascii") as fh:
        fh.write("936")   # .dbf text columns are written in GBK (see dbf_bytes)
    check_set(stem, records)   # never hand a corrupt index to the importer
    return [stem + e for e in (".shp", ".shx", ".dbf", ".cpg")]


def _coord_factor(nodes, links, choice):
    """Decide the scale factor that turns the JSON coordinates into TransCAD's grid.

    TransCAD stores lat/long in 1e-7 degrees, while GeoJSON, tiles and every gazetteer
    speak whole degrees. Feeding degrees straight in puts the network 1e7 times too
    small, which looks like "the layer vanished" rather than a unit problem. The
    magnitude tells the two apart: a real longitude never exceeds 180, and a 1e-7 grid
    value never falls below 1e5.
    """
    choice = str(choice or "auto").strip().lower()
    if choice not in ("auto", ""):
        return float(choice)
    samples = []
    for value in (nodes or {}).values():
        if value and len(value) >= 2:
            samples.extend([abs(float(value[0])), abs(float(value[1]))])
    for link in links or []:
        for point in link.get("via") or []:
            if point and len(point) >= 2:
                samples.extend([abs(float(point[0])), abs(float(point[1]))])
    if not samples:
        return 1.0
    top = max(samples)
    if top < 1000:
        return 1e7
    return 1.0


def main():
    ap = argparse.ArgumentParser(description="Compile a JSON route network into shapefiles")
    ap.add_argument("spec", help="path to the network JSON")
    ap.add_argument("-o", "--out", required=True, help="output .shp path (or stem when --split-by)")
    ap.add_argument("--split-by", default="", help="field to split into one file set per value")
    ap.add_argument(
        "--coord-scale",
        default="auto",
        help="auto (default: whole degrees are multiplied by 1e7, TransCAD's lat/long grid), "
        "1 (write coordinates unchanged), or an explicit factor such as 1e7",
    )
    args = ap.parse_args()

    with open(args.spec, "r", encoding="utf-8-sig") as fh:
        spec = json.load(fh)
    nodes = spec.get("nodes") or {}
    factor = _coord_factor(nodes, spec.get("links") or [], args.coord_scale)
    if factor != 1:
        nodes = {k: [v[0] * factor, v[1] * factor] for k, v in nodes.items() if v and len(v) >= 2}
        for link in spec.get("links") or []:
            if link.get("via"):
                link["via"] = [[p[0] * factor, p[1] * factor] for p in link["via"] if p and len(p) >= 2]
    records = build(spec.get("links") or [], nodes, inv=1.0 / factor)
    if not records:
        raise SystemExit("no links in %s" % args.spec)

    if not args.split_by:
        files = write_set(args.out, records)
        print(json.dumps({"ok": True, "files": files, "links": len(records), "coord_factor": factor}, ensure_ascii=False))
        return

    groups = {}
    for rec in records:
        groups.setdefault(str(rec[args.split_by.lower()]), []).append(rec)
    stem = os.path.splitext(args.out)[0]
    written = {}
    for key, recs in sorted(groups.items()):
        safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in key)
        written[key] = write_set("%s_%s.shp" % (stem, safe), recs)
    print(json.dumps({"ok": True, "groups": written, "links": len(records), "coord_factor": factor}, ensure_ascii=False))


if __name__ == "__main__":
    main()
