import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { buildHookPayload } from "../scripts/antigravity-preflight.mjs";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const readJson = (rel) => JSON.parse(fs.readFileSync(path.join(ROOT, rel), "utf8"));

test("package.json files whitelist includes all runtime dependencies", () => {
  const pkg = readJson("package.json");
  for (const required of [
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
  ]) {
    assert.ok(pkg.files.includes(required), `missing ${required} in package.json files`);
  }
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
