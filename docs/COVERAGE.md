# GISDK coverage

Maintained by `scripts/sync_metadata.py` from `docs/coverage.json` (live TransCAD 6.0 build 6030 COM + `rscc.exe` measurements; see `docs/archive/MACRO-ROUTE.md` and `docs/LIVE-BRIDGE-ISSUES.md`).
The matrix itself comes from the resource compiler: every name below was
called once with a single argument inside a probe macro, so the engine
either warned `Unknown function` or reported the arity it wants.

`ready` means a `tc_*` tool wraps it and that tool was verified on this
machine. `macro` means the call was measured to work inside a macro but no
tool wraps it yet. `blocked` carries the engine's own words. Anything the
matrix only saw compile is listed as `untested` - compiling is not running.

<!-- SSOT:BEGIN coverage_summary_table -->
| status | functions |
| --- | --- |
| ready | 52 |
| macro | 10 |
| blocked | 19 |
| untested | 2 |
| undefined | 10 |
| **total** | **93** |
<!-- SSOT:END coverage_summary_table -->

## Ready - the plugin exposes a tool for it (52)

| function | arity | evidence |
| --- | --- | --- |
| `AddAnnotation` | 3 | tc_annotate_line (Points must be Coord; map must be 'Map\|name') |
| `AddLayer` | ? | tc_add_layer (map, layer, .dbd, view, null) |
| `CloseMap` | ? | tc_close_map / tc_close_all_maps |
| `ColorRGB` | ? | tc_annotate_line (0-65535 per channel) |
| `Coord` | 2 | tc_coord_distance, tc_zoom_scope; integer 1e-7 degrees |
| `CreateMap` | 2 | tc_create_map (macro: the scope must be written inside the macro) |
| `CreateMatrixCurrency` | 5 | tc_matrix_cell (5 positional nulls) |
| `CreateMatrixFromView` | 6 | tc_matrix_create / tc_project(action='export_mtx') via macro tc_matrix_from_csv (OpenTable('CSV') -> CreateMatrixFromView; arbitrary zone IDs + multi-core) |
| `CreateNetwork` | 6 | tc_route (layer must be the link layer, arg1 empty) |
| `DropAnnotation` | 2 | tc_area_drop - annotations are integer handles, not names |
| `ExportShapefile` | 3 | tc_export_shapefile (geometry only; rewrite: true adds a .dbf) |
| `GetArea` | ? | tc_area_draw - GetArea(id) returns the polygon rings of one record |
| `GetDistance` | 2 | tc_coord_distance (raw units) |
| `GetFields` | 2 | tc_layer_info, tc_layer_records |
| `GetFileInfo` | ? | tc_geofile_info |
| `GetLayerInfo` | ? | tc_layer_info |
| `GetLayerNames` | ? | tc_status.current_layers |
| `GetLayerScope` | ? | tc_frame_layer |
| `GetMapLayers` | 2 | tc_list_layers |
| `GetMapNames` | ? | tc_status.maps, tc_close_all_maps |
| `GetMatrixNames` | ? | tc_call |
| `GetMatrixValue` | 3 | tc_matrix_cell |
| `GetMatrixValues` | 3 | tc_matrix_values |
| `GetPoint` | ? | tc_route (helpers inside the macro) |
| `GetProgram` | ? | tc_status |
| `GetRecordCount` | 2 | tc_layer_info, tc_rec_count |
| `GetRecordValues` | 3 | tc_layer_records (via SetRecord) |
| `GetTableNames` | ? | tc_call (returns (null,) for a .dbd path) |
| `GetView` | ? | tc_call -> the current view name, e.g. County |
| `GetViewNames` | ? | tc_call |
| `ImportShapefile` | 3 | tc_import_shapefile（属性只留 ID/Length/Dir；面外环必须顺时针，逆时针会报 inside-out 并溶解共边） |
| `LocateNearestRecords` | 3 | tc_layer_records, tc_route |
| `OpenMap` | 2 | tc_open_map (.map only) |
| `OpenMatrix` | ? | tc_matrix_cell, tc_matrix_values, tc_matrix_set |
| `OpenTable` | 3 | tc_export_table(kind='ffb') via COM OpenTable(view, 'FFB', [src, null]) and tc_matrix_from_csv via OpenTable('CSV'); writable layer table shapes remain blocked |
| `PathCoords` | ? | tc_route, tc_route_between |
| `R2I` | ? | tc_route, tc_layer_records |
| `RedrawMap` | ? | tc_redraw |
| `RenameLayer` | 3 | tc_rename_layer - RenameLayer(layer, new, {}) |
| `SaveMap` | ? | tc_save_map |
| `SaveMapToImage` | 4 | tc_export_image (BMP/PNG/JPEG/GIF/TIFF) |
| `Scope` | 4 | tc_create_map, tc_zoom_scope |
| `SetLayer` | ? | every layer-facing macro starts with it (tc_route, tc_area_draw, tc_layer_records) |
| `SetMapScope` | 2 | tc_frame_layer, tc_zoom_scope |
| `SetMapUnits` | ? | tc_set_units |
| `SetMatrixValue` | 4 | tc_matrix_set |
| `SetRecord` | 2 | tc_layer_records |
| `SetSearchPath` | ? | tc_set_search_path |
| `SetWindowSizePixels` | 3 | tc_export_image |
| `ShortestPath` | 4 | tc_route, tc_route_between |
| `ZoomMap` | 2 | tc_zoom (factor only, no zoom-to-layer) |
| `rh2id` | ? | tc_route |

## Reachable inside a macro - measured, no tool yet (10)

| function | arity | evidence |
| --- | --- | --- |
| `CreateLayout` | 2 | creates the layout, but nothing can be drawn in it |
| `CreateSet` | ? | measured inside tc_sets_after |
| `GetSets` | ? | returns the set names as strings |
| `LocateNearestRecord` | ? | single-record form returns null when several nodes are in range |
| `OpenLayout` | 2 | opens a .lay file; needs the file, not a name |
| `RunMacro` | ? | RunMacro('tc_ping') answered pong from inside a macro |
| `SaveLayout` | ? | writes .lay, 5678 bytes with nothing in it |
| `SelectAll` | ? | needs a set name; the returned count is the record count |
| `SetMatrixCurrency` | 4 | used by tc_matrix_set |
| `SetMatrixValues` | 5 | whole-block write not wrapped; tc_matrix_set writes cell by cell |

## Blocked by this build - measured negative (19)

| function | arity | evidence |
| --- | --- | --- |
| `AddRecord` | 2 | Nine string shapes (layer, 'layer\|', 'View\|layer', 'file\|View\|layer', table types View/Table/Layer/Views) all answer 'Invalid table specification array.'; argument 1 must be a String yet must encode an internal descriptor array, so no literal reaches it. Record writing stays blocked because no writable table can be opened. |
| `AddRecords` | 4 | Nine string shapes (layer, 'layer\|', 'View\|layer', 'file\|View\|layer', table types View/Table/Layer/Views) all answer 'Invalid table specification array.'; argument 1 must be a String yet must encode an internal descriptor array, so no literal reaches it. Same gate as AddRecord; overwrite/append never reached. |
| `CreateFigure` | 3 | figure options cannot cross the COM bridge, and the layout file does not grow |
| `CreateLegend` | 3 | CreateLegend returned an error. |
| `CreateMatrix` | 3 | 11 shapes: Bad row index specification. / Required option 'File Name' is missing. |
| `CreateObject` | ? | Cannot find resource Coord. - it builds GISDK UI resources, not objects |
| `CreateTable` | ? | Required argument 'Type' is missing; positional calls cannot supply it |
| `CreateTheme` | 5 | Theme objects are built but never attached to the map: SaveMap with and without a theme both write 106 034 bytes, and base vs themed maps export byte-identical pixels (213 004 B / 3 126 colours) under the same framing. CreateTheme has no path to a pixel. |
| `GetFieldValues` | 2 | Parameter 1 has wrong type; wants an array |
| `GetMapScope` | ? | reading .center raises Property "x" invalid on "coord" |
| `GetViews` | ? | takes a string but returns null for a .dbd path and for a .map path |
| `PrintMap` | ? | arg1 must be an Array (print options); not run further - it drives a real printer |
| `SaveLayoutToImage` | 4 | crashes the process (0x800706BA); blocked in CRASHY_FUNCTIONS |
| `SelectByQuery` | ? | arg3 takes null and arg4 must be an Array, but ten bodies still answer Query has incorrect syntax. |
| `SetLineStyle` | 2 | Parameter 2 has wrong type |
| `SetLineWidth` | 2 | SetLineWidth returned an error. |
| `SetProjection` | 2 | SetProjection returned an error. |
| `ShowDbox` | ? | RPC server is busy (0x80010105) when called from the automation client |
| `ShowTheme` | 2 | Theme objects are built but never attached to the map: SaveMap with and without a theme both write 106 034 bytes, and base vs themed maps export byte-identical pixels (213 004 B / 3 126 colours) under the same framing. ShowTheme has no path to a pixel. |

## Compiles, never called (2)

| function | arity | evidence |
| --- | --- | --- |
| `AddMenuItem` | 3 | compiles with 3 arguments; not run |
| `RunDbox` | ? | compiles with 1 argument |

## Not in this build (10)

| function | arity | evidence |
| --- | --- | --- |
| `CloseAllMaps` | ? | this build has no such function |
| `CoordToXY` | ? | this build has no such function |
| `CreateGeoFile` | ? | this build has no such function |
| `GetRecordCoords` | ? | this build has no such function |
| `GetSelectionCount` | ? | this build has no such function |
| `GetSetNames` | ? | this build has no such function |
| `Macro` | ? | this build has no such function |
| `SetAreaStyle` | ? | this build has no such function |
| `SetMarkerStyle` | ? | this build has no such function |
| `ZoomToLayer` | ? | this build has no such function |

## What this table does not say

- `arity` is what the compiler insists on; a `?` means the probe call
  with one argument was accepted, which is weaker evidence.
- `ready` covers the *call*, not every option of the call: `tc_export_image`
  writes five raster formats, but `tc_export_shapefile` still drops attributes
  unless you ask for `rewrite: true`, and even then TransCAD rebuilds its own
  attribute table on import.
- Rendering has its own gate: annotations draw lines, but text annotation
  never reached the pixels in this build (eight size keys rejected, one font
  string accepted but invisible). `tc_image_text` is the working replacement.
