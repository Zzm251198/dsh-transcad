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


if __name__ == "__main__":
    unittest.main()
