// Resolve every path and interpreter this package needs, from the package's own
// location plus one small JSON file under ~/.dsh.
//
// The one thing that is genuinely machine-specific is which Python owns
// pywin32 (for COM) and Pillow (for image verification). That is discovered by
// asking each candidate interpreter to import both modules; the winner is
// memoised for the process and can be pinned in ~/.dsh/transcad.json.
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

export const PKG_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
export const PKG = JSON.parse(fs.readFileSync(path.join(PKG_ROOT, "package.json"), "utf8"));

export const DSH_HOME = process.env.DSH_HOME || path.join(os.homedir(), ".dsh");
export const CONFIG_FILE = path.join(DSH_HOME, "transcad.json");

export function exists(p) {
  try {
    return fs.existsSync(p);
  } catch {
    return false;
  }
}

export function readConfig() {
  try {
    return JSON.parse(fs.readFileSync(CONFIG_FILE, "utf8"));
  } catch {
    return null;
  }
}

export function writeConfig(cfg) {
  fs.mkdirSync(path.dirname(CONFIG_FILE), { recursive: true });
  fs.writeFileSync(CONFIG_FILE, JSON.stringify(cfg, null, 2) + "\n", "utf8");
}

function firstDriveWithFile(files, existsSync = fs.existsSync) {
  for (const drive of ["D:", "E:", "F:"]) {
    for (const file of files) {
      try {
        if (existsSync(path.join(drive + "\\", file))) return drive + "\\";
      } catch {}
    }
  }
  return null;
}

export function defaultWorkDir({ platform = process.platform, homedir = os.homedir } = {}) {
  // Same instinct as the CAD kit: a data drive when there is one, the home
  // directory otherwise. TransCAD work is mostly reading .map/.bin datasets, so
  // keeping the journals off the system drive matters more than the path shape.
  if (process.env.TRANSCAD_WORKDIR) return process.env.TRANSCAD_WORKDIR;
  if (platform === "win32") {
    const drive = firstDriveWithFile(["TransCAD", "transcad-data"]);
    if (drive) return path.join(drive, "TransCAD");
  }
  return path.join(homedir(), "TransCAD");
}

// Interpreter candidates, most specific first. A venv built by the AutoCAD half
// of the CAD kit already carries pywin32, so it is a good place to look.
export function pythonCandidates(cfg = {}) {
  const out = [];
  const push = (p) => {
    if (p && !out.includes(p)) out.push(p);
  };
  push(process.env.TRANSCAD_PYTHON);
  push(cfg.python);
  push(process.env.TRANSCAD_PYTHON_VENV);
  const home = os.homedir();
  for (const venv of ["venv-autocad", "venv-solidworks", "venv-transcad"]) {
    for (const base of [path.join(home, "cad-agents"), path.join(home, "transcad-agents")]) {
      push(path.join(base, venv, "Scripts", "python.exe"));
    }
  }
  push(path.join(process.env.LOCALAPPDATA || "", "Programs", "Python", "Python311", "python.exe"));
  push(path.join(process.env.LOCALAPPDATA || "", "Programs", "Python", "Python312", "python.exe"));
  push(path.join(process.env.ProgramFiles || "C:\\Program Files", "Python311", "python.exe"));
  push("python");
  push("py");
  return out;
}

const PROBE = "import win32com.client, PIL, numpy; print('ok')";
let cachedPython;

// Ask an interpreter to import what the server needs. This is the only reliable
// test: the same machine can carry three Pythons and only one of them can talk
// to COM.
export function probePython(candidate, { timeout = 8000 } = {}) {
  if (!candidate) return false;
  if (candidate !== "python" && candidate !== "py" && !exists(candidate)) return false;
  try {
    const res = spawnSync(candidate, ["-c", PROBE], { encoding: "utf8", timeout });
    return res.status === 0 && String(res.stdout || "").includes("ok");
  } catch {
    return false;
  }
}

export function pickPython(cfg = readConfig() || {}, { refresh = false } = {}) {
  if (!refresh && cachedPython) return cachedPython;
  if (process.env.TRANSCAD_SKIP_PYTHON_PROBE === "1") {
    cachedPython = process.env.TRANSCAD_PYTHON || (cfg && cfg.python) || "python";
    return cachedPython;
  }
  const candidates = pythonCandidates(cfg);
  for (const candidate of candidates) {
    if (probePython(candidate)) {
      cachedPython = candidate;
      return candidate;
    }
  }
  // Nothing answered: return the configured or first candidate so the failure is
  // reported by the server itself, with its own import error, instead of here.
  cachedPython = (cfg && cfg.python) || candidates[0] || "python";
  return cachedPython;
}

export function resolveLayout(overrides = {}) {
  const cfg = readConfig() || {};
  const workDir = path.resolve(
    overrides.workDir || process.env.TRANSCAD_WORKDIR || cfg.workDir || defaultWorkDir(),
  );
  const layout = {
    workDir,
    journalDir: path.join(workDir, "runs"),
    dataDir: path.join(workDir, "data"),
    exportDir: path.join(workDir, "export"),
    serverPath: path.join(PKG_ROOT, "server", "server.py"),
    selftestPath: path.join(PKG_ROOT, "server", "selftest.py"),
    skillDir: path.join(PKG_ROOT, "skills", "transcad-automation"),
    configFile: CONFIG_FILE,
    python: overrides.python || pickPython(cfg),
  };
  layout.skillFile = path.join(layout.skillDir, "SKILL.md");
  // Both are read by server.py at call time (macro library for every tc_macro*-backed
  // tool, coverage matrix for tc_functions); a package missing them loads fine and then
  // fails on the first call, so they are part of the completeness check.
  layout.macroLibrary = path.join(PKG_ROOT, "gisdk", "tc_lib.rsc");
  layout.coverageFile = path.join(PKG_ROOT, "docs", "coverage.json");
  layout.deliverPath = path.join(PKG_ROOT, "lib", "deliver.py");
  return layout;
}

export function missingPieces(layout) {
  const missing = [];
  if (!exists(layout.serverPath)) missing.push(layout.serverPath);
  if (!exists(layout.skillFile)) missing.push(layout.skillFile);
  if (!exists(layout.macroLibrary)) missing.push(layout.macroLibrary);
  if (!exists(layout.coverageFile)) missing.push(layout.coverageFile);
  if (!exists(layout.deliverPath)) missing.push(layout.deliverPath);
  return missing;
}
