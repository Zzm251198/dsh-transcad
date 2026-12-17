# Status — dsh-transcad

<!-- SSOT:BEGIN status_header -->
Version `0.31.1` · `54` tools (`4` in Discovery search mode: `49,202 B` → `2,587 B`, -94.7%) · `67` compiled GISDK macros · `93` GISDK functions audited
<!-- SSOT:END status_header -->
Engine measured on: TransCAD 6.0 (build 6030), Windows, `C:\Program Files (x86)\TransCAD 6.0\tcw.exe`

This page is the one-screen answer to "what can this plugin actually do". Every claim
below is a measurement, not a guess; the long-form evidence lives in
[docs/LIVE-BRIDGE-ISSUES.md](LIVE-BRIDGE-ISSUES.md), [docs/MACRO-ROUTE.md](MACRO-ROUTE.md), and [docs/coverage.json](coverage.json).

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
| P2-3 no GUI support | `tc_activate` / `tc_screenshot` | `foreground`, PNG stats |

## Historical milestone: tool surface pruned to 53 (0.27.0) → expanded to 54 with `tc_project` (0.31.x)

Eight tools were removed for a reason each one had already proved by failing. Nothing that
still carries a verified capability was touched.

| Removed | Why it went | What to use instead |
| --- | --- | --- |
| `tc_query` | `SelectByQuery` answers `returned an error. (0)` for all nine dialects tried; the tool only ever reported that failure | `tc_layer_records`, `tc_export_table` |
| `tc_records` | duplicate of `tc_layer_records`, and row bodies need a selection this build cannot make | `tc_layer_records` |
| `tc_annotate_line` | returns `[1, "drawn"]` with a byte-identical export; on lat/long maps `Coord` is integer-only, so 1e-5 degrees cannot be expressed | `tc_draw_features` for geometry, `tc_style_overlay` for a styled figure |
| `tc_area_drop` | only undoes `tc_annotate_line`'s annotation handle | nothing to undo once annotation is gone |
| `tc_create_map` | a created window carries no coordinate system, so imported layers read 0 records and paint nothing | `tc_open_map` an existing `.map` |
| `tc_gui_show` | `tc_activate` already foregrounds the frame | `tc_activate` |
| `tc_gui_capture` | PrintWindow duplicate of `tc_screenshot` | `tc_screenshot` |
| `tc_route` | fixed to the node layer's first and last node | `tc_route_between` takes chosen points |

Kept deliberately: `tc_area_draw` (it is the only way to read a polygon's rings),
`tc_route_between` (the general form), `tc_activate` / `tc_screenshot` / `tc_dialogs` (the
minimum needed to see what the GUI shows when automation is refused), and the whole
`tc_call` / `tc_signature` / `tc_functions` / `tc_macro*` escape hatch, because that is how
an unmeasured function gets measured.

## Helper scripts that stay off the MCP surface

Three scripts do real work but are run by hand with an explicit path, so they are not tools
and cost nothing in the tool list:

| Script | What it is for |
| --- | --- |
| `scripts/relocate_shp.py` | move a shapefile's geometry into a coordinate window the map can frame |
| `scripts/render_overlay.py` | paint traced polylines back over the imagery as a visual check |
| `scripts/merge_strokes.py` | chain traced fragments into whole roads (the tracer cuts at every junction) |

## Latest round — real network geometry, five findings closed (0.26.0)

Round four's eight findings, resolved as five fixes plus three confirmed boundaries.

| Finding | Before | Now |
| --- | --- | --- |
| 5 text link ids | `float("L07")` aborted the whole TAZ build | `RID`/`RIDTXT` split: numbers stay numeric, ids stay readable; `net.json` goes straight in (9 zones) |
| 8 "zero flow = one-way" | ambiguous; needed a second network file | default two-way, `one_way` opt-in, per-link `FWD`/`BWD`/`DIRS`; 0 flow now means the pair never used that link |
| 6 matrix creation | copy a template by hand, fill cell by cell | `tc_matrix_create` copies + fills in one call: 36 cells written, full 6×6 read back identical |
| 4 hidden layers do nothing | 51 555 B → 51 555 B after hiding 11 layers | the call works, the **redraw** was missing: 213 317 B → 92 737 B hidden, and back byte-for-byte when shown. `tc_set_layer_visibility` bundles both |
| zones drawn as a straight grid | only a rectangular grid or hand-drawn polygons | `--from-roads`: one zone per block **enclosed by the real network**, boundaries are the links themselves, centroid area-weighted and inside its block |

`DropLayer` exists (arity 2/2) but refuses every second argument, so hiding is the way to a
clean figure. GeoJSON road files (`FeatureCollection` of `LineString`, attributes in any
case) are now accepted by the zone builder, the assignment and the thematic overlay, so a
real network goes in as it is: measured `real_net.geojson` → 9 blocks → 19 loaded links →
class figure.

## Latest round — drawing repaired (0.25.0)

The third re-run produced a picture with the zone grid and no roads. Three separate
faults, each fixed with a control measurement:

| Fault | Evidence | Fix |
| --- | --- | --- |
| `tc_draw_network` scaled degrees by 1e7 | 1e9-unit geometry → `record_count: 0`, `rendering: empty`; the same geometry as degrees → 17 records ok | `_coord_factor` writes degrees unchanged; explicit `coord_scale=1e7` still available |
| `AddLayer` never moves the window | export after adding: 129 259 B / 2 897 colours (the basemap); after `tc_frame_layer`: 8 586 B / 106 colours (the layer) | both draw tools frame the new layer by default (`frame: false` keeps the old scope) |
| links render 1 px wide; styling is refused | `SetLineStyle` rejects every second argument, `SetLineWidth` → `returned an error. (1)` | new `tc_style_overlay`: class / volume / V-C grading with a legend, painted in pixels |

`tc_style_overlay` turns the network JSON's own `klass / lanes / volume / capacity` into
width, colour and legend on an optional base image — measured on 12 links: class 38 266 px
changed, V/C 64 425 px changed. The capacity and volume figures the exercise asks for are
producible now, even though no layer can carry the attributes.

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
| Draw graphics on the map | `tc_area_draw` `tc_style_overlay` | `tc_area_draw` reads a polygon's rings and its vertex count; `tc_style_overlay` paints class / volume / V-C figures with a legend from the network's own attributes (annotation lines never reached the pixels, so that tool was dropped) |
| Import geometry | `tc_import_shapefile` `tc_draw_features` `tc_draw_network` | `.shp` → `.dbd` family; **attributes are dropped**, schema is `ID/Length/Dir` |
| Read data | `tc_layer_records` `tc_layer_info` `tc_export_table` | fields + counts always; row bodies blocked, so attributes leave through CSV |
| Export data | `tc_export_table` | layer → CSV (37 columns) and matrix → CSV, cross-checked against `tc_matrix_cell` |
| Run analysis | `tc_route_between` `tc_analysis` | shortest path between chosen points + all-or-nothing assignment, `link_trips_assigned`, max V/C |
| Build zones | `tc_make_taz` | grid or polygon TAZ + centroids + connectors; `from_roads` cuts one zone per block enclosed by the real network (boundaries are the links, centroid inside its block); `geo` from `tc_fetch_tiles` inherits the imagery bounds; every ring is wound clockwise so a 4×4 grid arrives as 16 records (not 12) |
| Matrices | `tc_matrix_create` `tc_matrix_cell` `tc_matrix_set` `tc_matrix_values` | create by copying a template and filling n×n in one macro call (36 cells, readback identical); cells are addressed by String ids |
| Layer visibility | `tc_set_layer_visibility` | show/hide one layer and redraw; hiding Highway moves the export from 213 317 B / 3 145 colours to 92 737 B / 1 323 |
| Turn imagery into vectors | `tc_fetch_tiles` `tc_calibrate_image` `tc_geo_pixels` `tc_raster_to_lines` | georeferenced mosaic, bore-sight calibration, centre-line tracing |
| Finish a sheet | `tc_image_text` `tc_export_image` | title/subtitle/footer composited in pixels; BITMAP/PNG/JPEG/GIF/TIFF |
| Watch the GUI | `tc_activate` `tc_screenshot` `tc_dialogs` | foreground bool, window capture with pixel stats, watchdog log of dismissed modals |
| Escape hatch | `tc_call` `tc_signature` `tc_functions` `tc_macro` `tc_macro_build` `tc_run_macro` | any GISDK function by name, with arity and classified errors |

## Blocked in this build — with the sentence that proves it

These are "refused on the paths tried", not "impossible in TransCAD".

| Capability | Evidence | Workaround |
| --- | --- | --- |
| new map from scratch | `Scope(...)` → `The Python instance can not be converted to a COM object` (9 forms); `CreateGeoFile` → `Function undefined.` | clone a `.map` |
| `AddRecord` / `AddRecords` | layer + field-pair reaches the database and answers `dberr, 901`, after which even `tc_ping` fails | import geometry, or read with `tc_export_table`; both are in `CRASHY_FUNCTIONS` |
| `CreateTheme` / `ShowTheme` | theme objects build but never attach: `SaveMap` writes 106 034 bytes with and without one, and themed vs base exports are byte-identical (213 004 B / 3 126 colours) | `tc_image_text` labels |
| `CreateMatrix` | 11 shapes: `Bad row index specification.` / `Required option 'File Name' is missing.` | `tc_matrix_create` / `tc_project(action="export_mtx")` now use `CreateMatrixFromView` (`tc_matrix_from_csv` macro) for arbitrary zone IDs & multi-core `.mtx` without a template ceiling |
| `OpenTable` (layer-spec shapes) | nine layer/view table-spec shapes answer `Invalid table specification array.` | **Partially unblocked (`ready`)**: COM `OpenTable(view, "FFB", [src, null])` (`tc_export_table(kind="ffb")`) & `OpenTable(view, "CSV", [csv, null])` work end-to-end; writable layer tables remain blocked |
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
# SSOT metadata & documentation drift gate
python scripts\sync_metadata.py --check

# Native Python unit + red-team regression suite
npm run test:py

# Offline contract, TAZ-UE, engine backend & planner regression gates
npm test

# MCP stdio handshake (full 54-tool & search 4-tool modes)
npm run test:serve

# doctor: probe registry, python, server.py, skill (Windows with TransCAD)
node bin\dsh-transcad.mjs doctor

# Live TransCAD COM smoke (Windows with TransCAD 6.0 installed)
python -X utf8 server\selftest.py
```

<!-- SSOT:BEGIN status_coverage_footer -->
The authoritative function-level matrix is `tc_functions` (`status` filter accepts
`ready` / `macro` / `blocked` / `untested` / `undefined`): currently
**ready 52 · macro 10 · blocked 19 · untested 2 · undefined 10** over 93 GISDK names.
<!-- SSOT:END status_coverage_footer -->
