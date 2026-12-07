#!/usr/bin/env python
"""Draw lon/lat polylines back onto a georeferenced mosaic, as a visual check.

A vectoriser that reports "866 polylines, 35 km" proves nothing on its own; the only honest
check is whether the lines sit on the roads. This script paints them over the imagery the
geometry was traced from.

Usage
  python scripts/render_overlay.py --geo _sandbox/tiles/lg_roadnet.json ^
      --roads _sandbox/tiles/lg_roads_c2.json --base _sandbox/tiles/longgang_center.png ^
      --out _sandbox/tiles/overlay_check.png
"""

import argparse
import json
import os
import sys

from PIL import Image, ImageDraw


def load_lines(path):
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if "polylines" in data:
        return data["polylines"]
    lines = []
    nodes = data.get("nodes", {})
    for link in data.get("links", []):
        pts = []
        if link.get("from") in nodes:
            pts.append(nodes[link["from"]])
        pts.extend(link.get("via", []))
        if link.get("to") in nodes:
            pts.append(nodes[link["to"]])
        if len(pts) >= 2:
            lines.append(pts)
    return lines


def run(args):
    with open(args.geo, "r", encoding="utf-8") as fh:
        meta = json.load(fh)
    b = meta["bounds"]
    width, height = meta["pixel_size"]

    if args.base:
        canvas = Image.open(args.base).convert("RGB").resize((width, height))
    else:
        canvas = Image.new("RGB", (width, height), (250, 250, 245))
    draw = ImageDraw.Draw(canvas)

    def px(lon, lat):
        x = (lon - b["west"]) / (b["east"] - b["west"]) * width
        y = (b["north"] - lat) / (b["north"] - b["south"]) * height
        return (x, y)

    lines = load_lines(args.roads)
    for line in lines:
        draw.line([px(lon, lat) for lon, lat in line], fill=tuple(args.colour), width=args.width)

    os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".", exist_ok=True)
    canvas.save(args.out)
    return {"ok": True, "out": os.path.abspath(args.out), "lines": len(lines),
            "size": [width, height], "base": args.base}


def main(argv=None):
    ap = argparse.ArgumentParser(description="Paint lon/lat polylines over a georeferenced image")
    ap.add_argument("--geo", required=True)
    ap.add_argument("--roads", required=True)
    ap.add_argument("--base", help="background image (mosaic); omit for a blank canvas")
    ap.add_argument("--out", required=True)
    ap.add_argument("--colour", nargs=3, type=int, default=[0, 200, 255])
    ap.add_argument("--width", type=int, default=2)
    args = ap.parse_args(argv)
    print(json.dumps(run(args), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
