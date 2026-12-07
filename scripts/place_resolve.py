"""Resolve a place to coordinates the tile fetcher can use.

Two inputs are accepted, because those are the two things a browser session can hand over:

  --url      the address bar after searching a name. Baidu map URLs carry the view centre as
             BD-09 Mercator in `@x,y,z` and the view box in `b=(minx,miny;maxx,maxy)`; Amap
             URLs carry `lnglat=lng,lat` (GCJ-02 already).
  --lonlat   the coordinates as `lng,lat`, interpreted as GCJ-02 (what Amap tiles use).

Every result is reported in all three datums, because mixing them silently shifts a study area
by hundreds of metres: GCJ-02 for Amap tiles, WGS-84 for OSM/GPS, BD-09 for Baidu.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys

BD_MC_RADIUS = 20037726.37
X_PI = math.pi * 3000.0 / 180.0
A = 6378245.0
EE = 0.00669342162296594323


def bd09mc_to_bd09ll(x: float, y: float) -> tuple[float, float]:
    lon = x / BD_MC_RADIUS * 180.0
    lat = y / BD_MC_RADIUS * 180.0
    lat = 180.0 / math.pi * (2.0 * math.atan(math.exp(lat * math.pi / 180.0)) - math.pi / 2.0)
    return lon, lat


def bd09ll_to_bd09mc(lon: float, lat: float) -> tuple[float, float]:
    x = lon * BD_MC_RADIUS / 180.0
    lat_rad = math.log(math.tan((90.0 + lat) * math.pi / 360.0))
    y = lat_rad / math.pi * BD_MC_RADIUS
    return x, y


def bd09_to_gcj02(lon: float, lat: float) -> tuple[float, float]:
    x, y = lon - 0.0065, lat - 0.006
    z = math.sqrt(x * x + y * y) - 0.00002 * math.sin(y * X_PI)
    theta = math.atan2(y, x) - 0.000003 * math.cos(x * X_PI)
    return z * math.cos(theta), z * math.sin(theta)


def gcj02_to_bd09(lon: float, lat: float) -> tuple[float, float]:
    z = math.sqrt(lon * lon + lat * lat) + 0.00002 * math.sin(lat * X_PI)
    theta = math.atan2(lat, lon) + 0.000003 * math.cos(lon * X_PI)
    return z * math.cos(theta) + 0.0065, z * math.sin(theta) + 0.006


def _out_of_china(lon: float, lat: float) -> bool:
    return not (72.004 <= lon <= 137.8347 and 0.8293 <= lat <= 55.8271)


def _offset(lon: float, lat: float) -> tuple[float, float]:
    dlat = -100.0 + 2.0 * lon + 3.0 * lat + 0.2 * lat * lat + 0.1 * lon * lat + 0.2 * math.sqrt(abs(lon))
    dlat += (20.0 * math.sin(6.0 * lon * math.pi) + 20.0 * math.sin(2.0 * lon * math.pi)) * 2.0 / 3.0
    dlat += (20.0 * math.sin(lat * math.pi) + 40.0 * math.sin(lat / 3.0 * math.pi)) * 2.0 / 3.0
    dlat += (160.0 * math.sin(lat / 12.0 * math.pi) + 320 * math.sin(lat * math.pi / 30.0)) * 2.0 / 3.0
    dlon = 300.0 + lon + 2.0 * lat + 0.1 * lon * lon + 0.1 * lon * lat + 0.1 * math.sqrt(abs(lon))
    dlon += (20.0 * math.sin(6.0 * lon * math.pi) + 20.0 * math.sin(2.0 * lon * math.pi)) * 2.0 / 3.0
    dlon += (20.0 * math.sin(lon * math.pi) + 40.0 * math.sin(lon / 3.0 * math.pi)) * 2.0 / 3.0
    dlon += (150.0 * math.sin(lon / 12.0 * math.pi) + 300.0 * math.sin(lon / 30.0 * math.pi)) * 2.0 / 3.0
    rad_lat = lat / 180.0 * math.pi
    magic = math.sin(rad_lat)
    magic = 1 - EE * magic * magic
    sqrt_magic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((A * (1 - EE)) / (magic * sqrt_magic) * math.pi)
    dlon = (dlon * 180.0) / (A / sqrt_magic * math.cos(rad_lat) * math.pi)
    return dlon, dlat


def wgs84_to_gcj02(lon: float, lat: float) -> tuple[float, float]:
    if _out_of_china(lon, lat):
        return lon, lat
    dlon, dlat = _offset(lon, lat)
    return lon + dlon, lat + dlat


def gcj02_to_wgs84(lon: float, lat: float) -> tuple[float, float]:
    if _out_of_china(lon, lat):
        return lon, lat
    # one inverse step is accurate to ~0.1 m, which is far below tile resolution
    dlon, dlat = _offset(lon, lat)
    return lon - dlon, lat - dlat


AMAP_LNGLAT = re.compile(r"[?&#](?:lnglat|center|location)=(-?\d+\.?\d*),(-?\d+\.?\d*)")
AMAP_AT = re.compile(r"@(-?\d+\.?\d*),(-?\d+\.?\d*)(?:,(\d+(?:\.\d+)?)z)?")
BAIDU_AT = re.compile(r"@(\d{6,9}\.?\d*),(\d{6,8}\.?\d*),(\d+(?:\.\d+)?)z")
BAIDU_BOX = re.compile(r"[?&]b=\(([-\d.]+),([-\d.]+);([-\d.]+),([-\d.]+)\)")


def parse_url(url: str) -> dict:
    """Read whatever the address bar exposes: centre, zoom, and (if present) a view box."""
    out: dict = {"url": url, "source": None}
    m = BAIDU_AT.search(url)
    if m:
        x, y, z = float(m.group(1)), float(m.group(2)), float(m.group(3))
        lon, lat = bd09mc_to_bd09ll(x, y)
        out.update({"source": "baidu-mercator", "bd09mc": [x, y], "bd09ll": [lon, lat],
                    "gcj02": list(bd09_to_gcj02(lon, lat)), "zoom": z})
    else:
        m = AMAP_LNGLAT.search(url)
        if m:
            lon, lat = float(m.group(1)), float(m.group(2))
            out.update({"source": "amap-lnglat", "gcj02": [lon, lat]})
        else:
            m = AMAP_AT.search(url)
            if m:
                lon, lat = float(m.group(1)), float(m.group(2))
                if abs(lon) <= 180 and abs(lat) <= 90:
                    out.update({"source": "url-@lng,lat", "gcj02": [lon, lat],
                                "zoom": float(m.group(3)) if m.group(3) else None})
    box = BAIDU_BOX.search(url)
    if box:
        x1, y1, x2, y2 = (float(box.group(i)) for i in range(1, 5))
        sw = bd09_to_gcj02(*bd09mc_to_bd09ll(x1, y1))
        ne = bd09_to_gcj02(*bd09mc_to_bd09ll(x2, y2))
        out["view_box_gcj02"] = {"west": sw[0], "south": sw[1], "east": ne[0], "north": ne[1]}
    if "gcj02" in out:
        lon, lat = out["gcj02"]
        out["wgs84"] = list(gcj02_to_wgs84(lon, lat))
        out["bd09ll"] = out.get("bd09ll") or list(gcj02_to_bd09(lon, lat))
        out["bd09mc"] = out.get("bd09mc") or list(bd09ll_to_bd09mc(*out["bd09ll"]))
        out["name_hint"] = None
        for key in ("wd", "query", "keyword", "keywords"):
            m = re.search(r"[?&]" + key + r"=([^&]+)", url)
            if m:
                from urllib.parse import unquote
                out["name_hint"] = unquote(m.group(1)).replace("+", " ")
                break
    return out


def search_photon(query: str, limit: int = 5) -> list[dict]:
    """Keyless place search (Photon / OpenStreetMap).

    The Chinese map sites answer a name search with a slider or a key prompt; this endpoint does not,
    so a name can become coordinates without a human in the loop. Its hits are WGS-84 and OSM-flavoured,
    which is why every candidate is reported in all three datums.
    """
    import urllib.parse
    import urllib.request

    url = "https://photon.komoot.io/api/?q=%s&limit=%d" % (urllib.parse.quote(query), max(1, min(limit, 20)))
    request = urllib.request.Request(url, headers={"User-Agent": "dsh-transcad/place-resolve"})
    with urllib.request.urlopen(request, timeout=25) as response:
        data = json.loads(response.read().decode("utf-8"))
    hits = []
    for feature in data.get("features", []):
        props = feature.get("properties") or {}
        coords = (feature.get("geometry") or {}).get("coordinates") or [None, None]
        if coords[0] is None:
            continue
        wgs = (float(coords[0]), float(coords[1]))
        gcj = wgs84_to_gcj02(*wgs)
        parts = [props.get(k) for k in ("name", "street", "district", "city", "state", "country")]
        label = ", ".join(str(p) for p in parts if p)
        hits.append({
            "name": props.get("name"),
            "label": label,
            "type": props.get("type"),
            "osm_key": props.get("osm_key"),
            "osm_value": props.get("osm_value"),
            "wgs84": list(wgs),
            "gcj02": list(gcj),
            "bd09ll": list(gcj02_to_bd09(*gcj)),
            "bd09mc": list(bd09ll_to_bd09mc(*gcj02_to_bd09(*gcj))),
        })
    return hits


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Resolve a place URL or lon,lat into GCJ-02 / WGS-84 / BD-09")
    ap.add_argument("--url")
    ap.add_argument("--query", help="place name to search (keyless OSM search); returns ranked candidates")
    ap.add_argument("--pick", type=int, default=0, help="which candidate to promote to the top level (default 0)")
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--lonlat", help="lng,lat in GCJ-02 (the datum Amap tiles use)")
    ap.add_argument("--datum", default="gcj02", choices=["gcj02", "wgs84", "bd09ll", "bd09mc"],
                    help="datum of --lonlat (default gcj02)")
    ap.add_argument("-o", "--out", help="write the JSON here instead of stdout")
    args = ap.parse_args(argv)

    if not args.url and not args.lonlat and not args.query:
        print("give --url, --query or --lonlat", file=sys.stderr)
        return 2

    if args.query:
        candidates = search_photon(args.query, args.limit)
        if not candidates:
            report = {"error": "no candidate found", "query": args.query}
        else:
            pick = candidates[args.pick] if 0 <= args.pick < len(candidates) else candidates[0]
            report = {"source": "photon-osm", "query": args.query, "picked": args.pick,
                      "name_hint": pick.get("name") or args.query, "label": pick.get("label"),
                      "gcj02": pick["gcj02"], "wgs84": pick["wgs84"],
                      "bd09ll": pick["bd09ll"], "bd09mc": pick["bd09mc"],
                      "candidates": candidates,
                      "note": ("OSM hits are WGS-84 by origin; gcj02 is what Amap tiles need. Several "
                               "same-name places are common in China - pick by index, not by assumption.")}
    elif args.url:
        report = parse_url(args.url)
        if "gcj02" not in report:
            report["error"] = "no centre found in the url; pass --lonlat instead"
    else:
        lon, lat = (float(v) for v in args.lonlat.replace(",", " ").split())
        if args.datum == "gcj02":
            gcj = (lon, lat)
        elif args.datum == "wgs84":
            gcj = wgs84_to_gcj02(lon, lat)
        elif args.datum == "bd09ll":
            gcj = bd09_to_gcj02(lon, lat)
        else:
            gcj = bd09_to_gcj02(*bd09mc_to_bd09ll(lon, lat))
        report = {"source": "explicit-" + args.datum, "gcj02": list(gcj),
                  "wgs84": list(gcj02_to_wgs84(*gcj)),
                  "bd09ll": list(gcj02_to_bd09(*gcj)),
                  "bd09mc": list(bd09ll_to_bd09mc(*gcj02_to_bd09(*gcj)))}

    text = json.dumps(report, ensure_ascii=False)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    print(text)
    return 0 if "gcj02" in report else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
