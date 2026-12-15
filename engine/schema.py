#!/usr/bin/env python
"""Single canonical data contract & boundary adapters for dsh-transcad (GMNS + AequilibraE aligned).

Design goals:
1. One canonical road hierarchy enum (`RoadClass`) and one normalizer (`normalize_road_class`)
   replacing duplicated English/Chinese keyword tables across TAZ cutting, BPR lookup, SQLite
   triggers, and learned feature scoring.
2. Typed stdlib `dataclass(slots=True)` records (`NodeRecord`, `LinkRecord`, `ZoneRecord`,
   `ConnectorRecord`, `NetworkBundle`) with zero external dependencies.
3. Single boundary ingestion (`load_network`, `load_od`, `validate_bundle`) supporting:
   - GeoJSON FeatureCollection
   - Legacy JSON (`records` / `roads_data` / `links`)
   - `make_taz` state JSON (`<stem>.json`)
   - SQLite `TrafficProject` (`.sqlite`)
   - GMNS directory (`node.csv` + `link.csv` + optional `zone.csv` / `demand.csv`)
   - Open Matrix (`.omx`) & CSV (square matrix / long table) & JSON OD files
4. GMNS interoperability exporter (`export_gmns`) emitting standard `node.csv`, `link.csv`, `zone.csv`.
"""
from __future__ import annotations

import csv
import enum
import json
import math
import os
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

from .omx import OMXFile, open_omx

SCHEMA_CONTRACT_VERSION = "1.0"


class RoadClass(str, enum.Enum):
    EXPRESSWAY = "expressway"
    ARTERIAL = "arterial"
    BRIDGE = "bridge"
    COLLECTOR = "collector"
    LOCAL = "local"
    CONNECTOR = "connector"
    OTHER = "other"


_ROAD_CLASS_RULES: tuple[tuple[RoadClass, tuple[str, ...]], ...] = (
    (RoadClass.CONNECTOR, ("connector", "centroid", "连杆")),
    (RoadClass.BRIDGE, ("bridge", "tunnel", "viaduct", "跨江", "桥梁", "隧道")),
    (RoadClass.EXPRESSWAY, ("expressway", "freeway", "motorway", "highway", "interstate", "快速", "高速", "主线")),
    (RoadClass.ARTERIAL, ("arterial", "primary", "trunk", "major", "主干")),
    (RoadClass.COLLECTOR, ("collector", "secondary", "subarterial", "次干")),
    (RoadClass.LOCAL, ("local", "branch", "residential", "tertiary", "street", "支路", "街巷")),
)

_ROAD_CLASS_RANK: dict[RoadClass, float] = {
    RoadClass.EXPRESSWAY: 4.0,
    RoadClass.ARTERIAL: 3.0,
    RoadClass.BRIDGE: 3.0,
    RoadClass.COLLECTOR: 2.0,
    RoadClass.LOCAL: 1.0,
    RoadClass.CONNECTOR: 0.0,
    RoadClass.OTHER: 1.0,
}

_ROAD_CLASS_DEFAULTS: dict[RoadClass, tuple[int, float, float]] = {
    # (lanes, speed_kmh, capacity_pcu_h)
    RoadClass.EXPRESSWAY: (6, 80.0, 5200.0),
    RoadClass.ARTERIAL: (4, 50.0, 2600.0),
    RoadClass.BRIDGE: (4, 45.0, 2400.0),
    RoadClass.COLLECTOR: (2, 35.0, 1400.0),
    RoadClass.LOCAL: (2, 25.0, 900.0),
    RoadClass.CONNECTOR: (2, 20.0, 1500.0),
    RoadClass.OTHER: (2, 35.0, 1000.0),
}


def normalize_road_class(raw: Any) -> RoadClass:
    """Canonical road hierarchy classifier shared by schema, features, TAZ, BPR, and SQLite."""
    if isinstance(raw, RoadClass):
        return raw
    text = str(raw or "").strip().lower()
    if not text:
        return RoadClass.OTHER
    for rc, tokens in _ROAD_CLASS_RULES:
        if any(tok in text for tok in tokens):
            return rc
    return RoadClass.OTHER


def road_class_rank(raw: Any) -> float:
    return _ROAD_CLASS_RANK[normalize_road_class(raw)]


def is_expressway_class(raw: Any) -> bool:
    return normalize_road_class(raw) == RoadClass.EXPRESSWAY


def is_minor_class(raw: Any) -> bool:
    return normalize_road_class(raw) in (RoadClass.COLLECTOR, RoadClass.LOCAL)


def road_class_defaults(raw: Any) -> tuple[int, float, float]:
    """Return `(lanes, speed_kmh, capacity)` sensible engineering defaults for a road class."""
    return _ROAD_CLASS_DEFAULTS[normalize_road_class(raw)]


# --------------------------------------------------------------------------- Canonical Records


@dataclass(slots=True)
class NodeRecord:
    node_id: int
    x: float
    y: float
    is_thru: bool = True
    is_centroid: bool = False
    is_external: bool = False
    zone_id: int | None = None
    name: str = ""


@dataclass(slots=True)
class LinkRecord:
    link_id: str
    a_node: int
    b_node: int
    points: list[list[float]]
    road_class: RoadClass = RoadClass.OTHER
    raw_klass: str = "Road"
    lanes: int = 2
    speed_kmh: float = 40.0
    capacity: float = 1000.0
    length_m: float = 100.0
    free_flow_time_min: float | None = None
    one_way: bool = False
    bpr_alpha: float | None = None
    bpr_beta: float | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ZoneRecord:
    zone_id: int
    cx: float
    cy: float
    ring: list[list[float]] = field(default_factory=list)
    name: str = ""
    zone_type: str = "internal"
    area_km2: float = 0.0
    land_use: str = ""
    production: float = 0.0
    attraction: float = 0.0


@dataclass(slots=True)
class ConnectorRecord:
    zone_id: int
    to_node: int
    from_pt: list[float]
    to_pt: list[float]
    link_id: str = ""
    target_class: RoadClass = RoadClass.OTHER
    raw_target_klass: str = "Road"
    length_m: float = 100.0
    speed_kmh: float = 20.0
    capacity: float = 1500.0
    penalty_min: float = 0.0
    is_external: bool = False


@dataclass(slots=True)
class NetworkBundle:
    nodes: dict[int, NodeRecord] = field(default_factory=dict)
    links: list[LinkRecord] = field(default_factory=list)
    zones: list[ZoneRecord] = field(default_factory=list)
    connectors: list[ConnectorRecord] = field(default_factory=list)
    explicit_topology: bool = False
    srid: int = 4326
    source_format: str = "unknown"
    metadata: dict[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------- Helpers


def _haversine_m(p1: Sequence[float], p2: Sequence[float]) -> float:
    lon1, lat1 = float(p1[0]), float(p1[1])
    lon2, lat2 = float(p2[0]), float(p2[1])
    if abs(lon1) > 180.0 or abs(lat1) > 90.0 or abs(lon2) > 180.0 or abs(lat2) > 90.0:
        return math.hypot(lon2 - lon1, lat2 - lat1)
    r = 6371000.0
    p1r, p2r = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1r) * math.cos(p2r) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.asin(min(1.0, math.sqrt(a)))


def _polyline_length_m(pts: Sequence[Sequence[float]]) -> float:
    if len(pts) < 2:
        return 1.0
    return max(sum(_haversine_m(pts[i - 1], pts[i]) for i in range(1, len(pts))), 1.0)


def _pick(mapping: dict[str, Any], *keys: str, default: Any = None) -> Any:
    if not isinstance(mapping, dict):
        return default
    for k in keys:
        if k in mapping and mapping[k] not in (None, ""):
            return mapping[k]
    lower = {str(k).lower(): v for k, v in mapping.items()}
    for k in keys:
        kl = k.lower()
        if kl in lower and lower[kl] not in (None, ""):
            return lower[kl]
    return default


def _parse_int(val: Any) -> int | None:
    if val is None or val == "" or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    try:
        f = float(val)
        if f.is_integer():
            return int(f)
    except (TypeError, ValueError):
        pass
    return None


def _parse_float(val: Any, default: float | None = None) -> float | None:
    if val is None or val == "" or isinstance(val, bool):
        return default
    try:
        v = float(val)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def _parse_wkt_linestring(wkt: str) -> list[list[float]]:
    if not wkt:
        return []
    m = re.search(r"LINESTRING\s*\(([^)]+)\)", wkt, flags=re.IGNORECASE)
    if not m:
        return []
    pts = []
    for pair in m.group(1).split(","):
        parts = pair.strip().split()
        if len(parts) >= 2:
            pts.append([float(parts[0]), float(parts[1])])
    return pts


def _parse_wkt_polygon(wkt: str) -> list[list[float]]:
    if not wkt:
        return []
    m = re.search(r"POLYGON\s*\(\(([^)]+)\)\)", wkt, flags=re.IGNORECASE)
    if not m:
        return []
    pts = []
    for pair in m.group(1).split(","):
        parts = pair.strip().split()
        if len(parts) >= 2:
            pts.append([float(parts[0]), float(parts[1])])
    return pts


# --------------------------------------------------------------------------- Unified Loaders


def _load_gmns_directory(dir_path: str, *, default_speed: float = 40.0, default_capacity: float = 1000.0) -> NetworkBundle:
    """Load standard GMNS directory (`node.csv`, `link.csv`, optional `zone.csv`)."""
    node_csv = os.path.join(dir_path, "node.csv")
    link_csv = os.path.join(dir_path, "link.csv")
    if not (os.path.isfile(node_csv) and os.path.isfile(link_csv)):
        raise FileNotFoundError(f"GMNS directory must contain node.csv and link.csv: {dir_path}")

    nodes: dict[int, NodeRecord] = {}
    with open(node_csv, "r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            nid = _parse_int(_pick(row, "node_id", "id"))
            x = _parse_float(_pick(row, "x_coord", "x", "lon"))
            y = _parse_float(_pick(row, "y_coord", "y", "lat"))
            if nid is None or x is None or y is None:
                continue
            zid = _parse_int(_pick(row, "zone_id"))
            nodes[nid] = NodeRecord(
                node_id=nid,
                x=x,
                y=y,
                is_thru=str(_pick(row, "is_thru", default="1")).strip().lower() not in ("0", "false", "no"),
                is_centroid=zid is not None and str(_pick(row, "node_type", default="")).lower() == "centroid",
                zone_id=zid,
                name=str(_pick(row, "name", default="") or ""),
            )

    links: list[LinkRecord] = []
    with open(link_csv, "r", encoding="utf-8-sig", newline="") as fh:
        for idx, row in enumerate(csv.DictReader(fh)):
            u = _parse_int(_pick(row, "from_node_id", "from_node", "a_node"))
            v = _parse_int(_pick(row, "to_node_id", "to_node", "b_node"))
            if u is None or v is None or u == v:
                continue
            geom = str(_pick(row, "geometry", "geometry_wkt", default="") or "")
            pts = _parse_wkt_linestring(geom)
            if len(pts) < 2 and u in nodes and v in nodes:
                pts = [[nodes[u].x, nodes[u].y], [nodes[v].x, nodes[v].y]]
            if len(pts) < 2:
                continue
            raw_klass = str(_pick(row, "facility_type", "link_type_name", "klass", "road_class", default="Road"))
            rc = normalize_road_class(raw_klass)
            d_lanes, d_spd, d_cap = road_class_defaults(rc)
            lanes = max(1, int(_parse_float(_pick(row, "lanes"), float(d_lanes)) or d_lanes))
            spd = float(_parse_float(_pick(row, "free_speed", "speed_kmh", "speed"), default_speed) or d_spd)
            cap = float(_parse_float(_pick(row, "capacity"), default_capacity) or d_cap)
            length_m = float(_parse_float(_pick(row, "length", "length_m"), _polyline_length_m(pts)) or _polyline_length_m(pts))
            fft = _parse_float(_pick(row, "free_flow_time", "vdf_fftt"))
            alpha = _parse_float(_pick(row, "bpr_alpha", "vdf_alpha", "alpha"))
            beta = _parse_float(_pick(row, "bpr_beta", "vdf_beta", "beta"))
            directed = str(_pick(row, "directed", "one_way", default="1")).strip().lower() in ("1", "true", "yes")
            lid = str(_pick(row, "link_id", "id", default=f"L{idx + 1}"))
            links.append(LinkRecord(
                link_id=lid,
                a_node=u,
                b_node=v,
                points=pts,
                road_class=rc,
                raw_klass=raw_klass,
                lanes=lanes,
                speed_kmh=max(spd, 1.0),
                capacity=max(cap, 1.0),
                length_m=max(length_m, 1.0),
                free_flow_time_min=fft if (fft is not None and fft > 0) else None,
                one_way=directed,
                bpr_alpha=alpha,
                bpr_beta=beta,
            ))

    zones: list[ZoneRecord] = []
    zone_csv = os.path.join(dir_path, "zone.csv")
    if os.path.isfile(zone_csv):
        with open(zone_csv, "r", encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                zid = _parse_int(_pick(row, "zone_id", "id"))
                cx = _parse_float(_pick(row, "x_coord", "cx", "x", "lon"))
                cy = _parse_float(_pick(row, "y_coord", "cy", "y", "lat"))
                if zid is None or cx is None or cy is None:
                    continue
                ring = _parse_wkt_polygon(str(_pick(row, "geometry", "geometry_wkt", default="") or ""))
                zones.append(ZoneRecord(
                    zone_id=zid,
                    cx=cx,
                    cy=cy,
                    ring=ring,
                    name=str(_pick(row, "name", default=f"Zone_{zid}")),
                    zone_type="external" if str(_pick(row, "zone_type", default="internal")).lower() == "external" else "internal",
                    area_km2=float(_parse_float(_pick(row, "area_km2"), 0.0) or 0.0),
                    land_use=str(_pick(row, "land_use", default="") or ""),
                    production=float(_parse_float(_pick(row, "production", "prod"), 0.0) or 0.0),
                    attraction=float(_parse_float(_pick(row, "attraction", "attr"), 0.0) or 0.0),
                ))

    return NetworkBundle(
        nodes=nodes,
        links=links,
        zones=zones,
        connectors=[],
        explicit_topology=True,
        source_format="gmns",
        metadata={"dir": os.path.abspath(dir_path)},
    )


def _load_sqlite_project(db_path: str) -> NetworkBundle:
    from .project import TrafficProject

    with TrafficProject(db_path) as proj:
        nodes = {
            int(r["node_id"]): NodeRecord(
                node_id=int(r["node_id"]),
                x=float(r["x"]),
                y=float(r["y"]),
                is_thru=bool(r["is_thru"]),
                is_centroid=bool(r["is_centroid"]),
                is_external=bool(r["is_external"]),
                zone_id=int(r["zone_id"]) if r["zone_id"] is not None else None,
                name=str(r["name"] or ""),
            )
            for r in proj.conn.execute("SELECT * FROM nodes ORDER BY node_id").fetchall()
        }
        links = []
        for r in proj.conn.execute("SELECT * FROM links WHERE is_connector = 0 ORDER BY rowid").fetchall():
            pts = json.loads(r["geometry_json"]) if r["geometry_json"] else _parse_wkt_linestring(r["geometry_wkt"] or "")
            if len(pts) < 2 and int(r["a_node"]) in nodes and int(r["b_node"]) in nodes:
                na, nb = nodes[int(r["a_node"])], nodes[int(r["b_node"])]
                pts = [[na.x, na.y], [nb.x, nb.y]]
            raw_klass = str(r["klass"] or "Road")
            links.append(LinkRecord(
                link_id=str(r["link_id"]),
                a_node=int(r["a_node"]),
                b_node=int(r["b_node"]),
                points=pts,
                road_class=normalize_road_class(raw_klass),
                raw_klass=raw_klass,
                lanes=int(r["lanes"]),
                speed_kmh=float(r["speed_kmh"]),
                capacity=float(r["capacity"]),
                length_m=float(r["length_m"]),
                free_flow_time_min=float(r["free_flow_time_min"]) if r["free_flow_time_min"] is not None else None,
                one_way=int(r["direction"]) != 0,
                bpr_alpha=float(r["bpr_alpha"]),
                bpr_beta=float(r["bpr_beta"]),
            ))
        zones = [
            ZoneRecord(
                zone_id=int(r["zone_id"]),
                cx=float(r["cx"]),
                cy=float(r["cy"]),
                ring=json.loads(r["geometry_json"]) if r["geometry_json"] else _parse_wkt_polygon(r["geometry_wkt"] or ""),
                name=str(r["name"] or ""),
                zone_type=str(r["zone_type"] or "internal"),
                area_km2=float(r["area_km2"] or 0.0),
                land_use=str(r["land_use"] or ""),
                production=float(r["production"] or 0.0),
                attraction=float(r["attraction"] or 0.0),
            )
            for r in proj.conn.execute("SELECT * FROM zones ORDER BY zone_id").fetchall()
        ]
        z_xy = {z.zone_id: [z.cx, z.cy] for z in zones}
        connectors = []
        for r in proj.conn.execute("SELECT * FROM connectors ORDER BY connector_id").fetchall():
            zid = int(r["zone_id"])
            tnid = int(r["to_node"])
            nrec = nodes.get(tnid)
            raw_tk = str(r["target_klass"] or "Road")
            connectors.append(ConnectorRecord(
                zone_id=zid,
                to_node=tnid,
                from_pt=list(z_xy.get(zid, [0.0, 0.0])),
                to_pt=[nrec.x, nrec.y] if nrec else [0.0, 0.0],
                link_id=str(r["link_id"] or ""),
                target_class=normalize_road_class(raw_tk),
                raw_target_klass=raw_tk,
                length_m=float(r["length_m"]),
                speed_kmh=float(r["speed_kmh"]),
                capacity=float(r["capacity"]),
                penalty_min=float(r["penalty_min"]),
                is_external=bool(r["is_external"]),
            ))
        explicit = proj.get_meta("explicit_topology", "1") == "1"
        srid = int(proj.get_meta("srid", "4326"))
        return NetworkBundle(
            nodes=nodes,
            links=links,
            zones=zones,
            connectors=connectors,
            explicit_topology=explicit,
            srid=srid,
            source_format="sqlite",
            metadata={"db_path": os.path.abspath(db_path)},
        )


def load_network(
    source: str | dict[str, Any] | NetworkBundle,
    *,
    taz_source: str | dict[str, Any] | None = None,
    default_speed: float = 40.0,
    default_capacity: float = 1000.0,
    one_way: bool = False,
) -> NetworkBundle:
    """Single canonical boundary loader for all supported network & TAZ formats."""
    if isinstance(source, NetworkBundle):
        return source

    if isinstance(source, str):
        if os.path.isdir(source):
            return _load_gmns_directory(source, default_speed=default_speed, default_capacity=default_capacity)
        if not os.path.exists(source):
            raise FileNotFoundError(f"network source not found: {source}")
        if source.lower().endswith((".sqlite", ".db", ".sqlite3")):
            return _load_sqlite_project(source)
        with open(source, "r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
        src_hint = os.path.abspath(source)
    elif isinstance(source, dict):
        data = source
        src_hint = "<memory>"
    else:
        raise TypeError(f"unsupported network source type: {type(source).__name__}")

    taz_data: dict[str, Any] = {}
    if isinstance(taz_source, str) and taz_source:
        with open(taz_source, "r", encoding="utf-8-sig") as fh:
            taz_data = json.load(fh)
    elif isinstance(taz_source, dict):
        taz_data = taz_source
    elif isinstance(data, dict) and ("zones_data" in data or "connectors_data" in data):
        taz_data = data

    raw_items: list[dict[str, Any]] = []
    src_format = "json"
    if isinstance(data, dict) and data.get("type") == "FeatureCollection":
        src_format = "geojson"
        for idx, feat in enumerate(data.get("features") or []):
            geom = feat.get("geometry") or {}
            props = dict(feat.get("properties") or {})
            gtype = geom.get("type")
            if gtype == "LineString":
                pts = geom.get("coordinates") or []
            elif gtype == "MultiLineString":
                pts = (geom.get("coordinates") or [[]])[0]
            else:
                continue
            if len(pts) >= 2:
                props["points"] = pts
                props.setdefault("id", _pick(props, "id", "ID", "link_id", default=f"L{idx + 1}"))
                raw_items.append(props)
    elif isinstance(data, dict):
        # Supports make_routes spec (`nodes` + `links`), analysis (`records`), make_taz (`roads_data`), `polylines`
        nodes_lookup: dict[Any, list[float]] = {}
        if isinstance(data.get("nodes"), dict):
            for nk, nv in data["nodes"].items():
                if isinstance(nv, (list, tuple)) and len(nv) >= 2:
                    nodes_lookup[nk] = [float(nv[0]), float(nv[1])]
                    ni = _parse_int(nk)
                    if ni is not None:
                        nodes_lookup[ni] = [float(nv[0]), float(nv[1])]
        elif isinstance(data.get("nodes"), list):
            for item in data["nodes"]:
                if isinstance(item, dict) and "id" in item:
                    x = _parse_float(_pick(item, "lon", "x"))
                    y = _parse_float(_pick(item, "lat", "y"))
                    if x is not None and y is not None:
                        nodes_lookup[item["id"]] = [x, y]
                        nodes_lookup[str(item["id"])] = [x, y]

        recs = data.get("records") or data.get("roads_data") or data.get("links") or []
        if recs:
            src_format = "taz_bundle" if "roads_data" in data else "records"
            for idx, rec in enumerate(recs):
                if not isinstance(rec, dict):
                    continue
                pts = rec.get("points") or rec.get("via") or []
                if len(pts) < 2 and nodes_lookup:
                    u_k = _pick(rec, "from", "from_node", "a_node")
                    v_k = _pick(rec, "to", "to_node", "b_node")
                    if u_k in nodes_lookup and v_k in nodes_lookup:
                        pts = [nodes_lookup[u_k], nodes_lookup[v_k]]
                if len(pts) >= 2:
                    item = dict(rec)
                    item["points"] = pts
                    item.setdefault("id", _pick(item, "id", "ID", "link_id", default=f"L{idx + 1}"))
                    raw_items.append(item)
        elif data.get("polylines"):
            src_format = "polylines"
            for idx, pl in enumerate(data["polylines"]):
                pts = pl.get("points") if isinstance(pl, dict) else pl
                if isinstance(pts, list) and len(pts) >= 2:
                    raw_items.append({"id": f"L{idx + 1}", "points": pts})

    explicit = bool(raw_items) and all(
        _parse_int(_pick(r, "from_node", "a_node", "from_node_id")) is not None
        and _parse_int(_pick(r, "to_node", "b_node", "to_node_id")) is not None
        for r in raw_items
    )

    nodes: dict[int, NodeRecord] = {}
    coord_to_nid: dict[tuple[float, float], int] = {}
    next_nid = 1

    def _coord_node(pt: Sequence[float]) -> int:
        nonlocal next_nid
        k = (round(float(pt[0]), 6), round(float(pt[1]), 6))
        if k not in coord_to_nid:
            while next_nid in nodes:
                next_nid += 1
            coord_to_nid[k] = next_nid
            nodes[next_nid] = NodeRecord(node_id=next_nid, x=float(pt[0]), y=float(pt[1]))
            next_nid += 1
        return coord_to_nid[k]

    links: list[LinkRecord] = []
    for idx, rec in enumerate(raw_items):
        pts = [[float(p[0]), float(p[1])] for p in rec["points"]]
        if explicit:
            u = _parse_int(_pick(rec, "from_node", "a_node", "from_node_id"))
            v = _parse_int(_pick(rec, "to_node", "b_node", "to_node_id"))
            assert u is not None and v is not None
            nodes.setdefault(u, NodeRecord(node_id=u, x=pts[0][0], y=pts[0][1]))
            nodes.setdefault(v, NodeRecord(node_id=v, x=pts[-1][0], y=pts[-1][1]))
        else:
            u = _coord_node(pts[0])
            v = _coord_node(pts[-1])
        if u == v:
            continue
        raw_klass = str(_pick(rec, "klass", "road_class", "class", "CLASS", "facility_type", default="Road"))
        rc = normalize_road_class(raw_klass)
        d_lanes, d_spd, d_cap = road_class_defaults(rc)
        lanes = max(1, int(_parse_float(_pick(rec, "lanes"), float(d_lanes)) or d_lanes))
        spd = float(_parse_float(_pick(rec, "speed", "speed_kmh", "free_speed"), default_speed) or default_speed)
        cap = float(_parse_float(_pick(rec, "capacity", "CAP"), default_capacity) or default_capacity)
        fft = _parse_float(_pick(rec, "free_flow_time", "fft"))
        alpha = _parse_float(_pick(rec, "bpr_alpha", "alpha"))
        beta = _parse_float(_pick(rec, "bpr_beta", "beta"))
        ow = bool(one_way or rec.get("one_way") is True or str(rec.get("one_way", "")).lower() == "true")
        lid = str(_pick(rec, "id", "ID", "link_id", default=f"L{idx + 1}"))
        links.append(LinkRecord(
            link_id=lid,
            a_node=u,
            b_node=v,
            points=pts,
            road_class=rc,
            raw_klass=raw_klass,
            lanes=lanes,
            speed_kmh=max(spd, 1.0),
            capacity=max(cap, 1.0),
            length_m=_polyline_length_m(pts),
            free_flow_time_min=fft if (fft is not None and fft > 0) else None,
            one_way=ow,
            bpr_alpha=alpha,
            bpr_beta=beta,
        ))

    zones: list[ZoneRecord] = []
    for z in taz_data.get("zones_data") or []:
        zid = _parse_int(_pick(z, "id", "zone_id"))
        if zid is None:
            continue
        cx = _parse_float(_pick(z, "cx"), z["centroid"][0] if isinstance(z.get("centroid"), (list, tuple)) else None)
        cy = _parse_float(_pick(z, "cy"), z["centroid"][1] if isinstance(z.get("centroid"), (list, tuple)) else None)
        if cx is None or cy is None:
            continue
        is_ext = bool(z.get("is_external")) or str(z.get("type", "")).lower() == "external"
        zones.append(ZoneRecord(
            zone_id=zid,
            cx=cx,
            cy=cy,
            ring=[[float(p[0]), float(p[1])] for p in (z.get("ring") or [])],
            name=str(z.get("name") or f"Zone_{zid}"),
            zone_type="external" if is_ext else "internal",
            area_km2=float(_parse_float(z.get("area_km2"), 0.0) or 0.0),
            land_use=str(z.get("land_use") or ""),
            production=float(_parse_float(_pick(z, "prod", "production"), 0.0) or 0.0),
            attraction=float(_parse_float(_pick(z, "attr", "attraction"), 0.0) or 0.0),
        ))

    connectors: list[ConnectorRecord] = []
    node_items = list(nodes.values())
    for c in taz_data.get("connectors_data") or []:
        zid = _parse_int(c.get("zone_id"))
        if zid is None:
            continue
        to_nid = _parse_int(c.get("to_node"))
        to_pt = list(c.get("to") or [])
        if (to_nid is None or to_nid not in nodes) and to_pt and node_items:
            nearest = min(node_items, key=lambda n: (n.x - float(to_pt[0])) ** 2 + (n.y - float(to_pt[1])) ** 2)
            to_nid = nearest.node_id
        if to_nid is None:
            continue
        from_pt = list(c.get("from") or [0.0, 0.0])
        if not to_pt and to_nid in nodes:
            to_pt = [nodes[to_nid].x, nodes[to_nid].y]
        raw_tk = str(_pick(c, "link_klass", "target_klass", default="Road"))
        connectors.append(ConnectorRecord(
            zone_id=zid,
            to_node=to_nid,
            from_pt=[float(from_pt[0]), float(from_pt[1])],
            to_pt=[float(to_pt[0]), float(to_pt[1])],
            link_id=str(c.get("link_id") or ""),
            target_class=normalize_road_class(raw_tk),
            raw_target_klass=raw_tk,
            length_m=_haversine_m(from_pt, to_pt) if (len(from_pt) >= 2 and len(to_pt) >= 2) else 100.0,
            is_external=bool(c.get("is_external")),
        ))

    return NetworkBundle(
        nodes=nodes,
        links=links,
        zones=zones,
        connectors=connectors,
        explicit_topology=explicit,
        source_format=src_format,
        metadata={"source": src_hint},
    )


def load_od(source: str | OMXFile, *, matrix_name: str | None = None) -> OMXFile:
    """Single canonical OD loader normalizing .omx / CSV (square or long) / JSON / GMNS demand.csv into OMXFile."""
    if isinstance(source, OMXFile):
        return source
    if not isinstance(source, str):
        raise TypeError(f"unsupported OD source type: {type(source).__name__}")
    if os.path.isdir(source):
        cand = os.path.join(source, "demand.csv")
        if not os.path.isfile(cand):
            raise FileNotFoundError(f"no demand.csv found inside GMNS directory: {source}")
        source = cand
    if not os.path.exists(source):
        raise FileNotFoundError(f"OD file not found: {source}")
    ext = os.path.splitext(source)[1].lower()
    mname = matrix_name or "trips"
    if ext in (".omx", ".omxz"):
        return open_omx(source)
    if ext == ".csv":
        return OMXFile.from_csv(source, matrix_name=mname)
    return OMXFile.from_json(source, matrix_name=mname)


def validate_bundle(bundle: NetworkBundle) -> dict[str, Any]:
    """Centralized pre-flight contract & physical invariant validator for a NetworkBundle."""
    errors: list[str] = []
    warnings: list[str] = []
    if not bundle.links:
        errors.append("network bundle contains zero links")
    for nid, n in bundle.nodes.items():
        if not (math.isfinite(n.x) and math.isfinite(n.y)):
            errors.append(f"node {nid} has non-finite coordinates ({n.x}, {n.y})")
    for lk in bundle.links:
        if lk.a_node not in bundle.nodes or lk.b_node not in bundle.nodes:
            errors.append(f"link {lk.link_id} references missing node ({lk.a_node} -> {lk.b_node})")
        if lk.a_node == lk.b_node:
            errors.append(f"link {lk.link_id} is a self-loop on node {lk.a_node}")
        if lk.capacity <= 0 or lk.speed_kmh <= 0 or lk.length_m <= 0:
            errors.append(f"link {lk.link_id} has non-positive cap/speed/length")
        if lk.bpr_alpha is not None and lk.bpr_alpha < 0:
            errors.append(f"link {lk.link_id} has negative bpr_alpha={lk.bpr_alpha}")
        if lk.bpr_beta is not None and lk.bpr_beta <= 0:
            errors.append(f"link {lk.link_id} has non-positive bpr_beta={lk.bpr_beta}")
    for c in bundle.connectors:
        if not c.is_external and c.target_class == RoadClass.EXPRESSWAY:
            warnings.append(f"internal connector for zone {c.zone_id} targets Expressway")
    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "counts": {
            "nodes": len(bundle.nodes),
            "links": len(bundle.links),
            "zones": len(bundle.zones),
            "connectors": len(bundle.connectors),
        },
        "explicit_topology": bundle.explicit_topology,
        "source_format": bundle.source_format,
    }


def export_gmns(bundle: NetworkBundle, out_dir: str) -> dict[str, Any]:
    """Export a NetworkBundle to standard GMNS CSV files (`node.csv`, `link.csv`, optional `zone.csv`)."""
    os.makedirs(out_dir, exist_ok=True)
    node_path = os.path.join(out_dir, "node.csv")
    link_path = os.path.join(out_dir, "link.csv")
    zone_path = os.path.join(out_dir, "zone.csv")

    with open(node_path, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["node_id", "x_coord", "y_coord", "zone_id", "is_thru", "name"])
        for nid in sorted(bundle.nodes):
            n = bundle.nodes[nid]
            w.writerow([n.node_id, round(n.x, 7), round(n.y, 7), "" if n.zone_id is None else n.zone_id, 1 if n.is_thru else 0, n.name])

    with open(link_path, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow([
            "link_id", "from_node_id", "to_node_id", "directed", "length", "lanes",
            "free_speed", "capacity", "facility_type", "free_flow_time", "bpr_alpha", "bpr_beta", "geometry",
        ])
        for lk in bundle.links:
            coords = ", ".join(f"{p[0]:.7f} {p[1]:.7f}" for p in lk.points)
            wkt = f"LINESTRING({coords})" if coords else ""
            w.writerow([
                lk.link_id, lk.a_node, lk.b_node, 1 if lk.one_way else 0, round(lk.length_m, 3),
                lk.lanes, round(lk.speed_kmh, 2), round(lk.capacity, 2), lk.road_class.value,
                "" if lk.free_flow_time_min is None else round(lk.free_flow_time_min, 6),
                "" if lk.bpr_alpha is None else lk.bpr_alpha,
                "" if lk.bpr_beta is None else lk.bpr_beta,
                wkt,
            ])

    written = {"node_csv": os.path.abspath(node_path), "link_csv": os.path.abspath(link_path)}
    if bundle.zones:
        with open(zone_path, "w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["zone_id", "name", "zone_type", "x_coord", "y_coord", "area_km2", "land_use", "production", "attraction", "geometry"])
            for z in bundle.zones:
                wkt = ""
                if z.ring:
                    pts = list(z.ring)
                    if pts[0] != pts[-1]:
                        pts.append(pts[0])
                    wkt = "POLYGON((" + ", ".join(f"{p[0]:.7f} {p[1]:.7f}" for p in pts) + "))"
                w.writerow([
                    z.zone_id, z.name, z.zone_type, round(z.cx, 7), round(z.cy, 7),
                    round(z.area_km2, 6), z.land_use, round(z.production, 4), round(z.attraction, 4), wkt,
                ])
        written["zone_csv"] = os.path.abspath(zone_path)

    return {
        "ok": True,
        "out_dir": os.path.abspath(out_dir),
        "nodes": len(bundle.nodes),
        "links": len(bundle.links),
        "zones": len(bundle.zones),
        **written,
    }
