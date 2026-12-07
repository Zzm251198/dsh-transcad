"""Give any image the same georeference a tile mosaic gets.

Two ways to describe where the picture sits on the earth:

  --bounds west,south,east,north          the four edges, latitude linear
  --pixel lon,lat,px,py  (repeatable)     two or more control points, solved by least squares

The output is the .json that tc_raster_to_lines / tc_make_taz / tc_geo_pixels already read:
bounds, pixel_size, and the two conversion formulas. Nothing downstream has to change.

A north-up rectangle is assumed. With control points the residual is reported, so a picture
that is rotated or tilted says so instead of silently producing a slanted study area.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

PROVIDERS = ("screenshot", "scan", "photo", "tile")


def linear_fit(pairs, axis_index):
    """Least squares for value = a * pixel + b on one axis."""
    n = len(pairs)
    sx = sum(p["px"] if axis_index == 0 else p["py"] for p in pairs)
    sy = sum(p["lon"] if axis_index == 0 else p["lat"] for p in pairs)
    sxx = sum((p["px"] if axis_index == 0 else p["py"]) ** 2 for p in pairs)
    sxy = sum((p["px"] if axis_index == 0 else p["py"]) * (p["lon"] if axis_index == 0 else p["lat"]) for p in pairs)
    denom = n * sxx - sx * sx
    if abs(denom) < 1e-12:
        raise SystemExit("control points share one pixel coordinate; a fit needs spread on both axes")
    a = (n * sxy - sx * sy) / denom
    b = (sy - a * sx) / n
    residual = max(abs((p["px"] if axis_index == 0 else p["py"]) * a + b - (p["lon"] if axis_index == 0 else p["lat"])) for p in pairs)
    return a, b, residual


def main(argv=None):
    ap = argparse.ArgumentParser(description="georeference an arbitrary image")
    ap.add_argument("image", help="the picture to georeference (png/jpg)")
    ap.add_argument("-o", "--out", help="geo json path (default: <image>.json)")
    ap.add_argument("--bounds", help="west,south,east,north of the image edges")
    ap.add_argument("--pixel", action="append", default=[],
                    help="control point lon,lat,px,py - give two or more")
    ap.add_argument("--provider", default="screenshot", choices=PROVIDERS)
    ap.add_argument("--source", default="", help="where the image came from, for the record")
    args = ap.parse_args(argv)

    if not os.path.isfile(args.image):
        raise SystemExit(f"image not found: {args.image}")
    try:
        from PIL import Image
    except ImportError:
        raise SystemExit("Pillow is required to read the image size")

    with Image.open(args.image) as im:
        width, height = im.size

    if args.bounds:
        parts = [float(v) for v in args.bounds.split(",")]
        if len(parts) != 4:
            raise SystemExit("--bounds needs west,south,east,north")
        west, south, east, north = parts
        if east <= west or north <= south:
            raise SystemExit("bounds must increase east and north")
        mode = "bounds"
        control, residual = [], 0.0
    else:
        points = []
        for raw in args.pixel:
            bits = [float(v) for v in raw.split(",")]
            if len(bits) != 4:
                raise SystemExit(f"--pixel wants lon,lat,px,py: {raw}")
            points.append({"lon": bits[0], "lat": bits[1], "px": bits[2], "py": bits[3]})
        if len(points) < 2:
            raise SystemExit("give --bounds, or at least two --pixel control points")
        ax, bx, rx = linear_fit(points, 0)
        ay, by, ry = linear_fit(points, 1)
        west, east = ax * 0 + bx, ax * width + bx
        north, south = ay * 0 + by, ay * height + by
        if east <= west or north <= south:
            raise SystemExit("control points give a flipped or empty extent; check the pixel axis order")
        mode = "control-points"
        control = points
        residual = max(rx, ry)

    payload = {
        "ok": True,
        "provider": args.provider,
        "source": args.source or args.image,
        "image": os.path.abspath(args.image),
        "mode": mode,
        "pixel_size": [width, height],
        "bounds": {"west": west, "south": south, "east": east, "north": north},
        "center": {"lon": (west + east) / 2.0, "lat": (south + north) / 2.0},
        "pixel_to_lonlat": "lon = west + px / width * (east - west); lat = north - py / height * (north - south)",
        "degrees_per_pixel": [round((east - west) / width, 12), round((north - south) / height, 12)],
        "control_points": control,
        "residual_degrees": residual,
        "note": ("north-up rectangle assumed; the residual is the worst control-point error, "
                 "so a tilted image shows up as a large residual instead of a quiet skew"),
    }
    out = args.out or (os.path.splitext(args.image)[0] + ".json")
    parent = os.path.dirname(os.path.abspath(out))
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    payload["out"] = os.path.abspath(out)
    print(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
