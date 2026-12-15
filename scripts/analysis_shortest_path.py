#!/usr/bin/env python
"""Thin CLI wrapper over `engine.pipeline` (TAZ-OD-Fratar-BFW/UE traffic assignment & diagnostics)."""
import argparse
import json
import os
import sys

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from engine.pipeline import *  # noqa: E402, F401, F403
from engine.pipeline import run  # noqa: E402


def main(argv=None):
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="TAZ-OD-UE traffic assignment, Fratar balancing, and diagnostics")
    ap.add_argument("--network", help="road network JSON/GeoJSON (optional when --taz has roads_data or --only-balance)")
    ap.add_argument("--taz", help="TAZ state JSON (<stem>.json from make_taz.py) to load centroid connectors")
    ap.add_argument("--od", help="OD demand file (.omx, .json coord/zone pairs/matrix, or .csv square matrix / long table)")
    ap.add_argument("--auto-od", type=int, default=0, help="generate this many seed nodes/zones as OD")
    ap.add_argument("--trips", type=float, default=50.0)
    ap.add_argument("--speed", type=float, default=40.0)
    ap.add_argument("--capacity", type=float, default=200.0)
    ap.add_argument("--connector-speed", dest="connector_speed", type=float, default=None)
    ap.add_argument("--profile", dest="profile",
                    help="scene density profile name (cbd_high_density|urban_mixed|suburban_newtown|river_barrier_corridor) or JSON path")
    ap.add_argument("--connector-penalty-min", dest="connector_penalty_min", type=float, default=0.5)
    ap.add_argument("--connector-capacity", dest="connector_capacity", type=float, default=1500.0)
    ap.add_argument("--first-thru-node", dest="first_thru_node", type=int, default=1,
                    help="first node ID allowed for through-traffic (TNTP FIRST THRU NODE; default 1)")
    ap.add_argument("--one-way", dest="one_way", action="store_true",
                    help="treat every link as directional; default is two-way")
    ap.add_argument("--geo")
    ap.add_argument("--base")
    ap.add_argument("--width", type=int, default=3)
    ap.add_argument("--out", required=True)
    ap.add_argument("--snap-m", type=float, default=15.0,
                    help="fuse polyline ends and T-junctions within this distance (for geometry-only networks)")
    ap.add_argument("--method", default="aon", choices=["aon", "msa", "fw", "cfw", "bfw", "ue"],
                    help="aon | msa | fw | cfw | bfw | ue (ue defaults to Bi-conjugate Frank-Wolfe BFW)")
    ap.add_argument("--backend", default="auto", choices=["auto", "scipy", "python_csr"],
                    help="shortest-path backend: auto (SciPy C csgraph if available, else flat-array Python CSR)")
    ap.add_argument("--matrix-name", dest="matrix_name",
                    help="matrix table name when reading or exporting OMX (.omx) files")
    ap.add_argument("--export-omx", dest="export_omx",
                    help="optional path to export the active/Fratar-balanced OD matrix as Open Matrix (.omx)")
    ap.add_argument("--save-project", dest="save_project",
                    help="optional path to persist network, TAZ & assignment results into a SQLite TrafficProject (.sqlite)")
    ap.add_argument("--max-iter", type=int, default=60)
    ap.add_argument("--rel-gap", type=float, default=1e-3)
    ap.add_argument("--bpr-alpha", type=float, default=0.15)
    ap.add_argument("--bpr-beta", type=float, default=4.0)
    ap.add_argument("--bpr-params", dest="bpr_params",
                    help="JSON file or inline JSON of per-road-class (alpha, beta) BPR parameters")
    ap.add_argument("--fratar-targets", dest="fratar_targets",
                    help="JSON file or inline JSON {'productions':..., 'attractions':...} for Fratar pre-step")
    ap.add_argument("--only-balance", dest="only_balance", action="store_true",
                    help="run Fratar balancing only and emit balanced OD JSON/CSV without assignment")
    args = ap.parse_args(argv)
    try:
        result = run(args)
    except (ValueError, FileNotFoundError) as exc:
        raise SystemExit(str(exc)) from None
    compact = {k: v for k, v in result.items() if k not in ("records", "connector_records")}
    print(json.dumps(compact, ensure_ascii=False, allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
