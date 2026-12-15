#!/usr/bin/env python
"""Lightweight parameter fitting for dsh-transcad (pure Python + numpy, zero heavy ML dependencies).

Fits:
1. Per-road-class BPR (alpha, beta) via grid search + Gauss-Newton least squares on 184 samples
2. TAZ boundary edge classifier (L2 Logistic Regression) on 123 annotated edge samples + LOCO CV
3. Centroid connector node scorer (L2 Logistic Regression + on_expressway hard shield) on 74 samples + LOCO CV
4. Exports profiles/learned_scorers.json and 4 city-density profiles under profiles/*.json
"""
import argparse
import json
import math
import os
import sys

import numpy as np

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DEFAULT_DATASET = os.path.join(REPO_ROOT, "datasets", "param-fitting-v1")
DEFAULT_PROFILES_DIR = os.path.join(REPO_ROOT, "profiles")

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


# --------------------------------------------------------------------------- metrics


def bpr_predict(t0, vc, alpha, beta):
    return t0 * (1.0 + alpha * np.power(np.maximum(vc, 0.0), beta))


def bpr_metrics(t0, vc, y_obs, alpha, beta):
    pred = bpr_predict(t0, vc, alpha, beta)
    err = pred - y_obs
    rmse = float(np.sqrt(np.mean(err ** 2)))
    mape = float(np.mean(np.abs(err) / np.maximum(np.abs(y_obs), 1e-9)) * 100.0)
    return {"rmse": round(rmse, 6), "mape_pct": round(mape, 4)}


def fit_bpr_class(t0, vc, y_obs):
    """Coarse-to-fine grid search + damped Gauss-Newton refinement for BPR (alpha, beta)."""
    # Stage 1: grid search within physically convex BPR domain (alpha in [0.02, 0.80], beta in [2.5, 5.5])
    betas = np.linspace(2.5, 5.5, 61)
    best_sse = float("inf")
    best_a, best_b = 0.15, 4.0
    vc_pos = np.maximum(vc, 0.0)
    for b in betas:
        vcb = np.power(vc_pos, b)
        # Closed-form optimal alpha for fixed beta: minimize sum (t0 + a*t0*vc^b - y)^2
        z = t0 * vcb
        denom = float(np.dot(z, z))
        if denom > 1e-12:
            a = float(np.dot(z, y_obs - t0) / denom)
            a = max(0.01, min(1.5, a))
            pred = t0 + a * z
            sse = float(np.sum((pred - y_obs) ** 2))
            if sse < best_sse:
                best_sse = sse
                best_a, best_b = a, float(b)

    # Stage 2: fine grid around best_b + Gauss-Newton polishing
    for b in np.linspace(max(2.5, best_b - 0.15), min(6.0, best_b + 0.15), 61):
        vcb = np.power(vc_pos, b)
        z = t0 * vcb
        denom = float(np.dot(z, z))
        if denom > 1e-12:
            a = max(0.01, min(1.5, float(np.dot(z, y_obs - t0) / denom)))
            sse = float(np.sum((t0 + a * z - y_obs) ** 2))
            if sse < best_sse:
                best_sse = sse
                best_a, best_b = a, float(b)

    # Damped Gauss-Newton (15 steps)
    a, b = best_a, best_b
    log_vc = np.where(vc_pos > 1e-9, np.log(np.maximum(vc_pos, 1e-9)), 0.0)
    for _ in range(15):
        vcb = np.power(vc_pos, b)
        pred = t0 * (1.0 + a * vcb)
        res = pred - y_obs
        j_a = t0 * vcb
        j_b = t0 * a * vcb * log_vc
        J = np.column_stack([j_a, j_b])
        H = J.T @ J + 1e-6 * np.eye(2)
        g = J.T @ res
        try:
            step = np.linalg.solve(H, -g)
        except np.linalg.LinAlgError:
            break
        na = max(0.01, min(1.5, a + float(step[0])))
        nb = max(2.5, min(6.0, b + float(step[1])))
        nsse = float(np.sum((bpr_predict(t0, vc_pos, na, nb) - y_obs) ** 2))
        if nsse < best_sse - 1e-12:
            best_sse = nsse
            a, b = na, nb
        else:
            break
    return round(float(a), 4), round(float(b), 4)


def sigmoid(z):
    return 1.0 / (1.0 + np.exp(-np.clip(z, -35.0, 35.0)))


def fit_logistic_l2(X, y, l2=0.1, lr=0.2, epochs=1500):
    """Standardized L2-regularized logistic regression via batch gradient descent."""
    X = np.asarray(X, dtype=np.float64)
    y = np.asarray(y, dtype=np.float64)
    mean = X.mean(axis=0)
    std = X.std(axis=0)
    std = np.where(std < 1e-8, 1.0, std)
    Xs = (X - mean) / std
    n, d = Xs.shape
    w = np.zeros(d, dtype=np.float64)
    b = 0.0
    for _ in range(epochs):
        p = sigmoid(Xs @ w + b)
        diff = p - y
        grad_w = (Xs.T @ diff) / n + l2 * w
        grad_b = float(np.mean(diff))
        w -= lr * grad_w
        b -= lr * grad_b
    return {
        "weights": [round(float(v), 6) for v in w],
        "bias": round(float(b), 6),
        "mean": [round(float(v), 6) for v in mean],
        "std": [round(float(v), 6) for v in std],
        "threshold": 0.5,
    }


def predict_logistic_prob(X, model, hard_shield_col=None, hard_penalty=-100.0):
    X = np.asarray(X, dtype=np.float64)
    mean = np.array(model["mean"], dtype=np.float64)
    std = np.array(model["std"], dtype=np.float64)
    w = np.array(model["weights"], dtype=np.float64)
    b = float(model["bias"])
    Xs = (X - mean) / std
    logits = Xs @ w + b
    if hard_shield_col is not None:
        logits = np.where(X[:, hard_shield_col] >= 0.5, logits + hard_penalty, logits)
    return sigmoid(logits)


def roc_auc(y_true, y_score):
    y_true = np.asarray(y_true, dtype=np.int64)
    y_score = np.asarray(y_score, dtype=np.float64)
    pos = y_score[y_true == 1]
    neg = y_score[y_true == 0]
    if len(pos) == 0 or len(neg) == 0:
        return None
    wins = 0.0
    for p in pos:
        wins += float(np.sum(p > neg)) + 0.5 * float(np.sum(p == neg))
    return round(wins / (len(pos) * len(neg)), 4)


def cls_metrics(y_true, y_pred, y_score=None, exp_flag=None):
    y_true = np.asarray(y_true, dtype=np.int64)
    y_pred = np.asarray(y_pred, dtype=np.int64)
    tp = int(np.sum((y_true == 1) & (y_pred == 1)))
    fp = int(np.sum((y_true == 0) & (y_pred == 1)))
    tn = int(np.sum((y_true == 0) & (y_pred == 0)))
    fn = int(np.sum((y_true == 1) & (y_pred == 0)))
    n = len(y_true)
    acc = (tp + tn) / n if n else 0.0
    prec = tp / (tp + fp) if (tp + fp) else 0.0
    rec = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = 2 * prec * rec / (prec + rec) if (prec + rec) else 0.0
    out = {
        "n": n,
        "accuracy": round(acc, 4),
        "precision": round(prec, 4),
        "recall": round(rec, 4),
        "f1": round(f1, 4),
        "tp": tp, "fp": fp, "tn": tn, "fn": fn,
    }
    if y_score is not None:
        out["auc"] = roc_auc(y_true, y_score)
    if exp_flag is not None:
        exp_flag = np.asarray(exp_flag, dtype=np.int64)
        pred_pos = int(np.sum(y_pred == 1))
        exp_viol = int(np.sum((y_pred == 1) & (exp_flag == 1)))
        out["expressway_violations"] = exp_viol
        out["expressway_violation_rate"] = round(exp_viol / max(pred_pos, 1), 4)
    return out


# --------------------------------------------------------------------------- main pipeline


def run_fitting(dataset_dir, profiles_dir):
    bpr_rows = json.load(open(os.path.join(dataset_dir, "bpr_samples.json"), "r", encoding="utf-8-sig"))
    edge_rows = json.load(open(os.path.join(dataset_dir, "edge_features.json"), "r", encoding="utf-8-sig"))
    node_rows = json.load(open(os.path.join(dataset_dir, "node_features.json"), "r", encoding="utf-8-sig"))
    prior_doc = json.load(open(os.path.join(dataset_dir, "prior_profiles.json"), "r", encoding="utf-8-sig"))
    city_stats = json.load(open(os.path.join(dataset_dir, "city_tntp_stats.json"), "r", encoding="utf-8-sig"))

    # 1. Per-road-class BPR fitting
    by_class = {}
    for row in bpr_rows:
        # [city, road_class, capacity, t0_min, obs_flow, obs_vc, obs_cost_min, obs_delay_ratio, ref_alpha, ref_beta]
        by_class.setdefault(str(row[1]), []).append(row)

    bpr_report = {"per_class": {}, "overall": {}}
    fitted_bpr = {}
    all_t0, all_vc, all_y, all_pred_after = [], [], [], []

    for rcls in ("Expressway", "Arterial", "Bridge", "Collector", "Local"):
        rows = by_class.get(rcls, [])
        if not rows:
            continue
        t0 = np.array([float(r[3]) for r in rows], dtype=np.float64)
        vc = np.array([float(r[5]) for r in rows], dtype=np.float64)
        y = np.array([float(r[6]) for r in rows], dtype=np.float64)
        base_m = bpr_metrics(t0, vc, y, 0.15, 4.0)
        fa, fb = fit_bpr_class(t0, vc, y)
        fit_m = bpr_metrics(t0, vc, y, fa, fb)

        # K-fold / LOO cross-validation RMSE
        n = len(rows)
        folds = min(5, n)
        cv_preds = np.zeros(n, dtype=np.float64)
        for fi in range(folds):
            val_mask = np.arange(n) % folds == fi
            tr_mask = ~val_mask
            ca, cb = fit_bpr_class(t0[tr_mask], vc[tr_mask], y[tr_mask])
            cv_preds[val_mask] = bpr_predict(t0[val_mask], vc[val_mask], ca, cb)
        cv_rmse = float(np.sqrt(np.mean((cv_preds - y) ** 2)))
        cv_mape = float(np.mean(np.abs(cv_preds - y) / np.maximum(np.abs(y), 1e-9)) * 100.0)

        fitted_bpr[rcls] = {"alpha": fa, "beta": fb}
        bpr_report["per_class"][rcls] = {
            "samples": n,
            "before_params": [0.15, 4.0],
            "before": base_m,
            "fitted_params": [fa, fb],
            "after": fit_m,
            "cv_folds": folds,
            "cv_rmse": round(cv_rmse, 6),
            "cv_mape_pct": round(cv_mape, 4),
        }
        all_t0.extend(t0.tolist())
        all_vc.extend(vc.tolist())
        all_y.extend(y.tolist())
        all_pred_after.extend(bpr_predict(t0, vc, fa, fb).tolist())

    all_t0 = np.array(all_t0)
    all_vc = np.array(all_vc)
    all_y = np.array(all_y)
    all_pred_after = np.array(all_pred_after)
    bpr_report["overall"] = {
        "samples": len(all_y),
        "before": bpr_metrics(all_t0, all_vc, all_y, 0.15, 4.0),
        "after": {
            "rmse": round(float(np.sqrt(np.mean((all_pred_after - all_y) ** 2))), 6),
            "mape_pct": round(float(np.mean(np.abs(all_pred_after - all_y) / np.maximum(np.abs(all_y), 1e-9)) * 100.0), 4),
        },
    }

    # 2. TAZ Boundary Edge Classifier (123 samples)
    edge_cases = [str(r[0]) for r in edge_rows]
    X_edge = np.array([[float(v) for v in r[1:9]] for r in edge_rows], dtype=np.float64)
    y_edge = np.array([int(r[9]) for r in edge_rows], dtype=np.int64)

    # Baseline: all roads as boundary (predict 1)
    edge_baseline = cls_metrics(y_edge, np.ones_like(y_edge))

    edge_model = fit_logistic_l2(X_edge, y_edge, l2=0.1, lr=0.25, epochs=1500)
    edge_tr_prob = predict_logistic_prob(X_edge, edge_model)
    edge_train_m = cls_metrics(y_edge, (edge_tr_prob >= 0.5).astype(int), edge_tr_prob)

    # Leave-One-Case-Out (LOCO) validation
    loco_edge_probs = np.zeros(len(y_edge), dtype=np.float64)
    loco_edge_by_case = {}
    for cid in sorted(set(edge_cases)):
        val_m = np.array([c == cid for c in edge_cases])
        tr_m = ~val_m
        m_sub = fit_logistic_l2(X_edge[tr_m], y_edge[tr_m], l2=0.1, lr=0.25, epochs=1500)
        p_val = predict_logistic_prob(X_edge[val_m], m_sub)
        loco_edge_probs[val_m] = p_val
        loco_edge_by_case[cid] = cls_metrics(y_edge[val_m], (p_val >= 0.5).astype(int), p_val)
    edge_loco_m = cls_metrics(y_edge, (loco_edge_probs >= 0.5).astype(int), loco_edge_probs)

    # 3. Centroid Connector Node Scorer (74 samples)
    node_cases = [str(r[0]) for r in node_rows]
    X_node = np.array([[float(v) for v in r[1:6]] for r in node_rows], dtype=np.float64)
    y_node = np.array([int(r[6]) for r in node_rows], dtype=np.int64)
    exp_col = X_node[:, 4].astype(int)

    # Baseline: naive nearest-node / all-eligible without expressway shield (predict 1 for dist <= 1.05 km, i.e. nearest-vertex)
    naive_pred = (X_node[:, 3] <= 1.05).astype(int)
    node_baseline_nearest = cls_metrics(y_node, naive_pred, -X_node[:, 3], exp_flag=exp_col)
    node_baseline_all = cls_metrics(y_node, np.ones_like(y_node), exp_flag=exp_col)

    node_model = fit_logistic_l2(X_node, y_node, l2=0.1, lr=0.25, epochs=1500)
    node_model["expressway_hard_penalty"] = -100.0
    node_tr_prob_raw = predict_logistic_prob(X_node, node_model, hard_shield_col=None)
    node_tr_prob_shield = predict_logistic_prob(X_node, node_model, hard_shield_col=4, hard_penalty=-100.0)
    node_train_raw_m = cls_metrics(y_node, (node_tr_prob_raw >= 0.5).astype(int), node_tr_prob_raw, exp_flag=exp_col)
    node_train_shield_m = cls_metrics(y_node, (node_tr_prob_shield >= 0.5).astype(int), node_tr_prob_shield, exp_flag=exp_col)

    # LOCO validation for node scorer (both raw and with expressway hard shield)
    loco_node_probs_shield = np.zeros(len(y_node), dtype=np.float64)
    loco_node_by_case = {}
    for cid in sorted(set(node_cases)):
        val_m = np.array([c == cid for c in node_cases])
        tr_m = ~val_m
        m_sub = fit_logistic_l2(X_node[tr_m], y_node[tr_m], l2=0.1, lr=0.25, epochs=1500)
        p_val = predict_logistic_prob(X_node[val_m], m_sub, hard_shield_col=4, hard_penalty=-100.0)
        loco_node_probs_shield[val_m] = p_val
        loco_node_by_case[cid] = cls_metrics(y_node[val_m], (p_val >= 0.5).astype(int), p_val, exp_flag=exp_col[val_m])
    node_loco_shield_m = cls_metrics(y_node, (loco_node_probs_shield >= 0.5).astype(int), loco_node_probs_shield, exp_flag=exp_col)

    # 4. Write profiles/learned_scorers.json
    os.makedirs(profiles_dir, exist_ok=True)
    learned_scorers = {
        "schema_version": "1.0.0",
        "dataset": "param-fitting-v1",
        "fitted_bpr_by_class": fitted_bpr,
        "edge_boundary_classifier": {
            "model_type": "logistic_regression_l2",
            "features": EDGE_FEATURE_NAMES,
            **edge_model,
            "train_metrics": edge_train_m,
            "loco_metrics": edge_loco_m,
        },
        "connector_node_scorer": {
            "model_type": "logistic_regression_l2_with_expressway_shield",
            "features": NODE_FEATURE_NAMES,
            **node_model,
            "train_metrics_shielded": node_train_shield_m,
            "loco_metrics_shielded": node_loco_shield_m,
        },
    }
    scorers_path = os.path.join(profiles_dir, "learned_scorers.json")
    with open(scorers_path, "w", encoding="utf-8") as fh:
        json.dump(learned_scorers, fh, ensure_ascii=False, indent=2)

    # 5. Write 4 scene profiles fusing priors + fitted BPR + 6-city connector empirical stats
    written_profiles = []
    for pname, pcfg in prior_doc["profiles"].items():
        merged_bpr = {}
        for rcls, bcfg in pcfg.get("bpr_by_class", {}).items():
            entry = dict(bcfg)
            if rcls in fitted_bpr:
                entry["prior_alpha"] = entry.get("alpha")
                entry["prior_beta"] = entry.get("beta")
                entry["alpha"] = fitted_bpr[rcls]["alpha"]
                entry["beta"] = fitted_bpr[rcls]["beta"]
            merged_bpr[rcls] = entry
        # Include Bridge fitted BPR in all profiles as fallback if a bridge exists
        if "Bridge" not in merged_bpr and "Bridge" in fitted_bpr:
            merged_bpr["Bridge"] = {
                "alpha": fitted_bpr["Bridge"]["alpha"],
                "beta": fitted_bpr["Bridge"]["beta"],
                "cap_per_lane": 800,
                "speed_kmh": 40,
            }
        prof_obj = {
            "profile_name": pname,
            "schema_version": "1.0.0",
            "sources": prior_doc["sources"],
            "description": pcfg["description"],
            "taz_area_km2_range": pcfg["taz_area_km2_range"],
            "min_area_km2_merge": pcfg["min_area_km2_merge"],
            "max_area_km2_split": pcfg["max_area_km2_split"],
            "boundary_classes": pcfg["boundary_classes"],
            "respect_barriers": bool(pcfg.get("respect_barriers", True)),
            "interior_centroid_method": pcfg.get("interior_centroid_method", "pole_of_inaccessibility"),
            "connectors_per_zone": pcfg["connectors_per_zone"],
            "default_connectors_k": int(pcfg["connectors_per_zone"][0]),
            "connector_speed_kmh": pcfg["connector_speed_kmh"],
            "connector_forbidden_classes": pcfg["connector_forbidden_classes"],
            "external_stations_required": bool(pcfg.get("external_stations_required", False)),
            "bpr_by_class": merged_bpr,
            "learned_scorers_ref": "learned_scorers.json",
        }
        p_out = os.path.join(profiles_dir, f"{pname}.json")
        with open(p_out, "w", encoding="utf-8") as fh:
            json.dump(prof_obj, fh, ensure_ascii=False, indent=2)
        written_profiles.append(p_out)

    summary = {
        "ok": True,
        "cities_analyzed": len(city_stats),
        "bpr_fitting": bpr_report,
        "edge_classifier": {
            "baseline_all_boundary": edge_baseline,
            "train": edge_train_m,
            "loco_overall": edge_loco_m,
            "loco_by_case": loco_edge_by_case,
            "weights": dict(zip(EDGE_FEATURE_NAMES, edge_model["weights"])),
            "bias": edge_model["bias"],
        },
        "connector_node_scorer": {
            "baseline_nearest_unfiltered": node_baseline_nearest,
            "baseline_all_nodes": node_baseline_all,
            "train_raw": node_train_raw_m,
            "train_shielded": node_train_shield_m,
            "loco_shielded": node_loco_shield_m,
            "loco_by_case": loco_node_by_case,
            "weights": dict(zip(NODE_FEATURE_NAMES, node_model["weights"])),
            "bias": node_model["bias"],
            "expressway_hard_penalty": -100.0,
        },
        "outputs": {
            "learned_scorers": scorers_path,
            "profiles": written_profiles,
        },
    }
    return summary


def main():
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Fit lightweight BPR, TAZ boundary & connector parameters for dsh-transcad")
    ap.add_argument("--dataset", default=DEFAULT_DATASET)
    ap.add_argument("--profiles-dir", default=DEFAULT_PROFILES_DIR)
    ap.add_argument("--report-out", help="optional path to write full fitting report JSON")
    args = ap.parse_args()

    res = run_fitting(args.dataset, args.profiles_dir)
    if args.report_out:
        os.makedirs(os.path.dirname(os.path.abspath(args.report_out)) or ".", exist_ok=True)
        with open(args.report_out, "w", encoding="utf-8") as fh:
            json.dump(res, fh, ensure_ascii=False, indent=2)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
