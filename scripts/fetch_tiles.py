#!/usr/bin/env python
"""Build a georeferenced map mosaic from XYZ tiles.

Why this exists: the plugin can render whatever is inside a geographic file, but it
has no way to turn a web map into one. Tiles are the bridge - every tile carries its
own z/x/y, so the mosaic has an exact lon/lat bounding box and no manual
georeferencing step is needed. Pixel -> lon/lat then becomes plain arithmetic.

Usage
  python scripts/fetch_tiles.py --lon 114.246 --lat 22.720 --zoom 16 --grid 4 ^
      --out _sandbox/tiles/longgang.png

Outputs (next to --out):
  <stem>.png          stitched image
  <stem>.json         georeference: bounds, zoom, tile range, pixel size, provider
"""

import argparse
import json
import math
import os
import sys
import time
import urllib.request

PROVIDERS = {
    # name: (url template, max zoom, note)
    "amap": ("https://webst0{server}.is.autonavi.com/appmaptile?style=6&x={x}&y={y}&z={z}", 18,
             "Amap satellite (style=6); project the output with EPSG:3857"),
    "amap_roadnet": ("https://webst0{server}.is.autonavi.com/appmaptile?style=8&x={x}&y={y}&z={z}", 18,
                     "Amap road network overlay (style=8)"),
    "osm": ("https://tile.openstreetmap.org/{z}/{x}/{y}.png", 19, "OSM standard; slow from CN networks"),
}

TILE = 256
UA = "dsh-transcad/0.3 (+local tile fetch)"


def lonlat_to_tile(lon, lat, z):
    n = 2 ** z
    x = int(math.floor((lon + 180.0) / 360.0 * n))
    lat_rad = math.radians(lat)
    y = int(math.floor((1.0 - math.log(math.tan(lat_rad) + 1.0 / math.cos(lat_rad)) / math.pi) / 2.0 * n))
    return x, y


def tile_to_lonlat(x, y, z):
    n = 2 ** z
    lon = x / n * 360.0 - 180.0
    lat_rad = math.atan(math.sinh(math.pi * (1 - 2 * y / n)))
    return lon, math.degrees(lat_rad)


def fetch(url, tries=3, timeout=25):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": "https://www.amap.com/"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as exc:                     # noqa: BLE001 - any transport failure is retried
            last = exc
            time.sleep(1.0 + i)
    raise RuntimeError("tile fetch failed after %d tries: %s" % (tries, last))


def build(provider, lon, lat, zoom, grid, out):
    if provider not in PROVIDERS:
        raise SystemExit("unknown provider %r (have %s)" % (provider, ", ".join(PROVIDERS)))
    template, max_zoom, note = PROVIDERS[provider]
    if zoom > max_zoom:
        raise SystemExit("zoom %d exceeds the %s limit of %d" % (zoom, provider, max_zoom))

    cx, cy = lonlat_to_tile(lon, lat, zoom)
    half = grid // 2
    x0, y0 = cx - half, cy - half
    cols, rows = grid, grid

    try:
        from PIL import Image
    except ImportError:
        raise SystemExit("Pillow is required to stitch tiles (pip install pillow)")

    canvas = Image.new("RGB", (cols * TILE, rows * TILE), (255, 255, 255))
    loaded = 0
    for dx in range(cols):
        for dy in range(rows):
            tx, ty = x0 + dx, y0 + dy
            url = template.format(server=(dx + dy) % 4 + 1, x=tx, y=ty, z=zoom)
            blob = fetch(url)
            path = os.path.join(os.path.dirname(out) or ".", "_tile_%d_%d.png" % (tx, ty))
            with open(path, "wb") as fh:
                fh.write(blob)
            try:
                img = Image.open(path).convert("RGB")
            finally:
                try:
                    os.remove(path)
                except OSError:
                    pass
            canvas.paste(img, (dx * TILE, dy * TILE))
            loaded += 1

    os.makedirs(os.path.dirname(os.path.abspath(out)) or ".", exist_ok=True)
    canvas.save(out)

    west, north = tile_to_lonlat(x0, y0, zoom)
    east, south = tile_to_lonlat(x0 + cols, y0 + rows, zoom)
    meta = {
        "provider": provider,
        "note": note,
        "zoom": zoom,
        "grid": [cols, rows],
        "tile_range": {"x": [x0, x0 + cols - 1], "y": [y0, y0 + rows - 1]},
        "tile_size": TILE,
        "image": os.path.abspath(out),
        "pixel_size": [cols * TILE, rows * TILE],
        "bounds": {"west": west, "south": south, "east": east, "north": north},
        "center": {"lon": lon, "lat": lat},
        "tiles_fetched": loaded,
        "pixel_to_lonlat": "lon = west + px / width * (east - west); lat = north - py / height * (north - south)",
        "crs": "EPSG:4326 over Web Mercator tiles; y is linear in the tile grid, so treat lat as approximate at large extents",
    }
    with open(os.path.splitext(out)[0] + ".json", "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=False, indent=2)
    return meta


def main(argv=None):
    ap = argparse.ArgumentParser(description="Fetch and stitch XYZ tiles into a georeferenced mosaic")
    ap.add_argument("--lon", type=float, required=True)
    ap.add_argument("--lat", type=float, required=True)
    ap.add_argument("--zoom", type=int, default=16)
    ap.add_argument("--grid", type=int, default=3, help="tiles per side (odd numbers keep the point central)")
    ap.add_argument("--provider", default="amap")
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)

    meta = build(args.provider, args.lon, args.lat, args.zoom, max(1, args.grid), args.out)
    print(json.dumps({"ok": True, **meta}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
