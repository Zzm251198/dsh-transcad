# -*- coding: utf-8 -*-
"""Offline three-state delivery gate for TransCAD artifacts (`dsh-transcad deliver`).

Reads on-disk files only — never launches TransCAD or touches COM — so the same
delivery folder produces the same verdict locally and in CI.

Exit codes:
  0  pass     all required artifact types present, 0 failures, 0 blocked
  1  fail     empty directory, missing required type, or at least one failed check
  2  unknown  a required reader (e.g. Pillow for PNG) was missing; skipped checks
              are NEVER reported as pass
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import struct
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

IMAGE_EXTS = {".png", ".bmp", ".jpg", ".jpeg", ".tif", ".tiff", ".gif"}
VALID_REQUIRE = ("map", "png", "shp", "csv", "analysis")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_pil():
    if os.environ.get("TRANSCAD_DELIVER_NO_PIL") == "1":
        return None
    try:
        from PIL import Image  # noqa: PLC0415
        return Image
    except Exception:
        return None


def _check_map(path: Path) -> dict[str, Any]:
    size = path.stat().st_size
    checks = []
    if size <= 0:
        checks.append({"id": "map.non_empty", "level": "fail", "detail": "0-byte .map file"})
    else:
        checks.append({"id": "map.non_empty", "level": "pass", "detail": f"{size} bytes"})
    return {"type": "map", "checks": checks}


def _check_image(path: Path) -> dict[str, Any]:
    Image = _load_pil()
    if Image is None:
        return {
            "type": "png",
            "checks": [
                {
                    "id": "image.pillow_available",
                    "level": "blocked",
                    "detail": "Pillow is unavailable; cannot inspect pixels (install pillow)",
                }
            ],
        }
    checks = []
    try:
        with Image.open(path) as raw:
            im = raw.convert("RGB")
            w, h = im.size
            colors = im.getcolors(maxcolors=2_000_000)
            total = w * h
            if colors is None:
                distinct = 2_000_001
                blank_ratio = 0.0
            else:
                distinct = len(colors)
                blank_ratio = round(max(colors)[0] / total, 4) if total else 1.0
    except Exception as exc:
        checks.append({"id": "image.decode", "level": "fail", "detail": f"cannot decode image: {exc}"})
        return {"type": "png", "checks": checks}

    if w <= 0 or h <= 0:
        checks.append({"id": "image.dimensions", "level": "fail", "detail": f"degenerate size {w}x{h}"})
    else:
        checks.append({"id": "image.dimensions", "level": "pass", "detail": f"{w}x{h}"})

    if distinct < 3:
        checks.append({"id": "image.colors", "level": "fail", "detail": f"blank/solid image ({distinct} distinct colors)"})
    elif distinct < 20:
        checks.append({"id": "image.colors", "level": "warn", "detail": f"low color count ({distinct})"})
    else:
        checks.append({"id": "image.colors", "level": "pass", "detail": f"{distinct} distinct colors"})

    non_blank = round(1.0 - blank_ratio, 4)
    if non_blank < 0.01:
        checks.append({"id": "image.non_blank", "level": "fail", "detail": f"non_blank_ratio={non_blank} < 0.01"})
    else:
        checks.append({"id": "image.non_blank", "level": "pass", "detail": f"non_blank_ratio={non_blank}"})
    return {"type": "png", "checks": checks}


def _check_shp(path: Path) -> dict[str, Any]:
    checks = []
    blob = path.read_bytes()
    if len(blob) < 100 or struct.unpack(">i", blob[:4])[0] != 9994:
        checks.append({"id": "shp.header", "level": "fail", "detail": "invalid ESRI .shp header or magic != 9994"})
        return {"type": "shp", "checks": checks}

    # Scan .shp records
    pos = 100
    rec_offsets = []
    while pos + 8 <= len(blob):
        rec_num, words = struct.unpack(">2i", blob[pos : pos + 8])
        if words < 0 or pos + 8 + words * 2 > len(blob):
            checks.append({"id": "shp.records", "level": "fail", "detail": f"truncated record at byte {pos}"})
            return {"type": "shp", "checks": checks}
        rec_offsets.append((pos // 2, rec_num, words))
        pos += 8 + words * 2
    if not rec_offsets:
        checks.append({"id": "shp.records", "level": "fail", "detail": "0 shape records in .shp"})
    else:
        checks.append({"id": "shp.records", "level": "pass", "detail": f"{len(rec_offsets)} shape records"})

    shx_path = path.with_suffix(".shx")
    if not shx_path.exists():
        checks.append({"id": "shp.shx", "level": "fail", "detail": "missing sibling .shx index"})
    else:
        shx = shx_path.read_bytes()
        expected_len = 100 + 8 * len(rec_offsets)
        if len(shx) != expected_len or struct.unpack(">i", shx[:4])[0] != 9994:
            checks.append({"id": "shp.shx", "level": "fail", "detail": f"corrupt .shx length {len(shx)} (expected {expected_len})"})
        else:
            mismatch = None
            for i, (off_w, _rn, words) in enumerate(rec_offsets):
                x_off, x_words = struct.unpack(">2i", shx[100 + 8 * i : 108 + 8 * i])
                if x_off != off_w or x_words != words:
                    mismatch = f"record {i + 1}: shx=({x_off},{x_words}) != shp=({off_w},{words})"
                    break
            if mismatch:
                checks.append({"id": "shp.shx", "level": "fail", "detail": mismatch})
            else:
                checks.append({"id": "shp.shx", "level": "pass", "detail": f"valid 100B header + {len(rec_offsets)} index entries"})

    dbf_path = path.with_suffix(".dbf")
    if not dbf_path.exists():
        checks.append({"id": "shp.dbf", "level": "warn", "detail": "missing sibling .dbf attribute table"})
    elif dbf_path.stat().st_size < 33:
        checks.append({"id": "shp.dbf", "level": "fail", "detail": f"truncated .dbf ({dbf_path.stat().st_size} bytes)"})
    else:
        checks.append({"id": "shp.dbf", "level": "pass", "detail": f"{dbf_path.stat().st_size} bytes"})
    return {"type": "shp", "checks": checks}


def _check_csv(path: Path) -> dict[str, Any]:
    checks = []
    if path.stat().st_size == 0:
        checks.append({"id": "csv.non_empty", "level": "fail", "detail": "0-byte CSV"})
        return {"type": "csv", "checks": checks}
    try:
        with path.open("r", encoding="utf-8-sig", errors="strict") as fh:
            reader = csv.reader(fh)
            header = next(reader, [])
            rows = [r for r in reader if any(c.strip() for c in r)]
    except UnicodeDecodeError as exc:
        checks.append({"id": "csv.encoding", "level": "fail", "detail": f"non-UTF-8 CSV: {exc}"})
        return {"type": "csv", "checks": checks}
    if not header:
        checks.append({"id": "csv.header", "level": "fail", "detail": "missing CSV header"})
    else:
        checks.append({"id": "csv.header", "level": "pass", "detail": f"{len(header)} columns"})
    if not rows:
        checks.append({"id": "csv.rows", "level": "fail", "detail": "0 data rows"})
    else:
        checks.append({"id": "csv.rows", "level": "pass", "detail": f"{len(rows)} data rows"})
    garbage = 0
    for row in rows[:100]:
        for cell in row:
            try:
                v = float(cell)
                if not math.isfinite(v) or abs(v) > 1e15:
                    garbage += 1
            except ValueError:
                pass
    if garbage > 0:
        checks.append({"id": "csv.integrity", "level": "fail", "detail": f"{garbage} >1e15 or non-finite values detected"})
    else:
        checks.append({"id": "csv.integrity", "level": "pass", "detail": "0 alignment garbage hits"})
    return {"type": "csv", "checks": checks}


def _check_analysis_json(path: Path) -> dict[str, Any] | None:
    try:
        text = path.read_text(encoding="utf-8")
        data = json.loads(text)
    except Exception:
        return None
    if not isinstance(data, dict) or not (isinstance(data.get("records"), list) and isinstance(data.get("links"), int)):
        return None
    checks = []
    if not data.get("ok"):
        checks.append({"id": "analysis.ok", "level": "fail", "detail": "analysis report ok != true"})
    else:
        checks.append({"id": "analysis.ok", "level": "pass", "detail": f"method={data.get('method', 'aon')}"})
    if data.get("links", 0) <= 0 or not data["records"]:
        checks.append({"id": "analysis.links", "level": "fail", "detail": "0 links in assignment"})
    else:
        checks.append({"id": "analysis.links", "level": "pass", "detail": f"{data['links']} links"})
    assigned = data.get("link_trips_assigned", 0)
    if assigned <= 0:
        checks.append({"id": "analysis.assigned", "level": "fail", "detail": "0 link trips assigned (disconnected graph or empty OD)"})
    else:
        checks.append({"id": "analysis.assigned", "level": "pass", "detail": f"{assigned} link trips assigned"})
    if data.get("method") == "ue":
        ue = data.get("ue") or {}
        if not ue.get("converged"):
            checks.append({"id": "analysis.ue_converged", "level": "warn", "detail": f"UE not converged (RG={ue.get('relative_gap')})"})
        else:
            checks.append({"id": "analysis.ue_converged", "level": "pass", "detail": f"converged in {ue.get('iterations')} iters (RG={ue.get('relative_gap')})"})
    return {"type": "analysis", "checks": checks}


def inspect_targets(targets: list[str], require: list[str]) -> tuple[dict[str, Any], int]:
    files_to_check: list[Path] = []
    missing_targets: list[str] = []
    for raw in targets:
        p = Path(raw).resolve()
        if not p.exists():
            missing_targets.append(str(p))
        elif p.is_file():
            files_to_check.append(p)
        else:
            for item in sorted(p.rglob("*")):
                if item.is_file() and item.name != "delivery.json" and not any(part.startswith(".tc_stage_") for part in item.parts):
                    files_to_check.append(item)

    inspected: list[dict[str, Any]] = []
    seen_types: set[str] = set()
    failures: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []

    for mt in missing_targets:
        failures.append({"path": mt, "id": "target.exists", "detail": f"target not found: {mt}"})

    for fp in files_to_check:
        ext = fp.suffix.lower()
        res: dict[str, Any] | None = None
        if ext == ".map":
            res = _check_map(fp)
        elif ext in IMAGE_EXTS:
            res = _check_image(fp)
        elif ext == ".shp":
            res = _check_shp(fp)
        elif ext == ".csv":
            res = _check_csv(fp)
        elif ext == ".json":
            res = _check_analysis_json(fp)
        if res is None:
            continue
        seen_types.add(res["type"])
        rec = {
            "path": str(fp),
            "type": res["type"],
            "bytes": fp.stat().st_size,
            "sha256": _sha256(fp),
            "checks": res["checks"],
        }
        inspected.append(rec)
        for chk in res["checks"]:
            lvl = chk["level"]
            item = {"path": str(fp), "id": chk["id"], "detail": chk["detail"]}
            if lvl == "fail":
                failures.append(item)
            elif lvl == "warn":
                warnings.append(item)
            elif lvl == "blocked":
                blocked.append(item)

    if not inspected and not missing_targets:
        failures.append({"path": targets[0] if targets else "", "id": "delivery.non_empty", "detail": "no recognized TransCAD deliverables found"})

    missing_req = [r for r in require if r not in seen_types]
    for r in missing_req:
        failures.append({"path": "", "id": f"require.{r}", "detail": f"required deliverable type '{r}' is absent"})

    if failures:
        verdict, code = "fail", 1
    elif blocked:
        verdict, code = "unknown", 2
    else:
        verdict, code = "pass", 0

    report = {
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "targets": [str(Path(t).resolve()) for t in targets],
        "verdict": verdict,
        "required": require,
        "present_types": sorted(seen_types),
        "missing": missing_req,
        "counts": {
            "files": len(inspected),
            "failures": len(failures),
            "warnings": len(warnings),
            "blocked": len(blocked),
        },
        "failures": failures,
        "warnings": warnings,
        "blocked": blocked,
        "files": inspected,
    }
    return report, code


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Offline three-state delivery gate for TransCAD outputs")
    ap.add_argument("targets", nargs="+", help="output directory or file(s) to verify")
    ap.add_argument("--require", default="", help="comma-separated required types: map,png,shp,csv,analysis")
    ap.add_argument("--out", default="", help="path to write delivery.json (default: <target>/delivery.json)")
    ap.add_argument("--json", dest="as_json", action="store_true", help="print full JSON report to stdout")
    ap.add_argument("--quiet", action="store_true", help="suppress human summary lines")
    args = ap.parse_args(argv)

    require = [r.strip().lower() for r in args.require.split(",") if r.strip()]
    unknown_req = [r for r in require if r not in VALID_REQUIRE]
    if unknown_req:
        sys.stderr.write(f"[dsh-transcad deliver] unknown --require type(s): {', '.join(unknown_req)} (valid: {', '.join(VALID_REQUIRE)})\n")
        return 1

    report, code = inspect_targets(args.targets, require)
    if args.out:
        out_path = Path(args.out).resolve()
    else:
        first = Path(args.targets[0]).resolve()
        out_path = (first / "delivery.json") if first.is_dir() else (first.parent / "delivery.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")

    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
    elif not args.quiet:
        for f in report["files"]:
            print(f"{f['type']:8s} {Path(f['path']).name}  {f['bytes']} B")
            for c in f["checks"]:
                if c["level"] in ("fail", "warn", "blocked"):
                    print(f"  {c['level'].upper():7s} {c['id']:22s} {c['detail']}")
        for m in report["missing"]:
            print(f"  FAIL    require.{m:14s} required deliverable type absent")
        c = report["counts"]
        print(
            f"verdict: {report['verdict']}  ({c['failures']} failure(s), {c['warnings']} warning(s), {c['blocked']} blocked)  -> {out_path}"
        )
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
