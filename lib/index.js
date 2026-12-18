// The dsh plugin entry point.
//
// This package is a real cordis plugin, not a patch that runs a binary: dsh
// imports this module by package name, so nothing has to be on PATH. Paths and
// the Python interpreter are resolved here, at load time, from this file's own
// location plus ~/.dsh/transcad.json.
//
// apply() does three things and nothing else:
//   1. refuse platforms TransCAD cannot run on;
//   2. ask the registry whether TransCAD is installed and exposing its
//      automation server — the only authoritative check, and it launches nothing;
//   3. register one stdio MCP row that runs server/server.py with the Python
//      interpreter that actually owns pywin32 + Pillow.
//
// Registering only after the probe is what keeps a missing TransCAD from turning
// into a session with tools that cannot do anything.
import { spawnSync } from "node:child_process";
import path from "node:path";

import * as McpClient from "@deepseek-ai/dsh-mcp-client";

import { PKG, PKG_ROOT, exists, missingPieces, pickPython, resolveLayout } from "./paths.mjs";

export const name = "dsh-transcad";
// Wait for the same services the MCP client needs.
export const inject = McpClient.inject;

const LOG_PREFIX = "[dsh-transcad]";
const SERVER_NAME = "transcad";

function say(msg) {
  process.stderr.write(`${LOG_PREFIX} ${msg}\n`);
}

function listEnv(name) {
  return (process.env[name] || "")
    .split(",")
    .map((s) => s.trim().toLowerCase())
    .filter(Boolean);
}

// Registry-only probe: no COM, no pywin32, no launched application.
function detectTranscad(python) {
  const script = path.join(PKG_ROOT, "lib", "probe.py");
  if (!exists(script)) return null;
  let res;
  try {
    // This sits on dsh's startup path. Reading the registry takes
    // milliseconds; the budget is only for a cold interpreter, and a probe that
    // hangs must not hold the session.
    res = spawnSync(python, [script], { encoding: "utf8", timeout: 6000, windowsHide: true });
  } catch {
    return null;
  }
  if (res.status !== 0 || !res.stdout) return null;
  try {
    return JSON.parse(res.stdout.trim().split("\n").pop());
  } catch {
    return null;
  }
}

function serverConfig(layout) {
  return {
    serverName: SERVER_NAME,
    transport: "stdio",
    command: layout.python,
    args: [layout.serverPath],
    env: {
      // MCP stdio is UTF-8 on the wire; a cp936 console would corrupt every
      // non-ASCII path that comes back in an error message.
      PYTHONIOENCODING: "utf-8",
      PYTHONUTF8: "1",
      TRANSCAD_WORKDIR: layout.workDir,
      TRANSCAD_JOURNAL_DIR: layout.journalDir,
    },
    toolCallTimeoutMs: 240000,
    // A server that cannot start should say so, not retry in silence.
    failOnStartupError: true,
    reconnect: { enabled: true, initialDelayMs: 500, maxDelayMs: 30000, maxAttempts: 10 },
  };
}

export function apply(ctx) {
  if (PKG.os && !PKG.os.includes(process.platform)) {
    throw new Error(`${LOG_PREFIX} this bundle only runs on ${PKG.os.join(", ")}.`);
  }

  const disabled = listEnv("TRANSCAD_DISABLE");
  if (disabled.includes(SERVER_NAME) || disabled.includes("all")) {
    say("disabled by TRANSCAD_DISABLE; no MCP row registered");
    return;
  }

  const layout = resolveLayout();
  const missing = missingPieces(layout);
  if (missing.length > 0) {
    throw new Error(`${LOG_PREFIX} the package is incomplete, missing: ${missing.join(", ")}`);
  }

  const probe = detectTranscad(layout.python);
  const detected = Boolean(probe && probe.transcad && probe.transcad.installed);
  const assumed = listEnv("TRANSCAD_ASSUME").includes(SERVER_NAME);

  if (!detected && !assumed) {
    // Not an error: `dsh-transcad doctor` and `plan` still work without any
    // TransCAD install, and failing plugin load would take that away.
    say(
      "TransCAD is not installed on this machine (no TransCAD.AutomationServer in the registry). " +
        "No MCP row registered; `node bin/dsh-transcad.mjs doctor` explains what was looked for. " +
        "Set TRANSCAD_ASSUME=transcad if the registry probe is wrong.",
    );
    return;
  }
  if (!detected) say("forced on by TRANSCAD_ASSUME");

  // A configured interpreter that cannot import pywin32 would start the server
  // and fail on the first call. Say it now, at load time, in one line.
  const python = pickPython(undefined, { refresh: true });
  if (python !== layout.python) {
    layout.python = python;
  }
  if (process.env.TRANSCAD_SKIP_PYTHON_PROBE !== "1") {
    const check = spawnSync(python, ["-c", "import win32com.client, PIL, numpy"], {
      encoding: "utf8",
      timeout: 8000,
      windowsHide: true,
    });
    if (check.status !== 0) {
      const detail = String(check.stderr || "").trim().split("\n").pop();
      throw new Error(
        `${LOG_PREFIX} the selected Python cannot drive TransCAD: ${python}\n${detail}\n` +
          `Install the dependencies into it:\n  "${python}" -m pip install -r "${path.join(PKG_ROOT, "requirements.txt")}"\n` +
          `Or pin a working interpreter in ${layout.configFile} as {"python": "<path>"}.`,
      );
    }
  }

  ctx.plugin(McpClient, serverConfig(layout));
  say(
    `registered ${SERVER_NAME} (python ${python}, server ${path.relative(PKG_ROOT, layout.serverPath)}, ` +
      `work dir ${layout.workDir})`,
  );
}
