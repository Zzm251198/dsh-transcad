## Summary

<!-- Briefly describe what this PR changes and which single atomic layer it belongs to. -->

- **Layer / Scope** (check one primary layer; split if touching unrelated layers):
  - [ ] `packaging` (`pyproject.toml` / `requirements.txt` / `package.json` / CLI installer)
  - [ ] `sandbox` (`server/context.py` / `server/registry.py` / path & safe-mode enforcement)
  - [ ] `ssot` (`LICENSE` / `scripts/sync_metadata.py` / docs / `docs/coverage.json`)
  - [ ] `com` (`server/driver/` / `gisdk/tc_lib.rsc` / `test/test_com_bridge_mock.py`)
  - [ ] `engine` (`engine/` / `test/fixtures/golden_ue.json` / `test/test_golden_and_perf.py`)
  - [ ] `planner` (`profiles/` / `scripts/fit_plugin_params.py` / `test/planner-regression.test.mjs`)
  - [ ] `ci` / `governance` (`.github/` / `CONTRIBUTING.md`)

## Security & Invariant Check

- [ ] Secure-by-default preserved (`safe_mode=True` and `strict_workdir=True` by default).
- [ ] Every new/edited file-writing or mutating tool path passes `resolve_path(..., kind="out" | "rw")`.
- [ ] No sensitive files (`.env.local`, credentials, user-specific paths) introduced.
- [ ] No numeric / CV / LOCO / Golden UE regression floors were lowered.

## Verification Evidence (Exact Commands & Exit Codes)

<!-- Paste actual command outputs / exit codes from this branch. Mark unrun desktop checks explicitly as "未验证 / N/A". -->

- [ ] `python scripts/sync_metadata.py --check` — exit code:
- [ ] `npm run test:py` — exit code & test count:
- [ ] `npm test` — exit code & test count:
- [ ] `npm run test:serve` — exit code:
- [ ] `npm pack --dry-run` — exit code & file count:
- [ ] **Live TransCAD 6.0 Smoke** (`doctor` / `server/selftest.py`, required if COM/GISDK touched):

## Rollback Plan

- [ ] This PR is self-contained and cleanly reversible via `git revert <sha>` without breaking manifests, SQLite schemas, or SSOT checks.
