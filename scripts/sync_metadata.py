#!/usr/bin/env python
"""Single-Source-of-Truth (SSOT) metadata collector & documentation drift guard for dsh-transcad.

Collects live ground truth directly from code/manifests:
  - Version parity across 5 files:
      package.json, pyproject.toml, .antigravity-plugin/plugin.json,
      .codex-plugin/plugin.json, server/context.py
  - Live MCP tools/list counts and UTF-8 byte sizes (full vs TRANSCAD_DISCOVERY=search)
  - Compiled GISDK macro count from gisdk/tc_lib.rsc
  - GISDK coverage matrix integrity from docs/coverage.json
  - Root MIT LICENSE presence and package.json files inclusion

Synchronizes controlled `<!-- SSOT:BEGIN <id> --> ... <!-- SSOT:END <id> -->` blocks in
README.md, docs/STATUS.md, and docs/COVERAGE.md, and fails CI (`--check`) on any drift.

Usage:
  python scripts/sync_metadata.py --check   # CI drift gate (exit 0 clean, exit 1 drifted)
  python scripts/sync_metadata.py --write   # rewrite controlled SSOT marker blocks
  python scripts/sync_metadata.py --json    # print collected SSOT metrics as JSON
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _read_pyproject_version(pyproject_path: Path) -> str:
    raw = pyproject_path.read_text(encoding="utf-8")
    try:
        import tomllib  # Python 3.11+
        data = tomllib.loads(raw)
        return str(data["project"]["version"])
    except Exception:
        m = re.search(r'(?m)^version\s*=\s*"([^"]+)"', raw)
        if not m:
            raise RuntimeError("Could not extract version from pyproject.toml")
        return m.group(1)


def _measure_mcp_surface() -> dict[str, Any]:
    import server.server as srv
    from server.registry import strict_dumps

    def _payload_bytes(tools: list[dict[str, Any]]) -> int:
        msg = {
            "jsonrpc": "2.0",
            "id": 2,
            "result": {
                "tools": [
                    {
                        "name": t["name"],
                        "description": t["description"],
                        "inputSchema": t["inputSchema"],
                    }
                    for t in tools
                ]
            },
        }
        return len(strict_dumps(msg).encode("utf-8"))

    full_tools = len(srv.TOOLS)
    search_tools = len(srv.DISCOVERY_TOOLS)
    full_bytes = _payload_bytes(srv.TOOLS)
    search_bytes = _payload_bytes(srv.DISCOVERY_TOOLS)
    reduction_pct = round((1.0 - (search_bytes / max(full_bytes, 1))) * 100.0, 1)
    return {
        "full_tools": full_tools,
        "search_tools": search_tools,
        "full_bytes": full_bytes,
        "search_bytes": search_bytes,
        "reduction_pct": reduction_pct,
    }


def _count_gisdk_macros(rsc_path: Path) -> dict[str, Any]:
    text = rsc_path.read_text(encoding="utf-8")
    names = re.findall(r'^\s*Macro\s+"([^"]+)"', text, flags=re.MULTILINE)
    return {"count": len(names), "names": names}


def _inspect_coverage(cov_path: Path) -> dict[str, Any]:
    data = json.loads(cov_path.read_text(encoding="utf-8"))
    funcs = data.get("functions") or []
    actual_counts = {"ready": 0, "macro": 0, "blocked": 0, "untested": 0, "undefined": 0}
    by_name: dict[str, dict[str, Any]] = {}
    for row in funcs:
        st = str(row.get("status", ""))
        if st in actual_counts:
            actual_counts[st] += 1
        by_name[str(row.get("name", ""))] = row
    return {
        "generated_by": data.get("generated_by", ""),
        "source": data.get("source", ""),
        "declared_counts": data.get("counts") or {},
        "actual_counts": actual_counts,
        "declared_total": data.get("total"),
        "actual_total": len(funcs),
        "by_name": by_name,
    }


def collect_ssot(repo_root: Path = REPO_ROOT) -> dict[str, Any]:
    pkg = json.loads((repo_root / "package.json").read_text(encoding="utf-8"))
    agy = json.loads((repo_root / ".antigravity-plugin" / "plugin.json").read_text(encoding="utf-8"))
    codex = json.loads((repo_root / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8"))
    pyproject_ver = _read_pyproject_version(repo_root / "pyproject.toml")

    ctx_text = (repo_root / "server" / "context.py").read_text(encoding="utf-8")
    m_ver = re.search(r'(?m)^VERSION\s*=\s*"([^"]+)"', ctx_text)
    if not m_ver:
        raise RuntimeError("Could not extract VERSION from server/context.py")
    ctx_ver = m_ver.group(1)

    versions = {
        "package.json": str(pkg.get("version", "")),
        "pyproject.toml": pyproject_ver,
        ".antigravity-plugin/plugin.json": str(agy.get("version", "")),
        ".codex-plugin/plugin.json": str(codex.get("version", "")),
        "server/context.py": ctx_ver,
    }

    mcp = _measure_mcp_surface()
    macros = _count_gisdk_macros(repo_root / "gisdk" / "tc_lib.rsc")
    cov = _inspect_coverage(repo_root / "docs" / "coverage.json")

    return {
        "version": versions["package.json"],
        "versions": versions,
        "package_files": list(pkg.get("files") or []),
        "mcp": mcp,
        "macros": {"count": macros["count"]},
        "coverage": {
            "generated_by": cov["generated_by"],
            "source": cov["source"],
            "declared_counts": cov["declared_counts"],
            "actual_counts": cov["actual_counts"],
            "declared_total": cov["declared_total"],
            "actual_total": cov["actual_total"],
        },
        "_coverage_by_name": cov["by_name"],
    }


def render_blocks(ssot: dict[str, Any]) -> dict[str, dict[str, str]]:
    """Build canonical text for every controlled SSOT marker block."""
    v = ssot["version"]
    mcp = ssot["mcp"]
    mc = ssot["macros"]["count"]
    c = ssot["coverage"]["actual_counts"]
    ctot = ssot["coverage"]["actual_total"]
    cov_line = (
        f"ready {c['ready']} / macro {c['macro']} / blocked {c['blocked']} / "
        f"untested {c['untested']} / undefined {c['undefined']}"
    )
    cov_dots = (
        f"ready {c['ready']} · macro {c['macro']} · blocked {c['blocked']} · "
        f"untested {c['untested']} · undefined {c['undefined']}"
    )

    return {
        "README.md": {
            "readme_surface_bullet": (
                f"- **{mcp['full_tools']} 个 `tc_*` 工具 + 可选 {mcp['search_tools']} 入口 Discovery 精简模式 + Secure-by-Default 安全边界**："
                f"设置 `TRANSCAD_DISCOVERY=search` 后，`tools/list` 从 `{mcp['full_bytes']:,} B` 降至 `{mcp['search_bytes']:,} B`"
                f"（常驻上下文压缩 **{mcp['reduction_pct']:.1f}%**）；内置 **Dedicated COM STA 独占工作线程**"
                "（瞬态 RPC 断线自愈 + `.lok` 锁检测）、异步 `JobManager` 票据队列（`async_mode=true` + `job_status`）、"
                "工具安全分级（**默认开启 `safe_mode`** 拦截高危任意执行逃生舱 `tc_call`/`tc_macro`/`tc_macro_build`，"
                "仅设 `TRANSCAD_ALLOW_RAW_EXEC=1` 或 `TRANSCAD_SAFE_MODE=0` 放行）与**默认开启 `strict_workdir`** 路径沙箱"
                "（支持 `TRANSCAD_ALLOWED_DIRS` 读写白名单与 `TRANSCAD_ALLOWED_READ_DIRS` 只读白名单，仅 `TRANSCAD_ALLOW_OUTSIDE_WORKDIR=1` 可关闭）。"
            ),
            "readme_gisdk_bullet": (
                f"- **{ctot} 个 GISDK 函数实机分级与 {mc} 个编译宏**：`{cov_line}`；"
                '新增 COM `OpenTable("FFB")` + `ExportView("CSV")` 直出整表（`tc_export_table(kind="ffb")`），并自动校验无 `>1e15` 错位垃圾值；'
                "`CreateMatrixFromView`（`tc_matrix_from_csv` 宏）支持无模板凭空创建任意非连续区号与多 Core `.mtx`。"
            ),
            "readme_en_summary": (
                f"English: a cross-host (dsh / Antigravity / Codex / MCP) automation plugin driving TransCAD 6.0 via GISDK COM and compiled macros — "
                f"{mcp['full_tools']} `tc_*` tools (or a {mcp['search_tools']}-tool Discovery surface cutting `tools/list` by {mcp['reduction_pct']:.1f}% "
                f"from {mcp['full_bytes']:,} B to {mcp['search_bytes']:,} B), secure-by-default safe mode & strict workdir sandbox, "
                "hierarchical TAZ cutting & interactive edits (`merge`/`split`/`rewire_connector`), unified TAZ–OD(`.csv`/`.mtx`/`.omx`)–Fratar–class-BPR "
                "Bi-conjugate Frank-Wolfe (BFW) UE assignment with anomaly diagnostics, native FFB CSV export, dynamic `CreateMatrixFromView` multi-core `.mtx` bridge, "
                "SHA-256 cached plan execution, pixel-verified outputs, and an offline 3-state delivery gate (`dsh-transcad deliver`)."
            ),
            "readme_coverage_footer": (
                f"`tc_functions()` reports the measured state of every GISDK name the plugin knows\n"
                f"({c['ready']} ready / {c['macro']} macro-only / {c['blocked']} blocked / {c['untested']} untested / {c['undefined']} undefined of {ctot})."
            ),
        },
        "docs/STATUS.md": {
            "status_header": (
                f"Version `{v}` · `{mcp['full_tools']}` tools (`{mcp['search_tools']}` in Discovery search mode: "
                f"`{mcp['full_bytes']:,} B` → `{mcp['search_bytes']:,} B`, -{mcp['reduction_pct']:.1f}%) · "
                f"`{mc}` compiled GISDK macros · `{ctot}` GISDK functions audited"
            ),
            "status_coverage_footer": (
                "The authoritative function-level matrix is `tc_functions` (`status` filter accepts\n"
                "`ready` / `macro` / `blocked` / `untested` / `undefined`): currently\n"
                f"**{cov_dots}** over {ctot} GISDK names."
            ),
        },
        "docs/COVERAGE.md": {
            "coverage_summary_table": (
                "| status | functions |\n"
                "| --- | --- |\n"
                f"| ready | {c['ready']} |\n"
                f"| macro | {c['macro']} |\n"
                f"| blocked | {c['blocked']} |\n"
                f"| untested | {c['untested']} |\n"
                f"| undefined | {c['undefined']} |\n"
                f"| **total** | **{ctot}** |"
            ),
        },
    }


_FORBIDDEN_STALE_PATTERNS: dict[str, list[tuple[str, str]]] = {
    "README.md": [
        (r"\bfifty-three\b", "stale prose tool count 'fifty-three'"),
        (r"\b93\.8%", "stale Discovery compression ratio '93.8%'"),
        (r"\b47,129\s*B\b", "stale full tools/list byte count '47,129 B'"),
    ],
    "docs/STATUS.md": [
        (r"version 0\.27\.0 · 53 tools", "stale STATUS.md header 'version 0.27.0 · 53 tools'"),
        (r"ready 50 · macro 10 · blocked 20", "stale coverage counts in STATUS.md"),
    ],
    "docs/COVERAGE.md": [
        (r"_sandbox/make_coverage\.py", "dangling reference to nonexistent _sandbox/make_coverage.py"),
    ],
    "docs/方法与陷阱.md": [
        (r"PLAN_TOOLS", "stale monolithic PLAN_TOOLS reference"),
    ],
}


def _replace_marker_block(text: str, block_id: str, body: str) -> tuple[str, bool, bool]:
    """Replace content between `<!-- SSOT:BEGIN id -->` and `<!-- SSOT:END id -->`.

    Returns (new_text, found, changed).
    """
    pattern = re.compile(
        rf"(<!--\s*SSOT:BEGIN\s+{re.escape(block_id)}\s*-->\r?\n)(.*?)(\r?\n<!--\s*SSOT:END\s+{re.escape(block_id)}\s*-->)",
        flags=re.DOTALL,
    )
    m = pattern.search(text)
    if not m:
        return text, False, False
    current = m.group(2).replace("\r\n", "\n")
    target = body.replace("\r\n", "\n")
    if current == target:
        return text, True, False
    nl = "\r\n" if "\r\n" in m.group(1) else "\n"
    replacement_body = target.replace("\n", nl)
    new_text = text[: m.start(2)] + replacement_body + text[m.end(2) :]
    return new_text, True, True


def check_metadata(repo_root: Path = REPO_ROOT, *, write: bool = False) -> tuple[list[str], list[str], dict[str, Any]]:
    """Run all SSOT metadata and documentation drift checks.

    Returns (errors, updated_files, ssot).
    """
    ssot = collect_ssot(repo_root)
    errors: list[str] = []
    updated: list[str] = []

    # 1. Version parity across all 5 sources
    uniq_versions = set(ssot["versions"].values())
    if len(uniq_versions) != 1 or not ssot["version"]:
        errors.append(f"VERSION_MISMATCH: {json.dumps(ssot['versions'], ensure_ascii=False)}")

    # 2. Root LICENSE presence & package.json files inclusion
    lic_path = repo_root / "LICENSE"
    if not lic_path.is_file():
        errors.append("MISSING_LICENSE: root LICENSE file does not exist")
    else:
        lic_txt = lic_path.read_text(encoding="utf-8")
        if "MIT License" not in lic_txt:
            errors.append("INVALID_LICENSE: root LICENSE does not contain 'MIT License'")
    if "LICENSE" not in ssot["package_files"]:
        errors.append("PACKAGE_FILES_MISSING_LICENSE: package.json files must include 'LICENSE'")

    # 3. docs/coverage.json internal integrity & verified function updates
    cov = ssot["coverage"]
    cov_path = repo_root / "docs" / "coverage.json"
    if "_sandbox" in str(cov["generated_by"]) or "_sandbox" in str(cov["source"]):
        errors.append(
            f"COVERAGE_DANGLING_SANDBOX_REF: generated_by={cov['generated_by']!r}, source={cov['source']!r}"
        )
    if cov["declared_counts"] != cov["actual_counts"] or cov["declared_total"] != cov["actual_total"]:
        if write:
            raw_cov = json.loads(cov_path.read_text(encoding="utf-8"))
            raw_cov["counts"] = dict(cov["actual_counts"])
            raw_cov["total"] = int(cov["actual_total"])
            cov_path.write_text(json.dumps(raw_cov, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
            updated.append("docs/coverage.json")
            ssot = collect_ssot(repo_root)
            cov = ssot["coverage"]
        else:
            errors.append(
                f"COVERAGE_COUNT_DRIFT: declared={cov['declared_counts']} (total={cov['declared_total']}) "
                f"!= actual={cov['actual_counts']} (total={cov['actual_total']})"
            )

    by_name = ssot["_coverage_by_name"]
    for req_fn in ("OpenTable", "CreateMatrixFromView"):
        entry = by_name.get(req_fn)
        if not entry or entry.get("status") != "ready":
            errors.append(
                f"COVERAGE_MISSING_READY_FUNCTION: {req_fn} expected status='ready', got {entry.get('status') if entry else None!r}"
            )

    # 4. Controlled SSOT marker blocks across docs
    blocks_by_file = render_blocks(ssot)
    for rel_path, block_map in blocks_by_file.items():
        fpath = repo_root / rel_path
        if not fpath.is_file():
            errors.append(f"MISSING_DOC: {rel_path}")
            continue
        text = fpath.read_text(encoding="utf-8")
        file_changed = False
        for block_id, expected_body in block_map.items():
            new_text, found, changed = _replace_marker_block(text, block_id, expected_body)
            if not found:
                errors.append(f"MISSING_SSOT_MARKER: {rel_path} lacks <!-- SSOT:BEGIN {block_id} -->")
            elif changed:
                if write:
                    text = new_text
                    file_changed = True
                else:
                    errors.append(f"DOC_DRIFT: {rel_path} marker '{block_id}' is out of sync (run `python scripts/sync_metadata.py --write`)")
        if file_changed and write:
            fpath.write_text(text, encoding="utf-8")
            updated.append(rel_path)

    # 5. Forbidden stale patterns + dynamic tool/macro count parity check
    for rel_path, rules in _FORBIDDEN_STALE_PATTERNS.items():
        fpath = repo_root / rel_path
        if not fpath.is_file():
            continue
        text = fpath.read_text(encoding="utf-8")
        for pat, desc in rules:
            if re.search(pat, text):
                errors.append(f"STALE_DOC_TOKEN: {rel_path} matched /{pat}/ ({desc})")

    readme_path = repo_root / "README.md"
    if readme_path.is_file():
        readme_text = readme_path.read_text(encoding="utf-8")
        expected_tools = ssot["mcp"]["full_tools"]
        for m in re.finditer(r"\b(\d+)\s+`?tc_\*`?\s+tools\b", readme_text):
            if int(m.group(1)) != expected_tools:
                errors.append(
                    f"STALE_DOC_TOKEN: README.md reports '{m.group(0)}' (actual tools={expected_tools})"
                )
        expected_macros = ssot["macros"]["count"]
        for m in re.finditer(r"(\d+)\s*个(?:编译宏|GISDK\s*宏库)", readme_text):
            if int(m.group(1)) != expected_macros:
                errors.append(
                    f"STALE_DOC_TOKEN: README.md reports '{m.group(0)}' (actual macros={expected_macros})"
                )

    return errors, updated, ssot


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="dsh-transcad SSOT metadata sync & drift check")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Verify zero metadata/doc drift (default)")
    mode.add_argument("--write", action="store_true", help="Rewrite SSOT marker blocks in docs")
    mode.add_argument("--json", action="store_true", help="Print live SSOT metadata JSON")
    args = parser.parse_args(argv)

    if args.json:
        ssot = collect_ssot()
        out = {k: v for k, v in ssot.items() if not k.startswith("_")}
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    errors, updated, ssot = check_metadata(write=bool(args.write))
    if args.write and updated:
        print(f"UPDATED: {', '.join(updated)}")
        errors, _, ssot = check_metadata(write=False)

    if errors:
        print("SSOT CHECK FAILED:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    mcp = ssot["mcp"]
    cov = ssot["coverage"]["actual_counts"]
    print(
        f"SSOT OK: version={ssot['version']}, tools={mcp['full_tools']} "
        f"({mcp['full_bytes']}B -> {mcp['search_tools']} tools / {mcp['search_bytes']}B, -{mcp['reduction_pct']}%), "
        f"macros={ssot['macros']['count']}, "
        f"gisdk={ssot['coverage']['actual_total']} "
        f"(ready={cov['ready']}, macro={cov['macro']}, blocked={cov['blocked']}, untested={cov['untested']}, undefined={cov['undefined']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
