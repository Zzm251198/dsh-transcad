#!/usr/bin/env python
"""AequilibraE-inspired SQLite single-file transport model project with topological triggers.

Enforces relational & topological integrity directly inside SQLite via foreign keys,
CHECK constraints, and BEFORE/AFTER triggers:
- No dangling links (a_node / b_node must exist in `nodes`; deleting referenced nodes is blocked)
- No self-loops (a_node != b_node)
- Automatic node-coordinate -> link endpoint geometry & timestamp synchronization
- Hard topological guardrail: internal zone connectors cannot attach to Expressway/Freeway links
  or expressway-only nodes (mirrors human transport planner rule #6)
- Transactional persistence of assignment runs & link flows (`assignment_runs`, `link_flows`)

Zero external dependencies: relies purely on Python stdlib `sqlite3` + `json` + `math`.
Geometry is stored in both SpatiaLite-compatible WKT (`geometry_wkt`) and GeoJSON (`geometry_json`).
"""
from __future__ import annotations

import datetime as _dt
import json
import math
import os
import sqlite3
from typing import Any, Iterable

SCHEMA_VERSION = "1.0.0"

_EXPRESSWAY_SQL_TOKENS = (
    "expressway",
    "freeway",
    "motorway",
    "highway",
    "interstate",
    "快速路",
    "高速",
    "高速公路",
)


def _utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _haversine_m(p1: tuple[float, float], p2: tuple[float, float]) -> float:
    lon1, lat1 = float(p1[0]), float(p1[1])
    lon2, lat2 = float(p2[0]), float(p2[1])
    # Fallback to Euclidean when coordinates are clearly local planar meters rather than WGS84 degrees
    if abs(lon1) > 180.0 or abs(lat1) > 90.0 or abs(lon2) > 180.0 or abs(lat2) > 90.0:
        return math.hypot(lon2 - lon1, lat2 - lat1)
    r = 6371000.0
    p1r, p2r = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1r) * math.cos(p2r) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.asin(min(1.0, math.sqrt(a)))


def _linestring_wkt(pts: Iterable[Iterable[float]]) -> str:
    coords = ", ".join(f"{float(p[0]):.7f} {float(p[1]):.7f}" for p in pts)
    return f"LINESTRING({coords})"


def _polygon_wkt(ring: Iterable[Iterable[float]]) -> str:
    pts = [list(p) for p in ring]
    if pts and pts[0] != pts[-1]:
        pts.append(pts[0])
    coords = ", ".join(f"{float(p[0]):.7f} {float(p[1]):.7f}" for p in pts)
    return f"POLYGON(({coords}))"


def _parse_int_id(val: Any) -> int | None:
    if val is None or val == "":
        return None
    if isinstance(val, bool):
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


SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS project_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS nodes (
    node_id INTEGER PRIMARY KEY,
    x REAL NOT NULL,
    y REAL NOT NULL,
    is_centroid INTEGER NOT NULL DEFAULT 0 CHECK(is_centroid IN (0, 1)),
    is_external INTEGER NOT NULL DEFAULT 0 CHECK(is_external IN (0, 1)),
    is_thru INTEGER NOT NULL DEFAULT 1 CHECK(is_thru IN (0, 1)),
    zone_id INTEGER,
    name TEXT DEFAULT '',
    geometry_wkt TEXT GENERATED ALWAYS AS (printf('POINT(%.7f %.7f)', x, y)) VIRTUAL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS zones (
    zone_id INTEGER PRIMARY KEY,
    name TEXT DEFAULT '',
    zone_type TEXT NOT NULL DEFAULT 'internal' CHECK(zone_type IN ('internal', 'external')),
    land_use TEXT DEFAULT '',
    area_km2 REAL DEFAULT 0.0 CHECK(area_km2 >= 0.0),
    cx REAL NOT NULL,
    cy REAL NOT NULL,
    production REAL NOT NULL DEFAULT 0.0,
    attraction REAL NOT NULL DEFAULT 0.0,
    geometry_wkt TEXT DEFAULT '',
    geometry_json TEXT DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS links (
    link_id TEXT PRIMARY KEY,
    a_node INTEGER NOT NULL REFERENCES nodes(node_id) ON DELETE RESTRICT ON UPDATE CASCADE,
    b_node INTEGER NOT NULL REFERENCES nodes(node_id) ON DELETE RESTRICT ON UPDATE CASCADE,
    direction INTEGER NOT NULL DEFAULT 0 CHECK(direction IN (-1, 0, 1)),
    klass TEXT NOT NULL DEFAULT 'Road',
    lanes INTEGER NOT NULL DEFAULT 2 CHECK(lanes > 0),
    speed_kmh REAL NOT NULL DEFAULT 40.0 CHECK(speed_kmh > 0.0),
    capacity REAL NOT NULL DEFAULT 1000.0 CHECK(capacity > 0.0),
    length_m REAL NOT NULL CHECK(length_m > 0.0),
    free_flow_time_min REAL CHECK(free_flow_time_min IS NULL OR free_flow_time_min > 0.0),
    bpr_alpha REAL NOT NULL DEFAULT 0.15 CHECK(bpr_alpha >= 0.0),
    bpr_beta REAL NOT NULL DEFAULT 4.0 CHECK(bpr_beta > 0.0),
    is_connector INTEGER NOT NULL DEFAULT 0 CHECK(is_connector IN (0, 1)),
    geometry_wkt TEXT DEFAULT '',
    geometry_json TEXT DEFAULT '',
    updated_at TEXT NOT NULL,
    CHECK(a_node != b_node)
);

CREATE TABLE IF NOT EXISTS connectors (
    connector_id INTEGER PRIMARY KEY AUTOINCREMENT,
    zone_id INTEGER NOT NULL REFERENCES zones(zone_id) ON DELETE CASCADE ON UPDATE CASCADE,
    to_node INTEGER NOT NULL REFERENCES nodes(node_id) ON DELETE RESTRICT ON UPDATE CASCADE,
    link_id TEXT DEFAULT '',
    target_klass TEXT NOT NULL DEFAULT 'Road',
    length_m REAL NOT NULL CHECK(length_m > 0.0),
    speed_kmh REAL NOT NULL DEFAULT 20.0 CHECK(speed_kmh > 0.0),
    capacity REAL NOT NULL DEFAULT 1500.0 CHECK(capacity > 0.0),
    penalty_min REAL NOT NULL DEFAULT 0.0 CHECK(penalty_min >= 0.0),
    is_external INTEGER NOT NULL DEFAULT 0 CHECK(is_external IN (0, 1)),
    geometry_wkt TEXT DEFAULT '',
    updated_at TEXT NOT NULL,
    UNIQUE(zone_id, to_node)
);

CREATE TABLE IF NOT EXISTS assignment_runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_name TEXT NOT NULL,
    method TEXT NOT NULL,
    backend TEXT NOT NULL,
    iterations INTEGER NOT NULL,
    relative_gap REAL NOT NULL,
    converged INTEGER NOT NULL CHECK(converged IN (0, 1)),
    total_flow REAL NOT NULL,
    max_vc REAL NOT NULL,
    elapsed_ms REAL NOT NULL DEFAULT 0.0,
    metadata_json TEXT DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS link_flows (
    run_id INTEGER NOT NULL REFERENCES assignment_runs(run_id) ON DELETE CASCADE,
    link_id TEXT NOT NULL REFERENCES links(link_id) ON DELETE CASCADE,
    flow_ab REAL NOT NULL,
    flow_ba REAL NOT NULL,
    flow_tot REAL NOT NULL,
    vc REAL NOT NULL,
    congested_time_min REAL NOT NULL,
    los TEXT NOT NULL,
    PRIMARY KEY(run_id, link_id)
);

CREATE TABLE IF NOT EXISTS turn_penalties (
    from_link TEXT NOT NULL REFERENCES links(link_id) ON DELETE CASCADE,
    to_link TEXT NOT NULL REFERENCES links(link_id) ON DELETE CASCADE,
    penalty_sec REAL NOT NULL DEFAULT 0.0 CHECK(penalty_sec >= 0.0),
    prohibited INTEGER NOT NULL DEFAULT 0 CHECK(prohibited IN (0, 1)),
    updated_at TEXT NOT NULL,
    PRIMARY KEY(from_link, to_link)
);

CREATE INDEX IF NOT EXISTS idx_links_ab ON links(a_node, b_node);
CREATE INDEX IF NOT EXISTS idx_links_klass ON links(klass);
CREATE INDEX IF NOT EXISTS idx_connectors_zone ON connectors(zone_id);
CREATE INDEX IF NOT EXISTS idx_connectors_node ON connectors(to_node);
CREATE INDEX IF NOT EXISTS idx_link_flows_run ON link_flows(run_id);

-- ---------------------------------------------------------------------------
-- Topological Integrity Triggers (AequilibraE-style DB-enforced guarantees)
-- ---------------------------------------------------------------------------

-- 1. Explicitly reject deleting a node still referenced by any link or connector
CREATE TRIGGER IF NOT EXISTS trg_nodes_block_delete_in_use
BEFORE DELETE ON nodes
BEGIN
    SELECT CASE
        WHEN EXISTS (SELECT 1 FROM links WHERE a_node = OLD.node_id OR b_node = OLD.node_id)
        THEN RAISE(ABORT, 'TOPOLOGY_VIOLATION: cannot delete node referenced by links')
    END;
    SELECT CASE
        WHEN EXISTS (SELECT 1 FROM connectors WHERE to_node = OLD.node_id)
        THEN RAISE(ABORT, 'TOPOLOGY_VIOLATION: cannot delete node referenced by connectors')
    END;
END;

-- 2. Sync adjacent 2-point link geometries & timestamps when a node moves
CREATE TRIGGER IF NOT EXISTS trg_nodes_sync_links_after_move
AFTER UPDATE OF x, y ON nodes
WHEN OLD.x != NEW.x OR OLD.y != NEW.y
BEGIN
    UPDATE links
    SET
        geometry_wkt = CASE
            WHEN geometry_json = '' OR json_array_length(geometry_json) = 2 THEN
                printf(
                    'LINESTRING(%.7f %.7f, %.7f %.7f)',
                    (SELECT x FROM nodes WHERE node_id = links.a_node),
                    (SELECT y FROM nodes WHERE node_id = links.a_node),
                    (SELECT x FROM nodes WHERE node_id = links.b_node),
                    (SELECT y FROM nodes WHERE node_id = links.b_node)
                )
            ELSE geometry_wkt
        END,
        geometry_json = CASE
            WHEN geometry_json = '' OR json_array_length(geometry_json) = 2 THEN
                printf(
                    '[[%.7f, %.7f], [%.7f, %.7f]]',
                    (SELECT x FROM nodes WHERE node_id = links.a_node),
                    (SELECT y FROM nodes WHERE node_id = links.a_node),
                    (SELECT x FROM nodes WHERE node_id = links.b_node),
                    (SELECT y FROM nodes WHERE node_id = links.b_node)
                )
            ELSE geometry_json
        END,
        updated_at = NEW.updated_at
    WHERE a_node = NEW.node_id OR b_node = NEW.node_id;

    UPDATE connectors
    SET
        geometry_wkt = printf(
            'LINESTRING(%.7f %.7f, %.7f %.7f)',
            (SELECT cx FROM zones WHERE zone_id = connectors.zone_id),
            (SELECT cy FROM zones WHERE zone_id = connectors.zone_id),
            NEW.x,
            NEW.y
        ),
        updated_at = NEW.updated_at
    WHERE to_node = NEW.node_id;
END;

-- 3. Reject internal connectors attaching directly to Expressway / Freeway classes
CREATE TRIGGER IF NOT EXISTS trg_connectors_forbid_expressway_ins
BEFORE INSERT ON connectors
WHEN NEW.is_external = 0
BEGIN
    SELECT CASE
        WHEN lower(NEW.target_klass) LIKE '%expressway%'
          OR lower(NEW.target_klass) LIKE '%freeway%'
          OR lower(NEW.target_klass) LIKE '%motorway%'
          OR lower(NEW.target_klass) LIKE '%highway%'
          OR lower(NEW.target_klass) LIKE '%interstate%'
          OR NEW.target_klass LIKE '%快速%'
          OR NEW.target_klass LIKE '%高速%'
          OR NEW.target_klass LIKE '%主线%'
        THEN RAISE(ABORT, 'TOPOLOGY_VIOLATION: internal connector cannot attach directly to expressway/freeway')
    END;
    SELECT CASE
        WHEN EXISTS (
            SELECT 1 FROM links
            WHERE is_connector = 0 AND (a_node = NEW.to_node OR b_node = NEW.to_node)
        )
        AND NOT EXISTS (
            SELECT 1 FROM links
            WHERE is_connector = 0
              AND (a_node = NEW.to_node OR b_node = NEW.to_node)
              AND lower(klass) NOT LIKE '%expressway%'
              AND lower(klass) NOT LIKE '%freeway%'
              AND lower(klass) NOT LIKE '%motorway%'
              AND lower(klass) NOT LIKE '%highway%'
              AND lower(klass) NOT LIKE '%interstate%'
              AND klass NOT LIKE '%快速%'
              AND klass NOT LIKE '%高速%'
              AND klass NOT LIKE '%主线%'
        )
        THEN RAISE(ABORT, 'TOPOLOGY_VIOLATION: internal connector target node only touches expressway/freeway links')
    END;
END;

CREATE TRIGGER IF NOT EXISTS trg_connectors_forbid_expressway_upd
BEFORE UPDATE OF to_node, target_klass, is_external ON connectors
WHEN NEW.is_external = 0
BEGIN
    SELECT CASE
        WHEN lower(NEW.target_klass) LIKE '%expressway%'
          OR lower(NEW.target_klass) LIKE '%freeway%'
          OR lower(NEW.target_klass) LIKE '%motorway%'
          OR lower(NEW.target_klass) LIKE '%highway%'
          OR lower(NEW.target_klass) LIKE '%interstate%'
          OR NEW.target_klass LIKE '%快速%'
          OR NEW.target_klass LIKE '%高速%'
          OR NEW.target_klass LIKE '%主线%'
        THEN RAISE(ABORT, 'TOPOLOGY_VIOLATION: internal connector cannot attach directly to expressway/freeway')
    END;
    SELECT CASE
        WHEN EXISTS (
            SELECT 1 FROM links
            WHERE is_connector = 0 AND (a_node = NEW.to_node OR b_node = NEW.to_node)
        )
        AND NOT EXISTS (
            SELECT 1 FROM links
            WHERE is_connector = 0
              AND (a_node = NEW.to_node OR b_node = NEW.to_node)
              AND lower(klass) NOT LIKE '%expressway%'
              AND lower(klass) NOT LIKE '%freeway%'
              AND lower(klass) NOT LIKE '%motorway%'
              AND lower(klass) NOT LIKE '%highway%'
              AND lower(klass) NOT LIKE '%interstate%'
              AND klass NOT LIKE '%快速%'
              AND klass NOT LIKE '%高速%'
              AND klass NOT LIKE '%主线%'
        )
        THEN RAISE(ABORT, 'TOPOLOGY_VIOLATION: internal connector target node only touches expressway/freeway links')
    END;
END;

-- 3b. Reverse guard: reject inserting/updating links if doing so leaves an internal connector on an expressway-only node
CREATE TRIGGER IF NOT EXISTS trg_links_forbid_expressway_conn_ins
AFTER INSERT ON links
WHEN NEW.is_connector = 0
BEGIN
    SELECT CASE
        WHEN EXISTS (
            SELECT 1 FROM connectors c
            WHERE c.is_external = 0
              AND (c.to_node = NEW.a_node OR c.to_node = NEW.b_node)
              AND NOT EXISTS (
                  SELECT 1 FROM links l
                  WHERE l.is_connector = 0
                    AND (l.a_node = c.to_node OR l.b_node = c.to_node)
                    AND lower(l.klass) NOT LIKE '%expressway%'
                    AND lower(l.klass) NOT LIKE '%freeway%'
                    AND lower(l.klass) NOT LIKE '%motorway%'
                    AND lower(l.klass) NOT LIKE '%highway%'
                    AND lower(l.klass) NOT LIKE '%interstate%'
                    AND l.klass NOT LIKE '%快速%'
                    AND l.klass NOT LIKE '%高速%'
                    AND l.klass NOT LIKE '%主线%'
              )
        )
        THEN RAISE(ABORT, 'TOPOLOGY_VIOLATION: expressway link leaves internal connector on expressway-only node')
    END;
END;

CREATE TRIGGER IF NOT EXISTS trg_links_forbid_expressway_conn_upd
AFTER UPDATE OF klass, a_node, b_node ON links
WHEN NEW.is_connector = 0
BEGIN
    SELECT CASE
        WHEN EXISTS (
            SELECT 1 FROM connectors c
            WHERE c.is_external = 0
              AND (c.to_node = NEW.a_node OR c.to_node = NEW.b_node OR c.to_node = OLD.a_node OR c.to_node = OLD.b_node)
              AND EXISTS (SELECT 1 FROM links l0 WHERE l0.is_connector = 0 AND (l0.a_node = c.to_node OR l0.b_node = c.to_node))
              AND NOT EXISTS (
                  SELECT 1 FROM links l
                  WHERE l.is_connector = 0
                    AND (l.a_node = c.to_node OR l.b_node = c.to_node)
                    AND lower(l.klass) NOT LIKE '%expressway%'
                    AND lower(l.klass) NOT LIKE '%freeway%'
                    AND lower(l.klass) NOT LIKE '%motorway%'
                    AND lower(l.klass) NOT LIKE '%highway%'
                    AND lower(l.klass) NOT LIKE '%interstate%'
                    AND l.klass NOT LIKE '%快速%'
                    AND l.klass NOT LIKE '%高速%'
                    AND l.klass NOT LIKE '%主线%'
              )
        )
        THEN RAISE(ABORT, 'TOPOLOGY_VIOLATION: link update leaves internal connector on expressway-only node')
    END;
END;

-- 4. Guard against self-loops and invalid directions on links
CREATE TRIGGER IF NOT EXISTS trg_links_topology_guard_ins
BEFORE INSERT ON links
BEGIN
    SELECT CASE
        WHEN NEW.a_node = NEW.b_node
        THEN RAISE(ABORT, 'TOPOLOGY_VIOLATION: link self-loop (a_node == b_node) is forbidden')
    END;
END;

CREATE TRIGGER IF NOT EXISTS trg_links_topology_guard_upd
BEFORE UPDATE OF a_node, b_node ON links
BEGIN
    SELECT CASE
        WHEN NEW.a_node = NEW.b_node
        THEN RAISE(ABORT, 'TOPOLOGY_VIOLATION: link self-loop (a_node == b_node) is forbidden')
    END;
END;
"""


class TrafficProject:
    """Self-contained SQLite transport model repository with topological triggers."""

    def __init__(self, db_path: str = ":memory:", *, srid: int = 4326):
        self.db_path = db_path
        if db_path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(db_path)) or ".", exist_ok=True)
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON;")
        self.conn.execute("PRAGMA journal_mode = WAL;" if db_path != ":memory:" else "PRAGMA journal_mode = MEMORY;")
        self.conn.executescript(SCHEMA_SQL)
        self._init_meta(srid)

    def _init_meta(self, srid: int) -> None:
        now = _utc_now()
        defaults = {
            "schema_version": SCHEMA_VERSION,
            "srid": str(int(srid)),
            "created_at": now,
            "updated_at": now,
        }
        with self.conn:
            for k, v in defaults.items():
                self.conn.execute(
                    "INSERT OR IGNORE INTO project_meta(key, value) VALUES (?, ?)",
                    (k, v),
                )

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def __enter__(self) -> "TrafficProject":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # ------------------------------------------------------------------ CRUD

    def set_meta(self, key: str, value: Any) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO project_meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(key), str(value)),
            )

    def get_meta(self, key: str, default: Any = None) -> Any:
        row = self.conn.execute("SELECT value FROM project_meta WHERE key = ?", (str(key),)).fetchone()
        return row["value"] if row else default

    def upsert_node(
        self,
        node_id: int,
        x: float,
        y: float,
        *,
        is_centroid: bool = False,
        is_external: bool = False,
        is_thru: bool = True,
        zone_id: int | None = None,
        name: str = "",
    ) -> None:
        now = _utc_now()
        nid = int(node_id)
        nx, ny = float(x), float(y)
        prev = self.conn.execute("SELECT x, y FROM nodes WHERE node_id = ?", (nid,)).fetchone()
        moved = prev is not None and (abs(float(prev["x"]) - nx) > 1e-12 or abs(float(prev["y"]) - ny) > 1e-12)
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO nodes(node_id, x, y, is_centroid, is_external, is_thru, zone_id, name, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(node_id) DO UPDATE SET
                    x = excluded.x,
                    y = excluded.y,
                    is_centroid = excluded.is_centroid,
                    is_external = excluded.is_external,
                    is_thru = excluded.is_thru,
                    zone_id = excluded.zone_id,
                    name = excluded.name,
                    updated_at = excluded.updated_at
                """,
                (
                    nid,
                    nx,
                    ny,
                    1 if is_centroid else 0,
                    1 if is_external else 0,
                    1 if is_thru else 0,
                    int(zone_id) if zone_id is not None else None,
                    str(name or ""),
                    now,
                ),
            )
            if moved:
                # Sync ALL incident links (including multi-vertex curved polylines) & recompute length_m
                adj_links = self.conn.execute(
                    "SELECT link_id, a_node, b_node, geometry_json FROM links WHERE a_node = ? OR b_node = ?",
                    (nid, nid),
                ).fetchall()
                for row in adj_links:
                    pts = json.loads(row["geometry_json"]) if row["geometry_json"] else []
                    if len(pts) < 2:
                        na = self.conn.execute("SELECT x, y FROM nodes WHERE node_id = ?", (row["a_node"],)).fetchone()
                        nb = self.conn.execute("SELECT x, y FROM nodes WHERE node_id = ?", (row["b_node"],)).fetchone()
                        if na and nb:
                            pts = [[float(na["x"]), float(na["y"])], [float(nb["x"]), float(nb["y"])]]
                    else:
                        if int(row["a_node"]) == nid:
                            pts[0] = [nx, ny]
                        if int(row["b_node"]) == nid:
                            pts[-1] = [nx, ny]
                    if len(pts) >= 2:
                        new_len = max(sum(_haversine_m(pts[i - 1], pts[i]) for i in range(1, len(pts))), 1.0)
                        self.conn.execute(
                            "UPDATE links SET length_m = ?, geometry_wkt = ?, geometry_json = ?, updated_at = ? WHERE link_id = ?",
                            (new_len, _linestring_wkt(pts), json.dumps(pts), now, row["link_id"]),
                        )
                # Recompute adjacent connector lengths
                adj_conns = self.conn.execute(
                    "SELECT c.connector_id, z.cx, z.cy FROM connectors c JOIN zones z ON z.zone_id = c.zone_id WHERE c.to_node = ?",
                    (nid,),
                ).fetchall()
                for cr in adj_conns:
                    c_len = max(_haversine_m((float(cr["cx"]), float(cr["cy"])), (nx, ny)), 1.0)
                    self.conn.execute(
                        "UPDATE connectors SET length_m = ?, updated_at = ? WHERE connector_id = ?",
                        (c_len, now, cr["connector_id"]),
                    )

    def upsert_zone(
        self,
        zone_id: int,
        cx: float,
        cy: float,
        *,
        name: str = "",
        zone_type: str = "internal",
        land_use: str = "",
        area_km2: float = 0.0,
        production: float = 0.0,
        attraction: float = 0.0,
        ring: list[list[float]] | None = None,
    ) -> None:
        now = _utc_now()
        wkt = _polygon_wkt(ring) if ring else ""
        gjson = json.dumps(ring) if ring else ""
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO zones(
                    zone_id, name, zone_type, land_use, area_km2, cx, cy,
                    production, attraction, geometry_wkt, geometry_json, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(zone_id) DO UPDATE SET
                    name = excluded.name,
                    zone_type = excluded.zone_type,
                    land_use = excluded.land_use,
                    area_km2 = excluded.area_km2,
                    cx = excluded.cx,
                    cy = excluded.cy,
                    production = excluded.production,
                    attraction = excluded.attraction,
                    geometry_wkt = excluded.geometry_wkt,
                    geometry_json = excluded.geometry_json,
                    updated_at = excluded.updated_at
                """,
                (
                    int(zone_id),
                    str(name or f"Zone_{zone_id}"),
                    "external" if str(zone_type).lower() == "external" else "internal",
                    str(land_use or ""),
                    max(0.0, float(area_km2)),
                    float(cx),
                    float(cy),
                    float(production),
                    float(attraction),
                    wkt,
                    gjson,
                    now,
                ),
            )

    def upsert_link(
        self,
        link_id: str | int,
        a_node: int,
        b_node: int,
        *,
        direction: int = 0,
        klass: str = "Road",
        lanes: int = 2,
        speed_kmh: float = 40.0,
        capacity: float = 1000.0,
        length_m: float | None = None,
        free_flow_time_min: float | None = None,
        bpr_alpha: float = 0.15,
        bpr_beta: float = 4.0,
        is_connector: bool = False,
        points: list[list[float]] | None = None,
    ) -> None:
        now = _utc_now()
        if points and len(points) >= 2:
            pts = [[float(p[0]), float(p[1])] for p in points]
            if length_m is None:
                length_m = sum(_haversine_m(pts[i - 1], pts[i]) for i in range(1, len(pts)))
        else:
            row_a = self.conn.execute("SELECT x, y FROM nodes WHERE node_id = ?", (int(a_node),)).fetchone()
            row_b = self.conn.execute("SELECT x, y FROM nodes WHERE node_id = ?", (int(b_node),)).fetchone()
            if row_a and row_b:
                pts = [[float(row_a["x"]), float(row_a["y"])], [float(row_b["x"]), float(row_b["y"])]]
                if length_m is None:
                    length_m = _haversine_m(pts[0], pts[1])
            else:
                pts = []
                if length_m is None:
                    length_m = 100.0
        length_m = max(float(length_m), 1.0)
        wkt = _linestring_wkt(pts) if pts else ""
        gjson = json.dumps(pts) if pts else ""
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO links(
                    link_id, a_node, b_node, direction, klass, lanes, speed_kmh, capacity,
                    length_m, free_flow_time_min, bpr_alpha, bpr_beta, is_connector,
                    geometry_wkt, geometry_json, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(link_id) DO UPDATE SET
                    a_node = excluded.a_node,
                    b_node = excluded.b_node,
                    direction = excluded.direction,
                    klass = excluded.klass,
                    lanes = excluded.lanes,
                    speed_kmh = excluded.speed_kmh,
                    capacity = excluded.capacity,
                    length_m = excluded.length_m,
                    free_flow_time_min = excluded.free_flow_time_min,
                    bpr_alpha = excluded.bpr_alpha,
                    bpr_beta = excluded.bpr_beta,
                    is_connector = excluded.is_connector,
                    geometry_wkt = excluded.geometry_wkt,
                    geometry_json = excluded.geometry_json,
                    updated_at = excluded.updated_at
                """,
                (
                    str(link_id),
                    int(a_node),
                    int(b_node),
                    int(direction),
                    str(klass or "Road"),
                    max(1, int(lanes)),
                    float(speed_kmh),
                    float(capacity),
                    float(length_m),
                    float(free_flow_time_min) if free_flow_time_min not in (None, "") else None,
                    float(bpr_alpha),
                    float(bpr_beta),
                    1 if is_connector else 0,
                    wkt,
                    gjson,
                    now,
                ),
            )

    def add_connector(
        self,
        zone_id: int,
        to_node: int,
        *,
        link_id: str | int = "",
        target_klass: str = "Road",
        length_m: float | None = None,
        speed_kmh: float = 20.0,
        capacity: float = 1500.0,
        penalty_min: float = 0.0,
        is_external: bool = False,
    ) -> int:
        now = _utc_now()
        zrow = self.conn.execute("SELECT cx, cy, zone_type FROM zones WHERE zone_id = ?", (int(zone_id),)).fetchone()
        nrow = self.conn.execute("SELECT x, y FROM nodes WHERE node_id = ?", (int(to_node),)).fetchone()
        wkt = ""
        if zrow and nrow:
            p1 = (float(zrow["cx"]), float(zrow["cy"]))
            p2 = (float(nrow["x"]), float(nrow["y"]))
            wkt = _linestring_wkt([p1, p2])
            if length_m is None:
                length_m = _haversine_m(p1, p2)
            if zrow["zone_type"] == "external":
                is_external = True
        length_m = max(float(length_m if length_m is not None else 100.0), 1.0)
        with self.conn:
            cur = self.conn.execute(
                """
                INSERT INTO connectors(
                    zone_id, to_node, link_id, target_klass, length_m, speed_kmh,
                    capacity, penalty_min, is_external, geometry_wkt, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(zone_id, to_node) DO UPDATE SET
                    link_id = excluded.link_id,
                    target_klass = excluded.target_klass,
                    length_m = excluded.length_m,
                    speed_kmh = excluded.speed_kmh,
                    capacity = excluded.capacity,
                    penalty_min = excluded.penalty_min,
                    is_external = excluded.is_external,
                    geometry_wkt = excluded.geometry_wkt,
                    updated_at = excluded.updated_at
                RETURNING connector_id
                """,
                (
                    int(zone_id),
                    int(to_node),
                    str(link_id or ""),
                    str(target_klass or "Road"),
                    float(length_m),
                    float(speed_kmh),
                    float(capacity),
                    float(penalty_min),
                    1 if is_external else 0,
                    wkt,
                    now,
                ),
            )
            row = cur.fetchone()
            return int(row["connector_id"]) if row else int(cur.lastrowid)

    # ------------------------------------------------------------------ Import / Export

    def import_bundle(
        self,
        bundle,
        *,
        default_alpha: float = 0.15,
        default_beta: float = 4.0,
        connector_speed: float = 20.0,
        connector_capacity: float = 1500.0,
        connector_penalty_min: float = 0.0,
        first_thru_node: int | None = None,
        allow_centroid_thru: bool = False,
    ) -> dict[str, Any]:
        """Persist a canonical `engine.schema.NetworkBundle` into SQLite inside one transaction."""
        now = _utc_now()
        if first_thru_node is None:
            meta_ftn = (bundle.metadata or {}).get("meta_first_thru_node")
            eff_ftn = int(meta_ftn) if meta_ftn is not None else 1
        else:
            eff_ftn = int(first_thru_node)

        # AR-13: detect nodes whose incident links are exclusively Connector links
        node_inc_classes: dict[int, set[str]] = {}
        for lk in bundle.links:
            rc_val = lk.road_class.value if hasattr(lk.road_class, "value") else str(lk.road_class).lower()
            node_inc_classes.setdefault(lk.a_node, set()).add(rc_val)
            node_inc_classes.setdefault(lk.b_node, set()).add(rc_val)

        auto_blocked_centroids = 0
        with self.conn:
            for nid in sorted(bundle.nodes):
                n = bundle.nodes[nid]
                inc = node_inc_classes.get(nid)
                conn_only = bool(inc) and all(rc == "connector" for rc in inc)
                is_centroid = bool(n.is_centroid or conn_only or (eff_ftn > 1 and nid < eff_ftn))
                if not allow_centroid_thru and (conn_only or n.is_centroid):
                    is_thru = 0
                    if conn_only:
                        auto_blocked_centroids += 1
                elif eff_ftn > 1 and nid < eff_ftn:
                    is_thru = 0
                else:
                    is_thru = 1 if n.is_thru else 0
                self.conn.execute(
                    """
                    INSERT INTO nodes(node_id, x, y, is_centroid, is_external, is_thru, zone_id, name, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(node_id) DO UPDATE SET
                        x=excluded.x, y=excluded.y, is_centroid=excluded.is_centroid,
                        is_thru=excluded.is_thru, updated_at=excluded.updated_at
                    """,
                    (nid, n.x, n.y, 1 if is_centroid else 0, 1 if n.is_external else 0, is_thru, n.zone_id, n.name, now),
                )
            for lk in bundle.links:
                a_val = float(lk.bpr_alpha) if lk.bpr_alpha is not None else float(default_alpha)
                b_val = float(lk.bpr_beta) if lk.bpr_beta is not None else float(default_beta)
                self.conn.execute(
                    """
                    INSERT INTO links(
                        link_id, a_node, b_node, direction, klass, lanes, speed_kmh, capacity,
                        length_m, free_flow_time_min, bpr_alpha, bpr_beta, is_connector,
                        geometry_wkt, geometry_json, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                    ON CONFLICT(link_id) DO UPDATE SET
                        a_node=excluded.a_node, b_node=excluded.b_node, direction=excluded.direction,
                        klass=excluded.klass, lanes=excluded.lanes, speed_kmh=excluded.speed_kmh,
                        capacity=excluded.capacity, length_m=excluded.length_m,
                        free_flow_time_min=excluded.free_flow_time_min,
                        bpr_alpha=excluded.bpr_alpha, bpr_beta=excluded.bpr_beta,
                        geometry_wkt=excluded.geometry_wkt, geometry_json=excluded.geometry_json,
                        updated_at=excluded.updated_at
                    """,
                    (
                        lk.link_id, lk.a_node, lk.b_node, 1 if lk.one_way else 0, lk.raw_klass,
                        max(1, lk.lanes), max(lk.speed_kmh, 1.0), max(lk.capacity, 1.0),
                        max(lk.length_m, 1.0), lk.free_flow_time_min, max(a_val, 0.0), max(b_val, 0.1),
                        _linestring_wkt(lk.points), json.dumps(lk.points), now,
                    ),
                )

            zones_inserted = 0
            for z in bundle.zones:
                self.conn.execute(
                    """
                    INSERT INTO zones(
                        zone_id, name, zone_type, land_use, area_km2, cx, cy,
                        production, attraction, geometry_wkt, geometry_json, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(zone_id) DO UPDATE SET
                        name=excluded.name, zone_type=excluded.zone_type, land_use=excluded.land_use,
                        area_km2=excluded.area_km2, cx=excluded.cx, cy=excluded.cy,
                        production=excluded.production, attraction=excluded.attraction,
                        geometry_wkt=excluded.geometry_wkt, geometry_json=excluded.geometry_json,
                        updated_at=excluded.updated_at
                    """,
                    (
                        z.zone_id, z.name or f"Zone_{z.zone_id}", z.zone_type, z.land_use,
                        max(0.0, z.area_km2), z.cx, z.cy, z.production, z.attraction,
                        _polygon_wkt(z.ring) if z.ring else "", json.dumps(z.ring) if z.ring else "", now,
                    ),
                )
                zones_inserted += 1

            conns_inserted = 0
            for c in bundle.connectors:
                zrow = self.conn.execute("SELECT cx, cy, zone_type FROM zones WHERE zone_id = ?", (c.zone_id,)).fetchone()
                if not zrow or c.to_node not in bundle.nodes:
                    continue
                n = bundle.nodes[c.to_node]
                dist_m = max(_haversine_m((float(zrow["cx"]), float(zrow["cy"])), (n.x, n.y)), 1.0)
                is_ext = bool(c.is_external) or (zrow["zone_type"] == "external")
                self.conn.execute(
                    """
                    INSERT INTO connectors(
                        zone_id, to_node, link_id, target_klass, length_m, speed_kmh,
                        capacity, penalty_min, is_external, geometry_wkt, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(zone_id, to_node) DO UPDATE SET
                        link_id = excluded.link_id,
                        target_klass = excluded.target_klass,
                        length_m = excluded.length_m,
                        speed_kmh = excluded.speed_kmh,
                        capacity = excluded.capacity,
                        penalty_min = excluded.penalty_min,
                        is_external = excluded.is_external,
                        geometry_wkt = excluded.geometry_wkt,
                        updated_at = excluded.updated_at
                    """,
                    (
                        c.zone_id, c.to_node, c.link_id, c.raw_target_klass, dist_m,
                        float(connector_speed), float(connector_capacity), float(connector_penalty_min),
                        1 if is_ext else 0, _linestring_wkt([(float(zrow["cx"]), float(zrow["cy"])), (n.x, n.y)]), now,
                    ),
                )
                conns_inserted += 1

            self.conn.execute(
                "INSERT INTO project_meta(key, value) VALUES ('first_thru_node', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(int(eff_ftn)),),
            )
            self.conn.execute(
                "INSERT INTO project_meta(key, value) VALUES ('explicit_topology', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ("1" if bundle.explicit_topology else "0",),
            )

        from .network_builder import audit_topology_connectivity
        conn_audit = audit_topology_connectivity(bundle)
        warnings: list[str] = []
        if conn_audit.get("needs_snapping"):
            warnings.append(
                f"network_severely_fragmented: {conn_audit['components']} components "
                f"(largest={conn_audit['largest_comp_nodes']}/{conn_audit['active_nodes']} nodes, "
                f"ratio={conn_audit['largest_comp_ratio']}); pass auto_snap=true or snap_m=15 to stitch endpoint gaps"
            )

        out = {
            "ok": True,
            "db_path": self.db_path,
            "nodes": len(bundle.nodes),
            "links": len(bundle.links),
            "zones": zones_inserted,
            "connectors": conns_inserted,
            "explicit_topology": bundle.explicit_topology,
            "first_thru_node": eff_ftn,
            "auto_blocked_centroids": auto_blocked_centroids,
            "connectivity": conn_audit,
        }
        if warnings:
            out["warnings"] = warnings
        return out

    def import_from_network_and_taz(
        self,
        network_path: str | None = None,
        taz_path: str | None = None,
        *,
        one_way: bool = False,
        default_speed: float = 40.0,
        default_capacity: float = 1000.0,
        default_alpha: float = 0.15,
        default_beta: float = 4.0,
        connector_speed: float = 20.0,
        connector_capacity: float = 1500.0,
        connector_penalty_min: float = 0.0,
        first_thru_node: int | None = None,
        snap_m: float = 0.0,
        auto_snap: bool = False,
    ) -> dict[str, Any]:
        """Load JSON/GeoJSON/GMNS network + optional make_taz JSON bundle into SQLite via canonical `load_network`."""
        from .network_builder import auto_snap_bundle_if_fragmented
        from .schema import load_network

        src = network_path if network_path else taz_path
        if not src:
            raise ValueError("network_path or taz_path is required")
        bundle = load_network(
            src,
            taz_source=taz_path if network_path else None,
            default_speed=default_speed,
            default_capacity=default_capacity,
            one_way=one_way,
        )
        bundle, snap_report = auto_snap_bundle_if_fragmented(
            bundle, snap_m=float(snap_m or 0.0), auto_snap=bool(auto_snap)
        )
        imp = self.import_bundle(
            bundle,
            default_alpha=default_alpha,
            default_beta=default_beta,
            connector_speed=connector_speed,
            connector_capacity=connector_capacity,
            connector_penalty_min=connector_penalty_min,
            first_thru_node=first_thru_node,
        )
        if snap_report is not None:
            imp["snapping"] = snap_report
        return imp

    # ------------------------------------------------------------------ Graph & Persistence

    def set_turn_penalties(self, turns: Iterable[dict[str, Any]]) -> int:
        """Persist static turn penalties / prohibited turns into SQLite `turn_penalties`."""
        now = _utc_now()
        cnt = 0
        with self.conn:
            for item in turns:
                fl = str(item.get("from_link") or "").strip()
                tl = str(item.get("to_link") or "").strip()
                if not fl or not tl:
                    continue
                pen = max(0.0, float(item.get("penalty_sec", 0.0) or 0.0))
                proh = 1 if bool(item.get("prohibited", False)) else 0
                self.conn.execute(
                    """
                    INSERT INTO turn_penalties(from_link, to_link, penalty_sec, prohibited, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(from_link, to_link) DO UPDATE SET
                        penalty_sec = excluded.penalty_sec,
                        prohibited = excluded.prohibited,
                        updated_at = excluded.updated_at
                    """,
                    (fl, tl, pen, proh, now),
                )
                cnt += 1
        return cnt

    def load_run_arc_flows(self, graph, run_id: int | None = None):
        """Reconstruct a warm-start arc-flow vector & OD metadata aligned with `graph` from `assignment_runs`."""
        import numpy as np

        if run_id is None:
            row = self.conn.execute("SELECT run_id, metadata_json FROM assignment_runs ORDER BY run_id DESC LIMIT 1").fetchone()
        else:
            row = self.conn.execute("SELECT run_id, metadata_json FROM assignment_runs WHERE run_id = ?", (int(run_id),)).fetchone()
        if not row:
            return None, {}
        rid = int(row["run_id"])
        meta = {}
        try:
            meta = json.loads(row["metadata_json"] or "{}")
        except Exception:
            meta = {}
        flow_map = {
            str(r["link_id"]): (float(r["flow_ab"]), float(r["flow_ba"]))
            for r in self.conn.execute("SELECT link_id, flow_ab, flow_ba FROM link_flows WHERE run_id = ?", (rid,)).fetchall()
        }
        if not flow_map:
            return None, meta
        x_arc = np.zeros(graph.n_arcs, dtype=np.float64)
        for aidx in range(graph.n_arcs):
            eidx = int(graph.arc_to_edge[aidx])
            if graph.edge_is_connector[eidx]:
                continue
            lid = graph.edge_link_ids[eidx]
            pair = flow_map.get(lid)
            if pair is not None:
                x_arc[aidx] = pair[0] if bool(graph.arc_is_fwd[aidx]) else pair[1]
        return x_arc, meta

    def to_csr_graph(
        self,
        *,
        first_thru_node: int | None = None,
        directional_bpr: bool = False,
        turns: Iterable[dict[str, Any]] | None = None,
    ):
        """Construct an in-memory CSRGraph directly from SQLite tables (zero JSON roundtrip).

        When `turns` (or rows in `turn_penalties`) are present, performs selective turn-node expansion
        ONLY at turn-controlled intersections (zero overhead elsewhere), supporting both fixed turn
        penalties (`penalty_sec`) and strict prohibited turns (`prohibited=True`).
        """
        from .graph import CSRGraph

        if first_thru_node is None:
            first_thru_node = int(self.get_meta("first_thru_node", "1"))

        node_rows = self.conn.execute("SELECT node_id, x, y, is_thru FROM nodes ORDER BY node_id").fetchall()
        link_rows = self.conn.execute(
            """
            SELECT link_id, a_node, b_node, direction, klass, speed_kmh, capacity,
                   length_m, free_flow_time_min, bpr_alpha, bpr_beta
            FROM links WHERE is_connector = 0 ORDER BY rowid
            """
        ).fetchall()
        zone_rows = self.conn.execute("SELECT zone_id, zone_type, cx, cy FROM zones ORDER BY zone_id").fetchall()
        conn_rows = self.conn.execute(
            """
            SELECT connector_id, zone_id, to_node, link_id, target_klass,
                   length_m, speed_kmh, capacity, penalty_min, is_external
            FROM connectors ORDER BY connector_id
            """
        ).fetchall()

        # Merge persisted SQLite turn_penalties with explicit call-level `turns`
        turn_rules: dict[tuple[str, str], tuple[float, bool]] = {}
        try:
            for tr in self.conn.execute("SELECT from_link, to_link, penalty_sec, prohibited FROM turn_penalties").fetchall():
                turn_rules[(str(tr["from_link"]), str(tr["to_link"]))] = (float(tr["penalty_sec"]), bool(tr["prohibited"]))
        except sqlite3.OperationalError:
            pass
        if turns:
            for item in turns:
                fl = str(item.get("from_link") or "").strip()
                tl = str(item.get("to_link") or "").strip()
                if fl and tl:
                    turn_rules[(fl, tl)] = (max(0.0, float(item.get("penalty_sec", 0.0) or 0.0)), bool(item.get("prohibited", False)))

        node_keys: list[Any] = [("node", int(r["node_id"])) for r in node_rows]
        thru_flags: dict[Any, bool] = {
            ("node", int(r["node_id"])): bool(r["is_thru"]) and int(r["node_id"]) >= int(first_thru_node)
            for r in node_rows
        }
        for z in zone_rows:
            zk = ("zone", int(z["zone_id"]))
            node_keys.append(zk)
            thru_flags[zk] = False

        # Identify physical intersection nodes that require selective turn expansion
        link_endpoints: dict[str, tuple[int, int]] = {
            str(r["link_id"]): (int(r["a_node"]), int(r["b_node"])) for r in link_rows
        }
        turn_nodes: set[int] = set()
        for (fl, tl) in turn_rules:
            if fl in link_endpoints and tl in link_endpoints:
                common = set(link_endpoints[fl]) & set(link_endpoints[tl])
                turn_nodes.update(common)

        edges: list[dict[str, Any]] = []
        if not turn_nodes:
            for r in link_rows:
                if r["free_flow_time_min"] is not None:
                    t0_sec = float(r["free_flow_time_min"]) * 60.0
                else:
                    t0_sec = float(r["length_m"]) / (float(r["speed_kmh"]) * 1000.0 / 3600.0)
                direction = int(r["direction"])
                u = ("node", int(r["a_node"]))
                v = ("node", int(r["b_node"]))
                if direction == -1:
                    u, v = v, u
                edges.append({
                    "link_id": str(r["link_id"]),
                    "u": u,
                    "v": v,
                    "one_way": direction != 0,
                    "t0_sec": max(t0_sec, 1e-6),
                    "capacity": float(r["capacity"]),
                    "alpha": float(r["bpr_alpha"]),
                    "beta": float(r["bpr_beta"]),
                    "klass": str(r["klass"]),
                    "length_m": float(r["length_m"]),
                    "is_connector": False,
                })
        else:
            # Selective turn-node expansion at `turn_nodes`:
            # - Every arc entering v in turn_nodes terminates at ("turn_in", v, link_id)
            # - Every arc leaving v in turn_nodes starts at ("turn_out", v, link_id)
            # - Physical ("node", v) becomes non-through so traffic CANNOT bypass turn rules
            # - Zero-cost access/egress virtual links keep ("node", v) valid as origin/destination
            in_links_by_v: dict[int, list[str]] = {v: [] for v in turn_nodes}
            out_links_by_v: dict[int, list[str]] = {v: [] for v in turn_nodes}
            for v in turn_nodes:
                thru_flags[("node", v)] = False

            for r in link_rows:
                lid = str(r["link_id"])
                if r["free_flow_time_min"] is not None:
                    t0_sec = float(r["free_flow_time_min"]) * 60.0
                else:
                    t0_sec = float(r["length_m"]) / (float(r["speed_kmh"]) * 1000.0 / 3600.0)
                direction = int(r["direction"])
                a_id, b_id = int(r["a_node"]), int(r["b_node"])
                if direction == -1:
                    a_id, b_id = b_id, a_id
                is_ow = direction != 0

                if a_id not in turn_nodes and b_id not in turn_nodes:
                    edges.append({
                        "link_id": lid,
                        "u": ("node", a_id),
                        "v": ("node", b_id),
                        "one_way": is_ow,
                        "t0_sec": max(t0_sec, 1e-6),
                        "capacity": float(r["capacity"]),
                        "alpha": float(r["bpr_alpha"]),
                        "beta": float(r["bpr_beta"]),
                        "klass": str(r["klass"]),
                        "length_m": float(r["length_m"]),
                        "is_connector": False,
                    })
                else:
                    # Emit directed forward arc (and reverse arc if two-way) with virtual turn endpoints
                    cap_val = float(r["capacity"])
                    cap_dir = cap_val if is_ow else max(cap_val * 0.5, 1.0)
                    u_fwd = ("turn_out", a_id, lid) if a_id in turn_nodes else ("node", a_id)
                    v_fwd = ("turn_in", b_id, lid) if b_id in turn_nodes else ("node", b_id)
                    if a_id in turn_nodes:
                        out_links_by_v[a_id].append(lid)
                    if b_id in turn_nodes:
                        in_links_by_v[b_id].append(lid)
                    edges.append({
                        "link_id": lid,
                        "u": u_fwd,
                        "v": v_fwd,
                        "one_way": True,
                        "t0_sec": max(t0_sec, 1e-6),
                        "capacity": cap_dir if directional_bpr else cap_val,
                        "alpha": float(r["bpr_alpha"]),
                        "beta": float(r["bpr_beta"]),
                        "klass": str(r["klass"]),
                        "length_m": float(r["length_m"]),
                        "is_connector": False,
                    })
                    if not is_ow:
                        u_bwd = ("turn_out", b_id, lid) if b_id in turn_nodes else ("node", b_id)
                        v_bwd = ("turn_in", a_id, lid) if a_id in turn_nodes else ("node", a_id)
                        if b_id in turn_nodes:
                            out_links_by_v[b_id].append(lid)
                        if a_id in turn_nodes:
                            in_links_by_v[a_id].append(lid)
                        edges.append({
                            "link_id": f"{lid}__REV",
                            "u": u_bwd,
                            "v": v_bwd,
                            "one_way": True,
                            "t0_sec": max(t0_sec, 1e-6),
                            "capacity": cap_dir if directional_bpr else cap_val,
                            "alpha": float(r["bpr_alpha"]),
                            "beta": float(r["bpr_beta"]),
                            "klass": str(r["klass"]),
                            "length_m": float(r["length_m"]),
                            "is_connector": False,
                        })

            # Wire allowed turn movements + origin/dest zero-cost connectors at each turn_node
            t_idx = 0
            for v in sorted(turn_nodes):
                ins = sorted(set(in_links_by_v[v]))
                outs = sorted(set(out_links_by_v[v]))
                nv = ("node", v)
                for fl in ins:
                    ink = ("turn_in", v, fl)
                    node_keys.append(ink)
                    thru_flags[ink] = True
                    # Arrival to physical destination node v (0 penalty)
                    t_idx += 1
                    edges.append({
                        "link_id": f"TURN_ARR_{t_idx}",
                        "u": ink, "v": nv, "one_way": True,
                        "t0_sec": 1e-6, "capacity": 1e9, "alpha": 0.0, "beta": 1.0,
                        "klass": "turn_virtual", "length_m": 1.0, "is_connector": True,
                    })
                for tl in outs:
                    outk = ("turn_out", v, tl)
                    node_keys.append(outk)
                    thru_flags[outk] = True
                    # Departure from physical origin node v (0 penalty)
                    t_idx += 1
                    edges.append({
                        "link_id": f"TURN_DEP_{t_idx}",
                        "u": nv, "v": outk, "one_way": True,
                        "t0_sec": 1e-6, "capacity": 1e9, "alpha": 0.0, "beta": 1.0,
                        "klass": "turn_virtual", "length_m": 1.0, "is_connector": True,
                    })
                for fl in ins:
                    for tl in outs:
                        pen_sec, proh = turn_rules.get((fl, tl), (0.0, False))
                        if proh:
                            continue
                        t_idx += 1
                        edges.append({
                            "link_id": f"TURN_MOV_{v}_{fl}_{tl}",
                            "u": ("turn_in", v, fl),
                            "v": ("turn_out", v, tl),
                            "one_way": True,
                            "t0_sec": max(float(pen_sec), 1e-6),
                            "capacity": 1e9,
                            "alpha": 0.0,
                            "beta": 1.0,
                            "klass": "turn_movement",
                            "length_m": 1.0,
                            "is_connector": True,
                        })

        for c in conn_rows:
            zk = ("zone", int(c["zone_id"]))
            rk = ("node", int(c["to_node"]))
            t0_sec = float(c["length_m"]) / (float(c["speed_kmh"]) * 1000.0 / 3600.0) + float(c["penalty_min"]) * 60.0
            edges.append({
                "link_id": f"CONN_{c['connector_id']}",
                "u": zk,
                "v": rk,
                "one_way": False,
                "t0_sec": max(t0_sec, 1e-6),
                "capacity": float(c["capacity"]),
                "alpha": 0.0,
                "beta": 1.0,
                "klass": "connector",
                "length_m": float(c["length_m"]),
                "is_connector": True,
                "zone_id": int(c["zone_id"]),
            })

        return CSRGraph.from_edges(node_keys, edges, thru_flags=thru_flags, directional_bpr=directional_bpr)

    def save_assignment_result(self, run_name: str, result: dict[str, Any]) -> int:
        """Persist assignment summary & link-level flows transactionally into SQLite."""
        now = _utc_now()
        flow_rows = result.get("link_records") or []
        with self.conn:
            cur = self.conn.execute(
                """
                INSERT INTO assignment_runs(
                    run_name, method, backend, iterations, relative_gap, converged,
                    total_flow, max_vc, elapsed_ms, metadata_json, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(run_name),
                    str(result.get("method", "bfw")),
                    str(result.get("backend", "unknown")),
                    int(result.get("iterations", 0)),
                    float(result.get("relative_gap", 0.0)),
                    1 if result.get("converged", False) else 0,
                    float(result.get("total_flow", 0.0)),
                    float(result.get("max_vc", 0.0)),
                    float(result.get("elapsed_ms", 0.0)),
                    json.dumps({
                        k: v for k, v in result.items()
                        if k not in ("link_records", "edge_flows", "arc_flows", "arc_costs")
                        and not hasattr(v, "dtype")
                    }, ensure_ascii=False),
                    now,
                ),
            )
            run_id = int(cur.lastrowid)
            known_links = {
                r["link_id"] for r in self.conn.execute("SELECT link_id FROM links").fetchall()
            }
            batch = []
            for rec in flow_rows:
                lid = str(rec["link_id"])
                if lid not in known_links:
                    continue
                vc = float(rec["vc"])
                los = (
                    "A" if vc < 0.35 else "B" if vc < 0.55 else "C" if vc < 0.75
                    else "D" if vc < 0.90 else "E" if vc < 1.0 else "F"
                )
                batch.append((
                    run_id,
                    lid,
                    float(rec["flow_ab"]),
                    float(rec["flow_ba"]),
                    float(rec["flow_tot"]),
                    vc,
                    float(rec["congested_time_min"]),
                    los,
                ))
            if batch:
                self.conn.executemany(
                    """
                    INSERT INTO link_flows(run_id, link_id, flow_ab, flow_ba, flow_tot, vc, congested_time_min, los)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    batch,
                )
        return run_id

    def validate_topology(self) -> dict[str, Any]:
        """Run database-level relational & transport-topology audit."""
        fk_violations = [dict(r) for r in self.conn.execute("PRAGMA foreign_key_check;").fetchall()]
        orphan_nodes = [
            int(r["node_id"])
            for r in self.conn.execute(
                """
                SELECT n.node_id FROM nodes n
                WHERE NOT EXISTS (SELECT 1 FROM links l WHERE l.a_node = n.node_id OR l.b_node = n.node_id)
                  AND NOT EXISTS (SELECT 1 FROM connectors c WHERE c.to_node = n.node_id)
                """
            ).fetchall()
        ]
        disconnected_zones = [
            int(r["zone_id"])
            for r in self.conn.execute(
                """
                SELECT z.zone_id FROM zones z
                WHERE NOT EXISTS (SELECT 1 FROM connectors c WHERE c.zone_id = z.zone_id)
                """
            ).fetchall()
        ]
        expressway_connector_violations = [
            dict(r)
            for r in self.conn.execute(
                """
                SELECT c.connector_id, c.zone_id, c.to_node, c.target_klass
                FROM connectors c
                WHERE c.is_external = 0
                  AND (
                      lower(c.target_klass) LIKE '%expressway%'
                      OR lower(c.target_klass) LIKE '%freeway%'
                      OR lower(c.target_klass) LIKE '%motorway%'
                      OR lower(c.target_klass) LIKE '%highway%'
                      OR lower(c.target_klass) LIKE '%interstate%'
                      OR c.target_klass LIKE '%快速%'
                      OR c.target_klass LIKE '%高速%'
                      OR c.target_klass LIKE '%主线%'
                      OR (
                          EXISTS (SELECT 1 FROM links l0 WHERE l0.is_connector = 0 AND (l0.a_node = c.to_node OR l0.b_node = c.to_node))
                          AND NOT EXISTS (
                              SELECT 1 FROM links l
                              WHERE l.is_connector = 0
                                AND (l.a_node = c.to_node OR l.b_node = c.to_node)
                                AND lower(l.klass) NOT LIKE '%expressway%'
                                AND lower(l.klass) NOT LIKE '%freeway%'
                                AND lower(l.klass) NOT LIKE '%motorway%'
                                AND lower(l.klass) NOT LIKE '%highway%'
                                AND lower(l.klass) NOT LIKE '%interstate%'
                                AND l.klass NOT LIKE '%快速%'
                                AND l.klass NOT LIKE '%高速%'
                                AND l.klass NOT LIKE '%主线%'
                          )
                      )
                  )
                """
            ).fetchall()
        ]
        counts = {
            tbl: int(self.conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
            for tbl in ("nodes", "links", "zones", "connectors", "assignment_runs")
        }
        return {
            "ok": len(fk_violations) == 0 and len(disconnected_zones) == 0 and len(expressway_connector_violations) == 0,
            "foreign_key_violations": fk_violations,
            "orphan_nodes": orphan_nodes,
            "disconnected_zones": disconnected_zones,
            "expressway_connector_violations": expressway_connector_violations,
            "counts": counts,
            "schema_version": self.get_meta("schema_version"),
        }

    def summary(self) -> dict[str, Any]:
        val = self.validate_topology()
        return {
            "db_path": self.db_path,
            "schema_version": val["schema_version"],
            "counts": val["counts"],
            "ok": val["ok"],
            "orphan_nodes": len(val["orphan_nodes"]),
            "disconnected_zones": len(val["disconnected_zones"]),
        }
