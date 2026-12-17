"""Windows desktop window management, PrintWindow capture, and modal dialog watchdog."""
from __future__ import annotations

import ctypes
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any

from server.driver.com import DRIVER
from server.driver.media import Image, ImageGrab, image_stats

_HAS_WIN32_CTYPES = bool(sys.platform == "win32" and hasattr(ctypes, "WinDLL") and hasattr(ctypes, "WINFUNCTYPE"))
if _HAS_WIN32_CTYPES:
    try:
        import ctypes.wintypes  # noqa: F401
        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    except Exception:
        _HAS_WIN32_CTYPES = False
        WNDENUMPROC = None
else:
    WNDENUMPROC = None


SW_RESTORE = 9


SW_SHOW = 5


SWP_NOSIZE = 0x0001


SWP_NOMOVE = 0x0002


SWP_NOACTIVATE = 0x0010


SWP_SHOWWINDOW = 0x0040


PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


TRANSCAD_IMAGE = "tcw.exe"


TRANSCAD_FRAME_CLASS = "tcFrame"


def _window_class(user32: Any, hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def _window_title(user32: Any, hwnd: int) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    if not length:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def _process_image_name(pid: int) -> str:
    """Executable name that owns a pid, or "" when it cannot be queried."""
    if not pid:
        return ""
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_bool, ctypes.c_ulong]
        kernel32.QueryFullProcessImageNameW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_wchar_p,
            ctypes.POINTER(ctypes.c_ulong),
        ]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ""
        try:
            size = ctypes.c_ulong(2048)
            buf = ctypes.create_unicode_buffer(2048)
            if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return ""
            return os.path.basename(buf.value)
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return ""


def _transcad_windows(include_hidden: bool = False) -> list[dict[str, Any]]:
    """Top-level windows owned by tcw.exe.

    include_hidden also reports the tcFrame window, which TransCAD keeps hidden
    when the process was started by the automation server. That window is the
    real GUI: showing it is what lets a person click through dialogs the GISDK
    surface cannot reach.
    

    Identified by owning process, not by title: a document titled
    "TransCAD ..." makes an unrelated window match a substring test, which is
    how the first version of this helper aimed at the harness chat window.
    """
    if not _HAS_WIN32_CTYPES or WNDENUMPROC is None:
        return []
    try:
        user32 = ctypes.windll.user32
        user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    except Exception:
        return []
    found: list[dict[str, Any]] = []

    def callback(hwnd: Any, _lparam: Any) -> bool:
        handle = int(hwnd) if hwnd else 0
        if not handle:
            return True
        visible = bool(user32.IsWindowVisible(handle))
        if not visible and not include_hidden:
            return True
        pid = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(handle, ctypes.byref(pid))
        image = _process_image_name(int(pid.value))
        if image.lower() != TRANSCAD_IMAGE:
            return True
        title = _window_title(user32, handle)
        found.append({
            "hwnd": handle,
            "title": title,
            "pid": int(pid.value),
            "process": image,
            "visible": visible,
            "class": _window_class(user32, handle),
        })
        return True

    try:
        user32.EnumWindows(WNDENUMPROC(callback), 0)
    except Exception:
        return found
    return found


def _pick_window(args: dict[str, Any], include_hidden: bool = False) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    windows = _transcad_windows(include_hidden=include_hidden)
    if not windows:
        return None, windows
    want_hwnd = args.get("hwnd")
    if want_hwnd is not None:
        try:
            target = int(want_hwnd)
        except (TypeError, ValueError):
            target = 0
        for window in windows:
            if window["hwnd"] == target:
                return window, windows
        return None, windows
    want = str(args.get("title") or "").strip().lower()
    if want:
        for window in windows:
            if want in window["title"].lower():
                return window, windows
    for window in windows:
        if window.get("class") == TRANSCAD_FRAME_CLASS:
            return window, windows
    return windows[0], windows


def _no_window_payload(windows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "ok": False,
        "kind": "window_not_found",
        "message": f"no visible top-level window is owned by {TRANSCAD_IMAGE}",
        "windows": windows,
        "hint": (
            "TransCAD has no window here, or it runs fully behind the automation server. "
            "The GISDK tools do not need a window; only tc_activate and tc_screenshot do."
        ),
    }


def _print_window_png(hwnd: int, path: str) -> dict[str, Any]:
    """PrintWindow capture: works while the window is covered or not focused."""
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    user32.GetDC.argtypes = [ctypes.c_void_p]
    user32.GetDC.restype = ctypes.c_void_p
    user32.PrintWindow.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
    user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
    gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
    gdi32.CreateCompatibleBitmap.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    gdi32.CreateCompatibleBitmap.restype = ctypes.c_void_p
    gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    gdi32.SelectObject.restype = ctypes.c_void_p
    gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
    gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
    gdi32.GetDIBits.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint,
    ]

    class RECT(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_long),
            ("top", ctypes.c_long),
            ("right", ctypes.c_long),
            ("bottom", ctypes.c_long),
        ]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", ctypes.c_ulong),
            ("biWidth", ctypes.c_long),
            ("biHeight", ctypes.c_long),
            ("biPlanes", ctypes.c_ushort),
            ("biBitCount", ctypes.c_ushort),
            ("biCompression", ctypes.c_ulong),
            ("biSizeImage", ctypes.c_ulong),
            ("biXPelsPerMeter", ctypes.c_long),
            ("biYPelsPerMeter", ctypes.c_long),
            ("biClrUsed", ctypes.c_ulong),
            ("biClrImportant", ctypes.c_ulong),
        ]

    class BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", ctypes.c_ulong * 3)]

    user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(RECT)]
    user32.GetWindowRect.restype = ctypes.c_int

    if Image is None:
        return {"ok": False, "kind": "missing_dependency", "message": "Pillow is unavailable"}
    rect = RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return {"ok": False, "kind": "window_error", "message": "GetWindowRect failed"}
    width = int(rect.right - rect.left)
    height = int(rect.bottom - rect.top)
    if width <= 0 or height <= 0:
        return {"ok": False, "kind": "window_error", "message": f"window rect is empty ({width}x{height})"}
    screen = user32.GetDC(hwnd)
    mem = gdi32.CreateCompatibleDC(screen)
    bmp = gdi32.CreateCompatibleBitmap(screen, width, height)
    old = gdi32.SelectObject(mem, bmp)
    printed = bool(user32.PrintWindow(hwnd, mem, 0))
    gdi32.SelectObject(mem, old)
    info: dict[str, Any] = {"print_window": printed, "size": [width, height]}
    header = BITMAPINFO()
    header.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    header.bmiHeader.biWidth = width
    header.bmiHeader.biHeight = -height
    header.bmiHeader.biPlanes = 1
    header.bmiHeader.biBitCount = 32
    header.bmiHeader.biCompression = 0
    buffer = ctypes.create_string_buffer(width * height * 4)
    rows = gdi32.GetDIBits(mem, bmp, 0, height, buffer, ctypes.byref(header), 0)
    gdi32.DeleteObject(bmp)
    gdi32.DeleteDC(mem)
    user32.ReleaseDC(hwnd, screen)
    if not rows:
        return {**info, "ok": False, "kind": "capture_failed", "message": "GetDIBits returned no rows"}
    image = Image.frombuffer("RGBA", (width, height), buffer, "raw", "BGRA", 0, 1).convert("RGB")
    path_obj = Path(path)
    if path_obj.parent:
        path_obj.parent.mkdir(parents=True, exist_ok=True)
    image.save(path_obj)
    return {**info, "ok": True, "pixels": [width, height]}


def desktop_size() -> list[int]:
    """Primary screen size in pixels, used to explain a clamped export."""
    try:
        user32 = ctypes.windll.user32
        return [int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))]
    except Exception:
        return [0, 0]


BM_CLICK = 0x00F5


DIALOG_LOG: list[dict[str, Any]] = []


DIALOG_LOCK = threading.Lock()


WATCHDOG: dict[str, Any] = {"started": False, "dismissed": 0, "stop": False}


def _tcw_pid() -> int:
    """Process id of the tcw.exe this session is driving (dialogs belong to it)."""
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq tcw.exe", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=15,
        ).stdout
    except Exception:
        return 0
    for line in out.splitlines():
        parts = [p.strip('"') for p in line.split(",")]
        if parts and parts[0].lower() == "tcw.exe" and len(parts) > 1:
            try:
                return int(parts[1])
            except ValueError:
                continue
    return 0


def _dialog_texts(hwnd: int) -> list[str]:
    texts: list[str] = []
    user32 = ctypes.WinDLL("user32", use_last_error=True)

    def child_cb(child, _):
        buf = ctypes.create_unicode_buffer(2048)
        user32.SendMessageW(child, 0x000D, 2048, ctypes.byref(buf))
        value = buf.value.strip()
        if value and not value.startswith(("\u662f(", "\u5426(", "Yes", "No")):
            texts.append(value)
        return True

    proc = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)(child_cb)
    user32.EnumChildWindows(hwnd, proc, 0)
    return texts


def _dialog_buttons(hwnd: int) -> list[tuple[int, str]]:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    found: list[tuple[int, str]] = []

    def child_cb(child, _):
        text = ctypes.create_unicode_buffer(256)
        user32.SendMessageW(child, 0x000D, 256, ctypes.byref(text))
        cls = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(child, cls, 64)
        if cls.value == "Button":
            found.append((child, text.value.strip()))
        return True

    proc = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)(child_cb)
    user32.EnumChildWindows(hwnd, proc, 0)
    return found


def _dismiss(hwnd: int, buttons: list[tuple[int, str]]) -> str:
    """Click the safest button: No on a debugger prompt, OK on a plain message.

    The button captions are localised, so both the CJK and ASCII spellings are matched.
    """
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    no_words = ("\u5426", "No")
    cancel_words = ("\u53d6\u6d88", "Cancel")
    ok_words = ("\u786e\u5b9a", "OK")
    pick = None
    for handle, text in buttons:
        if text.startswith(no_words) or text.startswith(cancel_words):
            pick = (handle, text)
    if pick is None:
        for handle, text in buttons:
            if text.startswith(ok_words):
                pick = (handle, text)
    if pick is None and buttons:
        pick = buttons[-1]
    if pick is None:
        user32.PostMessageW(hwnd, 0x0010, 0, 0)
        return ""
    user32.PostMessageW(pick[0], BM_CLICK, 0, 0)
    return pick[1]


def sweep_dialogs(pid: int | None = None) -> list[dict[str, Any]]:
    """Read every TransCAD modal box, record its text, and click it away."""
    if not _HAS_WIN32_CTYPES:
        return []
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    target = _tcw_pid() if pid is None else pid
    captured: list[dict[str, Any]] = []

    def cb(hwnd, _):
        owner = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if target and owner.value != target:
            return True
        cls = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(hwnd, cls, 64)
        if cls.value != "#32770":
            return True
        title = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(hwnd, title, 256)
        entry = {
            "title": title.value,
            "text": _dialog_texts(hwnd),
            "clicked": _dismiss(hwnd, _dialog_buttons(hwnd)),
            "at": time.strftime("%H:%M:%S"),
        }
        captured.append(entry)
        return True

    proc = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)(cb)
    user32.EnumWindows(proc, 0)
    if captured:
        with DIALOG_LOCK:
            DIALOG_LOG.extend(captured)
            DIALOG_LOG[:] = DIALOG_LOG[-40:]
            WATCHDOG["dismissed"] = WATCHDOG.get("dismissed", 0) + len(captured)
    return captured


def _watchdog_loop() -> None:
    while not WATCHDOG.get("stop"):
        try:
            sweep_dialogs()
        except Exception:
            pass
        time.sleep(0.5)


def start_watchdog() -> None:
    """Dismiss TransCAD modal boxes in the background so no call can hang forever."""
    if not _HAS_WIN32_CTYPES or WATCHDOG.get("started"):
        return
    WATCHDOG["started"] = True
    threading.Thread(target=_watchdog_loop, daemon=True, name="transcad-dialog-watchdog").start()

DRIVER.set_watchdog_starter(start_watchdog)
