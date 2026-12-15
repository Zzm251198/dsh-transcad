"""Image statistics, visual diff, and plan-step artifact verification."""
from __future__ import annotations

import os
from typing import Any

try:
    from PIL import Image, ImageDraw, ImageFont, ImageGrab
except Exception:  # pragma: no cover
    Image = None
    ImageDraw = None
    ImageFont = None
    ImageGrab = None

ARTIFACT_CHECKS = ("file_exists", "min_bytes", "min_colors", "non_blank_ratio", "min_size", "changed")


def image_stats(path: str, max_colors: int = 2_000_000) -> dict[str, Any]:
    if not os.path.exists(path):
        return {"ok": False, "error": f"no such file: {path}"}
    size = os.path.getsize(path)
    out: dict[str, Any] = {"ok": True, "path": path, "bytes": size}
    if Image is None:
        out["note"] = "Pillow is unavailable; only file size was checked"
        return out
    try:
        with Image.open(path) as raw:
            im = raw.convert("RGB")
            out["width"], out["height"] = im.size
            colors = im.getcolors(maxcolors=max_colors)
            if colors is None:
                out["distinct_colors"] = f">{max_colors}"
                out["blank_ratio"] = None
            else:
                total = im.size[0] * im.size[1]
                top = max(colors)[0]
                out["distinct_colors"] = len(colors)
                out["blank_ratio"] = round(top / total, 4) if total else None
                out["dominant_color"] = max(colors)[1]
            raw_bytes = im.resize((64, 64)).tobytes()
            count = max(1, len(raw_bytes) // 3)
            out["mean_rgb"] = [round(sum(raw_bytes[i::3]) / count, 2) for i in range(3)]
    except Exception as exc:
        out["ok"] = False
        out["error"] = f"could not decode image: {exc}"
    return out


def image_diff(a: str, b: str) -> dict[str, Any]:
    if Image is None:
        return {"ok": False, "error": "Pillow is unavailable"}
    if not (os.path.exists(a) and os.path.exists(b)):
        return {"ok": False, "error": "both images must exist"}
    try:
        with Image.open(a) as ra, Image.open(b) as rb:
            pa = ra.convert("RGB").resize((320, 240)).tobytes()
            pb = rb.convert("RGB").resize((320, 240)).tobytes()
    except Exception as exc:
        return {"ok": False, "error": f"could not decode: {exc}"}
    changed = sum(1 for i in range(0, len(pa), 3) if pa[i : i + 3] != pb[i : i + 3])
    total = max(1, len(pa) // 3)
    return {"ok": True, "changed_pixels": changed, "changed_ratio": round(changed / total, 4)}


def verify(path: str, expect: dict[str, Any], previous: str | None = None) -> dict[str, Any]:
    """Check an artifact against an expectation block from a plan step."""
    checks: list[dict[str, Any]] = []
    image_exts = (".bmp", ".png", ".jpg", ".jpeg", ".gif", ".tif", ".tiff")
    if path and os.path.exists(path):
        stats = image_stats(path) if path.lower().endswith(image_exts) else {"ok": True, "path": path}
        stats["bytes"] = os.path.getsize(path)
    else:
        stats = {"ok": False, "path": path, "bytes": 0}

    def check(name: str, passed: bool, detail: Any = None) -> None:
        checks.append({"check": name, "ok": bool(passed), "detail": detail})

    if "file_exists" in expect:
        check("file_exists", os.path.exists(path or ""), path)
    if "min_bytes" in expect:
        check("min_bytes", (stats.get("bytes") or 0) >= expect["min_bytes"], stats.get("bytes"))
    if "min_colors" in expect:
        value = stats.get("distinct_colors")
        check("min_colors", isinstance(value, int) and value >= expect["min_colors"], value)
    if "non_blank_ratio" in expect and stats.get("blank_ratio") is not None:
        check(
            "non_blank_ratio",
            (1 - stats["blank_ratio"]) >= expect["non_blank_ratio"],
            round(1 - stats["blank_ratio"], 4),
        )
    if "min_size" in expect:
        w, h = stats.get("width", 0), stats.get("height", 0)
        want_w, want_h = expect["min_size"]
        check("min_size", w >= want_w - 2 and h >= want_h - 2, [w, h])
    if expect.get("changed") and previous:
        diff = image_diff(previous, path)
        check("changed", diff.get("changed_ratio", 0) > 0, diff)
        stats["diff_vs_previous"] = diff
    return {"ok": all(c["ok"] for c in checks) if checks else True, "checks": checks, "stats": stats}


def verify_step(result: dict[str, Any], expect: dict[str, Any], previous: str | None = None) -> dict[str, Any]:
    """Validate one plan step against its expectation block."""
    result = result if isinstance(result, dict) else {"ok": False}
    artifact = (
        result.get("path")
        or result.get("image")
        or result.get("out")
        or result.get("matrix")
        or result.get("geojson")
    )
    checks: list[dict[str, Any]] = []
    stats: dict[str, Any] = {}

    if "ok" in expect:
        checks.append(
            {"check": "ok", "ok": bool(result.get("ok")) == bool(expect["ok"]), "detail": result.get("ok")}
        )
    for key in [k for k in expect if k not in ARTIFACT_CHECKS and k != "ok"]:
        checks.append(
            {
                "check": f"expect_key:{key}",
                "ok": False,
                "detail": "unsupported expectation key; supported: ok, " + ", ".join(ARTIFACT_CHECKS),
            }
        )

    wanted = {k: expect[k] for k in expect if k in ARTIFACT_CHECKS}
    if wanted:
        if artifact:
            inner = verify(artifact, wanted, previous)
            checks.extend(inner["checks"])
            stats = inner.get("stats", {})
        else:
            checks.append(
                {
                    "check": "artifact",
                    "ok": False,
                    "detail": "expectation asks about a file, but the step produced no path",
                }
            )
    return {
        "ok": all(c["ok"] for c in checks) if checks else True,
        "checks": checks,
        "stats": stats,
        "artifact": artifact,
    }
