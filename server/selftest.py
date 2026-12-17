# -*- coding: utf-8 -*-
"""Handshake + live COM smoke test for the dsh-transcad MCP server over real stdio.

Honors secure-by-default P0-B sandbox (uses an isolated temp `TRANSCAD_WORKDIR` and grants
read-only access to the discovered sample map directory via `TRANSCAD_ALLOWED_READ_DIRS`),
auto-discovers a real `.map` file on the machine, and exits non-zero if any check fails.
"""
from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(_HERE, "server.py")
PY = sys.executable


def _discover_sample_map() -> tuple[str, str]:
    """Locate a real `.map` file for live smoke testing: returns (data_dir, map_path)."""
    env_data = (os.environ.get("TRANSCAD_TEST_DATA") or "").strip()
    candidates: list[str] = []
    if env_data:
        if os.path.isfile(env_data) and env_data.lower().endswith(".map"):
            candidates.append(env_data)
        elif os.path.isdir(env_data):
            candidates.append(os.path.join(env_data, "DISPLAY.MAP"))
            candidates.extend(sorted(glob.glob(os.path.join(env_data, "*.map"))))
    home = os.path.expanduser("~")
    candidates.extend([
        os.path.join(home, "TransCAD", "wtest", "NESOUTH.MAP"),
        os.path.join(home, "Documents", "Caliper", "TransCAD Demo 6.0", "Tutorial", "BESTROUT.MAP"),
        os.path.join(home, "Documents", "Caliper", "TransCAD Demo 6.0", "Tutorial", "AshLanduse.map"),
        os.path.normpath(os.path.join(_HERE, "..", "..", "_sandbox", "transcad-data", "DISPLAY.MAP")),
    ])
    docs_cal = os.path.join(home, "Documents", "Caliper")
    if os.path.isdir(docs_cal):
        candidates.extend(sorted(glob.glob(os.path.join(docs_cal, "**", "*.map"), recursive=True))[:10])
    for cand in candidates:
        if cand and os.path.isfile(cand):
            return os.path.dirname(os.path.abspath(cand)), os.path.abspath(cand)
    return "", ""


def send(proc: subprocess.Popen[str], payload: dict) -> None:
    assert proc.stdin is not None
    proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
    proc.stdin.flush()


def recv(proc: subprocess.Popen[str]) -> dict | None:
    assert proc.stdout is not None
    line = proc.stdout.readline()
    if not line:
        return None
    return json.loads(line)


def main() -> int:
    data_dir, map_path = _discover_sample_map()
    if not map_path:
        print("FAIL: no sample .map file found; set TRANSCAD_TEST_DATA=<dir-or-map>", file=sys.stderr)
        return 1

    workdir = tempfile.mkdtemp(prefix="dsh-selftest-")
    out_png = os.path.join(workdir, "plan_render.png")
    env = {
        **os.environ,
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
        "TRANSCAD_WORKDIR": workdir,
        "TRANSCAD_ALLOWED_READ_DIRS": data_dir,
    }
    proc = subprocess.Popen(
        [PY, "-X", "utf8", SERVER],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    ok_all = True
    try:
        send(proc, {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                       "clientInfo": {"name": "dsh", "version": "selftest"}},
        })
        init = recv(proc)
        print("initialize:", json.dumps(init)[:220])
        send(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})

        send(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = recv(proc)
        names = [t["name"] for t in tools["result"]["tools"]]
        print("tools (%d):" % len(names), ", ".join(names))
        if len(names) != 54:
            print(f"FAIL: expected 54 tools, got {len(names)}", file=sys.stderr)
            ok_all = False

        send(proc, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {"name": "tc_status", "arguments": {}}})
        status_msg = recv(proc)
        status_txt = status_msg["result"]["content"][0]["text"]
        status_obj = json.loads(status_txt)
        print("tc_status:", status_txt[:400].replace("\n", " "))
        if not status_obj.get("connected"):
            print("FAIL: tc_status reported connected=false", file=sys.stderr)
            ok_all = False

        plan = {
            "journal_dir": workdir,
            "steps": [
                {"id": "search", "tool": "set_search_path", "args": {"paths": data_dir}},
                {"id": "units", "tool": "set_units", "args": {"units": "Miles"}},
                {"id": "open", "tool": "open_map", "args": {"path": map_path}},
                {
                    "id": "render",
                    "tool": "export_image",
                    "args": {"map": "$map", "path": out_png, "width": 1000, "height": 640},
                    "expect": {"file_exists": True, "min_colors": 20, "non_blank_ratio": 0.02, "min_size": [1000, 640]},
                },
                {"id": "close", "tool": "close_map", "args": {"map": "$map"}},
            ],
        }
        send(proc, {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                    "params": {"name": "tc_plan_run", "arguments": plan}})
        run = recv(proc)
        is_err = bool(run["result"].get("isError"))
        parsed = json.loads(run["result"]["content"][0]["text"])
        print("plan isError:", is_err, "map:", map_path)
        for step in parsed.get("steps", []):
            print(
                "  step",
                step["id"],
                "ok=",
                step["ok"],
                "ms=",
                step.get("ms"),
                "checks=",
                [c["check"] for c in step.get("verification", {}).get("checks", [])],
            )
        print("  journal:", parsed.get("journal_path"))
        if is_err or not parsed.get("ok"):
            ok_all = False
    finally:
        try:
            if proc.stdin:
                proc.stdin.close()
            proc.wait(timeout=20)
        except Exception:
            proc.kill()
        err = proc.stderr.read() if proc.stderr else ""
        if err.strip():
            print("stderr:", err[:800])
        shutil.rmtree(workdir, ignore_errors=True)

    return 0 if ok_all else 1


if __name__ == "__main__":
    raise SystemExit(main())
