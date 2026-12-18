# The GISDK macro route

TransCAD's automation surface is split in two. The late-bound COM object
(`TransCAD.AutomationServer.Function`) reaches only about 28 of the 66 functions this
build has, and it can never build the native objects some of them demand. The other half
is a macro library that runs **inside** TransCAD, where `Scope`, `CreateMap`,
`CreateNetwork`, `ShortestPath` and friends are first-class.

This document records what was measured, not what the manual says. Every claim below was
produced on TransCAD 6.0 demo, build 6030, on this machine, and each one names the evidence.

## 1. The entry point is `Macro`, not `RunMacro`

| call | result |
|---|---|
| `o.Macro()` / `o.Macro("gis_ui")` | `(-2147352562, 'invalid number of parameters')` |
| `o.RunMacro("Echo", "gis_ui", "hello", 123)` | `Function undefined.` |
| `o.Macro("probeui", 0)` | `Couldn't find UI database` |
| `o.Macro("tc_probe_miles", db)` | `"units set"` and the engine switched from Inch to Mile |
| `o.Macro("tc_probe_add", db, 2, 3)` | `5` |
| `o.Macro("tc_rec_count", db, "County")` | `(1, 27)` |

Signature: **`Macro(name, ui_database, *arguments)`**. `RunMacro` answers
`Function undefined.` because pywin32 forwards unknown methods to `Function`, and there is
no GISDK *function* by that name — it is a language construct for macro-to-macro calls.

## 2. Building a UI database with `rscc`

`rscc.exe` ships next to `tcw.exe` (365,608 bytes here). Usage, from its own help:
`rscc [options] filename[.rsc]`, with `-c` (clear UI), `-u <name>` (UI database name) and
`-D<flags>` (conditional compilation).

* Compiling against the install directory fails: `UI database in use. You can not compile resources`
  (and the install directory is not writable anyway; killing `tcw.exe` and deleting
  `gis_ui.taf` did not change it).
* Compiling into a writable directory works and produces a fresh set:
  `rscc -u tclib C:\...\gisdk\tc_lib.rsc` → `Loading resource file "tc_lib.rsc"... Compilation successful.`
  → `tclib.dbd` + `tclib.1` .. `tclib.6` in the current directory.
* The macros are then callable as `Macro("tc_ping", r"...\tclib.dbd")`.

The plugin does this for you: `tc_macro_build` compiles `gisdk/tc_lib.rsc` into
`<workdir>\_trcad_ui\tc_lib.dbd`, and `tc_macro` runs a macro from it.

## 3. `rscc` is the fastest oracle on this build

The compiler prints a warning per problem, which turns one compile into a signature map:

```
Warning: Unknown function CreateScope.
Warning: Incorrect number of arguments to function Scope.  Expected 4 argument(s) but found 1.
Warning: Incorrect number of arguments to function CreateMap.  Expected 2 argument(s) but found 1.
```

Measured in one pass (50 names):

| exists | arity | | does not exist |
|---|---|---|---|
| `Scope` | 4 | | `CreateScope`, `MakeScope`, `GetScope` |
| `CreateMap` | 2 | | `SetMapExtents`, `GetMapExtents` |
| `CreateTheme` | 5 | | `ZoomToLayer`, `ZoomToAll`, `SetMapScale`, `GetMapScale` |
| `CreateLegend` | 3 | | `SetMarkerStyle`, `SetAreaStyle` |
| `AddAnnotation` | 3 | | `AddField`, `CreateField`, `SetFieldValues` |
| `DropAnnotation` | 2 | | `GetSelectionCount`, `GetSelectedRecords` |
| `SetLineStyle` / `SetLineWidth` | 2 / 2 | | `SaveMatrix` |
| `GetRecordValues` / `GetFieldValues` | 3 / 2 | | |
| `AddRecords` / `AddRecord` | 4 / 2 | | |
| `CreateNetwork` | 6 | | |
| `ShortestPath` | 4 | | |
| `LocateNearestRecords` | 3 | | |
| `GetDistance` | 2 | | |
| `CreateMatrix` | 3 | | |
| `ImportShapefile` / `ExportShapefile` | 3 / 3 | | |
| `ZoomMap` | 2 | | |
| `AddMenuItem` | 3 | | |

## 4. A failing call opens a modal box and blocks forever

This is the trap that makes the macro route look dead: the box is created on TransCAD's
hidden window, the automation call never returns, and the caller hangs. Text read back with
`WM_GETTEXT` on the `#32770` children:

```
SelectByQuery returned an error.
Reference info: probe_shapes3, 7, 0.
Would you like to view this in the GISDK debugger?

Parameter 1 has wrong type to function Scope.  Expected Coord, found Real.
```

Two independent defences, both implemented:

1. **In the macro**: `on Error goto failed` … `failed: return({0, "error"})`. This catches
   runtime errors — `SelectByQuery` now returns `(0, 'error')` instead of hanging.
2. **In the server**: a watchdog thread enumerates `#32770` windows owned by `tcw.exe`,
   records the text, and clicks the **No** button (`BM_CLICK`). `WM_CLOSE` is ignored by
   these boxes; only a button click dismisses them. Type errors bypass `on Error`, so this
   layer is not optional.

Every `tc_macro` response therefore carries `dialogs: [...]`: if a box was read and
dismissed during the call, the JSON says so, including the engine's own sentence.

## 5. Argument types, measured one dialog at a time

| function | finding |
|---|---|
| `Coord` | takes **Integers**: `Expected Integer, found Real`. **The unit follows the map's projection, not a fixed scale.** |
| `Scope` | 4 arguments; arg 1 a `Coord`, arg 2 a **Real**. Doc line in `LESSON3.RSC:181`: "a scope is a center point, and a width and height in the current map units. The last argument to Scope() must be zero." |
| `CreateMap` | arg 2 is an **Array**: `Expected Array, found Scope`. Four shapes tried (`{sc}`, `{sc, null}`, `{{x, y}, w, h, 0}`, `{{x, y}, w, h}`) all answer `An initial scope must be specified to create a map.` even with a scope the engine accepts for `SetMapScope`. |
| `GetFieldValues` | arg 1 is an **Array**: `Expected Array, found String`. |
| `GetRecordCount` | works on an open **view** name (`"County"`), not a map name (`"U.S. Counties"` → `Cannot find view`). |

`GetRecordCount`, `GetFields` and `GetFieldValues` run against views: `GetFields("County", null)`
returns the same 37 field names the COM path returns, so the macro route is at parity there.

### 5.1 Coordinates belong to the map, and that unlocks framing

A scope built from lat/long-scaled integers (`Coord(-714100000, 418200000)`) is accepted by
`Scope()` and then rejected by `SetMapScope` with

```
Based on the current projection, you have entered a point that is not valid.
 Please try again or change the map scale or projection.
```

The same call with `Coord(700000, 2900000), width 20000` succeeds on the New England counties
map — it is a State Plane sheet measured in feet. So:

* projected map → coordinates are feet or metres;
* lat/long map → coordinates are 1e-7 degrees.

Guessing a centre is therefore the wrong tool. `GetLayerScope(layer)` returns a scope that is
inside its own map by construction, and `SetMapScope(, scope)` accepts it:

| macro | tool | measured |
|---|---|---|
| `tc_zoom_layer(layer)` | `tc_frame_layer` | `[1, "County"]`, then export 151 533 bytes / 3 030 colours / `blank_ratio 0.468` |
| `tc_set_map_scope_null(x, y, w, h)` | `tc_zoom_scope` | `[1]` with map-unit coordinates; invalid points return the sentence above via `dialogs` |


## 6. Where the macro route stands

### 6.0 Drawing on a map works (new in 0.6.0)

`AddAnnotation` was refused over COM with a bare `error (0)` for every shape. Inside a
macro it draws, and the measured requirements are:

| requirement | evidence |
|---|---|
| `Points` holds **Coord objects** | `{"Points", {{{x1, y1}, {x2, y2}}}}` → `Option Points has an invalid value.  Input array element 1 of 1 must be of type coordinate.` |
| the map argument is `"Map|" + name` | with an empty first argument the call returns success but the annotation never reaches the window being exported (two exports byte-identical at 151 533) |
| `ColorRGB` channels are **0-65535** | `ColorRGB(65535, 1, 1)` draws real red; `ColorRGB(0, 0, 255)` comes out black because 255/65535 is 0.4 % |
| the annotation lands in the image | scope `(700000, 2900000, 20000, 20000)`, line `(690000,2890000)-(710000,2910000)` → `line_in_scope.png`, 9055 bytes, a 4 pt red diagonal across the frame |

`tc_annotate_line(map, points=[x1,y1,x2,y2], color=[r,g,b], width)` scales 0-255 up to
16-bit and returns `[1, "drawn"]`; a second call with `[0,128,255]` added a blue line to the
same frame (`tool_colour_fixed.png`), so annotations accumulate and both are rendered.

**Text annotations stay unresolved**: `{"Font", "Arial"}` answers `A font must be provided`,
`{"Font", {"Arial", 12}}` is not a font either, and adding any size key (`Size`,
`Font size`; Real or Integer) answers `Font size is not valid`. Four shapes tried, left out
of the library on purpose.

| capability | state |
|---|---|
| build + run a macro library from the plugin | **done** — `tc_macro_build`, `tc_macro` |
| read counts and field names | **done** — `tc_rec_count`, `tc_field_names` |
| turn a hard hang into a structured error | **done** — watchdog + `dialogs` payload |
| build a `Scope` | **done** — `tc_scope_real_probe` → `"scope built"` |
| move the view to a layer's extent | **done** — `tc_frame_layer` (`GetLayerScope` + `SetMapScope`) |
| move the view to a centre and size | **done** — `tc_zoom_scope` (map units) |
| draw a line on the map | **done** — `tc_annotate_line` (`AddAnnotation "Polyline"`), verified in the exported image |
| draw text on the map | **open** — the font option rejects every shape tried |
| `CreateMap` (a map from nothing) | **open** — four argument shapes tried; the engine still answers "an initial scope must be specified" |
| `CreateNetwork`, `ShortestPath`, `CreateMatrix`, `CreateTheme`, `AddAnnotation` | **open** — reachable in principle; argument shapes not yet measured |

Next steps, in the order that costs least per answer:

1. Sweep `CreateMap`'s options array shapes (`{sc, units}`, `{{"Scope", sc}, {"Units","Miles"}}`,
   `{{sc}}`, named entries with other keys) — each guess is one `tc_macro` call and one dialog.
2. Once a map can be created, `AddLayer` + `SaveMap` completes the "author a map from
   nothing" path that COM could not offer.
3. Then `createNetwork` (6 args, `{{"Length", layer+".Length", ...}}` link fields per
   `LESSON2.RSC`), `ShortestPath` (returns `{distance, links, directions}`) and
   `CreateMatrix`.
4. Wrap each into `tc_lib.rsc` as a named macro and expose it as a tool, so the coverage of
   the plugin grows by measurement rather than by guesswork.

## 7. Reproduce

```powershell
# compile the library
& "C:\Program Files (x86)\TransCAD 6.0\rscc.exe" -u tclib <repo>\gisdk\tc_lib.rsc

# from the plugin
tc_macro_build()
tc_macro("tc_ping")
tc_macro("tc_rec_count", ["County"])        # -> [1, 27]
tc_macro("tc_scope_real_probe", [-735000000, 415000000, 1])   # -> [1, "scope built"]
tc_macro("tc_new_map", ["BlankProbe", -735000000, 415000000, 1])  # -> dialog: CreateMap wants an Array
tc_macro("tc_zoom_layer", ["County"])        # -> [1, "County"]; frame to a layer extent
tc_zoom_scope(700000, 2900000, 20000, 20000) # -> [1]; map units of this State Plane sheet
tc_dialogs("list")                           # what the watchdog caught and closed
```

## 7.0 Network building and shortest paths work (2026-12-07)

Traffic modelling inside the engine is reachable: one call builds the network, finds
the two end nodes, runs the shortest path and draws it. Verified on
`New England Counties` (Highway, 1 329 links; CDF Node Layer, 901 nodes):

```
tc_route(layer="Highway", node_layer="CDF Node Layer")
 -> {"ok": true, "distance": 13632472.0, "links": 40,
     "from_node": 48365, "to_node": 9678, "nodes": 901, "drawn": true}
```

The chain, taken from the shipped samples:

| step | call | sample |
| --- | --- | --- |
| build | `net = createNetwork(, netfile, "Net_" + layer, {{"Length", layer + ".Length", layer + ".Length"}}, , )` | LESSON1.RSC:23 |
| nodes | `nodes = LocateNearestRecords(Coord(0, 0), 1000000000, null)` then `rh2id(nodes[1])` | LESSON1.RSC:104-120 |
| route | `sp = ShortestPath(net, {node1, node2}, 1, )` — `sp[1]` distance, `sp[2]` links | LESSON1.RSC:127 |
| geometry | `coords = PathCoords(layer + ".ID", sp[2], sp[3])` | LESSON3.RSC:217 |
| draw | `AddAnnotation("Map|" + mapname, "Polyline", {{"Points", coords}, ...})` | LESSON3.RSC:225 |

### Two measured constraints

1. **A coordinate passed in as a macro argument does not resolve.** `Coord(0, 0)`
   written as a literal finds all 901 nodes; `Coord(x1, y1)` with `x1`, `y1` taken
   from the caller returns nothing. The endpoints are therefore the first and last
   node of the node layer rather than caller-chosen points.
2. **Block-form `if ... then` is not C.** A guard `if nc <= 0 then` fired while `nc`
   was 901, which made several earlier attempts report "node layer returned
   nothing". `tc_route_draw` now contains no conditionals; a null list fails
   naturally on the index and the failure is reported by the caller.

Also measured: `createNetwork` needs the link layer current (`SetLayer(layer)`
first), its first argument must be empty (`"Map|"+map` answers `Could not load
set`), a line layer rejects `LocateNearestRecords` (`The current layer is not of the
correct geographic type`), and the singular `LocateNearestRecord` answers null when
the radius holds more than one candidate.

## Reproduce the route

```powershell
tc_macro_build()
tc_route(layer="Highway", node_layer="CDF Node Layer")   # distance + links, path drawn red
tc_frame_layer(layer="Highway")
tc_export_image(path="route.png", width=1200, height=800)
```


## 9.0 Routing between two points (v0.8.0)

`tc_route` fixes the endpoints to the node layer's first and last node. `tc_route_between`
takes the endpoints from the caller and still draws the path:

```python
tc_route_between(layer="Highway", node_layer="CDF Node Layer",
                 x1=-70113300, y1=41295200, x2=-71060000, y2=42360000)
# distance 13632472.0, links 40, from_node 48365, to_node 9678,
# start_candidates 2, end_candidates 1, snap_radius 316800, drawn true
```

Two measured facts make the point version work.

**Macro arguments arrive as Reals and `Coord` wants Integers.** `Coord(x1, y1)` silently
found nothing for four rounds; `Coord(R2I(x1), R2I(y1))` finds the node. Every coordinate
is converted with `R2I` before it reaches `Coord`.

**A huge radius disables snapping.** `LocateNearestRecords(point, 1000000000, null)`
returns *every* node in storage order, so `n[1]` is always the same record and the point
chooses nothing (`[1, "both endpoints found", 48365, 48365, 901, 901]` proves it). The
radius has to be small: the macro uses `R2I(5 * GetUnitSize("Miles", GetMapUnits("Plural")))`,
which came out as 316 800 map units on 1e-7 degree data.

**Coordinates are 1e-7 degrees, and a Coord has no x/y properties.** Reading
`scope.center.x` answers `Property "x" invalid on "coord"`. The values are on the COM
object as `Lon` and `Lat`:

```python
r = app.Macro("tc_nodes_probe", db, "CDF Node Layer")
[(o.Lon, o.Lat) for o in r[2:4]]   # [(-70113300, 41295200), (-70123500, 41311400)]
```

That is the practical way to ask the engine "what does a point on this map look like".
`tc_nodes_probe` is kept in the library for exactly this purpose.

## Reproduce the point-to-point route

```powershell
tc_macro_build()
tc_route_between(layer="Highway", node_layer="CDF Node Layer",
                 x1=-70113300, y1=41295200, x2=-71060000, y2=42360000)
tc_frame_layer(layer="Highway")
tc_export_image(path="route_between.png", width=1200, height=800)
```

`tc_macro_build` now reports `warnings` and `exit_code` separately from `ok`: rscc exits 1
whenever it printed a warning, which used to be read as a failed build.

## 10.0 Creating a map from scratch (v0.9.0)

`tc_create_map(name, x, y, width, height)` opens an empty map window. This was the one
capability that looked unreachable for six rounds, and the answer was a single level of
nesting.

```python
tc_create_map(name="Boston Test", x=-71060000, y=42360000, width=40000, height=40000)
# map "Boston Test", confirmed true, open_maps ["Boston Test", ...]
tc_add_layer(map="Boston Test", layer="Highways", file="...\\MAHighways.dbd")
tc_zoom_scope(x=-71060000, y=42360000, width=300000, height=300000)
tc_export_image(path="boston_test.png", width=1100, height=760)
```

**The shape that works is `CreateMap(name, {{"Scope", scope}})`.** Nine earlier attempts
all answered `An initial scope must be specified to create a map.`:

| arguments | answer |
| --- | --- |
| `(name, null)` | initial scope must be specified |
| `(name, {sc})` | initial scope must be specified |
| `(name, {"Scope", sc})` | initial scope must be specified |
| `(name, {sc, null})` | initial scope must be specified |
| `(name, {{x,y}, w, h, 0})` | initial scope must be specified |
| `(name, {{x,y}, w, h})` | initial scope must be specified |
| `(name, "Map")` / `(name, 0)` / `(name, "<path>")` | Parameter 2 has wrong type |
| **`(name, {{"Scope", sc}})`** | **ok, returns the map name** |

**The scope itself is `Scope(Coord(x, y), width, height, 0)`.** The trailing zero is
required (`LESSON3.RSC:179-201`: *"The last argument to Scope() must be zero"*), and the
Coord values are integers in the map's own units - on lat/long data that is 1e-7 degrees,
so Boston is `-71060000 / 42360000`, not `-71.06 / 42.36`.

**A fresh map is empty, so frame it before drawing conclusions.** A 40 000-unit scope
around Boston rendered 33 colours and `blank_ratio 0.9988`; framing on the added layer
gave 15 284 colours, and a 300 000-unit scope gave the recognisable I-93/I-90 network.
"Blank image" means "nothing in view", not "nothing added".

The dialog watchdog paid for itself here: every failed shape reported its source line
(`Reference info: tc_lib, 431, 1`) and was dismissed automatically, so nine attempts cost
nine calls instead of nine stalls.


### 11.0 Matrices open, and a cell can be read (v0.10.0)

A matrix cell is three engine objects away from the file, and every step has its own
type rule:

| step | call | what the engine demands |
| --- | --- | --- |
| open | `OpenMatrix(path, null, null)` | works on `.mtx` (BASEOD.MTX, ASSIGN.MTX, Amarillo PA.mtx all opened) |
| currency | `CreateMatrixCurrency(matrix, null, null, null, null)` | **argument 1 must be the opened Matrix**, not a name: `Expected Matrix, found String` |
| read | `GetMatrixValue(currency, row, col)` | **row and column are String ids**, not numbers: `Expected String, found Integer` |

Measured end to end on `_sandbox\transcad-data\BASEOD.MTX`: `("1","1")` -> `6712.70751953125`.

Two facts that saved a lot of guessing:

- `GetMatrixValue` refuses a plain Matrix with `Parameter 1 has wrong type ... Expected Matrix
  Currency, found Matrix.` The word *currency* is the API's name for the editable handle,
  and the function that makes one takes five arguments of which only the first is documented
  by the error text.
- `CreateMatrix` (the function with the "Bad row index specification" error) is **not** the
  way in; the currency call is. The row-specification shapes never resolved because that
  function is not the intended entry point for reading.

Tool: `tc_matrix_cell(path, row, column)` -> `{ok, matrix, row, column, value, path_info}`;
a bad id answers `ok: false` with `kind: engine_rejected` and the engine sentence.

### 11.1 Two build-layer defects found on the way

- **`rscc` says nothing through a pipe.** Launched from the server (no console) it printed
  zero bytes and exited 1, while the same command in a shell printed every warning. The build
  now writes `<ui_dir>/<name>.log` and reads it back, and success is judged by *the database
  that appeared*, not by the exit code: `ok = wrote_db and (rc == 0 or "compilation succeeded"
  or not output)`. The response carries `note` when the compiler was silent.
- **A cached UI database goes stale.** `ensure_macro_db()` used to return an existing
  `.dbd` without looking at the `.rsc`, so a freshly added macro answered `Couldn't find
  macro`. It now compares mtimes and rebuilds when the library is newer.

Still not working, unchanged: `CreateTheme` builds a theme that never renders (`ShowTheme`
takes two arguments, its second waits for a String that is not the map name), and the text
form of `AddAnnotation` has no accepted font option shape.

## 12.0 Text annotation and layouts (2026-12-07, round 9)

Two things were open: writing text on a map, and putting a map on a printable sheet.

### Text annotation

The option key is **`Font name`**, and it takes a plain string. That step is proven by the
error moving on:

| options sent | engine answer |
| --- | --- |
| `{"Font", "Arial"}` / `{"Font", {"Arial", 12}}` / `{"Font", "Arial 12"}` | `A font must be provided.` |
| `{"Font name", "Arial"}` | **`Font size is not valid.`** |
| `{"Font name", {"Arial", 10}}` | `A font must be provided.` (the value must be a string) |
| `{"Font name", "Arial,10"}` | `Font size is not valid.` |

So the font is recognised and the size is the remaining unknown. Eight size forms were
rejected with `Font size is not valid.`: `{"Font size", 10}`, `{"Font size", 10.0}`,
`{"Font size", "10"}`, `{"Font size", 10}` plus `{"Font style", "Regular"}`, `{"Size", 10}`,
`{"Text size", 10}`, `{"Font height", 10}`.

No font function exists to build one instead: `CreateFont`, `MakeFont`, `GetFont`,
`FontInfo`, `DefineFont`, `CreateFontStyle`, `GetDefaultFont` and `SetFont` are all
`Unknown function` at compile time, and the installed help file carries no API reference
(`hh.exe -decompile transcad.chm` yields only a contents page, and grepping every
`*.dll`/`*.exe` for `A font must be provided` returns nothing).

Status: lines, polylines, circles and rectangles can be drawn; text cannot.

### Layouts

`CreateLayout(name, null)` works - `tc_layout_a("Futian Sheet")` returned `[1, "created"]`
in 0.176 s. Putting a map on that sheet is still blocked:

```
CreateFigure(layout, "Boston Test", null)      -> CreateFigure returned an error.
CreateFigure(layout, "Map|Boston Test", null)  -> CreateFigure returned an error.
```

Both raised a modal Note (read back by the watchdog), so the call reaches the engine and is
refused on its arguments - the third parameter is almost certainly an options array that
describes the figure frame, not `null`.

### What this means for delivery

* `tc_export_image` already produces finished PNGs with TransCAD's own legend, so a drawing
  can be delivered without the layout path.
* A printable sheet (title block, page size, multiple figures) still needs the
  `CreateFigure` options shape.

Reproduce:

```powershell
& $python -c "import server"    # nothing to import; the probes live in the macro library
tc_macro_build
tc_macro  name="tc_layout_a" arguments=["Futian Sheet"]
tc_macro  name="tc_fig_diag" arguments=["Futian Sheet","Boston Test"]
tc_dialogs action="list"
```
### 12.1 `SaveLayoutToImage` takes the whole process down

The layout export reached the engine and killed it:

```
tc_layout_img_a("Sheet A", "...\sheet_a.png")
  -> (-2147023170, '远程过程调用失败。')
tc_status
  -> GetProgram        : (-2147023174, 'RPC 服务器不可用。')
  -> GetMapNames       : (-2147023174, 'RPC 服务器不可用。')
  -> maps              : []
```

`0x800706BA` means the TransCAD process was gone, not that the arguments were wrong. Recovery
worked and is worth keeping in the notes:

```
tc_reset                 -> COM reference released
tc_status                -> connected, a fresh instance, maps []
tc_open_map NESOUTH.MAP  -> "New England Counties", 3 layers
tc_macro tc_rec_count    -> [1, 27]
```

Consequences now baked into the plugin: `tc_call` refuses `SaveLayoutToImage` with
`kind: engine_rejected` and the explanation above (`CRASHY_FUNCTIONS` in `server.py`),
so a caller cannot lose an unsaved map to it by accident. Deliver drawings with
`tc_save_map` + `tc_export_image`; a page layout needs a figure API that does not crash
this build.
## 13.0 Matrices are writable (2026-12-07, round 12)

`CreateMatrixCurrency(matrix, null, null, null, null)` is the entry point, and the four
`null` arguments are correct - an earlier failure against a `TutorialFiles` path was the
**path** talking, not the shape (that data lives inside `TutorialFiles.zip`, so the path does
not exist).

Read, write and read-back:

```
tc_matrix_rw("...\BASEOD.MTX", "1", "1", 999.5)   -> [1, 6712.70751953125, 999.5]
tc_matrix_cell(... same cell ...)                 -> 999.5   # fresh open, value persisted
tc_matrix_set(... same cell, original value ...)   -> previous 999.5, now 6712.70751953125
```

`BASEOD.MTX` stayed 845 bytes with a fresh mtime, so the cell changed in place.

### Dialect limit found while trying to sweep shapes in one macro

`if ... then ... endIf` does not compile in this build:

```
Warning: Unknown function endIf.
C4 Ignoring return
```

The usable form is the single-line `if cond then statement`, so the shape sweep became a
plain switch on the calling side instead of a control-flow loop - which is why every probe
is still "one macro per shape".

### Still refused

* `CreateFigure(layout, map, options)` - every shape answers the generic
  `CreateFigure returned an error.` (map name, `Map|name`, `{"Rect"}`, type-as-second-arg).
* `SaveLayoutToImage` - crashes the process (section 12.1), now blocked in `tc_call`.
* Text annotation - `Font name` is the right key, the size key is unknown (section 12.0).
## 13.1 Batch matrix reads (2026-12-07, round 13)

`GetMatrixValues(currency, rows, columns)` needs **both** arguments as arrays:

```
GetMatrixValues(cur, "1", {"1","2","3"})
  -> Parameter 2 has wrong type to function GetMatrixValues.  Expected Array, found String.
GetMatrixValues(cur, {"1"}, {"1","2","3"})
  -> {1, {{6712.70751953125, 228.03292846679688, 301.7713623046875}}}
```

The result nests one inner array per row, so a whole OD block comes back in a single call.
Wrapped as `tc_matrix_values(path, rows, columns)` (v0.12.0), verified at runtime against
`BASEOD.MTX` with the same numbers.

## 13.2 A layout window does not unlock CreateFigure

Opening the sheet first does not help, which rules out "the figure API needs its window":

```
tc_fig_open1("Sheet B", map)   -> [0,"error"]   in 0.001 s   # OpenLayout on a sheet that was never created
tc_fig_open2("Sheet B", map)   -> [0,"error"]   in 0.149 s   # CreateLayout -> OpenLayout -> CreateFigure
tc_layout_a("Futian Sheet")    -> [1,"created"] in 0.176 s
```

`CreateLayout` is the part that works; the figure call is refused whether or not the layout
was opened. The generic `CreateFigure returned an error.` carries no argument detail, so the
remaining unknown is the option vocabulary, not the order of calls.
## 14.0 Record values are readable (2026-12-07, v0.13.0)

The COM path answers `Invalid row handle: 1.` for every row number, which made the
attribute table look write-only. The samples show what was missing: a row *handle* comes
from a spatial search.

`C:\Program Files (x86)\TransCAD 6.0\GISDK\SAMPLES\LESSON1.RSC:75-117`

```
rhs = LocateNearestRecords(subject_point, search_distance, null)   // record handles
SetRecord(, rhs[i])                                                // position the view
target_point = GetPoint(rh2id(rhs[i]))                             // handle -> id
```

So: `SetLayer(layer)` -> `LocateNearestRecords(point, huge_radius, null)` -> for each handle
`SetRecord(, rh)` then `GetRecordValues(layer, rh, null)`. A huge radius returns every record
in storage order, which is exactly the table scan the COM path cannot do.

Two macros carry this: `tc_layer_values(layer, px, py, max_rows)` (caller supplies the search
point) and `tc_layer_rows(layer, max_rows)` (search point is `GetLayerScope(layer).center`,
so the caller needs no projection knowledge).

Measured: `tc_macro("tc_layer_rows", ["County", 3])` -> WINDHAM CT (pop 102 525),
PROVIDENCE RI (596 270), WORCESTER MA (709 705), 37 fields each. `tc_layer_records` exposes
the same through the tool layer and returns `fields` + `records` aligned by index.

Same discovery fixed a block-syntax misunderstanding: the dialect has `if ... then do ...
end` and `for i = 1 to n do ... end`. `endIf` is not a keyword (it compiles to
`Warning: Unknown function endIf`), which is why earlier macros avoided every conditional.

Tool-layer detail: when the loaded UI database predates a macro that exists in
`gisdk/tc_lib.rsc`, the call answers `Couldn't find macro`; `tc_layer_records` rebuilds once
and retries instead of making the caller run `tc_macro_build`.

## 15.0 Text annotations: the font key is right, the drawing still does not appear (2026-12-07)

`tcw.exe` keeps its layout strings around offset 10.46 MB, and next to `Layout Page Setup`,
`tcLayout`, `Arial`, `|Italic`, `|Bold` there is the literal `Arial|6`. That is the encoding
for a font: **name, pipe, size in one string**.

That guess was right: `{"Font name", "Arial|10"}` is accepted where `{"Font name", "Arial"}`
had answered `Font size is not valid.` for nine different size keys. So the option key was
never wrong - the size lives inside the font string, not in a separate option.

But the annotation still never reaches the image:

| attempt | engine answer | export |
| --- | --- | --- |
| `{"Font name","Arial|10"}` | `drawn` | byte-identical to the empty view (8 541 B) |
| `{"Font name","Arial|60"}, {"Text color", red}` | `drawn` | same 8 541 B |
| `{"Font name","Arial|10"}, {"Color", blue}` | `drawn` | same 8 541 B |
| two-point `Points` baseline | `drawn` | same 8 541 B |
| type `"Label"` | `AddAnnotation returned an error.` | - |
| type `"Symbol"` | `AddAnnotation returned an error.` | - |

Adjacent negatives from the same round (compile-time oracle, single build):

- label-layer API does not exist here: `SetLabel`, `ShowLabels`, `LabelLayer`,
  `SetLayerLabels`, `CreateLabelLayer`, `AddLabelItem`, `SetLabelField`, `GetLabelField`,
  `SetLabelFont`, `SetLabelStyle` all answer `Unknown function`.
- record geometry cannot be read back: `GetRecordCoords`, `GetPolygonCoords`,
  `GetAreaCoords`, `GetPolylineCoords`, `GetRingCoords`, `GetCoords`, `GetGeometry`,
  `GetRecordGeometry`, `GetShape`, `GetLineCoords`, `GetFeatureCoords` all answer
  `Unknown function`. `GetArea` is the single name in that batch that compiles.
  So per-record polygons/lines are still out of reach; only point geometry (`GetPoint`)
  and the attribute table are readable.

Practical conclusion: text on a map is not available through `AddAnnotation` on this build,
even though the option array is accepted. Lines with `{"Points", ...}` +
`{"Line color"}` + `{"Line width"}` remain the only annotation that renders.

## 16.0 Thematic display is out of reach, and a Coord cannot be taken apart (2026-12-07)

`CreateTheme` builds an object; `ShowTheme` never displays it. What made this worth a round is
that the failure messages narrowed down what argument 2 means:

| call | engine answer |
| --- | --- |
| `ShowTheme(t, "View|New England Counties")` | `ShowTheme returned an error.` |
| `ShowTheme(t, "County")` | **`Invalid set: County:1.`** - the string is parsed as `layer:set` |
| `ShowTheme(t, "")` | `ShowTheme returned an error.` |
| `ShowTheme(t, "Themed Counties")` | `ShowTheme returned an error.` |
| `ShowTheme(t, "Selection")` | `ShowTheme returned an error.` |
| `SelectAll()` with no argument | `Required argument 'set_name' is missing.` |

So sets are named, and the engine reports them itself: after `SelectAll("Themed Counties")`,
`GetSets()` answers `["Selection", "Selection:1", "Selection:2", "Themed Counties"]`. The set
therefore exists under exactly the name that was passed to `ShowTheme` - and `ShowTheme` still
answers `returned an error`. Note the numbering in `Invalid set: County:4`: every `SelectAll`
allocates a new set, so guessing a number is always stale.

Set plumbing that does exist in this build: `GetSets` (0 args, returns the names) and
`CreateSet`. Absent: `GetSetNames`, `GetSetName`, `GetCurrentSet`, `GetSetRecords`,
`GetSelectionName`, `GetLayerSetName`, `GetSetInfo`, `GetSelSets`, `GetSetList`,
`SetCurrentSet`, `GetSelectionSet` - all `Unknown function`.

**A Coord is write-only for our purposes.** `GetPoint(rh2id(handle))` returns one, and it can be
fed straight back into `AddAnnotation` or `GetDistance`, but its numbers cannot be read:

| attempt | answer |
| --- | --- |
| `p.x` / `p.y` | `Property "x" invalid on "coord" or cannot be assigned.` |
| `p[1]` / `p[2]` | `Array not initialized.` |
| `GetX`, `GetY`, `CoordX`, `CoordY`, `GetCoordX`, `GetCoordY`, `GetXY`, `CoordToXY`, `GetLatitude`, `GetLongitude`, `CoordLatitude`, `CoordLongitude`, `MapToCoord`, `CoordToMap`, `GetCoordArray`, `GetCoordValues` | all sixteen `Unknown function` |

Two more constraints found while trying to expose per-record geometry:

- `LocateNearestRecords` is legal **only on a point layer**. `County` (area) and `Highway`
  (line) both answer `The current layer is not of the correct geographic type.`
- handing it a scope centre instead of a `Coord(x, y)` produces that same misleading
  "geographic type" sentence, so a wrong search point masquerades as a wrong layer.

Net result for this round: no new capability. The negatives are recorded here so the next round
does not re-walk them; `tc_lib.rsc` keeps only production macros (`tc_layer_points` removed with
the scans).

## 17.0 Writing a layer out as a shapefile (v0.14.0)

Layout output is closed for now (`CreateFigure` vocabulary unknown, `SaveLayoutToImage` crashes the
process and is in `CRASHY_FUNCTIONS`), so this round attacked the **outbound** channel instead:
`ExportShapefile(layer, path, options)`, which pairs with the `ImportShapefile` path that has been
working since v0.2.1.

Measured on `C:\Users\ZZ\TransCAD\export\`:

| call | result |
| --- | --- |
| `tc_export_shp("Highway", "...\highway_export.shp")` into a missing folder | nothing written; create the folder first |
| same call into an existing folder | `.shp` 213 516 B + `.shx` 10 732 B, **no `.dbf`** |
| third argument `{}` / `{"ID","LENGTH","Lanes","Speed"}` / `"layer"` | first two write geometry only; a string answers `Parameter 3 has wrong type to function ExportShapeFile.  Expected Array, found String.` |
| path without an extension | TransCAD appends `.shp`/`.shx`, still no `.dbf` |

Structural read of the produced file, with no TransCAD involved (`_sandbox\probe_shp.py`):

```
file code      : 9994
declared bytes : 213516 on disk: 213516 match: True
shape type     : 5
bbox           : [-73.718, 40.9924, -69.9684, 42.8844]
records        : 1329 types: {3: 1329} vertices: 8687
```

1329 matches `GetRecordCount("Highway", null)`, and the header type 5 / record type 3 pair is the
normal ESRI encoding for polylines, so the geometry is genuine.

**The file does not come back.** Re-importing the same stem into TransCAD fails in two steps:

- with a `.dbf` attached: `ImportShapefile` answers `Invalid ESRI Shapefile.`
- without one: `Cannot find file ...\hw_final.dbf.`

So the outbound channel is usable for an external GIS, but it is **one-way on this build**: geometry
leaves, and a TransCAD-readable copy has to come from `tc_save_map` plus the original data instead.

### The tool

`tc_export_shapefile(layer, path)` wraps the macro and then reads the result back:

- `resolve_path` on `path`, extension must be `.shp` (anything else answers `unsupported_file_type`
  with the note that TransCAD appends `.shp`/`.shx` itself);
- `DRIVER.macro("tc_export_shp", UI_DB, layer, path)`, rebuilding the UI database once if the macro
  is newer than the loaded library;
- `_shapefile_survey()` parses the header and walks the record headers, returning `shapes`,
  `shape_type`, `bbox`, and `files[]` with byte sizes;
- `attributes_written` is `False` on this build, and the result carries a `note` saying so instead of
  pretending the export is complete.

Two mistakes worth recording from this implementation:

- `struct` was used before it was imported, so the first live call died with
  `NameError: name 'struct' is not defined` — the tool now imports it at module level.
- the shape type was first read big-endian, which turns type 5 into `83886080`. The header stores it
  little-endian like the rest of the ESRI fields.

Runtime evidence (`tc_export_shapefile`, v0.14.0):

```
{"ok": true, "layer": "Highway", "shapes": 1329, "shape_type": 5,
 "bbox": [-73.718, 40.9924, -69.9684, 42.8844], "attributes_written": false,
 "files": [{"...hw_final.shp": 213516}, {"...hw_final.shx": 10732}]}
```

A stale `tcw.exe` was holding a table handle when this ran: the first import attempt answered
`File ... already in use`, and after `taskkill /IM tcw.exe` + `tc_reset` the same call produced the
real `Invalid ESRI Shapefile` sentence instead of the lock message — the familiar order of failures
(lock before format) held again.

## 18.0 Making the export importable again (v0.15.0)

The v0.14.0 conclusion "geometry leaves, it cannot come back" was **half wrong**, and the mistake was
ours, not TransCAD's.

### The bug

`scripts/json_to_shp.py` (and therefore `shp_rewrite.py`, which borrows its record writer) built
polyline and polygon record bodies in the wrong order: shape type, bounding box, **then straight to
the part table**. The ESRI layout is shape type, bounding box, `numparts`, `numpoints`, part indices,
points. The `numpoints` field was simply missing, and the area branch wrote `(length, start)` pairs
where only start indices belong.

Consequence: every file this tooling ever wrote claimed **zero vertices**. TransCAD's importer
accepted the file, created the tables, and reported success — with **no records**:

```
ImportShapefile(hw_rw.shp)  -> ok, 17 files written
layer_info("Highway Round Trip") -> record_count 0
tc_rec_count                       -> [1, 0]
hw_rw.bin 10 632 B  (for a 208 200 B source)
```

The byte arithmetic names the culprit exactly: the export is 213 516 B, our rewrite was 208 200 B,
and `213516 - 208200 = 5316 = 4 bytes x 1329 records` — one missing `numpoints` per record.

### The fix and the proof

`shape_bytes()` now writes `numparts`/`numpoints` and a start-index part table for both polylines
and polygons. After the fix:

```
shp_rewrite: 213 516 B (byte-for-byte the size of TransCAD's own export)
ImportShapefile(hw_mp.shp) -> ok
tc_add_layer  -> confirmed
tc_rec_count("Round Trip 3") -> [1, 1329]
```

A control import through the same engine at the same moment, with the user's foreign
`Roads.shp` (17 records), produced `roads_ctrl.bin` = 1 904 B — so the empty-table result was never
an environment fault, and this is now a genuine two-way channel.

### The recipe

```
tc_export_shapefile(layer="Highway", path="...\hw.shp", rewrite=True)
  -> raw export: 1329 shapes, .shp + .shx, no .dbf
  -> rewritten : hw_rw.shp/.shx/.dbf/.cpg  (importable)
tc_import_shapefile(shp="...\hw_rw.shp", dbd="...\hw_rw.dbd")
tc_add_layer(map=..., layer=..., file="...\hw_rw.dbd")   # layer_in_file resolves from the .des
tc_rec_count  -> 1329
```

Two smaller fixes came with it:

- `tc_export_shapefile` now creates the missing destination folder itself. Before, a typo'd folder
  meant a silent no-op export (`files: []`, `shapes: null`) because `ExportShapefile` writes nothing
  when the directory is absent.
- `already in use` on a *brand-new* `.dbd` is not about that file: `tc_close_all_maps` released the
  handle and the same import then succeeded. Prefer closing maps over killing `tcw.exe` — the kill
  costs a relaunch, and the relaunch is what blocked two later calls for minutes.

## 18.1 Attributes: what our .dbf can carry, and what TransCAD will not read back

`shp_rewrite.py` now writes one measured row per shape — `GID`, `PARTS`, `POINTS`, `LENGTH_KM`
(great-circle, km), plus `AREA_KM2` for polygons and `X`/`Y` for points. The values are computed in
the same loop that writes the geometry, so a row can never land on the wrong shape:

```
shp_rewrite hw_rt4.shp hw_attr_rw.shp
-> 1329 shapes, 8687 vertices, fields [GID, PARTS, POINTS, LENGTH_KM], dbf 51 993 B (reclen 39)
   row 1: GID 1, PARTS 1, POINTS 8,  LENGTH_KM  9.144
   row 2: GID 2, PARTS 1, POINTS 13, LENGTH_KM 14.557
```

Two things this does **not** do, both measured:

1. **TransCAD's own table cannot be copied across positionally.** With correctly parsed geometry
   (`_sandbox/mcp_client.py`), the per-row ratio of `Highway.LENGTH` to geometry km was 29 681 /
   30 071 / 277 445 for the first three rows, and the totals disagree by two orders of magnitude
   (295 675 408 table units vs 7 504.5 km of line work). Row order does not follow shape order, and
   the unit is not a plain length. (An earlier note in this file quoted ratios 1.613 / 4.249 / 1.494 —
   those came from a mis-parsed `.shp` and are withdrawn.)
2. **This build's importer rebuilds the attribute table.** Importing `hw_attr_rw.shp` produced a
   layer with exactly three fields — `ID`, `Length`, `Dir` — and none of `GID`/`PARTS`/`POINTS`/
   `LENGTH_KM`:

   ```
   tc_import_shapefile -> ok (17 files)
   tc_add_layer        -> confirmed
   tc_field_names      -> [ID, Length, Dir]
   ```

   So the `.dbf` columns travel for external GIS consumers (QGIS, ArcGIS, PostGIS) but are dropped on
   the way back into TransCAD. Geometry round-trips; attributes do not. Attribute values inside
   TransCAD remain readable through `tc_layer_records` (37 fields on `County`, 11 on `Highway`).

## 19.0 CreateMatrix: closed, and two tools that had been pointing at deleted macros (v0.17.0)

### CreateMatrix stays unreachable

Ten shapes were tried, one build each, all through the macro (so the engine sentence comes back
verbatim instead of as a generic COM error):

| # | call | engine answer |
|---|------|---------------|
| 1, 2 | `CreateMatrix(3, 3, {{"File Name", path}})` | `Parameter 1 has wrong type ... Expected Array, found Integer.` |
| 3 | `CreateMatrix({"1","2","3"}, {"1","2","3"}, {{"File Name", path}, {"Number of Decimals", 2}})` | `Bad row index specification.` |
| 4 | `CreateMatrix({{"1","3"}}, {{"1","3"}}, {{"File Name", path}})` (first/last) | `Bad row index specification.` |
| 5 | same with `"A1"`/`"A2"` ids | `Bad row index specification.` |
| 6 | `CreateMatrix({1,2,3}, {1,2,3}, {{"File Name", path}})` | `Bad row index specification.` |
| 7 | zero-based `{0,1,2}` | `Bad row index specification.` |
| 8 | `{{"1","3"}}` + `{"Index Format","Integer"}` | `Bad row index specification.` |
| 9 | single id `{"1"}, {"1"}` | `Bad row index specification.` |
| 10 | `CreateMatrix({"1","2","3"}, {"1","2","3"}, null)` | `Required option 'File Name' is missing.` |

Row 10 fixes the order of the checks: the options array is validated first, and once it is present the
call fails on the row specification — so the ids themselves are the unknown, and neither plain,
ranged, paired, zero-based nor letter-numbered forms are accepted. Together with the earlier
`{"1","2","3"} , {"1","2","3"}, "M_b"` → `Expected Array, found String` this is 11 shapes without a
single pass. **Conclusion: this build cannot create a matrix from scratch through the documented
signature.** Not pursued further.

### What does work: clone a template and write cells

`SetMatrixValue` writes through to the file, so a copied template becomes a writable matrix:

```
copy BASEOD.MTX -> OD_WORK3.MTX               (845 B in, 845 B out)
tc_matrix_set(OD_WORK3.MTX, "1", "2", 777.5)  -> previous 228.03292846679688, now 777.5
tc_matrix_cell(OD_WORK3.MTX, "1", "1")        -> 4321.0   (written in the previous step, survives)
tc_matrix_values(OD_WORK3.MTX, ["1"], ["1","2","3"]) -> [[4321.0, 777.5, 301.7713623046875]]
```

Ids stay whatever the template has, so this gives "a matrix with new numbers", not "a matrix with new
zones". For anything else the `.mtx` has to be produced outside TransCAD.

### Two tools were broken by an earlier cleanup

`tc_matrix_set` called `tc_matrix_rw` and `tc_matrix_values` called `tc_matrix_row`; both macros had
been deleted when the round-16 probe sweep cleared `tc_lib.rsc`, so both tools answered
`Couldn't find macro` while `tc_matrix_cell` kept working (it still had its macro). Repaired by adding
`tc_matrix_write(path, r, c, v)` (returns previous and now) and `tc_matrix_rows(path, rows, cols)`,
and pointing the tools at them. `previous`/`now` are now part of the `tc_matrix_set` payload, which is
what proves a write actually landed rather than merely being accepted.

Two dialect notes from this round: `rscc` rejects an unquoted macro name (`Macro tc_matrix_write` →
`C6 Replacing with <string>` and the compile fails), and the twelve `tc_mat_*` probe macros are gone
again — the library is back to production macros only (24 733 B).

## 20.0 Text annotations render nothing; SaveMapToImage writes five formats

Two questions were closed in the same round.

### Text annotations: accepted, never drawn

{"Font name", "Arial|40"} is the only font string this build accepts (it answers [1,"drawn"]),
so the remaining doubt was whether a separate size key was missing. Six keys were probed with the
same text ABC123 at the same coordinate, 40 pt, on a 1200x800 export:

| key tried | engine answer |
|---|---|
| {"Font name", "Arial|40"} (baseline) | drawn, image byte-identical to no-text baseline |
| {"Point size", 40} | Font size is not valid. |
| {"Character size", 40} | Font size is not valid. |
| {"Text height", 40} | Font size is not valid. |
| {"Height", 40} | failed, no readable dialog text |
| {"Font size", 40} | failed, no readable dialog text |

Eight size keys have now been rejected in total (Font size, Size, Text size, Font height,
Font point size, Point size, Character size, Text height). The one accepted form draws
nothing: every export came back at the same 13 433 bytes as the baseline without text. Polylines
from the same AddAnnotation call do render, so the loss is specific to text, not to the
annotation layer.

**Verdict: text annotation is a dead end on this build.** Titles and labels have to be composited
onto the exported image outside TransCAD (PIL.ImageDraw on the PNG this tool now writes).

### SaveMapToImage: five formats, not one

The third argument is the format. Same 1200x800 map window:

| format | bytes | note |
|---|---|---|
| BITMAP | 2 876 454 | 424d magic, uncompressed |
| PNG | 13 586 | 89504e47 magic, 212x smaller |
| JPEG | 22 062 | ffd8ffe0 magic |
| GIF | 5 874 | 47494638 magic |
| TIFF | 13 590 | 49492a00 magic |
| EMF | 0 | Unknown type: EMF. |

	c_export_image now picks the format from the target extension and writes it directly, which
removes a whole BMP round trip through Pillow; the extension vocabulary is .bmp .png .jpg .jpeg
.gif .tif .tiff and anything else returns unsupported_file_type before the engine is touched.
The reply carries image_format so a caller can see which writer ran.

Reproduce:

`
tc_export_image(map="New England Counties", path=r"C:\Users\ZZ\TransCAD\fmt\frame_png.png", width=1200, height=800)
# -> image_format PNG, bytes 358620, distinct_colors 4267 on a framed highway view
tc_call(function="SaveMapToImage", args=["New England Counties", r"...\p_emf.emf", "EMF", None])
# -> Unknown type: EMF.
`

## 21.0 CreateFigure: types exist, options are unreachable; labelling moves to PIL

### What the figure probes proved

`OpenLayout` takes a layout **file**, not a layout name: passing `"Fig Probe"` answered
`File Fig Probe was not found.`, which is why earlier figure attempts all failed at step one.
Saving a layout first (`CreateLayout` -> `SaveLayout`) produces a 5 678-byte `.lay` that can be
reopened.

With a real layout open, the type vocabulary turned out to exist:

| type | empty option array (macro literal `{}`) |
|---|---|
| `Line Diagram` | built a figure |
| `Chart` | `Required option 'Values' is missing.` |
| `Map`, `Map View`, `3D Map`, `Prism Map`, `Intersection`, `Text`, `Title`, `Legend`, `Scale Bar`, `North Arrow`, `Image`, `Table`, `Map Window` | `CreateFigure returned an error.` |

Two walls stop it from becoming a capability:

1. **Options cannot cross the bridge.** The same macro called with `{}` handed in from Python
   answers `Parameter 3 has wrong type to function CreateFigure.  Expected Array, found ...` —
   an empty dict arrives as a non-array. Only a literal `{}` inside the macro body is accepted,
   so per-type options (`Values` for Chart, and whatever Map needs) are out of reach: each shape
   would need its own compiled macro.
2. **The figure does not persist.** A layout saved after creating a `Line Diagram` came out at
   5 676 bytes against 5 679 bytes for the same layout saved without a figure - no growth, no
   figure.

**Verdict: no figure on a sheet.** Sheet-level work stays on the exported image, which is where
the next section comes from. All ten `tc_fig_*` / `tc_txt_h*` probe macros were removed after
this; `grep` for each name in `server.py` first (last round's lesson: a deleted macro left
`tc_matrix_set` pointing at nothing).

### tc_image_text: labels that actually appear

Since TransCAD drops annotation text and figure text is unreachable, `tc_image_text` composites
text onto the file already exported, with Pillow:

```
tc_export_image(map="New England Counties", path=r"C:\Users\ZZ\TransCAD\fmt\frame_png.png", width=1200, height=800)
tc_image_text(path=..., text="新英格兰高速网 New England Highway Network", x=28, y=24, size=30, font="msyh")
tc_image_text(path=..., text="1329 highway records - TransCAD 6.0 via GISDK macro route", x=28, y=62, size=18, color=[90,90,90], font="arial")
```

The reply names the font file that was actually used (`C:\Windows\Fonts\msyh.ttc` for the CJK
line), so a request that fell back is visible rather than silent. Measured: the 358 620-byte
export grew to 369 666 bytes and both lines render - CJK included.

Fonts by keyword: `msyh` (微软雅黑, full CJK), `simhei`, `arial`, `times`, `consolas`; anything
else falls back to the first family that exists and says so. A path that does not exist answers
`missing_file` before Pillow is touched.

## 22.0 How much of TransCAD is actually reachable (2026-12-07)

An honest answer needs a denominator, so the whole surface was swept in one pass instead of one
probe at a time. `_sandbox/sweep_matrix.py` compiles a single probe macro that calls each of 92
names with one argument; the resource compiler answers either `Unknown function X` or
`Incorrect number of arguments ... Expected N`, which gives both existence and arity without
touching the running program. The output is `_sandbox/gisdk_matrix.json`.

| status | count | meaning |
| --- | --- | --- |
| ready | 46 | a `tc_*` tool wraps it and that tool was verified here |
| macro | 11 | measured to work inside a GISDK macro, no tool yet |
| blocked | 14 | measured negative, engine words recorded |
| untested | 11 | compiles, never called |
| undefined | 10 | not in this build |
| **total** | **92** | |

`tc_functions` serves that matrix at runtime (`status` and `name` filters), and
`docs/COVERAGE.md` is the same table in prose. The point is to stop re-probing names that are
already known dead, and to stop claiming a capability the matrix counts as blocked.

Ten names do not exist at all: `CloseAllMaps`, `CoordToXY`, `CreateGeoFile`, `GetRecordCoords`,
`GetSelectionCount`, `GetSetNames`, `Macro`, `SetAreaStyle`, `SetMarkerStyle`, `ZoomToLayer`.

Three verdicts were sharpened this round with single-variable probes:

- `SelectByQuery(layer, body, null, arg4)` - the fourth argument must be an Array (the engine
  said `Expected Array, found Integer`), so the earlier three-argument attempts were never the
  whole story. With `null` in that slot the call proceeds and still answers
  `Query has incorrect syntax.` for ten bodies. Blocked on semantics, not on shape.
- `GetViews(x)` - takes a String, which looked promising, but returns `null` for a `.dbd` path
  and for a `.map` path. A view list still has to come from `GetLayerNames` / `GetMapLayers`
  after opening, or from the `.des` slots (see 2.0).
- `GetView()` - the one gain: no arguments, returns the current view name (`County`), usable
  straight through `tc_call`. It tells you which layer the engine treats as current, which is
  what `SetRecord` and `SelectAll` act on.

So "all of TransCAD" is not reachable on this build, and the matrix says where the wall is: half
the surface is wrapped, another eighth is reachable only through macros, and the rest is either
absent from the build or refused in the engine's own words.

## 23.0 Area geometry is readable, annotations are handles (v0.21.0)

Three round-24 findings, each measured with the engine's own words.

| call | answer | meaning |
| --- | --- | --- |
| `GetArea()` | `Required argument 'ID' is missing.` | it takes a record id |
| `GetArea(8325)` | `{1, {20}, {20 Coords}}` | **a polygon's rings do come back** |
| `DropAnnotation(map, "probe")` | `Expected Integer, found String.` | annotations are integer handles |
| `RunMacro("tc_ping")` | `[1, "pong"]` | a second entry point next to `Macro` |
| `CreateObject("Coord")` | `Cannot find resource Coord.` | it builds GISDK **UI resources**, not objects |
| `OpenTable(name, kind, null)` | `Required argument 'table type' is missing.` (kind=`"View"` → `Invalid table specification array.`) | arg1 is a table description array |

The earlier blanket statement "record geometry cannot be read" was wrong for **area**
features: `GetArea(id)` answers rings, so a county can be drawn without exporting
anything. It stays true for the generic readers — `GetRecordCoords`, `GetCoordCoords`
and friends do not exist.

Two tools came out of it:

* `tc_area_draw(map, layer, id, frame?)` — `SetLayer` → `GetArea(id)` → the rings go
  straight into a polyline annotation (a Coord cannot be taken apart in the host and
  still be a Coord) → optionally `SetMapScope(, GetArrayScope(pts))`. Returns the
  vertex count and the annotation handle: county 8325 answered **20 points, handle 5**.
* `tc_area_drop(map, handle)` — `DropAnnotation("Map|<name>", handle)`. Handle 5 was
  dropped and the next export changed from 81 598 B to 89 411 B with the orange
  outline gone.

```
tc_area_draw(map="New England Counties", layer="County", id=8325, frame=true)
tc_export_image(map="New England Counties", path="county_outline.png")
tc_area_drop(map="New England Counties", handle=5)
```

Coverage moved with it: `GetArea` and `DropAnnotation` left `untested`/`macro`,
`RunMacro` joined `macro`, `CreateObject` joined `blocked`. Counts now
**ready 48 / macro 11 / blocked 15 / untested 8 / undefined 10 of 92**.

## 24.0 The last six untested names (v0.21.0)

Every answer below is the engine's own sentence, captured by the dialog watchdog.

| name | shape tried | answer | verdict |
| --- | --- | --- | --- |
| `SetLayer` | already first line of `tc_route` / `tc_area_draw` / `tc_layer_records` | works | was mis-filed as untested |
| `RenameLayer` | `(layer, new, {})` | renames in place | **works** |
| `RenameLayer` | `(layer, new, 1)` | `Parameter 3 ... Expected Array, found Integer.` | arg3 is an options array |
| `OpenTable` | `(array, "View", null)` | `Parameter 1 ... Expected String, found Array.` | arg1 is a string |
| `OpenTable` | `("County", "View", null)` | `Invalid table specification array.` | the string must be a table spec |
| `AddRecord` | `(, {9002, 2.5, 0})` | `Invalid fields array.` | arg2 is the fields array |
| `AddRecord` | `(, {{"ID",9001},{"Length",1.5},{"Dir",0}})` | `AddRecord returned an error.` | pairs parse; the write is refused |
| `AddRecords` | `(, {{...}}, {"ID","Length","Dir"}, null)` | `Invalid fields array.` | names alone are not accepted |
| `AddRecords` | `fields[1]="ID"; fields[2]=...` | `Value 2 out of range 1 - 1.` | `{}` is **not** an empty array in-host |
| `PrintMap` | `("New England Counties")` | `Parameter 1 ... Expected Array, found String.` | arg1 is a print-options array |

`RenameLayer(layer, newname, {})` is the useful one: renaming a layer in an open map now
works and can be undone with the same call (verified `Highway` → `Highway Renamed` →
`Highway`, both directions answered `{1, <name>}`).

Record insertion stays **blocked**: field/value pairs get past the parser and then the
engine refuses the write on an imported layer. A writable (non-imported) layer was not
tried, so the honest reading is "writes are refused where we tested, not proven
impossible everywhere".

`PrintMap` wants a print-options array and was deliberately not pushed further: a
correct shape would start a real print job on the operator's default printer.

Two names remain untested on purpose: `AddMenuItem` (rewrites the UI database) and
`RunDbox` (opens a modal dialog). Coverage after this round:
**ready 49 / macro 12 / blocked 19 / untested 2 / undefined 10 of 92.**

## 25.0 Layer renaming is a tool now, record writing is not (v0.22.0)

`tc_rename_layer(map, layer, name)` wraps the one working shape,
`RenameLayer(layer, new, {})`, and confirms the result against
`GetMapLayers` instead of trusting the return code:

```
tc_rename_layer(map="New England Counties", layer="Highway Attr", name="Attr Probe")
  -> confirmed true, layers [..., "Attr Probe"]
tc_rename_layer(map="New England Counties", layer="Attr Probe", name="Highway Attr")
  -> confirmed true, layers [..., "Highway Attr"]
```

The rename lives in the map window: `tc_save_map` keeps it, and calling the tool with
the old name undoes it. Renaming a layer does **not** rename anything on disk.

Record insertion stayed blocked this round, with one more shape ruled out: passing the
layer as argument 1 (`AddRecord("Highway Attr", {{"ID",9001},{"Length",1.5},{"Dir",0}})`)
answers the same generic `AddRecord returned an error.` as the `SetLayer` form. Three
shapes now produce that sentence, so the refusal is at the table, not at the argument
list - most likely imported layers are read-only for this route. Writing into a
native layer was not attempted: it would edit tutorial data on disk.

Coverage: **ready 50 / macro 11 / blocked 19 / untested 2 / undefined 10 of 92**.

## 26.0 CreateFigure wedges the engine (v0.22.0)

In-macro literals do cross the bridge, so the earlier "options cannot be passed"
explanation was only half the story. What the literals revealed is worse:

| probe | body | answer |
| --- | --- | --- |
| `tc_fig_lit1` | `CreateFigure(lay, "Map", {{"Map","New England Counties"},{"Position",{0,0}},{"Size",{1000,700}}})` | `CreateFigure returned an error.` |
| `tc_fig_lit2` | `CreateFigure(lay, "Line Diagram", {})` then `SaveLayout(lay, out, null)` | **`(-2147417851, '服务器出现意外情况')` = 0x80010105** |

`tc_fig_lit2` is reproducible: it returns server-busy, and **every later macro call on
that instance fails the same way** until `tc_reset` releases the COM reference. Right
before it, `tc_ping` had answered `pong` in 5 ms, so the channel was healthy when the
figure call went in.

Conclusion: `CreateFigure` is not merely unsolved, it is **dangerous** - a hang, not an
error. It is now in `CRASHY_FUNCTIONS`, so `tc_call("CreateFigure", ...)` is refused
with this reason instead of wedging the session. Slide composition stays on the
`tc_export_image` + `tc_image_text` path, which works and is already wrapped.

Recovery recipe when this happens: `tc_reset` → next call reconnects → macros answer
again (`tc_ping` → `pong` in 5 ms, measured after the wedge).

## 27.0 A finished map without a layout (v0.22.0)

`CreateFigure` is refused, so slides cannot be composed inside TransCAD. The working
route is: frame the map, export the pixels, then write the title on the pixels.

`examples/finished-map.json` is that route as one plan - five steps, no manual work:

| step | tool | what it proves |
| --- | --- | --- |
| `frame` | `tc_frame_layer("Highway")` | the view lands on the layer extent |
| `render` | `tc_export_image(...1400x900, .png)` | real pixels: 416 246 B, 4 342 colours, blank 0.5038 |
| `title` | `tc_image_text(font="msyh", size=30)` | CJK renders: `msyh.ttc`, 419 950 B |
| `subtitle` | `tc_image_text(size=16, grey)` | second line, arial |
| `footnote` | `tc_image_text(size=13, grey, y=872)` | provenance line at the bottom |

Run of 2026-12-07 (`run-20261207-133634-095`, ok true): 216 / 72 / 76 / 77 ms, final
file 428 754 B, 4 540 colours, 1400x899. The map keeps its own legend, so the two text
passes only add the title block and the note - nothing overlaps the drawing.

Why not `PrintMap`: its first argument is a print-options array and it sends a real
print job, which is a side effect nobody asked for. Why not `SaveLayoutToImage`: it
takes the process down (section 12.0). The pixel route has neither problem.

## 28.0 OpenTable is blocked, and with it record writing (v0.22.0)

`OpenTable` was worth chasing because `AddRecord`/`AddRecords` need an open, writable
table. Nine shapes were tried; every one answered the same sentence.

| # | call | answer |
| --- | --- | --- |
| 1 | `OpenTable("County","View",null)` | `Invalid table specification array.` |
| 2 | `OpenTable("County\|","View",null)` | same |
| 3 | `OpenTable("County\|County","View",null)` | same |
| 4 | `OpenTable("View\|County","View",null)` | same |
| 5 | `OpenTable("County","Table",null)` | same |
| 6 | `OpenTable("County","Layer",null)` | same |
| 7 | `OpenTable("County","Views",null)` | same |
| 8 | `OpenTable("...\Nesouth.BIN\|View\|County","View",null)` | same |
| 9 | `OpenTable("Nesouth.BIN\|View\|County","View",null)` | same |

Two facts make this a wall rather than a riddle:

- The type check wants a **String** for argument 1 (`Expected String, found Array`), yet
  the failure is about a "table specification **array**" - so the string must encode a
  descriptor that this build builds internally from a UI-resource table picker, and no
  string form we can write satisfies it.
- `OpenTable("County", null, null)` still answers `Required argument 'table type' is
  missing.`, so argument 2 is an enum whose vocabulary we never even reach, because
  argument 1 is rejected first.

Consequence for record writing: `AddRecord(, {9002,2.5,0})` -> `Invalid fields array.`,
`AddRecord(, {{"ID",9001},{"Length",1.5},{"Dir",0}})` -> `AddRecord returned an error.`,
`AddRecords(, {{...}}, {"ID","Length","Dir"}, null)` -> `Invalid fields array.`. Three
shapes, one generic sentence, and no way to open the table first -> **blocked**, with
`CreateTable` (needs GISDK named arguments, unreachable positionally) closing the other
door. Records can be read (`tc_layer_records`) and matrices can be written
(`tc_matrix_set`); feature attributes cannot be written on this build.

## 29.0 A theme object is not part of the map (v0.22.0)

`CreateTheme("County","County.Population","Quantiles",5,null)` returns a theme handle,
and `ShowTheme` never accepted any string we tried. The last untested idea was that the
theme only appears after the map is saved and reopened. It does not.

Two independent signals, same run family:

| signal | measurement |
| --- | --- |
| saved map size | `SaveMap` before theme 106 034 B; after `CreateTheme` + `SaveMap` **106 034 B** |
| controlled pixels | base `NESOUTH.MAP` framed on County: 213 004 B / 3 126 colours; saved-with-theme map, identical framing: **213 004 B / 3 126 colours** |

Byte-identical exports under identical framing, plus a map file that does not grow by a
single byte, means the theme is created in memory as a loose object and never attached
to the map - so it can be neither saved nor rendered. This closes `CreateTheme`/
`ShowTheme` as **blocked**: the object can be built, but there is no path from it to a
pixel.

Correction of an earlier reading: a first attempt compared a pre-frame export (180 256 B)
with a post-frame export (213 004 B) and printed "theme reached the pixels". That was
confounded - `tc_frame_layer` alone changes the view. The controlled pair above is the
evidence that counts; the confounded run is kept in `_sandbox/probe_theme_persist.py`
only as a note about how easy it is to fool yourself with a moving baseline.

Probe hygiene: the four diagnostic macros (`tc_theme_only`, `tc_map_save_only`,
`tc_theme_then_save`, `tc_theme_persist`) were removed after the run; the library is
back to 26 920 B and `tc_macro_build` stays at its 16 known self-check warnings.

## 30.0 CSV export: taking the values out of TransCAD (2026-12-07)

Attributes and matrix cells were readable but trapped in the conversation.
`tc_export_table` writes them to a CSV that Excel and pandas open directly.

| call | what it writes |
| --- | --- |
| `tc_export_table(kind="layer", layer="County", limit=3, path=...)` | 37 columns x 3 rows, 1 309 bytes |
| `tc_export_table(kind="matrix", source="...\OD_PROBE6.MTX", rows=["1","2"], columns=["1","2","3"], path=...)` | `row,1,2,3` + 2 rows, 122 bytes |

Measured values (independent read of the files):

```
1,6712.70751953125,228.03292846679688,301.7713623046875
2,5592.32177734375,13957.203125,3785.622314453125
```

```
County.ID | County.AREA | County.DATA ...
8637 | 176078233884.46243 | 25019 | 25 | NANTUCKET MA | 6012
```

Two contract facts learned the hard way:

- `tc_layer_values` returns `[1, row_count, rows]` where **each row is a list of
  `[field_name, value]` pairs**, not a flat value array. The first version of the
  export assumed flat rows and answered "macro returned no rows".
- The CSV is written UTF-8 **with a BOM** (`utf-8-sig`); without it Excel opens the
  CJK field names as mojibake.
- A missing `.mtx` surfaces as `There was an macro error ...` plus a `Note` dialog
  saying `File ... was not found.` -- read `dialogs`, not the top-level message.

## 31.0 Record creation: five shapes, one workspace error (2026-12-07)

`AddRecord` / `AddRecords` are the operators that would let the plugin create rows
(and therefore features) instead of only reading them. They were probed on a layer
we own -- `C:\Users\ZZ\TransCAD\v2\Net2.dbd`, view `Line`, fields `ID/Length/Dir`,
17 records -- so nothing tutorial or read-only was touched.

| shape | answer |
| --- | --- |
| `AddRecord(layer, {1001,1.5,0})` | `Invalid fields array.` |
| `AddRecord(, {1001,1.5,0})` | `Invalid fields array.` |
| `AddRecord({"ID","Length","Dir"}, {1005,5.5,0})` | `Parameter 1 has wrong type ... Expected String, found Array.` |
| `AddRecord(layer, {{"ID",1007},{"Length",7.5},{"Dir",0}})` | `dberr, 901` (workspace error) twice, then `Could not find: Map|Net Test.` |

Two facts fall out of that table:

1. **Argument 1 must be a layer name string.** Passing the field array moves the
   failure from `Invalid fields array` to a type error, which pins down the slot.
2. **Argument 2 is rejected as "fields array" when it is a plain value array**, and
   the field-pair array passes that check but then fails inside the database layer
   with `dberr, 901`.

The second failure is not a normal parameter error: after it, **every** call on the
instance failed -- `tc_rec_count("County")` and even `tc_ping` answered the same
`dberr, 901` -- until `tcw.exe` was restarted. `tc_reset` alone was not enough,
because the workspace, not the COM reference, was in the error state. Our data was
never touched: every `Net2.*` file kept its 2026-12-06 20:15 timestamp and the map
still reported 27 counties afterwards.

Consequences shipped with this round:

- `AddRecord`, `AddRecords` joined `CreateFigure` and `SaveLayoutToImage` in
  `CRASHY_FUNCTIONS`; `tc_call` now refuses them with this measured reason instead of
  wedging the session.
- `docs/coverage.json` moved both to **blocked** (ready 50 / macro 10 / blocked 20 /
  untested 2 / undefined 10).
- The route to create features stays **ImportShapefile → AddLayer** (v0.15.0), which is
  measured end to end.

One real bug came out of the recovery: `tc_open_map(reuse=true)` remembered the map
name in `OPENED_PATHS` and handed it back even after TransCAD restarted, so the caller
got `reused: true` with `layers: []` and every later `SetLayer` answered
`Cannot find view County.` The reuse path now verifies the name against `GetMapNames`
(falling back to a `GetMapLayers` probe when the engine cannot list windows) and drops
the tracked entry when the window is gone.

## 32.0 The third argument of ImportShapefile does not carry a schema (2026-12-07)

Round 19 concluded that importing a shapefile rebuilds the attribute table, and that
the columns we write into the `.dbf` never reach TransCAD. The open question was
whether `ImportShapefile(shp, dbd, <arg3>)` is the mapping switch. It is not.

Controlled pair, same source file
(`C:\Users\ZZ\TransCAD\rt4\hw_attr\hw_attr_rw.shp`, 1 329 polylines, `.dbf` columns
`GID, PARTS, POINTS, LENGTH_KM`):

| import | third argument | resulting fields |
| --- | --- | --- |
| `rt6\hw_map.dbd` -> layer `Attr Test` | `["GID", "LENGTH_KM"]` | `ID, Length, Dir` |
| `rt6\hw_ctl.dbd` -> layer `Attr Control` | `null` | `ID, Length, Dir` |

Both layers hold 1 329 records, so the geometry arrives either way and the argument
array is accepted without complaint -- it simply has no effect on the table.

What that pins down:

- `ImportShapefile` accepts an array in slot 3, but the schema is engine-generated
  (`ID`, `Length`, `Dir`) no matter what is passed, including an invalid column name.
- Attributes therefore travel **out** of TransCAD through `tc_export_table` (values) and
  our own `_rw` shapefile (geometry + our columns, for external GIS), and they travel
  **in** only as geometry; anything the analysis needs must be recomputed inside
  TransCAD (`Length` is recomputed by the engine, `GID` can be re-derived from the
  record handle order).
- A silent no-op is worse than an error: the same "accepted, ignored" pattern already
  cost a round on `ExportShapefile` slot 3, which also writes geometry only.
