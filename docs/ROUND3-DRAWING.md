# Round 3 — drawing on an image: from a browser tile to a modelled network

The question this round answers: *can the plugin find a place the user names, take its imagery,
draw the roads on it, and build traffic analysis zones, a network and centroids from that?*

Short answer: **yes for everything that produces geometry from data; no for letting TransCAD
invent geometry.** The engine has no drawing primitive (`CreateMap` needs a native Scope object this
bridge cannot build, and there is no `CreateLine`/`AddFeature`), so every object is authored as a
shapefile outside TransCAD and then imported. That is not a shortcut — it is the only path that
worked, and it is how the numbers below were produced.

## The chain, with what actually happened

| Step | Tool | Measured result |
| --- | --- | --- |
| 1. Find the area | `fetch_tiles.py` (bundled helper) | Amap satellite `style=6` z16, 5×5 grid → `_sandbox\tiles\lg_sat.png` 1280×1280, bounds `114.23035–114.25781 / 22.70526–22.73059` (Longgang, Shenzhen) |
| 2. Road layer for tracing | same, `style=8` | `lg_roadnet.png`, same bounds; the road paint is warm and saturated, the rest is grey/white |
| 3. Trace centrelines | `tc_raster_to_lines` | mask 10.6 % → close(2) → skeleton 18 294 px → **866 polylines / 2 015 vertices / 35.61 km**, longest 0.81 km |
| 4. Zones + centroids + connectors | `tc_make_taz` | 16 zones (4×4), 16 centroids, 16 connectors to the nearest road vertex, plus the road layer itself |
| 5. Into TransCAD | `tc_import_shapefile` + `tc_add_layer` | area → table `Area`, line → `Line`, point → `Point`; layers `LG Zones / LG Roads / LG Centroids / LG Connectors` all `confirmed: true` |
| 6. Analysis | `tc_analysis` | 941 nodes, 1 149 edges, 45 generated OD pairs, 179 link loadings, total flow 14 320, max V/C 4.0 |
| 7. Visual check | helper overlay | `_sandbox\taz\taz_overlay.png` (zones/centroids/connectors on the imagery), `assignment_traffic.png` (V/C colouring) |

## Why the drawing has to go through a shapefile

TransCAD's COM surface exposes exactly one geometry-accepting call: `ImportShapefile(shp, dbd, null)`.
Everything the plugin "draws" is therefore a shapefile it wrote first. Three format details were
learned the hard way, each by the engine refusing the file:

* **PolyLine and Polygon records carry their own bounding box** (`Box[4]` before the part table).
  Without it `ImportShapefile` raises a *modal dialog* inside TransCAD: the COM call never returns,
  so the failure shows up as a client timeout, not an error. That is the single most expensive
  mistake of this round.
* **The `.shp` header length is total bytes / 2** and record numbers are 1-based ordinals, not
  offsets. A wrong header still opens in some readers and is rejected here.
* **dBASE field descriptors are 32 bytes: 11 for the name**, not 10. Three missing bytes shift the
  whole field table, and the engine reads field names as fragments.

## What the engine still refuses

* framing: the view cannot be moved to a given extent (`SetMapExtents`, `ZoomToLayer`, `SetMapScale`
  are all `Function undefined.`; `RedrawMap` accepts only one argument; rewriting `lon_0`/`lat_0` in a
  `.map` copy changes nothing). So a Longgang layer stacked on the tutorial `World Countries` map is
  registered, verified and queryable, but the exported image still shows Europe. Geographic
  verification therefore happens on the imagery overlay, not inside TransCAD.
* topology: `createNetwork`, `CreateMatrix`, `ShortestPath` are refused (see `docs/ROUND2-NETWORK.md`),
  which is why the assignment runs in `analysis_shortest_path.py`. It rebuilds connectivity by
  fusing traced segment ends within `--snap-m` (15 m default → 1 966 raw ends became 941 nodes).
  Without that fuse the assignment silently reports **0 trips assigned** while looking finished.

## Honest limits of what was drawn

* the road geometry follows the painted casing of a map tile, not a survey centre line; junctions are
  approximate, and roads hidden under labels or trees are missing;
* zones are a 4×4 rectangle over the study extent, not real administrative or census geography —
  replace them with digitised boundaries when those exist;
* speeds and capacities are constants (35 km/h, 240 veh), so V/C is a relative loading, not a
  calibrated model.

## Reusing it for another place

```
fetch_tiles.py --place <lon,lat> --zoom 16 --grid 5 --out tiles/area.png     # or open in the agent browser and screenshot
tc_raster_to_lines(image=tiles/area.png, geo=tiles/area.json, out=draw/area.json)
tc_make_taz(geo=tiles/area.json, roads=draw/area.json, rows=6, cols=6, out=draw/area.shp)
tc_draw_features(source=user_area.geojson, map="<map>", layer_prefix="Study ")
tc_analysis(network=draw/area.json, auto_od=12, geo=tiles/area.json, base=tiles/area.png)
```

A user-supplied screenshot works the same way: `tc_geo_pixels` turns the pixels they click into
lon/lat using the mosaic bounds (`2.1458e-05°` per pixel east-west at z16), so a line drawn on their
image becomes coordinates the importer accepts.
