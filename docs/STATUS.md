# Status — dsh-transcad

Updated 2026-12-08 · version 0.24.1 · 58 tools · 55 plan steps
Engine measured on: TransCAD 6.0 (build 6030), Windows, `C:\Program Files (x86)\TransCAD 6.0\tcw.exe`

This page is the one-screen answer to "what can this plugin actually do". Every claim
below is a measurement, not a guess; the long-form evidence lives in
[docs/MACRO-ROUTE.md](MACRO-ROUTE.md) and [docs/coverage.json](coverage.json).

## Regression check

`_sandbox\audit_recheck.py` replays the twelve defects from the original audit and
asserts the current behaviour: **12 / 12 pass** (2026-12-07 13:5x).

Two cases had to be repaired on the test side, not the product side:

- the P0-2 case reused fixed layer names, so a second run hit `Duplicate layer.`
- the P0-2 case let the auto-resolution call run after the explicit call had already
  taken the `.dbd` write lock (one `AddLayer` per file per session)

Both are recorded in the script comments so the next person does not re-diagnose them.

| Audit item | Fix | Evidence |
| --- | --- | --- |
| P0-1 no creation path | documented + composition path | `CAPABILITIES.rejected_by_this_build` |
| P0-2 `AddLayer` arity | 5-arg contract, `.des` auto-resolve | `tc_add_layer` returns `layer_in_file_source` |
| P0-3 `.map`-only `OpenMap` | `MAP_EXTENSIONS`, named failure | `kind: unsupported_file_type` |
| P0-4 one COM code, four causes | `ERROR_KINDS` + `classify()` | `error_kinds` in `tc_inspect` |
| P1-1 query | measured rejection + dialect table | `measured.bodies_tried` |
| P1-2 relative path to profile | `resolve_path()` + `path_info` | `base` / `outside_workdir` |
| P1-3 `tc_signature` string | `min` / `max` integers | `"4 to 5,"` → `4, 5` |
| P1-4 `maps: []` | live `GetMapNames` | `maps_source` |
| P1-5 no reuse / no recycle | `reuse`, `tc_close_all_maps` | `reused: true/false` |
| P2-1 verified over-claimed | per-input-type notes | `GetMapLayers` entry |
| P2-2 plan expressiveness | 55 step tools | `PLAN_TOOLS` |
| P2-3 no GUI support | `tc_activate` / `tc_screenshot` / `tc_gui_capture` | `foreground`, PNG stats |

## Latest round — imagery → zones → map (0.24.1)

The last open todo was "the mosaic is never consumed by the zones". It is a measured chain
now, and running it surfaced a second defect behind it.

| Step | Call | Evidence |
| --- | --- | --- |
| imagery in | `tc_fetch_tiles` | 512×512 mosaic, 36 006 colours, `mosaic.json` carrying the bounds |
| trace roads | `tc_raster_to_lines(mask="dark")` | 367 polylines (`mask="roads"` only 9 — that mask is for light basemaps) |
| cut zones | `tc_make_taz(geo=…, roads=…)` | 16 zones, 16 centroids, **16 connectors**; `bbox` identical to the mosaic bounds |
| into the engine | `tc_import_shapefile` → `tc_add_layer` ×3 | all three `rendering: ok`; 3 182 px changed in the exported image |

That run exposed the zone layer arriving with **12 of 16 records**. The cause was ring
winding, not geometry: the generator wrote counter-clockwise outer rings (GeoJSON's
convention), the engine logged `Detected inside-out topology`, then dissolved the shared
edges. `make_taz.py::clockwise()` and `json_to_shp.py::orient_rings()` now write
ESRI-correct rings, so a 4×4 grid imports as 16 records with and without `gap`, and three
standard CCW GeoJSON polygons import as 3. Details: [方法与陷阱.md](方法与陷阱.md) §12.4–12.6.

## What you can drive today

Groups are the way a task arrives in practice, not the order of implementation.

| Task | Tools | Verified behaviour |
| --- | --- | --- |
| Open / inspect a drawing | `tc_open_map` `tc_list_layers` `tc_layer_info` `tc_status` | `.map` only; live window list; 27-record county layer reads in one call |
| Compose a new drawing | `tc_add_layer` `tc_rename_layer` `tc_save_map` | clone a `.map`, add `.dbd` layers, save under a new name |
| Frame the view | `tc_zoom` `tc_zoom_scope` `tc_frame_layer` | `ZoomMap(map, factor)` 0.45–400; scope framing by `GetLayerScope` |
| Draw graphics on the map | `tc_annotate_line` `tc_area_draw` `tc_area_drop` | post-call image diff proves pixels changed; handles returned for removal |
| Import geometry | `tc_import_shapefile` `tc_draw_features` `tc_draw_network` | `.shp` → `.dbd` family; **attributes are dropped**, schema is `ID/Length/Dir` |
| Read data | `tc_layer_records` `tc_records` `tc_layer_info` | fields + counts always; row bodies blocked (see below) |
| Export data | `tc_export_table` | layer → CSV (37 columns) and matrix → CSV, cross-checked against `tc_matrix_cell` |
| Run analysis | `tc_route` `tc_route_between` `tc_analysis` | shortest path + all-or-nothing assignment, `link_trips_assigned`, max V/C |
| Build zones | `tc_make_taz` | grid or polygon TAZ + centroids + connectors; `geo` from `tc_fetch_tiles` makes the grid inherit the imagery bounds, and every ring is wound clockwise so a 4×4 grid arrives as 16 records (not 12) |
| Turn imagery into vectors | `tc_fetch_tiles` `tc_calibrate_image` `tc_geo_pixels` `tc_raster_to_lines` | georeferenced mosaic, bore-sight calibration, centre-line tracing |
| Finish a sheet | `tc_image_text` `tc_export_image` | title/subtitle/footer composited in pixels; BITMAP/PNG/JPEG/GIF/TIFF |
| Watch the GUI | `tc_activate` `tc_screenshot` `tc_gui_capture` `tc_gui_show` `tc_dialogs` | foreground bool, PrintWindow capture, watchdog log |
| Escape hatch | `tc_call` `tc_signature` `tc_functions` `tc_macro` `tc_macro_build` `tc_run_macro` | any GISDK function by name, with arity and classified errors |

## Blocked in this build — with the sentence that proves it

These are "refused on the paths tried", not "impossible in TransCAD".

| Capability | Evidence | Workaround |
| --- | --- | --- |
| new map from scratch | `Scope(...)` → `The Python instance can not be converted to a COM object` (9 forms); `CreateGeoFile` → `Function undefined.` | clone a `.map` |
| `AddRecord` / `AddRecords` | layer + field-pair reaches the database and answers `dberr, 901`, after which even `tc_ping` fails | import geometry, or read with `tc_export_table`; both are in `CRASHY_FUNCTIONS` |
| `CreateTheme` / `ShowTheme` | theme objects build but never attach: `SaveMap` writes 106 034 bytes with and without one, and themed vs base exports are byte-identical (213 004 B / 3 126 colours) | `tc_image_text` labels |
| `CreateMatrix` | 11 shapes: `Bad row index specification.` / `Required option 'File Name' is missing.` | write the `.mtx` outside, read with `tc_matrix_values` |
| `OpenTable` | nine table-spec shapes (`layer`, `View\|layer`, `file\|View\|layer`, table types) all answer `Invalid table specification array.` | `tc_export_table` |
| `CreateFigure` | any second argument except a literal `null` wedges the automation RPC (recovered by `tc_reset` + restart) | `tc_image_text` / `tc_export_image` |
| `PrintMap` | side effect (real printer / modal), deliberately never probed | `tc_export_image` |
| record bodies | `GetRecordValues` needs a handle from a selection, and `SelectByQuery` answers `returned an error. (0)` for 9 dialects | fields + counts, or CSV export |
| geometry primitives | `CreatePoint` / `CreateLine` / `CreateFeature` undefined; `AddPoints` / `DrawLine` need a COM view object | `ImportShapefile` |
| style functions | `SetLineStyle` rejects every second argument; `SetLineWidth` → `returned an error. (1)` | colours via annotation tools |
| projection control | `SetProjection(view, 'LatLong')` → `returned an error. (0)` | local metric projection in callers |

## Untested on purpose

`AddMenuItem` and `RunDbox` change the TransCAD UI: both are recorded as `untested` in
`tc_functions` and are not exercised by any probe, so the plugin never leaves the host
in a state a human has to click out of. Their sibling `ShowDbox` was called once from
the automation client and answered `RPC server is busy (0x80010105)`, which is why it is
`blocked` rather than `untested`.

## Recovery playbook

Escalate in this order — each level costs more than the one before it.

1. **Modal dialogue** — `tc_dialogs(action="list")` shows what the watchdog caught; `sweep` clears it.
2. **Lock** — a data set is held by another window/process: `tc_close_all_maps`, then retry.
3. **Hang** — a call that never returns wedges the RPC: `tc_reset`, then retry.
4. **Stale connection** — restart `server.py` (the MCP client respawns it) and re-run `tc_set_search_path`.
5. **Damaged workspace** — `dberr, 901` on everything including `tc_ping`: kill `tcw.exe`, restart, `tc_reset`.
   Data files are untouched by this; verify with timestamps before suspecting data.

## Verify it yourself

```powershell
# MCP handshake, tool count, one live render
& "C:\Users\ZZ\cad-agents\venv-autocad\Scripts\python.exe" -X utf8 `
  "C:\Users\ZZ\Desktop\插件\dsh-transcad\server\selftest.py"

# doctor: probe registry, python, server.py, skill
node "C:\Users\ZZ\Desktop\插件\dsh-transcad\bin\dsh-transcad.mjs" doctor

# the twelve audit defects
& "C:\Users\ZZ\cad-agents\venv-autocad\Scripts\python.exe" -X utf8 `
  "C:\Users\ZZ\Desktop\插件\_sandbox\audit_recheck.py"
```

The authoritative function-level matrix is `tc_functions` (`status` filter accepts
`ready` / `macro` / `blocked` / `untested` / `undefined`): currently
**ready 50 · macro 10 · blocked 20 · untested 2 · undefined 10** over 92 GISDK names.
