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

// Diagnostics: deliberately no `on Error`, so the engine's own sentence reaches the
// watchdog and comes back as `dialogs: [{text: [...]}]`. This is the cheapest way to
// learn why a call fails when the guarded form only says "error".
Macro "tc_diag_set_scope" (x, y, w, h)

    SetMapScope(null, Scope(Coord(x, y), w, h, 0))
    return({1, "scope set"})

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
