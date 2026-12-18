# Verification record — dsh-transcad 0.1.0

All evidence below was produced on this machine, in this order, against the installed
TransCAD 6.0 (build 6030) desktop application.

## 1. Environment probe (no TransCAD start involved)

```
node bin\dsh-transcad.mjs doctor
```

| Check | Result |
| --- | --- |
| platform | win32 |
| registry probe | OK — `TransCAD.AutomationServer`, `TransCAD.AutomationServer2` registered |
| install | `C:\Program Files (x86)\TransCAD 6.0\tcw.exe` |
| python candidates | 4 of 4 import `win32com.client` + `PIL` |
| chosen interpreter | `C:\Users\ZZ\cad-agents\venv-autocad\Scripts\python.exe` |
| server + skill files | present |
| MCP handshake | `initialize` OK, `tools/list` = 21 tools |
| `tc_status` | `connected: true`, build 6030 |

## 2. Loaded by dsh as a bundle

`plugin_manager list_bundles` reports:

```json
{"name":"dsh-transcad","version":"0.1.0","source":"file:C:\\Users\\ZZ\\Desktop\\插件\\dsh-transcad",
 "enabled":true,"installed":true,
 "rows":[{"rowId":"dsh-transcad","moduleName":"dsh-transcad","entryId":"include:dsh-transcad"}]}
```

The running session gained twenty-one `mcp__transcad__*` tools, and the MCP server section
in the system prompt carries this server's own `instructions` text — proof that the plugin
registered a live stdio MCP row rather than merely being present on disk.

## 3. End-to-end drawing plan, executed through the plugin's MCP tools

`tc_plan_run`, journal `_sandbox/runs/run-20261206-193318-499.json`, run-level `ok: true`:

| # | Step | Result | Verification |
| --- | --- | --- | --- |
| 1 | `set_search_path` | search path set | `ok` |
| 2 | `set_units` | Miles | `ok` |
| 3 | `open_map` `DISPLAY.MAP` | `U.S. Counties:7`, 6 layers | `ok` |
| 4 | `layer_info County` | 36 fields, 27 records | — |
| 5 | `export_image` 1400x860 | 1400x859, 10117 colours, blank 0.6789 | `file_exists`, `min_colors`, `min_size`, `non_blank_ratio` |
| 6 | `zoom 0.35` | — | — |
| 7 | `redraw` | — | — |
| 8 | `export_image` 1400x860 | 1400x859, 3710 colours | + `changed` → 52107 px, ratio 0.6785 |
| 9 | `save_map` | 225625 bytes | `file_exists`, `min_bytes` |

Rendered evidence: `_sandbox/demo/08_runtime_full.png` (Boston–Hartford–Providence extent)
and `_sandbox/demo/09_runtime_zoom.png` (Providence at 0.35). Both inspected visually:
real geography, orange highway layer, place labels — not a blank bitmap.

## 4. Contract checks

| Case | Plan | Outcome |
| --- | --- | --- |
| state steps without products | `_sandbox/plans/contract_ok.json` | 6/6 green, `{"ok": true}` accepted |
| typo key `not_error` | `_sandbox/plans/contract_bad.json` | failed with `expect_key:not_error` + the legal key list |
| oversized window | `_sandbox/plans/clamp.json` | 1600x1200 requested → 1600x1061 actual, result carries `clamped{requested,actual,desktop,reason}` |

## 5. Reconnect

The running `server.py` process tree was killed; within a second the MCP client spawned
fresh processes (observed `19:33:14`, `19:33:15`) and the next tool call answered with the
newly edited code (it accepted `{"ok": true}`, which the previous build rejected). Editing
`server/server.py` therefore needs no dsh restart.

## 6. Round 2 — audit closure (v0.2.0)

`AddLayer` moved from `rejected_by_this_build` to verified: the 5-argument contract
`(map, layer, file.dbd, view_inside_dbd, null)` was measured, and composition
(open a base map → add a `.dbd` layer → redraw → export → save) was proven end to end.

| Check | Evidence |
| --- | --- |
| composition changes pixels | `NESOUTH.MAP` + `MAHighways.dbd`/`Highways`: 225531 → 465583 bytes, `changed_pixels 21603`, `changed_ratio 0.2813` |
| composition saved | `_sandbox/audit/composed.map`, 436259 bytes |
| error classification | 12 `kind` values; `CreateMap` → `missing_scope`, unknown name → `undefined_function`, bad arity → `wrong_arity` |
| relative path base | `work/relative_check.png` → `<workdir>\work\relative_check.png` with `path_info.rebased_from_cwd: true` |
| idempotent open | `reuse: true` returns the same window (`reused: true`); `reuse: false` yields `:2` |
| maps are real | `tc_status.maps` from `GetMapNames`, with `maps_source` |
| new tools live | stdio `tools/list` = 24 tools incl. `tc_activate`, `tc_screenshot`, `tc_close_all_maps`; `tc_close_all_maps` closed `New England Counties` and reported `open_after: []` |
| window targeting | foreground window title contains "TransCAD" (the audit document), `foreign_windows_matched: 0`, `aimed_at_foreign_window: false` |

Full per-item回执: [AUDIT-CLOSURE.md](AUDIT-CLOSURE.md). Recheck script:
`_sandbox/audit_recheck.py` → `_sandbox/audit_recheck.json`, 12/12 pass.

## 7. Round 3 — the GUI surface (v0.2.2)

The window was never missing, only hidden: `tcFrame` (pid of `tcw.exe`) reported
`visible: false` with a valid rect `[26,26,1466,779]`. Two tools now expose it.

| Check | Evidence |
| --- | --- |
| `tc_gui_show` on a hidden frame | `visible: true`, `foreground_unchanged: true`, 17 top-level windows listed for `tcw.exe` |
| `tc_gui_capture` without focus | `print_window: true`, 1440×753, 1195 colours, `bytes 68720` — matches `_sandbox/gui/runtime_capture.png` |
| capture inside a plan | `tc_plan_run` 3/3 green (`list_layers` → `gui_show` → `gui_capture` with `min_colors`/`min_size`), journal `run-20261206-202644-725.json` |
| why not full GUI automation | `GetMenu` null (no menu bar), `ShowDbox` → `0x80010105 RPC server is busy`, `RunUIMacro`/`RunMacro` not GISDK functions, coordinate clicks land on the chat window |
| what the engine still refuses | `createNetwork` → `Cannot create file <layer>, location might be read-only.` (it builds its own `.dbd` while the layer file is held by the open map) |

Details and the two ctypes traps (`HBITMAP` truncation, `GetWindowRect` argtypes):
[GUI-HYBRID.md](GUI-HYBRID.md).

## 8. Known non-goals of this build

`CreateMap` (needs a native Scope), `SelectByQuery` (semantic layer dead), record-body reads
(row handles need a selection), `AddAnnotation`, `CreateTheme`, `CreateTable`, and the
geometry/style primitives are refused by the engine over late binding; `tc_inspect` returns
the verbatim errors so a session does not retry them. There is no headless rasteriser — the
map window is the export surface. From-scratch drawing is replaced by composition.
