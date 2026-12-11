# -*- coding: utf-8 -*-
"""Handshake + smoke test for the dsh-transcad MCP server over real stdio."""
import json
import os
import subprocess
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(_HERE, "server.py")
PY = sys.executable
DATA = os.environ.get("TRANSCAD_TEST_DATA") or os.path.normpath(
    os.path.join(_HERE, "..", "..", "_sandbox", "transcad-data")
)
OUT = os.path.join(DATA, "_out")


def send(proc, payload):
    proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
    proc.stdin.flush()


def recv(proc):
    line = proc.stdout.readline()
    if not line:
        return None
    return json.loads(line)


def main():
    proc = subprocess.Popen([PY, SERVER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, encoding="utf-8",
                            errors="replace")
    send(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                           "clientInfo": {"name": "dsh", "version": "test"}}})
    init = recv(proc)
    print("initialize:", json.dumps(init)[:220])
    send(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})
    send(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    tools = recv(proc)
    names = [t["name"] for t in tools["result"]["tools"]]
    print("tools (%d):" % len(names), ", ".join(names))

    send(proc, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "tc_status", "arguments": {}}})
    status = recv(proc)
    print("tc_status:", status["result"]["content"][0]["text"][:400].replace("\n", " "))

    plan = {"steps": [
        {"id": "search", "tool": "set_search_path", "args": {"paths": DATA}},
        {"id": "units", "tool": "set_units", "args": {"units": "Miles"}},
        {"id": "open", "tool": "open_map", "args": {"path": os.path.join(DATA, "DISPLAY.MAP")}},
        {"id": "render", "tool": "export_image",
         "args": {"map": "U.S. Counties", "path": os.path.join(OUT, "plan_render.png"),
                  "width": 1000, "height": 640},
         "expect": {"file_exists": True, "min_colors": 100, "non_blank_ratio": 0.05,
                    "min_size": [1000, 640]}},
    ]}
    send(proc, {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "tc_plan_run", "arguments": plan}})
    run = recv(proc)
    text = run["result"]["content"][0]["text"]
    print("plan isError:", run["result"]["isError"])
    parsed = json.loads(text)
    for step in parsed.get("steps", []):
        print("  step", step["id"], "ok=", step["ok"], "ms=", step.get("ms"),
              "checks=", [c["check"] for c in step.get("verification", {}).get("checks", [])])
    print("  journal:", parsed.get("journal_path"))
    proc.stdin.close()
    proc.wait(timeout=20)
    err = proc.stderr.read()
    if err.strip():
        print("stderr:", err[:800])


if __name__ == "__main__":
    main()
