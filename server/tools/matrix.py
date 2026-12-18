"""TransCAD matrix (.mtx) operations and FFB/CSV table export tools."""


from __future__ import annotations

import glob
import os
import re
import shutil
import struct
import time
from typing import Any

from server.context import get_workdir, resolve_path
from server.driver.com import DRIVER, GisdkError
from server.driver.helpers import _jsonable, _require, fail
from server.driver.ui import DIALOG_LOCK, DIALOG_LOG, start_watchdog
from server.registry import A, DEFAULT_REGISTRY, N, O, S
from server.tools.plan import ensure_macro_db, rebuild_macro_db


def _matrix_templates() -> list[str]:
    """Locate shipped ASSIGN.MTX templates dynamically without hardcoding a user profile."""
    candidates: list[str] = [os.path.join(get_workdir(), "ASSIGN.MTX")]
    home = os.path.expanduser("~")
    docs_caliper = os.path.join(home, "Documents", "Caliper")
    if os.path.isdir(docs_caliper):
        candidates.extend(sorted(glob.glob(os.path.join(docs_caliper, "**", "ASSIGN.MTX"), recursive=True)))
    exe = (DRIVER.program() or {}).get("executable") if DRIVER.connected else None
    if exe:
        prog_dir = os.path.dirname(str(exe))
        candidates.extend([
            os.path.join(prog_dir, "Tutorial", "ASSIGN.MTX"),
            os.path.join(prog_dir, "ASSIGN.MTX"),
        ])
    seen: list[str] = []
    for p in candidates:
        norm = os.path.normpath(p)
        if norm not in seen:
            seen.append(norm)
    return seen


def _verify_csv_integrity(csv_path: str) -> dict[str, Any]:
    """Validate exported FFB CSV has real rows and no >1e15 alignment garbage."""
    import csv as _csv

    if not os.path.exists(csv_path) or os.path.getsize(csv_path) == 0:
        return {"data_integrity_ok": False, "rows": 0, "columns": 0, "garbage_hits": 0}
    with open(csv_path, "r", encoding="utf-8-sig", errors="replace") as fh:
        reader = _csv.reader(fh)
        header = next(reader, [])
        rows = [r for r in reader if any(cell.strip() for cell in r)]
    garbage_hits = 0
    for row in rows[:50]:
        for cell in row:
            try:
                if abs(float(cell)) > 1e15:
                    garbage_hits += 1
            except ValueError:
                pass
    return {
        "data_integrity_ok": len(rows) > 0 and garbage_hits == 0,
        "rows": len(rows),
        "columns": len(header),
        "header": header,
        "garbage_hits": garbage_hits,
    }


def _run_matrix_macro(name: str, *call_args: Any) -> Any:
    """Invoke a GISDK matrix macro, auto-rebuilding the UI database once if the macro is newly added."""
    try:
        return DRIVER.macro(name, ensure_macro_db(), *call_args)
    except GisdkError as exc:
        if "couldn't find macro" not in exc.message.lower():
            raise
        db = rebuild_macro_db()
        return DRIVER.macro(name, db, *call_args)


def _create_matrix_from_csv_dynamic(
    out_mtx: str,
    ids: list[str],
    core_matrices: dict[str, list[float]],
) -> dict[str, Any]:
    """Create a brand-new multi-core .mtx with arbitrary zone IDs via OpenTable('CSV') + CreateMatrixFromView."""
    import csv as _csv

    n = len(ids)
    # TransCAD CSV field names should be concise ASCII tokens
    core_names = [re.sub(r"[^A-Za-z0-9_]+", "_", str(c)).strip("_") or f"Core{i+1}" for i, c in enumerate(core_matrices)]
    tmp_csv = os.path.splitext(out_mtx)[0] + ".__cmfv_src.csv"
    os.makedirs(os.path.dirname(os.path.abspath(out_mtx)) or ".", exist_ok=True)
    if os.path.exists(out_mtx):
        try:
            os.remove(out_mtx)
        except OSError:
            pass
    try:
        with open(tmp_csv, "w", encoding="ascii", errors="replace", newline="") as fh:
            w = _csv.writer(fh)
            w.writerow(["FromZone", "ToZone", *core_names])
            val_lists = list(core_matrices.values())
            for i in range(n):
                oz = ids[i]
                base = i * n
                for j in range(n):
                    dz = ids[j]
                    idx = base + j
                    row_vals = [vals[idx] if idx < len(vals) else 0.0 for vals in val_lists]
                    w.writerow([oz, dz, *row_vals])
        start_watchdog()
        before = len(DIALOG_LOG)
        res = _run_matrix_macro("tc_matrix_from_csv", os.path.abspath(tmp_csv), os.path.abspath(out_mtx), core_names)
        with DIALOG_LOCK:
            dialogs = DIALOG_LOG[before:]
        ok = bool(
            not dialogs
            and isinstance(res, (list, tuple))
            and len(res) >= 4
            and res[0] == 1
            and os.path.exists(out_mtx)
            and os.path.getsize(out_mtx) > 0
        )
        return {
            "ok": ok,
            "method": "CreateMatrixFromView",
            "matrix": os.path.abspath(out_mtx),
            "ids": list(res[1]) if (ok and isinstance(res[1], (list, tuple))) else ids,
            "cores": list(res[3]) if (ok and isinstance(res[3], (list, tuple))) else core_names,
            "cells_written": n * n * len(core_names),
            "engine": _jsonable(res),
            "dialogs": dialogs or None,
        }
    finally:
        for stale in (tmp_csv, os.path.splitext(tmp_csv)[0] + ".dcc"):
            if os.path.exists(stale):
                try:
                    os.remove(stale)
                except OSError:
                    pass


@DEFAULT_REGISTRY.tool(
    'tc_matrix_create',
    "Create a TransCAD matrix (.mtx) with arbitrary zone IDs and core names via CreateMatrixFromView (no template ID ceiling), or copy-and-fill an explicit template .mtx when `template` is passed.",
    {
            "type": "object",
            "properties": {
                "ids": {"type": "array", "items": {"type": "string"},
                        "description": "matrix zone ids, e.g. [\"10\",\"20\",\"105\"] (arbitrary IDs supported dynamically)"},
                "out": S("output .mtx path; default matrix/matrix.mtx"),
                "core": S("core name for single-core dynamic matrix creation; default 'Trips'"),
                "template": S("optional existing .mtx to copy instead of dynamic CreateMatrixFromView"),
                "values": {"type": "array", "items": {"type": "number"},
                           "description": "row-major n*n numbers; omitted means every cell gets fill"},
                "fill": N("value for every cell when values is omitted; default 0"),
            },
            "required": ["ids"],
            "additionalProperties": False,
        },
)
def tool_matrix_create(args: dict[str, Any]) -> dict[str, Any]:
    """Create a TransCAD .mtx dynamically via CreateMatrixFromView (arbitrary IDs) or via explicit template."""
    ids = [str(v) for v in (args.get("ids") or [])]
    if not ids:
        raise GisdkError("tc_matrix_create",
                         'give ids, for example ["1","2","3"] - the matrix id grid',
                         kind_override="missing_required_argument")
    n = len(ids)
    out, out_info = resolve_path(str(args.get("out") or "matrix/matrix.mtx"), kind="out")
    fill = float(args.get("fill") or 0.0)
    values = args.get("values")
    if values is None:
        values = [fill] * (n * n)
    try:
        values = [float(v) for v in values]
    except (TypeError, ValueError):
        raise GisdkError("tc_matrix_create", "values must be numbers",
                         kind_override="wrong_argument_type")
    if len(values) < n * n:
        values = list(values) + [fill] * (n * n - len(values))
    values = list(values)[: n * n]

    template = args.get("template")
    core_label = str(args.get("core") or "Trips").strip() or "Trips"

    # Prefer dynamic CreateMatrixFromView whenever no explicit template is requested (supports arbitrary zone IDs)
    if not template:
        dyn = _create_matrix_from_csv_dynamic(out, ids, {core_label: values})
        if dyn["ok"]:
            payload: dict[str, Any] = {
                "ok": True,
                "method": "CreateMatrixFromView",
                "matrix": out,
                "template": None,
                "ids": dyn["ids"],
                "cores": dyn["cores"],
                "cells": n * n,
                "cells_written": dyn["cells_written"],
                "fill": fill,
                "engine": dyn["engine"],
                "path_info": out_info,
            }
            check = ids[: min(2, n)]
            try:
                back = tool_matrix_values({"path": out, "rows": check, "columns": check, "core": dyn["cores"][0]})
                payload["readback"] = back.get("values")
                payload["readback_ok"] = back.get("ok")
            except GisdkError as exc:
                payload["readback_error"] = exc.message
            return payload

    if template:
        source, source_info = resolve_path(str(template), kind="in")
        if not os.path.exists(source):
            raise GisdkError("tc_matrix_create", "template not found: %s" % source,
                             kind_override="missing_file")
    else:
        source = next((p for p in _matrix_templates() if os.path.exists(p)), "")
        source_info = None
    if not source or not os.path.exists(source):
        raise GisdkError("tc_matrix_create",
                         "no matrix template found; pass template=<an existing .mtx>",
                         kind_override="missing_file")

    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    shutil.copyfile(source, out)

    db = ensure_macro_db()
    start_watchdog()
    before = len(DIALOG_LOG)
    result = DRIVER.macro("tc_matrix_fill", db, out, ids, values)
    payload = {
        "ok": True,
        "method": "template_fill",
        "matrix": out,
        "template": source,
        "ids": ids,
        "cells": n * n,
        "fill": fill,
        "engine": _jsonable(result),
        "path_info": out_info,
        "template_path_info": source_info,
    }
    if isinstance(result, (list, tuple)) and result and result[0] == 1 and len(result) > 1:
        payload["cells_written"] = _jsonable(result[1])
    with DIALOG_LOCK:
        dialogs = DIALOG_LOG[before:]
    if dialogs:
        payload["dialogs"] = dialogs
        payload["ok"] = False
        payload["hint"] = dialogs[-1]["text"][0].split("\n")[0]
    if payload["ok"]:
        check = ids[: min(2, n)]
        try:
            back = tool_matrix_values({"path": out, "rows": check, "columns": check})
            payload["readback"] = back.get("values")
            payload["readback_ok"] = back.get("ok")
        except GisdkError as exc:
            payload["readback_error"] = exc.message
    return payload


@DEFAULT_REGISTRY.tool(
    'tc_matrix_values',
    "Read a block of cells from a matrix (.mtx) for the default or specified core: rows and columns are both arrays of ids, and the result nests one array per row.",
    {
            "type": "object",
            "properties": {
                "path": S("path to a .mtx file"),
                "rows": {"type": "array", "items": {"type": "string"}, "description": "row ids as they appear in the matrix"},
                "columns": {"type": "array", "items": {"type": "string"}, "description": "column ids as they appear in the matrix"},
                "core": S("optional matrix core name (e.g. 'HBNW'); omitted reads first core"),
            },
            "required": ["path", "rows", "columns"],
            "additionalProperties": False,
        },
)
def tool_matrix_values(args: dict[str, Any]) -> dict[str, Any]:
    """Read a block of cells: rows x columns, both given as id arrays, with optional core name."""
    path, info = resolve_path(_require(args.get("path"), "path"))
    if not os.path.exists(path):
        raise GisdkError("tc_matrix_values", "matrix file not found: %s" % path, kind_override="missing_file")
    rows = args.get("rows")
    columns = args.get("columns")
    if not rows or not columns:
        raise GisdkError(
            "tc_matrix_values",
            "rows and columns must both be non-empty arrays of ids",
            kind_override="missing_required_argument",
        )
    rows = [str(r) for r in rows]
    columns = [str(c) for c in columns]
    core = str(args.get("core") or "").strip()
    start_watchdog()
    before = len(DIALOG_LOG)
    if core:
        result = _run_matrix_macro("tc_matrix_rows_core", os.path.abspath(path), core, rows, columns)
    else:
        result = _run_matrix_macro("tc_matrix_rows", os.path.abspath(path), rows, columns)
    db = ensure_macro_db()
    payload: dict[str, Any] = {
        "ok": True,
        "matrix": os.path.abspath(path),
        "core": core or None,
        "rows": rows,
        "columns": columns,
        "path_info": info,
        "ui_database": db,
    }
    if isinstance(result, (list, tuple)) and result:
        if result[0] == 1 and len(result) >= 2:
            payload["values"] = _jsonable(result[1])
            if len(result) >= 3 and result[2]:
                payload["core"] = str(result[2])
        else:
            payload["ok"] = False
            payload["kind"] = "engine_rejected"
            payload["hint"] = "check that the core name and every row/column id exist in this matrix"
    with DIALOG_LOCK:
        dialogs = DIALOG_LOG[before:]
    if dialogs:
        payload["dialogs"] = dialogs
        payload["ok"] = False
        payload["hint"] = dialogs[-1]["text"][0].split("\n")[0]
    return payload


@DEFAULT_REGISTRY.tool(
    'tc_matrix_set',
    "Write one cell of a TransCAD matrix (.mtx) and read it back. Row and column are String ids from the file; the returned previous/now pair proves the write landed.",
    {
            "type": "object",
            "properties": {
                "path": S("path to a .mtx file"),
                "row": {"type": "string", "description": "row id as it appears in the matrix"},
                "column": {"type": "string", "description": "column id as it appears in the matrix"},
                "value": {"type": "number", "description": "new numeric value for that cell"},
            },
            "required": ["path", "row", "column", "value"],
            "additionalProperties": False,
        },
)
def tool_matrix_set(args: dict[str, Any]) -> dict[str, Any]:
    """Write one cell of a .mtx matrix and read it back.

    Measured: the currency object is writable. SetMatrixValue(currency, row, column,
    value) changes the cell, and a later GetMatrixValue on a freshly opened matrix
    returns the new value, so the write reaches the matrix itself. There is no SaveMatrix
    in this build, which does not matter while the engine keeps the file authoritative.
    """
    path, info = resolve_path(_require(args.get("path"), "path"), kind="rw")
    if not os.path.exists(path):
        raise GisdkError("tc_matrix_set", "matrix file not found: %s" % path, kind_override="missing_file")
    row = args.get("row")
    column = args.get("column")
    value = args.get("value")
    if row is None or column is None or value is None:
        raise GisdkError(
            "tc_matrix_set",
            "row, column and value are required",
            kind_override="missing_required_argument",
        )
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        raise GisdkError(
            "tc_matrix_set",
            "value must be a number, got %r" % (value,),
            kind_override="wrong_argument_type",
        )
    db = ensure_macro_db()
    start_watchdog()
    before = len(DIALOG_LOG)
    result = DRIVER.macro("tc_matrix_write", db, os.path.abspath(path), str(row), str(column), numeric)
    payload: dict[str, Any] = {
        "ok": True,
        "matrix": os.path.abspath(path),
        "row": str(row),
        "column": str(column),
        "value": numeric,
        "path_info": info,
        "ui_database": db,
    }
    if isinstance(result, (list, tuple)) and result:
        payload["macro"] = _jsonable(list(result))
        if result[0] == 1 and len(result) == 3:
            payload["previous"] = _jsonable(result[1])
            payload["now"] = _jsonable(result[2])
        else:
            payload["ok"] = False
            payload["kind"] = "engine_rejected"
            payload["hint"] = "the row or column id is not in this matrix; ids are labels, not positions"
    with DIALOG_LOCK:
        dialogs = DIALOG_LOG[before:]
    if dialogs:
        payload["dialogs"] = dialogs
        payload["ok"] = False
        payload["hint"] = dialogs[-1]["text"][0].split("\n")[0]
    return payload


@DEFAULT_REGISTRY.tool(
    'tc_matrix_cell',
    "Read one cell of a TransCAD matrix (.mtx). Row and column are String ids from the file, not positions; the value is what the matrix stores for that pair.",
    {
            "type": "object",
            "properties": {
                "path": S("path to a .mtx file"),
                "row": {"type": "string", "description": "row id as it appears in the matrix"},
                "column": {"type": "string", "description": "column id as it appears in the matrix"},
            },
            "required": ["path", "row", "column"],
            "additionalProperties": False,
        },
)
def tool_matrix_cell(args: dict[str, Any]) -> dict[str, Any]:
    """Read one cell of a .mtx matrix.

    Measured: OpenMatrix gives a Matrix, CreateMatrixCurrency turns it into the Matrix
    Currency that GetMatrixValue accepts, and the row and column arguments are String
    ids - integers answer "Parameter 2 has wrong type ... Expected String, found
    Integer".
    """
    path, info = resolve_path(_require(args.get("path"), "path"))
    if not os.path.exists(path):
        raise GisdkError("tc_matrix_cell", "matrix file not found: %s" % path, kind_override="missing_file")
    row = args.get("row")
    column = args.get("column")
    if row is None or column is None:
        raise GisdkError(
            "tc_matrix_cell",
            "row and column ids are required",
            kind_override="missing_required_argument",
        )
    db = ensure_macro_db()
    start_watchdog()
    before = len(DIALOG_LOG)
    result = DRIVER.macro("tc_matrix_cell", db, os.path.abspath(path), str(row), str(column))
    payload = {
        "ok": True,
        "matrix": os.path.abspath(path),
        "row": str(row),
        "column": str(column),
        "value": _jsonable(result[1]) if isinstance(result, (list, tuple)) and len(result) == 2 else _jsonable(result),
        "path_info": info,
        "ui_database": db,
    }
    if isinstance(result, (list, tuple)) and len(result) == 2 and result[0] == 0:
        payload["ok"] = False
        payload["kind"] = "engine_rejected"
        payload["hint"] = "the row or column id is not in this matrix; ids are labels, not positions"
    with DIALOG_LOCK:
        dialogs = DIALOG_LOG[before:]
    if dialogs:
        payload["dialogs"] = dialogs
        payload["ok"] = False
        payload["hint"] = dialogs[-1]["text"][0].split("\n")[0]
    return payload


@DEFAULT_REGISTRY.tool(
    'tc_export_table',
    "Write values to a UTF-8 CSV. kind='layer' dumps a layer's records "
            "(layer, limit, optional x/y); kind='matrix' dumps chosen matrix cells "
            "(source .mtx, rows[], columns[]); kind='ffb' opens a native .bin/.DCB "
            "(or sibling .dbd) via COM OpenTable('FFB') and exports the full table.",
    {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["layer", "matrix", "ffb"]},
                "path": {"type": "string"},
                "layer": {"type": "string"},
                "limit": {"type": "integer"},
                "x": {"type": "integer"},
                "y": {"type": "integer"},
                "source": {"type": "string"},
                "core": {"type": "string", "description": "optional .mtx core name when kind='matrix'"},
                "rows": {"type": "array", "items": {"type": "string"}},
                "columns": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["path"],
        },
)
def tool_export_table(args: dict[str, Any]) -> dict[str, Any]:
    """Write attribute values, matrix cells, or a native FFB (.bin/.DCB) table to UTF-8 CSV.

    kind="layer"  -> layer, limit (default 200), optional x/y search point
    kind="matrix" -> source (a .mtx file), rows[], columns[]
    kind="ffb"    -> source (a .bin or sibling .dbd file); opens via COM OpenTable("FFB")
                     and exports the full table with ExportView("CSV") without a map window.
    The CSV is UTF-8 with a BOM so Excel opens CJK column headers correctly.
    """
    import csv

    kind = (args.get("kind") or "layer").strip().lower()
    path, path_info = resolve_path(_require(args.get("path"), "path"), kind="out")

    if kind == "ffb":
        raw_src = _require(args.get("source"), "source")
        src, src_info = resolve_path(str(raw_src), kind="in")
        if src.lower().endswith(".dbd"):
            sibling_bin = os.path.splitext(src)[0] + ".bin"
            if os.path.exists(sibling_bin):
                src = sibling_bin
            elif os.path.exists(os.path.splitext(src)[0] + ".BIN"):
                src = os.path.splitext(src)[0] + ".BIN"
        if not os.path.exists(src):
            raise GisdkError("OpenTable", f"FFB table file not found: {src}", kind_override="missing_file")
        folder = os.path.dirname(path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        raw_out = path + ".raw.csv"
        view = None
        try:
            view = DRIVER.call("OpenTable", "DSH_FFB_Export", "FFB", [src, None])
            if not view:
                raise GisdkError("OpenTable", f"OpenTable returned null for {src}", kind_override="engine_rejected")
            DRIVER.call("ExportView", f"{view}|", "CSV", raw_out, None, [["CSV Header", "True"]])
        finally:
            if view:
                DRIVER.try_call("CloseView", view)
        # Re-encode to UTF-8 with BOM for consistent Excel/CJK handling
        with open(raw_out, "r", encoding="gbk", errors="replace") as src_fh:
            text = src_fh.read()
        try:
            os.remove(raw_out)
        except OSError:
            pass
        with open(path, "w", encoding="utf-8-sig", newline="") as dst_fh:
            dst_fh.write(text)
        integrity = _verify_csv_integrity(path)
        return {
            "ok": bool(integrity["data_integrity_ok"]),
            "kind": "ffb",
            "source": src,
            "path": path,
            "path_info": path_info,
            "source_path_info": src_info,
            "columns": integrity.get("header") or [],
            "rows_written": integrity["rows"],
            "bytes": os.path.getsize(path) if os.path.exists(path) else 0,
            "integrity": integrity,
        }

    used_db = ""

    def _run_macro(name: str, *call_args: Any) -> Any:
        nonlocal used_db
        used_db = ensure_macro_db()
        try:
            return DRIVER.macro(name, used_db, *call_args)
        except GisdkError as exc:
            if "couldn't find macro" not in exc.message.lower():
                raise
            used_db = rebuild_macro_db()
            return DRIVER.macro(name, used_db, *call_args)

    if kind == "layer":
        layer = _require(args.get("layer"), "layer")
        limit = int(args.get("limit") or 200)
        if args.get("x") is not None and args.get("y") is not None:
            px, py = int(args["x"]), int(args["y"])
            result = _run_macro("tc_layer_values", layer, px, py, limit)
        else:
            # Use the layer's own scope centre (tc_layer_rows) rather than Coord(0, 0),
            # which can return null when map units or projection exclude (0, 0).
            result = _run_macro("tc_layer_rows", layer, limit)
        # Measured shape: [1, row_count, rows] where each row is a list of
        # [field_name, value] pairs -- not a flat value list.
        if not isinstance(result, (list, tuple)) or len(result) < 3 or result[0] != 1:
            return fail(GisdkError("tc_layer_values", "macro returned no rows",
                                   kind_override="engine_rejected"))
        records = [r for r in (result[2] or []) if isinstance(r, (list, tuple)) and r]
        columns = [str(pair[0]) for pair in records[0]] if records else []
        rows = [[pair[1] for pair in row] for row in records]
    elif kind == "matrix":
        source = _require(args.get("source"), "source")
        row_ids = [str(r) for r in (args.get("rows") or [])]
        col_ids = [str(c) for c in (args.get("columns") or [])]
        core = str(args.get("core") or "").strip()
        if not row_ids or not col_ids:
            raise GisdkError("tc_export_table", "kind=matrix needs rows and columns",
                             kind_override="missing_required_argument")
        if core:
            result = _run_macro("tc_matrix_rows_core", source, core, row_ids, col_ids)
        else:
            result = _run_macro("tc_matrix_rows", source, row_ids, col_ids)
        if not isinstance(result, (list, tuple)) or len(result) < 2 or result[0] != 1:
            return fail(GisdkError("tc_matrix_rows", f"macro returned no values (core={core or 'default'})",
                                   kind_override="engine_rejected"))
        columns = ["row"] + col_ids
        rows = []
        for index, row_id in enumerate(row_ids):
            values = result[1][index] if index < len(result[1]) else []
            rows.append([row_id, *(values or [])])
    else:
        raise GisdkError("tc_export_table", "kind must be 'layer' or 'matrix'",
                         kind_override="unsupported_file_type")

    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(columns)
        writer.writerows(rows)
    return {
        "ok": True,
        "kind": kind,
        "path": path,
        "path_info": path_info,
        "columns": columns,
        "rows_written": len(rows),
        "bytes": os.path.getsize(path),
        "ui_database": used_db or ensure_macro_db(),
    }

