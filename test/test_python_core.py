"""Native Python unit tests for modular server architecture & in-process engine (zero Node subprocess)."""
from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import engine  # noqa: E402
import server.server as srv  # noqa: E402
from server.registry import DEFAULT_REGISTRY, invoke_handler_safely, strict_dumps  # noqa: E402
from server.tools import modeling  # noqa: E402


class TestModularServerAndEngine(unittest.TestCase):
    def test_registry_registers_all_53_tools_with_valid_schemas(self):
        from server.tools import matrix as matrix_mod

        self.assertEqual(len(srv.TOOLS), 53)
        self.assertNotIn("tc_run_macro", srv.TOOL_INDEX, "tc_run_macro retired (broken under STA/RunMacro)")
        with tempfile.TemporaryDirectory(prefix="dsh-dyn-wk-") as dyn_wk:
            with mock.patch.dict(os.environ, {"TRANSCAD_WORKDIR": dyn_wk}):
                tpls = matrix_mod._matrix_templates()
                self.assertEqual(os.path.normcase(os.path.dirname(tpls[0])), os.path.normcase(dyn_wk))
        names = [t["name"] for t in srv.TOOLS]
        self.assertEqual(len(names), len(set(names)))
        for t in srv.TOOLS:
            self.assertTrue(t["name"].startswith("tc_"))
            self.assertTrue(callable(t["handler"]))
            self.assertEqual(t["inputSchema"].get("type"), "object")
        self.assertEqual(len(srv.DISCOVERY_TOOLS), 4)
        hits = DEFAULT_REGISTRY.search("模型库")
        self.assertTrue(any(h["name"] == "tc_project" for h in hits["tools"]))

    def test_safe_handler_blocks_stdout_pollution_and_traps_system_exit(self):
        out_buf = io.StringIO()
        err_buf = io.StringIO()

        def noisy(_args):
            print("NOISY_PRINT_MUST_NOT_HIT_STDOUT")
            return {"ok": True, "score": float("inf")}

        def exiting(_args):
            raise SystemExit("invalid cli option")

        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            ok1, res1 = invoke_handler_safely(noisy, {})
            ok2, res2 = invoke_handler_safely(exiting, {})

        self.assertEqual(out_buf.getvalue(), "")
        self.assertIn("NOISY_PRINT_MUST_NOT_HIT_STDOUT", err_buf.getvalue())
        self.assertTrue(ok1)
        self.assertEqual(strict_dumps(res1), '{"ok": true, "score": null}')
        self.assertFalse(ok2)
        self.assertEqual(res2["kind"], "system_exit")
        self.assertIn("invalid cli option", res2["message"])

    def test_single_source_of_truth_features_shared_by_fit_and_taz(self):
        import scripts.fit_plugin_params as fitter
        from engine import features, taz

        self.assertIs(fitter.EDGE_FEATURE_NAMES, features.EDGE_FEATURE_NAMES)
        self.assertIs(fitter.NODE_FEATURE_NAMES, features.NODE_FEATURE_NAMES)
        self.assertIs(fitter.predict_logistic_prob, features.predict_logistic_prob)
        self.assertIs(taz.extract_edge_feature, features.extract_edge_feature)
        self.assertIs(taz.load_profile, features.load_profile)

    def test_in_process_modeling_tools_never_spawn_subprocesses(self):
        cdir = os.path.join(REPO_ROOT, "datasets", "taz-od-v1", "cases", "03_shenzhen_cbd_hierarchy")
        with tempfile.TemporaryDirectory(prefix="dsh-py-unit-") as td:
            taz_shp = os.path.join(td, "cbd.shp")
            taz_json = os.path.join(td, "cbd.json")
            ue_json = os.path.join(td, "cbd_ue.json")
            omx_path = os.path.join(td, "cbd.omx")
            db_path = os.path.join(td, "cbd.sqlite")

            with mock.patch.dict(os.environ, {"TRANSCAD_WORKDIR": td, "TRANSCAD_ALLOWED_READ_DIRS": cdir}):
                with mock.patch.object(
                    modeling, "_run_py_script", side_effect=AssertionError("subprocess should not be called!")
                ):
                    r_taz = modeling.tool_make_taz({
                        "from_roads": os.path.join(cdir, "roads.geojson"),
                        "profile": "cbd_high_density",
                        "scorer": "profiles/learned_scorers.json",
                        "out": taz_shp,
                    })
                    self.assertTrue(r_taz["ok"])
                    self.assertGreaterEqual(r_taz["zones"], 9)

                    r_omx = modeling.tool_project({
                        "action": "export_omx",
                        "od": os.path.join(cdir, "od_pairs.json"),
                        "omx": omx_path,
                        "matrix_name": "trips",
                    })
                    self.assertTrue(r_omx["ok"])

                    r_ue = modeling.tool_analysis({
                        "network": os.path.join(cdir, "roads.geojson"),
                        "taz": taz_json,
                        "od": omx_path,
                        "profile": "cbd_high_density",
                        "method": "bfw",
                        "save_project": db_path,
                        "out": ue_json,
                    })
                    self.assertTrue(r_ue["ok"])
                    self.assertEqual(r_ue["ue"]["algorithm"], "bfw")
                    self.assertTrue(r_ue["ue"]["converged"])
                    self.assertTrue(r_ue["project_saved"]["topology"]["ok"])

                    r_val = modeling.tool_project({"action": "validate", "project": db_path})
                    self.assertTrue(r_val["ok"])

    def test_training_serving_feature_parity(self):
        import numpy as np
        from engine import features, schema, taz

        cdir = os.path.join(REPO_ROOT, "datasets", "taz-od-v1", "cases", "03_shenzhen_cbd_hierarchy")
        roads_p = os.path.join(cdir, "roads.geojson")
        bundle = schema.load_network(roads_p)
        X_bundle, link_ids = features.featurize_edges(bundle)
        self.assertEqual(X_bundle.shape, (78, len(features.EDGE_FEATURE_NAMES)))

        # Compute exact same features via engine.taz inference path & assert element-wise parity
        roads = taz.load_roads(roads_p)
        deg = taz._road_vertex_degrees(roads)
        all_x = [p[0] for rd in roads for p in rd["pts"]]
        all_y = [p[1] for rd in roads for p in rd["pts"]]
        min_x, max_x = min(all_x), max(all_x)
        min_y, max_y = min(all_y), max(all_y)
        span_x, span_y = max(max_x - min_x, 1e-9), max(max_y - min_y, 1e-9)
        taz_rows = []
        for rd in roads:
            pts = rd["pts"]
            u_key = (round(pts[0][0], 6), round(pts[0][1], 6))
            v_key = (round(pts[-1][0], 6), round(pts[-1][1], 6))
            mx, my = 0.5 * (pts[0][0] + pts[-1][0]), 0.5 * (pts[0][1] + pts[-1][1])
            dist_ratio = min((mx - min_x) / span_x, (max_x - mx) / span_x, (my - min_y) / span_y, (max_y - my) / span_y)
            taz_rows.append(features.extract_edge_feature(
                rd.get("klass"), rd.get("lanes"), rd.get("speed"), rd.get("capacity"),
                schema._polyline_length_m(pts) / 1000.0, float(deg.get(u_key, 2)), float(deg.get(v_key, 2)), dist_ratio,
            ))
        X_taz = np.asarray(taz_rows, dtype=np.float64)
        self.assertTrue(np.allclose(X_bundle, X_taz, atol=1e-9), f"max diff={np.max(np.abs(X_bundle - X_taz))}")

        # Verify scorer predictions match between batch numpy and scalar inference
        scorer = features.load_scorer("profiles/learned_scorers.json")
        edge_model = scorer["edge_boundary_classifier"]
        probs_batch = features.predict_logistic_prob(X_bundle, edge_model, expected_features=features.EDGE_FEATURE_NAMES)
        probs_scalar = np.array([
            features.score_logistic_vec(row, edge_model, expected_features=features.EDGE_FEATURE_NAMES)
            for row in X_bundle
        ])
        self.assertTrue(np.allclose(probs_batch, probs_scalar, atol=1e-12))

    def test_model_feature_contract_rejects_skew(self):
        import copy
        import numpy as np
        from engine import features

        scorer = features.load_scorer("profiles/learned_scorers.json")
        good_model = scorer["edge_boundary_classifier"]
        self.assertEqual(good_model["feature_schema_version"], features.FEATURE_SCHEMA_VERSION)
        self.assertTrue(good_model["feature_checksum"])

        vec = [3.0, 4.0, 50.0, 2800.0, 1.5, 4.0, 4.0, 0.2]
        p = features.score_logistic_vec(vec, good_model, expected_features=features.EDGE_FEATURE_NAMES)
        self.assertGreaterEqual(p, 0.0)

        # 1. Swapped feature_names order must be rejected
        bad_order = copy.deepcopy(good_model)
        bad_order["feature_names"] = list(reversed(good_model["feature_names"]))
        with self.assertRaisesRegex(ValueError, "FEATURE_SCHEMA_MISMATCH"):
            features.score_logistic_vec(vec, bad_order, expected_features=features.EDGE_FEATURE_NAMES)

        # 2. Tampered checksum must be rejected
        bad_ck = copy.deepcopy(good_model)
        bad_ck["feature_checksum"] = "0000000000000000"
        with self.assertRaisesRegex(ValueError, "FEATURE_SCHEMA_MISMATCH"):
            features.predict_logistic_prob(np.array([vec]), bad_ck, expected_features=features.EDGE_FEATURE_NAMES)

        # 3. Dropped feature column must be rejected
        with self.assertRaisesRegex(ValueError, "FEATURE_SCHEMA_MISMATCH"):
            features.score_logistic_vec(vec[:-1], good_model, expected_features=features.EDGE_FEATURE_NAMES)

    def test_canonical_road_class_parity_across_4_subsystems(self):
        import sqlite3
        from engine import features, pipeline, project, schema

        bpr_tbl = pipeline.DEFAULT_BPR_BY_CLASS
        cases = [
            ("Expressway", schema.RoadClass.EXPRESSWAY, 4.0, "expressway", True),
            ("快速路", schema.RoadClass.EXPRESSWAY, 4.0, "expressway", True),
            ("高速公路", schema.RoadClass.EXPRESSWAY, 4.0, "expressway", True),
            ("Arterial", schema.RoadClass.ARTERIAL, 3.0, "arterial", False),
            ("主干道", schema.RoadClass.ARTERIAL, 3.0, "arterial", False),
            ("Bridge", schema.RoadClass.BRIDGE, 3.0, "bridge", False),
            ("Collector", schema.RoadClass.COLLECTOR, 2.0, "collector", False),
            ("次干道", schema.RoadClass.COLLECTOR, 2.0, "collector", False),
            ("Local", schema.RoadClass.LOCAL, 1.0, "local", False),
            ("支路", schema.RoadClass.LOCAL, 1.0, "local", False),
        ]
        with project.TrafficProject(":memory:") as proj:
            proj.upsert_node(1, 114.20, 22.70)
            proj.upsert_node(2, 114.21, 22.70)
            proj.upsert_link("BASE", 1, 2, klass="Collector", capacity=1400, speed_kmh=35)
            proj.upsert_zone(1, 114.205, 22.705, zone_type="internal")
            for raw, exp_rc, exp_rank, exp_bpr, expect_sql_block in cases:
                self.assertEqual(schema.normalize_road_class(raw), exp_rc)
                self.assertEqual(features.klass_rank(raw), exp_rank)
                bpr_key, _, _ = pipeline.resolve_bpr_for_class(raw, bpr_tbl)
                self.assertEqual(bpr_key, exp_bpr)
                if expect_sql_block:
                    with self.assertRaises(sqlite3.IntegrityError):
                        proj.add_connector(1, 1, target_klass=raw)
                else:
                    cid = proj.add_connector(1, 1, target_klass=raw)
                    self.assertGreater(cid, 0)

    def test_gmns_and_sqlite_unified_contract_roundtrip(self):
        from engine import pipeline, project, schema

        cdir = os.path.join(REPO_ROOT, "datasets", "taz-od-v1", "cases", "01_sioux_falls")
        b_geo = schema.load_network(os.path.join(cdir, "roads.geojson"), one_way=True)
        self.assertTrue(schema.validate_bundle(b_geo)["ok"])
        with tempfile.TemporaryDirectory(prefix="dsh-gmns-rt-") as td:
            gmns_dir = os.path.join(td, "gmns_sf")
            schema.export_gmns(b_geo, gmns_dir)
            b_gmns = schema.load_network(gmns_dir)
            self.assertEqual(len(b_gmns.links), 76)
            self.assertEqual(len(b_gmns.nodes), 24)

            db_path = os.path.join(td, "sf_from_gmns.sqlite")
            with project.TrafficProject(db_path) as proj:
                imp = proj.import_bundle(b_gmns)
                self.assertEqual(imp["links"], 76)
                self.assertTrue(proj.validate_topology()["ok"])

            # Run BFW assignment directly from GMNS directory and from SQLite project
            r_gmns = pipeline.run_analysis(
                network=gmns_dir,
                od=os.path.join(cdir, "od_pairs.json"),
                one_way=True,
                method="bfw",
                rel_gap=1e-3,
                out=os.path.join(td, "ue_gmns.json"),
            )
            r_sql = pipeline.run_analysis(
                network=db_path,
                od=os.path.join(cdir, "od_pairs.json"),
                one_way=True,
                method="bfw",
                rel_gap=1e-3,
                out=os.path.join(td, "ue_sql.json"),
            )
            self.assertTrue(r_gmns["ue"]["converged"])
            self.assertTrue(r_sql["ue"]["converged"])
            self.assertAlmostEqual(r_gmns["total_flow"], r_sql["total_flow"], delta=1.0)

    def test_p1_network_hygiene_and_four_step_pipeline(self):
        from engine import build_clean_network, open_omx
        from engine.schema import LinkRecord, NetworkBundle, NodeRecord, RoadClass

        # Planar split + bridge protection + dangling stub pruning + micro-cluster consolidation
        nodes = {
            1: NodeRecord(1, 114.200, 22.710),
            2: NodeRecord(2, 114.220, 22.710),
            3: NodeRecord(3, 114.210, 22.700),
            4: NodeRecord(4, 114.210, 22.720),
            5: NodeRecord(5, 114.215, 22.700),
            6: NodeRecord(6, 114.215, 22.720),
            7: NodeRecord(7, 114.20008, 22.710),
            8: NodeRecord(8, 114.22010, 22.710),
            9: NodeRecord(9, 114.230, 22.710),
        }
        links = [
            LinkRecord("EW", 1, 2, [[114.200, 22.710], [114.220, 22.710]], RoadClass.ARTERIAL, "Arterial", 0, 0.0, 0.0, 2000.0),
            LinkRecord("NS", 3, 4, [[114.210, 22.700], [114.210, 22.720]], RoadClass.ARTERIAL, "Arterial", 4, 50.0, 2800.0, 2200.0),
            LinkRecord("BR", 5, 6, [[114.215, 22.700], [114.215, 22.720]], RoadClass.BRIDGE, "Bridge", 4, 45.0, 2400.0, 2200.0),
            LinkRecord("STUB", 1, 7, [[114.200, 22.710], [114.20008, 22.710]], RoadClass.LOCAL, "Local", 2, 25.0, 900.0, 8.2),
            LinkRecord("MICRO", 2, 8, [[114.220, 22.710], [114.22010, 22.710]], RoadClass.ARTERIAL, "Arterial", 4, 50.0, 2800.0, 10.2),
            LinkRecord("EAST", 8, 9, [[114.22010, 22.710], [114.230, 22.710]], RoadClass.ARTERIAL, "Arterial", 4, 50.0, 2800.0, 1000.0),
        ]
        cleaned, rep = build_clean_network(
            NetworkBundle(nodes=nodes, links=links, explicit_topology=True),
            profile="cbd_high_density",
            consolidate_radius_m=20.0,
        )
        self.assertEqual(rep["intersections"]["intersections_created"], 1)
        self.assertEqual(rep["intersections"]["protected_crossings"], 1)
        self.assertEqual(rep["stubs_pruned"], 1)
        self.assertEqual(rep["consolidation"]["clusters_merged"], 1)
        self.assertTrue(any(lk.link_id == "BR" for lk in cleaned.links))

        # End-to-end 4-step pipeline via tc_project(action='four_step')
        cdir = os.path.join(REPO_ROOT, "datasets", "taz-od-v1", "cases", "03_shenzhen_cbd_hierarchy")
        with tempfile.TemporaryDirectory(prefix="dsh-p1-4step-") as td:
            with mock.patch.dict(os.environ, {"TRANSCAD_WORKDIR": td, "TRANSCAD_ALLOWED_READ_DIRS": cdir}):
                taz_shp = os.path.join(td, "cbd.shp")
                r_taz = modeling.tool_make_taz({
                    "from_roads": os.path.join(cdir, "roads.geojson"),
                    "profile": "cbd_high_density",
                    "scorer": "profiles/learned_scorers.json",
                    "out": taz_shp,
                })
                self.assertTrue(r_taz["ok"])
                omx_p = os.path.join(td, "four_step.omx")
                db_p = os.path.join(td, "four_step.sqlite")
                fs_res = modeling.tool_project({
                    "action": "four_step",
                    "network": os.path.join(cdir, "roads.geojson"),
                    "taz": os.path.join(td, "cbd.json"),
                    "project": db_p,
                    "omx": omx_p,
                    "profile": "cbd_high_density",
                    "method": "bfw",
                })
                self.assertTrue(fs_res["ok"])
                self.assertTrue(fs_res["gravity"]["ok"])
                self.assertTrue(fs_res["assignment"]["converged"])
                omx = open_omx(omx_p)
                self.assertEqual(set(omx.list_matrices()), {"trips", "skim_time", "skim_congested"})

    def test_p0_com_sta_sandbox_safe_mode_and_async_jobs(self):
        import threading
        import time
        from server.context import resolve_path, strict_workdir_enabled
        from server.driver.com import COMStaExecutor
        from server.registry import classify_tool_tier, safe_mode_enabled

        # 1. Dedicated STA worker thread affinity
        sta = COMStaExecutor()
        t1 = sta.submit(threading.get_ident)
        t2 = sta.submit(threading.get_ident)
        self.assertEqual(t1, t2)
        self.assertNotEqual(t1, threading.get_ident())

        # 2. Secure-by-default strict workspace sandbox + read-only allowlist vs write blocking + opt-out
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("TRANSCAD_")}
        with tempfile.TemporaryDirectory(prefix="dsh-sb-") as td, tempfile.TemporaryDirectory(prefix="dsh-ro-") as ro_dir:
            with mock.patch.dict(os.environ, clean_env, clear=True):
                self.assertTrue(strict_workdir_enabled())
                ok_sb, res_sb = invoke_handler_safely(
                    lambda _a: resolve_path(os.path.join(os.path.dirname(td), "escape.json"), workdir=td),
                    {},
                )
                self.assertFalse(ok_sb)
                self.assertEqual(res_sb["kind"], "sandbox_violation")

            with mock.patch.dict(os.environ, {**clean_env, "TRANSCAD_WORKDIR": td, "TRANSCAD_ALLOWED_READ_DIRS": ro_dir}, clear=True):
                # Read inside ALLOWED_READ_DIRS succeeds
                ok_r, _ = invoke_handler_safely(lambda _a: resolve_path(os.path.join(ro_dir, "in.json"), kind="in"), {})
                self.assertTrue(ok_r)
                # Write/mutate inside ALLOWED_READ_DIRS is blocked
                for wkind in ("out", "rw"):
                    ok_w, res_w = invoke_handler_safely(
                        lambda _a, k=wkind: resolve_path(os.path.join(ro_dir, "mut.json"), kind=k),
                        {},
                    )
                    self.assertFalse(ok_w)
                    self.assertEqual(res_w["kind"], "sandbox_violation")

            # Explicit opt-out unlocks outside paths
            with mock.patch.dict(os.environ, {**clean_env, "TRANSCAD_ALLOW_OUTSIDE_WORKDIR": "1"}, clear=True):
                self.assertFalse(strict_workdir_enabled())
                ok_opt, _ = invoke_handler_safely(
                    lambda _a: resolve_path(os.path.join(os.path.dirname(td), "ok.json"), workdir=td),
                    {},
                )
                self.assertTrue(ok_opt)

        # 3. Secure-by-default safe mode blocks raw_exec unless explicitly opted out
        with mock.patch.dict(os.environ, clean_env, clear=True):
            self.assertTrue(safe_mode_enabled())
            self.assertEqual(classify_tool_tier("tc_call"), "raw_exec")
            ok_raw, res_raw = invoke_handler_safely(lambda _a: {"ok": True}, {}, tool_name="tc_call")
            self.assertFalse(ok_raw)
            self.assertEqual(res_raw["kind"], "blocked_by_safe_mode")
            ok_cmp, _ = invoke_handler_safely(lambda _a: {"ok": True}, {}, tool_name="tc_project")
            self.assertTrue(ok_cmp)

        with mock.patch.dict(os.environ, {**clean_env, "TRANSCAD_ALLOW_RAW_EXEC": "1"}, clear=True):
            self.assertFalse(safe_mode_enabled())
            ok_raw2, _ = invoke_handler_safely(lambda _a: {"ok": True}, {}, tool_name="tc_call")
            self.assertTrue(ok_raw2)

        # 4. Async JobManager via tc_project(action='dta', async_mode=True) -> job_status
        sf_dir = os.path.join(REPO_ROOT, "datasets", "taz-od-v1", "cases", "01_sioux_falls")
        with tempfile.TemporaryDirectory(prefix="dsh-async-") as td:
            with mock.patch.dict(os.environ, {"TRANSCAD_WORKDIR": td, "TRANSCAD_ALLOWED_READ_DIRS": sf_dir}):
                db_p = os.path.join(td, "sf.sqlite")
                modeling.tool_project({
                    "action": "build",
                    "project": db_p,
                    "network": os.path.join(sf_dir, "roads.geojson"),
                    "one_way": True,
                })
                sub = modeling.tool_project({
                    "action": "dta",
                    "project": db_p,
                    "od": os.path.join(sf_dir, "od_pairs.json"),
                    "period_factors": [0.75, 1.25],
                    "async_mode": True,
                })
                self.assertTrue(sub["ok"] and sub["async"])
                st = None
                for _ in range(100):
                    st = modeling.tool_project({"action": "job_status", "job_id": sub["job_id"]})
                    if st["status"] in ("completed", "failed"):
                        break
                    time.sleep(0.05)
                self.assertEqual(st["status"], "completed")
                self.assertTrue(st["result"]["ok"])
                self.assertEqual(st["result"]["periods"], 2)

    def test_p2_quasi_dta_select_link_and_path4gmns_adapter(self):
        from engine import load_network, load_od, run_path4gmns_optional

        sf_dir = os.path.join(REPO_ROOT, "datasets", "taz-od-v1", "cases", "01_sioux_falls")
        with tempfile.TemporaryDirectory(prefix="dsh-p2-") as td:
            with mock.patch.dict(os.environ, {"TRANSCAD_WORKDIR": td, "TRANSCAD_ALLOWED_READ_DIRS": sf_dir}):
                db_p = os.path.join(td, "sf.sqlite")
                modeling.tool_project({
                    "action": "build",
                    "project": db_p,
                    "network": os.path.join(sf_dir, "roads.geojson"),
                    "one_way": True,
                })
                dta = modeling.tool_project({
                    "action": "dta",
                    "project": db_p,
                    "od": os.path.join(sf_dir, "od_pairs.json"),
                    "period_factors": [0.7, 1.2, 1.35, 0.75],
                })
                self.assertTrue(dta["ok"])
                self.assertEqual(dta["periods"], 4)
                self.assertGreater(dta["max_residual_queue_veh"], 0.0)

                top_lid = dta["dynamic_bottlenecks"][0]["link_id"]
                sl = modeling.tool_project({
                    "action": "select_link",
                    "project": db_p,
                    "od": os.path.join(sf_dir, "od_pairs.json"),
                    "target_links": [top_lid],
                })
                self.assertTrue(sl["ok"])
                self.assertGreater(sl["total_selected_trips"], 0.0)
                self.assertGreater(sl["selected_od_count"], 0)

                # Optional Path4GMNS adapter exports GMNS cleanly even when path4gmns is absent
                p4 = run_path4gmns_optional(
                    load_network(os.path.join(sf_dir, "roads.geojson"), one_way=True),
                    load_od(os.path.join(sf_dir, "od_pairs.json")),
                    work_dir=os.path.join(td, "p4g"),
                )
                self.assertTrue(os.path.isfile(p4["gmns_exported"]["demand_csv"]))
                self.assertTrue(os.path.isfile(p4["gmns_exported"]["link_csv"]))

    def test_p0c_ssot_metadata_sync_detects_and_repairs_drift(self):
        import pathlib
        import shutil
        import scripts.sync_metadata as sm

        # 1. Real repo must pass with zero errors
        errs, _, ssot = sm.check_metadata(pathlib.Path(REPO_ROOT), write=False)
        self.assertEqual(errs, [], f"unexpected repo SSOT drift: {errs}")
        self.assertEqual(ssot["mcp"]["full_tools"], 53)
        self.assertGreaterEqual(ssot["macros"]["count"], 20)
        self.assertEqual(ssot["coverage"]["actual_total"], 93)

        # 2. Simulated drift in isolated copy must be detected, and write=True repairs marker + counts
        with tempfile.TemporaryDirectory(prefix="dsh-ssot-") as td:
            root = pathlib.Path(td)
            for rel in (
                "LICENSE",
                "package.json",
                "pyproject.toml",
                ".antigravity-plugin/plugin.json",
                ".codex-plugin/plugin.json",
                "server/context.py",
                "gisdk/tc_lib.rsc",
                "docs/coverage.json",
                "docs/COVERAGE.md",
                "docs/STATUS.md",
                "docs/方法与陷阱.md",
                "README.md",
            ):
                dst = root / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(pathlib.Path(REPO_ROOT) / rel, dst)

            # Inject marker drift into README.md and count drift into coverage.json
            readme_p = root / "README.md"
            actual_bytes_token = f"{ssot['mcp']['full_bytes']:,} B"
            readme_p.write_text(
                readme_p.read_text(encoding="utf-8").replace(actual_bytes_token, "47,129 B"),
                encoding="utf-8",
            )
            cov_p = root / "docs" / "coverage.json"
            cov_p.write_text(
                cov_p.read_text(encoding="utf-8").replace('"total": 93', '"total": 92'),
                encoding="utf-8",
            )

            drifted_errs, _, _ = sm.check_metadata(root, write=False)
            self.assertTrue(any("DOC_DRIFT" in e for e in drifted_errs), drifted_errs)
            self.assertTrue(any("STALE_DOC_TOKEN" in e for e in drifted_errs), drifted_errs)
            self.assertTrue(any("COVERAGE_COUNT_DRIFT" in e for e in drifted_errs), drifted_errs)

            # Repair via write=True
            _, updated, _ = sm.check_metadata(root, write=True)
            self.assertIn("README.md", updated)
            self.assertIn("docs/coverage.json", updated)
            repaired_errs, _, _ = sm.check_metadata(root, write=False)
            self.assertEqual(repaired_errs, [], f"expected clean after --write: {repaired_errs}")

            # Also verify version mismatch across manifests is caught
            ctx_p = root / "server" / "context.py"
            ctx_p.write_text(
                ctx_p.read_text(encoding="utf-8").replace('VERSION = "0.31.1"', 'VERSION = "0.0.0"'),
                encoding="utf-8",
            )
            ver_errs, _, _ = sm.check_metadata(root, write=False)
            self.assertTrue(any("VERSION_MISMATCH" in e for e in ver_errs), ver_errs)


if __name__ == "__main__":
    unittest.main()
