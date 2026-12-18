#!/usr/bin/env python
"""Compact CSR (Compressed Sparse Row) transport graph with multi-backend shortest-path kernels.

Key design points (AequilibraE-inspired):
1. All node/edge/arc attributes are stored in contiguous float64/int32 NumPy arrays (CSR layout).
2. Strictly enforces TNTP `FIRST THRU NODE` / non-through zone centroid rules via zero-extra-edge
   node splitting (`z_out` for origins, `z_in` for destinations) so compiled C kernels (`scipy`)
   compute all origin shortest-path trees in ONE native call with exact non-through semantics.
3. Handles parallel multi-edges between identical `(u, v)` pairs cleanly without summing costs.
4. Uses reverse-distance topological post-order accumulation for O(N) AON loading per origin.
5. Automatically selects `scipy.sparse.csgraph.dijkstra` (C kernel) when SciPy is installed and
   falls back transparently to a flat-array Python `heapq` Dijkstra kernel (zero extra deps).
"""
from __future__ import annotations

import heapq
import math
from typing import Any, Sequence

import numpy as np

try:
    from scipy.sparse import csr_matrix as _csr_matrix  # type: ignore
    from scipy.sparse.csgraph import dijkstra as _scipy_dijkstra  # type: ignore
    _HAS_SCIPY = True
except Exception:
    _csr_matrix = None
    _scipy_dijkstra = None
    _HAS_SCIPY = False


def has_scipy_csgraph() -> bool:
    return _HAS_SCIPY


class CSRGraph:
    """Contiguous NumPy CSR representation of a transport network for high-speed assignment."""

    def __init__(
        self,
        node_keys: list[Any],
        key_to_idx: dict[Any, int],
        thru_mask: np.ndarray,
        # Physical edges (length n_edges)
        edge_link_ids: list[str],
        edge_t0: np.ndarray,
        edge_cap: np.ndarray,
        edge_alpha: np.ndarray,
        edge_beta: np.ndarray,
        edge_is_connector: np.ndarray,
        edge_meta: list[dict[str, Any]],
        # Directed arcs (length n_arcs)
        arc_u: np.ndarray,
        arc_v: np.ndarray,
        arc_to_edge: np.ndarray,
        arc_is_fwd: np.ndarray,
        *,
        directional_bpr: bool = False,
        arc_cap: np.ndarray | None = None,
    ):
        self.node_keys = node_keys
        self.key_to_idx = key_to_idx
        self.n_nodes = len(node_keys)
        self.thru_mask = thru_mask

        self.edge_link_ids = edge_link_ids
        self.n_edges = len(edge_link_ids)
        self.edge_t0 = np.ascontiguousarray(edge_t0, dtype=np.float64)
        self.edge_cap = np.ascontiguousarray(np.maximum(edge_cap, 1.0), dtype=np.float64)
        self.edge_alpha = np.ascontiguousarray(edge_alpha, dtype=np.float64)
        self.edge_beta = np.ascontiguousarray(edge_beta, dtype=np.float64)
        self.edge_is_connector = np.ascontiguousarray(edge_is_connector, dtype=np.bool_)
        self.edge_meta = edge_meta

        self.arc_u = np.ascontiguousarray(arc_u, dtype=np.int32)
        self.arc_v = np.ascontiguousarray(arc_v, dtype=np.int32)
        self.arc_to_edge = np.ascontiguousarray(arc_to_edge, dtype=np.int32)
        self.arc_is_fwd = np.ascontiguousarray(arc_is_fwd, dtype=np.bool_)
        self.n_arcs = len(self.arc_u)

        # Directional BPR support: when directional_bpr=True, each directed arc evaluates BPR
        # against its own directional capacity so opposing lanes never couple congestion.
        self.directional_bpr = bool(directional_bpr)
        if self.directional_bpr:
            self.n_bpr = self.n_arcs
            self.arc_to_bpr = np.arange(self.n_arcs, dtype=np.int32)
            self.bpr_t0 = np.ascontiguousarray(self.edge_t0[self.arc_to_edge], dtype=np.float64)
            if arc_cap is not None:
                self.bpr_cap = np.ascontiguousarray(np.maximum(arc_cap, 1.0), dtype=np.float64)
            else:
                self.bpr_cap = np.ascontiguousarray(self.edge_cap[self.arc_to_edge], dtype=np.float64)
            self.bpr_alpha = np.ascontiguousarray(self.edge_alpha[self.arc_to_edge], dtype=np.float64)
            self.bpr_beta = np.ascontiguousarray(self.edge_beta[self.arc_to_edge], dtype=np.float64)
        else:
            self.n_bpr = self.n_edges
            self.arc_to_bpr = self.arc_to_edge
            self.bpr_t0 = self.edge_t0
            self.bpr_cap = self.edge_cap
            self.bpr_alpha = self.edge_alpha
            self.bpr_beta = self.edge_beta

        # Build split routing graph for exact non-through semantics:
        # For every node i with thru_mask[i] == False:
        #   - original node i keeps only INCOMING arcs (out-degree = 0 -> never transited)
        #   - virtual node out_id[i] keeps only OUTGOING arcs (in-degree = 0 -> origin only)
        self.origin_route_idx = np.arange(self.n_nodes, dtype=np.int32)
        next_ext = self.n_nodes
        for i in range(self.n_nodes):
            if not self.thru_mask[i]:
                self.origin_route_idx[i] = next_ext
                next_ext += 1
        self.n_route_nodes = next_ext

        if self.n_arcs > 0:
            self.route_u = self.origin_route_idx[self.arc_u]
            self.route_v = self.arc_v
        else:
            self.route_u = np.zeros(0, dtype=np.int32)
            self.route_v = np.zeros(0, dtype=np.int32)

        # Build canonical CSR over unique (route_u, route_v) slots, handling parallel arcs cleanly
        self._build_csr_slots()

    def _build_csr_slots(self) -> None:
        if self.n_arcs == 0:
            self.csr_indptr = np.zeros(self.n_route_nodes + 1, dtype=np.int32)
            self.csr_indices = np.zeros(0, dtype=np.int32)
            self.slot_primary_arc = np.zeros(0, dtype=np.int32)
            self.has_parallel = False
            self._parallel_slots: list[tuple[int, np.ndarray]] = []
            self._pair_to_slot: dict[int, int] = {}
            self._py_indptr: list[int] = self.csr_indptr.tolist()
            self._py_indices: list[int] = []
            return

        # Group arcs by (route_u, route_v) sorted lexicographically
        keys = self.route_u.astype(np.int64) * self.n_route_nodes + self.route_v.astype(np.int64)
        order = np.argsort(keys, kind="mergesort")
        sorted_keys = keys[order]
        unique_mask = np.empty(len(sorted_keys), dtype=np.bool_)
        unique_mask[0] = True
        unique_mask[1:] = sorted_keys[1:] != sorted_keys[:-1]
        slot_starts = np.nonzero(unique_mask)[0]
        n_slots = len(slot_starts)

        slot_u = self.route_u[order[slot_starts]]
        slot_v = self.route_v[order[slot_starts]]
        self.slot_primary_arc = order[slot_starts].astype(np.int32)
        self.csr_indices = np.ascontiguousarray(slot_v, dtype=np.int32)
        counts = np.bincount(slot_u, minlength=self.n_route_nodes)
        indptr = np.zeros(self.n_route_nodes + 1, dtype=np.int32)
        np.cumsum(counts, out=indptr[1:])
        self.csr_indptr = indptr

        # Record only the slots that actually contain parallel arcs
        self._parallel_slots = []
        slot_ends = np.empty(n_slots, dtype=np.int64)
        slot_ends[:-1] = slot_starts[1:]
        slot_ends[-1] = len(sorted_keys)
        for s_idx in range(n_slots):
            st = int(slot_starts[s_idx])
            en = int(slot_ends[s_idx])
            if en - st > 1:
                self._parallel_slots.append((s_idx, order[st:en].astype(np.int32)))
        self.has_parallel = len(self._parallel_slots) > 0

        # Fast O(1) lookup from (u_route * n_route_nodes + v) -> slot index
        n_rn = int(self.n_route_nodes)
        u_list = slot_u.tolist()
        v_list = slot_v.tolist()
        self._pair_to_slot = {u_list[i] * n_rn + v_list[i]: i for i in range(n_slots)}
        self._py_indptr = self.csr_indptr.tolist()
        self._py_indices = self.csr_indices.tolist()

    @classmethod
    def from_edges(
        cls,
        node_keys: Sequence[Any],
        edges: Sequence[dict[str, Any]],
        *,
        thru_flags: dict[Any, bool] | None = None,
        directional_bpr: bool = False,
    ) -> "CSRGraph":
        keys_list: list[Any] = []
        key_to_idx: dict[Any, int] = {}
        for k in node_keys:
            if k not in key_to_idx:
                key_to_idx[k] = len(keys_list)
                keys_list.append(k)
        for e in edges:
            for end in (e["u"], e["v"]):
                if end not in key_to_idx:
                    key_to_idx[end] = len(keys_list)
                    keys_list.append(end)

        n_nodes = len(keys_list)
        thru_mask = np.ones(n_nodes, dtype=np.bool_)
        if thru_flags is not None:
            for k, flag in thru_flags.items():
                if k in key_to_idx:
                    thru_mask[key_to_idx[k]] = bool(flag)

        n_edges = len(edges)
        edge_link_ids: list[str] = []
        edge_t0 = np.empty(n_edges, dtype=np.float64)
        edge_cap = np.empty(n_edges, dtype=np.float64)
        edge_alpha = np.empty(n_edges, dtype=np.float64)
        edge_beta = np.empty(n_edges, dtype=np.float64)
        edge_is_conn = np.zeros(n_edges, dtype=np.bool_)
        edge_meta: list[dict[str, Any]] = []

        arc_u_list: list[int] = []
        arc_v_list: list[int] = []
        arc_to_edge_list: list[int] = []
        arc_fwd_list: list[bool] = []
        arc_cap_list: list[float] = []

        for eidx, e in enumerate(edges):
            ui = key_to_idx[e["u"]]
            vi = key_to_idx[e["v"]]
            edge_link_ids.append(str(e.get("link_id", eidx + 1)))
            edge_t0[eidx] = max(float(e["t0_sec"]), 1e-6)
            cap_val = max(float(e.get("capacity", 1000.0)), 1.0)
            edge_cap[eidx] = cap_val
            edge_alpha[eidx] = float(e.get("alpha", 0.15))
            edge_beta[eidx] = float(e.get("beta", 4.0))
            is_conn = bool(e.get("is_connector", False))
            edge_is_conn[eidx] = is_conn
            edge_meta.append(dict(e))

            is_ow = bool(e.get("one_way", False))
            cap_ab = float(e.get("cap_ab", cap_val if (is_ow or is_conn) else max(cap_val * 0.5, 1.0)))
            cap_ba = float(e.get("cap_ba", cap_val if is_conn else max(cap_val * 0.5, 1.0)))

            arc_u_list.append(ui)
            arc_v_list.append(vi)
            arc_to_edge_list.append(eidx)
            arc_fwd_list.append(True)
            arc_cap_list.append(max(cap_ab, 1.0))
            if not is_ow:
                arc_u_list.append(vi)
                arc_v_list.append(ui)
                arc_to_edge_list.append(eidx)
                arc_fwd_list.append(False)
                arc_cap_list.append(max(cap_ba, 1.0))

        return cls(
            node_keys=keys_list,
            key_to_idx=key_to_idx,
            thru_mask=thru_mask,
            edge_link_ids=edge_link_ids,
            edge_t0=edge_t0,
            edge_cap=edge_cap,
            edge_alpha=edge_alpha,
            edge_beta=edge_beta,
            edge_is_connector=edge_is_conn,
            edge_meta=edge_meta,
            arc_u=np.array(arc_u_list, dtype=np.int32),
            arc_v=np.array(arc_v_list, dtype=np.int32),
            arc_to_edge=np.array(arc_to_edge_list, dtype=np.int32),
            arc_is_fwd=np.array(arc_fwd_list, dtype=np.bool_),
            directional_bpr=directional_bpr,
            arc_cap=np.array(arc_cap_list, dtype=np.float64),
        )

    @classmethod
    def from_legacy_edges(
        cls,
        edges: Sequence[tuple],
        link_caps: Sequence[float],
        *,
        alpha: float = 0.15,
        beta: float = 4.0,
        link_alphas: Sequence[float] | None = None,
        link_betas: Sequence[float] | None = None,
        edge_t0: Sequence[float] | None = None,
        edge_penalties: Sequence[float] | None = None,
        first_thru_node: int = 1,
    ) -> "CSRGraph":
        """Adapter for `analysis_shortest_path.py` legacy edge tuples `(u, v, dist_m, speed, li, is_ow)`."""
        node_set: list[Any] = []
        seen: set[Any] = set()
        thru_flags: dict[Any, bool] = {}

        def _register_node(k: Any) -> None:
            if k in seen:
                return
            seen.add(k)
            node_set.append(k)
            is_thru = True
            if isinstance(k, tuple) and len(k) == 2 and k[0] == "zone":
                is_thru = False
            elif first_thru_node > 1 and isinstance(k, tuple) and len(k) == 2 and k[0] == "node":
                try:
                    if int(k[1]) < int(first_thru_node):
                        is_thru = False
                except (TypeError, ValueError):
                    pass
            thru_flags[k] = is_thru

        edge_dicts: list[dict[str, Any]] = []
        for eidx, edge in enumerate(edges):
            u, v, d, sp, li, is_ow = edge[:6]
            _register_node(u)
            _register_node(v)
            if edge_t0 is not None:
                t0 = float(edge_t0[eidx])
            else:
                pen = float(edge_penalties[eidx]) if edge_penalties is not None else 0.0
                t0 = float(d) / (float(sp) * 1000.0 / 3600.0) + pen
            edge_dicts.append({
                "link_id": str(li),
                "link_idx": int(li),
                "u": u,
                "v": v,
                "one_way": bool(is_ow),
                "t0_sec": max(t0, 1e-6),
                "capacity": max(float(link_caps[li]), 1.0),
                "alpha": float(link_alphas[li]) if link_alphas is not None else float(alpha),
                "beta": float(link_betas[li]) if link_betas is not None else float(beta),
                "is_connector": (
                    (isinstance(u, tuple) and u[0] == "zone")
                    or (isinstance(v, tuple) and v[0] == "zone")
                ),
            })
        return cls.from_edges(node_set, edge_dicts, thru_flags=thru_flags)

    # ------------------------------------------------------------------ Vectorized BPR & AON

    def arc_to_edge_sum(self, arc_vec: np.ndarray) -> np.ndarray:
        return np.bincount(self.arc_to_edge, weights=arc_vec, minlength=self.n_edges)

    def arc_to_bpr_sum(self, arc_vec: np.ndarray) -> np.ndarray:
        if self.directional_bpr:
            return np.asarray(arc_vec, dtype=np.float64)
        return np.bincount(self.arc_to_edge, weights=arc_vec, minlength=self.n_edges)

    def bpr_unit_cost(self, unit_flow: np.ndarray) -> np.ndarray:
        t0 = self.bpr_t0 if self.directional_bpr else self.edge_t0
        cap = self.bpr_cap if self.directional_bpr else self.edge_cap
        alpha = self.bpr_alpha if self.directional_bpr else self.edge_alpha
        beta = self.bpr_beta if self.directional_bpr else self.edge_beta
        r = np.maximum(unit_flow, 0.0) / cap
        return t0 * (1.0 + alpha * np.power(r, beta))

    def bpr_unit_deriv(self, unit_flow: np.ndarray) -> np.ndarray:
        t0 = self.bpr_t0 if self.directional_bpr else self.edge_t0
        cap = self.bpr_cap if self.directional_bpr else self.edge_cap
        alpha = self.bpr_alpha if self.directional_bpr else self.edge_alpha
        beta = self.bpr_beta if self.directional_bpr else self.edge_beta
        r = np.maximum(unit_flow, 0.0) / cap
        bm1 = np.maximum(beta - 1.0, 0.0)
        return np.where(
            (alpha > 0.0) & (beta > 0.0),
            t0 * alpha * beta / cap * np.power(r, bm1),
            0.0,
        )

    def bpr_arc_cost(self, arc_flow: np.ndarray) -> np.ndarray:
        u_flow = self.arc_to_bpr_sum(arc_flow)
        c_u = self.bpr_unit_cost(u_flow)
        return c_u if self.directional_bpr else c_u[self.arc_to_edge]

    def bpr_edge_cost(self, edge_flow: np.ndarray) -> np.ndarray:
        r = np.maximum(edge_flow, 0.0) / self.edge_cap
        return self.edge_t0 * (1.0 + self.edge_alpha * np.power(r, self.edge_beta))

    def bpr_edge_deriv(self, edge_flow: np.ndarray) -> np.ndarray:
        r = np.maximum(edge_flow, 0.0) / self.edge_cap
        bm1 = np.maximum(self.edge_beta - 1.0, 0.0)
        return np.where(
            (self.edge_alpha > 0.0) & (self.edge_beta > 0.0),
            self.edge_t0 * self.edge_alpha * self.edge_beta / self.edge_cap * np.power(r, bm1),
            0.0,
        )

    def beckmann_objective(self, edge_flow: np.ndarray) -> float:
        x_e = np.maximum(edge_flow, 0.0)
        r = x_e / self.edge_cap
        return float(np.sum(
            self.edge_t0 * x_e
            + self.edge_t0 * self.edge_alpha * self.edge_cap / (self.edge_beta + 1.0) * np.power(r, self.edge_beta + 1.0)
        ))

    def beckmann_objective_unit(self, unit_flow: np.ndarray) -> float:
        """Exact Beckmann potential (in seconds) over BPR units (supports both standard & directional BPR)."""
        x_u = np.maximum(unit_flow, 0.0)
        t0 = self.bpr_t0 if self.directional_bpr else self.edge_t0
        cap = self.bpr_cap if self.directional_bpr else self.edge_cap
        alpha = self.bpr_alpha if self.directional_bpr else self.edge_alpha
        beta = self.bpr_beta if self.directional_bpr else self.edge_beta
        r = x_u / cap
        return float(np.sum(t0 * x_u + t0 * alpha * cap / (beta + 1.0) * np.power(r, beta + 1.0)))

    def _slot_costs_and_arcs(self, arc_costs: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        slot_best_arc = self.slot_primary_arc
        slot_costs = arc_costs[slot_best_arc]
        if self.has_parallel:
            slot_best_arc = slot_best_arc.copy()
            slot_costs = slot_costs.copy()
            for s_idx, cand_arcs in self._parallel_slots:
                c_vals = arc_costs[cand_arcs]
                best_pos = int(np.argmin(c_vals))
                slot_best_arc[s_idx] = cand_arcs[best_pos]
                slot_costs[s_idx] = c_vals[best_pos]
        return slot_costs, slot_best_arc

    def _dijkstra_python(self, src: int, slot_costs_list: list[float]) -> tuple[list[float], list[int]]:
        n = self.n_route_nodes
        inf = math.inf
        dist = [inf] * n
        pred = [-9999] * n
        dist[src] = 0.0
        pq: list[tuple[float, int]] = [(0.0, src)]
        indptr = self._py_indptr
        indices = self._py_indices
        while pq:
            d, u = heapq.heappop(pq)
            if d > dist[u]:
                continue
            start = indptr[u]
            end = indptr[u + 1]
            for s_idx in range(start, end):
                w = slot_costs_list[s_idx]
                if not math.isfinite(w):
                    continue
                v = indices[s_idx]
                nd = d + w
                if nd < dist[v]:
                    dist[v] = nd
                    pred[v] = u
                    heapq.heappush(pq, (nd, v))
        return dist, pred

    def aon_load(
        self,
        arc_costs: np.ndarray,
        origin_groups: list[tuple[int, np.ndarray, np.ndarray, np.ndarray]],
        *,
        backend: str = "auto",
        allowed_arc_mask: np.ndarray | None = None,
    ) -> tuple[np.ndarray, int, list[int], str]:
        """Compute All-or-Nothing auxiliary arc flows for pre-grouped OD demands.

        `origin_groups`: list of `(origin_route_idx, dest_node_idx_arr, trips_arr, od_idx_arr)`.
        `allowed_arc_mask`: optional boolean mask (length `n_arcs`) for multi-class link exclusions.
        Returns `(y_arcs, assigned_links_count, disconnected_od_indices, backend_used)`.
        """
        y = np.zeros(self.n_arcs, dtype=np.float64)
        if not origin_groups or self.n_arcs == 0:
            return y, 0, [], "none"

        eff_arc_costs = np.where(allowed_arc_mask, arc_costs, np.inf) if allowed_arc_mask is not None else arc_costs
        slot_costs, slot_best_arc = self._slot_costs_and_arcs(eff_arc_costs)
        # Ensure strictly positive finite weights for allowed slots; keep inf for excluded arcs
        finite_mask = np.isfinite(slot_costs)
        slot_costs_pos = np.where(finite_mask, np.maximum(slot_costs, 1e-12), np.inf)
        use_scipy = (backend == "scipy") or (backend == "auto" and _HAS_SCIPY)
        if backend == "scipy" and not _HAS_SCIPY:
            raise RuntimeError("SciPy csgraph requested but scipy is not installed")

        n_rn = int(self.n_route_nodes)
        pair_to_slot = self._pair_to_slot
        slot_best_list = slot_best_arc.tolist()
        disconnected: list[int] = []
        assigned_hops = 0

        if use_scipy:
            if np.all(finite_mask):
                csr = _csr_matrix(
                    (slot_costs_pos, self.csr_indices, self.csr_indptr),
                    shape=(n_rn, n_rn),
                    copy=False,
                )
            else:
                # Filter out excluded (inf) slots cleanly so SciPy Dijkstra strictly obeys link exclusions
                row_counts = np.diff(self.csr_indptr)
                row_ids = np.repeat(np.arange(n_rn, dtype=np.int32), row_counts)
                keep_u = row_ids[finite_mask]
                keep_v = self.csr_indices[finite_mask]
                keep_w = slot_costs_pos[finite_mask]
                new_counts = np.bincount(keep_u, minlength=n_rn)
                new_indptr = np.zeros(n_rn + 1, dtype=np.int32)
                np.cumsum(new_counts, out=new_indptr[1:])
                csr = _csr_matrix((keep_w, keep_v, new_indptr), shape=(n_rn, n_rn), copy=False)
            origins = np.array([g[0] for g in origin_groups], dtype=np.int32)
            dist_mat, pred_mat = _scipy_dijkstra(
                csr,
                directed=True,
                indices=origins,
                return_predecessors=True,
            )
            for row_i, (src, dests, trips_arr, od_idxs) in enumerate(origin_groups):
                pred_row = pred_mat[row_i]
                dist_row = dist_mat[row_i]
                d_preds = pred_row[dests]
                valid_mask = d_preds >= 0
                if not np.all(valid_mask):
                    disconnected.extend(od_idxs[~valid_mask].tolist())
                if not np.any(valid_mask):
                    continue
                valid_dests = dests[valid_mask]
                valid_trips = trips_arr[valid_mask]
                node_load = np.bincount(valid_dests, weights=valid_trips, minlength=n_rn)
                # Exact O(N) Kahn post-order over predecessor tree (100% immune to float64 distance ties)
                reach_nodes = np.nonzero(pred_row >= 0)[0].tolist()
                if not reach_nodes:
                    continue
                pred_list = pred_row.tolist()
                load_list = node_load.tolist()
                child_cnt = [0] * n_rn
                for v in reach_nodes:
                    pu = pred_list[v]
                    if pu >= 0:
                        child_cnt[pu] += 1
                queue_leaves = [v for v in reach_nodes if child_cnt[v] == 0]
                q_head = 0
                while q_head < len(queue_leaves):
                    cur = queue_leaves[q_head]
                    q_head += 1
                    pu = pred_list[cur]
                    if pu < 0:
                        continue
                    ld = load_list[cur]
                    if ld > 0.0:
                        slot = pair_to_slot[pu * n_rn + cur]
                        aidx = slot_best_list[slot]
                        y[aidx] += ld
                        load_list[pu] += ld
                        assigned_hops += 1
                    child_cnt[pu] -= 1
                    if child_cnt[pu] == 0 and pred_list[pu] >= 0:
                        queue_leaves.append(pu)
            return y, assigned_hops, disconnected, "scipy_csgraph"

        # Zero-dependency flat-array Python Dijkstra fallback
        slot_costs_list = slot_costs_pos.tolist()
        for src, dests, trips_arr, od_idxs in origin_groups:
            _dist_list, pred_list = self._dijkstra_python(src, slot_costs_list)
            node_load = [0.0] * n_rn
            any_valid = False
            for d_node, tr, oidx in zip(dests.tolist(), trips_arr.tolist(), od_idxs.tolist()):
                if pred_list[d_node] < 0:
                    disconnected.append(oidx)
                else:
                    node_load[d_node] += tr
                    any_valid = True
            if not any_valid:
                continue
            reach_nodes = [i for i in range(n_rn) if pred_list[i] >= 0]
            child_cnt = [0] * n_rn
            for v in reach_nodes:
                pu = pred_list[v]
                if pu >= 0:
                    child_cnt[pu] += 1
            queue_leaves = [v for v in reach_nodes if child_cnt[v] == 0]
            q_head = 0
            while q_head < len(queue_leaves):
                cur = queue_leaves[q_head]
                q_head += 1
                pu = pred_list[cur]
                if pu < 0:
                    continue
                ld = node_load[cur]
                if ld > 0.0:
                    slot = pair_to_slot[pu * n_rn + cur]
                    aidx = slot_best_list[slot]
                    y[aidx] += ld
                    node_load[pu] += ld
                    assigned_hops += 1
                child_cnt[pu] -= 1
                if child_cnt[pu] == 0 and pred_list[pu] >= 0:
                    queue_leaves.append(pu)
        return y, assigned_hops, disconnected, "python_csr"
