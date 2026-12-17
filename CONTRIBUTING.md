# Contributing to `dsh-transcad`

This guide defines the commit granularity, PR review guardrails, verification gates, and pre-release desktop smoke checks for `dsh-transcad` (borrowing Conventional Commits and MCP community SSOT / atomic-PR practices).

---

## 1. Atomic Commit & PR Scope Policy

Large monolithic commits that mix packaging, security defaults, modeling math, COM bridges, and docs make code review, `git bisect`, and `git revert` unreliable. Follow these boundaries:

### Commit Message Format (Conventional Commits)

```text
<type>(<scope>): <imperative summary>
```

Allowed types: `feat`, `fix`, `perf`, `refactor`, `test`, `docs`, `ci`, `chore`, `security`.

Recommended scopes (one scope per commit):
- `packaging`: `pyproject.toml`, `requirements.txt`, `package.json`, `lib/paths.mjs`, `bin/dsh-transcad.mjs`
- `sandbox`: `server/context.py`, `server/registry.py`, tool `resolve_path(..., kind=...)` enforcement
- `ssot`: `LICENSE`, `scripts/sync_metadata.py`, `docs/coverage.json`, `docs/COVERAGE.md`, `docs/STATUS.md`, `README.md`
- `com`: `server/driver/com.py`, `server/driver/ui.py`, `gisdk/tc_lib.rsc`, `test/test_com_bridge_mock.py`
- `engine`: `engine/*`, `test/fixtures/golden_ue.json`, `test/test_golden_and_perf.py`
- `planner`: `profiles/*`, `scripts/fit_plugin_params.py`, `test/planner-regression.test.mjs`
- `ci` / `governance`: `.github/*`, `CONTRIBUTING.md`

### PR Size & Layering Rules

1. **One atomic concern per PR**: do not combine security policy changes, numerical solver changes, COM bridge changes, and unrelated doc rewrites in the same PR.
2. **Target diff budget**: keep production code changes under **~400 lines per PR** (excluding fixtures/datasets). Split larger initiatives into stacked atomic PRs where every commit keeps CI green and is independently `git revert`-safe.
3. **TDD & evidence first**: bug fixes and security hardening must include a regression test that reproduces the failure before the fix.

---

## 2. Mandatory Invariants (Never Regress)

- **Secure-by-default**:
  - `safe_mode_enabled()` (`server/registry.py`) MUST default to `True` (blocking `tc_call`, `tc_macro`, `tc_run_macro`, `tc_macro_build` unless `TRANSCAD_ALLOW_RAW_EXEC=1` or `TRANSCAD_SAFE_MODE=0`).
  - `strict_workdir_enabled()` (`server/context.py`) MUST default to `True`. Every mutating/writing path MUST call `resolve_path(..., kind="out")` or `resolve_path(..., kind="rw")` so `TRANSCAD_ALLOWED_READ_DIRS` can never be written to.
- **SSOT zero-drift**: after changing versions, tool schemas, GISDK macros, or `docs/coverage.json`, run `python scripts/sync_metadata.py --write` followed by `python scripts/sync_metadata.py --check`.
- **Monotonic numerical & generalization floors**: never relax `test/fixtures/golden_ue.json` tolerances, `UE_FLOORS`, or live 5-fold CV / LOCO gates in `test/planner-regression.test.mjs` to hide regressions.

---

## 3. Local & CI Verification Matrix

### Tier 1 — Offline + Headless Mock-COM Gate (Mandatory on Every PR)

Runs cleanly on both `windows-latest` and headless `ubuntu-latest` (without TransCAD or `pywin32`):

```powershell
# 1. SSOT metadata & documentation drift gate
python scripts/sync_metadata.py --check

# 2. Native Python unit, red-team, Fake-COM contract, and Golden UE/perf tests
npm run test:py

# 3. Offline packaging, delivery gate, discovery, TAZ-UE, engine backend & planner Gate 1-4
npm test

# 4. MCP stdio handshake (full 54-tool & search 4-tool modes)
npm run test:serve

# 5. Package tarball whitelist audit
npm pack --dry-run
```

> **Windows PowerShell 5.1 note**: do not use `&&` / `||`; chain commands with `;` and check `$LASTEXITCODE`. If sandboxed `npm pack` hits `AppData\Local\npm-cache` `EPERM`, pass `--cache <temp-dir>`.

### Tier 2 — Pre-Release Live TransCAD 6.0 Desktop Smoke Checklist

Required before tagging a release or merging changes to `server/driver/com.py`, `server/driver/ui.py`, `gisdk/tc_lib.rsc`, `server/tools/map_layers.py`, `server/tools/matrix.py`, or `tc_project` COM bridge actions:

- [ ] `node bin/dsh-transcad.mjs doctor` passes all registry, Python (`win32com.client`, `PIL`, `numpy`), `rscc.exe`, and MCP handshake checks.
- [ ] `python -X utf8 server/selftest.py` passes on TransCAD 6.0 Build 6030 with zero unhandled modal dialogs (`tc_dialogs`).
- [ ] Live `.dbd` → `tc_project(action="import_dbd")` verified (FFB CSV merge with 0 `>1e15` garbage hits + topology `ok: true`).
- [ ] Live `export_mtx` ↔ `import_mtx` (`CreateMatrixFromView`, arbitrary non-contiguous IDs + multi-core) verified with `0.0` roundtrip diff.
- [ ] Live map export verified with pixel diff (`changed > 0`, non-blank image stats).
- [ ] Any newly discovered TransCAD 6.0 engine boundary or quirk recorded in `docs/LIVE-BRIDGE-ISSUES.md` and `docs/coverage.json`.
