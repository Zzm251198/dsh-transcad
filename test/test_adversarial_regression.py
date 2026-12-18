"""Adversarial red-team regression tests covering P0 security/concurrency, P1 math/GIS, and P2 bridges.

Every test in this file corresponds to a concrete counterexample discovered during red-team auditing
of v0.31.0 and locks in the fix permanently under `npm run test:py`.
"""
from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import numpy as np

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import server.server as srv  # noqa: E402
from engine.assignment import TrafficAssignment  # noqa: E402
from engine.demand import run_four_step, run_gravity_model  # noqa: E402
from engine.dta import run_quasi_dta, select_link_analysis  # noqa: E402
from engine.graph import CSRGraph  # noqa: E402
from engine.network_builder import consolidate_complex_intersections, split_planar_intersections  # noqa: E402
from engine.omx import OMXFile  # noqa: E402
from engine.project import TrafficProject  # noqa: E402
from engine.schema import (  # noqa: E402
    ConnectorRecord,
    LinkRecord,
    NetworkBundle,
    NodeRecord,
    RoadClass,
    ZoneRecord,
    load_network,
)
from engine.taz import _dbf_bytes, haversine_km, ring_area_km2, write_layer  # noqa: E402
from server.driver.com import COMStaExecutor, GisdkError  # noqa: E402
from server.registry import JobManager  # noqa: E402
from server.tools import modeling  # noqa: E402
from server.tools.plan import tool_plan_run  # noqa: E402


class TestAdversarialRegression(unittest.TestCase):
    # ------------------------------------------------------------------ P0: Server, Security, Concurrency

    def test_p0_plan_run_resolves_both_prefixed_and_bare_tool_names(self):
        with tempfile.TemporaryDirectory(prefix="dsh-adv-plan-") as td:
            with mock.patch.dict(os.environ, {"TRANSCAD_WORKDIR": td}):
                r1 = tool_plan_run({
                    "steps": [{"id": "s1", "tool": "tc_project", "args": {"action": "info"}}],
                    "journal_dir": td,
                })
                r2 = tool_plan_run({
                    "steps": [{"id": "s1", "tool": "project", "args": {"action": "info"}}],
                    "journal_dir": td,
                })
                self.assertTrue(r1["ok"], r1)
                self.assertTrue(r2["ok"], r2)
                self.assertTrue(r1["steps"][0]["result"]["ok"])

    def test_p0_safe_mode_cannot_be_bypassed_via_call_tool_or_plan_run(self):
        # Default env (no TRANSCAD_SAFE_MODE set) MUST block raw_exec across all entry points
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("TRANSCAD_")}
        with tempfile.TemporaryDirectory(prefix="dsh-adv-safe-") as td:
            with mock.patch.dict(os.environ, {**clean_env, "TRANSCAD_WORKDIR": td}, clear=True):
                ok_meta, p_meta = srv.invoke_handler_safely(
                    srv.ALL_CALLABLE_INDEX["tc_call_tool"]["handler"],
                    {"name": "tc_call", "arguments": {"function": "GetProgram"}},
                    tool_name="tc_call_tool",
                )
                self.assertFalse(ok_meta)
                self.assertEqual(p_meta["kind"], "blocked_by_safe_mode")

                p_plan = tool_plan_run({
                    "steps": [{"id": "s1", "tool": "tc_call", "args": {"function": "GetProgram"}}],
                    "journal_dir": td,
                })
                self.assertFalse(p_plan["ok"])
                self.assertEqual(p_plan["steps"][0]["result"]["kind"], "blocked_by_safe_mode")

    def test_p0_strict_workdir_blocks_plan_run_and_scorer_profile_escapes_by_default(self):
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("TRANSCAD_")}
        with tempfile.TemporaryDirectory(prefix="dsh-adv-wk-") as wk, tempfile.TemporaryDirectory(prefix="dsh-adv-esc-") as outside:
            dummy_net = os.path.join(wk, "dummy.geojson")
            with open(dummy_net, "w", encoding="utf-8") as fh:
                json.dump({
                    "type": "FeatureCollection",
                    "features": [{
                        "type": "Feature",
                        "properties": {"ID": "R1", "FROMNODE": 1, "TONODE": 2, "CLASS": "Arterial"},
                        "geometry": {"type": "LineString", "coordinates": [[114.2, 22.7], [114.21, 22.7]]},
                    }],
                }, fh)
            secret = os.path.join(outside, "secret.json")
            with open(secret, "w", encoding="utf-8") as fh:
                json.dump({"secret": 1}, fh)
            with mock.patch.dict(os.environ, {**clean_env, "TRANSCAD_WORKDIR": wk}, clear=True):
                ok_sb, payload = srv.invoke_handler_safely(
                    tool_plan_run,
                    {"steps": [{"id": "s1", "tool": "project", "args": {"action": "info"}}], "journal_dir": outside},
                    tool_name="tc_plan_run",
                )
                self.assertFalse(ok_sb)
                self.assertEqual(payload["kind"], "sandbox_violation")
                self.assertEqual(os.listdir(outside), ["secret.json"])

                # Regression for AR-03: scorer/profile absolute path outside WORKDIR cannot bypass sandbox
                ok_sc, p_sc = srv.invoke_handler_safely(
                    modeling.tool_make_taz,
                    {"from_roads": dummy_net, "scorer": secret, "out": os.path.join(wk, "t.shp")},
                    tool_name="tc_make_taz",
                )
                self.assertFalse(ok_sc)
                self.assertEqual(p_sc["kind"], "sandbox_violation")

                ok_pr, p_pr = srv.invoke_handler_safely(
                    modeling.tool_analysis,
                    {"network": dummy_net, "profile": secret, "out": os.path.join(wk, "a.json")},
                    tool_name="tc_analysis",
                )
                self.assertFalse(ok_pr)
                self.assertEqual(p_pr["kind"], "sandbox_violation")

    def test_p0_async_job_never_hijacks_main_thread_stdout(self):
        jm = JobManager(max_workers=2, max_jobs=15)
        orig_out, orig_err = sys.stdout, sys.stderr
        fake_out, fake_err = io.StringIO(), io.StringIO()
        sys.stdout, sys.stderr = fake_out, fake_err
        started = threading.Event()
        release = threading.Event()

        def _bg():
            print("WORKER_LOG_ONLY_STDERR")
            started.set()
            release.wait(timeout=2.0)
            return {"ok": True}

        try:
            jm.submit("stdout_race", _bg)
            self.assertTrue(started.wait(timeout=2.0))
            sys.stdout.write('{"jsonrpc":"2.0","id":7,"result":{"ok":true}}\n')
            release.set()
            time.sleep(0.1)
        finally:
            sys.stdout, sys.stderr = orig_out, orig_err

        self.assertIn('{"jsonrpc":"2.0","id":7', fake_out.getvalue())
        self.assertNotIn("WORKER_LOG_ONLY_STDERR", fake_out.getvalue())
        self.assertIn("WORKER_LOG_ONLY_STDERR", fake_err.getvalue())

    def test_p0_com_sta_recovers_after_timeout_without_head_of_line_deadlock(self):
        sta = COMStaExecutor()
        gate = threading.Event()
        with self.assertRaises(GisdkError):
            sta.submit(lambda: gate.wait(timeout=2.0), timeout=0.1)
        self.assertEqual(sta.abandoned_workers, 1)
        val = sta.submit(lambda: 40 + 2, timeout=0.5)
        gate.set()
        self.assertEqual(val, 42)

    # ------------------------------------------------------------------ P1a: Assignment, Select-Link, Gravity, DTA

    def test_p1a_aon_kahn_postorder_immune_to_float64_equal_distance_drop(self):
        g = CSRGraph.from_edges(
            [0, 1, 2, 3],
            [
                {"link_id": "E03", "u": 0, "v": 3, "one_way": True, "t0_sec": 1e12, "capacity": 1000.0},
                {"link_id": "E32", "u": 3, "v": 2, "one_way": True, "t0_sec": 1e-6, "capacity": 1000.0},
                {"link_id": "E21", "u": 2, "v": 1, "one_way": True, "t0_sec": 1e-6, "capacity": 1000.0},
            ],
        )
        for backend in ("python_csr", "auto"):
            res = TrafficAssignment(g, method="aon", backend=backend).execute([(0, 1, 100.0)])
            flows = {r["link_id"]: r["flow_tot"] for r in res["link_records"]}
            self.assertEqual(flows, {"E03": 100.0, "E32": 100.0, "E21": 100.0}, f"backend={backend}")

    def test_p1a_directional_bpr_decouples_opposing_lanes(self):
        g = CSRGraph.from_edges(
            [1, 2],
            [{
                "link_id": "R1", "u": 1, "v": 2, "one_way": False, "t0_sec": 60.0,
                "capacity": 2000.0, "cap_ab": 1000.0, "cap_ba": 1000.0, "alpha": 0.15, "beta": 4.0,
            }],
            directional_bpr=True,
        )
        res = TrafficAssignment(g, method="bfw", max_iter=20).execute([(1, 2, 2000.0), (2, 1, 10.0)])
        rec = res["link_records"][0]
        self.assertAlmostEqual(rec["vc_ab"], 2.0, places=3)
        self.assertAlmostEqual(rec["vc_ba"], 0.01, places=3)
        self.assertGreater(rec["time_ab_min"], 3.0)
        self.assertAlmostEqual(rec["time_ba_min"], 1.0, places=3)

    def test_p1a_proportional_select_link_matches_symmetric_ue_split(self):
        g = CSRGraph.from_edges(
            [1, 2],
            [
                {"link_id": "BRIDGE_A", "u": 1, "v": 2, "one_way": True, "t0_sec": 600.0, "capacity": 500.0, "alpha": 0.15, "beta": 4.0},
                {"link_id": "BRIDGE_B", "u": 1, "v": 2, "one_way": True, "t0_sec": 600.0, "capacity": 500.0, "alpha": 0.15, "beta": 4.0},
            ],
        )
        od = np.array([[0.0, 1000.0], [0.0, 0.0]])
        sl_a = select_link_analysis(g, ["BRIDGE_A"], od, [1, 2], node_key_mode="raw", rel_gap_tol=1e-6)
        sl_b = select_link_analysis(g, ["BRIDGE_B"], od, [1, 2], node_key_mode="raw", rel_gap_tol=1e-6)
        self.assertEqual(sl_a["mode"], "ue_proportional")
        self.assertAlmostEqual(sl_a["total_selected_trips"], 500.0, delta=1.0)
        self.assertAlmostEqual(sl_b["total_selected_trips"], 500.0, delta=1.0)

    def test_p1a_gravity_excludes_unreachable_zones_and_four_step_runs_feedback(self):
        skim_disc = np.array([[1.5, 5.0, 999.0], [5.0, 1.5, 999.0], [999.0, 999.0, 1.5]])
        omx, rep = run_gravity_model([1, 2, 3], np.array([100.0, 100.0, 100.0]), np.array([100.0, 100.0, 100.0]), skim_disc)
        T = omx.get_matrix("trips")
        self.assertFalse(rep["ok"])
        self.assertEqual(rep["unreachable_origin_zones"], [3])
        self.assertEqual(float(T[2, :].sum()), 0.0)
        self.assertEqual(float(T[:, 2].sum()), 0.0)
        self.assertAlmostEqual(rep["mean_trip_time_min"], 5.0, places=2)

        # Congested 3-zone network forces multi-iteration MSA skim feedback (feedback_iterations >= 2)
        b_cong = NetworkBundle(
            nodes={
                1: NodeRecord(1, 114.20, 22.70),
                2: NodeRecord(2, 114.22, 22.70),
                3: NodeRecord(3, 114.24, 22.70),
            },
            links=[
                LinkRecord("L12", 1, 2, [[114.20, 22.70], [114.22, 22.70]], RoadClass.COLLECTOR, "Collector", 2, 30.0, 300.0, 2000.0, bpr_alpha=0.5, bpr_beta=4.0),
                LinkRecord("L23", 2, 3, [[114.22, 22.70], [114.24, 22.70]], RoadClass.COLLECTOR, "Collector", 2, 30.0, 300.0, 2000.0, bpr_alpha=0.5, bpr_beta=4.0),
            ],
            zones=[
                ZoneRecord(1, 114.20, 22.70, area_km2=2.0, land_use="cbd_core", production=600.0, attraction=400.0),
                ZoneRecord(2, 114.22, 22.70, area_km2=2.0, land_use="mixed", production=500.0, attraction=500.0),
                ZoneRecord(3, 114.24, 22.70, area_km2=2.0, land_use="commercial", production=400.0, attraction=600.0),
            ],
            connectors=[
                ConnectorRecord(1, 1, [114.20, 22.70], [114.20, 22.70], target_class=RoadClass.COLLECTOR, raw_target_klass="Collector"),
                ConnectorRecord(2, 2, [114.22, 22.70], [114.22, 22.70], target_class=RoadClass.COLLECTOR, raw_target_klass="Collector"),
                ConnectorRecord(3, 3, [114.24, 22.70], [114.24, 22.70], target_class=RoadClass.COLLECTOR, raw_target_klass="Collector"),
            ],
            explicit_topology=True,
        )
        fs = run_four_step(b_cong, clean_network=False, feedback_iters=3, feedback_tol_min=0.01, max_iter=40)
        self.assertTrue(fs["ok"])
        self.assertGreaterEqual(fs["feedback_iterations"], 2)
        self.assertIn("feedback_max_skim_diff_min", fs)

    def test_p1a_quasi_dta_upstream_metering_prevents_downstream_teleportation(self):
        g = CSRGraph.from_edges(
            [1, 2, 3],
            [
                {"link_id": "UPSTREAM", "u": 1, "v": 2, "one_way": True, "t0_sec": 60.0, "capacity": 400.0, "alpha": 0.15, "beta": 4.0},
                {"link_id": "DOWNSTREAM", "u": 2, "v": 3, "one_way": True, "t0_sec": 60.0, "capacity": 2000.0, "alpha": 0.15, "beta": 4.0},
            ],
        )
        dta = run_quasi_dta(g, np.array([[0, 0, 1200.0], [0, 0, 0], [0, 0, 0]]), [1, 2, 3], period_factors=(1.0,), period_minutes=15.0, node_key_mode="raw")
        self.assertEqual(dta["flow_conservation"], "upstream_outflow_metered_point_queue")
        # 100 veh discharged upstream + 100 metered downstream = 200 (never 400)
        self.assertAlmostEqual(dta["period_summaries"][0]["total_discharged_veh"], 200.0, delta=0.5)
        self.assertAlmostEqual(dta["period_summaries"][0]["total_queue_veh"], 200.0, delta=0.5)

    # ------------------------------------------------------------------ P1b: GIS, TAZ, SQLite, Schema, OMX

    def test_p1b_t_junction_split_high_lat_consolidation_and_no_corridor_collapse(self):
        # 1. T-junction must split host link at stem endpoint
        b_t = NetworkBundle(
            nodes={
                1: NodeRecord(1, 114.00, 22.00),
                2: NodeRecord(2, 114.02, 22.00),
                3: NodeRecord(3, 114.01, 22.00),
                4: NodeRecord(4, 114.01, 22.01),
            },
            links=[
                LinkRecord("H", 1, 2, [[114.00, 22.00], [114.02, 22.00]], RoadClass.ARTERIAL, "Arterial"),
                LinkRecord("V", 3, 4, [[114.01, 22.00], [114.01, 22.01]], RoadClass.COLLECTOR, "Collector"),
            ],
        )
        b_t_out, rep_t = split_planar_intersections(b_t)
        self.assertEqual(rep_t["t_junctions_created"], 1)
        self.assertEqual(len(b_t_out.links), 3)

        # 2. High-latitude (lat=60) 23.9m pair must merge when radius_m=25
        b_lat = NetworkBundle(
            nodes={
                1: NodeRecord(1, 10.00022, 60.0),
                2: NodeRecord(2, 10.00065, 60.0),
                3: NodeRecord(3, 10.01000, 60.0),
            },
            links=[
                LinkRecord("L1", 1, 2, [[10.00022, 60.0], [10.00065, 60.0]], RoadClass.ARTERIAL, "Arterial"),
                LinkRecord("L2", 2, 3, [[10.00065, 60.0], [10.01000, 60.0]], RoadClass.ARTERIAL, "Arterial"),
            ],
        )
        _, rep_lat = consolidate_complex_intersections(b_lat, radius_m=25.0)
        self.assertEqual(rep_lat["clusters_merged"], 1)

        # 3. 180m dense corridor (10 nodes spaced ~20m apart) must NOT collapse into 1 node
        nodes_c = {i: NodeRecord(i, 114.0 + i * 0.00019, 22.7) for i in range(1, 11)}
        links_c = [
            LinkRecord(f"C{i}", i, i + 1, [[nodes_c[i].x, 22.7], [nodes_c[i + 1].x, 22.7]], RoadClass.ARTERIAL, "Arterial")
            for i in range(1, 10)
        ]
        b_out, _ = consolidate_complex_intersections(NetworkBundle(nodes=nodes_c, links=links_c), radius_m=25.0)
        self.assertGreaterEqual(len(b_out.nodes), 4)
        self.assertGreaterEqual(len(b_out.links), 3)

        # 4. Expressway node must NEVER be welded onto a nearby Local node
        b_mix = NetworkBundle(
            nodes={1: NodeRecord(1, 114.0, 22.7), 2: NodeRecord(2, 114.0001, 22.7), 3: NodeRecord(3, 114.01, 22.7), 4: NodeRecord(4, 114.01, 22.71)},
            links=[
                LinkRecord("E1", 1, 3, [[114.0, 22.7], [114.01, 22.7]], RoadClass.EXPRESSWAY, "Expressway"),
                LinkRecord("L1", 2, 4, [[114.0001, 22.7], [114.01, 22.71]], RoadClass.LOCAL, "Local"),
            ],
        )
        _, rep_mix = consolidate_complex_intersections(b_mix, radius_m=25.0)
        self.assertEqual(rep_mix["clusters_merged"], 0)

    def test_p1b_taz_planar_utm_area_and_gbk_safe_dbf_encoding(self):
        utm_sq = [(500000, 2500000), (501000, 2500000), (501000, 2501000), (500000, 2501000), (500000, 2500000)]
        self.assertAlmostEqual(ring_area_km2(utm_sq), 1.0, places=6)
        self.assertAlmostEqual(haversine_km((500000, 2500000), (501000, 2500000)), 1.0, places=6)

        dbf = _dbf_bytes([("NAME", "C", 5, 0), ("AREA", "N", 6, 2)], [{"NAME": "深圳市", "AREA": 123456.78}])
        rec = dbf[32 + 32 * 2 + 2 : -1]
        self.assertEqual(rec[:5].decode("gbk").strip(), "深圳")  # valid GBK, no split half-char
        self.assertEqual(rec[5:11].decode("ascii").strip(), "123457")  # clean decimal-reduced rounding

    def test_p1b_sqlite_reverse_triggers_idempotency_curved_sync_and_multilinestring(self):
        with TrafficProject(":memory:") as proj:
            proj.upsert_node(1, 114.0, 22.0)
            proj.upsert_node(2, 114.01, 22.0)
            proj.upsert_node(3, 114.02, 22.0)
            proj.upsert_zone(1, 114.005, 22.005)
            # Reverse order bypass blocked: connector first -> expressway link MUST raise IntegrityError
            proj.add_connector(1, 1, target_klass="Road")
            with self.assertRaises(sqlite3.IntegrityError):
                proj.upsert_link("EXP1", 1, 2, klass="Expressway")
            # "主线" expressway keyword blocked in SQLite trigger just like schema.py
            with self.assertRaises(sqlite3.IntegrityError):
                proj.add_connector(1, 3, target_klass="主线")
            # Curved 3-point link endpoint AND length_m sync when node moves
            proj.upsert_link("CURVE", 2, 3, klass="Collector", points=[[114.01, 22.0], [114.015, 22.002], [114.02, 22.0]])
            old_row = dict(proj.conn.execute("SELECT length_m, geometry_json FROM links WHERE link_id='CURVE'").fetchone())
            proj.upsert_node(2, 114.5, 22.5)
            new_row = dict(proj.conn.execute("SELECT length_m, geometry_json FROM links WHERE link_id='CURVE'").fetchone())
            self.assertNotEqual(old_row["geometry_json"], new_row["geometry_json"])
            self.assertGreater(new_row["length_m"], old_row["length_m"] + 50000.0)

        # Idempotent double import_bundle + zone P/A update
        b = NetworkBundle(
            nodes={1: NodeRecord(1, 114.0, 22.0), 2: NodeRecord(2, 114.01, 22.0)},
            links=[LinkRecord("L1", 1, 2, [[114.0, 22.0], [114.01, 22.0]], RoadClass.ARTERIAL, "Arterial")],
            zones=[ZoneRecord(1, 114.005, 22.005, land_use="cbd_core", production=500.0, attraction=600.0)],
            connectors=[ConnectorRecord(1, 1, [114.005, 22.005], [114.0, 22.0], target_class=RoadClass.ARTERIAL, raw_target_klass="Arterial")],
        )
        with TrafficProject(":memory:") as proj:
            proj.import_bundle(b)
            b.zones[0].production = 999.0
            proj.import_bundle(b)
            self.assertEqual(proj.conn.execute("SELECT COUNT(*) FROM connectors").fetchone()[0], 1)
            self.assertEqual(proj.conn.execute("SELECT production FROM zones WHERE zone_id=1").fetchone()[0], 999.0)

        # MultiLineString splits into all 3 parts instead of dropping parts[1:]
        mls = {
            "type": "FeatureCollection",
            "features": [{
                "type": "Feature",
                "properties": {"id": "M1", "klass": "Arterial"},
                "geometry": {
                    "type": "MultiLineString",
                    "coordinates": [
                        [[114.0, 22.0], [114.01, 22.0]],
                        [[114.01, 22.0], [114.02, 22.0]],
                        [[114.02, 22.0], [114.03, 22.0]],
                    ],
                },
            }],
        }
        self.assertEqual(len(load_network(mls).links), 3)

        # OMX zip-npy transparently flags standard_hdf5=False + interoperability_warning
        with tempfile.TemporaryDirectory(prefix="dsh-adv-omx-") as td:
            p = os.path.join(td, "m.omx")
            omx = OMXFile(shape=(2, 2))
            omx.add_matrix("trips", np.array([[0.0, 10.0], [5.0, 0.0]]))
            saved = omx.save(p, format="zip-npy")
            self.assertFalse(saved["standard_hdf5"])
            self.assertIn("interoperability_warning", saved)

    # ------------------------------------------------------------------ P2: SHP/DBD Bridge & Export Flows

    def test_p2_shapefile_import_dbd_and_export_flows_roundtrip(self):
        with tempfile.TemporaryDirectory(prefix="dsh-adv-bridge-") as td:
            with mock.patch.dict(os.environ, {"TRANSCAD_WORKDIR": td}):
                shp_p = os.path.join(td, "roads.shp")
                write_layer(
                    shp_p,
                    3,
                    [
                        {"parts": [[(114.20, 22.70), (114.21, 22.70)]], "box": (114.20, 22.70, 114.21, 22.70)},
                        {"parts": [[(114.21, 22.70), (114.22, 22.70)]], "box": (114.21, 22.70, 114.22, 22.70)},
                    ],
                    [("ID", "C", 10, 0), ("KLASS", "C", 16, 0), ("SPEED", "N", 8, 1), ("CAPACITY", "N", 10, 1)],
                    [
                        {"ID": "R1", "KLASS": "Arterial", "SPEED": 50.0, "CAPACITY": 2400.0},
                        {"ID": "R2", "KLASS": "Collector", "SPEED": 35.0, "CAPACITY": 1400.0},
                    ],
                )
                db_p = os.path.join(td, "net.sqlite")
                imp = modeling.tool_project({"action": "import_dbd", "project": db_p, "dbd": shp_p})
                self.assertTrue(imp["ok"], imp)
                self.assertEqual(imp["links"], 2)
                self.assertEqual(imp["nodes"], 3)

                od_p = os.path.join(td, "od.json")
                with open(od_p, "w", encoding="utf-8") as fh:
                    json.dump([{"from": 1, "to": 3, "trips": 600.0}], fh)
                ass = modeling.tool_project({
                    "action": "assign",
                    "project": db_p,
                    "od": od_p,
                    "method": "bfw",
                    "directional_bpr": True,
                })
                self.assertTrue(ass["ok"], ass)

                exp = modeling.tool_project({
                    "action": "export_flows",
                    "project": db_p,
                    "out": os.path.join(td, "flows.csv"),
                })
                self.assertTrue(exp["ok"], exp)
                self.assertEqual(exp["links_exported"], 2)
                self.assertTrue(os.path.isfile(exp["csv"]))
                self.assertTrue(os.path.isfile(exp["geojson"]))

    def test_p2_transcad6_malformed_shp_header_5_with_polyline_records_and_ffb_csv_merge(self):
        """Regression for live TransCAD 6.0 ExportShapefile quirk: header shape_type=5, records=3, no .dbf."""
        import csv as _csv
        import struct

        with tempfile.TemporaryDirectory(prefix="dsh-adv-tc6shp-") as td:
            shp_p = os.path.join(td, "tc6_export.shp")
            write_layer(
                shp_p,
                3,
                [
                    {"parts": [[(114.20, 22.70), (114.21, 22.70)]], "box": (114.20, 22.70, 114.21, 22.70)},
                    {"parts": [[(114.21, 22.70), (114.22, 22.70)]], "box": (114.21, 22.70, 114.22, 22.70)},
                ],
                [("ID", "C", 8, 0)],
                [{"ID": "1"}, {"ID": "2"}],
            )
            # Simulate TransCAD 6.0 ExportShapefile: overwrite header shape_type -> 5 and delete .dbf
            with open(shp_p, "r+b") as fh:
                fh.seek(32)
                fh.write(struct.pack("<i", 5))
            os.remove(os.path.splitext(shp_p)[0] + ".dbf")

            ffb_csv = os.path.join(td, "ffb_attrs.csv")
            with open(ffb_csv, "w", encoding="utf-8-sig", newline="") as fh:
                w = _csv.writer(fh)
                w.writerow(["ID", "FROMNODE", "TONODE", "CLASS", "LANES", "SPEED", "CAPACITY"])
                w.writerow(["101", "10", "20", "主干路", "4", "60", "3200"])
                w.writerow(["102", "20", "30", "次干路", "2", "40", "1600"])

            b = load_network(shp_p, attr_csv=ffb_csv)
            self.assertTrue(b.explicit_topology)
            self.assertEqual(len(b.links), 2)
            self.assertEqual(b.links[0].a_node, 10)
            self.assertEqual(b.links[0].b_node, 20)
            self.assertEqual(b.links[0].speed_kmh, 60.0)
            self.assertEqual(b.links[0].capacity, 3200.0)
            self.assertEqual(b.links[0].road_class, RoadClass.ARTERIAL)

    def test_p2_local_planar_length_resolution_prevents_haversine_blowup(self):
        """Regression for Roads.dbd small-value local km coords (0..3.4) with LENGTH=1100m."""
        fc = {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "properties": {"ID": "1", "FROMNODE": 1, "TONODE": 2, "CLASS": "主干路", "LENGTH": 1100.0, "SPEED": 60, "CAPACITY": 3000},
                    "geometry": {"type": "LineString", "coordinates": [[1.1, 0.0], [2.2, 0.0]]},
                },
                {
                    "type": "Feature",
                    "properties": {"ID": "2", "FROMNODE": 2, "TONODE": 3, "CLASS": "次干路", "LEN_KM": 1.25, "SPEED": 40, "CAPACITY": 1800},
                    "geometry": {"type": "LineString", "coordinates": [[2.2, 0.0], [3.45, 0.0]]},
                },
            ],
        }
        b = load_network(fc)
        self.assertAlmostEqual(b.links[0].length_m, 1100.0, places=3)
        self.assertAlmostEqual(b.links[1].length_m, 1250.0, places=3)
        self.assertIn("local_planar_attr_m", b.metadata["length_sources"])
        self.assertIn("attr_km", b.metadata["length_sources"])

    def test_ar11_and_ar12_taz_non_degenerate_connectors_and_gapped_roads_snapping(self):
        """AR-11 & AR-12: connectors.shp must never emit zero-length lines (TransCAD drops them),
        and faces_from_roads must recover closed blocks when digitized roads have ~5-15m corner gaps."""
        import math
        import struct
        from engine.taz import emit_taz_bundle, faces_from_roads

        # AR-12: 4-link square block with 5 m corner gaps (~4.5e-5 deg) that fails exact polygonization
        gap = 4.5e-5
        gapped_roads = [
            {"id": "E1", "klass": "Arterial", "pts": [(114.0500, 22.5400), (114.0550 - gap, 22.5400)]},
            {"id": "E2", "klass": "Arterial", "pts": [(114.0550, 22.5400 + gap), (114.0550, 22.5450 - gap)]},
            {"id": "E3", "klass": "Arterial", "pts": [(114.0550 - gap, 22.5450), (114.0500 + gap, 22.5450)]},
            {"id": "E4", "klass": "Arterial", "pts": [(114.0500, 22.5450 - gap), (114.0500, 22.5400 + gap)]},
        ]
        zones = faces_from_roads(gapped_roads)
        self.assertEqual(len(zones), 1, f"expected 1 recovered block from gapped roads, got {len(zones)}")
        self.assertEqual(zones[0].get("_auto_snapped_m"), 15.0)

        # AR-11: emit_taz_bundle nudges zero-length connector geometry in _connectors.shp
        with tempfile.TemporaryDirectory(prefix="dsh-ar11-") as td:
            stem = os.path.join(td, "t")
            z = zones[0]
            cx, cy = z["cx"], z["cy"]
            conns = [
                {
                    "zone_id": 1,
                    "from": [cx, cy],
                    "to": [cx, cy],
                    "link_id": "E1",
                    "link_rid": 1,
                    "link_klass": "Local",
                    "len_km": 0.0,
                    "is_external": False,
                    "mid_link": True,
                    "avoided_fallback": False,
                }
            ]
            rep = emit_taz_bundle(stem, zones, gapped_roads, conns, {})
            self.assertEqual(rep["connector_stats"]["degenerate_nudged_count"], 1)
            with open(stem + "_connectors.shp", "rb") as fh:
                raw = fh.read()
            # First record starts at offset 100 + 8 (record header) + 4 (type) + 32 (bbox) + 8 (nparts/npts) + 4 (part0) = 156
            x0, y0, x1, y1 = struct.unpack("<4d", raw[156 : 156 + 32])
            self.assertGreater(math.hypot(x1 - x0, y1 - y0), 2e-5)

    def test_ar13_auto_centroid_through_traffic_guard(self):
        """AR-13: Anaheim built WITHOUT explicit first_thru_node must auto-block Connector-only centroids
        (even when roads.geojson is copied standalone without meta.json) and match Golden accuracy."""
        import shutil
        from engine.assignment import assign_project
        from engine.schema import load_od

        ana_dir = os.path.join(REPO_ROOT, "datasets", "taz-od-v1", "cases", "02_anaheim")
        with tempfile.TemporaryDirectory(prefix="dsh-ar13-") as td:
            # Copy ONLY roads.geojson (no sibling meta.json) to prove pure topology detection works!
            lone_roads = os.path.join(td, "anaheim_alone.geojson")
            shutil.copy2(os.path.join(ana_dir, "roads.geojson"), lone_roads)
            db_p = os.path.join(td, "ana.sqlite")
            with TrafficProject(db_p) as proj:
                imp = proj.import_from_network_and_taz(network_path=lone_roads, one_way=True)
                self.assertEqual(imp["auto_blocked_centroids"], 38)
                omx = load_od(os.path.join(ana_dir, "od_pairs.json"))
                res = assign_project(proj, omx, method="bfw", rel_gap_tol=1e-4, max_iter=120)
            self.assertTrue(res["converged"])
            # Literature exact Beckmann objective for Anaheim is 1,286,032.171242
            rel_err = abs(res["beckmann_objective_min"] - 1286032.171242) / 1286032.171242
            self.assertLess(rel_err, 5e-4, f"Anaheim Beckmann err too high without first_thru_node: {rel_err}")

    def test_ar14_od_aliases_and_zero_demand_fail_loud(self):
        """AR-14: from_node/to_node aliases work, bare node IDs resolve, and invalid/unmatched OD fails loud."""
        from engine.assignment import TrafficAssignment, assign_project
        from engine.schema import load_od

        with tempfile.TemporaryDirectory(prefix="dsh-ar14-") as td:
            with mock.patch.dict(os.environ, {"TRANSCAD_WORKDIR": td}):
                net = {
                    "nodes": {"1": [114.0, 22.5], "2": [114.05, 22.5]},
                    "links": [{"id": "L1", "from": "1", "to": "2", "klass": "Arterial", "capacity": 2000, "speed": 60}],
                }
                db_p = os.path.join(td, "n.sqlite")
                with TrafficProject(db_p) as proj:
                    proj.import_bundle(load_network(net))
                    # 1. Bare integer OD triples resolve cleanly via TrafficAssignment.execute
                    g = proj.to_csr_graph()
                    r_bare = TrafficAssignment(g, method="bfw").execute([(1, 2, 500.0)])
                    self.assertAlmostEqual(r_bare["total_flow"], 500.0, places=1)
                    # 2. Completely unmatched OD triples fail loud instead of silent total_flow=0.0
                    with self.assertRaises(ValueError) as ctx_unm:
                        TrafficAssignment(g, method="bfw").execute([(998, 999, 500.0)])
                    self.assertIn("od_zero_matched_demand", str(ctx_unm.exception))

                # 3. from_node / to_node JSON keys work cleanly in tc_project(action="assign")
                od_ok = os.path.join(td, "od_node_keys.json")
                with open(od_ok, "w", encoding="utf-8") as fh:
                    json.dump({"pairs": [{"from_node": 1, "to_node": 2, "trips": 400.0}]}, fh)
                res_ok = modeling.tool_project({"action": "assign", "project": db_p, "od": od_ok, "method": "bfw"})
                self.assertTrue(res_ok["ok"], res_ok)
                self.assertAlmostEqual(res_ok["total_flow"], 400.0, places=1)

                # 4. Unrecognized keys in OD JSON fail loud with ok=False and kind=od_zero_matched_demand
                od_bad = os.path.join(td, "od_bad_keys.json")
                with open(od_bad, "w", encoding="utf-8") as fh:
                    json.dump({"pairs": [{"src_x": 1, "dst_y": 2, "trips": 400.0}]}, fh)
                res_bad = modeling.tool_project({"action": "assign", "project": db_p, "od": od_bad, "method": "bfw"})
                self.assertFalse(res_bad["ok"])
                self.assertEqual(res_bad["kind"], "od_zero_matched_demand")

    def test_ar15_taz_od_parity_and_spatial_crosswalk(self):
        """AR-15: mismatched TAZ vs OD raises explicit zone_id_mismatch warning, and remap_od conserves total trips."""
        from engine.taz import check_taz_od_parity, remap_od_by_overlap

        p = check_taz_od_parity(list(range(1, 23)), list(range(1, 14)))
        self.assertFalse(p["ok"])
        self.assertIn("zone_id_mismatch", p["warning"])

        # Spatial crosswalk: 2 large source rectangles -> 4 quadrant target rectangles
        src_zones = [
            {"id": 1, "ring": [(0.0, 0.0), (1.0, 0.0), (1.0, 2.0), (0.0, 2.0), (0.0, 0.0)]},
            {"id": 2, "ring": [(1.0, 0.0), (2.0, 0.0), (2.0, 2.0), (1.0, 2.0), (1.0, 0.0)]},
        ]
        dst_zones = [
            {"id": 10, "ring": [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0), (0.0, 0.0)]},
            {"id": 11, "ring": [(0.0, 1.0), (1.0, 1.0), (1.0, 2.0), (0.0, 2.0), (0.0, 1.0)]},
            {"id": 20, "ring": [(1.0, 0.0), (2.0, 0.0), (2.0, 1.0), (1.0, 1.0), (1.0, 0.0)]},
            {"id": 21, "ring": [(1.0, 1.0), (2.0, 1.0), (2.0, 2.0), (1.0, 2.0), (1.0, 1.0)]},
        ]
        omx_in = OMXFile(shape=(2, 2))
        omx_in.add_matrix("trips", np.array([[0.0, 1000.0], [600.0, 0.0]]))
        omx_in.add_lookup("zone_id", [1, 2])
        rem = remap_od_by_overlap(src_zones, dst_zones, omx_in)
        self.assertTrue(rem["ok"])
        self.assertEqual(rem["dst_zones"], 4)
        self.assertAlmostEqual(rem["src_total_trips"], 1600.0, places=3)
        self.assertAlmostEqual(rem["dst_total_trips"], 1600.0, places=3)
        self.assertLess(rem["conservation_error"], 1e-4)
        # Each of the 4 cross pairs from left half to right half gets 1000/4 = 250 trips
        mat_out = rem["omx"].get_matrix("trips")
        self.assertAlmostEqual(float(mat_out[0, 2]), 250.0, delta=5.0)

    def test_ar17_topology_connectivity_audit_and_endpoint_snapping(self):
        """AR-17: fragmented gapped links are flagged by audit_topology_connectivity and stitched by snap_bundle_endpoints."""
        from engine.network_builder import audit_topology_connectivity, snap_bundle_endpoints

        gap = 5e-5  # ~5.5m corner gap
        gapped_fc = {
            "type": "FeatureCollection",
            "features": [
                {"type": "Feature", "properties": {"id": "L1", "klass": "Arterial"}, "geometry": {"type": "LineString", "coordinates": [[114.0500, 22.5400], [114.0550 - gap, 22.5400]]}},
                {"type": "Feature", "properties": {"id": "L2", "klass": "Arterial"}, "geometry": {"type": "LineString", "coordinates": [[114.0550, 22.5400 + gap], [114.0550, 22.5450 - gap]]}},
                {"type": "Feature", "properties": {"id": "L3", "klass": "Arterial"}, "geometry": {"type": "LineString", "coordinates": [[114.0550 - gap, 22.5450], [114.0500 + gap, 22.5450]]}},
                {"type": "Feature", "properties": {"id": "L4", "klass": "Arterial"}, "geometry": {"type": "LineString", "coordinates": [[114.0500, 22.5450 - gap], [114.0500, 22.5400 + gap]]}},
            ],
        }
        b = load_network(gapped_fc)
        pre = audit_topology_connectivity(b)
        self.assertEqual(pre["components"], 4)
        self.assertTrue(pre["needs_snapping"])
        snapped, rep = snap_bundle_endpoints(b, snap_m=15.0)
        self.assertEqual(rep["after"]["components"], 1)
        self.assertAlmostEqual(rep["after"]["largest_comp_ratio"], 1.0, places=4)
        self.assertFalse(rep["after"]["needs_snapping"])

    def test_ar16_connector_distinct_nodes_and_external_gateway(self):
        """AR-16: external zones connect directly to nearest perimeter gateway (never >1km into interior Local),
        and internal zones use distinct road nodes instead of collapsing k=2 onto 1 corner vertex."""
        from engine.taz import run_taz

        cbd = os.path.join(REPO_ROOT, "datasets", "taz-od-v1", "cases", "03_shenzhen_cbd_hierarchy")
        with tempfile.TemporaryDirectory(prefix="dsh-ar16-conn-") as td:
            stem = os.path.join(td, "cbd_auto.shp")
            run_taz(
                zones=os.path.join(cbd, "taz_reference.geojson"),
                roads=os.path.join(cbd, "roads.geojson"),
                profile="cbd_high_density",
                scorer=os.path.join(REPO_ROOT, "profiles", "learned_scorers.json"),
                out=stem,
            )
            with open(os.path.join(td, "cbd_auto.json"), encoding="utf-8") as fh:
                state = json.loads(fh.read())
            ext_conns = [c for c in state["connectors_data"] if c.get("is_external")]
            self.assertEqual(len(ext_conns), 4)
            # Every external station attaches to its nearest Arterial portal (~0.62-0.67 km, NOT >1.0 km Local!)
            for ec in ext_conns:
                self.assertLess(ec["len_km"], 0.80, f"external connector {ec} jumped too far inward")
                self.assertNotEqual(ec["link_klass"], "Local")
            # Internal zones with k=2 connectors must not collapse onto identical target coordinates
            by_z = {}
            for c in state["connectors_data"]:
                if not c.get("is_external"):
                    by_z.setdefault(c["zone_id"], []).append((round(c["to"][0], 5), round(c["to"][1], 5)))
            for zid, pts in by_z.items():
                self.assertEqual(len(set(pts)), len(pts), f"zone {zid} collapsed connectors to identical point: {pts}")

    def test_p1_fhwa_validation_and_select_link_odme(self):
        """P1: FHWA validate_link_flows + Select-Link bi-level ODME calibrate perturbed OD back over FHWA >=85% GEH<5."""
        from engine.schema import load_od

        sf_dir = os.path.join(REPO_ROOT, "datasets", "taz-od-v1", "cases", "01_sioux_falls")
        with tempfile.TemporaryDirectory(prefix="dsh-p1-odme-") as td:
            with mock.patch.dict(os.environ, {"TRANSCAD_WORKDIR": td, "TRANSCAD_ALLOWED_READ_DIRS": REPO_ROOT}):
                db_p = os.path.join(td, "sf.sqlite")
                with TrafficProject(db_p) as proj:
                    proj.import_from_network_and_taz(network_path=os.path.join(sf_dir, "roads.geojson"), one_way=True)
                    g = proj.to_csr_graph()
                # Create perturbed prior OD (0.65x..1.35x random bias so before-ODME fails FHWA)
                true_omx = load_od(os.path.join(sf_dir, "od_pairs.json"))
                rng = np.random.default_rng(7)
                T_true = true_omx.get_matrix("trips")
                T_pert = T_true * rng.uniform(0.60, 1.40, size=T_true.shape)
                np.fill_diagonal(T_pert, 0.0)
                prior_omx = OMXFile(shape=T_true.shape)
                prior_omx.add_matrix("trips", T_pert)
                prior_omx.add_lookup("zone_id", true_omx.get_lookup())
                prior_p = os.path.join(td, "prior.omx")
                prior_omx.save(prior_p)

                out_cal = os.path.join(td, "cal.omx")
                res = modeling.tool_project({
                    "action": "odme",
                    "project": db_p,
                    "omx": prior_p,
                    "counts": os.path.join(sf_dir, "reference_ue_flows.csv"),
                    "out": out_cal,
                    "max_outer_iter": 8,
                    "prior_weight": 0.005,
                })
                self.assertTrue(res["ok"], res)
                self.assertTrue(os.path.isfile(out_cal))
                before = res["before_validation"]
                after = res["after_validation"]
                self.assertLess(after["pct_rmse"], before["pct_rmse"] * 0.5, f"ODME did not cut %RMSE: {before} -> {after}")
                self.assertGreaterEqual(after["geh_lt5_pct"], 85.0, f"ODME did not reach FHWA GEH<5>=85%: {after}")
                self.assertGreater(after["r2"], 0.98)

                # Also verify tc_project(action="validate", counts=...) on persisted ODME run
                v_res = modeling.tool_project({
                    "action": "validate",
                    "project": db_p,
                    "counts": os.path.join(sf_dir, "reference_ue_flows.csv"),
                })
                self.assertTrue(v_res["ok"], v_res)
                self.assertTrue(v_res["fhwa_validation"]["fhwa_verdict"]["overall_pass"])

    def test_p1_dual_direction_bandwidth_cartography(self):
        """P1: tc_style_overlay(style='bandwidth') renders non-overlapping dual-direction offset bands + furniture."""
        from server.tools import cartography

        with tempfile.TemporaryDirectory(prefix="dsh-p1-bw-") as td:
            with mock.patch.dict(os.environ, {"TRANSCAD_WORKDIR": td}):
                fc = {
                    "type": "FeatureCollection",
                    "features": [
                        {
                            "type": "Feature",
                            "properties": {"ID": "C1", "KLASS": "Arterial", "CAPACITY": 2000, "FLOW": 2600, "FLOW_AB": 1900, "FLOW_BA": 700, "VC": 1.3},
                            "geometry": {"type": "LineString", "coordinates": [[114.0, 22.5], [114.04, 22.5]]},
                        },
                        {
                            "type": "Feature",
                            "properties": {"ID": "C2", "KLASS": "Collector", "CAPACITY": 1200, "FLOW": 900, "FLOW_AB": 450, "FLOW_BA": 450, "VC": 0.75},
                            "geometry": {"type": "LineString", "coordinates": [[114.0, 22.5], [114.02, 22.52], [114.04, 22.5]]},
                        },
                    ],
                }
                gj = os.path.join(td, "flows.geojson")
                with open(gj, "w", encoding="utf-8") as fh:
                    json.dump(fc, fh)
                png = os.path.join(td, "bw.png")
                res = cartography.tool_style_overlay({
                    "network": gj,
                    "out": png,
                    "style": "bandwidth",
                    "title": "AM Peak Dual-Dir Flow",
                    "width": 900,
                    "height": 600,
                })
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["dual_bands_drawn"], 4)
                self.assertTrue(res["cartographic_furniture"])
                self.assertGreater(res["changed_pixels"], 3000)
                self.assertTrue(os.path.isfile(png))

    def test_p2_multiclass_ue_pce_vot_and_truck_exclusion(self):
        """P2: Multi-Class UE enforces strict truck exclusion on Expressways and couples shared PCE BPR congestion."""
        from engine.assignment import assign_project_multiclass

        net = {
            "nodes": {"1": [114.0, 22.5], "2": [114.04, 22.5], "3": [114.02, 22.515]},
            "links": [
                {"id": "EXP_MAIN", "from": "1", "to": "2", "klass": "Expressway", "lanes": 4, "capacity": 2000.0, "speed": 80.0},
                {"id": "ART_A", "from": "1", "to": "3", "klass": "Arterial", "lanes": 4, "capacity": 1800.0, "speed": 50.0},
                {"id": "ART_B", "from": "3", "to": "2", "klass": "Arterial", "lanes": 4, "capacity": 1800.0, "speed": 50.0},
            ],
        }
        omx = OMXFile(shape=(2, 2))
        omx.add_matrix("Car", np.array([[0.0, 1500.0], [0.0, 0.0]]))
        omx.add_matrix("Truck", np.array([[0.0, 400.0], [0.0, 0.0]]))
        omx.add_lookup("zone_id", [1, 2])
        with TrafficProject(":memory:") as proj:
            proj.import_bundle(load_network(net, one_way=True))
            res = assign_project_multiclass(
                proj,
                omx,
                [
                    {"name": "Car", "core": "Car", "pce": 1.0, "vot": 1.0, "excluded_classes": []},
                    {"name": "Truck", "core": "Truck", "pce": 2.5, "vot": 1.5, "excluded_classes": ["Expressway"]},
                ],
                method="bfw",
                rel_gap_tol=1e-5,
                save_run_name="mc_test",
            )
        self.assertTrue(res["ok"])
        self.assertTrue(res["converged"])
        self.assertTrue(res["multiclass"])
        trk = res["classes"]["Truck"]
        car = res["classes"]["Car"]
        # Strict truck exclusion: 0.0 trucks on Expressway, all 400 trucks (=1000 PCE) on ART_A/ART_B
        self.assertEqual(trk["excluded_links_count"], 1)
        self.assertEqual(trk["excluded_links_flow"], 0.0)
        self.assertNotIn("EXP_MAIN", trk["per_link_veh"])
        self.assertAlmostEqual(trk["per_link_veh"]["ART_A"], 400.0, places=1)
        # Total PCE on EXP_MAIN + ART_A must equal 1500 * 1.0 + 400 * 2.5 = 2500.0
        by_id = {r["link_id"]: r["flow_tot"] for r in res["link_records"]}
        self.assertAlmostEqual(by_id["EXP_MAIN"] + by_id["ART_A"], 2500.0, places=1)
        # Cars must utilize EXP_MAIN heavily while Trucks carry 1000 PCE on Arterial
        self.assertGreater(car["per_link_veh"].get("EXP_MAIN", 0.0), 1000.0)

    def test_p2_static_turn_penalties_and_prohibited_turns(self):
        """P2: selective turn-node expansion enforces prohibited turns (strictly 0 flow) and static turn penalties."""
        from engine.assignment import assign_project

        # Diamond 1 -> 2 -> (short 3 via L_LEFT vs detour 4->3 via L_RIGHT+L_DET)
        net = {
            "nodes": {
                "1": [114.00, 22.50],
                "2": [114.01, 22.50],
                "3": [114.01, 22.51],
                "4": [114.02, 22.50],
            },
            "links": [
                {"id": "L_IN", "from": "1", "to": "2", "klass": "Arterial", "capacity": 3000.0, "speed": 60.0},
                {"id": "L_LEFT", "from": "2", "to": "3", "klass": "Arterial", "capacity": 3000.0, "speed": 60.0},
                {"id": "L_RIGHT", "from": "2", "to": "4", "klass": "Arterial", "capacity": 3000.0, "speed": 60.0},
                {"id": "L_DET", "from": "4", "to": "3", "klass": "Arterial", "capacity": 3000.0, "speed": 60.0},
            ],
        }
        omx = OMXFile(shape=(2, 2))
        omx.add_matrix("trips", np.array([[0.0, 500.0], [0.0, 0.0]]))
        omx.add_lookup("zone_id", [1, 3])
        with TrafficProject(":memory:") as proj:
            proj.import_bundle(load_network(net, one_way=True))
            # 1. Baseline without turn restriction: 100% takes shorter L_LEFT
            r_base = assign_project(proj, omx, method="aon")
            b_map = {r["link_id"]: r["flow_tot"] for r in r_base["link_records"]}
            self.assertAlmostEqual(b_map["L_LEFT"], 500.0, places=1)

            # 2. Prohibited left turn L_IN -> L_LEFT: strictly 0.0 on L_LEFT, 500 on L_RIGHT+L_DET
            r_proh = assign_project(
                proj, omx, method="bfw",
                turns=[{"from_link": "L_IN", "to_link": "L_LEFT", "prohibited": True}],
                save_run_name="proh_turn",
            )
            p_map = {r["link_id"]: r["flow_tot"] for r in r_proh["link_records"]}
            self.assertAlmostEqual(p_map["L_LEFT"], 0.0, places=3)
            self.assertAlmostEqual(p_map["L_RIGHT"], 500.0, places=1)
            self.assertAlmostEqual(p_map["L_DET"], 500.0, places=1)

            # 3. Heavy +300s left-turn penalty (not prohibited): diverts AON traffic onto detour
            r_pen = assign_project(
                proj, omx, method="aon",
                turns=[{"from_link": "L_IN", "to_link": "L_LEFT", "penalty_sec": 300.0}],
            )
            pen_map = {r["link_id"]: r["flow_tot"] for r in r_pen["link_records"]}
            self.assertAlmostEqual(pen_map["L_LEFT"], 0.0, places=3)
            self.assertAlmostEqual(pen_map["L_DET"], 500.0, places=1)

    def test_p2_warm_start_reduces_iterations_on_perturbed_scenario(self):
        """P2: warm_start_run_id initializes BFW from persisted link_flows and cuts iterations on perturbed demand."""
        from engine.assignment import assign_project
        from engine.schema import load_od

        sf_dir = os.path.join(REPO_ROOT, "datasets", "taz-od-v1", "cases", "01_sioux_falls")
        omx = load_od(os.path.join(sf_dir, "od_pairs.json"))
        T_base = omx.get_matrix("trips")
        omx_pert = OMXFile(shape=T_base.shape)
        omx_pert.add_matrix("trips", T_base * 1.03)
        omx_pert.add_lookup("zone_id", omx.get_lookup())
        with TrafficProject(":memory:") as proj:
            proj.import_from_network_and_taz(network_path=os.path.join(sf_dir, "roads.geojson"), one_way=True)
            r0 = assign_project(proj, omx, method="bfw", rel_gap_tol=1e-4, save_run_name="base_sf")
            r_cold = assign_project(proj, omx_pert, method="bfw", rel_gap_tol=1e-4)
            r_warm = assign_project(proj, omx_pert, method="bfw", rel_gap_tol=1e-4, warm_start_run_id=r0["run_id"])
        self.assertTrue(r_warm["converged"])
        self.assertTrue(r_warm["warm_start_used"])
        self.assertLess(r_warm["iterations"], r_cold["iterations"])


if __name__ == "__main__":
    unittest.main()
