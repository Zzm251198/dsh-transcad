#!/usr/bin/env python
"""Thin CLI wrapper over `engine.taz` (pure in-process TAZ cutting, centroid & connector engine)."""
import argparse
import json
import os
import sys

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from engine.taz import *  # noqa: E402, F401, F403
from engine.taz import run  # noqa: E402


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

    try:
        report = run(args)
    except (ValueError, FileNotFoundError) as exc:
        raise SystemExit(str(exc)) from None
    compact = {k: v for k, v in report.items() if k not in ("zones_data", "roads_data", "connectors_data")}
    print(json.dumps(compact, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
