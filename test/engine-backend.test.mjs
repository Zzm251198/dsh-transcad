import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const CLI = path.join(ROOT, "bin", "dsh-transcad.mjs");
const ANALYSIS = path.join(ROOT, "scripts", "analysis_shortest_path.py");

function runPyInline(code) {
  const res = spawnSync("python", ["-"], {
    input: code,
    cwd: ROOT,
    encoding: "utf8",
    windowsHide: true,
    env: { ...process.env, PYTHONUTF8: "1" },
  });
  assert.equal(res.status, 0, `python inline failed (exit ${res.status}):\nSTDERR:\n${res.stderr}\nSTDOUT:\n${res.stdout}`);
  return JSON.parse(res.stdout.trim());
}

function mcpCall(requests, extraEnv = {}) {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [CLI, "serve"], {
      stdio: ["pipe", "pipe", "pipe"],
      windowsHide: true,
      env: { ...process.env, TRANSCAD_DISCOVERY: "full", ...extraEnv },
    });
    let buf = "";
    let stderr = "";
    const responses = [];
    const timer = setTimeout(() => {
      child.kill();
      reject(new Error(`timeout; stderr=${stderr}`));
    }, 30000);
    child.stderr.on("data", (d) => {
      stderr += d.toString();
    });
    child.stdout.setEncoding("utf8");
    child.stdout.on("data", (chunk) => {
      buf += chunk;
      let idx;
      while ((idx = buf.indexOf("\n")) !== -1) {
        const raw = buf.slice(0, idx).trim();
        buf = buf.slice(idx + 1);
        if (!raw) continue;
        responses.push(JSON.parse(raw));
        if (responses.length >= requests.length) {
          clearTimeout(timer);
          child.stdin.end();
          child.kill();
          resolve(responses);
        }
      }
    });
    for (const r of requests) {
      child.stdin.write(JSON.stringify(r) + "\n");
    }
  });
}

test("Engine Layer 1: SQLite TrafficProject triggers enforce node-link-connector topological integrity", () => {
  const res = runPyInline(`
import json, sqlite3
from engine import TrafficProject

out = {}
with TrafficProject(":memory:") as proj:
    proj.upsert_node(1, 114.20, 22.70)
    proj.upsert_node(2, 114.21, 22.70)
    proj.upsert_node(3, 114.22, 22.70)
    proj.upsert_node(4, 114.23, 22.70)
    proj.upsert_link("L1", 1, 2, klass="Collector", capacity=1200, speed_kmh=35)
    proj.upsert_link("L2", 2, 3, klass="Expressway", capacity=5400, speed_kmh=80)
    proj.upsert_link("L3", 3, 4, klass="Expressway", capacity=5400, speed_kmh=80)
    proj.upsert_zone(10, 114.205, 22.705, zone_type="internal")
    proj.upsert_zone(99, 114.235, 22.700, zone_type="external")

    # 1. Dangling node reference blocked by FK
    try:
        proj.upsert_link("BAD_FK", 1, 999)
        out["fk_blocked"] = False
    except sqlite3.IntegrityError:
        out["fk_blocked"] = True

    # 2. Self-loop blocked by trigger
    try:
        proj.upsert_link("BAD_LOOP", 1, 1)
        out["self_loop_blocked"] = False
    except sqlite3.IntegrityError as e:
        out["self_loop_blocked"] = "TOPOLOGY_VIOLATION" in str(e)

    # 3. Deleting node referenced by link blocked by trigger
    try:
        with proj.conn:
            proj.conn.execute("DELETE FROM nodes WHERE node_id = 1")
        out["delete_in_use_blocked"] = False
    except sqlite3.IntegrityError as e:
        out["delete_in_use_blocked"] = "TOPOLOGY_VIOLATION" in str(e)

    # 4. Internal connector attaching directly to Expressway class blocked
    try:
        proj.add_connector(10, 1, target_klass="Expressway")
        out["expr_class_blocked"] = False
    except sqlite3.IntegrityError as e:
        out["expr_class_blocked"] = "TOPOLOGY_VIOLATION" in str(e)

    # 5. Internal connector attaching to node touching ONLY Expressway links (node 3) blocked
    try:
        proj.add_connector(10, 3, target_klass="Collector")
        out["expr_only_node_blocked"] = False
    except sqlite3.IntegrityError as e:
        out["expr_only_node_blocked"] = "TOPOLOGY_VIOLATION" in str(e)

    # 6. Compliant internal connector to Collector node (1) and external connector to node (4) succeed
    cid1 = proj.add_connector(10, 1, target_klass="Collector")
    cid2 = proj.add_connector(99, 4, target_klass="Expressway", is_external=True)
    out["valid_connectors"] = [cid1 > 0, cid2 > 0]

    # 7. Moving node 1 automatically syncs adjacent link L1 geometry WKT/JSON and connector WKT
    proj.upsert_node(1, 114.2015, 22.7025)
    l1_wkt = proj.conn.execute("SELECT geometry_wkt FROM links WHERE link_id = 'L1'").fetchone()["geometry_wkt"]
    c1_wkt = proj.conn.execute("SELECT geometry_wkt FROM connectors WHERE connector_id = ?", (cid1,)).fetchone()["geometry_wkt"]
    out["node_move_synced_link"] = "114.2015000 22.7025000" in l1_wkt
    out["node_move_synced_conn"] = "114.2015000 22.7025000" in c1_wkt
    out["topology"] = proj.validate_topology()

print(json.dumps(out))
`);
  assert.equal(res.fk_blocked, true);
  assert.equal(res.self_loop_blocked, true);
  assert.equal(res.delete_in_use_blocked, true);
  assert.equal(res.expr_class_blocked, true);
  assert.equal(res.expr_only_node_blocked, true);
  assert.deepEqual(res.valid_connectors, [true, true]);
  assert.equal(res.node_move_synced_link, true);
  assert.equal(res.node_move_synced_conn, true);
  assert.equal(res.topology.ok, true);
});

test("Engine Layer 2: OMX v0.2 multi-matrix roundtrip, non-contiguous lookups, and CSV/JSON conversions", () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "dsh-omx-"));
  try {
    const omxPath = path.join(tmp, "demand.omx");
    const csvPath = path.join(tmp, "demand.csv");
    const res = runPyInline(`
import json, numpy as np
from engine import OMXFile, open_omx, detect_omx_backend

omx = OMXFile(shape=(3, 3), attributes={"city": "shenzhen"})
car = np.array([[0.0, 120.5, 45.0], [80.0, 0.0, 60.25], [30.0, 55.0, 0.0]])
truck = np.array([[0.0, 15.0, 5.0], [10.0, 0.0, 8.0], [4.0, 6.0, 0.0]])
omx.add_matrix("car", car, attrs={"pce": 1.0})
omx.add_matrix("truck", truck, attrs={"pce": 2.0})
omx.add_lookup("zone_id", [10, 20, 105])
saved = omx.save(${JSON.stringify(omxPath)})
backend = detect_omx_backend(${JSON.stringify(omxPath)})

loaded = open_omx(${JSON.stringify(omxPath)})
loaded.to_csv(${JSON.stringify(csvPath)}, matrix_name="car", long_format=False)
from_csv = OMXFile.from_csv(${JSON.stringify(csvPath)}, matrix_name="car")

print(json.dumps({
    "saved": saved,
    "detected_backend": backend,
    "omx_version": loaded.omx_version,
    "matrices": loaded.list_matrices(),
    "zones": loaded.get_lookup("zone_id"),
    "car_exact": bool(np.allclose(car, loaded.get_matrix("car"))),
    "truck_exact": bool(np.allclose(truck, loaded.get_matrix("truck"))),
    "csv_roundtrip_exact": bool(np.allclose(car, from_csv.get_matrix("car"))),
    "csv_zones": from_csv.get_lookup("zone_id"),
}))
`);
    assert.equal(res.saved.ok, true);
    assert.equal(res.omx_version, "0.2");
    assert.deepEqual(res.matrices, ["car", "truck"]);
    assert.deepEqual(res.zones, [10, 20, 105]);
    assert.equal(res.car_exact, true);
    assert.equal(res.truck_exact, true);
    assert.equal(res.csv_roundtrip_exact, true);
    assert.deepEqual(res.csv_zones, [10, 20, 105]);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("Engine Layer 3: CSR + Bi-conjugate Frank-Wolfe (BFW) outperforms FW on Sioux Falls and matches Anaheim truth on both backends", () => {
  const res = runPyInline(`
import csv, json, math, os
import numpy as np
from engine import TrafficProject, OMXFile, assign_project, has_scipy_csgraph

# 1. Sioux Falls FW vs BFW convergence comparison (tol=1e-4)
sf_dir = os.path.join("datasets", "taz-od-v1", "cases", "01_sioux_falls")
with TrafficProject(":memory:") as proj:
    proj.import_from_network_and_taz(os.path.join(sf_dir, "roads.geojson"), one_way=True, first_thru_node=1)
    omx_sf = OMXFile.from_json(os.path.join(sf_dir, "od_pairs.json"))
    r_fw = assign_project(proj, omx_sf, method="fw", max_iter=150, rel_gap_tol=1e-4)
    r_bfw = assign_project(proj, omx_sf, method="bfw", max_iter=150, rel_gap_tol=1e-4, save_run_name="sf_bfw")
    saved_flow_rows = proj.conn.execute("SELECT COUNT(*) FROM link_flows WHERE run_id = ?", (r_bfw["run_id"],)).fetchone()[0]

# 2. Anaheim calibration on both python_csr and (if installed) scipy
an_dir = os.path.join("datasets", "taz-od-v1", "cases", "02_anaheim")
ref = {}
with open(os.path.join(an_dir, "reference_ue_flows.csv"), encoding="utf-8") as fh:
    for r in csv.DictReader(fh):
        ref[str(r["link_id"])] = float(r["ref_flow"])

an_results = {}
with TrafficProject(":memory:") as proj_an:
    proj_an.import_from_network_and_taz(os.path.join(an_dir, "roads.geojson"), one_way=True, first_thru_node=39)
    omx_an = OMXFile.from_json(os.path.join(an_dir, "od_pairs.json"))
    backends = ["python_csr"] + (["scipy"] if has_scipy_csgraph() else [])
    for be in backends:
        rr = assign_project(proj_an, omx_an, method="bfw", max_iter=100, rel_gap_tol=1e-4, backend=be)
        pred = {str(r["link_id"]): float(r["flow_tot"]) for r in rr["link_records"]}
        ys, ps, g5 = [], [], 0
        for lid, rv in ref.items():
            pv = pred.get(lid, 0.0)
            ys.append(rv); ps.append(pv)
            geh = math.sqrt(2.0 * (pv - rv) ** 2 / max(pv + rv, 1e-6)) if (pv + rv) > 0 else 0.0
            if geh < 5.0:
                g5 += 1
        y_a, p_a = np.array(ys), np.array(ps)
        r2 = 1.0 - float(np.sum((y_a - p_a) ** 2)) / float(np.sum((y_a - np.mean(y_a)) ** 2))
        an_results[be] = {
            "converged": rr["converged"],
            "iterations": rr["iterations"],
            "relative_gap": rr["relative_gap"],
            "geh_lt_5": round(g5 / len(ref), 4),
            "r2": round(r2, 6),
        }

print(json.dumps({
    "sf_fw_iters": r_fw["iterations"],
    "sf_fw_gap": r_fw["relative_gap"],
    "sf_bfw_iters": r_bfw["iterations"],
    "sf_bfw_gap": r_bfw["relative_gap"],
    "sf_bfw_converged": r_bfw["converged"],
    "saved_flow_rows": saved_flow_rows,
    "anaheim": an_results,
}))
`);
  assert.equal(res.sf_bfw_converged, true, `BFW should converge to 1e-4 on Sioux Falls: ${JSON.stringify(res)}`);
  assert.ok(res.sf_bfw_iters < res.sf_fw_iters, `BFW (${res.sf_bfw_iters}) should converge in fewer iterations than FW (${res.sf_fw_iters})`);
  assert.equal(res.saved_flow_rows, 76);
  for (const [be, m] of Object.entries(res.anaheim)) {
    assert.equal(m.converged, true, `Anaheim ${be} should converge`);
    assert.ok(m.geh_lt_5 >= 0.94, `Anaheim ${be} GEH<5=${m.geh_lt_5} below 0.94`);
    assert.ok(m.r2 >= 0.999, `Anaheim ${be} R2=${m.r2} below 0.999`);
  }
});

test("End-to-end MCP tc_project (in-process) & tc_analysis with .omx + BFW + SQLite persistence", async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "dsh-proj-mcp-"));
  try {
    const sfDir = path.join(ROOT, "datasets", "taz-od-v1", "cases", "01_sioux_falls");
    const dbPath = path.join(tmp, "sf_model.sqlite");
    const omxPath = path.join(tmp, "sf_demand.omx");
    const ueOut = path.join(tmp, "sf_ue.json");

    const responses = await mcpCall([
      {
        jsonrpc: "2.0",
        id: 1,
        method: "initialize",
        params: { protocolVersion: "2024-11-05", capabilities: {}, clientInfo: { name: "test", version: "1" } },
      },
      {
        jsonrpc: "2.0",
        id: 2,
        method: "tools/call",
        params: { name: "tc_project", arguments: { action: "info" } },
      },
      {
        jsonrpc: "2.0",
        id: 3,
        method: "tools/call",
        params: {
          name: "tc_project",
          arguments: {
            action: "build",
            project: dbPath,
            network: path.join(sfDir, "roads.geojson"),
            one_way: true,
          },
        },
      },
      {
        jsonrpc: "2.0",
        id: 4,
        method: "tools/call",
        params: {
          name: "tc_project",
          arguments: {
            action: "export_omx",
            od: path.join(sfDir, "od_pairs.json"),
            omx: omxPath,
            matrix_name: "trips",
          },
        },
      },
      {
        jsonrpc: "2.0",
        id: 5,
        method: "tools/call",
        params: {
          name: "tc_project",
          arguments: {
            action: "assign",
            project: dbPath,
            omx: omxPath,
            matrix_name: "trips",
            method: "bfw",
            rel_gap: 0.001,
            run_name: "mcp_bfw_test",
          },
        },
      },
      {
        jsonrpc: "2.0",
        id: 6,
        method: "tools/call",
        params: {
          name: "tc_analysis",
          arguments: {
            network: path.join(sfDir, "roads.geojson"),
            od: omxPath,
            matrix_name: "trips",
            one_way: true,
            method: "bfw",
            rel_gap: 0.001,
            out: ueOut,
          },
        },
      },
    ], { TRANSCAD_WORKDIR: tmp, TRANSCAD_ALLOWED_READ_DIRS: sfDir });

    const infoRes = JSON.parse(responses[1].result.content[0].text);
    assert.equal(infoRes.ok, true);
    assert.ok(infoRes.methods.includes("bfw"));

    const buildRes = JSON.parse(responses[2].result.content[0].text);
    assert.equal(buildRes.ok, true);
    assert.equal(buildRes.nodes, 24);
    assert.equal(buildRes.links, 76);
    assert.equal(buildRes.topology.ok, true);

    const omxRes = JSON.parse(responses[3].result.content[0].text);
    assert.equal(omxRes.ok, true);
    assert.equal(omxRes.omx_version, "0.2");
    assert.deepEqual(omxRes.shape, [24, 24]);

    const assignRes = JSON.parse(responses[4].result.content[0].text);
    assert.equal(assignRes.ok, true);
    assert.equal(assignRes.method, "bfw");
    assert.equal(assignRes.converged, true);
    assert.equal(assignRes.links_persisted, 76);
    assert.ok(assignRes.run_id >= 1);

    const anaRes = JSON.parse(responses[5].result.content[0].text);
    assert.equal(anaRes.ok, true);
    assert.equal(anaRes.ue.algorithm, "bfw");
    assert.equal(anaRes.ue.converged, true);
    assert.ok(anaRes.omx_input);
    assert.ok(fs.existsSync(ueOut));

    // Also verify CLI direct invocation with --save-project
    const cliDb = path.join(tmp, "cli_saved.sqlite");
    const cliRes = spawnSync(
      "python",
      [
        ANALYSIS,
        "--network", path.join(sfDir, "roads.geojson"),
        "--od", omxPath,
        "--one-way",
        "--method", "bfw",
        "--save-project", cliDb,
        "--out", path.join(tmp, "cli_ue.json"),
      ],
      { encoding: "utf8", windowsHide: true },
    );
    assert.equal(cliRes.status, 0, cliRes.stderr);
    const cliJson = JSON.parse(cliRes.stdout.trim());
    assert.equal(cliJson.project_saved.ok, true);
    assert.equal(cliJson.project_saved.topology.ok, true);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});
