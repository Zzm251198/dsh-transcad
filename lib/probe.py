# -*- coding: utf-8 -*-
"""Report whether TransCAD is installed and registered for COM automation.

Registry only: nothing here starts TransCAD or imports pywin32, so it costs
milliseconds and is safe to run on DSH's startup path. Prints exactly one JSON
line; the caller parses the last line.
"""

from __future__ import annotations

import json
import os
import sys

PROG_IDS = ("TransCAD.AutomationServer", "TransCAD.AutomationServer2")
UNINSTALL_ROOT = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"
UNINSTALL_ROOT_WOW = r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"


def _winreg():
    try:
        import winreg  # noqa: PLC0415 - Windows only
    except Exception:
        return None
    return winreg


def read_progid(winreg, prog_id):
    """Return {'clsid': ..., 'server': ...} for a registered ProgID, else None."""
    for root in (winreg.HKEY_CLASSES_ROOT,):
        try:
            with winreg.OpenKey(root, prog_id + r"\CLSID") as key:
                clsid = str(winreg.QueryValueEx(key, "")[0]).strip()
        except OSError:
            continue
        server = None
        for view in (0, winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY):
            try:
                with winreg.OpenKey(root, rf"CLSID\{clsid}\LocalServer32", 0, winreg.KEY_READ | view) as key:
                    server = str(winreg.QueryValueEx(key, "")[0]).strip().strip('"')
                    break
            except OSError:
                continue
        return {"progid": prog_id, "clsid": clsid, "local_server": server}
    return None


def read_install(winreg):
    """Find the TransCAD install directory from the uninstall keys."""
    hits = []
    for view in (winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY):
        for root_path in (UNINSTALL_ROOT, UNINSTALL_ROOT_WOW):
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, root_path, 0, winreg.KEY_READ | view) as root:
                    index = 0
                    while True:
                        try:
                            sub = winreg.EnumKey(root, index)
                        except OSError:
                            break
                        index += 1
                        try:
                            with winreg.OpenKey(root, sub) as key:
                                name = str(winreg.QueryValueEx(key, "DisplayName")[0])
                                if "TransCAD" not in name:
                                    continue
                                try:
                                    location = str(winreg.QueryValueEx(key, "InstallLocation")[0]).strip()
                                except OSError:
                                    location = ""
                                try:
                                    version = str(winreg.QueryValueEx(key, "DisplayVersion")[0]).strip()
                                except OSError:
                                    version = ""
                                hits.append({"display_name": name, "version": version, "location": location})
                        except OSError:
                            continue
            except OSError:
                continue
    return hits


def guess_exe(server, installs):
    if server:
        exe = os.path.expandvars(server.split(",")[0].strip().strip('"'))
        if os.path.exists(exe):
            return exe
    for hit in installs:
        if hit["location"]:
            exe = os.path.join(hit["location"], "tcw.exe")
            if os.path.exists(exe):
                return exe
    for base in (r"C:\Program Files (x86)", r"C:\Program Files"):
        exe = os.path.join(base, "TransCAD 6.0", "tcw.exe")
        if os.path.exists(exe):
            return exe
    return None


def current_privilege():
    elevated = None
    try:
        import ctypes  # noqa: PLC0415
        elevated = bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        elevated = None
    return {
        "user": os.environ.get("USERNAME") or os.environ.get("USER") or "",
        "elevated": elevated,
    }


def main() -> int:
    out = {"transcad": {"installed": False, "automation": False}, "privilege": current_privilege()}
    winreg = _winreg()
    if winreg is None:
        out["transcad"]["error"] = "winreg unavailable (not Windows?)"
        print(json.dumps(out, ensure_ascii=False))
        return 0

    servers = []
    for prog_id in PROG_IDS:
        found = read_progid(winreg, prog_id)
        if found:
            servers.append(found)
    installs = read_install(winreg)
    exe = guess_exe(servers[0]["local_server"] if servers else None, installs)
    out["transcad"] = {
        "installed": bool(servers) or bool(installs) or bool(exe),
        "automation": bool(servers),
        "progids": [s["progid"] for s in servers],
        "clsid": servers[0]["clsid"] if servers else None,
        "local_server": servers[0]["local_server"] if servers else None,
        "exe": exe,
        "installs": installs,
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
