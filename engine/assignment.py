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


def _resolve_graph_key(k2i: dict[Any, int], key: Any) -> int | None:
    """Resolve an OD node/zone key against CSRGraph.key_to_idx (supports bare IDs & tuples)."""
    idx = k2i.get(key)
    if idx is not None:
        return idx
    if not isinstance(key, tuple):
        for tag in ("zone", "node"):
            idx = k2i.get((tag, key))
            if idx is not None:
                return idx
        if isinstance(key, str):
            try:
                f = float(key.strip())
                if f.is_integer():
                    iv = int(f)
                    for tag in ("zone", "node"):
                        idx = k2i.get((tag, iv))
                        if idx is not None:
                            return idx
            except ValueError:
                pass
    return None


def _prepare_origin_groups(
    graph: CSRGraph,
    od_triples: Sequence[tuple[Any, Any, float]],
) -> tuple[list[tuple[int, np.ndarray, np.ndarray, np.ndarray]], list[int], dict[str, Any]]:
    """Group `(origin_key, dest_key, trips)` by origin into compact route-index arrays."""
    by_origin: dict[int, list[tuple[int, float, int]]] = {}
    missing_indices: list[int] = []
    sample_missing_keys: list[Any] = []
    k2i = graph.key_to_idx
    origin_route = graph.origin_route_idx
    input_trips = 0.0
    matched_trips = 0.0
    intrazonal_trips = 0.0
    input_pairs = 0

    for od_idx, (s_key, t_key, trips) in enumerate(od_triples):
        tr = float(trips)
        if tr <= 0.0:
            continue
        input_pairs += 1
        input_trips += tr
        si = _resolve_graph_key(k2i, s_key)
        ti = _resolve_graph_key(k2i, t_key)
        if si is None or ti is None:
            missing_indices.append(od_idx)
            if len(sample_missing_keys) < 6:
                sample_missing_keys.append((s_key, t_key))
            continue
        if si == ti:
            intrazonal_trips += tr
            continue
        matched_trips += tr
        src_route = int(origin_route[si])
        by_origin.setdefault(src_route, []).append((int(ti), tr, od_idx))

    groups: list[tuple[int, np.ndarray, np.ndarray, np.ndarray]] = []
    for src_route, entries in by_origin.items():
        dests = np.array([e[0] for e in entries], dtype=np.int32)
        trips_arr = np.array([e[1] for e in entries], dtype=np.float64)
        od_idxs = np.array([e[2] for e in entries], dtype=np.int32)
        groups.append((src_route, dests, trips_arr, od_idxs))
    od_stats = {
        "input_pairs": input_pairs,
        "input_trips": round(input_trips, 4),
        "matched_trips": round(matched_trips, 4),
        "intrazonal_trips": round(intrazonal_trips, 4),
        "unmatched_pairs": len(missing_indices),
        "unmatched_trips": round(max(0.0, input_trips - matched_trips - intrazonal_trips), 4),
        "sample_unmatched_keys": sample_missing_keys,
    }
    return groups, missing_indices, od_stats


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
        max_iter: int | None = None,
        rel_gap_tol: float = 1e-4,
        backend: str = "auto",
    ):
        m = str(method or "bfw").strip().lower()
        if m == "ue":
            m = "bfw"
        if m not in ("aon", "msa", "fw", "cfw", "bfw"):
            raise ValueError(f"Unsupported assignment method: {method!r}; expected one of {SUPPORTED_METHODS}")
        self.graph = graph
        self.method = m
        if max_iter is None:
            # Adaptive iteration budget: larger congested networks need higher caps to hit FHWA 1e-4
            self.max_iter = 250 if graph.n_edges >= 5000 else (200 if graph.n_edges >= 2000 else 120)
        else:
            self.max_iter = max(1, int(max_iter))
        self.rel_gap_tol = max(1e-9, float(rel_gap_tol))
        self.backend = backend

    def execute(
        self,
        od_triples: Sequence[tuple[Any, Any, float]],
        *,
        strict_od: bool = True,
        warm_start_arc_flows: np.ndarray | None = None,
        warm_start_feasible: bool = True,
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

        origin_groups, missing_idx, od_stats = _prepare_origin_groups(g, od_triples)
        warnings: list[str] = []
        interzonal_input = od_stats["input_trips"] - od_stats["intrazonal_trips"]
        if strict_od and interzonal_input > 0.0 and od_stats["matched_trips"] <= 0.0:
            raise ValueError(
                f"od_zero_matched_demand: input had {od_stats['input_pairs']} OD pairs "
                f"({interzonal_input:.2f} interzonal trips) but 0 matched graph nodes/zones "
                f"(sample unmatched keys={od_stats['sample_unmatched_keys']})"
            )
        if interzonal_input > 0.0 and od_stats["unmatched_trips"] / interzonal_input > 0.20:
            drop_pct = round(od_stats["unmatched_trips"] / interzonal_input * 100.0, 2)
            warnings.append(
                f"od_partial_unmatched_demand: {drop_pct}% of interzonal demand "
                f"({od_stats['unmatched_trips']}/{interzonal_input:.2f} trips) did not match graph nodes/zones"
            )

        t0_arc = g.edge_t0[g.arc_to_edge]
        used_warm_start = False
        warm_start_mode = None
        if (
            warm_start_arc_flows is not None
            and len(warm_start_arc_flows) == g.n_arcs
            and float(np.sum(np.maximum(warm_start_arc_flows, 0.0))) > 0.0
            and self.method != "aon"
        ):
            wx = np.maximum(np.asarray(warm_start_arc_flows, dtype=np.float64), 0.0).copy()
            if warm_start_feasible:
                # Exact demand-polytope reuse (same OD / link-edit / resume tightening / uniform scale)
                x = wx
                hits = int(np.count_nonzero(x > 1e-9))
                disc = []
                backend_used = "scipy_csgraph" if (self.backend == "scipy" or (self.backend == "auto" and has_scipy_csgraph())) else "python_csr"
                warm_start_mode = "polytope_flow"
            else:
                # General changed OD: start from congested-cost AON (guaranteed 100% feasible for new OD)
                c_warm = g.bpr_arc_cost(wx)
                x, hits, disc, backend_used = g.aon_load(c_warm, origin_groups, backend=self.backend)
                warm_start_mode = "congested_cost_aon"
            used_warm_start = True
        else:
            x, hits, disc, backend_used = g.aon_load(t0_arc, origin_groups, backend=self.backend)
        all_disc = sorted(set(missing_idx) | set(disc))

        if self.method == "aon" or not origin_groups:
            extra_aon: dict[str, Any] = {"od_stats": od_stats}
            if warnings:
                extra_aon["warnings"] = warnings
            return self._pack_result(
                x, hits, all_disc, backend_used,
                iterations=1 if origin_groups else 0,
                relative_gap=0.0,
                converged=True,
                elapsed_ms=(time.perf_counter() - t_start) * 1000.0,
                extra=extra_aon,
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

        extra_out: dict[str, Any] = {
            "direction_steps": {"bfw": bfw_steps, "cfw": cfw_steps, "fw": fw_steps},
            "od_stats": od_stats,
            "warm_start_used": used_warm_start,
            "warm_start_mode": warm_start_mode,
        }
        if warnings:
            extra_out["warnings"] = warnings
        return self._pack_result(
            x, hits, sorted(set(missing_idx) | set(disc)), backend_used,
            iterations=iters,
            relative_gap=rg,
            converged=bool(rg <= self.rel_gap_tol),
            elapsed_ms=(time.perf_counter() - t_start) * 1000.0,
            extra=extra_out,
        )

    def execute_matrix(
        self,
        od_matrix: np.ndarray,
        zones: Sequence[Any],
        *,
        node_key_mode: str = "auto",
        strict_od: bool = True,
        warm_start_arc_flows: np.ndarray | None = None,
        warm_start_feasible: bool = True,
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
        return self.execute(
            triples,
            strict_od=strict_od,
            warm_start_arc_flows=warm_start_arc_flows,
            warm_start_feasible=warm_start_feasible,
        )

    def execute_multiclass(
        self,
        class_specs: Sequence[dict[str, Any]],
        *,
        strict_od: bool = True,
    ) -> dict[str, Any]:
        """Native Multi-Class BFW/CFW/FW UE with shared PCE congestion, class-specific VoT/tolls, and link exclusions.

        Each item in `class_specs`:
          - `name`: class identifier (e.g. 'Car', 'Truck')
          - `od_matrix`: 2D NumPy array
          - `zones`: ordered zone/node IDs matching matrix axes
          - `pce`: passenger-car equivalent factor (default 1.0; e.g. 2.0-2.5 for heavy trucks)
          - `vot`: value of time in currency/min (default 1.0)
          - `toll_per_km`: optional road toll in currency/km (default 0.0)
          - `excluded_classes`: optional road classes forbidden for this class (e.g. ['Expressway', 'Freeway'])
        """
        from .schema import normalize_road_class

        t_start = time.perf_counter()
        g = self.graph
        if not class_specs:
            raise ValueError("execute_multiclass requires at least one vehicle class spec")
        if g.n_arcs == 0:
            raise ValueError("cannot run multi-class assignment on an empty graph")

        prepared: list[dict[str, Any]] = []
        edge_len_km = np.array([float(m.get("length_m", 0.0) or 0.0) / 1000.0 for m in g.edge_meta], dtype=np.float64)
        arc_len_km = edge_len_km[g.arc_to_edge]
        edge_klasses_raw = [str(m.get("klass", "") or "").lower() for m in g.edge_meta]
        edge_klasses_norm = [normalize_road_class(k).value for k in edge_klasses_raw]

        for idx_c, spec in enumerate(class_specs):
            cname = str(spec.get("name") or f"Class_{idx_c + 1}")
            pce = max(1e-3, float(spec.get("pce", 1.0) or 1.0))
            vot = max(1e-6, float(spec.get("vot", 1.0) or 1.0))
            toll_km = max(0.0, float(spec.get("toll_per_km", 0.0) or 0.0))
            excl_raw = [str(x).strip().lower() for x in (spec.get("excluded_classes") or []) if str(x).strip()]
            excl_norm = {normalize_road_class(x).value for x in excl_raw}

            allowed_edge = np.ones(g.n_edges, dtype=np.bool_)
            if excl_raw:
                for eidx in range(g.n_edges):
                    if g.edge_is_connector[eidx]:
                        continue
                    rk = edge_klasses_raw[eidx]
                    nk = edge_klasses_norm[eidx]
                    if nk in excl_norm or any(tok in rk for tok in excl_raw):
                        allowed_edge[eidx] = False
            allowed_arc = allowed_edge[g.arc_to_edge]
            toll_sec = np.where(g.edge_is_connector[g.arc_to_edge], 0.0, (toll_km * arc_len_km / vot) * 60.0)

            mat = np.asarray(spec["od_matrix"], dtype=np.float64)
            zones = list(spec["zones"])
            nz_r, nz_c = np.nonzero(mat > 1e-9)
            k2i = g.key_to_idx
            triples = []
            for i, j in zip(nz_r.tolist(), nz_c.tolist()):
                if i == j:
                    continue
                zi, zj = zones[int(i)], zones[int(j)]
                ki = ("zone", zi) if ("zone", zi) in k2i else (("node", zi) if ("node", zi) in k2i else zi)
                kj = ("zone", zj) if ("zone", zj) in k2i else (("node", zj) if ("node", zj) in k2i else zj)
                triples.append((ki, kj, float(mat[int(i), int(j)])))
            groups, missing_idx, od_stats = _prepare_origin_groups(g, triples)
            interzonal_in = od_stats["input_trips"] - od_stats["intrazonal_trips"]
            if strict_od and interzonal_in > 0.0 and od_stats["matched_trips"] <= 0.0:
                raise ValueError(f"od_zero_matched_demand: class {cname!r} had {interzonal_in:.2f} trips but 0 matched graph keys")
            prepared.append({
                "name": cname,
                "pce": pce,
                "vot": vot,
                "toll_per_km": toll_km,
                "excluded_classes": excl_raw,
                "excluded_links_count": int(np.sum(~allowed_edge & ~g.edge_is_connector)),
                "allowed_arc": allowed_arc,
                "toll_sec": toll_sec,
                "groups": groups,
                "missing_idx": missing_idx,
                "od_stats": od_stats,
            })

        n_cls = len(prepared)
        t0_arc = g.edge_t0[g.arc_to_edge]
        x_cls: list[np.ndarray] = []
        disc_by_cls: list[list[int]] = []
        hits_total = 0
        backend_used = "none"
        for pc in prepared:
            yc, hc, dc, bu = g.aon_load(t0_arc + pc["toll_sec"], pc["groups"], backend=self.backend, allowed_arc_mask=pc["allowed_arc"])
            x_cls.append(yc)
            disc_by_cls.append(sorted(set(pc["missing_idx"]) | set(dc)))
            hits_total += hc
            if bu != "none":
                backend_used = bu

        def _sum_pce(vecs: list[np.ndarray]) -> np.ndarray:
            tot = np.zeros(g.n_arcs, dtype=np.float64)
            for idx_c, vec in enumerate(vecs):
                tot += prepared[idx_c]["pce"] * vec
            return tot

        def _mc_bisection(x_pce_u: np.ndarray, d_pce_u: np.ndarray, toll_dot_d: float, steps: int = 22) -> float:
            g0 = float(np.dot(g.bpr_unit_cost(x_pce_u), d_pce_u)) + toll_dot_d
            if g0 >= -1e-12:
                return 0.0
            g1 = float(np.dot(g.bpr_unit_cost(x_pce_u + d_pce_u), d_pce_u)) + toll_dot_d
            if g1 <= 0.0:
                return 1.0
            lo, hi = 0.0, 1.0
            for _ in range(steps):
                mid = 0.5 * (lo + hi)
                gm = float(np.dot(g.bpr_unit_cost(x_pce_u + mid * d_pce_u), d_pce_u)) + toll_dot_d
                if gm < 0.0:
                    lo = mid
                else:
                    hi = mid
            return 0.5 * (lo + hi)

        rg = 1.0
        iters = 0
        s_prev1: list[np.ndarray] | None = None
        s_prev2: list[np.ndarray] | None = None

        if self.method != "aon":
            for it in range(1, self.max_iter + 1):
                iters = it
                x_pce = _sum_pce(x_cls)
                x_pce_u = g.arc_to_bpr_sum(x_pce)
                c_u = g.bpr_unit_cost(x_pce_u)
                t_arc = c_u if g.directional_bpr else c_u[g.arc_to_edge]

                y_cls: list[np.ndarray] = []
                tstt = 0.0
                sptt = 0.0
                for idx_c, pc in enumerate(prepared):
                    gen_c = t_arc + pc["toll_sec"]
                    yc, hc, dc, bu = g.aon_load(gen_c, pc["groups"], backend=self.backend, allowed_arc_mask=pc["allowed_arc"])
                    y_cls.append(yc)
                    disc_by_cls[idx_c] = sorted(set(pc["missing_idx"]) | set(dc))
                    hits_total = hc
                    if bu != "none":
                        backend_used = bu
                    pce_w = pc["pce"]
                    tstt += pce_w * float(np.dot(gen_c, x_cls[idx_c]))
                    sptt += pce_w * float(np.dot(gen_c, yc))

                rg = abs(tstt - sptt) / max(tstt, 1e-9)
                if rg <= self.rel_gap_tol:
                    break

                if self.method == "msa":
                    lam = 1.0 / (it + 1.0)
                    for idx_c in range(n_cls):
                        x_cls[idx_c] = x_cls[idx_c] + lam * (y_cls[idx_c] - x_cls[idx_c])
                    continue

                # Multi-class BFW / CFW direction in shared PCE Hessian space
                s_target = y_cls
                used_mode = "fw"
                if self.method in ("cfw", "bfw") and s_prev1 is not None and it >= 2:
                    h_u = g.bpr_unit_deriv(x_pce_u)
                    d_fw_u = g.arc_to_bpr_sum(_sum_pce(y_cls) - x_pce)
                    u1_u = g.arc_to_bpr_sum(_sum_pce(s_prev1) - x_pce)
                    if self.method == "bfw" and s_prev2 is not None and it >= 3:
                        u2_u = g.arc_to_bpr_sum(_sum_pce(s_prev2) - x_pce)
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
                                b0, b1, b2 = 1.0 / denom, gam1 / denom, gam2 / denom
                                if b0 >= 1e-3:
                                    cand = [b0 * y_cls[k] + b1 * s_prev1[k] + b2 * s_prev2[k] for k in range(n_cls)]
                                    ddir = sum(prepared[k]["pce"] * float(np.dot(t_arc + prepared[k]["toll_sec"], cand[k] - x_cls[k])) for k in range(n_cls))
                                    if ddir < -1e-9:
                                        s_target = cand
                                        used_mode = "bfw"
                    if used_mode == "fw":
                        den = float(np.sum(h_u * u1_u * (d_fw_u - u1_u)))
                        if abs(den) > 1e-15:
                            mu = float(np.sum(h_u * u1_u * d_fw_u)) / den
                            if 0.0 < mu < 0.999:
                                cand = [mu * s_prev1[k] + (1.0 - mu) * y_cls[k] for k in range(n_cls)]
                                ddir = sum(prepared[k]["pce"] * float(np.dot(t_arc + prepared[k]["toll_sec"], cand[k] - x_cls[k])) for k in range(n_cls))
                                if ddir < -1e-9:
                                    s_target = cand
                                    used_mode = "cfw"

                d_cls = [s_target[k] - x_cls[k] for k in range(n_cls)]
                d_pce_u = g.arc_to_bpr_sum(_sum_pce(d_cls))
                toll_dot_d = sum(prepared[k]["pce"] * float(np.dot(prepared[k]["toll_sec"], d_cls[k])) for k in range(n_cls))
                lam = _mc_bisection(x_pce_u, d_pce_u, toll_dot_d)
                if lam >= 0.999 or lam <= 1e-12:
                    s_prev2 = None
                    s_prev1 = None
                else:
                    if s_prev1 is not None:
                        s_prev2 = [(1.0 - lam) * s_prev1[k] + lam * s_target[k] for k in range(n_cls)]
                    s_prev1 = s_target
                for k in range(n_cls):
                    x_cls[k] = x_cls[k] + lam * d_cls[k]

        x_pce_final = _sum_pce(x_cls)
        road_mask = ~g.edge_is_connector
        class_summaries: dict[str, Any] = {}
        for idx_c, pc in enumerate(prepared):
            xe_c = g.arc_to_edge_sum(x_cls[idx_c])
            tot_veh = float(np.sum(xe_c[road_mask])) if np.any(road_mask) else float(np.sum(xe_c))
            # Check strict zero flow on excluded links
            excl_flow = float(np.sum(x_cls[idx_c][~pc["allowed_arc"]])) if np.any(~pc["allowed_arc"]) else 0.0
            class_summaries[pc["name"]] = {
                "pce": pc["pce"],
                "vot": pc["vot"],
                "toll_per_km": pc["toll_per_km"],
                "excluded_classes": pc["excluded_classes"],
                "excluded_links_count": pc["excluded_links_count"],
                "excluded_links_flow": round(excl_flow, 6),
                "total_flow_veh": round(tot_veh, 2),
                "total_flow_pce": round(tot_veh * pc["pce"], 2),
                "disconnected_od": len(disc_by_cls[idx_c]),
                "per_link_veh": {
                    g.edge_link_ids[eidx]: round(float(xe_c[eidx]), 4)
                    for eidx in range(g.n_edges)
                    if not g.edge_is_connector[eidx] and xe_c[eidx] > 1e-6
                },
            }

        all_disc = sorted({d for ds in disc_by_cls for d in ds})
        return self._pack_result(
            x_pce_final,
            hits_total,
            all_disc,
            backend_used,
            iterations=iters if self.method != "aon" else 1,
            relative_gap=rg if self.method != "aon" else 0.0,
            converged=bool(rg <= self.rel_gap_tol) if self.method != "aon" else True,
            elapsed_ms=(time.perf_counter() - t_start) * 1000.0,
            extra={
                "multiclass": True,
                "classes": class_summaries,
            },
        )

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
        rec_by_id: dict[str, dict[str, Any]] = {}
        for eidx in range(g.n_edges):
            if g.edge_is_connector[eidx]:
                continue
            raw_lid = g.edge_link_ids[eidx]
            if raw_lid.endswith("__REV"):
                base_lid = raw_lid[:-5]
                if base_lid in rec_by_id:
                    base_r = rec_by_id[base_lid]
                    ba_add = float(flow_ab[eidx])
                    base_r["flow_ba"] = round(base_r["flow_ba"] + ba_add, 4)
                    base_r["flow_tot"] = round(base_r["flow_ab"] + base_r["flow_ba"], 4)
                    base_r["vc"] = round(max(base_r["vc"], float(vc_arr[eidx])), 6)
                    base_r["congested_time_min"] = round(max(base_r["congested_time_min"], float(time_ab[eidx]) / 60.0), 4)
                    continue
            rec = {
                "link_id": raw_lid,
                "flow_ab": round(float(flow_ab[eidx]), 6),
                "flow_ba": round(float(flow_ba[eidx]), 6),
                "flow_tot": round(float(x_e[eidx]), 6),
                "vc": round(float(vc_arr[eidx]), 6),
                "congested_time_min": round(float(max(time_ab[eidx], time_ba[eidx]) if g.directional_bpr else c_e[eidx]) / 60.0, 4),
            }
            if g.directional_bpr:
                rec["vc_ab"] = round(float(vc_ab[eidx]), 6)
                rec["vc_ba"] = round(float(vc_ba[eidx]), 6)
                rec["time_ab_min"] = round(float(time_ab[eidx]) / 60.0, 4)
                rec["time_ba_min"] = round(float(time_ba[eidx]) / 60.0, 4)
            link_records.append(rec)
            rec_by_id[raw_lid] = rec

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


def _od_structure_fingerprint(mat: np.ndarray, zones: Sequence[Any]) -> tuple[str, float]:
    """Scale-invariant normalized OD structure hash + total interzonal trips for warm-start feasibility checks."""
    import hashlib

    m = np.asarray(mat, dtype=np.float64).copy()
    if m.ndim == 2 and m.shape[0] == m.shape[1]:
        np.fill_diagonal(m, 0.0)
    tot = float(np.sum(np.maximum(m, 0.0)))
    norm = np.round(m / max(tot, 1e-12), 6) if tot > 0 else m
    h = hashlib.sha256()
    h.update(str(list(zones)).encode("utf-8"))
    h.update(norm.tobytes())
    return h.hexdigest()[:16], tot


def assign_project(
    project: TrafficProject,
    omx: OMXFile,
    *,
    matrix_name: str | None = None,
    method: str = "bfw",
    max_iter: int | None = None,
    rel_gap_tol: float = 1e-4,
    backend: str = "auto",
    directional_bpr: bool = False,
    save_run_name: str | None = None,
    strict_od: bool = True,
    warm_start_run_id: int | None = None,
    turns: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """One-call AequilibraE-style pipeline: SQLite TrafficProject + OMXFile -> BFW assignment -> SQLite persistence."""
    from .taz import check_taz_od_parity

    graph = project.to_csr_graph(directional_bpr=directional_bpr, turns=turns)
    mat = omx.get_matrix(matrix_name)
    zones = omx.get_lookup()
    od_fp, od_tot = _od_structure_fingerprint(mat, zones)

    warm_x = None
    warm_feasible = True
    if warm_start_run_id is not None:
        raw_wx, prev_meta = project.load_run_arc_flows(graph, run_id=warm_start_run_id)
        if raw_wx is not None:
            prev_fp = prev_meta.get("od_structure_fp")
            prev_tot = float(prev_meta.get("od_interzonal_trips") or 0.0)
            if prev_fp and prev_fp == od_fp and prev_tot > 0.0 and od_tot > 0.0:
                # Same OD structure (identical OR uniformly scaled): scale warm_x so it is 100% polytope-feasible!
                warm_x = raw_wx * (od_tot / prev_tot)
                warm_feasible = True
            else:
                # Arbitrary OD change: use congested-cost AON warm start (strictly feasible for new OD)
                warm_x = raw_wx
                warm_feasible = False

    solver = TrafficAssignment(
        graph,
        method=method,
        max_iter=max_iter,
        rel_gap_tol=rel_gap_tol,
        backend=backend,
    )
    proj_zones = [int(r["zone_id"]) for r in project.conn.execute("SELECT zone_id FROM zones ORDER BY zone_id").fetchall()]
    parity = check_taz_od_parity(proj_zones, zones) if proj_zones else None
    res = solver.execute_matrix(
        mat,
        zones,
        strict_od=strict_od,
        warm_start_arc_flows=warm_x,
        warm_start_feasible=warm_feasible,
    )
    res["od_structure_fp"] = od_fp
    res["od_interzonal_trips"] = round(od_tot, 4)
    if parity is not None:
        res["zone_parity"] = parity
        if parity.get("warning"):
            res.setdefault("warnings", []).append(parity["warning"])
    if save_run_name:
        res["run_id"] = project.save_assignment_result(save_run_name, res)
    return res


def assign_project_multiclass(
    project: TrafficProject,
    omx: OMXFile,
    class_configs: Sequence[dict[str, Any]],
    *,
    method: str = "bfw",
    max_iter: int | None = None,
    rel_gap_tol: float = 1e-4,
    backend: str = "auto",
    directional_bpr: bool = False,
    save_run_name: str | None = None,
    strict_od: bool = True,
    turns: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """One-call Multi-Class UE pipeline over SQLite TrafficProject + multi-core OMXFile."""
    graph = project.to_csr_graph(directional_bpr=directional_bpr, turns=turns)
    zones = omx.get_lookup()
    specs = []
    avail = omx.list_matrices()
    for idx_c, cfg in enumerate(class_configs):
        core_name = cfg.get("core") or cfg.get("matrix_name") or (avail[idx_c] if idx_c < len(avail) else avail[0])
        specs.append({
            "name": str(cfg.get("name") or core_name),
            "od_matrix": omx.get_matrix(core_name),
            "zones": zones,
            "pce": float(cfg.get("pce", 1.0) or 1.0),
            "vot": float(cfg.get("vot", 1.0) or 1.0),
            "toll_per_km": float(cfg.get("toll_per_km", 0.0) or 0.0),
            "excluded_classes": list(cfg.get("excluded_classes") or []),
        })
    solver = TrafficAssignment(
        graph,
        method=method,
        max_iter=max_iter,
        rel_gap_tol=rel_gap_tol,
        backend=backend,
    )
    res = solver.execute_multiclass(specs, strict_od=strict_od)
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
