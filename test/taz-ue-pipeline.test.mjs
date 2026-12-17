import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const CLI = path.join(ROOT, "bin", "dsh-transcad.mjs");
const MAKE_TAZ = path.join(ROOT, "scripts", "make_taz.py");
const ANALYSIS = path.join(ROOT, "scripts", "analysis_shortest_path.py");

function runPy(script, args) {
  const res = spawnSync("python", [script, ...args], {
    encoding: "utf8",
    windowsHide: true,
  });
  assert.equal(res.status, 0, `python ${path.basename(script)} failed: ${res.stderr}\n${res.stdout}`);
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

test("make_taz hierarchical cutting, concave polylabel + POI, compliant connectors, external TAZ, and edits", () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "dsh-taz-hier-"));
  try {
    const roadsPath = path.join(tmp, "roads.json");
    fs.writeFileSync(
      roadsPath,
      JSON.stringify({
        records: [
          { ID: 1, klass: "Arterial", capacity: 500, speed: 50, points: [[0.0, 0.0], [0.04, 0.0]] },
          { ID: 2, klass: "Arterial", capacity: 500, speed: 50, points: [[0.04, 0.0], [0.04, 0.04]] },
          { ID: 3, klass: "Arterial", capacity: 500, speed: 50, points: [[0.04, 0.04], [0.0, 0.04]] },
          { ID: 4, klass: "Arterial", capacity: 500, speed: 50, points: [[0.0, 0.04], [0.0, 0.0]] },
          { ID: 5, klass: "Arterial", capacity: 500, speed: 50, points: [[0.02, 0.0], [0.02, 0.04]] },
          { ID: 6, klass: "Expressway", capacity: 1200, speed: 80, points: [[0.0, 0.02], [0.04, 0.02]] },
          { ID: 7, klass: "Arterial", capacity: 500, speed: 50, points: [[0.002, 0.0], [0.002, 0.02]] },
          { ID: 8, klass: "Local", capacity: 200, speed: 30, points: [[0.01, 0.0], [0.01, 0.04]] },
          { ID: 9, klass: "Local", capacity: 200, speed: 30, points: [[0.03, 0.0], [0.03, 0.04]] },
          { ID: 10, klass: "Collector", capacity: 400, speed: 40, points: [[0.02, 0.01], [0.04, 0.01]] },
        ],
      }),
    );
    const poiPath = path.join(tmp, "pois.json");
    fs.writeFileSync(
      poiPath,
      JSON.stringify([
        { lon: 0.015, lat: 0.015, weight: 5 },
        { lon: 0.035, lat: 0.035, weight: 8 },
      ]),
    );
    const stem = path.join(tmp, "taz_hier");
    const res = runPy(MAKE_TAZ, [
      "--from-roads", roadsPath,
      "--boundary-classes", "Expressway,Arterial",
      "--min-area-km2", "1.0",
      "--max-area-km2", "3.5",
      "--poi-weights", poiPath,
      "--connectors-k", "3",
      "--avoid-classes", "Expressway",
      "--external-taz",
      "--out", stem,
    ]);
    assert.equal(res.ok, true);
    assert.ok(res.slivers_merged >= 1, "sliver should merge");
    assert.ok(res.oversized_split >= 1, "oversized block should subdivide");
    assert.ok(res.external_zones >= 2, "external TAZs should be generated");
    assert.equal(res.connector_stats.avoided_fallback_count, 0);
    assert.ok(res.connector_stats.mid_link_count > 0);

    // Concave L-shape polygon centroid must stay strictly inside
    const concavePath = path.join(tmp, "concave.json");
    const lRing = [[0, 0], [0, 0.03], [0.01, 0.03], [0.01, 0.01], [0.03, 0.01], [0.03, 0], [0, 0]];
    fs.writeFileSync(concavePath, JSON.stringify([{ id: 1, ring: lRing }]));
    const cPoiPath = path.join(tmp, "cpoi.json");
    fs.writeFileSync(
      cPoiPath,
      JSON.stringify([
        { lon: 0.005, lat: 0.025, weight: 10 },
        { lon: 0.025, lat: 0.005, weight: 10 },
      ]),
    );
    const cStem = path.join(tmp, "concave_taz");
    runPy(MAKE_TAZ, ["--zones", concavePath, "--poi-weights", cPoiPath, "--out", cStem]);
    const cState = JSON.parse(fs.readFileSync(`${cStem}.json`, "utf8"));
    const { cx, cy } = cState.zones_data[0];
    // Strictly inside L-shape: either (0<cx<0.01 && 0<cy<0.03) or (0<cx<0.03 && 0<cy<0.01)
    const strictlyInside = (cx > 0.0005 && cx < 0.0098 && cy > 0.0005 && cy < 0.0295)
      || (cx > 0.0005 && cx < 0.0295 && cy > 0.0005 && cy < 0.0098);
    assert.ok(strictlyInside, `concave centroid (${cx}, ${cy}) must be strictly inside L-shape`);

    // Incremental edits: merge, split, rewire_connector
    const state = JSON.parse(fs.readFileSync(`${stem}.json`, "utf8"));
    const intZones = state.zones_data.filter((z) => !z.is_external);
    let pair = null;
    for (let i = 0; i < intZones.length && !pair; i++) {
      const s1 = new Set(intZones[i].ring.map((p) => `${p[0].toFixed(6)},${p[1].toFixed(6)}`));
      for (let j = i + 1; j < intZones.length; j++) {
        const shared = intZones[j].ring.filter((p) => s1.has(`${p[0].toFixed(6)},${p[1].toFixed(6)}`));
        if (shared.length >= 2) {
          pair = [intZones[i].id, intZones[j].id];
          break;
        }
      }
    }
    assert.ok(pair, "should find adjacent internal zones to merge");
    const mRes = runPy(MAKE_TAZ, [
      "--edit", "merge", "--taz-json", `${stem}.json`,
      "--zone-ids", pair.join(","), "--out", stem,
    ]);
    assert.equal(mRes.zones, res.zones - 1);

    const afterM = JSON.parse(fs.readFileSync(`${stem}.json`, "utf8"));
    const mergedZ = afterM.zones_data.find((z) => z.id === pair[0]);
    const xs = mergedZ.ring.map((p) => p[0]);
    const ys = mergedZ.ring.map((p) => p[1]);
    const midY = (Math.min(...ys) + Math.max(...ys)) / 2;
    const splitLine = `${Math.min(...xs) - 0.005},${midY};${Math.max(...xs) + 0.005},${midY}`;
    const sRes = runPy(MAKE_TAZ, [
      "--edit", "split", "--taz-json", `${stem}.json`,
      "--zone-id", String(pair[0]), `--split-line=${splitLine}`, "--out", stem,
    ]);
    assert.equal(sRes.zones, mRes.zones + 1);

    runPy(MAKE_TAZ, [
      "--edit", "rewire_connector", "--taz-json", `${stem}.json`,
      "--zone-id", String(pair[0]), "--target-link", "8", "--out", stem,
    ]);
    const afterRw = JSON.parse(fs.readFileSync(`${stem}.json`, "utf8"));
    const zConns = afterRw.connectors_data.filter((c) => c.zone_id === pair[0]);
    assert.equal(zConns.length, 1);
    assert.equal(String(zConns[0].link_id), "8");
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("TAZ-OD-Fratar-UE pipeline with per-class BPR, diagnostics, and MCP tc_make_taz/tc_analysis roundtrip", async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "dsh-taz-ue-"));
  try {
    const roadsPath = path.join(tmp, "net.json");
    fs.writeFileSync(
      roadsPath,
      JSON.stringify({
        records: [
          { ID: 1, klass: "Arterial", capacity: 500, speed: 50, points: [[0.0, 0.0], [0.02, 0.0]] },
          { ID: 2, klass: "Arterial", capacity: 500, speed: 50, points: [[0.02, 0.0], [0.04, 0.0]] },
          { ID: 3, klass: "Expressway", capacity: 1200, speed: 80, points: [[0.0, 0.02], [0.02, 0.02]] },
          { ID: 4, klass: "Expressway", capacity: 1200, speed: 80, points: [[0.02, 0.02], [0.04, 0.02]] },
          { ID: 5, klass: "Arterial", capacity: 500, speed: 50, points: [[0.0, 0.04], [0.02, 0.04]] },
          { ID: 6, klass: "Arterial", capacity: 500, speed: 50, points: [[0.02, 0.04], [0.04, 0.04]] },
          { ID: 7, klass: "Arterial", capacity: 500, speed: 50, points: [[0.0, 0.0], [0.0, 0.02]] },
          { ID: 8, klass: "Arterial", capacity: 500, speed: 50, points: [[0.0, 0.02], [0.0, 0.04]] },
          { ID: 9, klass: "Collector", capacity: 400, speed: 40, points: [[0.02, 0.0], [0.02, 0.02]] },
          { ID: 10, klass: "Collector", capacity: 400, speed: 40, points: [[0.02, 0.02], [0.02, 0.04]] },
          { ID: 11, klass: "Arterial", capacity: 500, speed: 50, points: [[0.04, 0.0], [0.04, 0.02]] },
          { ID: 12, klass: "Arterial", capacity: 500, speed: 50, points: [[0.04, 0.02], [0.04, 0.04]] },
          { ID: 13, klass: "Local", capacity: 200, speed: 30, points: [[0.01, 0.0], [0.01, 0.02]] },
          { ID: 14, klass: "Local", capacity: 200, speed: 30, points: [[0.03, 0.0], [0.03, 0.02]] },
          { ID: 15, klass: "Local", capacity: 200, speed: 30, points: [[0.01, 0.02], [0.01, 0.04]] },
          { ID: 16, klass: "Local", capacity: 200, speed: 30, points: [[0.03, 0.02], [0.03, 0.04]] },
        ],
      }),
    );
    const odPath = path.join(tmp, "od.csv");
    fs.writeFileSync(
      odPath,
      [
        "from_zone,to_zone,trips",
        "1,4,900",
        "4,1,850",
        "2,3,700",
        "1,99,50",
      ].join("\n"),
    );
    const tazOut = path.join(tmp, "study.shp");
    const tazJson = path.join(tmp, "study.json");
    const ueOut = path.join(tmp, "ue.json");
    const balOut = path.join(tmp, "bal.json");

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
        params: {
          name: "tc_make_taz",
          arguments: {
            from_roads: roadsPath,
            boundary_classes: ["Expressway", "Arterial", "Collector"],
            connectors_k: 2,
            avoid_classes: ["Expressway"],
            out: tazOut,
          },
        },
      },
      {
        jsonrpc: "2.0",
        id: 3,
        method: "tools/call",
        params: {
          name: "tc_analysis",
          arguments: {
            taz: tazJson,
            od: odPath,
            method: "ue",
            connector_capacity: 600,
            out: ueOut,
          },
        },
      },
      {
        jsonrpc: "2.0",
        id: 4,
        method: "tools/call",
        params: {
          name: "tc_analysis",
          arguments: {
            od: odPath,
            fratar_targets: {
              zones: [1, 2, 3, 4],
              productions: [500, 400, 450, 550],
              attractions: [480, 420, 500, 500],
            },
            only_balance: true,
            out: balOut,
          },
        },
      },
      {
        jsonrpc: "2.0",
        id: 5,
        method: "tools/call",
        params: {
          name: "tc_make_taz",
          arguments: {
            edit: "rewire_connector",
            taz_json: tazJson,
            zone_id: 1,
            connectors_k: 3,
          },
        },
      },
    ], { TRANSCAD_WORKDIR: tmp });

    const tazRes = JSON.parse(responses[1].result.content[0].text);
    assert.equal(tazRes.ok, true);
    assert.equal(tazRes.zones, 4);
    assert.equal(tazRes.connectors, 8);

    const ueRes = JSON.parse(responses[2].result.content[0].text);
    assert.equal(ueRes.ok, true);
    assert.equal(ueRes.od_mode, "zones");
    assert.equal(ueRes.connectors, 8);
    assert.equal(ueRes.diagnostics.disconnected_od_count, 1);
    assert.equal(ueRes.diagnostics.unassigned_trips, 50);
    assert.ok(ueRes.diagnostics.vc_hotspot_count >= 1);
    assert.ok(ueRes.diagnostics.overloaded_connector_count >= 1);

    const ueFull = JSON.parse(fs.readFileSync(ueOut, "utf8"));
    const bprMap = Object.fromEntries(ueFull.records.map((r) => [r.BPR_CLASS, [r.BPR_ALPHA, r.BPR_BETA]]));
    assert.deepEqual(bprMap.expressway, [0.15, 4.0]);
    assert.deepEqual(bprMap.arterial, [0.2, 4.0]);
    assert.deepEqual(bprMap.collector, [0.25, 3.5]);
    assert.deepEqual(bprMap.local, [0.3, 3.0]);

    const balRes = JSON.parse(responses[3].result.content[0].text);
    assert.equal(balRes.ok, true);
    assert.equal(balRes.mode, "fratar_only");
    assert.equal(balRes.fratar.ok, true);
    assert.ok(fs.existsSync(balRes.balanced_od_csv));

    const rwRes = JSON.parse(responses[4].result.content[0].text);
    assert.equal(rwRes.ok, true);
    assert.equal(rwRes.connectors, 9);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("fitted scene profiles and learned_scorers.json drive make_taz and analysis_shortest_path", () => {
  const profilesDir = path.join(ROOT, "profiles");
  const scorersPath = path.join(profilesDir, "learned_scorers.json");
  assert.ok(fs.existsSync(scorersPath), "profiles/learned_scorers.json must exist");
  for (const name of ["cbd_high_density", "urban_mixed", "suburban_newtown", "river_barrier_corridor"]) {
    const p = path.join(profilesDir, `${name}.json`);
    assert.ok(fs.existsSync(p), `profile ${name}.json must exist`);
    const obj = JSON.parse(fs.readFileSync(p, "utf8"));
    assert.equal(obj.profile_name, name);
    assert.ok(obj.bpr_by_class && Object.keys(obj.bpr_by_class).length >= 4);
  }

  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "dsh-prof-"));
  try {
    const roadsPath = path.join(tmp, "roads.json");
    fs.writeFileSync(
      roadsPath,
      JSON.stringify({
        records: [
          { ID: 1, klass: "Arterial", lanes: 4, capacity: 2600, speed: 50, points: [[114.20, 22.70], [114.22, 22.70]] },
          { ID: 2, klass: "Arterial", lanes: 4, capacity: 2600, speed: 50, points: [[114.22, 22.70], [114.22, 22.72]] },
          { ID: 3, klass: "Expressway", lanes: 6, capacity: 5400, speed: 80, points: [[114.22, 22.72], [114.20, 22.72]] },
          { ID: 4, klass: "Arterial", lanes: 4, capacity: 2600, speed: 50, points: [[114.20, 22.72], [114.20, 22.70]] },
          { ID: 5, klass: "Collector", lanes: 2, capacity: 1200, speed: 35, points: [[114.21, 22.70], [114.21, 22.72]] },
          { ID: 6, klass: "Local", lanes: 2, capacity: 900, speed: 25, points: [[114.20, 22.71], [114.22, 22.71]] },
        ],
      }),
    );
    const stem = path.join(tmp, "prof_taz");
    const tazRes = runPy(MAKE_TAZ, [
      "--from-roads", roadsPath,
      "--profile", "urban_mixed",
      "--scorer", scorersPath,
      "--out", stem,
    ]);
    assert.equal(tazRes.ok, true);
    assert.equal(tazRes.profile, "urban_mixed");
    assert.equal(tazRes.scorer_used, true);
    assert.equal(tazRes.scorer_edge_applied, true);
    assert.ok(tazRes.internal_zones >= 1 && tazRes.internal_zones <= 2);
    assert.equal(tazRes.connector_stats.avoided_fallback_count, 0);

    const ueOut = path.join(tmp, "prof_ue.json");
    const ueRes = runPy(ANALYSIS, [
      "--taz", `${stem}.json`,
      "--profile", "river_barrier_corridor",
      "--auto-od", "2",
      "--method", "ue",
      "--out", ueOut,
    ]);
    assert.equal(ueRes.ok, true);
    assert.equal(ueRes.profile, "river_barrier_corridor");
    assert.ok(Math.abs(ueRes.bpr_table_used.bridge[0] - 0.2499) < 0.01);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});
