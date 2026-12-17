"""Headless CI Fake COM / TransCAD.AutomationServer contract test suite (P1-A, issue #7).

Borrowed from xlwings / comtypes headless COM abstraction patterns:
- Injects a stateful `FakeAutomationServer` into `server.driver.com.Driver` via `connector`
  without requiring Windows COM registry entries, `pywin32`, or a running `tcw.exe`.
- Verifies real STA thread affinity, transient RPC reconnect (`-2147418111`), `.lok` lock detection,
  `GisdkError` classification, GISDK parameter contracts, sandbox enforcement, and end-to-end
  `tc_project` (`import_dbd`, `import_mtx`, `export_mtx`) bridges.
"""
from __future__ import annotations

import csv
import os
import struct
import sys
import tempfile
import threading
import unittest
from typing import Any
from unittest import mock

import numpy as np

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from engine.omx import OMXFile, open_omx  # noqa: E402
from engine.project import TrafficProject  # noqa: E402
from server.driver import com as com_mod  # noqa: E402
from server.driver import ui as ui_mod  # noqa: E402
from server.driver.com import DRIVER, Driver, GisdkError, check_lock_files  # noqa: E402
from server.driver.helpers import OPENED_PATHS  # noqa: E402
from server.registry import invoke_handler_safely  # noqa: E402
from server.tools import map_layers, matrix, modeling, plan  # noqa: E402


def _write_malformed_tc6_polyline_shp(shp_path: str, polylines: list[list[tuple[float, float]]]) -> None:
    """Write a TransCAD 6.0 ExportShapefile quirk file: header shape_type=5 (Polygon), records=3 (PolyLine), no .dbf."""
    all_x = [p[0] for line in polylines for p in line]
    all_y = [p[1] for line in polylines for p in line]
    xmin, xmax = min(all_x), max(all_x)
    ymin, ymax = min(all_y), max(all_y)

    records_blob = bytearray()
    shx_records = bytearray()
    offset_words = 50
    for idx, pts in enumerate(polylines, start=1):
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        body = bytearray()
        body.extend(struct.pack("<i", 3))  # Record type 3 = PolyLine (even though header says 5!)
        body.extend(struct.pack("<4d", min(xs), min(ys), max(xs), max(ys)))
        body.extend(struct.pack("<ii", 1, len(pts)))  # numParts=1, numPoints=len(pts)
        body.extend(struct.pack("<i", 0))  # parts[0] = 0
        for x, y in pts:
            body.extend(struct.pack("<2d", x, y))
        content_words = len(body) // 2
        records_blob.extend(struct.pack(">ii", idx, content_words))
        records_blob.extend(body)
        shx_records.extend(struct.pack(">ii", offset_words, content_words))
        offset_words += 4 + content_words

    def _hdr(total_words: int) -> bytes:
        h = bytearray(100)
        struct.pack_into(">i", h, 0, 9994)
        struct.pack_into(">i", h, 24, total_words)
        struct.pack_into("<ii", h, 28, 1000, 5)  # TransCAD 6.0 quirk: shape_type=5 in header!
        struct.pack_into("<4d", h, 36, xmin, ymin, xmax, ymax)
        return bytes(h)

    os.makedirs(os.path.dirname(os.path.abspath(shp_path)) or ".", exist_ok=True)
    with open(shp_path, "wb") as fh:
        fh.write(_hdr(50 + len(records_blob) // 2))
        fh.write(records_blob)
    shx_path = os.path.splitext(shp_path)[0] + ".shx"
    with open(shx_path, "wb") as fh:
        fh.write(_hdr(50 + len(shx_records) // 2))
        fh.write(shx_records)


def _write_fake_des(des_path: str, *, layer_name: str = "Roads", primary_table: str = "Line") -> None:
    """Create a minimal TransCAD .des descriptor carrying table names at offsets 1140 and 1659."""
    buf = bytearray(2048)
    buf[1140 : 1140 + len(layer_name)] = layer_name.encode("ascii")
    buf[1659 : 1659 + len(primary_table)] = primary_table.encode("ascii")
    with open(des_path, "wb") as fh:
        fh.write(buf)


class FakeAutomationServer:
    """Stateful headless simulation of `TransCAD.AutomationServer` for CI contract testing."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, tuple[Any, ...]]] = []
        self.thread_ids: list[int] = []
        self.maps: dict[str, list[str]] = {}
        self.open_views: dict[str, str] = {}
        self.search_path: str = ""
        self.units: str = "Miles"
        # Virtual matrix store: normpath(mtx) -> {"ids": [str], "cores": {name: {(r,c): float}}}
        self.matrices: dict[str, dict[str, Any]] = {}
        # Virtual FFB attribute rows keyed by normpath(bin)
        self.ffb_tables: dict[str, tuple[list[str], list[list[Any]]]] = {}
        # Virtual polylines exported by tc_export_shp keyed by layer name (or default)
        self.layer_polylines: dict[str, list[list[tuple[float, float]]]] = {}
        # Optional fault injection
        self.transient_failures_left: int = 0
        self.duplicate_layer_once_on_map: str | None = None
        self.inject_ffb_garbage: bool = False

    def _norm(self, p: str) -> str:
        return os.path.normcase(os.path.abspath(str(p)))

    def _maybe_transient_error(self) -> None:
        if self.transient_failures_left > 0:
            self.transient_failures_left -= 1
            raise RuntimeError(
                -2147418111,
                "Call was rejected by callee.",
                (0, "TransCAD", "Call was rejected by callee.", None, 0, -2147418111),
            )

    def Function(self, name: str, *args: Any) -> Any:
        self.thread_ids.append(threading.get_ident())
        self.calls.append(("Function", name, args))
        self._maybe_transient_error()

        if name == "GetProgram":
            return ("C:\\Program Files (x86)\\TransCAD 6.0\\tcw.exe", "TransCAD", "Full", 6030, 6.0, 1, 32)
        if name == "SetSearchPath":
            self.search_path = str(args[0])
            return None
        if name == "SetMapUnits":
            self.units = str(args[0])
            return None
        if name == "GetMapNames":
            return tuple(self.maps.keys())
        if name == "GetLayerNames":
            layers: list[str] = []
            for ls in self.maps.values():
                layers.extend(ls)
            return tuple(layers)
        if name == "OpenMap":
            if len(args) != 2:
                raise RuntimeError(-2147352567, "exc", (0, "", "Wrong number of arguments. Expected 2, found %d." % len(args)))
            path, opt = args
            if not str(path).lower().endswith(".map"):
                raise RuntimeError(-2147352567, "exc", (0, "", "OpenMap returned an error. (0)"))
            if opt is not None:
                raise RuntimeError(-2147352567, "exc", (0, "", "Parameter 2 has wrong type"))
            stem = os.path.splitext(os.path.basename(str(path)))[0]
            mname = stem
            suffix = 2
            while mname in self.maps:
                mname = f"{stem}:{suffix}"
                suffix += 1
            self.maps[mname] = ["Basemap"]
            return mname
        if name == "CloseMap":
            mname = str(args[0])
            self.maps.pop(mname, None)
            return None
        if name == "GetMapLayers":
            mname = str(args[0])
            if mname not in self.maps:
                raise RuntimeError(-2147352567, "exc", (0, "", f"Cannot find map {mname}"))
            return (tuple(self.maps[mname]), None, None)
        if name == "AddLayer":
            if len(args) != 5:
                raise RuntimeError(-2147352567, "exc", (0, "", "Wrong number of arguments. Expected 4 to 5, found %d." % len(args)))
            mname, req_layer, geo_file, table_name, redraw = args
            if redraw is not None:
                raise RuntimeError(-2147352567, "exc", (0, "", "Parameter 5 has wrong type to function AddLayer."))
            if not str(geo_file).lower().endswith(".dbd"):
                ext = os.path.splitext(str(geo_file))[1]
                raise RuntimeError(-2147352567, "exc", (0, "", f"Unknown type: {ext}."))
            if self.duplicate_layer_once_on_map and str(mname) == self.duplicate_layer_once_on_map:
                self.duplicate_layer_once_on_map = None
                raise RuntimeError(-2147352567, "exc", (0, "", "Duplicate layer."))
            if str(table_name) not in ("Line", "Roads", "Highway"):
                raise RuntimeError(-2147352567, "exc", (0, "", "AddLayer returned an error. (1)"))
            self.maps.setdefault(str(mname), []).append(str(req_layer))
            return str(req_layer)
        if name == "DropLayer":
            mname, lname = str(args[0]), str(args[1])
            if mname in self.maps and lname in self.maps[mname]:
                self.maps[mname].remove(lname)
            return None
        if name == "GetRecordCount":
            lname = str(args[0])
            return len(self.layer_polylines.get(lname, self.layer_polylines.get("__default__", [(0, 0)])))
        if name == "OpenTable":
            if len(args) != 3:
                raise RuntimeError(-2147352567, "exc", (0, "", "Wrong number of arguments. Expected 3, found %d." % len(args)))
            vname, kind, spec = args
            if kind != "FFB" or not isinstance(spec, tuple) or len(spec) != 2 or spec[1] is not None:
                raise RuntimeError(-2147352567, "exc", (0, "", "Invalid table specification array."))
            src_bin = str(spec[0])
            if not os.path.exists(src_bin):
                raise RuntimeError(-2147352567, "exc", (0, "", f"File was not found: {src_bin}"))
            self.open_views[str(vname)] = src_bin
            return str(vname)
        if name == "ExportView":
            view_spec, fmt, out_csv, fields, opts = args
            vname = str(view_spec).rstrip("|")
            if fmt != "CSV" or vname not in self.open_views:
                raise RuntimeError(-2147352567, "exc", (0, "", "ExportView returned an error. (1)"))
            src_key = self._norm(self.open_views[vname])
            header, rows = self.ffb_tables.get(
                src_key,
                (
                    ["ID", "FROMNODE", "TONODE", "CLASS", "LANES", "SPEED", "CAPACITY", "LENGTH"],
                    [[1, 1, 2, "Arterial", 4, 50, 2400, 1100.0]],
                ),
            )
            if self.inject_ffb_garbage:
                rows = [[r[0], *r[1:-1], 9.99e18] for r in rows]
            with open(str(out_csv), "w", encoding="gbk", newline="") as fh:
                w = csv.writer(fh)
                w.writerow(header)
                w.writerows(rows)
            return None
        if name == "CloseView":
            self.open_views.pop(str(args[0]), None)
            return None
        if name == "FakeArityProbe":
            raise RuntimeError(-2147352567, "exc", (0, "", "Wrong number of arguments. Expected 4 to 5, found 0."))
        if name == "FakeLockedCall":
            raise RuntimeError(-2147352567, "exc", (0, "", "The file test.dbd is already in use."))
        if name == "FakeNamedArgCall":
            raise RuntimeError(-2147352567, "exc", (0, "", "Required argument 'Type' is missing."))
        raise RuntimeError(-2147352567, "exc", (0, "", f"Function undefined: {name}"))

    def Macro(self, name: str, ui_database: str, *args: Any) -> Any:
        self.thread_ids.append(threading.get_ident())
        self.calls.append(("Macro", name, (ui_database, *args)))
        self._maybe_transient_error()

        if name == "tc_ping":
            return "pong"
        if name == "tc_export_shp":
            layer, out_shp = str(args[0]), str(args[1])
            polys = self.layer_polylines.get(layer) or self.layer_polylines.get("__default__")
            if not polys:
                return (0, "empty")
            _write_malformed_tc6_polyline_shp(out_shp, polys)
            return (1, out_shp)
        if name == "tc_matrix_from_csv":
            csv_path, out_mtx, core_names = str(args[0]), str(args[1]), list(args[2])
            rows_seen: list[str] = []
            cols_seen: list[str] = []
            cores_data: dict[str, dict[tuple[str, str], float]] = {c: {} for c in core_names}
            with open(csv_path, "r", encoding="ascii") as fh:
                reader = csv.DictReader(fh)
                for rec in reader:
                    r_id = str(rec["FromZone"])
                    c_id = str(rec["ToZone"])
                    if r_id not in rows_seen:
                        rows_seen.append(r_id)
                    if c_id not in cols_seen:
                        cols_seen.append(c_id)
                    for c in core_names:
                        cores_data[c][(r_id, c_id)] = float(rec[c])
            self.matrices[self._norm(out_mtx)] = {"ids": rows_seen, "cores": cores_data}
            with open(out_mtx, "wb") as fh:
                fh.write(b"FAKE_MTX_CMFV_v6030\x00" + str(len(rows_seen)).encode("ascii"))
            return (1, tuple(rows_seen), tuple(cols_seen), tuple(core_names))
        if name == "tc_matrix_fill":
            out_mtx, ids, values = str(args[0]), [str(x) for x in args[1]], [float(v) for v in args[2]]
            n = len(ids)
            grid: dict[tuple[str, str], float] = {}
            for i, rid in enumerate(ids):
                for j, cid in enumerate(ids):
                    grid[(rid, cid)] = values[i * n + j]
            self.matrices[self._norm(out_mtx)] = {"ids": ids, "cores": {"Trips": grid}}
            return (1, len(values))
        if name == "tc_matrix_meta":
            mtx_path = str(args[0])
            entry = self.matrices.get(self._norm(mtx_path))
            if not entry:
                return (0, "unknown matrix")
            ids = tuple(entry["ids"])
            cores = tuple(entry["cores"].keys())
            return (1, ids, ids, cores)
        if name in ("tc_matrix_rows", "tc_matrix_rows_core"):
            if name == "tc_matrix_rows_core":
                mtx_path, core, r_ids, c_ids = str(args[0]), str(args[1]), [str(x) for x in args[2]], [str(x) for x in args[3]]
            else:
                mtx_path, r_ids, c_ids = str(args[0]), [str(x) for x in args[1]], [str(x) for x in args[2]]
                core = ""
            entry = self.matrices.get(self._norm(mtx_path))
            if not entry:
                return (0, "missing matrix")
            core_key = core if core else next(iter(entry["cores"].keys()))
            if core_key not in entry["cores"]:
                return (0, f"missing core {core_key}")
            grid = entry["cores"][core_key]
            out_rows = [[grid.get((r, c), 0.0) for c in c_ids] for r in r_ids]
            return (1, out_rows, core_key)
        if name == "tc_matrix_write":
            mtx_path, row, col, val = str(args[0]), str(args[1]), str(args[2]), float(args[3])
            entry = self.matrices.get(self._norm(mtx_path))
            if not entry or row not in entry["ids"] or col not in entry["ids"]:
                return (0, "bad id")
            core_key = next(iter(entry["cores"].keys()))
            prev = entry["cores"][core_key].get((row, col), 0.0)
            entry["cores"][core_key][(row, col)] = val
            return (1, prev, val)
        if name == "tc_matrix_cell":
            mtx_path, row, col = str(args[0]), str(args[1]), str(args[2])
            entry = self.matrices.get(self._norm(mtx_path))
            if not entry or row not in entry["ids"] or col not in entry["ids"]:
                return (0, "bad id")
            core_key = next(iter(entry["cores"].keys()))
            return (1, entry["cores"][core_key].get((row, col), 0.0))
        raise RuntimeError(-2147352567, "exc", (0, "", f"Couldn't find macro {name}"))


class TestHeadlessComBridgeMock(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeAutomationServer()
        self._orig_maps = list(DRIVER.maps)
        self._orig_opened = dict(OPENED_PATHS)
        self._orig_search = DRIVER.search_path
        self._orig_watchdog = DRIVER._watchdog_starter
        DRIVER.set_watchdog_starter(None)
        DRIVER.reset()
        OPENED_PATHS.clear()

    def tearDown(self) -> None:
        DRIVER.set_connector(None)
        DRIVER.set_watchdog_starter(self._orig_watchdog)
        DRIVER.reset()
        DRIVER.maps = self._orig_maps
        DRIVER.search_path = self._orig_search
        OPENED_PATHS.clear()
        OPENED_PATHS.update(self._orig_opened)

    def test_driver_sta_affinity_transient_rpc_retry_lok_and_error_classification(self):
        fake = FakeAutomationServer()
        fake.transient_failures_left = 1
        drv = Driver(use_sta_thread=True, connector=lambda _prog_id: fake)

        # Must succeed even when pywin32 (`win32`) is completely absent (Linux/headless CI)
        with mock.patch.object(com_mod, "win32", None), mock.patch.object(com_mod, "pythoncom", None):
            prog = drv.program()
            self.assertEqual(prog["build"], 6030)
            self.assertEqual(drv.reconnects, 1, "transient -2147418111 should trigger exactly 1 automatic reconnect")
            self.assertTrue(drv.sta_active)

            # Macro path also retries on transient RPC error
            fake.transient_failures_left = 1
            pong = drv.macro("tc_ping", "fake_ui.dbd")
            self.assertEqual(pong, "pong")
            self.assertEqual(drv.reconnects, 2)

            # Every COM call executed on the same dedicated STA worker thread (never main thread)
            main_tid = threading.get_ident()
            self.assertGreaterEqual(len(fake.thread_ids), 4)
            self.assertEqual(len(set(fake.thread_ids)), 1)
            self.assertNotEqual(fake.thread_ids[0], main_tid)

            # Signature parsing + GisdkError classification
            sig = drv.signature("FakeArityProbe")
            self.assertTrue(sig["exists"])
            self.assertEqual((sig["min"], sig["max"]), (4, 5))
            self.assertEqual(sig["kind"], "wrong_arity")

            sig_undef = drv.signature("NoSuchFunction")
            self.assertFalse(sig_undef["exists"])
            self.assertEqual(sig_undef["kind"], "undefined_function")

            sig_named = drv.signature("FakeNamedArgCall")
            self.assertEqual(sig_named["kind"], "missing_required_argument")

            with self.assertRaises(GisdkError) as ctx_lock:
                drv.call("FakeLockedCall")
            self.assertEqual(ctx_lock.exception.kind, "file_locked")

        # Custom hint override on GisdkError (regression for AR-05)
        custom_err = GisdkError("ExportShapefile", "bad ext", kind_override="unsupported_file_type", hint="custom shp hint")
        self.assertEqual(custom_err.hint, "custom shp hint")
        self.assertEqual(custom_err.as_dict()["hint"], "custom shp hint")

        # .lok lock file detection
        with tempfile.TemporaryDirectory(prefix="dsh-lok-") as td:
            dbd = os.path.join(td, "roads.dbd")
            open(dbd, "wb").close()
            self.assertFalse(check_lock_files(dbd)["locked"])
            open(os.path.join(td, "roads.lok"), "wb").close()
            self.assertTrue(check_lock_files(dbd)["locked"])

    def test_open_map_add_layer_export_shapefile_and_ffb_table_contracts_plus_sandbox(self):
        with tempfile.TemporaryDirectory(prefix="dsh-com-wk-") as wk, tempfile.TemporaryDirectory(prefix="dsh-com-ro-") as ro:
            base_map = os.path.join(wk, "base.map")
            dbd_path = os.path.join(wk, "roads.dbd")
            des_path = os.path.join(wk, "roads.des")
            bin_path = os.path.join(wk, "roads.bin")
            lok_path = os.path.join(wk, "roads.lok")
            for p in (base_map, dbd_path, bin_path, lok_path):
                open(p, "wb").close()
            _write_fake_des(des_path, layer_name="Longgang Roads", primary_table="Line")
            self.fake.layer_polylines["RoadsLayer"] = [
                [(114.20, 22.70), (114.21, 22.70)],
                [(114.21, 22.70), (114.22, 22.71)],
            ]
            self.fake.ffb_tables[self.fake._norm(bin_path)] = (
                ["ID", "FROMNODE", "TONODE", "CLASS", "LANES", "SPEED", "CAPACITY", "LENGTH"],
                [
                    [1, 1, 2, "Arterial", 4, 50, 2400, 1100.0],
                    [2, 2, 3, "Collector", 2, 35, 1200, 1200.0],
                ],
            )
            fake_ui_db = os.path.join(wk, "tc_lib.dbd")
            open(fake_ui_db, "wb").close()

            clean_env = {k: v for k, v in os.environ.items() if not k.startswith("TRANSCAD_")}
            env = {**clean_env, "TRANSCAD_WORKDIR": wk, "TRANSCAD_ALLOWED_READ_DIRS": ro}

            with (
                DRIVER.use_connector(lambda _pid: self.fake),
                mock.patch.object(com_mod, "win32", None),
                mock.patch.object(map_layers, "ensure_macro_db", return_value=fake_ui_db),
                mock.patch.object(matrix, "ensure_macro_db", return_value=fake_ui_db),
                mock.patch.object(matrix, "start_watchdog", lambda: None),
                mock.patch.dict(os.environ, env, clear=True),
            ):
                # 1. tc_open_map rejects non-.map, opens .map, then reuses
                bad_open = map_layers.tool_open_map({"path": dbd_path})
                self.assertFalse(bad_open["ok"])
                self.assertEqual(bad_open["kind"], "unsupported_file_type")

                om1 = map_layers.tool_open_map({"path": base_map})
                self.assertTrue(om1["ok"])
                self.assertFalse(om1["reused"])
                om2 = map_layers.tool_open_map({"path": base_map})
                self.assertTrue(om2["ok"] and om2["reused"])

                # 2. tc_add_layer resolves 'Line' from .des, enforces 5-arg AddLayer(..., None), reports .lok
                al = map_layers.tool_add_layer({"map": om1["map"], "layer": "RoadsLayer", "file": dbd_path})
                self.assertTrue(al["ok"], al)
                self.assertEqual(al["layer_in_file"], "Line")
                self.assertTrue(al["locked"])
                add_calls = [c for c in self.fake.calls if c[1] == "AddLayer"]
                self.assertEqual(len(add_calls), 1)
                self.assertEqual(add_calls[0][2], (om1["map"], "RoadsLayer", dbd_path, "Line", None))

                # 3. tc_export_shapefile writes .shp + .shx and verifies shapes; bad ext gives GisdkError (AR-05)
                out_shp = os.path.join(wk, "exported.shp")
                exp = map_layers.tool_export_shapefile({"layer": "RoadsLayer", "path": out_shp})
                self.assertTrue(exp["ok"], exp)
                self.assertEqual(exp["shapes"], 2)
                self.assertEqual(exp["shape_type"], 5)
                self.assertFalse(exp["attributes_written"])

                ok_bad_ext, err_bad_ext = invoke_handler_safely(
                    map_layers.tool_export_shapefile,
                    {"layer": "RoadsLayer", "path": os.path.join(wk, "bad.geojson")},
                    tool_name="tc_export_shapefile",
                    gisdk_error_cls=GisdkError,
                    fail_fn=map_layers.fail,
                )
                self.assertFalse(ok_bad_ext)
                self.assertEqual(err_bad_ext["kind"], "unsupported_file_type")
                self.assertIn("TransCAD appends .shp", err_bad_ext["hint"])

                # Sandbox must reject writing .shp into read-only allowlist
                ok_ro_shp, err_ro_shp = invoke_handler_safely(
                    map_layers.tool_export_shapefile,
                    {"layer": "RoadsLayer", "path": os.path.join(ro, "escape.shp")},
                    tool_name="tc_export_shapefile",
                    gisdk_error_cls=GisdkError,
                    fail_fn=map_layers.fail,
                )
                self.assertFalse(ok_ro_shp)
                self.assertEqual(err_ro_shp["kind"], "sandbox_violation")

                # 4. tc_export_table(kind="ffb") calls OpenTable("FFB") -> ExportView("CSV") -> CloseView
                out_csv = os.path.join(wk, "attrs.csv")
                ffb = matrix.tool_export_table({"kind": "ffb", "source": dbd_path, "path": out_csv})
                self.assertTrue(ffb["ok"], ffb)
                self.assertEqual(ffb["rows_written"], 2)
                self.assertTrue(ffb["integrity"]["data_integrity_ok"])
                ot_calls = [c for c in self.fake.calls if c[1] == "OpenTable"]
                self.assertEqual(ot_calls[-1][2], ("DSH_FFB_Export", "FFB", (bin_path, None)))
                cv_calls = [c for c in self.fake.calls if c[1] == "CloseView"]
                self.assertEqual(cv_calls[-1][2], ("DSH_FFB_Export",))

                # Garbage (>1e15) corruption must fail integrity check
                self.fake.inject_ffb_garbage = True
                ffb_bad = matrix.tool_export_table({"kind": "ffb", "source": dbd_path, "path": os.path.join(wk, "bad.csv")})
                self.assertFalse(ffb_bad["ok"])
                self.assertGreater(ffb_bad["integrity"]["garbage_hits"], 0)
                self.fake.inject_ffb_garbage = False

    def test_matrix_create_and_set_contracts_dynamic_vs_template_and_sandbox(self):
        with tempfile.TemporaryDirectory(prefix="dsh-mtx-wk-") as wk, tempfile.TemporaryDirectory(prefix="dsh-mtx-ro-") as ro:
            fake_ui_db = os.path.join(wk, "tc_lib.dbd")
            open(fake_ui_db, "wb").close()
            tpl_mtx = os.path.join(ro, "ASSIGN.MTX")
            with open(tpl_mtx, "wb") as fh:
                fh.write(b"TEMPLATE_MTX")

            clean_env = {k: v for k, v in os.environ.items() if not k.startswith("TRANSCAD_")}
            env = {**clean_env, "TRANSCAD_WORKDIR": wk, "TRANSCAD_ALLOWED_READ_DIRS": ro}

            with (
                DRIVER.use_connector(lambda _pid: self.fake),
                mock.patch.object(com_mod, "win32", None),
                mock.patch.object(matrix, "ensure_macro_db", return_value=fake_ui_db),
                mock.patch.object(matrix, "start_watchdog", lambda: None),
                mock.patch.dict(os.environ, env, clear=True),
            ):
                # 1. Dynamic CreateMatrixFromView path (arbitrary non-contiguous zone IDs)
                dyn_mtx = os.path.join(wk, "dynamic.mtx")
                cr_dyn = matrix.tool_matrix_create({
                    "ids": ["10", "20", "105"],
                    "core": "Car",
                    "values": [0, 12.5, 4.0, 8.0, 0, 6.5, 3.0, 9.0, 0],
                    "out": dyn_mtx,
                })
                self.assertTrue(cr_dyn["ok"], cr_dyn)
                self.assertEqual(cr_dyn["method"], "CreateMatrixFromView")
                self.assertEqual(cr_dyn["ids"], ["10", "20", "105"])
                self.assertEqual(cr_dyn["cores"], ["Car"])
                self.assertTrue(cr_dyn["readback_ok"])
                self.assertEqual(cr_dyn["readback"], [[0.0, 12.5], [8.0, 0.0]])

                # 2. Explicit template copy + tc_matrix_fill path
                tpl_out = os.path.join(wk, "from_tpl.mtx")
                cr_tpl = matrix.tool_matrix_create({
                    "ids": ["1", "2"],
                    "template": tpl_mtx,
                    "values": [0, 50, 25, 0],
                    "out": tpl_out,
                })
                self.assertTrue(cr_tpl["ok"], cr_tpl)
                self.assertEqual(cr_tpl["method"], "template_fill")
                self.assertEqual(cr_tpl["cells_written"], 4)
                self.assertTrue(cr_tpl["readback_ok"])
                self.assertEqual(cr_tpl["readback"], [[0.0, 50.0], [25.0, 0.0]])

                # 3. tc_matrix_set writes a cell inside WORKDIR and blocks mutating template in ALLOWED_READ_DIRS
                st = matrix.tool_matrix_set({"path": dyn_mtx, "row": "10", "column": "105", "value": 99.5})
                self.assertTrue(st["ok"], st)
                self.assertEqual(st["previous"], 4.0)
                self.assertEqual(st["now"], 99.5)

                ok_ro, err_ro = invoke_handler_safely(
                    matrix.tool_matrix_set,
                    {"path": tpl_mtx, "row": "1", "column": "2", "value": 1.0},
                    tool_name="tc_matrix_set",
                    gisdk_error_cls=GisdkError,
                    fail_fn=matrix.fail,
                )
                self.assertFalse(ok_ro)
                self.assertEqual(err_ro["kind"], "sandbox_violation")

    def test_project_import_dbd_e2e_with_malformed_shp_ffb_merge_and_duplicate_layer_retry(self):
        with tempfile.TemporaryDirectory(prefix="dsh-dbd-wk-") as wk:
            base_map = os.path.join(wk, "neutral.map")
            dbd_path = os.path.join(wk, "Roads.dbd")
            des_path = os.path.join(wk, "Roads.des")
            bin_path = os.path.join(wk, "Roads.bin")
            fake_ui_db = os.path.join(wk, "tc_lib.dbd")
            for p in (base_map, dbd_path, bin_path, fake_ui_db):
                open(p, "wb").close()
            _write_fake_des(des_path, layer_name="Roads", primary_table="Line")

            # Small-value local planar coordinates (0..3.4 km) with real LENGTH=1100m/1200m in FFB
            self.fake.layer_polylines["__default__"] = [
                [(0.0, 0.0), (1.1, 0.0)],
                [(1.1, 0.0), (2.3, 0.0)],
            ]
            self.fake.ffb_tables[self.fake._norm(bin_path)] = (
                ["ID", "FROMNODE", "TONODE", "CLASS", "LANES", "SPEED", "CAPACITY", "LENGTH"],
                [
                    [101, 1, 2, "Arterial", 4, 50, 2400, 1100.0],
                    [102, 2, 3, "Arterial", 4, 50, 2400, 1200.0],
                ],
            )
            # Pre-open an existing map that triggers "Duplicate layer." on first AddLayer -> forces neutral base_map fallback
            self.fake.maps["ExistingMap"] = ["AlreadyHasRoads"]
            self.fake.duplicate_layer_once_on_map = "ExistingMap"

            clean_env = {k: v for k, v in os.environ.items() if not k.startswith("TRANSCAD_")}
            env = {**clean_env, "TRANSCAD_WORKDIR": wk}
            proj_db = os.path.join(wk, "imported.sqlite")

            with (
                DRIVER.use_connector(lambda _pid: self.fake),
                mock.patch.object(com_mod, "win32", None),
                mock.patch.object(map_layers, "ensure_macro_db", return_value=fake_ui_db),
                mock.patch.object(matrix, "ensure_macro_db", return_value=fake_ui_db),
                mock.patch.dict(os.environ, env, clear=True),
            ):
                res = modeling.tool_project({
                    "action": "import_dbd",
                    "dbd": dbd_path,
                    "base_map": base_map,
                    "project": proj_db,
                })
                self.assertTrue(res["ok"], res)
                self.assertTrue(res["attributes_merged_from_ffb"])
                self.assertIn("CAPACITY", res["ffb_columns"])
                self.assertIn("local_planar_attr_m", res["length_sources"])
                self.assertEqual(res["links"], 2)
                self.assertEqual(res["nodes"], 3)
                self.assertTrue(res["topology"]["ok"])
                # Temporary neutral base map must be closed in finally
                self.assertNotIn("neutral", self.fake.maps)
                self.assertIn("ExistingMap", self.fake.maps)

                with TrafficProject(proj_db) as proj:
                    rows = proj.conn.execute("SELECT link_id, length_m, capacity FROM links ORDER BY link_id").fetchall()
                    lengths = sorted(float(r["length_m"]) for r in rows)
                    self.assertEqual(lengths, [1100.0, 1200.0])

    def test_project_export_mtx_and_import_mtx_multicore_arbitrary_ids_and_template_roundtrip(self):
        with tempfile.TemporaryDirectory(prefix="dsh-omx-mtx-") as wk:
            fake_ui_db = os.path.join(wk, "tc_lib.dbd")
            open(fake_ui_db, "wb").close()
            tpl_mtx = os.path.join(wk, "tpl.mtx")
            with open(tpl_mtx, "wb") as fh:
                fh.write(b"TPL")

            # Build multi-core OMX with arbitrary non-contiguous zone IDs [10, 20, 105, 999]
            omx_src = os.path.join(wk, "src.omx")
            car = np.array([
                [0.0, 15.5, 4.0, 1.25],
                [12.0, 0.0, 9.5, 3.0],
                [5.0, 7.25, 0.0, 8.0],
                [2.0, 4.5, 6.0, 0.0],
            ])
            truck = np.array([
                [0.0, 2.0, 0.5, 0.25],
                [1.5, 0.0, 1.0, 0.5],
                [0.5, 1.25, 0.0, 2.0],
                [0.25, 0.75, 1.0, 0.0],
            ])
            omx = OMXFile(shape=(4, 4))
            omx.add_matrix("Car", car)
            omx.add_matrix("Truck", truck)
            omx.add_lookup("zone_id", [10, 20, 105, 999])
            omx.save(omx_src)

            mtx_dyn = os.path.join(wk, "arb_multicore.mtx")
            omx_back = os.path.join(wk, "roundtrip.omx")
            mtx_tpl = os.path.join(wk, "tpl_out.mtx")

            clean_env = {k: v for k, v in os.environ.items() if not k.startswith("TRANSCAD_")}
            env = {**clean_env, "TRANSCAD_WORKDIR": wk}

            with (
                DRIVER.use_connector(lambda _pid: self.fake),
                mock.patch.object(com_mod, "win32", None),
                mock.patch.object(matrix, "ensure_macro_db", return_value=fake_ui_db),
                mock.patch.object(plan, "ensure_macro_db", return_value=fake_ui_db),
                mock.patch.object(matrix, "start_watchdog", lambda: None),
                mock.patch.dict(os.environ, env, clear=True),
            ):
                # 1. export_mtx(core="all") via CreateMatrixFromView
                exp_dyn = modeling.tool_project({
                    "action": "export_mtx",
                    "omx": omx_src,
                    "mtx": mtx_dyn,
                    "core": "all",
                })
                self.assertTrue(exp_dyn["ok"], exp_dyn)
                self.assertEqual(exp_dyn["method"], "CreateMatrixFromView")
                self.assertEqual(exp_dyn["cores"], ["Car", "Truck"])
                self.assertEqual(exp_dyn["zones"], 4)
                self.assertTrue(exp_dyn["readback_ok"])

                # 2. import_mtx(core="all") with zero zone args -> auto-discovers IDs & cores via tc_matrix_meta
                imp_dyn = modeling.tool_project({
                    "action": "import_mtx",
                    "mtx": mtx_dyn,
                    "omx": omx_back,
                    "core": "all",
                })
                self.assertTrue(imp_dyn["ok"], imp_dyn)
                self.assertEqual(imp_dyn["imported_cores"], ["Car", "Truck"])
                reloaded = open_omx(omx_back)
                self.assertEqual(reloaded.get_lookup(), [10, 20, 105, 999])
                self.assertTrue(np.allclose(reloaded.get_matrix("Car"), car, atol=1e-6))
                self.assertTrue(np.allclose(reloaded.get_matrix("Truck"), truck, atol=1e-6))

                # 3. export_mtx with explicit template -> template_fill path
                exp_tpl = modeling.tool_project({
                    "action": "export_mtx",
                    "omx": omx_src,
                    "mtx": mtx_tpl,
                    "matrix_name": "Car",
                    "template": tpl_mtx,
                })
                self.assertTrue(exp_tpl["ok"], exp_tpl)
                self.assertEqual(exp_tpl["method"], "template_fill")
                self.assertTrue(exp_tpl["readback_ok"])

    def test_ui_helpers_degrade_safely_without_win32_ctypes(self):
        with mock.patch.object(ui_mod, "_HAS_WIN32_CTYPES", False):
            self.assertEqual(ui_mod.sweep_dialogs(), [])
            self.assertEqual(ui_mod._transcad_windows(), [])

    def test_ar08_ui_cache_persists_outside_workdir_and_reuses_content_hash(self):
        """AR-08: compiled GISDK UI .dbd must live outside ephemeral WORKDIR,
        reuse content-addressed files without deleting older live .dbd caches,
        and expose fresh paths after rebuild_macro_db()."""
        with tempfile.TemporaryDirectory() as wk, tempfile.TemporaryDirectory() as cache_dir:
            clean_env = {k: v for k, v in os.environ.items() if not k.startswith("TRANSCAD_")}
            env_default = {**clean_env, "TRANSCAD_WORKDIR": wk}
            with mock.patch.dict(os.environ, env_default, clear=True):
                default_cache = plan._ui_cache_dir()
                self.assertFalse(
                    os.path.commonpath([os.path.abspath(wk), os.path.abspath(default_cache)]) == os.path.abspath(wk),
                    f"UI cache must not sit inside ephemeral WORKDIR: {default_cache}",
                )

            # Seed an older compiled UI db (simulating a DB already loaded by tcw.exe)
            old_db = os.path.join(cache_dir, "tclib00000001.dbd")
            with open(old_db, "wb") as fh:
                fh.write(b"old-live-db")

            compile_calls: list[list[str]] = []

            def fake_run(cmd, cwd=None, stdout=None, stderr=None, timeout=None):
                compile_calls.append(list(cmd))
                name = cmd[2]
                out_dbd = os.path.join(cwd, name + ".dbd")
                with open(out_dbd, "wb") as fh:
                    fh.write(b"compiled-ui-db")
                if stdout is not None:
                    stdout.write("Compilation succeeded.\n")
                return mock.Mock(returncode=0)

            env_iso = {**clean_env, "TRANSCAD_WORKDIR": wk, "TRANSCAD_UI_CACHE_DIR": cache_dir}
            with (
                mock.patch.dict(os.environ, env_iso, clear=True),
                mock.patch.object(plan, "rscc_path", return_value="rscc.exe"),
                mock.patch.object(plan.subprocess, "run", side_effect=fake_run),
            ):
                # First call compiles once into content-addressed tclib<8hex>.dbd
                db1 = plan.ensure_macro_db()
                self.assertEqual(len(compile_calls), 1)
                self.assertTrue(os.path.isfile(db1))
                self.assertTrue(os.path.isfile(old_db), "must never delete older tclib*.dbd while tcw.exe may cache it")

                # Second call & tc_macro_build reuse the identical hash DB with zero recompilation
                db2 = plan.ensure_macro_db()
                res_cached = plan.tool_macro_build({})
                self.assertEqual(db1, db2)
                self.assertTrue(res_cached["ok"] and res_cached.get("cached") is True)
                self.assertEqual(res_cached["ui_database"], db1)
                self.assertEqual(len(compile_calls), 1)

                # rebuild_macro_db() forces a new non-colliding path and preserves both previous DBs
                db3 = plan.rebuild_macro_db()
                self.assertNotEqual(db3, db1)
                self.assertTrue(os.path.isfile(db3))
                self.assertTrue(os.path.isfile(db1))
                self.assertTrue(os.path.isfile(old_db))
                self.assertEqual(len(compile_calls), 2)


if __name__ == "__main__":
    unittest.main()
