"""Cartography, thematic overlays, tile fetching, image calibration, and visual verification tools."""


from __future__ import annotations

import json
import math
import os
from typing import Any

from server.context import (
    CALIBRATE_IMAGE,
    FETCH_TILES,
    PLACE_RESOLVE,
    RASTER_TO_LINES,
    STYLE_OVERLAY,
    resolve_path,
)
from server.driver.com import DRIVER, GisdkError
from server.driver.helpers import _require, _run_py_script, fail
from server.driver.media import Image, ImageDraw, ImageFont, image_stats, verify
from server.driver.ui import desktop_size
from server.registry import A, DEFAULT_REGISTRY, N, O, S


IMAGE_FORMATS = {".bmp": "BITMAP", ".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG",
                 ".gif": "GIF", ".tif": "TIFF", ".tiff": "TIFF"}


FONT_FAMILIES = {
    "msyh": ("C:\\Windows\\Fonts\\msyh.ttc", "C:\\Windows\\Fonts\\msyhbd.ttc"),
    "simhei": ("C:\\Windows\\Fonts\\simhei.ttf",),
    "arial": ("C:\\Windows\\Fonts\\arial.ttf", "C:\\Windows\\Fonts\\arialbd.ttf"),
    "times": ("C:\\Windows\\Fonts\\times.ttf", "C:\\Windows\\Fonts\\timesbd.ttf"),
    "consolas": ("C:\\Windows\\Fonts\\consola.ttf", "C:\\Windows\\Fonts\\consolab.ttf"),
}


def _resolve_font(family: Any, size: int):
    """Pick a real font file; the family keyword never fails silently.

    Returns (font, path). A keyword that is not in FONT_FAMILIES falls back to the
    first family that exists on this machine, and the reply names the file used so a
    caller can see that its request was not honoured.
    """
    if ImageFont is None:
        return None, None
    order = []
    key = (family or "arial").strip().lower()
    if key in FONT_FAMILIES:
        order.extend(FONT_FAMILIES[key])
    for name in ("arial", "msyh", "simhei", "times", "consolas"):
        order.extend(FONT_FAMILIES[name])
    for path in order:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size), path
            except Exception:
                continue
    return ImageFont.load_default(), None


@DEFAULT_REGISTRY.tool(
    'tc_raster_to_lines',
    "Trace road centrelines from a screenshot or a map tile. The image is masked by colour, closed so the two edges of a road casing fuse, thinned to one-pixel lines, split into polylines at junctions and simplified. Pass the mosaic JSON from the tile fetcher so the output is georeferenced.",
    {
            "type": "object",
            "properties": {
                "image": S("raster to trace (screenshot or downloaded tile mosaic)"),
                "geo": S("mosaic JSON holding bounds + pixel size; omit for pixel-space output"),
                "out": S("output JSON of polylines; default draw/lines.json"),
                "mask": S("'roads' (warm saturated pixels) or 'dark' (ink on paper)"),
                "close": N("morphological closing radius that fuses road casings; default 2"),
                "epsilon": N("Douglas-Peucker tolerance in pixels; default 1.5"),
            },
            "required": ["image"],
            "additionalProperties": False,
        },
)
def tool_raster_to_lines(args: dict[str, Any]) -> dict[str, Any]:
    """Trace road centrelines out of a screenshot or map tile.

    This is the "draw over an image the user brought" path: a raster is masked by colour,
    closed so road casings fuse, thinned to one-pixel centre lines, cut into polylines at
    junctions and simplified. Coordinates come from the mosaic JSON written by the tile fetcher,
    so the result is already georeferenced.
    """
    image, image_info = resolve_path(_require(args.get("image"), "image"), kind="in")
    if not os.path.exists(image):
        return {"ok": False, "kind": "missing_file", "message": f"image not found: {image}", "path_info": image_info}
    out, out_info = resolve_path(str(args.get("out") or "draw/lines.json"), kind="out")
    argv = ["--image", image, "--out", out]
    if args.get("geo"):
        geo, _ = resolve_path(str(args["geo"]), kind="in")
        if not os.path.exists(geo):
            return {"ok": False, "kind": "missing_file", "message": f"mosaic JSON not found: {geo}"}
        argv += ["--geo", geo]
    argv += ["--mask", str(args.get("mask") or "roads")]
    argv += ["--close", str(int(args.get("close", 2)))]
    argv += ["--epsilon", str(float(args.get("epsilon", 1.5)))]
    report, error = _run_py_script(RASTER_TO_LINES, argv)
    if error:
        return {"ok": False, "kind": "generator_failed", "message": error, "path_info": out_info}
    return dict(report, ok=True, path_info=out_info)


@DEFAULT_REGISTRY.tool(
    'tc_fetch_tiles',
    "Fetch and stitch map tiles into a georeferenced mosaic (amap satellite by default). Writes the PNG plus a JSON with bounds and pixel size; that JSON is what makes later pixel/coordinate conversion exact.",
    {
            "type": "object",
            "properties": {
                "lon": N("centre longitude, GCJ-02"),
                "lat": N("centre latitude, GCJ-02"),
                "zoom": N("tile zoom, default 16"),
                "grid": N("tiles per side, default 5"),
                "provider": S("amap (satellite) | amap_roadnet | osm"),
                "out": S("output PNG path"),
            },
            "required": ["lon", "lat"],
            "additionalProperties": False,
        },
)
def tool_fetch_tiles(args: dict[str, Any]) -> dict[str, Any]:
    """Fetch and stitch map tiles into a georeferenced mosaic.

    This is the "bring the imagery in" step: it writes the PNG the user then draws on, plus a JSON
    that records the bounds and the pixel size. That JSON is the georeference - every later step
    (tc_geo_pixels, tc_raster_to_lines, tc_make_taz) reads it instead of asking for control points.
    """
    lon = args.get("lon")
    lat = args.get("lat")
    if lon is None or lat is None:
        return fail({"kind": "missing_required_argument", "message": "give lon and lat (GCJ-02; see tc_place_resolve)"})
    out, out_info = resolve_path(str(args.get("out") or "tiles/area.png"), kind="out")
    argv = [f"--lon={float(lon)}", f"--lat={float(lat)}",
            "--zoom", str(int(args.get("zoom") or 16)),
            "--grid", str(int(args.get("grid") or 5)),
            "--provider", str(args.get("provider") or "amap"),
            "--out", out]
    report, error = _run_py_script(FETCH_TILES, argv, timeout=300)
    if error:
        return fail({"kind": "generator_failed", "message": error, "path_info": out_info})
    payload = dict(report, ok=True, path=out, path_info=out_info)
    if os.path.exists(out):
        payload["stats"] = image_stats(out)
    return payload


@DEFAULT_REGISTRY.tool(
    'tc_calibrate_image',
    "Georeference any image the user brought (screenshot, scan, photo of a plan): give its four edges or two or more control points. Writes the same geo JSON a tile mosaic gets, so tracing, zones and analysis run on it unchanged.",
    {
            "type": "object",
            "properties": {
                "image": S("the picture to georeference (png/jpg)"),
                "bounds": S("'west,south,east,north' of the image edges"),
                "pixels": {"type": "array", "items": {"type": "object"},
                           "description": "control points [{lon,lat,px,py}], two or more, used when bounds is absent"},
                "provider": S("label kept in the record: screenshot | scan | photo | tile"),
                "source": S("where the image came from, for the record"),
                "out": S("output geo JSON path (default: alongside the image)"),
            },
            "required": ["image"],
            "additionalProperties": False,
        },
)
def tool_calibrate_image(args: dict[str, Any]) -> dict[str, Any]:
    """Georeference an image the user brought: a screenshot, a scan, a photo of a plan.

    The tile fetcher already produces the JSON every later step reads; this makes the same JSON for
    an arbitrary picture, either from its four edges or from two or more control points. That is what
    lets tracing, zones and analysis run on the user's own material instead of only on tiles.
    """
    image = args.get("image")
    if not image:
        return fail({"kind": "missing_required_argument", "message": "give image (png/jpg path)"})
    path, path_info = resolve_path(str(image), kind="in")
    if not os.path.isfile(path):
        return fail({"kind": "missing_file", "message": f"image not found: {path}", "path_info": path_info})
    bounds = args.get("bounds")
    pixels = args.get("pixels") or []
    if not bounds and len(pixels) < 2:
        return fail({"kind": "missing_required_argument",
                     "message": "give bounds='west,south,east,north', or at least two pixels [{lon,lat,px,py}]"})
    if args.get("out"):
        out, out_info = resolve_path(str(args["out"]), kind="out")
    else:
        out, out_info = os.path.splitext(path)[0] + ".json", path_info
    argv = [path, "-o", out]
    if bounds:
        argv += [f"--bounds={bounds}"]
    for point in pixels:
        try:
            argv += [f"--pixel={float(point['lon'])},{float(point['lat'])},{float(point['px'])},{float(point['py'])}"]
        except (KeyError, TypeError, ValueError):
            return fail({"kind": "wrong_argument_type",
                         "message": "each pixel control point needs lon, lat, px, py numbers"})
    if args.get("provider"):
        argv += ["--provider", str(args["provider"])]
    if args.get("source"):
        argv += ["--source", str(args["source"])]
    report, error = _run_py_script(CALIBRATE_IMAGE, argv, timeout=120)
    if error:
        return fail({"kind": "generator_failed", "message": error, "path_info": out_info})
    return dict(report, ok=True, path_info=out_info)


@DEFAULT_REGISTRY.tool(
    'tc_place_resolve',
    "Resolve a place to coordinates from what the browser gives you: a search URL (Baidu keeps the centre as BD-09 Mercator in @x,y,z, Amap as lnglat=) or an explicit lonlat. Returns GCJ-02 / WGS-84 / BD-09 plus the tile-fetch command to run next.",
    {
            "type": "object",
            "properties": {
                "url": S("address bar URL after searching a place (Baidu or Amap)"),
                "query": S("place name to search without a browser (keyless OSM search; returns candidates)"),
                "pick": N("which candidate index to use, default 0"),
                "limit": N("how many candidates to return, default 5"),
                "lonlat": S("'lng,lat' as an alternative to url"),
                "datum": {"type": "string", "enum": ["gcj02", "wgs84", "bd09ll", "bd09mc"], "description": "datum of lonlat, default gcj02"},
                "out": S("optional JSON output path"),
            },
            "additionalProperties": False,
        },
)
def tool_place_resolve(args: dict[str, Any]) -> dict[str, Any]:
    """Turn what a browser session can hand over into coordinates the tile fetcher accepts.

    Two inputs work, because those are what a search page actually exposes: the address bar URL
    (Baidu keeps the view centre as BD-09 Mercator in `@x,y,z`, Amap keeps `lnglat=lng,lat`), or
    an explicit `lng,lat`. Everything is reported in GCJ-02 (Amap tiles), WGS-84 (GPS/OSM) and
    BD-09 (Baidu), because mixing them shifts a study area by hundreds of metres.
    """
    url = args.get("url")
    lonlat = args.get("lonlat")
    query = args.get("query")
    if not url and not lonlat and not query:
        return fail({"kind": "missing_required_argument",
                     "message": "give query (place name), a url (browser address bar) or lonlat='lng,lat'"})
    argv: list[str] = []
    if query:
        argv += ["--query", str(query), "--limit", str(int(args.get("limit") or 5)),
                 "--pick", str(int(args.get("pick") or 0))]
    elif url:
        argv += ["--url", str(url)]
    else:
        argv += [f"--lonlat={lonlat}", "--datum", str(args.get("datum") or "gcj02")]
    if args.get("out"):
        out, out_info = resolve_path(str(args["out"]), kind="out")
        argv += ["-o", out]
    else:
        out_info = None
    report, error = _run_py_script(PLACE_RESOLVE, argv, timeout=60)
    if error:
        return fail({"kind": "generator_failed", "message": error})
    payload = dict(report, ok=True)
    if out_info:
        payload["path_info"] = out_info
    gcj = payload.get("gcj02")
    if gcj:
        payload["next"] = ("fetch_tiles.py --lon %s --lat %s --zoom 16 --grid 5 --out tiles/<name>.png"
                           % (round(gcj[0], 6), round(gcj[1], 6)))
    return payload


@DEFAULT_REGISTRY.tool(
    'tc_style_overlay',
    "Draw a thematic picture (class colours, or volume / V-C grading with a legend) from a network JSON's own attributes, onto an optional base image. This is the working substitute for layer styling: SetLineStyle and SetLineWidth are refused by this build, and an imported layer keeps only ID/Length/Dir, so width and colour are composited in pixels.",
    {
            "type": "object",
            "properties": {
                "network": S("network JSON (nodes+links, or polylines), or analysis/assignment.json"),
                "out": S("output PNG; default map/thematic.png"),
                "base": S("optional background image (tile mosaic or an exported map)"),
                "geo": S("mosaic/calibration JSON giving the base image's bounds and pixel size"),
                "bbox": S("west,south,east,north when there is no base image"),
                "style": {"type": "string", "enum": ["class", "volume", "vc", "bandwidth", "free"],
                          "description": "class = one colour per klass (default); volume = blue->red "
                                         "by volume with width by volume; vc = capacity figure by "
                                         "volume/capacity; bandwidth = dual-direction right-side offset "
                                         "bandwidths with 4-tier HCM V/C ramp, scale bar & north arrow; free = single colour"},
                "line_width": N("base line width in pixels; default 3"),
                "width": N("canvas width when no base image; default 1400"),
                "height": N("canvas height when no base image; default 1000"),
                "title": S("legend heading"),
                "nodes": {"type": "boolean", "description": "mark link endpoints"},
                "dual_offset": {"type": "boolean", "description": "draw bidirectional flow_ab/flow_ba on offset bands"},
                "label_top": N("annotate top N highest-loaded links with volume pills (default 8 for bandwidth)"),
                "cartographic": {"type": "boolean", "description": "include metric scale bar and north arrow"},
            },
            "required": ["network"],
            "additionalProperties": False,
        },
)
def tool_style_overlay(args: dict[str, Any]) -> dict[str, Any]:
    """Draw a thematic picture from the network's own attributes.

    Measured on this build: styling a layer is closed (SetLineStyle rejects every second
    argument, SetLineWidth answers 'returned an error. (1)'), and ImportShapefile keeps
    only ID/Length/Dir, so a layer carries neither a style nor the attributes to derive
    one. What remains is composition: the network JSON holds klass / lanes / volume /
    capacity, so width, colour and legend are painted onto an optional base image here.
    """
    network, network_info = resolve_path(_require(args.get("network"), "network"), kind="in")
    if not os.path.exists(network):
        return {"ok": False, "kind": "missing_file",
                "message": f"network JSON not found: {network}", "path_info": network_info}
    out, out_info = resolve_path(str(args.get("out") or "map/thematic.png"), kind="out")
    argv = ["--network", network, "--out", out,
            "--style", str(args.get("style") or "class"),
            "--line-width", str(int(args.get("line_width") or 3)),
            "--width", str(int(args.get("width") or 1400)),
            "--height", str(int(args.get("height") or 1000))]
    for key, flag in (("base", "--base"), ("geo", "--geo"), ("title", "--title")):
        if args.get(key):
            value, info = resolve_path(str(args[key]), kind="in") if key != "title" else (str(args[key]), None)
            if key != "title" and not os.path.exists(value):
                return {"ok": False, "kind": "missing_file",
                        "message": f"{key} not found: {value}", "path_info": info}
            argv += [flag, value]
    if args.get("bbox"):
        argv += [f"--bbox={args['bbox']}"]
    if args.get("nodes"):
        argv += ["--nodes"]
    if args.get("dual_offset"):
        argv += ["--dual-offset"]
    if args.get("label_top") is not None:
        argv += ["--label-top", str(int(args["label_top"]))]
    if args.get("cartographic"):
        argv += ["--cartographic"]
    report, error = _run_py_script(STYLE_OVERLAY, argv)
    if error:
        return {"ok": False, "kind": "generator_failed", "message": error, "path_info": out_info}
    payload = dict(report, ok=True, path=out, path_info=out_info)
    if os.path.exists(out):
        payload["stats"] = image_stats(out)
    return payload


@DEFAULT_REGISTRY.tool(
    'tc_geo_pixels',
    "Convert between mosaic pixels and lon/lat: the bridge that turns a line drawn on a screenshot into coordinates TransCAD can store.",
    {
            "type": "object",
            "properties": {
                "geo": S("mosaic JSON written by the tile fetcher or the image calibrator"),
                "points": A("list of {px:[x,y]} or {lonlat:[lon,lat]} objects"),
                "lines": A("hand-drawn routes: a list of polylines, each a list of {px:[x,y]} or [x,y] points"),
                "out": S("optional GeoJSON path for the converted lines, ready for tc_draw_features"),
            },
            "required": ["geo"],
            "additionalProperties": False,
        },
)
def tool_geo_pixels(args: dict[str, Any]) -> dict[str, Any]:
    """Convert between mosaic pixel coordinates and lon/lat using the tile JSON.

    A screenshot has no coordinate system of its own; the mosaic JSON recorded the bounds of the
    tile grid, so a pixel maps linearly onto degrees. That is what lets a line drawn on an image
    become a layer in a real projection.
    """
    geo, geo_info = resolve_path(_require(args.get("geo"), "geo"), kind="in")
    if not os.path.exists(geo):
        return {"ok": False, "kind": "missing_file", "message": f"mosaic JSON not found: {geo}", "path_info": geo_info}
    with open(geo, "r", encoding="utf-8") as fh:
        meta = json.load(fh)
    bounds = meta["bounds"]
    width, height = meta["pixel_size"]
    dx = (bounds["east"] - bounds["west"]) / float(width)
    dy = (bounds["north"] - bounds["south"]) / float(height)
    converted = []
    for item in args.get("points") or []:
        if isinstance(item, dict) and "px" in item:
            x, y = float(item["px"][0]), float(item["px"][1])
            converted.append({"px": [x, y], "lonlat": [bounds["west"] + (x + 0.5) * dx,
                                                       bounds["north"] - (y + 0.5) * dy]})
        elif isinstance(item, dict) and "lonlat" in item:
            lon, lat = float(item["lonlat"][0]), float(item["lonlat"][1])
            converted.append({"lonlat": [lon, lat], "px": [(lon - bounds["west"]) / dx - 0.5,
                                                           (bounds["north"] - lat) / dy - 0.5]})

    def to_lonlat(node):
        if isinstance(node, dict):
            x, y = float(node["px"][0]), float(node["px"][1])
        else:
            x, y = float(node[0]), float(node[1])
        return [bounds["west"] + (x + 0.5) * dx, bounds["north"] - (y + 0.5) * dy]

    # Hand-drawn routes: the caller traces a line over their own image in pixels, this turns it into
    # geometry the importer can take. Automatic tracing covers map paint; this covers everything a
    # person knows that the paint does not show.
    features = []
    for line in args.get("lines") or []:
        if not isinstance(line, list) or len(line) < 2:
            return fail({"kind": "wrong_argument_type",
                         "message": "each line must be a list of at least two {px:[x,y]} or [x,y] points"})
        try:
            coords = [to_lonlat(node) for node in line]
        except (KeyError, TypeError, ValueError, IndexError):
            return fail({"kind": "wrong_argument_type",
                         "message": "each point needs px:[x,y] or [x,y] numbers"})
        features.append({"type": "Feature", "properties": {}, "geometry": {"type": "LineString", "coordinates": coords}})

    payload = {
        "ok": True,
        "geo": geo,
        "bounds": bounds,
        "pixel_size": [width, height],
        "degrees_per_pixel": [dx, dy],
        "points": converted,
        "path_info": geo_info,
    }
    if features:
        payload["lines"] = len(features)
        payload["vertices"] = sum(len(f["geometry"]["coordinates"]) for f in features)
        if args.get("out"):
            out, out_info = resolve_path(str(args["out"]), kind="out")
            with open(out, "w", encoding="utf-8") as fh:
                json.dump({"type": "FeatureCollection", "features": features}, fh, ensure_ascii=False, indent=2)
            payload["geojson"] = out
            payload["geojson_path_info"] = out_info
            payload["next"] = f"tc_draw_features(source={json.dumps(out)}, map=<map>, layer_prefix='Hand ')"
    return payload


@DEFAULT_REGISTRY.tool(
    'tc_export_image',
    "Render a map to an image file (bmp/png/jpg) and return its pixel statistics. This is the check that a drawing step actually drew.",
    {
            "type": "object",
            "properties": {
                "map": S("map name"),
                "path": S("output image path"),
                "width": {"type": "integer", "description": "optional window width in pixels"},
                "height": {"type": "integer", "description": "optional window height in pixels"},
                "redraw": {"type": "boolean", "description": "redraw before saving, default true"},
            },
            "required": ["map", "path"],
            "additionalProperties": False,
        },
)
def tool_export_image(args: dict[str, Any]) -> dict[str, Any]:
    name = _require(args.get("map"), "map")
    path, path_info = resolve_path(_require(args.get("path"), "path"), kind="out")
    width = int(args.get("width") or 0)
    height = int(args.get("height") or 0)
    extension = os.path.splitext(path)[1].lower()
    image_format = IMAGE_FORMATS.get(extension)
    if not image_format:
        raise GisdkError(
            "SaveMapToImage",
            "unsupported image extension %r; this build writes %s"
            % (extension or "(none)", ", ".join(sorted(set(IMAGE_FORMATS)))),
            kind_override="unsupported_file_type")
    if width and height:
        DRIVER.call("SetWindowSizePixels", f"Map|{name}", width, height)
    if args.get("redraw", True):
        DRIVER.call("RedrawMap", name)
    DRIVER.call("SaveMapToImage", name, path, image_format, None)
    stats = image_stats(path)
    stats.pop("path", None)
    out = {"ok": stats.get("ok", False), "map": name, "path": path, "path_info": path_info,
           "image_format": image_format, **stats}
    if width and height:
        actual_w, actual_h = int(stats.get("width") or 0), int(stats.get("height") or 0)
        # A map window cannot grow past the desktop, so a request taller than the
        # screen comes back shorter. Report the real size instead of letting the
        # caller discover it through a failing min_size check.
        if actual_w and actual_h and (actual_w < width - 2 or actual_h < height - 2):
            out["clamped"] = {
                "requested": [width, height],
                "actual": [actual_w, actual_h],
                "desktop": desktop_size(),
                "reason": "the map window is bounded by the desktop work area",
            }
    return out


@DEFAULT_REGISTRY.tool(
    'tc_image_text',
    "Draw text onto an already exported image (PNG/JPEG/TIFF) with PIL. Text annotation inside TransCAD never reaches the pixels on this build, so titles and labels are composited here instead; font is picked by keyword (msyh/arial/times/consolas/simhei) and the reply names the file actually used.",
    {
            "type": "object",
            "properties": {
                "path": S("image file to write on, e.g. the PNG tc_export_image produced"),
                "text": S("the string to draw"),
                "x": {"type": "integer", "description": "pixel offset from the left, default 0"},
                "y": {"type": "integer", "description": "pixel offset from the top, default 0"},
                "size": {"type": "integer", "description": "font size in pixels, default 18"},
                "color": {"type": "array", "items": {"type": "integer"}, "description": "[r, g, b], 0-255, default black"},
                "font": S("family keyword: msyh (CJK), arial, times, consolas, simhei; default arial"),
            },
            "required": ["path", "text"],
            "additionalProperties": False,
        },
)
def tool_image_text(args: dict[str, Any]) -> dict[str, Any]:
    path, path_info = resolve_path(_require(args.get("path"), "path"), kind="rw")
    text = _require(args.get("text"), "text")
    if Image is None or ImageDraw is None:
        raise GisdkError("ImageDraw", "Pillow is required to draw on an exported image",
                         kind_override="not_connected")
    if not os.path.exists(path):
        raise GisdkError("Image.open", "image not found: %s" % path, kind_override="missing_file")
    x = int(args.get("x") or 0)
    y = int(args.get("y") or 0)
    size = int(args.get("size") or 18)
    color = args.get("color") or [0, 0, 0]
    if not isinstance(color, (list, tuple)) or len(color) != 3:
        raise GisdkError("ImageDraw.text", "color must be an [r, g, b] array of 0-255",
                         kind_override="wrong_argument_type")
    channels = []
    for value in color:
        try:
            channels.append(max(0, min(255, int(value))))
        except Exception:
            raise GisdkError("ImageDraw.text", "color channels must be integers",
                             kind_override="wrong_argument_type")
    font, font_file = _resolve_font(args.get("font"), size)
    if font is None:
        raise GisdkError("ImageFont", "no usable font file found on this machine",
                         kind_override="not_connected")
    with Image.open(path) as base:
        frame = base.convert("RGB")
        ImageDraw.Draw(frame).text((x, y), text, font=font, fill=tuple(channels))
        frame.save(path)
    stats = image_stats(path)
    stats.pop("path", None)
    return {"ok": stats.get("ok", False), "path": path, "path_info": path_info,
            "text": text, "drawn_at": [x, y], "size": size, "color": channels,
            "font_file": font_file, **stats}


@DEFAULT_REGISTRY.tool(
    'tc_verify_image',
    "Check an image against expectations: min_colors, min_size, non_blank_ratio, min_bytes, changed versus a previous image.",
    {
            "type": "object",
            "properties": {
                "path": S("image to check"),
                "expect": O("expectation block, e.g. {\"min_colors\": 100, \"non_blank_ratio\": 0.05}"),
                "previous": S("optional earlier image to diff against"),
            },
            "required": ["path"],
            "additionalProperties": False,
        },
)
def tool_verify_image(args: dict[str, Any]) -> dict[str, Any]:
    path, path_info = resolve_path(_require(args.get("path"), "path"), kind="in")
    expect = args.get("expect") or {}
    previous = args.get("previous")
    prev_resolved, _ = resolve_path(previous, kind="in") if previous else (None, None)
    out = verify(path, expect, prev_resolved)
    out["path_info"] = path_info
    return out

