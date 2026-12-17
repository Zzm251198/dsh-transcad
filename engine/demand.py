#!/usr/bin/env python
"""P1b: Four-step demand generation (Trip Generation + CSR Skim Matrix + Doubly-Constrained Gravity Model).

Builds directly on our human-planner TAZ polygons (`engine.taz`) rather than regressing to
uniform grid cells (`grid2demand`), while achieving full four-step automation:
1. `generate_trip_ends`: estimate balanced zonal Productions & Attractions from land use, area,
   and optional POI weights (preserving existing non-zero P/A values unless `overwrite=True`).
2. `compute_skim_matrix`: compute zone-to-zone travel-time skim matrix (minutes) directly on
   `CSRGraph` (using compiled SciPy C `csgraph.dijkstra` or flat-array Python CSR fallback).
3. `run_gravity_model`: doubly-constrained Furness gravity distribution (`T_ij = A_i B_j P_i A_j f(c_ij)`)
   returning an `OMXFile` carrying both `/data/trips` and `/data/skim_time`.
4. `run_four_step`: end-to-end in-process pipeline:
   Clean Network -> Human TAZ -> SQLite TrafficProject -> Trip Gen -> Skim -> Gravity -> OMX -> BFW UE.
"""
from __future__ import annotations

import math
import os
from typing import Any, Sequence

import numpy as np

from .assignment import assign_project
from .graph import CSRGraph, _HAS_SCIPY, _csr_matrix, _scipy_dijkstra
from .network_builder import build_clean_network
from .omx import OMXFile
from .project import TrafficProject
from .schema import NetworkBundle, ZoneRecord, load_network

# Peak-hour trip production / attraction rates (pcu/h per km^2) calibrated to NCHRP 716 / urban CBD priors
DEFAULT_LAND_USE_RATES: dict[str, tuple[float, float]] = {
    "residential": (420.0, 260.0),
    "cbd_core": (650.0, 920.0),
    "cbd_north": (480.0, 540.0),
    "commercial": (450.0, 620.0),
    "industrial": (340.0, 320.0),
    "mixed": (440.0, 440.0),
    "external_station": (5200.0, 4800.0),  # applied to small ~0.22 km2 portal area -> ~1100 pcu/h
    "default": (380.0, 380.0),
}


def generate_trip_ends(
    zones: Sequence[ZoneRecord],
    *,
    rates: dict[str, tuple[float, float]] | None = None,
    poi_counts: dict[int, float] | None = None,
    overwrite: bool = False,
) -> tuple[list[int], np.ndarray, np.ndarray, dict[str, Any]]:
    """Compute balanced zonal Productions `P` and Attractions `A` (total P == total A)."""
    rate_map = dict(DEFAULT_LAND_USE_RATES)
    if rates:
        for k, v in rates.items():
            rate_map[str(k).strip().lower()] = (float(v[0]), float(v[1]))

    z_ids: list[int] = []
    prod_list: list[float] = []
    attr_list: list[float] = []
    estimated_count = 0

    for z in zones:
        z_ids.append(int(z.zone_id))
        if (not overwrite) and (z.production > 0.0 or z.attraction > 0.0):
            prod_list.append(max(0.0, float(z.production)))
            attr_list.append(max(0.0, float(z.attraction)))
            continue
        lu = (z.land_use or ("external_station" if z.zone_type == "external" else "default")).strip().lower()
        pr, ar = rate_map.get(lu, rate_map["default"])
        area = max(float(z.area_km2), 0.15 if z.zone_type == "external" else 0.35)
        poi_mult = 1.0 + 0.08 * float((poi_counts or {}).get(z.zone_id, 0.0))
        prod_list.append(round(pr * area * poi_mult, 2))
        attr_list.append(round(ar * area * poi_mult, 2))
        estimated_count += 1

    P = np.array(prod_list, dtype=np.float64)
    A = np.array(attr_list, dtype=np.float64)
    sum_p = float(P.sum())
    sum_a = float(A.sum())
    if sum_p > 0.0 and sum_a > 0.0 and abs(sum_p - sum_a) > 1e-6:
        A = A * (sum_p / sum_a)
    return z_ids, P, A, {
        "zones": len(z_ids),
        "estimated_zones": estimated_count,
        "total_productions": round(float(P.sum()), 2),
        "total_attractions": round(float(A.sum()), 2),
    }


def compute_skim_matrix(
    graph: CSRGraph,
    zone_ids: Sequence[Any],
    *,
    edge_flows: np.ndarray | None = None,
    backend: str = "auto",
    intrazonal_factor: float = 0.5,
    min_intrazonal_min: float = 1.5,
    unreachable_min: float = 999.0,
) -> np.ndarray:
    """Compute zone-to-zone travel time skim matrix (in minutes) on `CSRGraph`."""
    n_z = len(zone_ids)
    skim = np.full((n_z, n_z), float(unreachable_min), dtype=np.float64)
    if n_z == 0 or graph.n_arcs == 0:
        return skim

    if edge_flows is not None:
        c_e = graph.bpr_edge_cost(np.asarray(edge_flows, dtype=np.float64))
    else:
        c_e = graph.edge_t0
    arc_costs = c_e[graph.arc_to_edge]
    slot_costs, _ = graph._slot_costs_and_arcs(arc_costs)
    slot_costs_pos = np.maximum(slot_costs, 1e-12)

    k2i = graph.key_to_idx
    origin_route: list[int] = []
    dest_idx: list[int] = []
    valid_pos: list[int] = []
    for pos, z in enumerate(zone_ids):
        idx = k2i.get(("zone", z))
        if idx is None:
            idx = k2i.get(("node", z))
        if idx is None:
            idx = k2i.get(z)
        if idx is not None:
            valid_pos.append(pos)
            origin_route.append(int(graph.origin_route_idx[idx]))
            dest_idx.append(int(idx))

    if not valid_pos:
        return skim

    use_scipy = (backend == "scipy") or (backend == "auto" and _HAS_SCIPY)
    n_rn = int(graph.n_route_nodes)
    dest_arr = np.array(dest_idx, dtype=np.int32)

    if use_scipy:
        csr = _csr_matrix((slot_costs_pos, graph.csr_indices, graph.csr_indptr), shape=(n_rn, n_rn), copy=False)
        dist_mat = _scipy_dijkstra(csr, directed=True, indices=np.array(origin_route, dtype=np.int32), return_predecessors=False)
        for r_i, z_row in enumerate(valid_pos):
            d_sec = dist_mat[r_i, dest_arr]
            for c_i, z_col in enumerate(valid_pos):
                if math.isfinite(float(d_sec[c_i])):
                    skim[z_row, z_col] = float(d_sec[c_i]) / 60.0
    else:
        slot_list = slot_costs_pos.tolist()
        for z_row, src in zip(valid_pos, origin_route):
            dist_list, _ = graph._dijkstra_python(src, slot_list)
            for z_col, d_node in zip(valid_pos, dest_idx):
                val = dist_list[d_node]
                if math.isfinite(val):
                    skim[z_row, z_col] = float(val) / 60.0

    # Estimate intrazonal diagonal times as intrazonal_factor * nearest neighbor time
    for i in range(n_z):
        row = skim[i]
        finite_off = [float(row[j]) for j in range(n_z) if j != i and row[j] < unreachable_min * 0.99]
        if finite_off:
            skim[i, i] = max(float(min_intrazonal_min), float(intrazonal_factor) * min(finite_off))
        else:
            skim[i, i] = float(min_intrazonal_min)
    return skim


def run_gravity_model(
    zone_ids: Sequence[int | str],
    productions: np.ndarray,
    attractions: np.ndarray,
    cost_matrix_min: np.ndarray,
    *,
    gamma: float = 0.12,
    beta_power: float = 0.0,
    allow_intrazonal: bool = False,
    max_iter: int = 200,
    tol: float = 1e-6,
    matrix_name: str = "trips",
) -> tuple[OMXFile, dict[str, Any]]:
    """Doubly-constrained Furness gravity model returning an OMXFile with `/data/trips` and `/data/skim_time`."""
    P = np.maximum(np.asarray(productions, dtype=np.float64), 0.0)
    A = np.maximum(np.asarray(attractions, dtype=np.float64), 0.0)
    C = np.maximum(np.asarray(cost_matrix_min, dtype=np.float64), 0.1)
    n = len(zone_ids)
    if P.shape != (n,) or A.shape != (n,) or C.shape != (n, n):
        raise ValueError(f"Gravity shape mismatch: zones={n}, P={P.shape}, A={A.shape}, C={C.shape}")

    sum_p = float(P.sum())
    sum_a = float(A.sum())
    if sum_p > 0.0 and sum_a > 0.0 and abs(sum_p - sum_a) > 1e-6:
        A = A * (sum_p / sum_a)

    # Friction factor f(c_ij) = c_ij^(-beta_power) * exp(-gamma * c_ij)
    F = np.exp(-float(gamma) * C)
    if abs(float(beta_power)) > 1e-12:
        F = F * np.power(C, -float(beta_power))
    F = np.where(C >= 900.0, 0.0, F)
    if not allow_intrazonal and n > 1:
        np.fill_diagonal(F, 0.0)

    # Keep unreachable zones strictly zeroed (never hallucinate 999-min phantom trips)
    unreachable_origins = [zone_ids[i] for i in range(n) if P[i] > 0.0 and float(F[i, :].sum()) <= 1e-15]
    unreachable_dests = [zone_ids[j] for j in range(n) if A[j] > 0.0 and float(F[:, j].sum()) <= 1e-15]
    P_eff = P.copy()
    A_eff = A.copy()
    dropped_prod = 0.0
    dropped_attr = 0.0
    for i in range(n):
        if P_eff[i] > 0.0 and float(F[i, :].sum()) <= 1e-15:
            dropped_prod += float(P_eff[i])
            P_eff[i] = 0.0
    for j in range(n):
        if A_eff[j] > 0.0 and float(F[:, j].sum()) <= 1e-15:
            dropped_attr += float(A_eff[j])
            A_eff[j] = 0.0
    # Re-balance reachable attractions to match reachable productions
    sum_pe = float(P_eff.sum())
    sum_ae = float(A_eff.sum())
    if sum_pe > 0.0 and sum_ae > 0.0 and abs(sum_pe - sum_ae) > 1e-6:
        A_eff = A_eff * (sum_pe / sum_ae)

    # Doubly-constrained Furness balancing over reachable zone pairs only
    T = np.outer(P_eff, A_eff) * F
    max_err = 0.0 if sum_pe <= 1e-12 else 1.0
    iters = 0
    if sum_pe > 1e-12 and sum_ae > 1e-12:
        for it in range(1, int(max_iter) + 1):
            iters = it
            rs = T.sum(axis=1)
            row_scale = np.where(rs > 1e-15, P_eff / np.maximum(rs, 1e-15), 0.0)
            T *= row_scale[:, None]

            cs = T.sum(axis=0)
            col_scale = np.where(cs > 1e-15, A_eff / np.maximum(cs, 1e-15), 0.0)
            T *= col_scale[None, :]

            max_err = max(
                float(np.max(np.abs(T.sum(axis=1) - P_eff))) if n else 0.0,
                float(np.max(np.abs(T.sum(axis=0) - A_eff))) if n else 0.0,
            )
            if max_err <= tol:
                break

    total_trips = float(T.sum())
    mean_trip_time = float(np.sum(T * C) / max(total_trips, 1e-9)) if total_trips > 1e-9 else 0.0

    omx = OMXFile(
        shape=(n, n),
        attributes={"generator": "dsh-transcad.gravity", "gamma": float(gamma), "beta_power": float(beta_power)},
    )
    omx.add_matrix(matrix_name, T, attrs={"units": "trips"})
    omx.add_matrix("skim_time", C, attrs={"units": "minutes"})
    omx.add_lookup("zone_id", list(zone_ids))

    has_unreachable = bool(unreachable_origins or unreachable_dests)
    report: dict[str, Any] = {
        "ok": bool(max_err <= 1e-2 and not has_unreachable),
        "iterations": iters,
        "max_residual": round(max_err, 6),
        "total_trips": round(total_trips, 2),
        "mean_trip_time_min": round(mean_trip_time, 3),
        "nonzero_od_pairs": int(np.count_nonzero(T > 1e-6)),
        "gamma": float(gamma),
        "allow_intrazonal": bool(allow_intrazonal),
        "unreachable_origin_zones": unreachable_origins,
        "unreachable_dest_zones": unreachable_dests,
        "dropped_production_trips": round(dropped_prod, 2),
        "dropped_attraction_trips": round(dropped_attr, 2),
    }
    if has_unreachable:
        report["warning"] = (
            f"disconnected zones excluded from gravity distribution (origins={unreachable_origins}, "
            f"dests={unreachable_dests}); fix connectors before trusting demand totals"
        )
    return omx, report


def run_four_step(
    network_source: str | NetworkBundle,
    *,
    taz_source: str | None = None,
    project_path: str = ":memory:",
    omx_out: str | None = None,
    profile: str | None = None,
    clean_network: bool = True,
    consolidate_radius_m: float = 0.0,
    gamma: float = 0.12,
    method: str = "bfw",
    max_iter: int = 100,
    rel_gap_tol: float = 1e-3,
    one_way: bool = False,
    feedback_iters: int = 3,
    feedback_tol_min: float = 0.05,
) -> dict[str, Any]:
    """End-to-end 4-step in-process pipeline with MSA congested-skim feedback loop."""
    bundle = load_network(network_source, taz_source=taz_source, one_way=one_way)
    clean_report = None
    if clean_network:
        bundle, clean_report = build_clean_network(
            bundle,
            profile=profile,
            split_intersections=not bundle.explicit_topology,
            consolidate_radius_m=consolidate_radius_m,
        )

    with TrafficProject(project_path) as proj:
        imp = proj.import_bundle(bundle)
        topo = proj.validate_topology()
        graph = proj.to_csr_graph()

        if bundle.zones:
            z_ids, P, A, gen_rep = generate_trip_ends(bundle.zones)
        else:
            synth_zones = [
                ZoneRecord(zone_id=nid, cx=n.x, cy=n.y, area_km2=1.0, land_use="mixed")
                for nid, n in sorted(bundle.nodes.items())
            ]
            z_ids, P, A, gen_rep = generate_trip_ends(synth_zones)

        skim_cur = compute_skim_matrix(graph, z_ids)
        n_fb = max(1, int(feedback_iters))
        fb_diff = 0.0
        fb_done = 0
        omx = None
        grav_rep: dict[str, Any] = {}
        assign_res: dict[str, Any] = {}
        skim_cong = skim_cur

        for fb in range(1, n_fb + 1):
            fb_done = fb
            omx, grav_rep = run_gravity_model(z_ids, P, A, skim_cur, gamma=gamma)
            assign_res = assign_project(
                proj,
                omx,
                matrix_name="trips",
                method=method,
                max_iter=max_iter,
                rel_gap_tol=rel_gap_tol,
                save_run_name=f"four_step_{method}" if fb == n_fb else None,
            )
            skim_cong = compute_skim_matrix(graph, z_ids, edge_flows=assign_res["edge_flows"])
            valid_mask = (skim_cur < 900.0) & (skim_cong < 900.0)
            fb_diff = float(np.max(np.abs(skim_cong[valid_mask] - skim_cur[valid_mask]))) if np.any(valid_mask) else 0.0
            if fb_diff <= float(feedback_tol_min) or fb == n_fb:
                if fb < n_fb:
                    assign_res["run_id"] = proj.save_assignment_result(f"four_step_{method}", assign_res)
                break
            # MSA feedback damping for skim consistency
            w = 1.0 / (fb + 1.0)
            skim_cur = (1.0 - w) * skim_cur + w * skim_cong

        assert omx is not None
        omx.add_matrix("skim_congested", skim_cong, attrs={"units": "minutes"})
        omx_saved = omx.save(omx_out) if omx_out else None

    return {
        "ok": bool(grav_rep.get("ok") and assign_res.get("ok")),
        "clean_network": clean_report,
        "project": {**imp, "topology_ok": topo["ok"]},
        "trip_generation": gen_rep,
        "gravity": grav_rep,
        "feedback_iterations": fb_done,
        "feedback_max_skim_diff_min": round(fb_diff, 4),
        "omx": omx_saved or omx.summary(),
        "assignment": {
            k: v for k, v in assign_res.items()
            if k not in ("arc_flows", "edge_flows", "arc_costs", "link_records")
        },
        "mean_congested_skim_min": round(float(np.mean(skim_cong[skim_cong < 900.0])) if np.any(skim_cong < 900.0) else 0.0, 3),
    }
