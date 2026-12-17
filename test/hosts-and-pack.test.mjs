import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { buildHookPayload } from "../scripts/antigravity-preflight.mjs";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const readJson = (rel) => JSON.parse(fs.readFileSync(path.join(ROOT, rel), "utf8"));

test("package.json files whitelist includes all runtime dependencies and LICENSE", () => {
  const pkg = readJson("package.json");
  for (const required of [
    "LICENSE",
    "bin/",
    "lib/",
    "server/",
    "engine/",
    "scripts/",
    "skills/",
    "gisdk/tc_lib.rsc",
    "docs/coverage.json",
    ".antigravity-plugin/",
    ".codex-plugin/",
    "mcp_config.json",
    ".mcp.json",
    "hooks.json",
    "cordis.patch.yml",
    "pyproject.toml",
    "requirements.txt",
  ]) {
    assert.ok(pkg.files.includes(required), `missing ${required} in package.json files`);
  }
  const licensePath = path.join(ROOT, "LICENSE");
  assert.ok(fs.existsSync(licensePath), "root LICENSE file must exist");
  const licenseText = fs.readFileSync(licensePath, "utf8");
  assert.match(licenseText, /MIT License/);
  assert.match(licenseText, /Permission is hereby granted, free of charge/);

  const pyproject = fs.readFileSync(path.join(ROOT, "pyproject.toml"), "utf8");
  assert.match(pyproject, new RegExp(`version\\s*=\\s*"${pkg.version.replace(/\./g, "\\.")}"`));
  assert.match(pyproject, /numpy>=/);
  assert.match(pyproject, /pillow>=/);
  const reqs = fs.readFileSync(path.join(ROOT, "requirements.txt"), "utf8");
  assert.match(reqs, /^numpy>=/m);
  assert.match(reqs, /^pillow>=/m);
});

test("SSOT metadata sync guard passes with zero drift across manifests, server, coverage, and docs", () => {
  const scriptPath = path.join(ROOT, "scripts", "sync_metadata.py");
  assert.ok(fs.existsSync(scriptPath), "scripts/sync_metadata.py must exist");
  const res = spawnSync("python", [scriptPath, "--check"], {
    cwd: ROOT,
    encoding: "utf8",
    windowsHide: true,
  });
  assert.equal(
    res.status,
    0,
    `sync_metadata.py --check failed (exit ${res.status}):\nSTDOUT:\n${res.stdout}\nSTDERR:\n${res.stderr}`,
  );
});

test("Antigravity plugin manifest, mcp_config.json and hooks.json obey host contracts", () => {
  const pkg = readJson("package.json");
  const agy = readJson(".antigravity-plugin/plugin.json");
  assert.equal(agy.name, pkg.name);
  assert.equal(agy.version, pkg.version);
  assert.equal("interface" in agy, false, "Antigravity closed schema must not contain Codex interface block");

  const mcp = readJson("mcp_config.json");
  assert.ok(mcp.mcpServers && mcp.mcpServers.transcad);
  const srv = mcp.mcpServers.transcad;
  assert.equal(srv.command, "node");
  assert.ok(srv.args.some((a) => a.includes("${PLUGIN_ROOT}")));
  assert.equal(typeof srv.timeoutSeconds, "number");
  assert.equal("type" in srv, false);
  assert.equal("startup_timeout_sec" in srv, false);

  const hooks = readJson("hooks.json");
  assert.ok(Array.isArray(hooks["transcad-preflight"].SessionStart));
  assert.equal(hooks["transcad-preflight"].SessionStart[0].type, "command");
});

test("Codex plugin manifest and .mcp.json align with package", () => {
  const pkg = readJson("package.json");
  const codex = readJson(".codex-plugin/plugin.json");
  const mcp = readJson(".mcp.json");
  assert.equal(codex.name, pkg.name);
  assert.equal(codex.version, pkg.version);
  assert.ok(mcp.mcpServers && mcp.mcpServers.transcad);
});

test("antigravity-preflight hook is silent when healthy and reports warnings when degraded", () => {
  const healthy = buildHookPayload({ status: 0, stdout: "OK   platform is Windows\nOK   server\\server.py\n", stderr: "" });
  assert.deepEqual(healthy, { injectSteps: [] });

  const degraded = buildHookPayload({ status: 1, stdout: "OK   platform\nFAIL selected python: missing pywin32\n", stderr: "" });
  assert.equal(degraded.injectSteps.length, 1);
  assert.match(degraded.injectSteps[0].systemMessage.systemMessage, /FAIL selected python/);
});

test("Repository governance files (CONTRIBUTING.md & PR template) enforce atomic commits and verification checklists", () => {
  const contribPath = path.join(ROOT, "CONTRIBUTING.md");
  const prTplPath = path.join(ROOT, ".github", "pull_request_template.md");
  assert.ok(fs.existsSync(contribPath), "CONTRIBUTING.md must exist");
  assert.ok(fs.existsSync(prTplPath), ".github/pull_request_template.md must exist");

  const contrib = fs.readFileSync(contribPath, "utf8");
  assert.match(contrib, /Conventional Commits/);
  assert.match(contrib, /sync_metadata\.py --check/);
  assert.match(contrib, /Live TransCAD 6\.0 Desktop Smoke/);

  const prTpl = fs.readFileSync(prTplPath, "utf8");
  assert.match(prTpl, /Rollback Plan/);
  assert.match(prTpl, /sync_metadata\.py --check/);
  assert.match(prTpl, /resolve_path/);
});
