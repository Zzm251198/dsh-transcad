#!/usr/bin/env python
"""FHWA TMIP & UK DMRB Transport Model Validation Engine (GEH, %RMSE, R^2, Screenlines).

Computes publication- and MPO-grade link-level & screenline validation diagnostics directly
against observed detector / count tables:
  - GEH statistic: sqrt(2 * (M - C)^2 / (M + C))  (FHWA/DMRB target: >=85% links GEH < 5.0)
  - %RMSE (regional < 30-35%, arterial/freeway < 15-25%)
  - Coefficient of determination (R^2), MAE, total modeled/observed volume ratio
  - Screenline aggregation (error %, screenline GEH, FHWA +-10% screenline verdict)
  - TOP-N worst GEH link diagnostics for rapid calibration debugging
"""
from __future__ import annotations

import csv
import json
import math
import os
from typing import Any, Mapping, Sequence

import numpy as np


def load_observed_counts(source: str | Sequence[dict[str, Any]] | Mapping[str, float]) -> list[dict[str, Any]]:
    """Load observed link counts from CSV, JSON, mapping `{link_id: count}`, or record list."""
    if isinstance(source, Mapping):
        return [
            {"link_id": str(k), "observed": float(v), "screenline": ""}
            for k, v in source.items()
            if v is not None
        ]
    if isinstance(source, (list, tuple)):
        rows = []
        for item in source:
            if not isinstance(item, dict):
                continue
            lid = _pick_str(item, "link_id", "ID", "id", "LINK_ID")
            val = _pick_float(item, "observed", "count", "obs_flow", "ref_flow", "reference_flow", "flow", "volume", "vol")
            if lid and val is not None:
                rows.append({
                    "link_id": lid,
                    "observed": float(val),
                    "screenline": _pick_str(item, "screenline", "corridor", "cordon", "group", default=""),
                    "weight": float(_pick_float(item, "weight", default=1.0) or 1.0),
                })
        return rows

    if not isinstance(source, str):
        raise TypeError(f"unsupported observed counts source: {type(source).__name__}")
    if not os.path.exists(source):
        raise FileNotFoundError(f"observed counts file not found: {source}")

    ext = os.path.splitext(source)[1].lower()
    if ext == ".csv":
        out = []
        with open(source, "r", encoding="utf-8-sig", newline="") as fh:
            for r in csv.DictReader(fh):
                lid = _pick_str(r, "link_id", "ID", "id", "LINK_ID")
                val = _pick_float(r, "observed", "count", "obs_flow", "ref_flow", "reference_flow", "flow", "volume", "vol")
                if lid and val is not None:
                    out.append({
                        "link_id": lid,
                        "observed": float(val),
                        "screenline": _pick_str(r, "screenline", "corridor", "cordon", "group", default=""),
                        "weight": float(_pick_float(r, "weight", default=1.0) or 1.0),
                    })
        return out

    with open(source, "r", encoding="utf-8-sig") as fh:
        data = json.load(fh)
    if isinstance(data, dict):
        if isinstance(data.get("counts"), list):
            return load_observed_counts(data["counts"])
        if isinstance(data.get("records"), list):
            return load_observed_counts(data["records"])
        return load_observed_counts(data)
    if isinstance(data, list):
        return load_observed_counts(data)
    raise ValueError(f"unrecognized observed counts JSON format in {source}")


def _pick_str(d: Mapping[str, Any], *keys: str, default: str = "") -> str:
    low = {str(k).lower(): v for k, v in d.items()}
    for k in keys:
        v = d.get(k) if k in d else low.get(k.lower())
        if v not in (None, ""):
            return str(v).strip()
    return default


def _pick_float(d: Mapping[str, Any], *keys: str, default: float | None = None) -> float | None:
    low = {str(k).lower(): v for k, v in d.items()}
    for k in keys:
        v = d.get(k) if k in d else low.get(k.lower())
        if v not in (None, ""):
            try:
                f = float(v)
                if math.isfinite(f):
                    return f
            except (TypeError, ValueError):
                pass
    return default


def validate_link_flows(
    modeled_flows: Mapping[str, float],
    observed_source: str | Sequence[dict[str, Any]] | Mapping[str, float],
    *,
    screenline_map: Mapping[str, Sequence[str]] | None = None,
    geh_lt5_target_pct: float = 85.0,
    pct_rmse_target: float = 30.0,
    screenline_err_target_pct: float = 10.0,
    top_n_worst: int = 10,
) -> dict[str, Any]:
    """Compute FHWA / DMRB validation metrics between modeled and observed link flows."""
    obs_rows = load_observed_counts(observed_source)
    mod_map = {str(k): float(v) for k, v in modeled_flows.items()}

    matched_rows: list[dict[str, Any]] = []
    unmatched_obs: list[str] = []
    for row in obs_rows:
        lid = str(row["link_id"])
        if lid in mod_map:
            matched_rows.append({**row, "modeled": mod_map[lid]})
        else:
            unmatched_obs.append(lid)

    if not matched_rows:
        return {
            "ok": False,
            "kind": "no_matching_links",
            "message": f"0 of {len(obs_rows)} observed counts matched modeled link IDs",
            "observed_count": len(obs_rows),
            "matched_links": 0,
            "unmatched_sample": unmatched_obs[:10],
        }

    m = np.array([r["modeled"] for r in matched_rows], dtype=np.float64)
    c = np.array([r["observed"] for r in matched_rows], dtype=np.float64)
    denom = m + c
    geh = np.where(denom > 1e-9, np.sqrt(2.0 * (m - c) ** 2 / np.maximum(denom, 1e-9)), 0.0)

    n = len(matched_rows)
    geh_lt5_cnt = int(np.sum(geh < 5.0))
    geh_lt10_cnt = int(np.sum(geh < 10.0))
    geh_lt5_pct = float(geh_lt5_cnt / n * 100.0)
    geh_lt10_pct = float(geh_lt10_cnt / n * 100.0)
    mean_geh = float(np.mean(geh))
    max_geh = float(np.max(geh))

    diff = m - c
    rmse = float(np.sqrt(np.mean(diff ** 2)))
    mae = float(np.mean(np.abs(diff)))
    mean_c = float(np.mean(c))
    pct_rmse = float(rmse / mean_c * 100.0) if mean_c > 1e-9 else 0.0
    ss_res = float(np.sum(diff ** 2))
    ss_tot = float(np.sum((c - mean_c) ** 2))
    r2 = float(1.0 - ss_res / ss_tot) if ss_tot > 1e-12 else 1.0
    tot_m = float(np.sum(m))
    tot_c = float(np.sum(c))
    vol_ratio = float(tot_m / tot_c) if tot_c > 1e-9 else 0.0

    # Screenline aggregation (from row 'screenline' field and/or explicit screenline_map)
    sl_groups: dict[str, list[dict[str, Any]]] = {}
    by_lid = {str(r["link_id"]): r for r in matched_rows}
    for r in matched_rows:
        sl = str(r.get("screenline") or "").strip()
        if sl:
            sl_groups.setdefault(sl, []).append(r)
    if screenline_map:
        for sl_name, lids in screenline_map.items():
            grp = [by_lid[str(l)] for l in lids if str(l) in by_lid]
            if grp:
                sl_groups[str(sl_name)] = grp

    screenlines: list[dict[str, Any]] = []
    for sl_name in sorted(sl_groups):
        grp = sl_groups[sl_name]
        sm = sum(r["modeled"] for r in grp)
        sc = sum(r["observed"] for r in grp)
        serr = abs(sm - sc) / sc * 100.0 if sc > 1e-9 else 0.0
        sgeh = math.sqrt(2.0 * (sm - sc) ** 2 / max(sm + sc, 1e-9)) if (sm + sc) > 1e-9 else 0.0
        screenlines.append({
            "screenline": sl_name,
            "links": len(grp),
            "modeled": round(sm, 2),
            "observed": round(sc, 2),
            "error_pct": round(serr, 2),
            "geh": round(sgeh, 3),
            "pass_fhwa": serr <= screenline_err_target_pct and sgeh < 5.0,
        })

    worst_order = np.argsort(-geh)[: max(1, int(top_n_worst))]
    worst_links = [
        {
            "link_id": matched_rows[int(i)]["link_id"],
            "modeled": round(float(m[int(i)]), 2),
            "observed": round(float(c[int(i)]), 2),
            "diff": round(float(diff[int(i)]), 2),
            "geh": round(float(geh[int(i)]), 3),
        }
        for i in worst_order
    ]

    geh_pass = geh_lt5_pct >= geh_lt5_target_pct
    rmse_pass = pct_rmse <= pct_rmse_target
    sl_pass = all(s["pass_fhwa"] for s in screenlines) if screenlines else True
    return {
        "ok": True,
        "matched_links": n,
        "observed_total_rows": len(obs_rows),
        "unmatched_links": len(unmatched_obs),
        "geh_lt5_count": geh_lt5_cnt,
        "geh_lt5_pct": round(geh_lt5_pct, 2),
        "geh_lt10_count": geh_lt10_cnt,
        "geh_lt10_pct": round(geh_lt10_pct, 2),
        "mean_geh": round(mean_geh, 3),
        "max_geh": round(max_geh, 3),
        "rmse": round(rmse, 2),
        "pct_rmse": round(pct_rmse, 2),
        "mae": round(mae, 2),
        "r2": round(r2, 5),
        "total_modeled": round(tot_m, 2),
        "total_observed": round(tot_c, 2),
        "vol_ratio": round(vol_ratio, 4),
        "screenlines": screenlines,
        "worst_links": worst_links,
        "fhwa_verdict": {
            "geh_lt5_pass": geh_pass,
            "pct_rmse_pass": rmse_pass,
            "screenline_pass": sl_pass,
            "overall_pass": geh_pass and rmse_pass and sl_pass,
            "thresholds": {
                "geh_lt5_pct": geh_lt5_target_pct,
                "pct_rmse": pct_rmse_target,
                "screenline_err_pct": screenline_err_target_pct,
            },
        },
    }


def validate_project_run(
    project,
    observed_source: str | Sequence[dict[str, Any]] | Mapping[str, float],
    *,
    run_id: int | None = None,
    use_directional_ab: bool = False,
    screenline_map: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, Any]:
    """Validate a persisted SQLite TrafficProject assignment run against observed counts."""
    if run_id is not None:
        run_row = project.conn.execute("SELECT * FROM assignment_runs WHERE run_id = ?", (int(run_id),)).fetchone()
    else:
        run_row = project.conn.execute("SELECT * FROM assignment_runs ORDER BY run_id DESC LIMIT 1").fetchone()
    if not run_row:
        return {"ok": False, "kind": "missing_assignment_run", "message": "no assignment runs stored in project"}
    rid = int(run_row["run_id"])
    col = "flow_ab" if use_directional_ab else "flow_tot"
    rows = project.conn.execute(f"SELECT link_id, {col} FROM link_flows WHERE run_id = ?", (rid,)).fetchall()
    modeled = {str(r[0]): float(r[1]) for r in rows}
    report = validate_link_flows(modeled, observed_source, screenline_map=screenline_map)
    report["run_id"] = rid
    report["run_name"] = str(run_row["run_name"])
    report["method"] = str(run_row["method"])
    return report
