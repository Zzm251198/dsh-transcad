#!/usr/bin/env python
"""Bi-Level Select-Link Gradient OD Matrix Estimation (ODME).

Inspired by AequilibraE's gradient/select-link ODME and Spiess (1990) entropy-regularized
calibration, built directly over `engine.CSRGraph` + `engine.TrafficAssignment`:
  - Outer loop (bi-level): evaluates equilibrium UE flows and traces proportional multi-path
    Select-Link assignment shares P_{a, (i,j)} simultaneously for all observed links in one pass
    of shortest-path trees.
  - Inner quadratic subproblem (bounded Nesterov projected gradient): minimizes GEH-balanced
    link-flow discrepancy + prior-OD structure regularization subject to non-negativity and
    structural bounds `T_ij in [min_scale * T0_ij, max_scale * T0_ij]`.
  - Monotonic best-iterate tracking guarantees calibrated OD never degrades validation accuracy.
"""
from __future__ import annotations

import time
from typing import Any, Mapping, Sequence

import numpy as np

from .assignment import TrafficAssignment, _exact_bisection_line_search
from .graph import CSRGraph, has_scipy_csgraph
from .omx import OMXFile
from .validation import load_observed_counts, validate_link_flows

try:
    from scipy.sparse import csr_matrix as _csr_matrix
    from scipy.sparse.csgraph import dijkstra as _scipy_dijkstra
    _HAS_SCIPY = True
except Exception:
    _HAS_SCIPY = False


def _trace_obs_shares_aon(
    graph: CSRGraph,
    edge_to_obs: dict[int, int],
    n_obs: int,
    arc_costs: np.ndarray,
    active_origins: list[int],
    z_indices: list[int | None],
    pair_od_indices: list[tuple[int, int]],
    origin_to_pairs: dict[int, list[tuple[int, int]]],
    t_vec: np.ndarray,
    *,
    backend: str = "auto",
) -> tuple[np.ndarray, np.ndarray]:
    """Single AON pass returning `(y_arcs, P_aon[n_obs, n_pairs])` for all observed links at once."""
    n_pairs = len(pair_od_indices)
    y_arcs = np.zeros(graph.n_arcs, dtype=np.float64)
    P_aon = np.zeros((n_obs, n_pairs), dtype=np.float64)
    if not active_origins or n_pairs == 0:
        return y_arcs, P_aon

    slot_costs, slot_best_arc = graph._slot_costs_and_arcs(arc_costs)
    slot_costs_pos = np.maximum(slot_costs, 1e-12)
    use_scipy = (backend == "scipy") or (backend == "auto" and _HAS_SCIPY)
    n_rn = int(graph.n_route_nodes)
    pair_to_slot = graph._pair_to_slot
    slot_best_list = slot_best_arc.tolist()
    arc_to_edge_list = graph.arc_to_edge.tolist()

    if use_scipy:
        csr = _csr_matrix((slot_costs_pos, graph.csr_indices, graph.csr_indptr), shape=(n_rn, n_rn), copy=False)
        origin_routes = np.array([int(graph.origin_route_idx[z_indices[oi]]) for oi in active_origins], dtype=np.int32)
        _, pred_mat = _scipy_dijkstra(csr, directed=True, indices=origin_routes, return_predecessors=True)
        preds_by_oi = {oi: pred_mat[row_i].tolist() for row_i, oi in enumerate(active_origins)}
    else:
        slot_list = slot_costs_pos.tolist()
        preds_by_oi = {
            oi: graph._dijkstra_python(int(graph.origin_route_idx[z_indices[oi]]), slot_list)[1]
            for oi in active_origins
        }

    for oi in active_origins:
        src_route = int(graph.origin_route_idx[z_indices[oi]])
        pred_list = preds_by_oi[oi]
        for di, pk in origin_to_pairs.get(oi, []):
            trips = float(t_vec[pk])
            if trips <= 1e-12 or z_indices[di] is None:
                continue
            cur = int(z_indices[di])
            if pred_list[cur] < 0:
                continue
            path_arcs: list[int] = []
            hit_obs: set[int] = set()
            guard = 0
            while cur != src_route and cur >= 0 and guard <= n_rn:
                pu = pred_list[cur]
                if pu < 0:
                    path_arcs = []
                    break
                slot = pair_to_slot[pu * n_rn + cur]
                aidx = slot_best_list[slot]
                eidx = arc_to_edge_list[aidx]
                path_arcs.append(aidx)
                oi_obs = edge_to_obs.get(eidx)
                if oi_obs is not None:
                    hit_obs.add(oi_obs)
                cur = pu
                guard += 1
            if cur == src_route and path_arcs:
                for aidx in path_arcs:
                    y_arcs[aidx] += trips
                for oi_obs in hit_obs:
                    P_aon[oi_obs, pk] = 1.0
    return y_arcs, P_aon


def _ue_with_select_link_matrix(
    graph: CSRGraph,
    edge_to_obs: dict[int, int],
    n_obs: int,
    active_origins: list[int],
    z_indices: list[int | None],
    pair_od_indices: list[tuple[int, int]],
    origin_to_pairs: dict[int, list[tuple[int, int]]],
    t_vec: np.ndarray,
    *,
    max_iter: int = 50,
    rel_gap_tol: float = 1e-3,
    backend: str = "auto",
) -> tuple[np.ndarray, np.ndarray, float, int]:
    """Run Frank-Wolfe UE while simultaneously tracking proportional Select-Link matrix P[n_obs, n_pairs]."""
    t0_arc = graph.edge_t0[graph.arc_to_edge]
    x, P = _trace_obs_shares_aon(
        graph, edge_to_obs, n_obs, t0_arc, active_origins, z_indices,
        pair_od_indices, origin_to_pairs, t_vec, backend=backend,
    )
    rg = 1.0
    iters = 0
    for it in range(1, max(1, int(max_iter)) + 1):
        iters = it
        x_u = graph.arc_to_bpr_sum(x)
        c_u = graph.bpr_unit_cost(x_u)
        c_arc = c_u if graph.directional_bpr else c_u[graph.arc_to_edge]

        y, P_aon = _trace_obs_shares_aon(
            graph, edge_to_obs, n_obs, c_arc, active_origins, z_indices,
            pair_od_indices, origin_to_pairs, t_vec, backend=backend,
        )
        tstt = float(np.dot(c_arc, x))
        sptt = float(np.dot(c_arc, y))
        rg = abs(tstt - sptt) / max(tstt, 1e-9)
        if rg <= rel_gap_tol:
            break
        d_u = graph.arc_to_bpr_sum(y - x)
        lam = _exact_bisection_line_search(graph, x_u, d_u)
        if lam <= 1e-12:
            break
        x = x + lam * (y - x)
        P = (1.0 - lam) * P + lam * P_aon
    return x, P, rg, iters


def _solve_bounded_od_subproblem(
    P: np.ndarray,
    v_obs: np.ndarray,
    t0: np.ndarray,
    t_init: np.ndarray,
    *,
    obs_weights: np.ndarray,
    prior_weight: float,
    lo: np.ndarray,
    hi: np.ndarray,
    steps: int = 80,
) -> np.ndarray:
    """Solve convex bounded quadratic ODME subproblem via FISTA / Nesterov projected gradient."""
    # Objective: 0.5 * sum_a w_a * (P t - v_obs)_a^2 + 0.5 * lam * sum_k d0_k * (t_k - t0_k)^2
    w = obs_weights / np.maximum(v_obs, 50.0)
    d0 = prior_weight / np.maximum(t0, 10.0)

    # Estimate Lipschitz constant L = ||P^T W P + diag(d0)||_2 via power iteration
    PtW = P.T * w[None, :]
    v = np.ones(len(t0), dtype=np.float64)
    v /= max(float(np.linalg.norm(v)), 1e-12)
    L = 1.0
    for _ in range(8):
        Hv = PtW @ (P @ v) + d0 * v
        nrm = float(np.linalg.norm(Hv))
        if nrm <= 1e-15:
            L = 1.0
            break
        L = nrm
        v = Hv / nrm
    step = 0.9 / max(L, 1e-9)

    t = np.clip(t_init.copy(), lo, hi)
    z = t.copy()
    theta = 1.0
    for _ in range(steps):
        grad = PtW @ (P @ z - v_obs) + d0 * (z - t0)
        t_next = np.clip(z - step * grad, lo, hi)
        theta_next = 0.5 * (1.0 + np.sqrt(1.0 + 4.0 * theta * theta))
        beta = (theta - 1.0) / theta_next
        z = np.clip(t_next + beta * (t_next - t), lo, hi)
        t = t_next
        theta = theta_next
    return t


def calibrate_od_matrix(
    graph: CSRGraph,
    prior_omx: OMXFile,
    observed_source: str | Sequence[dict[str, Any]] | Mapping[str, float],
    *,
    matrix_name: str | None = None,
    max_outer_iter: int = 12,
    inner_max_iter: int = 50,
    inner_rel_gap: float = 1e-3,
    prior_weight: float = 0.02,
    damping: float = 0.65,
    min_scale: float = 0.15,
    max_scale: float = 4.0,
    backend: str = "auto",
    screenline_map: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, Any]:
    """Bi-level Select-Link Gradient ODME calibrating `prior_omx` against observed link counts."""
    t_start = time.perf_counter()
    mname = matrix_name or prior_omx.list_matrices()[0]
    T0 = np.asarray(prior_omx.get_matrix(mname), dtype=np.float64).copy()
    zones = list(prior_omx.get_lookup())
    n_z = len(zones)

    obs_rows = load_observed_counts(observed_source)
    link_to_eidx = {str(lid): idx for idx, lid in enumerate(graph.edge_link_ids) if not graph.edge_is_connector[idx]}

    matched_obs_rows: list[dict[str, Any]] = []
    edge_to_obs: dict[int, int] = {}
    for row in obs_rows:
        lid = str(row["link_id"])
        eidx = link_to_eidx.get(lid)
        if eidx is not None and eidx not in edge_to_obs:
            edge_to_obs[eidx] = len(matched_obs_rows)
            matched_obs_rows.append(row)

    if not matched_obs_rows:
        return {
            "ok": False,
            "kind": "no_matching_links",
            "message": f"0 of {len(obs_rows)} observed link counts matched graph road links",
        }

    n_obs = len(matched_obs_rows)
    v_obs = np.array([float(r["observed"]) for r in matched_obs_rows], dtype=np.float64)
    obs_weights = np.array([float(r.get("weight", 1.0) or 1.0) for r in matched_obs_rows], dtype=np.float64)
    obs_eidxs = [link_to_eidx[str(r["link_id"])] for r in matched_obs_rows]

    # Resolve zone keys into CSRGraph indices
    k2i = graph.key_to_idx
    z_indices: list[int | None] = []
    for z in zones:
        idx = k2i.get(("zone", z))
        if idx is None:
            idx = k2i.get(("node", z))
        if idx is None:
            idx = k2i.get(z)
        z_indices.append(idx)

    # Active nonzero prior OD cells (preserves sparsity & zero-flow cells)
    pair_od_indices: list[tuple[int, int]] = []
    origin_to_pairs: dict[int, list[tuple[int, int]]] = {}
    t0_list: list[float] = []
    for oi in range(n_z):
        if z_indices[oi] is None:
            continue
        for di in range(n_z):
            if oi == di or z_indices[di] is None:
                continue
            val = float(T0[oi, di])
            if val > 1e-9:
                pk = len(pair_od_indices)
                pair_od_indices.append((oi, di))
                origin_to_pairs.setdefault(oi, []).append((di, pk))
                t0_list.append(val)

    active_origins = sorted(origin_to_pairs.keys())
    if not pair_od_indices:
        return {
            "ok": False,
            "kind": "od_zero_matched_demand",
            "message": "prior OD matrix has 0 positive interzonal cells matching graph zones/nodes",
        }

    t0_vec = np.array(t0_list, dtype=np.float64)
    lo_vec = t0_vec * max(0.0, float(min_scale))
    hi_vec = t0_vec * max(1.0, float(max_scale))
    t_cur = t0_vec.copy()

    def _vec_to_mat(tv: np.ndarray) -> np.ndarray:
        M = T0.copy()
        for pk, (oi, di) in enumerate(pair_od_indices):
            M[oi, di] = float(tv[pk])
        return M

    def _eval_loss(x_arc: np.ndarray, tv: np.ndarray) -> tuple[float, dict[str, float]]:
        x_e = graph.arc_to_edge_sum(x_arc)
        v_mod = np.array([float(x_e[eidx]) for eidx in obs_eidxs], dtype=np.float64)
        w = obs_weights / np.maximum(v_obs, 50.0)
        d0 = float(prior_weight) / np.maximum(t0_vec, 10.0)
        loss = 0.5 * float(np.sum(w * (v_mod - v_obs) ** 2)) + 0.5 * float(np.sum(d0 * (tv - t0_vec) ** 2))
        mod_map = {graph.edge_link_ids[eidx]: float(x_e[eidx]) for eidx in range(graph.n_edges) if not graph.edge_is_connector[eidx]}
        return loss, mod_map

    before_val: dict[str, Any] | None = None
    best_loss = float("inf")
    best_t = t_cur.copy()
    best_val: dict[str, Any] | None = None
    history: list[dict[str, Any]] = []

    for outer in range(1, max(1, int(max_outer_iter)) + 1):
        x_arc, P, rg, inner_it = _ue_with_select_link_matrix(
            graph, edge_to_obs, n_obs, active_origins, z_indices,
            pair_od_indices, origin_to_pairs, t_cur,
            max_iter=inner_max_iter, rel_gap_tol=inner_rel_gap, backend=backend,
        )
        loss, mod_map = _eval_loss(x_arc, t_cur)
        val = validate_link_flows(mod_map, matched_obs_rows, screenline_map=screenline_map)
        if before_val is None:
            before_val = val
        history.append({
            "outer_iter": outer,
            "loss": round(loss, 4),
            "geh_lt5_pct": val["geh_lt5_pct"],
            "pct_rmse": val["pct_rmse"],
            "r2": val["r2"],
            "vol_ratio": val["vol_ratio"],
            "inner_rg": round(rg, 6),
            "total_trips": round(float(t_cur.sum()), 2),
        })
        if loss < best_loss:
            best_loss = loss
            best_t = t_cur.copy()
            best_val = val

        # Early stop if FHWA targets already well satisfied and improvement plateaued
        if outer >= 3 and val["fhwa_verdict"]["overall_pass"] and abs(history[-2]["loss"] - loss) / max(loss, 1e-6) < 0.005:
            break
        if outer == max_outer_iter:
            break

        t_target = _solve_bounded_od_subproblem(
            P, v_obs, t0_vec, t_cur,
            obs_weights=obs_weights, prior_weight=float(prior_weight),
            lo=lo_vec, hi=hi_vec,
        )
        alpha = max(0.15, min(1.0, float(damping)))
        t_next = np.clip((1.0 - alpha) * t_cur + alpha * t_target, lo_vec, hi_vec)
        if float(np.linalg.norm(t_next - t_cur)) / max(float(np.linalg.norm(t_cur)), 1e-9) < 1e-4:
            t_cur = t_next
            break
        t_cur = t_next

    # Final clean BFW assignment on best calibrated OD so returned flows match exact BFW UE
    T_best = _vec_to_mat(best_t)
    final_assign = TrafficAssignment(
        graph, method="bfw", max_iter=max(inner_max_iter, 100), rel_gap_tol=min(inner_rel_gap, 1e-4), backend=backend
    ).execute_matrix(T_best, zones)
    final_mod_map = {str(r["link_id"]): float(r["flow_tot"]) for r in final_assign["link_records"]}
    after_val = validate_link_flows(final_mod_map, matched_obs_rows, screenline_map=screenline_map)

    cal_omx = OMXFile(shape=(n_z, n_z))
    cal_omx.add_matrix(mname, T_best)
    cal_omx.add_lookup("zone_id", zones)

    trips_before = float(t0_vec.sum())
    trips_after = float(best_t.sum())
    return {
        "ok": True,
        "matrix_name": mname,
        "observed_links_used": n_obs,
        "active_od_cells": len(pair_od_indices),
        "outer_iterations": len(history),
        "total_trips_before": round(trips_before, 2),
        "total_trips_after": round(trips_after, 2),
        "trip_change_pct": round((trips_after - trips_before) / max(trips_before, 1e-9) * 100.0, 2),
        "before_validation": before_val,
        "after_validation": after_val,
        "history": history,
        "elapsed_ms": round((time.perf_counter() - t_start) * 1000.0, 2),
        "calibrated_omx": cal_omx,
        "assignment_result": final_assign,
    }
