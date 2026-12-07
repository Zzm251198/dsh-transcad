#!/usr/bin/env python
"""Move a shapefile's geometry into a different coordinate window.

Why this exists: this TransCAD build cannot frame a map at arbitrary
coordinates. ZoomMap only scales about the window centre, CreateMap needs a
native Scope that the automation bridge cannot build, and every demo .map ships
with a US extent. So a data set authored in a local grid (say 0..3.4 by 0..2.9)
can be imported and added to a map, yet stay invisible off the corner of the
canvas.

Translating the geometry - not reprojecting it - makes the same links land
inside the base map's extent, so the picture can be rendered, checked and
exported. This is a *visualisation aid*: the output is a copy with shifted
coordinates and must never be presented as the real geography.

Record lengths do not change, so the .shx index and the .dbf attribute table are
copied verbatim; only the coordinates and the two bounding boxes are rewritten.

Usage:
    python relocate_shp.py --src Roads.shp --dst view/Roads_shifted.shp \
                           --to -72.6 41.2 [--scale 1.0]
"""

from __future__ import annotations

import argparse
import os
import shutil
import struct
import sys


def read_header(blob: bytes) -> dict:
    if len(blob) < 100:
        raise ValueError("not a shapefile: shorter than its 100 byte header")
    file_code, = struct.unpack(">i", blob[0:4])
    if file_code != 9994:
        raise ValueError(f"not a shapefile: file code {file_code} != 9994")
    return {
        "shape_type": struct.unpack("<i", blob[32:36])[0],
        "bbox": struct.unpack("<4d", blob[36:68]),
    }


def iter_records(blob: bytes):
    """Yield (offset_in_file, record_number, body) for every record."""
    offset = 100
    while offset + 8 <= len(blob):
        number, length_words = struct.unpack(">2i", blob[offset : offset + 8])
        end = offset + 8 + length_words * 2
        if end > len(blob):
            raise ValueError(f"record {number} runs past the end of the file")
        yield offset, number, blob[offset + 8 : end]
        offset = end


def shift_body(body: bytes, dx: float, dy: float, scale: float) -> bytes:
    """Return a copy of one record body with its coordinates moved."""
    out = bytearray(body)
    shape_type, = struct.unpack("<i", out[0:4])
    if shape_type == 0:  # null shape
        return bytes(out)
    # Point types carry a single coordinate pair.
    if shape_type in (1, 11, 21):
        x, y = struct.unpack("<2d", out[4:20])
        out[4:20] = struct.pack("<2d", x * scale + dx, y * scale + dy)
        return bytes(out)
    # Polyline, polygon, multipoint: bbox, then parts/points or just points.
    if shape_type not in (3, 5, 8, 13, 15, 18, 23, 25, 28):
        raise ValueError(f"unsupported shape type {shape_type}")
    minx, miny, maxx, maxy = struct.unpack("<4d", out[4:36])
    out[4:36] = struct.pack(
        "<4d", minx * scale + dx, miny * scale + dy, maxx * scale + dx, maxy * scale + dy
    )
    cursor = 36
    if shape_type in (3, 5, 13, 15, 23, 25):  # parts + points
        num_parts, num_points = struct.unpack("<2i", out[cursor : cursor + 8])
        cursor += 8 + 4 * num_parts
    else:  # multipoint: points only
        num_points, = struct.unpack("<i", out[cursor : cursor + 4])
        cursor += 4
    for index in range(num_points):
        start = cursor + index * 16
        x, y = struct.unpack("<2d", out[start : start + 16])
        out[start : start + 16] = struct.pack("<2d", x * scale + dx, y * scale + dy)
    return bytes(out)


def relocate(src: str, dst: str, dx: float, dy: float, scale: float = 1.0) -> dict:
    with open(src, "rb") as handle:
        blob = handle.read()
    header = read_header(blob)
    out = bytearray(blob)
    points = 0
    records = 0
    minx = miny = float("inf")
    maxx = maxy = float("-inf")
    for offset, number, body in iter_records(blob):
        moved = shift_body(body, dx, dy, scale)
        start = offset + 8
        out[start : start + len(moved)] = moved
        records += 1
        shape_type, = struct.unpack("<i", moved[0:4])
        if shape_type in (1, 11, 21):
            x, y = struct.unpack("<2d", moved[4:20])
            minx, miny = min(minx, x), min(miny, y)
            maxx, maxy = max(maxx, x), max(maxy, y)
            points += 1
        elif shape_type:
            bminx, bminy, bmaxx, bmaxy = struct.unpack("<4d", moved[4:36])
            minx, miny = min(minx, bminx), min(miny, bminy)
            maxx, maxy = max(maxx, bmaxx), max(maxy, bmaxy)
    if records == 0:
        raise ValueError("shapefile has no records")
    out[36:68] = struct.pack("<4d", minx, miny, maxx, maxy)
    os.makedirs(os.path.dirname(os.path.abspath(dst)) or ".", exist_ok=True)
    with open(dst, "wb") as handle:
        handle.write(bytes(out))
    # Record lengths are unchanged, so the index stays valid; attributes are untouched.
    stem_src, _ = os.path.splitext(src)
    stem_dst, _ = os.path.splitext(dst)
    copied = []
    for ext in (".shx", ".dbf", ".prj", ".cpg"):
        if os.path.exists(stem_src + ext):
            shutil.copyfile(stem_src + ext, stem_dst + ext)
            copied.append(os.path.basename(stem_dst + ext))
    return {
        "source": src,
        "output": dst,
        "source_bbox": header["bbox"],
        "output_bbox": [minx, miny, maxx, maxy],
        "offset": [dx, dy],
        "scale": scale,
        "records": records,
        "points": points,
        "copied": copied,
        "warning": (
            "geometry was translated for framing only; these are not the data's real "
            "coordinates - never present the output as the actual location"
        ),
    }


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--src", required=True, help="source .shp")
    parser.add_argument("--dst", required=True, help="output .shp")
    parser.add_argument(
        "--to",
        nargs=2,
        type=float,
        required=True,
        metavar=("X", "Y"),
        help="where the source minimum corner should land",
    )
    parser.add_argument("--scale", type=float, default=1.0, help="multiply coordinates before moving")
    args = parser.parse_args(argv)
    with open(args.src, "rb") as handle:
        bbox = read_header(handle.read())["bbox"]
    dx = args.to[0] - bbox[0] * args.scale
    dy = args.to[1] - bbox[1] * args.scale
    report = relocate(args.src, args.dst, dx, dy, args.scale)
    import json

    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
