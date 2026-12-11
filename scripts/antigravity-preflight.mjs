import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const cli = path.resolve(here, "..", "bin", "dsh-transcad.mjs");

function sameFile(a, b) {
  const norm = (p) => {
    let resolved = path.resolve(p);
    try {
      resolved = fs.realpathSync(resolved);
    } catch {}
    return process.platform === "win32" ? resolved.toLowerCase() : resolved;
  };
  return norm(a) === norm(b);
}

export function formatPreflightResult(res) {
  if (res.error) {
    return {
      ok: false,
      summary: `[dsh-transcad] preflight check could not run: ${res.error.message}`,
    };
  }
  const lines = `${res.stdout || ""}\n${res.stderr || ""}`
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter(Boolean);
  const bad = lines.filter((l) => /^(FAIL|WARN|MISSING)\b/.test(l) || l.startsWith("[dsh-transcad] FAIL"));
  if (res.status === 0 && bad.length === 0) {
    return { ok: true, summary: "" };
  }
  const summary =
    bad.length > 0
      ? `[dsh-transcad] preflight warnings:\n${bad.join("\n")}\nRun: node "${cli}" doctor`
      : `[dsh-transcad] preflight failed (exit ${res.status ?? 1}). Run: node "${cli}" doctor`;
  return { ok: false, summary };
}

export function buildHookPayload(res) {
  const { ok, summary } = formatPreflightResult(res);
  if (ok) {
    return { injectSteps: [] };
  }
  return {
    injectSteps: [
      {
        systemMessage: {
          systemMessage: summary,
        },
      },
    ],
  };
}

function runPreflight() {
  return spawnSync(process.execPath, [cli, "doctor", "--plugin", "--host", "antigravity"], {
    encoding: "utf8",
    timeout: 50000,
    env: { ...process.env, TRANSCAD_HOST: "antigravity" },
    stdio: ["ignore", "pipe", "pipe"],
  });
}

if (process.argv[1] && sameFile(process.argv[1], fileURLToPath(import.meta.url))) {
  let payload;
  try {
    payload = buildHookPayload(runPreflight());
  } catch (err) {
    payload = {
      injectSteps: [
        {
          systemMessage: {
            systemMessage: `[dsh-transcad] preflight error: ${err instanceof Error ? err.message : String(err)}`,
          },
        },
      ],
    };
  }
  process.stdout.write(`${JSON.stringify(payload)}\n`);
  process.exit(0);
}
