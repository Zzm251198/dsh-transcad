#!/usr/bin/env python
"""Draw a network as a thematic picture: width and colour from link attributes.

Why this exists
---------------
TransCAD 6.0 build 6030 refuses every style entry point this project tried
(SetLineStyle rejects every second argument, SetLineWidth answers
"returned an error. (1)"), and ImportShapefile keeps only ID/Length/Dir, so a
layer carries no attribute to style with. What does work is geometry plus an
exported image: the layer paints at one pixel wide, and the thematic figure the
exercise asks for is then composited here, in pixels, from the same numbers the
network JSON already holds.

Input
-----
--network  network JSON: {"nodes": {id: [lon, lat]}, "links": [{from, to, via,
           klass, lanes, volume, capacity}]}, or {"polylines": [[[lon,lat],...],...]},
           or an assignment.json from analysis_shortest_path.py (links carry flow).
--base     optional background PNG (a tile mosaic or a TransCAD export)
--geo      mosaic/calibration JSON giving the base image's bounds and pixel size
--bbox     west,south,east,north when there is no base image

Style
-----
--style class   one colour per klass (the default)
--style volume  blue -> red by volume, width by quantile
--style vc      capacity figure: colour by volume/capacity
--style free    single colour, width from --width

Output is a PNG plus a JSON report: counts per class, the extent used, the pixel
size, and how many pixels the drawing changed.
"""

import argparse
import json
import os
import sys

from PIL import Image, ImageDraw, ImageFont

PALETTE = [
    (214, 39, 40), (31, 119, 180), (44, 160, 44), (255, 127, 14),
    (148, 103, 189), (23, 190, 207), (227, 119, 194), (188, 189, 34),
    (140, 86, 75), (127, 127, 127),
]
FONT_CANDIDATES = [
    r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\simhei.ttf", r"C:\Windows\Fonts\arial.ttf",
]


def font(size):
    for path in FONT_CANDIDATES:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    return ImageFont.load_default()


def prop_of(props, *names, default=None):
    """Case-insensitive property lookup: real files write LANES, VOL, Class, CAP."""
    lowered = {str(k).lower(): v for k, v in (props or {}).items()}
    for name in names:
        value = lowered.get(name.lower())
        if value not in (None, ""):
            return value
    return default


def geojson_links(data):
    """Turn a GeoJSON road file into links, keeping whatever attributes it carries."""
    features = (data.get("features") or [] if data.get("type") == "FeatureCollection"
                else [data])
    out = []
    for feature in features:
        geom = feature.get("geometry") or {}
        gtype = geom.get("type")
        coords = geom.get("coordinates") or []
        if gtype == "LineString":
            parts = [coords]
        elif gtype == "MultiLineString":
            parts = coords
        elif gtype == "Polygon":
            parts = [coords[0]] if coords else []
        elif gtype == "MultiPolygon":
            parts = [poly[0] for poly in coords if poly]
        else:
            parts = []
        props = feature.get("properties") or {}
        for part in parts:
            pts = [[float(p[0]), float(p[1])] for p in part if p and len(p) >= 2]
            if len(pts) < 2:
                continue
            volume = float(prop_of(props, "volume", "flow", "vol", "trips", default=0) or 0)
            capacity = float(prop_of(props, "capacity", "cap", default=0) or 0)
            out.append({
                "points": pts,
                "klass": str(prop_of(props, "klass", "class", "type", "road_class",
                                     default="Road")),
                "lanes": float(prop_of(props, "lanes", default=1) or 1),
                "volume": volume,
                "capacity": capacity,
                "vc": (volume / capacity) if capacity else 0.0,
                "id": prop_of(props, "id", "link_id"),
            })
    return out


def load_network(path):
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if isinstance(data, dict) and data.get("type") in ("FeatureCollection", "Feature"):
        return geojson_links(data)
    if isinstance(data, dict) and isinstance(data.get("records"), list):
        # Output of analysis_shortest_path.py: "nodes" and "links" are integer counts,
        # while per-link flow/capacity/VC (and geometry points) live in "records".
        base_links = None
        if data.get("network") and os.path.exists(str(data["network"])):
            try:
                base_links = load_network(str(data["network"]))
            except Exception:
                base_links = None
        out = []
        for idx, rec in enumerate(data["records"]):
            pts = [[float(p[0]), float(p[1])] for p in (rec.get("points") or []) if len(p) >= 2]
            base = base_links[idx] if (base_links and idx < len(base_links)) else {}
            if len(pts) < 2 and base:
                pts = base.get("points") or []
            if len(pts) < 2:
                continue
            volume = float(prop_of(rec, "FLOW", "volume", "flow", default=0) or 0)
            capacity = float(prop_of(rec, "CAP", "capacity", "cap", default=0) or 0)
            vc_raw = prop_of(rec, "VC", "vc", default=None)
            vc = float(vc_raw) if vc_raw is not None else ((volume / capacity) if capacity else 0.0)
            out.append({
                "points": pts,
                "klass": str(prop_of(rec, "klass", "class", default=base.get("klass") or "Road")),
                "lanes": float(prop_of(rec, "lanes", default=base.get("lanes") or 1) or 1),
                "volume": volume,
                "capacity": capacity,
                "vc": vc,
                "id": prop_of(rec, "ID", "id", default=idx + 1),
            })
        return out
    if "polylines" in data:
        return [{"points": [[float(x), float(y)] for x, y in line],
                 "klass": "Road", "volume": 0.0, "capacity": 0.0}
                for line in data["polylines"] if len(line) >= 2]
    nodes = {str(k): v for k, v in (data.get("nodes") or {}).items()}
    links = []
    for link in data.get("links") or []:
        pts = []
        start = nodes.get(str(link.get("from")))
        end = nodes.get(str(link.get("to")))
        if start:
            pts.append([float(start[0]), float(start[1])])
        pts.extend([[float(p[0]), float(p[1])] for p in (link.get("via") or []) if len(p) >= 2])
        if end:
            pts.append([float(end[0]), float(end[1])])
        if not pts and link.get("points"):
            pts = [[float(p[0]), float(p[1])] for p in link["points"]]
        if len(pts) < 2:
            continue
        volume = float(link.get("volume") or link.get("flow") or link.get("total_flow") or 0.0)
        capacity = float(link.get("capacity") or 0.0)
        links.append({
            "points": pts,
            "klass": str(link.get("klass") or link.get("class") or "Road"),
            "lanes": float(link.get("lanes") or 1),
            "volume": volume,
            "capacity": capacity,
            "vc": (volume / capacity) if capacity else 0.0,
            "id": link.get("id"),
        })
    return links


def extent_of(links, bbox):
    if bbox:
        return [float(v) for v in str(bbox).split(",")]
    xs = [p[0] for link in links for p in link["points"]]
    ys = [p[1] for link in links for p in link["points"]]
    pad_x, pad_y = (max(xs) - min(xs)) * 0.05 or 1e-4, (max(ys) - min(ys)) * 0.05 or 1e-4
    return [min(xs) - pad_x, min(ys) - pad_y, max(xs) + pad_x, max(ys) + pad_y]


def ramp(t):
    """Blue -> yellow -> red, t in 0..1."""
    t = max(0.0, min(1.0, t))
    if t < 0.5:
        u = t / 0.5
        return (int(30 + u * 225), int(110 + u * 130), int(200 - u * 160))
    u = (t - 0.5) / 0.5
    return (int(255 - u * 40), int(240 - u * 200), int(40 + u * 10))


def style_links(links, style, base_width):
    """Attach (colour, width, label) to each link."""
    if style == "class":
        keys = sorted({link["klass"] for link in links})
        table = {k: PALETTE[i % len(PALETTE)] for i, k in enumerate(keys)}
        for link in links:
            link["colour"] = table[link["klass"]]
            link["width"] = base_width
            link["label"] = link["klass"]
        legend = [(k) for k in keys]
        return legend, table

    values = [link["volume"] for link in links]
    top = max(values) or 1.0
    if style == "vc":
        top = max([link["vc"] for link in links] or [1.0]) or 1.0
    for link in links:
        if style == "vc":
            t = link["vc"] / top
            link["label"] = "V/C %.2f" % link["vc"]
        elif style == "volume":
            t = link["volume"] / top
            link["label"] = "%d veh" % int(link["volume"])
        else:
            t = 0.5
        link["colour"] = ramp(t) if style in ("volume", "vc") else (31, 119, 180)
        link["width"] = max(1, int(round(base_width * (0.6 + 1.4 * (link["volume"] / top
                                                                   if style == "volume" else t)))))
    if style in ("volume", "vc"):
        legend = ["%.0f%%" % (p * 100) for p in (0.0, 0.25, 0.5, 0.75, 1.0)]
        table = {label: ramp(i / 4.0) for i, label in enumerate(legend)}
        return legend, table
    return [], {}


def draw_legend(canvas, legend, table, style, title):
    draw = ImageDraw.Draw(canvas)
    pad, row = 10, 20
    f_title, f_row = font(18), font(14)
    text = title or {"class": "Link class", "volume": "Volume", "vc": "Volume / capacity",
                     "free": "Links"}[style]
    labels = [str(label) for label in legend] or [text]
    widest = max([draw.textlength(text, font=f_title)]
                 + [draw.textlength(label, font=f_row) for label in labels])
    width = int(widest) + pad * 2 + 28
    height = pad * 2 + 26 + row * max(1, len(legend))
    x0 = max(12, canvas.width - width - 12)
    y0 = max(12, canvas.height - height - 12)
    draw.rectangle([x0, y0, x0 + width, y0 + height], fill=(255, 255, 255), outline=(90, 90, 90))
    draw.text((x0 + pad, y0 + pad), text, fill=(20, 20, 20), font=f_title)
    y = y0 + pad + 26
    for label in legend:
        colour = table.get(label, (60, 60, 60))
        draw.rectangle([x0 + pad, y + 3, x0 + pad + 18, y + 15], fill=colour, outline=(80, 80, 80))
        draw.text((x0 + pad + 26, y), str(label), fill=(20, 20, 20), font=f_row)
        y += row


def run(args):
    links = load_network(args.network)
    if not links:
        raise SystemExit("no links found in %s" % args.network)

    meta = {}
    if args.base and args.geo:
        with open(args.geo, "r", encoding="utf-8") as fh:
            meta = json.load(fh)
        west, south, east, north = (meta["bounds"][k] for k in ("west", "south", "east", "north"))
        width, height = meta["pixel_size"]
        canvas = Image.open(args.base).convert("RGB").resize((width, height))
    else:
        west, south, east, north = extent_of(links, args.bbox)
        width, height = args.width, args.height
        canvas = Image.new("RGB", (width, height), (252, 252, 248))
    if not (west < east and south < north):
        raise SystemExit("extent must satisfy west<east and south<north")

    def px(lon, lat):
        return ((lon - west) / (east - west) * width,
                (north - lat) / (north - south) * height)

    before = canvas.copy()
    draw = ImageDraw.Draw(canvas)
    legend, table = style_links(links, args.style, args.line_width)
    for link in links:
        draw.line([px(x, y) for x, y in link["points"]],
                  fill=link["colour"], width=link["width"], joint="curve")
    if args.nodes:
        for link in links:
            for x, y in (link["points"][0], link["points"][-1]):
                cx, cy = px(x, y)
                draw.ellipse([cx - 2, cy - 2, cx + 2, cy + 2], fill=(40, 40, 40))
    if legend:
        draw_legend(canvas, legend, table, args.style, args.title)

    os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".", exist_ok=True)
    canvas.save(args.out)

    diff = sum(1 for a, b in zip(before.getdata(), canvas.getdata()) if a != b)
    classes = {}
    for link in links:
        classes[link["klass"]] = classes.get(link["klass"], 0) + 1
    return {
        "ok": True,
        "out": os.path.abspath(args.out),
        "style": args.style,
        "links": len(links),
        "classes": classes,
        "extent": {"west": west, "south": south, "east": east, "north": north},
        "size": [width, height],
        "base": args.base or None,
        "changed_pixels": diff,
        "note": ("transparent overlay is not produced; the picture is the deliverable. "
                 "Widths are pixels, so the same file renders differently at another size."),
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="Draw a network as a thematic PNG")
    ap.add_argument("--network", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--base")
    ap.add_argument("--geo")
    ap.add_argument("--bbox", help="west,south,east,north (no base image)")
    ap.add_argument("--style", default="class", choices=["class", "volume", "vc", "free"])
    ap.add_argument("--line-width", type=int, default=3)
    ap.add_argument("--width", type=int, default=1400)
    ap.add_argument("--height", type=int, default=1000)
    ap.add_argument("--title")
    ap.add_argument("--nodes", action="store_true", help="mark link endpoints")
    print(json.dumps(run(ap.parse_args(argv)), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
