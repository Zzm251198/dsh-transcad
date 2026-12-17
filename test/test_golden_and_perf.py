"""Golden Beckmann UE numerical baselines and synthetic scale performance budgets (P1-B, issue #4).

Locks in:
1. Sioux Falls published Beckmann potential objective (`4,231,335.287107` from Bar-Gera /
   `bstabler/TransportationNetworks`) and per-link L-infinity / anchor flow accuracy.
2. Anaheim best-known Beckmann potential objective (`1,286,032.171242` from `Anaheim_flow.tntp`)
   and per-link L-infinity / anchor flow accuracy.
3. Synthetic 2,025-node (45x45, 7,920 directed arcs) grid performance budget & convergence speed
   gate proving Bi-conjugate Frank-Wolfe (BFW) stays within latency budget and strictly outperforms
   classic Frank-Wolfe (FW).
"""
from __future__ import annotations

import csv
import json
import os
import sys
import unittest

import numpy as np

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from engine import OMXFile, TrafficProject, assign_project, has_scipy_csgraph  # noqa: E402
from engine.assignment import TrafficAssignment  # noqa: E402
from engine.graph import CSRGraph  # noqa: E402

GOLDEN_PATH = os.path.join(REPO_ROOT, "test", "fixtures", "golden_ue.json")


def _load_golden() -> dict:
    with open(GOLDEN_PATH, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _load_ref_flows(case_dir: str) -> dict[str, float]:
    out: dict[str, float] = {}
    with open(os.path.join(case_dir, "reference_ue_flows.csv"), "r", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            out[str(row["link_id"])] = float(row["ref_flow"])
    return out


class TestGoldenUEAndPerformanceBudget(unittest.TestCase):
    def _assert_golden_case(self, case_id: str) -> None:
        golden = _load_golden()
        spec = golden["cases"][case_id]
        case_dir = os.path.join(REPO_ROOT, "datasets", "taz-od-v1", "cases", case_id)
        ref_flows = _load_ref_flows(case_dir)

        with TrafficProject(":memory:") as proj:
            proj.import_from_network_and_taz(
                os.path.join(case_dir, "roads.geojson"),
                one_way=bool(spec["one_way"]),
                first_thru_node=int(spec["first_thru_node"]),
            )
            graph = proj.to_csr_graph()
            omx = OMXFile.from_json(os.path.join(case_dir, "od_pairs.json"))
            solver_cfg = spec["solver"]
            res = assign_project(
                proj,
                omx,
                method=str(solver_cfg["method"]),
                max_iter=int(solver_cfg["max_iter"]),
                rel_gap_tol=float(solver_cfg["rel_gap_tol"]),
            )

        self.assertIn("beckmann_objective_min", res, "TrafficAssignment result must expose beckmann_objective_min")
        z_pred = float(res["beckmann_objective_min"])

        # Cross-check dataset reference Beckmann objective directly against CSRGraph.beckmann_objective
        ref_edge_vec = np.array([ref_flows.get(str(lid), 0.0) for lid in graph.edge_link_ids], dtype=np.float64)
        z_ref_live = graph.beckmann_objective(ref_edge_vec) / 60.0
        self.assertAlmostEqual(z_ref_live, float(spec["dataset_ref_beckmann_objective_min"]), delta=1e-3)

        tol = spec["tolerances"]
        # Verify against published literature value when available (Sioux Falls: 4231335.287107)
        target_obj = float(spec.get("literature_beckmann_objective_min", spec["dataset_ref_beckmann_objective_min"]))
        rel_obj_err = abs(z_pred - target_obj) / target_obj
        self.assertLessEqual(
            rel_obj_err,
            float(tol["max_rel_beckmann_error"]),
            f"{case_id}: Beckmann obj {z_pred:.6f} vs golden {target_obj:.6f} (rel_err={rel_obj_err:.3e})",
        )
        self.assertLessEqual(
            float(res["relative_gap"]),
            float(tol["max_rel_gap"]),
            f"{case_id}: relative_gap {res['relative_gap']} exceeded {tol['max_rel_gap']}",
        )

        # Per-link L-infinity and mean absolute flow errors across all links
        pred_by_id = {str(r["link_id"]): float(r["flow_tot"]) for r in res["link_records"]}
        abs_diffs = [abs(pred_by_id.get(lid, 0.0) - rv) for lid, rv in ref_flows.items()]
        linf = max(abs_diffs)
        mean_abs = float(np.mean(abs_diffs))
        self.assertLessEqual(
            linf,
            float(tol["max_link_linf_flow_error"]),
            f"{case_id}: L_inf flow error {linf:.3f} > {tol['max_link_linf_flow_error']}",
        )
        self.assertLessEqual(
            mean_abs,
            float(tol["max_link_mean_abs_error"]),
            f"{case_id}: mean abs flow error {mean_abs:.3f} > {tol['max_link_mean_abs_error']}",
        )

        # Individual key corridor link assertions
        for lid, anchor in spec["key_links"].items():
            self.assertIn(lid, pred_by_id, f"{case_id}: missing key link {lid}")
            err = abs(pred_by_id[lid] - float(anchor["ref_flow"]))
            self.assertLessEqual(
                err,
                float(anchor["abs_tol"]),
                f"{case_id} link {lid}: pred={pred_by_id[lid]:.4f} vs ref={anchor['ref_flow']:.4f} (err={err:.3f})",
            )

    def test_sioux_falls_golden_beckmann_and_per_link_accuracy(self):
        self._assert_golden_case("01_sioux_falls")

    def test_anaheim_golden_beckmann_and_per_link_accuracy(self):
        self._assert_golden_case("02_anaheim")

    def test_synthetic_2025_node_grid_bfw_vs_fw_performance_and_convergence_budget(self):
        cfg = _load_golden()["synthetic_perf_budget"]
        side = int(cfg["grid_side"])
        nodes = list(range(side * side))
        edges: list[dict] = []
        eid = 0
        for r in range(side):
            for c in range(side):
                u = r * side + c
                if c + 1 < side:
                    edges.append({
                        "link_id": f"H_{eid}", "u": u, "v": u + 1, "one_way": False,
                        "t0_sec": 45.0, "capacity": 1200.0, "alpha": 0.15, "beta": 4.0,
                    })
                    eid += 1
                if r + 1 < side:
                    edges.append({
                        "link_id": f"V_{eid}", "u": u, "v": u + side, "one_way": False,
                        "t0_sec": 45.0, "capacity": 1200.0, "alpha": 0.15, "beta": 4.0,
                    })
                    eid += 1
        g = CSRGraph.from_edges(nodes, edges)
        self.assertEqual(g.n_nodes, int(cfg["expected_nodes"]))
        self.assertEqual(g.n_arcs, int(cfg["expected_arcs"]))

        coords_1d = [int(v) for v in cfg["zone_coords_1d"]]
        zones = [r * side + c for r in coords_1d for c in coords_1d]
        trips = float(cfg["trips_per_od"])
        od = [(o, d, trips) for o in zones for d in zones if o != d]

        budget = cfg["scipy_budget"] if has_scipy_csgraph() else cfg["python_csr_budget"]
        r_bfw = TrafficAssignment(
            g, method="bfw", max_iter=int(budget["max_iter"]), rel_gap_tol=float(budget["rel_gap_tol"])
        ).execute(od)
        r_fw = TrafficAssignment(
            g, method="fw", max_iter=int(budget["max_iter"]), rel_gap_tol=float(budget["rel_gap_tol"])
        ).execute(od)

        self.assertLessEqual(
            float(r_bfw["elapsed_ms"]),
            float(budget["max_elapsed_ms"]),
            f"BFW 2025-node grid exceeded budget: {r_bfw['elapsed_ms']}ms > {budget['max_elapsed_ms']}ms (backend={r_bfw['backend']})",
        )
        # BFW must strictly dominate FW in convergence quality or iteration count
        bfw_better = (
            (r_bfw["converged"] and not r_fw["converged"])
            or (r_bfw["iterations"] < r_fw["iterations"])
            or (r_bfw["relative_gap"] < r_fw["relative_gap"])
        )
        self.assertTrue(
            bfw_better,
            f"Expected BFW to outperform FW: BFW(it={r_bfw['iterations']}, rg={r_bfw['relative_gap']}) "
            f"vs FW(it={r_fw['iterations']}, rg={r_fw['relative_gap']})",
        )
        self.assertLess(
            float(r_bfw["beckmann_objective_min"]),
            float(r_fw["beckmann_objective_min"]),
            "BFW must reach a strictly lower Beckmann potential than FW within the same iteration budget",
        )


if __name__ == "__main__":
    unittest.main()
