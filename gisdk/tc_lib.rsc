// dsh-transcad GISDK macro library.
//
// Facts measured on this build, each one paid for with a modal box:
//   * The automation entry point is the Macro method: Macro(name, ui_database, *args).
//     RunMacro is not callable over COM (it answers "Function undefined").
//   * A failing call opens a modal "Note" box on TransCAD's hidden window and blocks the
//     caller forever. `on Error goto failed` catches runtime errors (SelectByQuery, for
//     one) but NOT type errors - those still raise the box, so the server also runs a
//     dialog watchdog that reads the box and clicks No.
//   * Coord takes Integers: "Expected Integer, found Real." Coordinates therefore cross the
//     macro boundary as 1e-7 degree integers, the same scale the COM Coord uses.
//   * Scope takes four arguments and wants Coords, not plain numbers.
//   * rscc, the resource compiler, is the fastest oracle on this build: it reports
//     "Unknown function X" and the true arity of everything else at compile time.

Macro "tc_ping"

    return("pong")

endMacro

Macro "tc_scope_wh" (x, y, w, h)

    on Error goto failed
    sc = Scope(Coord(x, y), w, h, 0)
    return({1, "scope built"})
failed:
    return({0, "error"})

endMacro

// LESSON3.RSC: "A scope is a center point, and a width and height in the current map
// units. The last argument to Scope() must be zero." SetMapScope is the framing call the
// COM surface does not expose - it replaces the missing ZoomToLayer/SetMapExtents pair.
Macro "tc_set_map_scope" (map, x, y, w, h)

    on Error goto failed
    SetMapScope(map, Scope(Coord(x, y), w, h, 0))
    return({1, "scope set"})
failed:
    return({0, "error"})

endMacro

// Which spelling of the map target SetMapScope accepts is not documented; these two
// variants let one round trip answer it instead of one guess per call.
Macro "tc_set_map_scope_null" (x, y, w, h)

    on Error goto failed
    SetMapScope(null, Scope(Coord(x, y), w, h, 0))
    return({1, "scope set (default map)"})
failed:
    return({0, "error"})

endMacro

Macro "tc_set_map_scope_view" (view, x, y, w, h)

    on Error goto failed
    SetMapScope(view, Scope(Coord(x, y), w, h, 0))
    return({1, "scope set (view)"})
failed:
    return({0, "error"})

endMacro

Macro "tc_get_map_scope" (map)

    on Error goto failed
    sc = GetMapScope(map)
    return({1, {sc.center.x, sc.center.y, sc.width, sc.height}})
failed:
    return({0, "error"})

endMacro

Macro "tc_set_map_scope_arr" (map, coords)

    on Error goto failed
    SetMapScope(map, GetArrayScope(coords))
    return({1, "scope set from coords"})
failed:
    return({0, "error"})

endMacro

Macro "tc_scope_union_probe" (x1, y1, x2, y2)

    on Error goto failed
    a = Scope(Coord(x1, y1), 10, 10, 0)
    b = Scope(Coord(x2, y2), 10, 10, 0)
    u = ScopeUnion(a, b)
    return({1, {u.center.x, u.center.y, u.width, u.height}})
failed:
    return({0, "error"})

endMacro

Macro "tc_new_map_scope" (name, x, y, w, h)

    on Error goto failed
    CreateMap(name, {Scope(Coord(x, y), w, h, 0)})
    return({1, name})
failed:
    return({0, "error"})

endMacro

// Diagnostics: deliberately no `on Error`, so the engine's own sentence reaches the
// watchdog and comes back as `dialogs: [{text: [...]}]`. This is the cheapest way to
// learn why a call fails when the guarded form only says "error".
Macro "tc_diag_set_scope" (x, y, w, h)

    SetMapScope(null, Scope(Coord(x, y), w, h, 0))
    return({1, "scope set"})

endMacro

Macro "tc_diag_new_map" (name, x, y, w, h)

    CreateMap(name, {Scope(Coord(x, y), w, h, 0)})
    return({1, name})

endMacro

// CreateMap guesses. Each variant is a separate macro so the watchdog returns the
// engine's own sentence for that shape only.
Macro "tc_diag_new_map_flat" (name, x, y, w, h)

    CreateMap(name, {{x, y}, w, h, 0})
    return({1, name})

endMacro

Macro "tc_diag_new_map_pair" (name, x, y, w, h)

    CreateMap(name, {{x, y}, w, h})
    return({1, name})

endMacro

// Drawing on a map: LESSON3.RSC:234 shows `AddAnnotation(, "Polyline", {{"Points", coords}, ...})`
// with an empty first argument meaning "the default map". COM could never do this: it
// was refused with "error (0)" no matter the argument shape.
Macro "tc_diag_annotate" (x1, y1, x2, y2)

    AddAnnotation(, "Polyline", {{"Points", {Coord(x1, y1), Coord(x2, y2)}},
                                 {"Line color", ColorRGB(65535, 1, 1)},
                                 {"Line width", 4.0}})
    return({1, "drawn"})

endMacro

Macro "tc_diag_annotate_map" (mapname, x1, y1, x2, y2)

    AddAnnotation("Map|" + mapname, "Polyline", {{"Points", {Coord(x1, y1), Coord(x2, y2)}},
                                                {"Line color", ColorRGB(65535, 1, 1)},
                                                {"Line width", 4.0}})
    return({1, "drawn"})

endMacro

Macro "tc_annotate_line" (mapname, x1, y1, x2, y2, red, green, blue, width)

    on Error goto failed
    AddAnnotation("Map|" + mapname, "Polyline",
                  {{"Points", {Coord(x1, y1), Coord(x2, y2)}},
                   {"Line color", ColorRGB(red, green, blue)},
                   {"Line width", width}})
    return({1, "drawn"})
failed:
    return({0, "error"})

endMacro

// Network building, shaped after LESSON1/2/3.RSC:23 -
// where each linkflds entry is {network field, forward field, reverse field}.
Macro "tc_diag_network" (mapname, layer, netfile)

    curr = GetLayer()
    SetLayer(layer)
    linkflds = {{"Length", layer + ".Length", layer + ".Length"},
                {"[Travel Time]", layer + ".[Travel Time]", layer + ".[Travel Time]"}}
    net = createNetwork(, netfile, "Net_" + layer, linkflds, , )
    SetLayer(curr)
    return({1, net})

endMacro

Macro "tc_create_network" (mapname, layer, netfile)

    on Error goto failed
    curr = GetLayer()
    SetLayer(layer)
    linkflds = {{"Length", layer + ".Length", layer + ".Length"},
                {"[Travel Time]", layer + ".[Travel Time]", layer + ".[Travel Time]"}}
    net = createNetwork(, netfile, "Net_" + layer, linkflds, , )
    SetLayer(curr)
    return({1, net})
failed:
    SetLayer(curr)
    return({0, "error"})

endMacro

// Shortest path in one call, chained as LESSON1.RSC:114-127 does it, except the
// endpoints are taken from real geometry: LocateNearestRecords on the link layer
// finds links, and GetPoint(rh2id(rh)) hands back a coordinate in map units, so no
// projected coordinate has to be guessed.
Macro "tc_diag_route" (netfile)

    SetLayer("Highway")
    net = createNetwork(, netfile, "Net_Highway",
                        {{"Length", "Highway.Length", "Highway.Length"}}, , )
    rhs = LocateNearestRecords(Coord(0, 0), 1000000000, null)
    SetLayer("CDF Node Layer")
    nr = LocateNearestRecords(Coord(0, 0), 1000000000, null)
    if nr = null then return({0, "no node layer records"})
    node1 = rh2id(nr[1])
    node2 = rh2id(nr[nr.length])
    sp = ShortestPath(net, {node1, node2}, 1, )
    return({1, sp[1], rhs.length, nr.length, node1, node2})

endMacro

// Route and draw: create the network, snap two points onto nodes, run ShortestPath,
// turn the returned link list back into geometry with PathCoords (LESSON3.RSC:217)
// and draw it as an annotation, so the answer is visible and not just a number.
Macro "tc_route_draw" (mapname, layer, nodelayer, netfile)

    on Error goto failed
    // Lesson learned the hard way: block-form `if ... then` / multi-line conditions in
    // this dialect do not behave like C - a guard `if nc <= 0 then` fired while nc was
    // 901, which made every earlier attempt report an empty node layer. This macro
    // therefore uses no conditionals at all; a null list fails naturally on the index.
    SetLayer(layer)
    curr = GetLayer()
    warm = LocateNearestRecords(Coord(0, 0), 1000000000, null)
    SetLayer(nodelayer)
    nodes = LocateNearestRecords(Coord(0, 0), 1000000000, null)
    node1 = rh2id(nodes[1])
    node2 = rh2id(nodes[nodes.length])
    SetLayer(layer)
    net = createNetwork(, netfile, "Net_" + layer,
                        {{"Length", layer + ".Length", layer + ".Length"}}, , )
    sp = ShortestPath(net, {node1, node2}, 1, )
    coords = PathCoords(layer + ".ID", sp[2], sp[3])
    AddAnnotation("Map|" + mapname, "Polyline",
                  {{"Points", coords},
                   {"Line color", ColorRGB(65535, 1, 1)},
                   {"Line width", 6.0}})
    SetLayer(curr)
    return({1, sp[1], sp[2].length, node1, node2, nodes.length})
failed:
    SetLayer(curr)
    return({0, "error"})

endMacro

// Diagnose the lookup step by step: report the current layer and how many records
// each LocateNearestRecords call sees, without swallowing the error.
Macro "tc_diag_nodes" (layer, nodelayer)

    SetLayer(layer)
    a = GetLayer()
    before = LocateNearestRecords(Coord(0, 0), 1000000000, null)
    SetLayer(nodelayer)
    b = GetLayer()
    after = LocateNearestRecords(Coord(0, 0), 1000000000, null)
    c1 = -1
    c2 = -1
    if before <> null then c1 = before.length
    if after <> null then c2 = after.length
    return({1, a, b, c1, c2})

endMacro

// Probe CreateMatrix shapes with NO error handler on purpose: the engine stops at the
// first refusal and the watchdog hands back its sentence plus the source line, which
// is how the failing shape gets identified.
Macro "tc_diag_matrix" (name)

    m1 = CreateMatrix({1, 2, 3}, {1, 2, 3}, null)
    m2 = CreateMatrix({"A", "B"}, {"C", "D"}, null)
    m3 = CreateMatrix({1, 2, 3}, null, name)
    return({1, "three built"})

endMacro

// Probe CreateTheme argument shapes: classification method as a number and as a name,
// with the class count in the fourth slot.
Macro "tc_diag_theme" (layer, field, method, classes)

    // The field is resolved against the CURRENT layer, so the layer must be current
    // before CreateTheme or it answers "Field X not found on the current layer".
    SetLayer(layer)
    t = CreateTheme(layer, field, method, classes, null)
    return({1, "theme built", method})

endMacro

// Build a thematic map and try to put its legend on the map window. No error handler:
// the first refusal comes back through the watchdog with the source line.
Macro "tc_theme_draw" (mapname, layer, field, method, classes, how)

    SetLayer(layer)
    t = CreateTheme(layer, field, method, classes, null)
    // ShowTheme takes two arguments; every other "apply the theme" name this build
    // knows nothing about (UpdateTheme, ApplyTheme, DrawTheme, SetTheme all unknown).
    // `how` selects the second argument so its type can be probed without a rebuild.
    if how = 1 then ShowTheme(t, 1)
    if how = 2 then ShowTheme(t, 0)
    if how = 3 then ShowTheme(t, mapname)
    if how = 4 then ShowTheme(t, "Map|" + mapname)
    if how = 5 then ShowTheme(t, layer)
    RedrawMap()
    return({1, "theme shown", method, classes, how})

endMacro

// The fifth slot is the theme's own name: pass one and the theme is bound to the map,
// which is what makes it visible without ShowTheme.
Macro "tc_theme_named" (layer, field, method, classes)

    SetLayer(layer)
    // Fifth slot is an options ARRAY (a string answers "Expected Array, found String").
    t = CreateTheme(layer, field, method, classes, {})
    RedrawMap()
    return({1, "theme created", method, classes})

endMacro

// Route between two caller-supplied points (point-based snapping). a huge radius returns EVERY node in storage
// order (so the point does not choose anything), while a radius a few miles wide
// returns only the nodes around the point. Coordinates come from GetPoint on the node
// layer, so nothing has to be guessed and the caller's points are honoured.
// x1/y1/x2/y2 are the caller's endpoints in map units. Macro arguments arrive as Reals
// and Coord wants Integers, hence R2I. Before 0.27.1 this macro took only four
// arguments and silently routed between the node layer's first and last node, so the
// points the server passed in were dropped.
Macro "tc_route_between" (mapname, layer, nodelayer, netfile, x1, y1, x2, y2)

    on Error goto failed
    SetLayer(layer)
    curr = GetLayer()
    SetLayer(nodelayer)
    units = GetMapUnits("Plural")
    radius = R2I(5 * GetUnitSize("Miles", units))
    pa = Coord(R2I(x1), R2I(y1))
    pb = Coord(R2I(x2), R2I(y2))
    na = LocateNearestRecords(pa, radius, null)
    nb = LocateNearestRecords(pb, radius, null)
    node1 = rh2id(na[1])
    node2 = rh2id(nb[1])
    SetLayer(layer)
    net = createNetwork(, netfile, "Net_" + layer,
                        {{"Length", layer + ".Length", layer + ".Length"}}, , )
    sp = ShortestPath(net, {node1, node2}, 1, )
    coords = PathCoords(layer + ".ID", sp[2], sp[3])
    AddAnnotation("Map|" + mapname, "Polyline",
                  {{"Points", coords},
                   {"Line color", ColorRGB(1, 65535, 1)},
                   {"Line width", 6.0}})
    SetLayer(curr)
    return({1, sp[1], sp[2].length, node1, node2, na.length, nb.length, radius})
failed:
    SetLayer(curr)
    return({0, "error"})

endMacro

// Coordinates of the first two nodes, so the caller can learn what a point on this
// network looks like in map units (a Coord has no x/y properties; the values are read
// through the .NET side instead).
Macro "tc_nodes_probe" (nodelayer)

    on Error goto failed
    SetLayer(nodelayer)
    nodes = LocateNearestRecords(Coord(0, 0), 1000000000, null)
    pa = GetPoint(rh2id(nodes[1]))
    pb = GetPoint(rh2id(nodes[2]))
    return({1, nodes.length, pa, pb})
failed:
    return({0, "error"})

endMacro

// CreateMap(name, {{"Scope", scope}}) is the shape this build accepts; every other
// arrangement answered "An initial scope must be specified to create a map." The scope
// comes from Scope(Coord(x, y), width, height, 0) - the trailing zero is required and
// the Coord values are characters of 1e-7 degree, so they must be integers.
Macro "tc_create_map" (name, x, y, w, h)

    on Error goto failed
    sc = Scope(Coord(R2I(x), R2I(y)), w, h, 0)
    m = CreateMap(name, {{"Scope", sc}})
    return({1, m})
failed:
    return({0, "error"})

endMacro

// CreateMatrix takes three arguments and wants an array first; "Bad row index
// specification." means the array has to describe rows, not just list them. These four
// macros try the shapes a row/column specification could plausibly take.

// CreateMatrix reached a clearer contract: arg1 and arg2 take string arrays (numeric
// row ids answer "Bad row index specification.") and arg3 is an options array, not the
// matrix name. These two try the two option shapes for the name.

// The options array must carry "File Name": a TransCAD matrix is a .mtx file, so the
// third argument names where it goes rather than what it is called.

// Option arrays in this dialect are arrays of pairs when they nest; a flat
// {"File Name", path} was still read as "missing", so these two try the nested pair and
// the unspaced spelling.

// Diagnostic twin of tc_mat_h: no error handler, so the engine sentence reaches the
// caller instead of a bare "error".

// "Bad row index specification." with the file option in place means the index array is
// a specification, not a list: this reads it as {first, last, step}.

// Rows and columns may need an id/name pair each, the way matrix table entries usually
// travel in this dialect.

// Matrices: opening one is the half that does not depend on the unknown row-index
// shape, and there are sample .mtx files in the tutorial data to prove it.
Macro "tc_open_matrix" (path)

    on Error goto failed
    m = OpenMatrix(path, null, null)
    return({1, m})
failed:
    return({0, "error"})

endMacro

Macro "tc_matrix_names"

    names = GetMatrixNames()
    return({1, names.length})

endMacro

// Name scan: what can read or write a matrix value. Unknown names come back as build
// warnings, which tc_macro_build reports.
Macro "tc_matrix_scan"

    a1 = GetMatrixValue()
    a2 = SetMatrixValue()
    a3 = GetMatrixValues()
    a4 = SetMatrixValues()
    a5 = GetMatrixRowIds()
    a6 = GetMatrixColIds()
    a7 = GetMatrixRows()
    a8 = GetMatrixCols()
    a9 = GetMatrixDimension()
    a10 = SaveMatrix()
    a11 = CloseMatrix()
    a12 = MatrixToTable()
    return({1, "scanned"})

endMacro

// Text annotations: unresolved. `{"Font", "Arial"}` answers "A font must be provided",
// `{"Font", {"Arial", 12}}` is not a font either, and adding a size key answers
// "Font size is not valid" whatever the key or the value type. Left out on purpose.

// Framing by layer extent: the only route that needs no projection maths. If the
// engine has no GetLayerScope this fails at compile time, which is the answer.
Macro "tc_zoom_layer" (layer)

    on Error goto failed
    SetMapScope(, GetLayerScope(layer))
    return({1, layer})
failed:
    return({0, "error"})

endMacro

Macro "tc_rec_count" (layer)

    on Error goto failed
    return({1, GetRecordCount(layer, null)})
failed:
    return({0, "error"})

endMacro

Macro "tc_field_values" (layer, field)

    on Error goto failed
    return({1, GetFieldValues(layer, field)})
failed:
    return({0, "error"})

endMacro

Macro "tc_field_names" (layer)

    on Error goto failed
    return({1, GetFields(layer, null)})
failed:
    return({0, "error"})

endMacro

Macro "tc_coord_probe" (x, y)

    on Error goto failed
    c = Coord(x, y)
    return({1, "coord built"})
failed:
    return({0, "error"})

endMacro

Macro "tc_scope_probe" (w, s, e, n)

    on Error goto failed
    sc = Scope(Coord(w, s), Coord(e, n), null, null)
    return({1, "scope built"})
failed:
    return({0, "error"})

endMacro

Macro "tc_scope_real_probe" (x, y, zoom)

    on Error goto failed
    sc = Scope(Coord(x, y), zoom, null, null)
    return({1, "scope built"})
failed:
    return({0, "error"})

endMacro

Macro "tc_new_map" (name, x, y, zoom)

    on Error goto failed
    sc = Scope(Coord(x, y), zoom, null, null)
    CreateMap(name, sc)
    return({1, name})
failed:
    return({0, "error"})

endMacro

// CreateMap's second argument is an Array, not a Scope:
// "Parameter 2 has wrong type to function CreateMap. Expected Array, found Scope."
Macro "tc_new_map_arr" (name)

    on Error goto failed
    CreateMap(name, {})
    return({1, name})
failed:
    return({0, "error"})

endMacro

Macro "tc_new_map_arr2" (name, x, y, zoom)

    on Error goto failed
    sc = Scope(Coord(x, y), zoom, null, null)
    CreateMap(name, {sc})
    return({1, name})
failed:
    return({0, "error"})

endMacro

// The options array is named, not positional - the engine only says so indirectly
// ("An initial scope must be specified") whenever the scope is not where it looks for it.
Macro "tc_new_map_named" (name, x, y, zoom)

    on Error goto failed
    sc = Scope(Coord(x, y), zoom, null, null)
    CreateMap(name, {"Scope", sc})
    return({1, name})
failed:
    return({0, "error"})

endMacro

Macro "tc_new_map_pairs" (name, x, y, zoom)

    on Error goto failed
    sc = Scope(Coord(x, y), zoom, null, null)
    CreateMap(name, {{"Scope", sc}})
    return({1, name})
failed:
    return({0, "error"})

endMacro

// Matrix values are reachable: GetMatrixValue takes 3 arguments and SetMatrixValue 4,
// so an opened matrix can be read and written by index. This probe reads one cell.
Macro "tc_matrix_read" (path, i, j)

    on Error goto failed
    m = OpenMatrix(path, null, null)
    v = GetMatrixValue(m, i, j)
    return({1, v})
failed:
    return({0, "error"})

endMacro

// GetMatrixValue wants a "Matrix Currency", not a Matrix: the Python sample calls
// CreateMatrixCurrency for exactly this. This scan settles which names exist, and
// tc_matrix_read2 reads a cell through the currency.
Macro "tc_matrix_scan2"

    b1 = CreateMatrixCurrency()
    b2 = SetMatrixCurrency()
    b3 = GetMatrixCurrency()
    return({1, "scanned"})

endMacro

Macro "tc_matrix_read2" (path, i, j)

    on Error goto failed
    m = OpenMatrix(path, null, null)
    cur = CreateMatrixCurrency(m)
    v = GetMatrixValue(cur, i, j)
    return({1, v})
failed:
    return({0, "error"})

endMacro

// Opening a matrix and reading one cell takes three steps: OpenMatrix gives a Matrix,
// CreateMatrixCurrency turns it into the Matrix Currency that GetMatrixValue accepts,
// and the row/column arguments are String ids, not numbers.
Macro "tc_matrix_cell" (path, r, c)

    on Error goto failed
    m = OpenMatrix(path, null, null)
    cur = CreateMatrixCurrency(m, null, null, null, null)
    v = GetMatrixValue(cur, r, c)
    return({1, v})
failed:
    return({0, "error"})

endMacro

// ---- round 9 probes: text annotations and layouts -------------------------
// A polyline annotation takes {"Points", {Coord, Coord}}; text most likely takes the
// same key with a one-element array, not a singular "Point".
Macro "tc_text_e" (mapname, x, y)

    on Error goto failed
    r = AddAnnotation(mapname, "Text", {{"Points", {Coord(x, y)}}, {"Text", "HELLO"}})
    return({1, "drawn"})
failed:
    return({0, "error"})

endMacro

Macro "tc_text_f" (mapname, x, y)

    on Error goto failed
    r = AddAnnotation(mapname, "Text", {{"Points", {Coord(x, y)}}, {"Text", "HELLO"}, {"Font", "Arial"}})
    return({1, "drawn"})
failed:
    return({0, "error"})

endMacro

Macro "tc_text_g" (mapname, x, y)

    on Error goto failed
    r = AddAnnotation(mapname, "Text", {{"Points", {Coord(x, y)}}, {"Text", "HELLO"}, {"Text color", ColorRGB(65535, 0, 0)}})
    return({1, "drawn"})
failed:
    return({0, "error"})

endMacro

Macro "tc_layout_a" (name)

    on Error goto failed
    l = CreateLayout(name, null)
    return({1, "created"})
failed:
    return({0, "error"})

endMacro

Macro "tc_layout_b" (name)

    on Error goto failed
    l = CreateLayout(name, {})
    return({1, "created"})
failed:
    return({0, "error"})

endMacro

// Diagnostic copy of the text-annotation attempt: no on Error, so the engine's own
// sentence reaches the watchdog instead of a bare "error".
Macro "tc_diag_text" (mapname, x, y)

    r = AddAnnotation(mapname, "Text", {{"Points", {Coord(x, y)}}, {"Text", "HELLO"}})
    return({1, "drawn"})

endMacro

// Record handles come from LocateNearestRecords, not from row numbers. With a handle,
// SetRecord positions the view and GetRecordValues reads that record's fields.
// Block syntax in this dialect is "if ... then do ... end" and "for ... do ... end".
Macro "tc_layer_values" (layer, px, py, max_rows)

    SetLayer(layer)
    pt = Coord(R2I(px), R2I(py))
    rhs = LocateNearestRecords(pt, 1000000000, null)
    if rhs = null then do
        return({0, 0})
    end
    n = rhs.length
    if n > max_rows then do
        n = max_rows
    end
    Dim out[n]
    for i = 1 to n do
        SetRecord(, rhs[i])
        out[i] = GetRecordValues(layer, rhs[i], null)
    end
    return({1, n, out})

endMacro

// Same read, but the search point comes from the layer's own scope so the caller does not
// have to know the projection. A huge radius returns every record, in storage order.
Macro "tc_layer_rows" (layer, max_rows)

    SetLayer(layer)
    sc = GetLayerScope(layer)
    pt = sc.center
    rhs = LocateNearestRecords(pt, 1000000000, null)
    if rhs = null then do
        return({0, 0})
    end
    n = rhs.length
    if n > max_rows then do
        n = max_rows
    end
    Dim out[n]
    for i = 1 to n do
        SetRecord(, rhs[i])
        out[i] = GetRecordValues(layer, rhs[i], null)
    end
    return({1, n, out})

endMacro
// ImportShapefile is proven; ExportShapefile has arity 3 and is the way out of TransCAD.
Macro "tc_export_shp" (layer, path)

    SetLayer(layer)
    r = ExportShapefile(layer, path, null)
    return({1, r})

endMacro
// ExportShapefile's third argument is an Array, but measured on this build it changes nothing:
// naming fields still writes .shp + .shx only, with no .dbf. Keep the geometry-only form and let
// the caller attach attributes (scripts/shp_rewrite.py does exactly that).
Macro "tc_export_shp_fields" (layer, path)

    SetLayer(layer)
    r = ExportShapefile(layer, path, {"ID", "LENGTH", "Lanes", "Speed"})
    return({1, r})

endMacro

// Two tools (tc_matrix_set, tc_matrix_values) pointed at macros that a cleanup pass had deleted.
// These are the versions they call now; both work on any opened .mtx, including a copy of a
// template, which is the only way this build can produce a matrix with new values.
Macro "tc_matrix_write" (path, r, c, v)

    m = OpenMatrix(path, null, null)
    cur = CreateMatrixCurrency(m, null, null, null, null)
    prev = GetMatrixValue(cur, r, c)
    SetMatrixValue(cur, r, c, v)
    now = GetMatrixValue(cur, r, c)
    return({1, prev, now})

endMacro

Macro "tc_matrix_rows" (path, rows, cols)

    m = OpenMatrix(path, null, null)
    cur = CreateMatrixCurrency(m, null, null, null, null)
    vals = GetMatrixValues(cur, rows, cols)
    return({1, vals})

endMacro

// Text annotations: the font string "Arial|10" is accepted and AddAnnotation answers "drawn", yet the
// exported image never changes. Each variant below changes exactly one thing and draws at 40 points so
// a glyph would be unmistakable in a 1200x800 export.

// ---------------------------------------------------------------------------
// Round 22: what does CreateFigure accept as a figure type?
//
// The second argument has never been accepted: a map name, "Map|name" and an
// options array were all refused with the same generic error. The names below
// are the literals that sit next to "Figure" inside tcw.exe, so the type
// vocabulary is the last untested hypothesis. One parameterised macro keeps the
// probe cheap: the caller passes the candidate name and reads the engine text.
// ---------------------------------------------------------------------------

// OpenLayout takes a layout FILE, not a layout name ("File Fig Probe was not found."
// came from passing a name). Save one first, then probe both routes: reopen from
// disk, or reuse the handle CreateLayout hands back.
Macro "tc_layout_save" (layoutname, path)

  l = CreateLayout(layoutname, null)
  SaveLayout(l, path, null)
  return({1, "saved"})

endMacro

// ---- polygon geometry: GetArea returns the rings -------------------------
// Measured: GetArea(id) answers {1, {parts}, {Coord,...}} - the third element is
// the vertex array - and AddAnnotation answers an Integer handle that
// DropAnnotation(map, handle) accepts. So an area record can be drawn and erased.
Macro "tc_area_draw" (map, layer, id, doframe)

  SetLayer(layer)
  a = GetArea(id)
  pts = a[3]
  h = AddAnnotation("Map|" + map, "Polyline", {{"Points", pts}, {"Line color", ColorRGB(65535, 32768, 0)}, {"Line width", 3.0}})
  if doframe then SetMapScope(, GetArrayScope(pts))
  return({1, pts, h})

endMacro

Macro "tc_area_drop" (map, handle)

  DropAnnotation("Map|" + map, handle)
  return({1, "dropped"})

endMacro

// ---- round 25 probes: remaining untested names -------------------------
// Each macro takes one shape only, so a failure names the shape that failed.

Macro "tc_rename_layer" (map, layer, newname)
  SetLayer(layer)
  RenameLayer(layer, newname, {})
  return({1, newname})
endMacro

// ---- 实验用：一次调用填充整张 OD 矩阵 -----------------------------------
// path: .mtx 副本；ids: 行列 id 字符串数组（行列同序）；vals: 按行展开的 n*n 个数值。
Macro "tc_matrix_fill" (path, ids, vals)

  m = OpenMatrix(path, null, null)
  cur = CreateMatrixCurrency(m, null, null, null, null)
  n = ids.length
  k = 1
  done = 0
  for i = 1 to n do
    for j = 1 to n do
      SetMatrixValue(cur, ids[i], ids[j], vals[k])
      k = k + 1
      done = done + 1
    end
  end
  return({1, done, n})

endMacro

// Read matrix row/column index labels and core names natively inside GISDK
// (positional COM cannot hold a Matrix handle across calls).
Macro "tc_matrix_meta" (path)

  on Error goto failed
  m = OpenMatrix(path, null, null)
  cores = GetMatrixCoreNames(m)
  cur = CreateMatrixCurrency(m, null, null, null, null)
  r_ids = GetMatrixRowLabels(cur)
  c_ids = GetMatrixColumnLabels(cur)
  return({1, r_ids, c_ids, cores})
failed:
  return({0, "error"})

endMacro

// Read a block of cells from a specific matrix core (passing null/"" reads default first core).
Macro "tc_matrix_rows_core" (path, core, rows, cols)

  on Error goto failed
  m = OpenMatrix(path, null, null)
  target = core
  if target = null then do
    cores = GetMatrixCoreNames(m)
    target = cores[1]
  end
  if Len(target) = 0 then do
    cores = GetMatrixCoreNames(m)
    target = cores[1]
  end
  cur = CreateMatrixCurrency(m, target, null, null, null)
  vals = GetMatrixValues(cur, rows, cols)
  return({1, vals, target})
failed:
  return({0, "error"})

endMacro

// Dynamically create a brand-new .mtx with arbitrary zone IDs and multi-core support
// from a CSV (FromZone,ToZone,<core1>,<core2>...) via OpenTable("CSV") + CreateMatrixFromView.
Macro "tc_matrix_from_csv" (csv_path, mtx_path, core_fields)

  on Error goto failed
  vw = OpenTable("DSH_CSV_MTX", "CSV", {csv_path, null})
  opts = {{"File Name", mtx_path}, {"Label", core_fields[1]}, {"Type", "Double"}}
  m = CreateMatrixFromView(core_fields[1], vw + "|", "FromZone", "ToZone", core_fields, opts)
  CloseView(vw)
  cur = CreateMatrixCurrency(m, null, null, null, null)
  r_ids = GetMatrixRowLabels(cur)
  c_ids = GetMatrixColumnLabels(cur)
  cores = GetMatrixCoreNames(m)
  return({1, r_ids, c_ids, cores})
failed:
  return({0, "error"})

endMacro
