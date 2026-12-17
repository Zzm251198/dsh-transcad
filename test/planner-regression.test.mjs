import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const EVAL_DATASET = path.join(ROOT, "scripts", "eval_dataset.py");
const MAKE_TAZ = path.join(ROOT, "scripts", "make_taz.py");
const TAZ_OD_DATASET = path.join(ROOT, "datasets", "taz-od-v1");
const PARAM_DATASET = path.join(ROOT, "datasets", "param-fitting-v1");
const PROFILES_DIR = path.join(ROOT, "profiles");
const LEARNED_SCORERS = path.join(PROFILES_DIR, "learned_scorers.json");
const SKILL_MD = path.join(ROOT, "skills", "transcad-automation", "SKILL.md");

/**
 * Locked monotonic non-regression floors ("只升不降").
 * Update these floors ONLY upward when a genuine algorithmic improvement raises accuracy.
 */
const UE_FLOORS = {
  "01_sioux_falls": { minGehLt5: 0.98, minR2: 0.995, maxRelGap: 0.001, minBottlenecks: 50 },
  "02_anaheim": { minGehLt5: 0.85, minR2: 0.99, maxRelGap: 0.001, minBottlenecks: 50 },
  "03_shenzhen_cbd_hierarchy": { minGehLt5: 0.80, minR2: 0.94, maxRelGap: 0.001, minBottlenecks: 1 },
  "04_river_barrier_concave": { minGehLt5: 0.70, minR2: 0.95, maxRelGap: 0.001, minBottlenecks: 3 },
  "05_newtown_iterative_refine": { minGehLt5: 0.85, minR2: 0.98, maxRelGap: 0.001, minBottlenecks: 1 },
};

const TAZ_EXPECTED_INTERNAL = {
  "03_shenzhen_cbd_hierarchy": 9,
  "04_river_barrier_concave": 6,
  "05_newtown_iterative_refine": 6,
};

function runPythonJson(args, label) {
  const res = spawnSync("python", args, {
    cwd: ROOT,
    encoding: "utf8",
    windowsHide: true,
    maxBuffer: 16 * 1024 * 1024,
  });
  assert.equal(res.status, 0, `${label} exited ${res.status}: ${res.stderr}\n${res.stdout}`);
  return JSON.parse(res.stdout.trim());
}

test("Gate 1: Human planner dataset (datasets/taz-od-v1) TAZ fidelity & OD-UE accuracy non-regression", () => {
  const report = runPythonJson([EVAL_DATASET, "--dataset", TAZ_OD_DATASET], "eval_dataset.py");

  for (const [caseId, floor] of Object.entries(UE_FLOORS)) {
    const c = report.cases[caseId];
    assert.ok(c, `missing evaluation result for ${caseId}`);

    // UE calibration monotonic checks
    const ue = c.ue_calibration;
    assert.ok(ue && !ue.error, `${caseId} UE failed: ${JSON.stringify(ue)}`);
    assert.equal(ue.disconnected_od_count, 0, `${caseId}: disconnected OD pairs must be 0`);
    assert.equal(ue.ue_converged, true, `${caseId}: UE must converge (rg=${ue.ue_relative_gap})`);
    assert.ok(
      ue.ue_relative_gap <= floor.maxRelGap,
      `${caseId}: relative_gap ${ue.ue_relative_gap} > ${floor.maxRelGap}`,
    );
    assert.ok(
      ue.geh_lt_5_rate >= floor.minGehLt5,
      `${caseId}: GEH<5 rate ${ue.geh_lt_5_rate} regressed below floor ${floor.minGehLt5}`,
    );
    assert.ok(
      ue.r2 >= floor.minR2,
      `${caseId}: R^2 ${ue.r2} regressed below floor ${floor.minR2}`,
    );
    assert.ok(
      ue.bottleneck_vc_gt_1 >= floor.minBottlenecks,
      `${caseId}: detected bottlenecks ${ue.bottleneck_vc_gt_1} < ${floor.minBottlenecks}`,
    );

    // Planner TAZ topology & compliance checks (Cases 03-05)
    if (caseId in TAZ_EXPECTED_INTERNAL) {
      const taz = c.taz_auto;
      assert.ok(taz && !taz.error, `${caseId} taz_auto failed: ${JSON.stringify(taz)}`);
      assert.equal(
        taz.internal_zones,
        TAZ_EXPECTED_INTERNAL[caseId],
        `${caseId}: internal zones ${taz.internal_zones} !== expected ${TAZ_EXPECTED_INTERNAL[caseId]}`,
      );
      assert.equal(taz.sliver_count, 0, `${caseId}: sliver_count must remain 0`);
      assert.equal(taz.barrier_void_zones, 0, `${caseId}: barrier_void_zones must remain 0`);
      assert.equal(taz.clockwise_ring_rate, 1.0, `${caseId}: ESRI clockwise_ring_rate must be 100%`);
      assert.equal(taz.interior_centroid_rate, 1.0, `${caseId}: interior_centroid_rate must be 100%`);
      assert.equal(taz.expressway_connector_violations, 0, `${caseId}: zero expressway connector violations`);
      assert.equal(taz.barrier_crossing_connectors, 0, `${caseId}: zero barrier-crossing connectors`);
      assert.ok(
        taz.connectors_per_internal_zone_min >= 2 && taz.connectors_per_internal_zone_max <= 4,
        `${caseId}: connectors per internal zone must be in [2, 4]`,
      );

      // Reference concave/external polygons check
      const refTaz = c.taz_on_ref_polygons;
      assert.equal(refTaz.clockwise_ring_rate, 1.0, `${caseId} ref polygons: CW rate must be 100%`);
      assert.equal(refTaz.interior_centroid_rate, 1.0, `${caseId} ref polygons: concave interior rate must be 100%`);
      assert.equal(refTaz.expressway_connector_violations, 0, `${caseId} ref polygons: zero expressway violations`);
      assert.equal(refTaz.barrier_crossing_connectors, 0, `${caseId} ref polygons: zero barrier crossings`);
    }
  }
});

test("Gate 2: Fitted BPR curves (live 5-fold CV) & learned_scorers.json (live LOCO) generalization non-regression", () => {
  // Recomputes BPR 5-fold CV (3-fold LOO for Bridge n=3) and edge/node Leave-One-Case-Out (LOCO)
  // generalization metrics live from datasets/param-fitting-v1 rather than trusting static JSON fields.
  const pyCode = `
import json, os, sys
import numpy as np
sys.path.insert(0, ${JSON.stringify(path.join(ROOT, "scripts"))})
import fit_plugin_params as fp

scorers = json.load(open(${JSON.stringify(LEARNED_SCORERS)}, encoding="utf-8"))
bpr_rows = json.load(open(${JSON.stringify(path.join(PARAM_DATASET, "bpr_samples.json"))}, encoding="utf-8"))
edge_rows = json.load(open(${JSON.stringify(path.join(PARAM_DATASET, "edge_features.json"))}, encoding="utf-8"))
node_rows = json.load(open(${JSON.stringify(path.join(PARAM_DATASET, "node_features.json"))}, encoding="utf-8"))

# 1. Verify committed fitted_bpr_by_class (in-sample) AND live K-fold out-of-sample CV RMSE/MAPE
fbpr = scorers["fitted_bpr_by_class"]
all_y, all_pred, all_cv_pred = [], [], []
by_cls_rows = {}
for row in bpr_rows:
    by_cls_rows.setdefault(str(row[1]), []).append(row)

cls_mape = {}
cls_cv_rmse = {}
cls_sample_n = {}
for rcls, rows in by_cls_rows.items():
    t0 = np.array([float(r[3]) for r in rows], dtype=np.float64)
    vc = np.array([float(r[5]) for r in rows], dtype=np.float64)
    y = np.array([float(r[6]) for r in rows], dtype=np.float64)
    a, b = fbpr[rcls]["alpha"], fbpr[rcls]["beta"]
    p_in = fp.bpr_predict(t0, vc, a, b)
    cls_mape[rcls] = float(np.mean(np.abs(p_in - y) / np.maximum(y, 1e-9)) * 100.0)
    cls_sample_n[rcls] = len(rows)

    # Live K-fold cross-validation (5-fold; LOO when n < 5 such as Bridge n=3)
    n = len(rows)
    folds = min(5, n)
    p_cv = np.zeros(n, dtype=np.float64)
    for fi in range(folds):
        vm = (np.arange(n) % folds) == fi
        ca, cb = fp.fit_bpr_class(t0[~vm], vc[~vm], y[~vm])
        p_cv[vm] = fp.bpr_predict(t0[vm], vc[vm], ca, cb)
    cls_cv_rmse[rcls] = float(np.sqrt(np.mean((p_cv - y) ** 2)))
    all_y.extend(y.tolist())
    all_pred.extend(p_in.tolist())
    all_cv_pred.extend(p_cv.tolist())

all_y_a = np.array(all_y)
all_pred_a = np.array(all_pred)
all_cv_a = np.array(all_cv_pred)
overall_rmse = float(np.sqrt(np.mean((all_pred_a - all_y_a) ** 2)))
overall_mape = float(np.mean(np.abs(all_pred_a - all_y_a) / np.maximum(all_y_a, 1e-9)) * 100.0)
overall_cv_rmse = float(np.sqrt(np.mean((all_cv_a - all_y_a) ** 2)))
overall_cv_mape = float(np.mean(np.abs(all_cv_a - all_y_a) / np.maximum(all_y_a, 1e-9)) * 100.0)

# 2. Live Leave-One-Case-Out (LOCO) validation for edge boundary classifier (123 edges)
edge_cases = [str(r[0]) for r in edge_rows]
X_e = np.array([[float(v) for v in r[1:9]] for r in edge_rows], dtype=np.float64)
y_e = np.array([int(r[9]) for r in edge_rows], dtype=np.int64)
e_prob = fp.predict_logistic_prob(X_e, scorers["edge_boundary_classifier"])
e_m = fp.cls_metrics(y_e, (e_prob >= 0.5).astype(int), e_prob)

loco_e_probs = np.zeros(len(y_e), dtype=np.float64)
for cid in sorted(set(edge_cases)):
    vm = np.array([c == cid for c in edge_cases])
    m_sub = fp.fit_logistic_l2(X_e[~vm], y_e[~vm], l2=0.1, lr=0.25, epochs=1500)
    loco_e_probs[vm] = fp.predict_logistic_prob(X_e[vm], m_sub)
e_loco_live = fp.cls_metrics(y_e, (loco_e_probs >= 0.5).astype(int), loco_e_probs)

# 3. Live Leave-One-Case-Out (LOCO) validation for shielded connector node scorer (74 nodes)
node_cases = [str(r[0]) for r in node_rows]
X_n = np.array([[float(v) for v in r[1:6]] for r in node_rows], dtype=np.float64)
y_n = np.array([int(r[6]) for r in node_rows], dtype=np.int64)
exp_f = X_n[:, 4].astype(int)
n_mod = scorers["connector_node_scorer"]
hard_pen = float(n_mod.get("expressway_hard_penalty", -100.0))
n_prob = fp.predict_logistic_prob(X_n, n_mod, hard_shield_col=4, hard_penalty=hard_pen)
n_m = fp.cls_metrics(y_n, (n_prob >= 0.5).astype(int), n_prob, exp_flag=exp_f)

loco_n_probs = np.zeros(len(y_n), dtype=np.float64)
for cid in sorted(set(node_cases)):
    vm = np.array([c == cid for c in node_cases])
    m_sub = fp.fit_logistic_l2(X_n[~vm], y_n[~vm], l2=0.1, lr=0.25, epochs=1500)
    loco_n_probs[vm] = fp.predict_logistic_prob(X_n[vm], m_sub, hard_shield_col=4, hard_penalty=hard_pen)
n_loco_live = fp.cls_metrics(y_n, (loco_n_probs >= 0.5).astype(int), loco_n_probs, exp_flag=exp_f)

print(json.dumps({
    "bpr_overall_rmse": round(overall_rmse, 6),
    "bpr_overall_mape": round(overall_mape, 4),
    "bpr_overall_cv_rmse": round(overall_cv_rmse, 6),
    "bpr_overall_cv_mape": round(overall_cv_mape, 4),
    "bpr_class_mape": {k: round(v, 4) for k, v in cls_mape.items()},
    "bpr_class_cv_rmse": {k: round(v, 6) for k, v in cls_cv_rmse.items()},
    "bpr_class_n": cls_sample_n,
    "edge_train": e_m,
    "edge_loco_live": e_loco_live,
    "edge_loco_committed": scorers["edge_boundary_classifier"]["loco_metrics"],
    "node_train": n_m,
    "node_loco_live": n_loco_live,
    "node_loco_committed": scorers["connector_node_scorer"]["loco_metrics_shielded"],
}))
`;
  const m = runPythonJson(["-c", pyCode], "learned_scorers_gate_live_cv_loco");
  assert.ok(m.bpr_overall_rmse <= 0.06, `BPR in-sample RMSE ${m.bpr_overall_rmse} > 0.06`);
  assert.ok(m.bpr_overall_mape <= 0.70, `BPR in-sample MAPE ${m.bpr_overall_mape}% > 0.70%`);
  // Honest out-of-sample 5-fold CV gates (with Bridge n=3 noted as 3-fold LOO)
  assert.ok(m.bpr_overall_cv_rmse <= 0.065, `BPR live 5-fold CV RMSE ${m.bpr_overall_cv_rmse} > 0.065`);
  assert.ok(m.bpr_class_cv_rmse.Arterial <= 0.06, `Arterial 5-fold CV RMSE ${m.bpr_class_cv_rmse.Arterial} > 0.06`);
  assert.ok(m.bpr_class_cv_rmse.Collector <= 0.095, `Collector 5-fold CV RMSE ${m.bpr_class_cv_rmse.Collector} > 0.095`);
  assert.ok(m.bpr_class_cv_rmse.Expressway <= 0.04, `Expressway 5-fold CV RMSE ${m.bpr_class_cv_rmse.Expressway} > 0.04`);
  assert.ok(m.bpr_class_mape.Bridge <= 0.5, `Bridge MAPE ${m.bpr_class_mape.Bridge}% > 0.5%`);
  assert.ok(m.bpr_class_mape.Local <= 0.1, `Local MAPE ${m.bpr_class_mape.Local}% > 0.1%`);

  assert.ok(m.edge_train.f1 >= 0.95, `Edge train F1 ${m.edge_train.f1} < 0.95`);
  assert.ok(m.edge_train.auc >= 0.99, `Edge train AUC ${m.edge_train.auc} < 0.99`);
  // Live recomputed LOCO gates (never trusting static JSON alone)
  assert.ok(m.edge_loco_live.f1 >= 0.80, `Edge live LOCO F1 ${m.edge_loco_live.f1} < 0.80`);
  assert.ok(m.edge_loco_live.auc >= 0.93, `Edge live LOCO AUC ${m.edge_loco_live.auc} < 0.93`);
  assert.ok(
    Math.abs(m.edge_loco_live.f1 - m.edge_loco_committed.f1) <= 0.01,
    `Committed edge LOCO F1 (${m.edge_loco_committed.f1}) drifted from live (${m.edge_loco_live.f1})`,
  );

  assert.ok(m.node_train.f1 >= 0.88, `Node train F1 ${m.node_train.f1} < 0.88`);
  assert.equal(m.node_train.expressway_violations, 0, "Node train expressway violations must be 0");
  assert.ok(m.node_loco_live.f1 >= 0.82, `Node live LOCO F1 ${m.node_loco_live.f1} < 0.82`);
  assert.equal(m.node_loco_live.expressway_violations, 0, "Node live LOCO expressway violations must be 0");
  assert.ok(
    Math.abs(m.node_loco_live.f1 - m.node_loco_committed.f1) <= 0.01,
    `Committed node LOCO F1 (${m.node_loco_committed.f1}) drifted from live (${m.node_loco_live.f1})`,
  );
});

test("Gate 3: --profile + --scorer end-to-end compliance on all 3 planner cases", () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "dsh-reg-prof-"));
  try {
    const pairs = [
      ["03_shenzhen_cbd_hierarchy", "cbd_high_density", false],
      ["04_river_barrier_concave", "river_barrier_corridor", true],
      ["05_newtown_iterative_refine", "suburban_newtown", false],
    ];
    for (const [cid, profileName, hasBarriers] of pairs) {
      const cdir = path.join(TAZ_OD_DATASET, "cases", cid);
      const roads = path.join(cdir, "roads.geojson");
      const stem = path.join(tmp, cid);
      const args = [MAKE_TAZ, "--from-roads", roads, "--profile", profileName, "--scorer", LEARNED_SCORERS, "--out", stem];
      if (hasBarriers) {
        args.push("--barriers", path.join(cdir, "barriers.geojson"));
      }
      const out = runPythonJson(args, `make_taz ${cid} ${profileName}`);
      assert.equal(out.ok, true);
      assert.equal(out.profile, profileName);
      assert.equal(out.scorer_used, true);
      assert.equal(out.scorer_edge_applied, true);
      assert.equal(out.connector_stats.avoided_fallback_count, 0, `${cid}: zero expressway connector fallback`);

      // Verify exact geometry/barrier/sliver compliance via eval_dataset.evaluate_taz_output
      const chk = runPythonJson([
        "-c",
        `import json, sys; sys.path.insert(0, ${JSON.stringify(path.join(ROOT, "scripts"))}); import eval_dataset as ev; b, _ = ev.load_barrier_rings(${JSON.stringify(cdir)}); print(json.dumps(ev.evaluate_taz_output(${JSON.stringify(stem)}, b, ${JSON.stringify(roads)})))`,
      ], `verify ${cid}`);
      assert.equal(chk.sliver_count, 0, `${cid} (${profileName}): sliver_count must be 0`);
      assert.equal(chk.barrier_void_zones, 0, `${cid} (${profileName}): barrier_void_zones must be 0`);
      assert.equal(chk.clockwise_ring_rate, 1.0, `${cid} (${profileName}): CW rate must be 100%`);
      assert.equal(chk.interior_centroid_rate, 1.0, `${cid} (${profileName}): interior centroid rate must be 100%`);
      assert.equal(chk.expressway_connector_violations, 0, `${cid} (${profileName}): zero expressway violations`);
      assert.equal(chk.barrier_crossing_connectors, 0, `${cid} (${profileName}): zero barrier crossings`);
      assert.ok(chk.connectors_per_internal_zone_min >= 2, `${cid} (${profileName}): >=2 connectors per zone`);
    }
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("Gate 4: SKILL.md retains all 8 human planner rules, DPO guardrails, and fitted profile/scorer contracts", () => {
  const skill = fs.readFileSync(SKILL_MD, "utf8");
  const requiredTokens = [
    "Pole of Inaccessibility",
    "Expressway",
    "barriers",
    "min_area_km2",
    "rewire_connector",
    "fratar_targets",
    "learned_scorers.json",
    "cbd_high_density",
    "urban_mixed",
    "suburban_newtown",
    "river_barrier_corridor",
    "DPO",
  ];
  for (const tok of requiredTokens) {
    assert.ok(skill.includes(tok), `SKILL.md missing required planner guardrail token: ${tok}`);
  }
});
