#!/usr/bin/env python
"""P1a: Transport network topology cleaner, intersection consolidator & engineering attribute inferencer.

Inspired by `osm2gmns` topology hygiene while remaining completely source-agnostic over the
canonical `engine.schema.NetworkBundle` (GeoJSON, legacy JSON, TransCAD .dbd/.shp, GMNS, SQLite):

Deterministic operators (composable in `build_clean_network`):
1. `infer_missing_attributes`: fill missing/invalid lanes, speed_kmh, capacity, bpr_alpha, bpr_beta
   using canonical `RoadClass` engineering defaults and optional density profile.
2. `split_planar_intersections`: split crossing/T-junction planar links while explicitly protecting
   grade-separated links (`Bridge` / `Tunnel` / differing `z_level` tags) from false splits.
3. `prune_dangling_stubs`: trim isolated dead-end capillary stubs shorter than `min_stub_m`
   (default 15m) that arise from raster vectorization or map digitization jitter.
4. `consolidate_complex_intersections`: merge tightly clustered intersection nodes within
   `consolidate_radius_m` (e.g. dual-carriageway 4-node micro-diamonds) into a single logical
   intersection node, preventing artificial micro-slivers during TAZ polygonization.
"""
from __future__ import annotations

import copy
import math
from typing import Any

from .features import load_profile
from .schema import (
    LinkRecord,
    NetworkBundle,
    NodeRecord,
    RoadClass,
    _haversine_m,
    _polyline_length_m,
    normalize_road_class,
    road_class_defaults,
)

_DEFAULT_BPR_BY_RC: dict[RoadClass, tuple[float, float]] = {
    RoadClass.EXPRESSWAY: (0.15, 4.0),
    RoadClass.ARTERIAL: (0.15, 4.0),
    RoadClass.BRIDGE: (0.25, 4.5),
    RoadClass.COLLECTOR: (0.15, 3.5),
    RoadClass.LOCAL: (0.10, 3.0),
    RoadClass.CONNECTOR: (0.0, 1.0),
    RoadClass.OTHER: (0.15, 4.0),
}


def _link_z_level(lk: LinkRecord) -> int:
    if lk.extra and lk.extra.get("z_level") is not None:
        try:
            return int(lk.extra["z_level"])
        except (TypeError, ValueError):
            pass
    rk = (lk.raw_klass or "").lower()
    if lk.road_class == RoadClass.BRIDGE or any(t in rk for t in ("bridge", "viaduct", "overpass", "桥", "高架")):
        return 1
    if any(t in rk for t in ("tunnel", "underpass", "隧道", "下穿")):
        return -1
    return 0


def _seg_intersection_2d(
    a: tuple[float, float],
    b: tuple[float, float],
    c: tuple[float, float],
    d: tuple[float, float],
    eps: float = 1e-9,
) -> tuple[float, float, float, float] | None:
    """Return `(ix, iy, t_ab, t_cd)` if segments AB and CD properly intersect inside (0,1)."""
    ax, ay = a
    bx, by = b
    cx, cy = c
    dx, dy = d
    r_x, r_y = bx - ax, by - ay
    s_x, s_y = dx - cx, dy - cy
    denom = r_x * s_y - r_y * s_x
    if abs(denom) < 1e-18:
        return None
    qp_x, qp_y = cx - ax, cy - ay
    t = (qp_x * s_y - qp_y * s_x) / denom
    u = (qp_x * r_y - qp_y * r_x) / denom
    if eps < t < 1.0 - eps and eps < u < 1.0 - eps:
        return (ax + t * r_x, ay + t * r_y, t, u)
    return None


def infer_missing_attributes(
    bundle: NetworkBundle,
    *,
    profile: str | dict[str, Any] | None = None,
) -> tuple[NetworkBundle, dict[str, int]]:
    """Fill missing/invalid lanes, speed, capacity, and class-specific BPR parameters."""
    prof = load_profile(profile) if isinstance(profile, str) else profile
    prof_bpr = (prof or {}).get("bpr_by_class") or {}
    prof_bpr_norm: dict[RoadClass, dict[str, Any]] = {}
    for k, v in prof_bpr.items():
        if isinstance(v, dict):
            prof_bpr_norm[normalize_road_class(k)] = v

    out = copy.deepcopy(bundle)
    filled = {"speed": 0, "capacity": 0, "bpr": 0, "lanes": 0}
    for lk in out.links:
        rc = normalize_road_class(lk.raw_klass if lk.road_class == RoadClass.OTHER else lk.road_class)
        lk.road_class = rc
        d_lanes, d_spd, d_cap = road_class_defaults(rc)
        pcfg = prof_bpr_norm.get(rc) or {}

        if lk.lanes <= 0:
            lk.lanes = d_lanes
            filled["lanes"] += 1
        if lk.speed_kmh <= 0:
            lk.speed_kmh = float(pcfg.get("speed_kmh") or d_spd)
            filled["speed"] += 1
        if lk.capacity <= 0:
            cap_lane = float(pcfg.get("cap_per_lane") or 0.0)
            lk.capacity = cap_lane * lk.lanes if cap_lane > 0 else d_cap
            filled["capacity"] += 1
        if lk.bpr_alpha is None or lk.bpr_beta is None:
            da, db = _DEFAULT_BPR_BY_RC.get(rc, (0.15, 4.0))
            if lk.bpr_alpha is None:
                lk.bpr_alpha = float(pcfg.get("alpha", da))
            if lk.bpr_beta is None:
                lk.bpr_beta = float(pcfg.get("beta", db))
            filled["bpr"] += 1
        if lk.length_m <= 0 and len(lk.points) >= 2:
            lk.length_m = _polyline_length_m(lk.points)
    return out, filled


def _point_to_seg_projection(
    p: tuple[float, float],
    a: tuple[float, float],
    b: tuple[float, float],
) -> tuple[float, float, float]:
    """Return `(t, proj_x, proj_y)` of point `p` projected onto segment `ab`."""
    ax, ay = a
    bx, by = b
    dx, dy = bx - ax, by - ay
    denom = dx * dx + dy * dy
    if denom < 1e-24:
        return (0.0, ax, ay)
    t = ((p[0] - ax) * dx + (p[1] - ay) * dy) / denom
    return (t, ax + t * dx, ay + t * dy)


def _coord_key(x: float, y: float, is_planar: bool) -> tuple[float, float]:
    nd = 2 if is_planar else 6
    return (round(float(x), nd), round(float(y), nd))


def split_planar_intersections(
    bundle: NetworkBundle,
    *,
    protect_grade_separated: bool = True,
    t_junction_tol_m: float = 1.0,
) -> tuple[NetworkBundle, dict[str, int]]:
    """Split crossing X-intersections and T-junctions using a spatial grid while protecting bridges/tunnels."""
    out = copy.deepcopy(bundle)
    n_links = len(out.links)
    if n_links < 2:
        return out, {"intersections_created": 0, "t_junctions_created": 0, "protected_crossings": 0}

    is_planar = any(abs(n.x) > 180.0 or abs(n.y) > 90.0 for n in out.nodes.values())

    # Precompute link bounding boxes, z-levels, and spatial hash grid for O(N) candidate pair discovery
    bboxes: list[tuple[float, float, float, float]] = []
    z_levels: list[int] = []
    xs_all: list[float] = []
    ys_all: list[float] = []
    for lk in out.links:
        xs = [p[0] for p in lk.points]
        ys = [p[1] for p in lk.points]
        bboxes.append((min(xs), min(ys), max(xs), max(ys)))
        xs_all.extend(xs)
        ys_all.extend(ys)
        z_levels.append(_link_z_level(lk))

    pad = float(t_junction_tol_m) if is_planar else max(float(t_junction_tol_m) / 111000.0 * 2.0, 1e-5)
    span_x = max(max(xs_all) - min(xs_all), 1e-6)
    span_y = max(max(ys_all) - min(ys_all), 1e-6)
    grid_n = max(4, min(64, int(math.sqrt(n_links)) + 1))
    cell_x = max(span_x / grid_n, pad * 4.0)
    cell_y = max(span_y / grid_n, pad * 4.0)

    buckets: dict[tuple[int, int], list[int]] = {}
    for idx, (x0, y0, x1, y1) in enumerate(bboxes):
        gx0 = int(math.floor((x0 - pad) / cell_x))
        gx1 = int(math.floor((x1 + pad) / cell_x))
        gy0 = int(math.floor((y0 - pad) / cell_y))
        gy1 = int(math.floor((y1 + pad) / cell_y))
        for gx in range(gx0, gx1 + 1):
            for gy in range(gy0, gy1 + 1):
                buckets.setdefault((gx, gy), []).append(idx)

    candidate_pairs: set[tuple[int, int]] = set()
    for idxs in buckets.values():
        m = len(idxs)
        if m < 2:
            continue
        for a_i in range(m):
            i = idxs[a_i]
            for b_i in range(a_i + 1, m):
                j = idxs[b_i]
                pair = (i, j) if i < j else (j, i)
                candidate_pairs.add(pair)

    # Map link_idx -> list of (seg_idx, t_on_seg, ix, iy, forced_node_id_or_None)
    splits: dict[int, list[tuple[int, float, float, float, int | None]]] = {}
    protected = 0
    inter_coords: list[tuple[float, float]] = []
    t_junc_coords: list[tuple[float, float]] = []

    for i, j in sorted(candidate_pairs):
        bi, bj = bboxes[i], bboxes[j]
        if bi[2] + pad < bj[0] or bj[2] + pad < bi[0] or bi[3] + pad < bj[1] or bj[3] + pad < bi[1]:
            continue
        pts_i = out.links[i].points
        pts_j = out.links[j].points
        if protect_grade_separated and z_levels[i] != z_levels[j]:
            crossed = False
            for si in range(len(pts_i) - 1):
                for sj in range(len(pts_j) - 1):
                    if _seg_intersection_2d(tuple(pts_i[si]), tuple(pts_i[si + 1]), tuple(pts_j[sj]), tuple(pts_j[sj + 1])):
                        crossed = True
                        break
                if crossed:
                    break
            if crossed:
                protected += 1
            continue

        # 1. Proper interior-to-interior X-crossings
        for si in range(len(pts_i) - 1):
            a, b = (pts_i[si][0], pts_i[si][1]), (pts_i[si + 1][0], pts_i[si + 1][1])
            for sj in range(len(pts_j) - 1):
                c, d = (pts_j[sj][0], pts_j[sj][1]), (pts_j[sj + 1][0], pts_j[sj + 1][1])
                hit = _seg_intersection_2d(a, b, c, d)
                if hit is not None:
                    ix, iy, t_i, t_j = hit
                    splits.setdefault(i, []).append((si, t_i, ix, iy, None))
                    splits.setdefault(j, []).append((sj, t_j, ix, iy, None))
                    inter_coords.append((ix, iy))

        # 2. T-junctions: an endpoint of one link lies on the interior of a segment of the other link
        if t_junction_tol_m > 0.0:
            lk_i, lk_j = out.links[i], out.links[j]
            if not ({lk_i.a_node, lk_i.b_node} & {lk_j.a_node, lk_j.b_node}):
                for host_idx, host_lk, host_pts, stem_lk, stem_pts in (
                    (i, lk_i, pts_i, lk_j, pts_j),
                    (j, lk_j, pts_j, lk_i, pts_i),
                ):
                    for end_nid, end_pt in ((stem_lk.a_node, stem_pts[0]), (stem_lk.b_node, stem_pts[-1])):
                        if end_nid in (host_lk.a_node, host_lk.b_node):
                            continue
                        px, py = float(end_pt[0]), float(end_pt[1])
                        for sh in range(len(host_pts) - 1):
                            a = (float(host_pts[sh][0]), float(host_pts[sh][1]))
                            b = (float(host_pts[sh + 1][0]), float(host_pts[sh + 1][1]))
                            t_proj, qx, qy = _point_to_seg_projection((px, py), a, b)
                            if 1e-6 < t_proj < 1.0 - 1e-6:
                                if _haversine_m((px, py), (qx, qy)) <= float(t_junction_tol_m):
                                    splits.setdefault(host_idx, []).append((sh, t_proj, px, py, end_nid))
                                    t_junc_coords.append((px, py))
                                    inter_coords.append((px, py))
                                    break

    if not splits:
        return out, {"intersections_created": 0, "t_junctions_created": 0, "protected_crossings": protected}

    # Assign node IDs for new intersection coordinates
    next_nid = (max(out.nodes.keys()) + 1) if out.nodes else 1
    coord_node: dict[tuple[float, float], int] = {
        _coord_key(n.x, n.y, is_planar): nid for nid, n in out.nodes.items()
    }

    def _get_or_make_node(x: float, y: float, forced_nid: int | None = None) -> int:
        nonlocal next_nid
        if forced_nid is not None and forced_nid in out.nodes:
            return forced_nid
        k = _coord_key(x, y, is_planar)
        if k not in coord_node:
            nid = next_nid
            next_nid += 1
            coord_node[k] = nid
            out.nodes[nid] = NodeRecord(node_id=nid, x=x, y=y, is_thru=True)
        return coord_node[k]

    new_links: list[LinkRecord] = []
    for idx, lk in enumerate(out.links):
        if idx not in splits:
            new_links.append(lk)
            continue
        pts = lk.points
        seg_hits: dict[int, list[tuple[float, float, float, int | None]]] = {}
        for si, t_val, ix, iy, fnid in splits[idx]:
            seg_hits.setdefault(si, []).append((t_val, ix, iy, fnid))

        # Walk original polyline and emit sub-links between consecutive cut points
        pieces: list[tuple[int, int, list[list[float]]]] = []
        cur_u = lk.a_node
        cur_pts: list[list[float]] = [list(pts[0])]
        for si in range(len(pts) - 1):
            hits_here = sorted(seg_hits.get(si, []), key=lambda h: h[0])
            for _t, ix, iy, fnid in hits_here:
                cut_nid = _get_or_make_node(ix, iy, forced_nid=fnid)
                cur_pts.append([ix, iy])
                if cut_nid != cur_u:
                    pieces.append((cur_u, cut_nid, cur_pts))
                    cur_u = cut_nid
                    cur_pts = [[ix, iy]]
            cur_pts.append(list(pts[si + 1]))
        if lk.b_node != cur_u and len(cur_pts) >= 2:
            pieces.append((cur_u, lk.b_node, cur_pts))

        total_len = max(lk.length_m, 1.0)
        for p_i, (u_id, v_id, p_pts) in enumerate(pieces, start=1):
            plen = _polyline_length_m(p_pts)
            sub_fft = (lk.free_flow_time_min * (plen / total_len)) if lk.free_flow_time_min is not None else None
            new_links.append(LinkRecord(
                link_id=f"{lk.link_id}_s{p_i}",
                a_node=u_id,
                b_node=v_id,
                points=p_pts,
                road_class=lk.road_class,
                raw_klass=lk.raw_klass,
                lanes=lk.lanes,
                speed_kmh=lk.speed_kmh,
                capacity=lk.capacity,
                length_m=plen,
                free_flow_time_min=sub_fft,
                one_way=lk.one_way,
                bpr_alpha=lk.bpr_alpha,
                bpr_beta=lk.bpr_beta,
                extra=dict(lk.extra),
            ))

    out.links = new_links
    out.explicit_topology = True
    return out, {
        "intersections_created": len({_coord_key(x, y, is_planar) for x, y in inter_coords}),
        "t_junctions_created": len({_coord_key(x, y, is_planar) for x, y in t_junc_coords}),
        "protected_crossings": protected,
    }


def prune_dangling_stubs(
    bundle: NetworkBundle,
    *,
    min_stub_m: float = 15.0,
) -> tuple[NetworkBundle, int]:
    """Iteratively prune degree-1 dead-end capillary stubs shorter than `min_stub_m`."""
    out = copy.deepcopy(bundle)
    if min_stub_m <= 0.0 or not out.links:
        return out, 0

    pruned = 0
    while True:
        deg: dict[int, int] = {}
        for lk in out.links:
            deg[lk.a_node] = deg.get(lk.a_node, 0) + 1
            deg[lk.b_node] = deg.get(lk.b_node, 0) + 1
        kept: list[LinkRecord] = []
        removed_this_pass = 0
        for lk in out.links:
            is_dangling = (deg.get(lk.a_node, 0) <= 1) or (deg.get(lk.b_node, 0) <= 1)
            if is_dangling and lk.length_m < min_stub_m:
                removed_this_pass += 1
            else:
                kept.append(lk)
        out.links = kept
        pruned += removed_this_pass
        if removed_this_pass == 0:
            break

    # Remove newly orphaned nodes (preserving zone-linked nodes)
    used_nodes = {lk.a_node for lk in out.links} | {lk.b_node for lk in out.links}
    for c in out.connectors:
        used_nodes.add(c.to_node)
    out.nodes = {
        nid: n for nid, n in out.nodes.items()
        if nid in used_nodes or n.is_centroid or n.zone_id is not None
    }
    return out, pruned


def consolidate_complex_intersections(
    bundle: NetworkBundle,
    *,
    radius_m: float = 25.0,
    max_diameter_factor: float = 1.5,
) -> tuple[NetworkBundle, dict[str, int]]:
    """Merge tightly clustered intersection nodes within `radius_m` with bounded diameter & grade protection.

    Protections against red-team topology corruption:
    1. Latitude-adjusted longitude grid (`cos(lat)`) + automatic planar-meter support (never misses high-lat pairs).
    2. Complete-linkage bounded cluster diameter (`<= radius_m * max_diameter_factor`) preventing single-linkage
       transitive collapse of dense corridors.
    3. Never welds Expressway nodes to non-Expressway nodes or merges nodes on different `z_level`s (bridges/tunnels).
    """
    out = copy.deepcopy(bundle)
    if radius_m <= 0.0 or len(out.nodes) < 2:
        return out, {"clusters_merged": 0, "nodes_removed": 0, "micro_links_dropped": 0}

    eligible = [
        nid for nid, n in sorted(out.nodes.items())
        if n.is_thru and not n.is_centroid and not n.is_external
    ]
    if len(eligible) < 2:
        return out, {"clusters_merged": 0, "nodes_removed": 0, "micro_links_dropped": 0}

    # Build per-node road-class & z-level guards so expressways and grade-separated bridges are never welded
    node_has_exp: dict[int, bool] = {}
    node_zset: dict[int, set[int]] = {}
    for lk in out.links:
        z_lv = _link_z_level(lk)
        is_exp = lk.road_class == RoadClass.EXPRESSWAY
        for nid in (lk.a_node, lk.b_node):
            if is_exp:
                node_has_exp[nid] = True
            node_zset.setdefault(nid, set()).add(z_lv)

    def _compatible(u: int, v: int) -> bool:
        if node_has_exp.get(u, False) != node_has_exp.get(v, False):
            return False
        zu = node_zset.get(u) or {0}
        zv = node_zset.get(v) or {0}
        return zu == zv

    is_planar = any(abs(out.nodes[nid].x) > 180.0 or abs(out.nodes[nid].y) > 90.0 for nid in eligible)
    if is_planar:
        cell_x = max(float(radius_m), 1.0)
        cell_y = max(float(radius_m), 1.0)
    else:
        mid_lat = sum(out.nodes[nid].y for nid in eligible) / len(eligible)
        cos_lat = max(math.cos(math.radians(mid_lat)), 0.08)
        cell_y = max(float(radius_m) / 110574.0, 1e-6)
        cell_x = max(float(radius_m) / (111320.0 * cos_lat), 1e-6)

    grid: dict[tuple[int, int], list[int]] = {}
    for nid in eligible:
        n = out.nodes[nid]
        gx, gy = int(math.floor(n.x / cell_x)), int(math.floor(n.y / cell_y))
        grid.setdefault((gx, gy), []).append(nid)

    # Collect compatible close pairs sorted by distance ascending
    pairs: list[tuple[float, int, int]] = []
    for (gx, gy), bucket in grid.items():
        neighbors = []
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                neighbors.extend(grid.get((gx + dx, gy + dy), []))
        for u in bucket:
            nu = out.nodes[u]
            for v in neighbors:
                if v <= u or not _compatible(u, v):
                    continue
                nv = out.nodes[v]
                d = _haversine_m((nu.x, nu.y), (nv.x, nv.y))
                if d <= radius_m:
                    pairs.append((d, u, v))
    pairs.sort(key=lambda item: item[0])

    # Complete-linkage bounded-diameter clustering (prevents transitive corridor collapse)
    max_diam = max(float(radius_m), float(radius_m) * float(max_diameter_factor))
    cluster_of: dict[int, int] = {nid: nid for nid in eligible}
    clusters: dict[int, list[int]] = {nid: [nid] for nid in eligible}

    for _d, u, v in pairs:
        cu, cv = cluster_of[u], cluster_of[v]
        if cu == cv:
            continue
        mu, mv = clusters[cu], clusters[cv]
        # Verify complete-linkage diameter constraint before merging
        can_merge = True
        for a in mu:
            na = out.nodes[a]
            for b in mv:
                nb = out.nodes[b]
                if not _compatible(a, b) or _haversine_m((na.x, na.y), (nb.x, nb.y)) > max_diam:
                    can_merge = False
                    break
            if not can_merge:
                break
        if can_merge:
            keep, drop = (cu, cv) if cu < cv else (cv, cu)
            for m in clusters[drop]:
                cluster_of[m] = keep
                clusters[keep].append(m)
            del clusters[drop]

    remap: dict[int, int] = {}
    merged_clusters = 0
    nodes_removed = 0
    for root, members in clusters.items():
        if len(members) <= 1:
            continue
        merged_clusters += 1
        cx = sum(out.nodes[m].x for m in members) / len(members)
        cy = sum(out.nodes[m].y for m in members) / len(members)
        out.nodes[root].x = cx
        out.nodes[root].y = cy
        for m in members:
            remap[m] = root
            if m != root:
                out.nodes.pop(m, None)
                nodes_removed += 1

    if not remap:
        return out, {"clusters_merged": 0, "nodes_removed": 0, "micro_links_dropped": 0}

    kept_links: list[LinkRecord] = []
    dropped = 0
    for lk in out.links:
        na = remap.get(lk.a_node, lk.a_node)
        nb = remap.get(lk.b_node, lk.b_node)
        if na == nb:
            dropped += 1
            continue
        lk.a_node = na
        lk.b_node = nb
        if lk.points:
            lk.points[0] = [out.nodes[na].x, out.nodes[na].y]
            lk.points[-1] = [out.nodes[nb].x, out.nodes[nb].y]
            lk.length_m = _polyline_length_m(lk.points)
        kept_links.append(lk)
    out.links = kept_links

    for c in out.connectors:
        c.to_node = remap.get(c.to_node, c.to_node)
        if c.to_node in out.nodes:
            c.to_pt = [out.nodes[c.to_node].x, out.nodes[c.to_node].y]

    return out, {
        "clusters_merged": merged_clusters,
        "nodes_removed": nodes_removed,
        "micro_links_dropped": dropped,
    }


def audit_topology_connectivity(bundle: NetworkBundle) -> dict[str, Any]:
    """Audit undirected graph connectivity, dangling nodes, and severe fragmentation (AR-17)."""
    n_nodes = len(bundle.nodes)
    n_links = len(bundle.links)
    if n_nodes == 0 or n_links == 0:
        return {
            "nodes": n_nodes,
            "links": n_links,
            "components": 0,
            "largest_comp_nodes": 0,
            "largest_comp_ratio": 0.0,
            "dangling_nodes": 0,
            "isolated_links": 0,
            "needs_snapping": False,
        }
    adj: dict[int, set[int]] = {nid: set() for nid in bundle.nodes}
    deg: dict[int, int] = {nid: 0 for nid in bundle.nodes}
    for lk in bundle.links:
        adj.setdefault(lk.a_node, set()).add(lk.b_node)
        adj.setdefault(lk.b_node, set()).add(lk.a_node)
        deg[lk.a_node] = deg.get(lk.a_node, 0) + 1
        deg[lk.b_node] = deg.get(lk.b_node, 0) + 1
    seen: set[int] = set()
    comp_sizes: list[int] = []
    for nid in adj:
        if nid in seen or deg.get(nid, 0) == 0:
            continue
        q = [nid]
        seen.add(nid)
        sz = 0
        while q:
            u = q.pop()
            sz += 1
            for v in adj[u]:
                if v not in seen:
                    seen.add(v)
                    q.append(v)
        comp_sizes.append(sz)
    active_nodes = sum(comp_sizes)
    largest = max(comp_sizes) if comp_sizes else 0
    ratio = (largest / active_nodes) if active_nodes > 0 else 0.0
    dangling = sum(1 for d in deg.values() if d == 1)
    isolated_links = sum(1 for sz in comp_sizes if sz == 2)
    needs_snap = len(comp_sizes) > 1 and ratio < 0.5 and n_links >= 4
    return {
        "nodes": n_nodes,
        "active_nodes": active_nodes,
        "links": n_links,
        "components": len(comp_sizes),
        "largest_comp_nodes": largest,
        "largest_comp_ratio": round(ratio, 4),
        "dangling_nodes": dangling,
        "isolated_links": isolated_links,
        "needs_snapping": needs_snap,
    }


def snap_bundle_endpoints(
    bundle: NetworkBundle,
    *,
    snap_m: float = 15.0,
    split_t_junctions: bool = True,
    protect_grade_separated: bool = True,
) -> tuple[NetworkBundle, dict[str, Any]]:
    """Snap gapped link endpoints within `snap_m` and optionally split T-junctions (AR-17).

    Fixes raster-digitized `.dbd`/`.shp` networks (such as `civic_roads.dbd`, 1-15m endpoint gaps)
    so `import_dbd` and `build` yield a routable connected graph rather than isolated 2-node segments.
    """
    before = audit_topology_connectivity(bundle)
    if snap_m <= 0.0 or not bundle.links:
        return copy.deepcopy(bundle), {
            "snap_m": float(snap_m),
            "nodes_merged": 0,
            "t_junctions_created": 0,
            "before": before,
            "after": before,
        }

    # Step 1: spatial complete-linkage endpoint clustering via consolidate_complex_intersections
    cur, cons = consolidate_complex_intersections(bundle, radius_m=float(snap_m), max_diameter_factor=1.6)

    # Step 2: snap dangling endpoints onto nearby link interiors (T-junction splits)
    t_created = 0
    if split_t_junctions and len(cur.links) >= 2:
        cur, sp_stats = split_planar_intersections(
            cur,
            protect_grade_separated=protect_grade_separated,
            t_junction_tol_m=float(snap_m),
        )
        t_created = int(sp_stats.get("t_junctions_created", 0))

    after = audit_topology_connectivity(cur)
    return cur, {
        "snap_m": float(snap_m),
        "clusters_merged": cons["clusters_merged"],
        "nodes_merged": cons["nodes_removed"],
        "micro_links_dropped": cons["micro_links_dropped"],
        "t_junctions_created": t_created,
        "before": before,
        "after": after,
    }


def auto_snap_bundle_if_fragmented(
    bundle: NetworkBundle,
    *,
    snap_m: float = 0.0,
    auto_snap: bool = False,
    target_ratio: float = 0.75,
) -> tuple[NetworkBundle, dict[str, Any] | None]:
    """Apply explicit `snap_m` or progressive `15m -> 25m` auto-snapping when a bundle is severely fragmented."""
    eff_snap = float(snap_m or 0.0)
    if eff_snap > 0.0:
        return snap_bundle_endpoints(bundle, snap_m=eff_snap, split_t_junctions=True)
    if not auto_snap:
        return bundle, None
    pre = audit_topology_connectivity(bundle)
    if not pre.get("needs_snapping"):
        return bundle, None
    snapped, rep = snap_bundle_endpoints(bundle, snap_m=15.0, split_t_junctions=True)
    if rep["after"]["largest_comp_ratio"] < target_ratio:
        snapped2, rep2 = snap_bundle_endpoints(bundle, snap_m=25.0, split_t_junctions=True)
        if rep2["after"]["largest_comp_ratio"] > rep["after"]["largest_comp_ratio"]:
            return snapped2, rep2
    return snapped, rep


def build_clean_network(
    bundle: NetworkBundle,
    *,
    profile: str | dict[str, Any] | None = None,
    split_intersections: bool = True,
    protect_grade_separated: bool = True,
    min_stub_m: float = 15.0,
    consolidate_radius_m: float = 0.0,
    snap_m: float = 0.0,
) -> tuple[NetworkBundle, dict[str, Any]]:
    """Run the full deterministic network hygiene pipeline over a canonical NetworkBundle."""
    in_counts = {"nodes": len(bundle.nodes), "links": len(bundle.links)}
    cur, attr_stats = infer_missing_attributes(bundle, profile=profile)
    snap_stats = None
    if snap_m > 0.0:
        cur, snap_stats = snap_bundle_endpoints(
            cur,
            snap_m=float(snap_m),
            split_t_junctions=False,
            protect_grade_separated=protect_grade_separated,
        )
    split_stats = {"intersections_created": 0, "protected_crossings": 0}
    if split_intersections:
        cur, split_stats = split_planar_intersections(
            cur,
            protect_grade_separated=protect_grade_separated,
            t_junction_tol_m=max(1.0, float(snap_m)),
        )
    stubs_pruned = 0
    if min_stub_m > 0.0:
        cur, stubs_pruned = prune_dangling_stubs(cur, min_stub_m=min_stub_m)
    cons_stats = {"clusters_merged": 0, "nodes_removed": 0, "micro_links_dropped": 0}
    if consolidate_radius_m > 0.0:
        cur, cons_stats = consolidate_complex_intersections(cur, radius_m=consolidate_radius_m)

    report = {
        "ok": True,
        "before": in_counts,
        "after": {"nodes": len(cur.nodes), "links": len(cur.links)},
        "connectivity": audit_topology_connectivity(cur),
        "attributes_inferred": attr_stats,
        "intersections": split_stats,
        "stubs_pruned": stubs_pruned,
        "consolidation": cons_stats,
    }
    if snap_stats is not None:
        report["snapping"] = snap_stats
    return cur, report
