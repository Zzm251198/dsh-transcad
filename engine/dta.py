#!/usr/bin/env python
"""P2: Time-Sliced Quasi-DTA (residual queue carry-over), Select-Link analysis & optional Path4GMNS adapter.

Provides practical dynamic & corridor-level diagnostics with zero heavy external dependencies:
1. `run_quasi_dta`: partitions a peak window into discrete time slices (e.g. 4 x 15-min slices),
   runs BFW equilibrium per slice with residual queue delay feedback, and carries over excess
   demand (`V > C_slice`) as point queues into subsequent periods.
2. `select_link_analysis`: traces which OD pairs and origin/destination zones contribute flow
   through one or more target bottleneck links (e.g. river bridges or congested arterials) at
   equilibrium link costs.
3. `run_path4gmns_optional`: optional bridge exporting canonical GMNS files and invoking
   `path4gmns` if installed, gracefully reporting installation instructions otherwise.
"""
from __future__ import annotations

import copy
import csv
import importlib.util
import os
import tempfile
import time
from typing import Any, Sequence

import numpy as np

from .assignment import TrafficAssignment
from .graph import CSRGraph, _HAS_SCIPY, _csr_matrix, _scipy_dijkstra
from .omx import OMXFile
from .schema import NetworkBundle, export_gmns


def run_quasi_dta(
    graph: CSRGraph,
    od_matrix: np.ndarray,
    zones: Sequence[Any],
    *,
    period_factors: Sequence[float] = (0.75, 1.15, 1.30, 0.80),
    period_minutes: float = 15.0,
    method: str = "bfw",
    max_iter: int = 60,
    rel_gap_tol: float = 1e-3,
    backend: str = "auto",
    node_key_mode: str = "auto",
) -> dict[str, Any]:
    """Multi-period Time-Sliced Quasi-DTA with point-queue residual carry-over between slices.

    - Hourly link capacity `C_h` scales to slice capacity `C_slice = C_h * (period_minutes / 60)`.
    - Hourly OD matrix `OD_h` scales per slice by `(period_minutes / 60) * factor_t`.
    - Residual queue `Q_e(t-1)` adds point-queue delay `Q_e / (C_h / 3600)` to effective free-flow
      time in slice `t`, and excess demand `max(0, Q_e(t-1) + x_e(t) - C_slice)` carries over to `t+1`.
    """
    t0 = time.perf_counter()
    factors = [max(0.0, float(f)) for f in period_factors]
    if not factors:
        raise ValueError("period_factors must be non-empty")
    slice_hours = max(float(period_minutes), 1.0) / 60.0
    base_od = np.asarray(od_matrix, dtype=np.float64)

    n_edges = graph.n_edges
    road_mask = ~graph.edge_is_connector
    base_t0 = graph.edge_t0.copy()
    base_cap_h = graph.edge_cap.copy()
    cap_slice = np.maximum(base_cap_h * slice_hours, 1.0)
    cap_per_sec = np.maximum(base_cap_h / 3600.0, 1e-6)

    queue_veh = np.zeros(n_edges, dtype=np.float64)
    peak_vc = np.zeros(n_edges, dtype=np.float64)
    peak_queue = np.zeros(n_edges, dtype=np.float64)
    peak_flow_hourly = np.zeros(n_edges, dtype=np.float64)
    peak_period = np.zeros(n_edges, dtype=np.int32)

    period_summaries: list[dict[str, Any]] = []
    # Reuse a shallow copy of graph arrays so we never mutate caller's CSRGraph
    g_work = copy.copy(graph)

    for p_idx, fac in enumerate(factors, start=1):
        # Queue from prior slice adds vertical point-queue delay to effective t0
        queue_delay_sec = np.where(road_mask, queue_veh / cap_per_sec, 0.0)
        g_work.edge_t0 = base_t0 + queue_delay_sec
        g_work.edge_cap = cap_slice

        od_slice = base_od * (slice_hours * fac)
        solver = TrafficAssignment(
            g_work,
            method=method,
            max_iter=max_iter,
            rel_gap_tol=rel_gap_tol,
            backend=backend,
        )
        res = solver.execute_matrix(od_slice, zones, node_key_mode=node_key_mode)
        x_slice = res["edge_flows"]

        # Total demand presented to each road link = prior residual queue + new slice arrivals
        demand_e = np.where(road_mask, queue_veh + x_slice, x_slice)
        vc_slice = demand_e / cap_slice
        next_queue = np.where(road_mask, np.maximum(0.0, demand_e - cap_slice), 0.0)
        discharged = demand_e - next_queue

        better = vc_slice > peak_vc
        peak_vc = np.where(better, vc_slice, peak_vc)
        peak_period = np.where(better, p_idx, peak_period)
        peak_queue = np.maximum(peak_queue, next_queue)
        peak_flow_hourly = np.maximum(peak_flow_hourly, demand_e / slice_hours)

        road_vc = vc_slice[road_mask] if np.any(road_mask) else vc_slice
        road_q = next_queue[road_mask] if np.any(road_mask) else next_queue
        max_q_idx = int(np.argmax(next_queue * road_mask)) if n_edges else 0

        period_summaries.append({
            "period": p_idx,
            "demand_factor": round(fac, 4),
            "slice_trips": round(float(np.sum(od_slice)), 2),
            "iterations": res["iterations"],
            "relative_gap": res["relative_gap"],
            "converged": res["converged"],
            "max_vc": round(float(np.max(road_vc)) if road_vc.size else 0.0, 4),
            "congested_links_vc_gt_1": int(np.sum(road_vc > 1.0)),
            "total_queue_veh": round(float(np.sum(road_q)), 2),
            "total_discharged_veh": round(float(np.sum(discharged[road_mask])) if np.any(road_mask) else 0.0, 2),
            "max_queue_link": graph.edge_link_ids[max_q_idx] if float(next_queue[max_q_idx]) > 0 else None,
            "max_queue_veh": round(float(next_queue[max_q_idx]), 2) if n_edges else 0.0,
        })
        queue_veh = next_queue

    bottlenecks = []
    for eidx in range(n_edges):
        if graph.edge_is_connector[eidx]:
            continue
        if peak_vc[eidx] > 1.0 or peak_queue[eidx] > 0.0:
            bottlenecks.append({
                "link_id": graph.edge_link_ids[eidx],
                "peak_vc": round(float(peak_vc[eidx]), 4),
                "peak_period": int(peak_period[eidx]),
                "peak_queue_veh": round(float(peak_queue[eidx]), 2),
                "peak_demand_pcu_h": round(float(peak_flow_hourly[eidx]), 2),
            })
    bottlenecks.sort(key=lambda item: (-item["peak_queue_veh"], -item["peak_vc"]))

    return {
        "ok": True,
        "mode": "time_sliced_quasi_dta",
        "method": method,
        "periods": len(factors),
        "period_minutes": float(period_minutes),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        "max_peak_vc": round(float(np.max(peak_vc[road_mask])) if np.any(road_mask) else 0.0, 4),
        "max_residual_queue_veh": round(float(np.max(peak_queue[road_mask])) if np.any(road_mask) else 0.0, 2),
        "ending_queue_veh": round(float(np.sum(queue_veh[road_mask])) if np.any(road_mask) else 0.0, 2),
        "period_summaries": period_summaries,
        "dynamic_bottlenecks": bottlenecks[:25],
    }


def select_link_analysis(
    graph: CSRGraph,
    target_link_ids: Sequence[str | int],
    od_matrix: np.ndarray,
    zones: Sequence[Any],
    *,
    edge_flows: np.ndarray | None = None,
    backend: str = "auto",
    node_key_mode: str = "auto",
    top_n: int = 20,
) -> dict[str, Any]:
    """Trace OD pairs, origin/destination zones, and bundle flows traversing `target_link_ids`."""
    wanted = {str(x) for x in target_link_ids}
    target_edges = {eidx for eidx, lid in enumerate(graph.edge_link_ids) if str(lid) in wanted}
    if not target_edges:
        return {
            "ok": False,
            "kind": "missing_link",
            "message": f"none of target_link_ids {sorted(wanted)} exist in graph",
        }

    c_e = graph.bpr_edge_cost(np.asarray(edge_flows, dtype=np.float64)) if edge_flows is not None else graph.edge_t0
    arc_costs = c_e[graph.arc_to_edge]
    slot_costs, slot_best_arc = graph._slot_costs_and_arcs(arc_costs)
    slot_costs_pos = np.maximum(slot_costs, 1e-12)

    k2i = graph.key_to_idx

    def _resolve_idx(z: Any) -> int | None:
        if node_key_mode == "raw":
            return k2i.get(z)
        for cand in (("zone", z), ("node", z), z):
            if cand in k2i:
                return k2i[cand]
        return None

    mat = np.asarray(od_matrix, dtype=np.float64)
    n_z = len(zones)
    z_indices = [_resolve_idx(z) for z in zones]
    active_origins = [i for i in range(n_z) if z_indices[i] is not None and float(np.sum(mat[i, :])) > 1e-9]

    use_scipy = (backend == "scipy") or (backend == "auto" and _HAS_SCIPY)
    n_rn = int(graph.n_route_nodes)
    pair_to_slot = graph._pair_to_slot
    slot_best_list = slot_best_arc.tolist()
    arc_to_edge_list = graph.arc_to_edge.tolist()

    if use_scipy and active_origins:
        csr = _csr_matrix((slot_costs_pos, graph.csr_indices, graph.csr_indptr), shape=(n_rn, n_rn), copy=False)
        origin_routes = np.array([int(graph.origin_route_idx[z_indices[i]]) for i in active_origins], dtype=np.int32)
        _, pred_mat = _scipy_dijkstra(csr, directed=True, indices=origin_routes, return_predecessors=True)
        preds_by_oi = {oi: pred_mat[row_i].tolist() for row_i, oi in enumerate(active_origins)}
    else:
        slot_list = slot_costs_pos.tolist()
        preds_by_oi = {
            oi: graph._dijkstra_python(int(graph.origin_route_idx[z_indices[oi]]), slot_list)[1]
            for oi in active_origins
        }

    selected_pairs: list[dict[str, Any]] = []
    origin_contrib: dict[Any, float] = {}
    dest_contrib: dict[Any, float] = {}
    bundle_edge_flow: dict[int, float] = {}
    total_selected = 0.0
    total_demand = float(np.sum(mat))

    for oi in active_origins:
        src_route = int(graph.origin_route_idx[z_indices[oi]])
        pred_list = preds_by_oi[oi]
        for di in range(n_z):
            if oi == di:
                continue
            trips = float(mat[oi, di])
            if trips <= 1e-9 or z_indices[di] is None:
                continue
            cur = int(z_indices[di])
            if pred_list[cur] < 0:
                continue
            path_edges: list[int] = []
            hit_target = False
            guard = 0
            while cur != src_route and cur >= 0 and guard <= n_rn:
                pu = pred_list[cur]
                if pu < 0:
                    path_edges = []
                    break
                slot = pair_to_slot[pu * n_rn + cur]
                eidx = arc_to_edge_list[slot_best_list[slot]]
                path_edges.append(eidx)
                if eidx in target_edges:
                    hit_target = True
                cur = pu
                guard += 1
            if cur == src_route and hit_target:
                oz, dz = zones[oi], zones[di]
                total_selected += trips
                origin_contrib[oz] = origin_contrib.get(oz, 0.0) + trips
                dest_contrib[dz] = dest_contrib.get(dz, 0.0) + trips
                selected_pairs.append({"from_zone": oz, "to_zone": dz, "trips": round(trips, 2)})
                for eidx in path_edges:
                    if not graph.edge_is_connector[eidx]:
                        bundle_edge_flow[eidx] = bundle_edge_flow.get(eidx, 0.0) + trips

    selected_pairs.sort(key=lambda item: -item["trips"])
    for item in selected_pairs:
        item["share_pct"] = round(100.0 * item["trips"] / max(total_selected, 1e-9), 2)

    top_origins = sorted(
        [{"zone_id": k, "trips": round(v, 2), "share_pct": round(100.0 * v / max(total_selected, 1e-9), 2)}
         for k, v in origin_contrib.items()],
        key=lambda x: -x["trips"],
    )[:top_n]
    top_dests = sorted(
        [{"zone_id": k, "trips": round(v, 2), "share_pct": round(100.0 * v / max(total_selected, 1e-9), 2)}
         for k, v in dest_contrib.items()],
        key=lambda x: -x["trips"],
    )[:top_n]
    corridor_links = sorted(
        [{"link_id": graph.edge_link_ids[eidx], "bundle_flow": round(v, 2)} for eidx, v in bundle_edge_flow.items()],
        key=lambda x: -x["bundle_flow"],
    )[:top_n]

    return {
        "ok": True,
        "target_link_ids": sorted(wanted),
        "total_selected_trips": round(total_selected, 2),
        "share_of_total_demand_pct": round(100.0 * total_selected / max(total_demand, 1e-9), 2),
        "selected_od_count": len(selected_pairs),
        "top_od_pairs": selected_pairs[:top_n],
        "top_origin_zones": top_origins,
        "top_destination_zones": top_dests,
        "corridor_bundle_links": corridor_links,
    }


def has_path4gmns() -> bool:
    return importlib.util.find_spec("path4gmns") is not None


def run_path4gmns_optional(
    bundle: NetworkBundle,
    omx: OMXFile,
    *,
    work_dir: str | None = None,
    matrix_name: str | None = None,
    column_gen_num: int = 20,
    column_update_num: int = 20,
) -> dict[str, Any]:
    """Optional external adapter handing canonical GMNS files to `path4gmns` if installed."""
    target_dir = work_dir or tempfile.mkdtemp(prefix="dsh-p4g-")
    gmns_info = export_gmns(bundle, target_dir)
    demand_csv = os.path.join(target_dir, "demand.csv")
    pairs, _ = omx.to_od_pairs(matrix_name=matrix_name)
    with open(demand_csv, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["o_zone_id", "d_zone_id", "volume"])
        for p in pairs:
            w.writerow([p["from_zone"], p["to_zone"], round(float(p["trips"]), 4)])

    if not has_path4gmns():
        return {
            "ok": False,
            "kind": "optional_dependency_missing",
            "message": "path4gmns is not installed; GMNS files were exported cleanly and are ready for external execution",
            "hint": "Install optional backend with `pip install path4gmns` or use built-in `run_quasi_dta` / `bfw`",
            "gmns_exported": {**gmns_info, "demand_csv": os.path.abspath(demand_csv)},
        }

    import path4gmns as pg  # type: ignore

    net = pg.read_network(input_dir=target_dir)
    pg.read_demand(net, input_dir=target_dir)
    pg.perform_column_generation(int(column_gen_num), int(column_update_num), net)
    pg.output_link_performance(net, output_dir=target_dir)
    perf_csv = os.path.join(target_dir, "link_performance.csv")
    return {
        "ok": os.path.isfile(perf_csv),
        "backend": "path4gmns",
        "work_dir": os.path.abspath(target_dir),
        "link_performance_csv": os.path.abspath(perf_csv),
        "gmns_exported": {**gmns_info, "demand_csv": os.path.abspath(demand_csv)},
    }
