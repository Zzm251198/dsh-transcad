#!/usr/bin/env python
"""Single source of truth for learned TAZ-boundary & connector-node features, profiles, and scorers.

Shared by both training (`scripts/fit_plugin_params.py`) and inference (`engine/taz.py`,
`engine/pipeline.py`) with strict schema-contract verification (`feature_schema_version`,
`feature_names`, `feature_checksum`) to prevent silent training-serving skew.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from typing import Any, Sequence

import numpy as np

from .schema import (
    NetworkBundle,
    RoadClass,
    normalize_road_class,
    road_class_defaults,
    road_class_rank,
)

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
FEATURE_SCHEMA_VERSION = "1.0"

EDGE_FEATURE_NAMES = [
    "klass_rank",
    "lanes",
    "speed_kmh",
    "capacity",
    "length_km",
    "degree_u",
    "degree_v",
    "dist_to_bbox_edge_ratio",
]

NODE_FEATURE_NAMES = [
    "max_incident_klass_rank",
    "min_incident_klass_rank",
    "node_degree",
    "dist_to_nearest_centroid_km",
    "on_expressway",
]


def compute_feature_checksum(
    feature_names: Sequence[str],
    schema_version: str = FEATURE_SCHEMA_VERSION,
) -> str:
    payload = f"{schema_version}|" + ",".join(str(n) for n in feature_names)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def build_feature_contract(
    feature_names: Sequence[str],
    schema_version: str = FEATURE_SCHEMA_VERSION,
) -> dict[str, Any]:
    names = [str(n) for n in feature_names]
    return {
        "feature_schema_version": str(schema_version),
        "feature_names": names,
        "feature_checksum": compute_feature_checksum(names, schema_version),
    }


def validate_model_contract(
    model: dict[str, Any],
    expected_features: Sequence[str] | None = None,
    *,
    vec_len: int | None = None,
) -> None:
    """Strictly verify model feature names, checksum, and parameter vector lengths."""
    if not isinstance(model, dict):
        raise ValueError("FEATURE_SCHEMA_MISMATCH: scorer model must be a dict")
    w = model.get("weights")
    mean = model.get("mean")
    std = model.get("std")
    if not (isinstance(w, list) and isinstance(mean, list) and isinstance(std, list)):
        raise ValueError("FEATURE_SCHEMA_MISMATCH: model missing weights/mean/std lists")
    if not (len(w) == len(mean) == len(std)):
        raise ValueError(
            f"FEATURE_SCHEMA_MISMATCH: parameter length mismatch weights={len(w)}, mean={len(mean)}, std={len(std)}"
        )
    if vec_len is not None and vec_len != len(w):
        raise ValueError(
            f"FEATURE_SCHEMA_MISMATCH: input feature dim {vec_len} != model weights dim {len(w)}"
        )

    m_names = model.get("feature_names")
    if expected_features is not None:
        exp_list = [str(x) for x in expected_features]
        if len(w) != len(exp_list):
            raise ValueError(
                f"FEATURE_SCHEMA_MISMATCH: model dim {len(w)} != expected {len(exp_list)} ({exp_list})"
            )
        if m_names is not None and list(m_names) != exp_list:
            raise ValueError(
                f"FEATURE_SCHEMA_MISMATCH: model feature_names {list(m_names)} != expected {exp_list}"
            )
    if m_names is not None and model.get("feature_checksum"):
        ver = str(model.get("feature_schema_version") or FEATURE_SCHEMA_VERSION)
        expected_ck = compute_feature_checksum(m_names, ver)
        if str(model["feature_checksum"]) != expected_ck:
            raise ValueError(
                f"FEATURE_SCHEMA_MISMATCH: checksum {model['feature_checksum']!r} != computed {expected_ck!r}"
            )


def klass_rank(klass: Any) -> float:
    """Single source of truth for road class rank (delegated to `engine.schema.road_class_rank`)."""
    return road_class_rank(klass)


def sigmoid_scalar(z: float) -> float:
    zc = max(-35.0, min(35.0, float(z)))
    return 1.0 / (1.0 + math.exp(-zc))


def sigmoid_array(z: Any) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-np.clip(np.asarray(z, dtype=np.float64), -35.0, 35.0)))


def score_logistic_vec(
    vec: Sequence[float],
    model: dict[str, Any],
    *,
    hard_shield_idx: int | None = None,
    hard_penalty: float = -100.0,
    expected_features: Sequence[str] | None = None,
) -> float:
    validate_model_contract(model, expected_features=expected_features, vec_len=len(vec))
    mean = model["mean"]
    std = model["std"]
    w = model["weights"]
    z = float(model["bias"])
    for xi, mi, si, wi in zip(vec, mean, std, w):
        denom = float(si) if abs(float(si)) > 1e-8 else 1.0
        z += ((float(xi) - float(mi)) / denom) * float(wi)
    if hard_shield_idx is not None and float(vec[hard_shield_idx]) >= 0.5:
        z += float(hard_penalty)
    return sigmoid_scalar(z)


def predict_logistic_prob(
    X: Any,
    model: dict[str, Any],
    *,
    hard_shield_col: int | None = None,
    hard_penalty: float = -100.0,
    expected_features: Sequence[str] | None = None,
) -> np.ndarray:
    arr = np.asarray(X, dtype=np.float64)
    if arr.ndim != 2:
        raise ValueError(f"FEATURE_SCHEMA_MISMATCH: expected 2D feature matrix, got shape {arr.shape}")
    validate_model_contract(model, expected_features=expected_features, vec_len=int(arr.shape[1]))
    mean = np.array(model["mean"], dtype=np.float64)
    std = np.array(model["std"], dtype=np.float64)
    std = np.where(np.abs(std) > 1e-8, std, 1.0)
    w = np.array(model["weights"], dtype=np.float64)
    b = float(model["bias"])
    logits = ((arr - mean) / std) @ w + b
    if hard_shield_col is not None:
        logits = np.where(arr[:, hard_shield_col] >= 0.5, logits + float(hard_penalty), logits)
    return sigmoid_array(logits)


def extract_edge_feature(
    klass: Any,
    lanes: Any,
    speed_kmh: Any,
    capacity: Any,
    length_km: float,
    degree_u: float,
    degree_v: float,
    dist_to_bbox_edge_ratio: float,
) -> list[float]:
    rc = normalize_road_class(klass)
    kr = road_class_rank(rc)
    d_lanes, d_spd, d_cap = road_class_defaults(rc)
    lanes_v = float(lanes if lanes not in (None, "", 0) else d_lanes)
    speed_v = float(speed_kmh if speed_kmh not in (None, "", 0) else d_spd)
    cap_v = float(capacity if capacity not in (None, "", 0) else d_cap)
    return [
        kr,
        lanes_v,
        speed_v,
        cap_v,
        float(length_km),
        float(degree_u),
        float(degree_v),
        max(0.0, float(dist_to_bbox_edge_ratio)),
    ]


def extract_node_feature(
    max_incident_klass_rank: float,
    min_incident_klass_rank: float,
    node_degree: float,
    dist_to_nearest_centroid_km: float,
    on_expressway: float,
) -> list[float]:
    return [
        float(max_incident_klass_rank),
        float(min_incident_klass_rank),
        float(node_degree),
        float(dist_to_nearest_centroid_km),
        1.0 if float(on_expressway) >= 0.5 else 0.0,
    ]


def extract_midlink_node_feature(
    road_klass: Any,
    degree_u: float,
    degree_v: float,
    dist_to_centroid_km: float,
    *,
    incident_ranks: Sequence[float] | None = None,
) -> list[float]:
    """Canonical feature builder for a mid-link connector candidate point."""
    kr = klass_rank(road_klass)
    ranks = [float(r) for r in incident_ranks] if incident_ranks else [kr]
    if kr not in ranks:
        ranks.append(kr)
    max_kr = max(ranks)
    min_kr = min(ranks)
    on_exp = 1.0 if (kr >= 4.0 or normalize_road_class(road_klass) == RoadClass.EXPRESSWAY) else 0.0
    return extract_node_feature(
        max_incident_klass_rank=max_kr,
        min_incident_klass_rank=min_kr,
        node_degree=0.5 * (float(degree_u) + float(degree_v)),
        dist_to_nearest_centroid_km=float(dist_to_centroid_km),
        on_expressway=on_exp,
    )


def featurize_edges(bundle: NetworkBundle) -> tuple[np.ndarray, list[str]]:
    """Graph-level canonical edge feature matrix directly from a `NetworkBundle`."""
    if not bundle.links:
        return np.zeros((0, len(EDGE_FEATURE_NAMES)), dtype=np.float64), []

    deg: dict[tuple[float, float], set[tuple[float, float]]] = {}
    all_x: list[float] = []
    all_y: list[float] = []
    for lk in bundle.links:
        pts = lk.points
        for p in pts:
            all_x.append(float(p[0]))
            all_y.append(float(p[1]))
        for a, b in zip(pts, pts[1:]):
            ka = (round(float(a[0]), 6), round(float(a[1]), 6))
            kb = (round(float(b[0]), 6), round(float(b[1]), 6))
            if ka != kb:
                deg.setdefault(ka, set()).add(kb)
                deg.setdefault(kb, set()).add(ka)
    deg_map = {k: len(v) for k, v in deg.items()}
    min_x, max_x = min(all_x), max(all_x)
    min_y, max_y = min(all_y), max(all_y)
    span_x = max(max_x - min_x, 1e-9)
    span_y = max(max_y - min_y, 1e-9)

    rows: list[list[float]] = []
    ids: list[str] = []
    for lk in bundle.links:
        pts = lk.points
        u_key = (round(float(pts[0][0]), 6), round(float(pts[0][1]), 6))
        v_key = (round(float(pts[-1][0]), 6), round(float(pts[-1][1]), 6))
        mx = 0.5 * (float(pts[0][0]) + float(pts[-1][0]))
        my = 0.5 * (float(pts[0][1]) + float(pts[-1][1]))
        dist_ratio = min(
            (mx - min_x) / span_x,
            (max_x - mx) / span_x,
            (my - min_y) / span_y,
            (max_y - my) / span_y,
        )
        rows.append(extract_edge_feature(
            lk.raw_klass,
            lk.lanes,
            lk.speed_kmh,
            lk.capacity,
            lk.length_m / 1000.0,
            float(deg_map.get(u_key, 2)),
            float(deg_map.get(v_key, 2)),
            dist_ratio,
        ))
        ids.append(lk.link_id)
    return np.asarray(rows, dtype=np.float64), ids


def featurize_nodes(
    bundle: NetworkBundle,
    centroids: Sequence[tuple[float, float]] | None = None,
) -> tuple[np.ndarray, list[int]]:
    """Graph-level canonical node feature matrix directly from a `NetworkBundle`."""
    if not bundle.nodes:
        return np.zeros((0, len(NODE_FEATURE_NAMES)), dtype=np.float64), []

    from .schema import _haversine_m

    inc_ranks: dict[int, list[float]] = {}
    inc_deg: dict[int, int] = {}
    for lk in bundle.links:
        kr = road_class_rank(lk.road_class)
        inc_ranks.setdefault(lk.a_node, []).append(kr)
        inc_ranks.setdefault(lk.b_node, []).append(kr)
        inc_deg[lk.a_node] = inc_deg.get(lk.a_node, 0) + 1
        inc_deg[lk.b_node] = inc_deg.get(lk.b_node, 0) + 1

    c_pts = list(centroids) if centroids is not None else [(z.cx, z.cy) for z in bundle.zones]
    rows: list[list[float]] = []
    nids: list[int] = []
    for nid in sorted(bundle.nodes):
        n = bundle.nodes[nid]
        ranks = inc_ranks.get(nid) or [1.0]
        max_r = max(ranks)
        min_r = min(ranks)
        deg = float(inc_deg.get(nid, 0))
        if c_pts:
            dist_km = min(_haversine_m((n.x, n.y), c) for c in c_pts) / 1000.0
        else:
            dist_km = 0.0
        on_exp = 1.0 if max_r >= 4.0 else 0.0
        rows.append(extract_node_feature(max_r, min_r, deg, dist_km, on_exp))
        nids.append(nid)
    return np.asarray(rows, dtype=np.float64), nids


def load_profile(name_or_path: str | None) -> dict[str, Any] | None:
    """Load a scene density profile JSON by bare name (`profiles/<name>.json`) or file path."""
    if not name_or_path:
        return None
    raw = str(name_or_path).strip()
    if os.path.isfile(raw):
        path = raw
    else:
        cand = os.path.join(REPO_ROOT, "profiles", raw if raw.endswith(".json") else f"{raw}.json")
        if not os.path.isfile(cand):
            raise FileNotFoundError(f"profile not found: {raw} (checked {cand})")
        path = cand
    with open(path, "r", encoding="utf-8-sig") as fh:
        return json.load(fh)


def load_scorer(path: str | None) -> dict[str, Any] | None:
    """Load learned edge/connector logistic scorer JSON and verify its feature contracts if present."""
    if not path:
        return None
    raw = str(path).strip()
    if not os.path.isfile(raw):
        cand = os.path.join(REPO_ROOT, raw)
        if os.path.isfile(cand):
            raw = cand
        else:
            raise FileNotFoundError(f"scorer file not found: {path}")
    with open(raw, "r", encoding="utf-8-sig") as fh:
        scorer = json.load(fh)
    if isinstance(scorer, dict):
        if isinstance(scorer.get("edge_boundary_classifier"), dict):
            validate_model_contract(scorer["edge_boundary_classifier"], expected_features=EDGE_FEATURE_NAMES)
        if isinstance(scorer.get("connector_node_scorer"), dict):
            validate_model_contract(scorer["connector_node_scorer"], expected_features=NODE_FEATURE_NAMES)
    return scorer
