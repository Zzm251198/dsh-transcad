#!/usr/bin/env node
// Operator CLI. The plugin itself never needs this file; it is the thing you run
// when a session has no TransCAD tools and you want to know why, or when you want
// to replay a drawing plan outside an agent.
//
//   node bin/dsh-transcad.mjs doctor            # every check, one line each
//   node bin/dsh-transcad.mjs probe             # raw registry probe JSON
//   node bin/dsh-transcad.mjs serve             # run the MCP server by hand
//   node bin/dsh-transcad.mjs plan plan.json    # execute a plan file, print the journal
//   node bin/dsh-transcad.mjs install [--pip]   # check deps, optionally pip install them
//   node bin/dsh-transcad.mjs config [--python <p>] [--workdir <d>]
import { spawn, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import {
  CONFIG_FILE,
  PKG,
  PKG_ROOT,
  exists,
  pickPython,
  probePython,
  pythonCandidates,
  readConfig,
  resolveLayout,
  writeConfig,
} from "../lib/paths.mjs";

const args = process.argv.slice(2);
const command = args[0] || "doctor";
const flag = (name) => {
  const at = args.indexOf(name);
  return at === -1 ? null : args[at + 1] ?? "";
};

function line(label, ok, detail = "") {
  const mark = ok === true ? "OK  " : ok === false ? "FAIL" : "    ";
  process.stdout.write(`${mark} ${label}${detail ? ": " + detail : ""}\n`);
}

function run(cmd, cmdArgs, opts = {}) {
  return spawnSync(cmd, cmdArgs, { encoding: "utf8", windowsHide: true, ...opts });
}

// --- JSON-RPC handshake over stdio, used by doctor and plan -------------------

class McpSession {
  constructor(layout) {
    this.child = spawn(layout.python, [layout.serverPath], {
      stdio: ["pipe", "pipe", "pipe"],
      windowsHide: true,
      env: {
        ...process.env,
        PYTHONIOENCODING: "utf-8",
        PYTHONUTF8: "1",
        TRANSCAD_WORKDIR: layout.workDir,
        TRANSCAD_JOURNAL_DIR: layout.journalDir,
      },
    });
    this.buffer = "";
    this.pending = new Map();
    this.nextId = 1;
    this.stderr = "";
    this.child.stdout.setEncoding("utf8");
    this.child.stdout.on("data", (chunk) => this.onData(chunk));
    this.child.stderr.on("data", (chunk) => {
      this.stderr += chunk;
    });
  }

  onData(chunk) {
    this.buffer += chunk;
    let at;
    while ((at = this.buffer.indexOf("\n")) !== -1) {
      const raw = this.buffer.slice(0, at).trim();
      this.buffer = this.buffer.slice(at + 1);
      if (!raw) continue;
      let msg;
      try {
        msg = JSON.parse(raw);
      } catch {
        continue;
      }
      const waiter = this.pending.get(msg.id);
      if (waiter) {
        this.pending.delete(msg.id);
        waiter(msg);
      }
    }
  }

  request(method, params = {}, timeoutMs = 60000) {
    const id = this.nextId++;
    const payload = JSON.stringify({ jsonrpc: "2.0", id, method, params }) + "\n";
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`${method} timed out after ${timeoutMs}ms`));
      }, timeoutMs);
      this.pending.set(id, (msg) => {
        clearTimeout(timer);
        if (msg.error) reject(new Error(`${method}: ${msg.error.message}`));
        else resolve(msg.result);
      });
      this.child.stdin.write(payload);
    });
  }

  async callTool(name, toolArgs = {}) {
    const result = await this.request("tools/call", { name, arguments: toolArgs }, 240000);
    const text = (result.content || []).map((c) => c.text).join("\n");
    let parsed;
    try {
      parsed = JSON.parse(text);
    } catch {
      parsed = { raw: text };
    }
    return { isError: Boolean(result.isError), payload: parsed };
  }

  async initialize() {
    return this.request("initialize", {
      protocolVersion: "2024-11-05",
      capabilities: {},
      clientInfo: { name: "dsh-transcad-cli", version: PKG.version },
    });
  }

  close() {
    try {
      this.child.stdin.end();
    } catch {}
    try {
      this.child.kill();
    } catch {}
  }
}

// --- commands -----------------------------------------------------------------

async function doctor() {
  const layout = resolveLayout();
  process.stdout.write(`dsh-transcad ${PKG.version}\n`);
  process.stdout.write(`package   ${PKG_ROOT}\n`);
  process.stdout.write(`work dir  ${layout.workDir}\n`);
  process.stdout.write(`config    ${CONFIG_FILE}${exists(CONFIG_FILE) ? "" : " (absent)"}\n\n`);

  line("platform is Windows", process.platform === "win32", process.platform);

  const probe = run(layout.python, [path.join(PKG_ROOT, "lib", "probe.py")], { timeout: 8000 });
  let probeJson = null;
  if (probe.status === 0 && probe.stdout) {
    try {
      probeJson = JSON.parse(probe.stdout.trim().split("\n").pop());
    } catch {}
  }
  const tc = probeJson && probeJson.transcad;
  line("registry probe ran", Boolean(tc), probe.status === 0 ? "" : String(probe.stderr || "").trim());
  if (tc) {
    line("TransCAD installed", tc.installed, tc.exe || (tc.installs || []).map((i) => i.display_name).join(", "));
    line("automation server registered", tc.automation, (tc.progids || []).join(", "));
  }

  process.stdout.write("\npython candidates\n");
  const cfg = readConfig() || {};
  for (const candidate of pythonCandidates(cfg)) {
    const ok = probePython(candidate);
    if (ok || candidate === layout.python) line(candidate, ok);
  }
  line("selected python", Boolean(layout.python), `${layout.python}${probePython(layout.python) ? "" : " (cannot import pywin32 + PIL)"}`);

  process.stdout.write("\nfiles\n");
  for (const file of [layout.serverPath, layout.skillFile]) {
    line(path.relative(PKG_ROOT, file), exists(file));
  }

  if (!probePython(layout.python)) {
    process.stdout.write("\nnext: node bin/dsh-transcad.mjs install --pip\n");
    return 1;
  }

  process.stdout.write("\nMCP handshake\n");
  const session = new McpSession(layout);
  try {
    const init = await session.initialize();
    line("initialize", true, `${init.serverInfo.name} ${init.serverInfo.version}`);
    const tools = await session.request("tools/list");
    line("tools/list", tools.tools.length > 0, `${tools.tools.length} tools`);
    const status = await session.callTool("tc_status");
    const p = status.payload || {};
    line("tc_status", !status.isError && p.connected, `connected=${p.connected} prog=${p.prog_id || "-"}`);
    if (p.program && p.program.executable) line("TransCAD executable", true, p.program.executable);
    const cap = await session.callTool("tc_inspect");
    const verified = Object.keys((cap.payload && cap.payload.capabilities && cap.payload.capabilities.verified_on_this_machine) || {});
    line("verified GISDK functions", verified.length > 0, verified.join(", "));
  } catch (error) {
    line("MCP handshake", false, error.message);
    if (session.stderr.trim()) process.stdout.write(session.stderr.trim() + "\n");
    return 1;
  } finally {
    session.close();
  }
  process.stdout.write("\nready: the plugin registers the row and the tools answer.\n");
  return 0;
}

async function plan() {
  const file = args[1];
  if (!file) {
    process.stderr.write("usage: dsh-transcad plan <plan.json>\n");
    return 2;
  }
  const spec = JSON.parse(fs.readFileSync(file, "utf8"));
  const layout = resolveLayout();
  const session = new McpSession(layout);
  try {
    await session.initialize();
    const result = await session.callTool("tc_plan_run", spec.steps ? spec : { steps: spec });
    process.stdout.write(JSON.stringify(result.payload, null, 2) + "\n");
    return result.isError ? 1 : 0;
  } finally {
    session.close();
  }
}

function serve() {
  const layout = resolveLayout();
  const child = spawn(layout.python, [layout.serverPath], { stdio: "inherit", windowsHide: true });
  child.on("exit", (code) => process.exit(code ?? 0));
}

function install() {
  const layout = resolveLayout();
  const candidate = flag("--python") || layout.python;
  line("interpreter", true, candidate);
  const before = probePython(candidate);
  line("pywin32 + Pillow importable", before);
  if (!before && args.includes("--pip")) {
    process.stdout.write(`\npip install pywin32 pillow into ${candidate}\n`);
    const res = run(candidate, ["-m", "pip", "install", "--upgrade", "pywin32", "pillow"], { stdio: "inherit" });
    if (res.status !== 0) {
      line("pip install", false, `exit ${res.status}`);
      return 1;
    }
    line("pywin32 + Pillow importable", probePython(candidate, { timeout: 15000 }));
  }
  const cfg = readConfig() || {};
  cfg.python = candidate;
  cfg.workDir = cfg.workDir || layout.workDir;
  writeConfig(cfg);
  line("wrote config", true, `${CONFIG_FILE} -> {"python": "${candidate}"}`);
  if (!args.includes("--pip")) {
    process.stdout.write("\nIf the import check failed above, run: node bin/dsh-transcad.mjs install --pip\n");
  }
  return before || args.includes("--pip") ? 0 : 1;
}

function config() {
  const cfg = readConfig() || {};
  if (flag("--python") !== null && flag("--python") !== "") cfg.python = flag("--python");
  if (flag("--workdir") !== null && flag("--workdir") !== "") {
    cfg.workDir = path.resolve(flag("--workdir"));
    fs.mkdirSync(cfg.workDir, { recursive: true });
  }
  if (Object.keys(cfg).length > 0) writeConfig(cfg);
  process.stdout.write(JSON.stringify({ file: CONFIG_FILE, config: cfg }, null, 2) + "\n");
  return 0;
}

function probeCommand() {
  const layout = resolveLayout();
  const res = run(layout.python, [path.join(PKG_ROOT, "lib", "probe.py")], { timeout: 8000 });
  process.stdout.write((res.stdout || "").trim() + "\n");
  if (res.stderr && res.stderr.trim()) process.stderr.write(res.stderr);
  return res.status ?? 0;
}

const commands = { doctor, plan, serve, install, config, probe: probeCommand };

(async () => {
  const handler = commands[command];
  if (!handler) {
    process.stderr.write(`unknown command: ${command}\nknown: ${Object.keys(commands).join(", ")}\n`);
    process.exit(2);
  }
  const code = await handler();
  process.exit(typeof code === "number" ? code : 0);
})().catch((error) => {
  process.stderr.write(String(error && error.stack ? error.stack : error) + "\n");
  process.exit(1);
});

// os is imported for parity with paths.mjs diagnostics; keep the linter quiet.
void os;
void PKG_ROOT;
