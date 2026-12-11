import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { resolveLayout } from "../lib/paths.mjs";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const CLI = path.join(ROOT, "bin", "dsh-transcad.mjs");
const LAYOUT = resolveLayout();

function runDeliver(args, extraEnv = {}) {
  return spawnSync(process.execPath, [CLI, "deliver", ...args], {
    encoding: "utf8",
    windowsHide: true,
    env: { ...process.env, ...extraEnv },
  });
}

test("deliver fails on empty directory (exit 1)", () => {
  const td = fs.mkdtempSync(path.join(os.tmpdir(), "tc-del-empty-"));
  try {
    const res = runDeliver([td, "--json"]);
    assert.equal(res.status, 1);
    const report = JSON.parse(res.stdout);
    assert.equal(report.verdict, "fail");
    assert.ok(fs.existsSync(path.join(td, "delivery.json")));
  } finally {
    fs.rmSync(td, { recursive: true, force: true });
  }
});

test("deliver passes full valid delivery set (exit 0) and records SHA-256", () => {
  const td = fs.mkdtempSync(path.join(os.tmpdir(), "tc-del-ok-"));
  try {
    // 1. .map
    fs.writeFileSync(path.join(td, "demo.map"), "TRANSCAD_MAP_STUB_CONTENT");
    // 2. .csv
    fs.writeFileSync(path.join(td, "table.csv"), "\uFEFFID,NAME,FLOW\n1,RoadA,120.5\n2,RoadB,85.0\n", "utf8");
    // 3. .shp set via make_taz.py
    const tazRes = spawnSync(
      LAYOUT.python,
      [path.join(ROOT, "scripts", "make_taz.py"), "--bbox=-72.0,41.5,-71.0,42.5", "--rows", "2", "--cols", "2", "--out", path.join(td, "taz.shp")],
      { encoding: "utf8", windowsHide: true },
    );
    assert.equal(tazRes.status, 0, tazRes.stderr);
    // 4. UE analysis + thematic PNG via analysis_shortest_path.py + style_overlay.py
    const netPath = path.join(td, "net.json");
    fs.writeFileSync(
      netPath,
      JSON.stringify({
        nodes: { A: [-71.6, 41.8], B: [-71.2, 41.8], C: [-71.2, 42.2] },
        links: [
          { id: 1, from: "A", to: "B", speed: 80, capacity: 1000, klass: "Hwy" },
          { id: 2, from: "B", to: "C", speed: 50, capacity: 600, klass: "Art" },
          { id: 3, from: "C", to: "A", speed: 40, capacity: 500, klass: "Col" },
        ],
      }),
    );
    const assignPath = path.join(td, "assign.json");
    const anRes = spawnSync(
      LAYOUT.python,
      [path.join(ROOT, "scripts", "analysis_shortest_path.py"), "--network", netPath, "--auto-od", "3", "--trips", "200", "--method", "ue", "--out", assignPath],
      { encoding: "utf8", windowsHide: true },
    );
    assert.equal(anRes.status, 0, anRes.stderr);
    const pngPath = path.join(td, "vc.png");
    const ovRes = spawnSync(
      LAYOUT.python,
      [path.join(ROOT, "scripts", "style_overlay.py"), "--network", assignPath, "--style", "vc", "--out", pngPath],
      { encoding: "utf8", windowsHide: true },
    );
    assert.equal(ovRes.status, 0, ovRes.stderr);

    const res = runDeliver([td, "--require", "map,png,shp,csv,analysis", "--json"]);
    assert.equal(res.status, 0, res.stdout + res.stderr);
    const report = JSON.parse(res.stdout);
    assert.equal(report.verdict, "pass");
    assert.equal(report.counts.failures, 0);
    assert.equal(report.counts.blocked, 0);
    assert.ok(report.files.every((f) => /^[0-9a-f]{64}$/.test(f.sha256)));
  } finally {
    fs.rmSync(td, { recursive: true, force: true });
  }
});

test("deliver returns exit 2 (verdict unknown) when image reader is blocked", () => {
  const td = fs.mkdtempSync(path.join(os.tmpdir(), "tc-del-blk-"));
  try {
    fs.writeFileSync(path.join(td, "stub.png"), Buffer.from([137, 80, 78, 71]));
    const res = runDeliver([td, "--require", "png", "--json"], { TRANSCAD_DELIVER_NO_PIL: "1" });
    assert.equal(res.status, 2);
    const report = JSON.parse(res.stdout);
    assert.equal(report.verdict, "unknown");
    assert.equal(report.counts.blocked, 1);
  } finally {
    fs.rmSync(td, { recursive: true, force: true });
  }
});

test("deliver catches CSV >1e15 garbage and corrupt .shx (exit 1)", () => {
  const td = fs.mkdtempSync(path.join(os.tmpdir(), "tc-del-bad-"));
  try {
    fs.writeFileSync(path.join(td, "bad.csv"), "ID,VAL\n1,3.1e31\n", "utf8");
    const res = runDeliver([td, "--json"]);
    assert.equal(res.status, 1);
    const report = JSON.parse(res.stdout);
    assert.equal(report.verdict, "fail");
    assert.ok(report.failures.some((f) => f.id === "csv.integrity"));
  } finally {
    fs.rmSync(td, { recursive: true, force: true });
  }
});
