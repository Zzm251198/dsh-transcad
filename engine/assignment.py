#!/usr/bin/env python
"""High-performance in-memory Traffic Assignment engine (AON / MSA / FW / CFW / BFW).

Mirrors AequilibraE's core assignment architecture:
- Operates directly on in-memory `CSRGraph` + NumPy arrays / `OMXFile` / `TrafficProject`
  with zero GUI or subprocess coupling.
- Implements:
  * `aon`: All-or-Nothing assignment
  * `msa`: Method of Successive Averages
  * `fw`:  Classic Frank-Wolfe User Equilibrium
  * `cfw`: Conjugate Frank-Wolfe (Mitradjieva & Lindberg 2013)
  * `bfw`: Bi-conjugate Frank-Wolfe (Mitradjieva & Lindberg 2013) — default high-speed UE solver
- Uses exact edge-space derivative bisection line search (`phi'(lam) = c(x_e + lam * d_e) . d_e = 0`)
  for strict Beckmann convexity convergence at ~1e-6 step accuracy in <=20 vectorized iterations.
"""
from __future__ import annotations

import time
from typing import Any, Sequence

import numpy as np

from .graph import CSRGraph, has_scipy_csgraph
from .omx import OMXFile, has_h5py
from .project import TrafficProject

SUPPORTED_METHODS = ("aon", "msa", "fw", "cfw", "bfw", "ue")


def _prepare_origin_groups(
    graph: CSRGraph,
    od_triples: Sequence[tuple[Any, Any, float]],
) -> tuple[list[tuple[int, np.ndarray, np.ndarray, np.ndarray]], list[int]]:
    """Group `(origin_key, dest_key, trips)` by origin into compact route-index arrays."""
    by_origin: dict[int, list[tuple[int, float, int]]] = {}
    missing_indices: list[int] = []
    k2i = graph.key_to_idx
    origin_route = graph.origin_route_idx

    for od_idx, (s_key, t_key, trips) in enumerate(od_triples):
        tr = float(trips)
        if tr <= 0.0:
            continue
        si = k2i.get(s_key)
        ti = k2i.get(t_key)
        if si is None or ti is None or si == ti:
            if si is None or ti is None:
                missing_indices.append(od_idx)
            continue
        src_route = int(origin_route[si])
        by_origin.setdefault(src_route, []).append((int(ti), tr, od_idx))

    groups: list[tuple[int, np.ndarray, np.ndarray, np.ndarray]] = []
    for src_route, entries in by_origin.items():
        dests = np.array([e[0] for e in entries], dtype=np.int32)
        trips_arr = np.array([e[1] for e in entries], dtype=np.float64)
        od_idxs = np.array([e[2] for e in entries], dtype=np.int32)
        groups.append((src_route, dests, trips_arr, od_idxs))
    return groups, missing_indices


def _exact_bisection_line_search(
    graph: CSRGraph,
    x_u: np.ndarray,
    d_u: np.ndarray,
    *,
    steps: int = 22,
) -> float:
    """Solve min_{lam in [0,1]} Beckmann(x_u + lam * d_u) via monotone derivative bisection."""
    # Check boundary derivatives first (avoids unnecessary iterations on step 1 or pure descent)
    c0 = graph.bpr_unit_cost(x_u)
    g0 = float(np.dot(c0, d_u))
    if g0 >= -1e-12:
        return 0.0
    c1 = graph.bpr_unit_cost(x_u + d_u)
    g1 = float(np.dot(c1, d_u))
    if g1 <= 0.0:
        return 1.0

    lo, hi = 0.0, 1.0
    for _ in range(steps):
        mid = 0.5 * (lo + hi)
        gm = float(np.dot(graph.bpr_unit_cost(x_u + mid * d_u), d_u))
        if gm < 0.0:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


class TrafficAssignment:
    """In-memory traffic assignment solver supporting AON, MSA, FW, CFW, and BFW."""

    def __init__(
        self,
        graph: CSRGraph,
        *,
        method: str = "bfw",
        max_iter: int = 100,
        rel_gap_tol: float = 1e-3,
        backend: str = "auto",
    ):
        m = str(method or "bfw").strip().lower()
        if m == "ue":
            m = "bfw"
        if m not in ("aon", "msa", "fw", "cfw", "bfw"):
            raise ValueError(f"Unsupported assignment method: {method!r}; expected one of {SUPPORTED_METHODS}")
        self.graph = graph
        self.method = m
        self.max_iter = max(1, int(max_iter))
        self.rel_gap_tol = max(1e-9, float(rel_gap_tol))
        self.backend = backend

    def execute(
        self,
        od_triples: Sequence[tuple[Any, Any, float]],
    ) -> dict[str, Any]:
        """Run traffic assignment directly on `(origin_key, dest_key, trips)` triples."""
        t_start = time.perf_counter()
        g = self.graph
        if g.n_arcs == 0:
            return {
                "ok": True,
                "method": self.method,
                "backend": "none",
                "iterations": 0,
                "relative_gap": 0.0,
                "converged": True,
                "assigned_links": 0,
                "disconnected_indices": [],
                "arc_flows": np.zeros(0, dtype=np.float64),
                "edge_flows": np.zeros(0, dtype=np.float64),
                "elapsed_ms": round((time.perf_counter() - t_start) * 1000.0, 3),
                "link_records": [],
                "total_flow": 0.0,
                "max_vc": 0.0,
                "beckmann_objective_min": 0.0,
            }

        origin_groups, missing_idx = _prepare_origin_groups(g, od_triples)
        t0_arc = g.edge_t0[g.arc_to_edge]
        x, hits, disc, backend_used = g.aon_load(t0_arc, origin_groups, backend=self.backend)
        all_disc = sorted(set(missing_idx) | set(disc))

        if self.method == "aon" or not origin_groups:
            return self._pack_result(
                x, hits, all_disc, backend_used,
                iterations=1 if origin_groups else 0,
                relative_gap=0.0,
                converged=True,
                elapsed_ms=(time.perf_counter() - t_start) * 1000.0,
            )

        s_prev1: np.ndarray | None = None
        s_prev2: np.ndarray | None = None
        rg = 1.0
        iters = 0
        bfw_steps = 0
        cfw_steps = 0
        fw_steps = 0

        for it in range(1, self.max_iter + 1):
            iters = it
            x_u = g.arc_to_bpr_sum(x)
            c_u = g.bpr_unit_cost(x_u)
            c_arc = c_u if g.directional_bpr else c_u[g.arc_to_edge]

            y, hits, disc, backend_used = g.aon_load(c_arc, origin_groups, backend=self.backend)
            tstt = float(np.dot(c_arc, x))
            sptt = float(np.dot(c_arc, y))
            rg = abs(tstt - sptt) / max(tstt, 1e-9)
            if rg <= self.rel_gap_tol:
                break

            if self.method == "msa":
                lam = 1.0 / (it + 1.0)
                x = x + lam * (y - x)
                continue

            # Direction selection: FW / CFW / BFW
            s_target = y
            used_mode = "fw"

            if self.method in ("cfw", "bfw") and s_prev1 is not None and it >= 2:
                h_u = g.bpr_unit_deriv(x_u)
                d_fw_u = g.arc_to_bpr_sum(y - x)
                u1_u = g.arc_to_bpr_sum(s_prev1 - x)

                # Try Bi-conjugate (2x2 H-orthogonal Gram system) when two prior targets exist
                if self.method == "bfw" and s_prev2 is not None and it >= 3:
                    u2_u = g.arc_to_bpr_sum(s_prev2 - x)
                    g11 = float(np.sum(h_u * u1_u * u1_u))
                    g12 = float(np.sum(h_u * u1_u * u2_u))
                    g22 = float(np.sum(h_u * u2_u * u2_u))
                    r1 = -float(np.sum(h_u * u1_u * d_fw_u))
                    r2 = -float(np.sum(h_u * u2_u * d_fw_u))
                    det = g11 * g22 - g12 * g12
                    if det > 1e-18 and g11 > 1e-18 and g22 > 1e-18:
                        gam1 = (r1 * g22 - r2 * g12) / det
                        gam2 = (g11 * r2 - g12 * r1) / det
                        if gam1 >= 0.0 and gam2 >= 0.0 and (gam1 + gam2) < 1e4:
                            denom = 1.0 + gam1 + gam2
                            b0 = 1.0 / denom
                            b1 = gam1 / denom
                            b2 = gam2 / denom
                            if b0 >= 1e-3:
                                cand = b0 * y + b1 * s_prev1 + b2 * s_prev2
                                if float(np.dot(c_arc, cand - x)) < -1e-9:
                                    s_target = cand
                                    used_mode = "bfw"

                # Fallback to Conjugate Frank-Wolfe (CFW) if BFW wasn't active/accepted
                if used_mode == "fw":
                    den = float(np.sum(h_u * u1_u * (d_fw_u - u1_u)))
                    if abs(den) > 1e-15:
                        mu = float(np.sum(h_u * u1_u * d_fw_u)) / den
                        if 0.0 < mu < 0.999:
                            cand = mu * s_prev1 + (1.0 - mu) * y
                            if float(np.dot(c_arc, cand - x)) < -1e-9:
                                s_target = cand
                                used_mode = "cfw"

            if used_mode == "bfw":
                bfw_steps += 1
            elif used_mode == "cfw":
                cfw_steps += 1
            else:
                fw_steps += 1

            direction = s_target - x
            d_u = g.arc_to_bpr_sum(direction)
            lam = _exact_bisection_line_search(g, x_u, d_u)

            if lam >= 0.999:
                # Full step reached boundary: restart conjugate history
                s_prev2 = None
                s_prev1 = None
            elif lam <= 1e-12:
                # Stalled conjugate step: reset to pure FW next iteration
                s_prev2 = None
                s_prev1 = None
            else:
                if s_prev1 is not None:
                    # Project previous target point along step lam as in Mitradjieva & Lindberg
                    s_prev2 = (1.0 - lam) * s_prev1 + lam * s_target
                s_prev1 = s_target

            x = x + lam * direction

        return self._pack_result(
            x, hits, sorted(set(missing_idx) | set(disc)), backend_used,
            iterations=iters,
            relative_gap=rg,
            converged=bool(rg <= self.rel_gap_tol),
            elapsed_ms=(time.perf_counter() - t_start) * 1000.0,
            extra={
                "direction_steps": {"bfw": bfw_steps, "cfw": cfw_steps, "fw": fw_steps},
            },
        )

    def execute_matrix(
        self,
        od_matrix: np.ndarray,
        zones: Sequence[Any],
        *,
        node_key_mode: str = "auto",
    ) -> dict[str, Any]:
        """Run assignment directly from a 2D NumPy OD matrix + ordered zone labels."""
        mat = np.asarray(od_matrix, dtype=np.float64)
        nz_r, nz_c = np.nonzero(mat > 1e-9)
        k2i = self.graph.key_to_idx

        def _resolve_key(z: Any) -> Any:
            if node_key_mode == "raw":
                return z
            if ("zone", z) in k2i:
                return ("zone", z)
            if ("node", z) in k2i:
                return ("node", z)
            return z

        triples = [
            (_resolve_key(zones[int(i)]), _resolve_key(zones[int(j)]), float(mat[int(i), int(j)]))
            for i, j in zip(nz_r.tolist(), nz_c.tolist())
            if i != j
        ]
        return self.execute(triples)

    def _pack_result(
        self,
        x_arc: np.ndarray,
        hits: int,
        disconnected: list[int],
        backend_used: str,
        *,
        iterations: int,
        relative_gap: float,
        converged: bool,
        elapsed_ms: float,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        g = self.graph
        x_e = g.arc_to_edge_sum(x_arc)
        c_arc = g.bpr_arc_cost(x_arc)
        c_e = g.bpr_edge_cost(x_e)

        flow_ab = np.zeros(g.n_edges, dtype=np.float64)
        flow_ba = np.zeros(g.n_edges, dtype=np.float64)
        time_ab = np.zeros(g.n_edges, dtype=np.float64)
        time_ba = np.zeros(g.n_edges, dtype=np.float64)
        cap_ab = np.zeros(g.n_edges, dtype=np.float64)
        cap_ba = np.zeros(g.n_edges, dtype=np.float64)
        fwd_mask = g.arc_is_fwd
        if np.any(fwd_mask):
            fwd_e = g.arc_to_edge[fwd_mask]
            np.add.at(flow_ab, fwd_e, x_arc[fwd_mask])
            time_ab[fwd_e] = c_arc[fwd_mask]
            cap_ab[fwd_e] = g.bpr_cap[g.arc_to_bpr[fwd_mask]]
        bwd_mask = ~fwd_mask
        if np.any(bwd_mask):
            bwd_e = g.arc_to_edge[bwd_mask]
            np.add.at(flow_ba, bwd_e, x_arc[bwd_mask])
            time_ba[bwd_e] = c_arc[bwd_mask]
            cap_ba[bwd_e] = g.bpr_cap[g.arc_to_bpr[bwd_mask]]

        if g.directional_bpr:
            vc_ab = np.where(cap_ab > 0.0, flow_ab / np.maximum(cap_ab, 1.0), 0.0)
            vc_ba = np.where(cap_ba > 0.0, flow_ba / np.maximum(cap_ba, 1.0), 0.0)
            vc_arr = np.maximum(vc_ab, vc_ba)
        else:
            vc_ab = flow_ab / g.edge_cap
            vc_ba = flow_ba / g.edge_cap
            vc_arr = x_e / g.edge_cap
        road_mask = ~g.edge_is_connector
        total_flow = float(np.sum(x_e[road_mask])) if np.any(road_mask) else float(np.sum(x_e))
        max_vc = float(np.max(vc_arr[road_mask])) if np.any(road_mask) else float(np.max(vc_arr)) if vc_arr.size else 0.0

        link_records = []
        for eidx in range(g.n_edges):
            if g.edge_is_connector[eidx]:
                continue
            rec = {
                "link_id": g.edge_link_ids[eidx],
                "flow_ab": round(float(flow_ab[eidx]), 4),
                "flow_ba": round(float(flow_ba[eidx]), 4),
                "flow_tot": round(float(x_e[eidx]), 4),
                "vc": round(float(vc_arr[eidx]), 6),
                "congested_time_min": round(float(max(time_ab[eidx], time_ba[eidx]) if g.directional_bpr else c_e[eidx]) / 60.0, 4),
            }
            if g.directional_bpr:
                rec["vc_ab"] = round(float(vc_ab[eidx]), 6)
                rec["vc_ba"] = round(float(vc_ba[eidx]), 6)
                rec["time_ab_min"] = round(float(time_ab[eidx]) / 60.0, 4)
                rec["time_ba_min"] = round(float(time_ba[eidx]) / 60.0, 4)
            link_records.append(rec)

        beckmann_min = round(g.beckmann_objective_unit(g.arc_to_bpr_sum(x_arc)) / 60.0, 6)
        out = {
            "ok": True,
            "method": self.method,
            "directional_bpr": g.directional_bpr,
            "backend": backend_used,
            "iterations": int(iterations),
            "relative_gap": round(float(relative_gap), 6),
            "converged": bool(converged),
            "assigned_links": int(hits),
            "disconnected_indices": disconnected,
            "total_flow": round(total_flow, 2),
            "max_vc": round(max_vc, 4),
            "beckmann_objective_min": beckmann_min,
            "elapsed_ms": round(float(elapsed_ms), 3),
            "arc_flows": x_arc,
            "edge_flows": x_e,
            "arc_costs": c_arc,
            "link_records": link_records,
        }
        if extra:
            out.update(extra)
        return out


def assign_project(
    project: TrafficProject,
    omx: OMXFile,
    *,
    matrix_name: str | None = None,
    method: str = "bfw",
    max_iter: int = 100,
    rel_gap_tol: float = 1e-3,
    backend: str = "auto",
    directional_bpr: bool = False,
    save_run_name: str | None = None,
) -> dict[str, Any]:
    """One-call AequilibraE-style pipeline: SQLite TrafficProject + OMXFile -> BFW assignment -> SQLite persistence."""
    graph = project.to_csr_graph(directional_bpr=directional_bpr)
    solver = TrafficAssignment(
        graph,
        method=method,
        max_iter=max_iter,
        rel_gap_tol=rel_gap_tol,
        backend=backend,
    )
    mat = omx.get_matrix(matrix_name)
    zones = omx.get_lookup()
    res = solver.execute_matrix(mat, zones)
    if save_run_name:
        res["run_id"] = project.save_assignment_result(save_run_name, res)
    return res


def backend_info() -> dict[str, Any]:
    return {
        "numpy": np.__version__,
        "scipy_csgraph": has_scipy_csgraph(),
        "shortest_path_default": "scipy_csgraph" if has_scipy_csgraph() else "python_csr",
        "omx_hdf5": has_h5py(),
        "omx_default": "hdf5" if has_h5py() else "zip-npy",
        "methods": list(SUPPORTED_METHODS),
    }
