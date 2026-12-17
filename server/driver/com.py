"""TransCAD COM/GISDK bridge, error classifier, and .des/.dsc geofile layout inspector."""
from __future__ import annotations

import concurrent.futures
import contextlib
import json
import os
import queue
import threading
import time
from typing import Any, Callable

try:
    import pythoncom
    import win32com.client as win32
except Exception as exc:  # pragma: no cover - reported through tc_status
    pythoncom = None
    win32 = None
    _COM_IMPORT_ERROR = str(exc)
else:
    _COM_IMPORT_ERROR = ""

ERROR_KINDS: dict[str, str] = {
    "undefined_function": "this build has no such GISDK function",
    "wrong_arity": "wrong number of arguments",
    "wrong_argument_type": "an argument has the wrong COM type",
    "missing_required_argument": "a named argument that GISDK requires was not supplied",
    "missing_scope": "the call needs a native scope object that this bridge cannot build",
    "unsupported_file_type": "the file extension is not accepted by that function",
    "missing_file": "a file the call needs was not found",
    "file_locked": "another process or map has the data file open",
    "query_syntax": "the query string was parsed and rejected",
    "invalid_row_handle": "the row handle does not belong to a selection",
    "engine_rejected": "the arguments were accepted and the engine still refused",
    "engine_error": "unclassified engine failure",
    "generator_failed": "the shapefile generator could not build the geometry",
    "invalid_network": "the network spec failed pre-flight topology or physical invariants",
    "not_connected": "no automation connection",
}

ERROR_HINTS: dict[str, str] = {
    "undefined_function": "tc_signature on a sibling name shows what exists; tc_call is the escape hatch for everything else.",
    "wrong_arity": "The message names the accepted range; tc_signature returns it as min/max.",
    "wrong_argument_type": "Coordinates must be [x, y] arrays, names plain strings. A COM object is never produced by this bridge.",
    "missing_required_argument": "This function takes GISDK named arguments, which a positional COM call cannot supply.",
    "missing_scope": (
        "Scope(...) answers 'The Python instance can not be converted to a COM object' for every "
        "argument form, so an empty map cannot be created. Compose instead: open a base .map, "
        "add .dbd layers, save as a new .map."
    ),
    "unsupported_file_type": "AddLayer accepts .dbd only. Convert .bin/.shp first, or pass layer_in_file for a .dbd.",
    "missing_file": "Check the path and call tc_set_search_path for data the .map references.",
    "file_locked": (
        "The engine refuses to touch a data set that is already open, and it reports that "
        "before it validates the format: close the map that holds it (tc_close_map / "
        "tc_close_all_maps) or work on a copy in another folder. 'is already in use' is the "
        "same message after a stale TransCAD instance has kept a table handle - restart "
        "TransCAD, then tc_reset, and the identical call succeeds."
    ),
    "query_syntax": "SelectByQuery is type-accepted on this build but refuses every query body tried; record handles are unreachable.",
    "invalid_row_handle": "Row handles come from a selection, and selections are rejected by this build.",
    "engine_rejected": "The call shape was right; the engine refused the operation. tc_inspect lists what was actually observed to work.",
    "engine_error": "Reproduce with tc_call and read the engine sentence.",
    "generator_failed": "make_routes.py writes plain shapefiles; check the spec (an unknown node id is a hard error) and the output directory.",
    "invalid_network": "fix dangling node references, negative capacity/speed/volume, or out-of-range coordinates before importing or running assignment.",
    "not_connected": "Call tc_status, then tc_reset if TransCAD was restarted.",
}


def classify(message: str) -> str:
    """Map TransCAD's own sentence onto one of ERROR_KINDS."""
    text = message or ""
    if "Function undefined" in text:
        return "undefined_function"
    if "Wrong number of arguments" in text:
        return "wrong_arity"
    if "Required argument" in text and "missing" in text:
        return "missing_required_argument"
    if "initial scope must be specified" in text:
        return "missing_scope"
    if "has wrong type" in text:
        return "wrong_argument_type"
    if text.startswith("Unknown type:"):
        return "unsupported_file_type"
    if "Invalid row handle" in text:
        return "invalid_row_handle"
    if "incorrect syntax" in text:
        return "query_syntax"
    if "being written to by another user" in text or "is being written" in text or "is already in use" in text:
        return "file_locked"
    if "was not found" in text or "not found" in text or "Cannot find" in text:
        return "missing_file"
    if "returned an error" in text:
        return "engine_rejected"
    return "engine_error"


def _arg_summary(args: tuple[Any, ...], limit: int = 6) -> list[str]:
    """Short, JSON-safe rendering of what was actually sent to the engine."""
    out: list[str] = []
    for value in args[:limit]:
        if value is None:
            out.append("null")
        elif isinstance(value, str):
            shown = value if len(value) <= 60 else value[:57] + "..."
            out.append(f"str({shown!r})")
        elif isinstance(value, bool):
            out.append(f"bool({value})")
        elif isinstance(value, (int, float)):
            out.append(f"num({value})")
        elif isinstance(value, (list, tuple)):
            out.append(f"array[{len(value)}]")
        else:
            out.append(f"obj({type(value).__name__})")
    if len(args) > limit:
        out.append(f"... {len(args) - limit} more")
    return out


class GisdkError(RuntimeError):
    """A GISDK call failed. Carries the function name, the arguments and a kind."""

    def __init__(
        self,
        function: str,
        message: str,
        code: int | None = None,
        call_args: tuple[Any, ...] | None = None,
        kind_override: str | None = None,
        hint: str | None = None,
    ):
        super().__init__(f"{function}: {message}")
        self.function = function
        self.message = message
        self.code = code
        self.call_args = call_args
        self.kind = kind_override or classify(message)
        self.hint = hint if hint is not None else ERROR_HINTS.get(self.kind)

    def as_dict(self) -> dict[str, Any]:
        out = {
            "ok": False,
            "kind": self.kind,
            "function": self.function,
            "message": self.message,
            "code": self.code,
        }
        if self.call_args is not None:
            out["arguments"] = _arg_summary(self.call_args)
        if self.hint:
            out["hint"] = self.hint
        return out


DES_NAME_SLOTS: dict[str, int] = {
    "layer_name": 1140,
    "secondary_table": 1243,
    "primary_table": 1659,
}
DESCRIPTOR_EXTENSIONS = (".des", ".dsc")
IMPORTED_TABLE_NAMES = ("Line", "Area", "Point")
DES_SLOT_WIDTH = 512


def _des_string(blob: bytes, offset: int) -> str | None:
    if offset >= len(blob):
        return None
    start = offset
    if blob[start : start + 1] in (b"'", b'"'):
        start += 1
    end = start
    while end < len(blob) and 32 <= blob[end] < 127:
        end += 1
    text = blob[start:end].decode("ascii", "replace").strip()
    return text or None


def geofile_layout(geo_file: str) -> dict[str, Any]:
    """Describe a .dbd from its side files: names, lock state, layer_in_file."""
    base, _ext = os.path.splitext(geo_file)
    descriptor = None
    for candidate_ext in DESCRIPTOR_EXTENSIONS:
        if os.path.exists(base + candidate_ext):
            descriptor = base + candidate_ext
            break
    info: dict[str, Any] = {
        "file": geo_file,
        "exists": os.path.exists(geo_file),
        "descriptor": descriptor,
        "locked": os.path.exists(base + ".lok"),
        "side_files": [],
        "names": {},
    }
    folder = os.path.dirname(geo_file) or "."
    stem = os.path.basename(base).lower()
    try:
        for entry in sorted(os.listdir(folder)):
            if entry.lower().startswith(stem + "."):
                info["side_files"].append(entry)
    except OSError as exc:  # pragma: no cover
        info["side_files_error"] = str(exc)
    if descriptor:
        try:
            with open(descriptor, "rb") as handle:
                blob = handle.read()
        except OSError as exc:  # pragma: no cover
            info["descriptor_error"] = str(exc)
        else:
            for slot, offset in DES_NAME_SLOTS.items():
                info["names"][slot] = _des_string(blob, offset)
            info["descriptor_bytes"] = len(blob)
    feature_table = info["names"].get("primary_table") or info["names"].get("secondary_table")
    info["names"]["feature_table"] = feature_table
    stem_name = os.path.basename(base)
    candidates: list[str] = []
    for value in (
        feature_table,
        info["names"].get("layer_name"),
        stem_name,
        stem_name.upper(),
        *IMPORTED_TABLE_NAMES,
        "Roads",
    ):
        if value and value not in candidates:
            candidates.append(value)
    info["candidates"] = candidates
    info["layer_in_file"] = candidates[0] if candidates else None
    return info


def _repair(text: str) -> str:
    if not text or text.isascii():
        return text
    try:
        candidate = text.encode("latin-1").decode("gbk")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text
    if "\ufffd" in candidate:
        return text
    return candidate


def _com_message(exc: BaseException) -> tuple[str, int | None]:
    args = getattr(exc, "args", ())
    code = args[0] if (args and isinstance(args[0], int)) else None
    if len(args) >= 3 and isinstance(args[2], tuple) and len(args[2]) >= 3:
        text = args[2][2]
        if isinstance(text, bytes):
            try:
                text = text.decode("gbk", "replace")
            except Exception:
                text = repr(text)
        return _repair(str(text)), code
    return _repair(str(exc)), code


def _marshal(value: Any) -> Any:
    if isinstance(value, list):
        return tuple(_marshal(v) for v in value)
    if isinstance(value, dict):
        if set(value) == {"x", "y"}:
            return (value["x"], value["y"])
        return json.dumps(value, ensure_ascii=False)
    return value


def _parse_arity(raw: str) -> tuple[int | None, int | None]:
    text = (raw or "").strip().strip(",").strip()
    if not text:
        return None, None
    if " to " in text:
        low, high = text.split(" to ", 1)
        try:
            return int(low.strip()), int(high.strip())
        except ValueError:
            return None, None
    try:
        value = int(text)
    except ValueError:
        return None, None
    return value, value


_TRANSIENT_RPC_CODES = frozenset({-2147023174, -2147023170, -2147418111})


def _is_transient_rpc_error(message: str, code: int | None) -> bool:
    if code in _TRANSIENT_RPC_CODES:
        return True
    low = (message or "").lower()
    return any(tok in low for tok in ("rpc server is unavailable", "remote procedure call failed", "call was rejected"))


def check_lock_files(geo_file: str) -> dict[str, Any]:
    """Inspect .lok lock side-files next to a TransCAD .dbd/.map before mutating operations."""
    base, _ = os.path.splitext(geo_file)
    lok = base + ".lok"
    return {"file": geo_file, "lok_path": lok, "locked": os.path.exists(lok)}


class COMStaExecutor:
    """Dedicated Single-Threaded Apartment (STA) worker serializing all TransCAD COM calls.

    Keeps the MCP stdio main thread responsive even when TransCAD blocks on modal dialogs or
    large map redraws, enforces COM apartment affinity, and automatically abandons a wedged
    worker thread on timeout so subsequent calls never suffer permanent head-of-line deadlock.
    """

    def __init__(self, *, on_abandon: Callable[[], None] | None = None) -> None:
        self._lock = threading.Lock()
        self._queue: queue.Queue[tuple[Callable[[], Any], concurrent.futures.Future] | None] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._thread_ident: int | None = None
        self._on_abandon = on_abandon
        self.abandoned_workers = 0

    def _spawn_worker_locked(self) -> queue.Queue[tuple[Callable[[], Any], concurrent.futures.Future] | None]:
        q: queue.Queue[tuple[Callable[[], Any], concurrent.futures.Future] | None] = queue.Queue()
        self._queue = q
        self._thread_ident = None
        started = threading.Event()

        def _loop() -> None:
            tid = threading.get_ident()
            with self._lock:
                if self._queue is q:
                    self._thread_ident = tid
            started.set()
            if pythoncom is not None:
                pythoncom.CoInitialize()
            try:
                while True:
                    item = q.get()
                    if item is None:
                        break
                    fn, fut = item
                    if fut.set_running_or_notify_cancel():
                        try:
                            fut.set_result(fn())
                        except BaseException as exc:
                            fut.set_exception(exc)
            finally:
                if pythoncom is not None:
                    try:
                        pythoncom.CoUninitialize()
                    except Exception:
                        pass

        t = threading.Thread(target=_loop, daemon=True, name=f"transcad-com-sta-{self.abandoned_workers}")
        t.start()
        self._thread = t
        started.wait(timeout=2.0)
        return q

    def _ensure_started(self) -> queue.Queue[tuple[Callable[[], Any], concurrent.futures.Future] | None]:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return self._queue
            return self._spawn_worker_locked()

    def _abandon_if_current(self, stuck_queue: queue.Queue) -> None:
        cb = None
        with self._lock:
            if self._queue is stuck_queue:
                self.abandoned_workers += 1
                self._thread = None
                self._thread_ident = None
                self._queue = queue.Queue()
                cb = self._on_abandon
        if cb is not None:
            try:
                cb()
            except Exception:
                pass

    @property
    def active(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def submit(self, fn: Callable[[], Any], *, timeout: float = 120.0) -> Any:
        # Re-entrant direct execution if already on the active STA thread
        if self._thread_ident is not None and threading.get_ident() == self._thread_ident:
            return fn()
        q = self._ensure_started()
        fut: concurrent.futures.Future = concurrent.futures.Future()
        q.put((fn, fut))
        try:
            return fut.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            fut.cancel()
            # Detach the wedged worker so the next call gets a fresh STA apartment instead of head-of-line deadlock
            self._abandon_if_current(q)
            raise GisdkError(
                "com_sta",
                f"TransCAD COM call timed out after {timeout:.1f}s (STA worker recycled; check tc_dialogs or TransCAD modal box)",
                kind_override="engine_error",
            ) from None


class Driver:
    """One late-bound connection to TransCAD.AutomationServer serialized over a dedicated STA worker."""

    PROG_IDS = ("TransCAD.AutomationServer", "TransCAD.AutomationServer2")

    def __init__(
        self,
        *,
        watchdog_starter: Callable[[], None] | None = None,
        use_sta_thread: bool | None = None,
        connector: Callable[[str], Any] | None = None,
    ) -> None:
        self._state_lock = threading.RLock()
        self._app = None
        self._prog_id = None
        self._connected_at = None
        self._watchdog_starter = watchdog_starter
        self._connector = connector
        self._sta = COMStaExecutor(on_abandon=self.reset)
        if use_sta_thread is None:
            use_sta_thread = (os.environ.get("TRANSCAD_COM_STA_THREAD") or "1").strip().lower() not in ("0", "false", "no")
        self._use_sta = bool(use_sta_thread)
        self.search_path = ""
        self.units = "Miles"
        self.maps: list[str] = []
        self.calls = 0
        self.reconnects = 0

    def set_watchdog_starter(self, starter: Callable[[], None] | None) -> None:
        self._watchdog_starter = starter

    def set_connector(self, connector: Callable[[str], Any] | None) -> None:
        """Inject a custom COM automation connector (e.g. FakeAutomationServer in headless CI)."""
        with self._state_lock:
            self._connector = connector
            self._app = None
            self._prog_id = None
            self._connected_at = None

    @contextlib.contextmanager
    def use_connector(self, connector: Callable[[str], Any]):
        """Temporarily bind a custom automation connector and restore previous state on exit."""
        prev = self._connector
        self.set_connector(connector)
        try:
            yield self
        finally:
            self.set_connector(prev)

    def _run_in_sta(self, fn: Callable[[], Any], *, timeout: float = 120.0) -> Any:
        if self._use_sta:
            return self._sta.submit(fn, timeout=timeout)
        return fn()

    def _connect_direct(self, prog_id: str | None = None) -> Any:
        if self._app is not None:
            return self._app
        connector = self._connector
        if connector is None and win32 is None:
            raise GisdkError("connect", f"pywin32 is unavailable: {_COM_IMPORT_ERROR}")
        errors = []
        for candidate in ([prog_id] if prog_id else list(self.PROG_IDS)):
            try:
                self._app = connector(candidate) if connector is not None else win32.dynamic.Dispatch(candidate)
                self._prog_id = candidate
                self._connected_at = time.time()
                return self._app
            except Exception as exc:
                errors.append(f"{candidate}: {_com_message(exc)[0]}")
        raise GisdkError("connect", "; ".join(errors) or "no automation server")

    def connect(self, prog_id: str | None = None) -> Any:
        return self._run_in_sta(lambda: self._connect_direct(prog_id))

    @property
    def connected(self) -> bool:
        return self._app is not None

    @property
    def sta_active(self) -> bool:
        return self._use_sta and self._sta.active

    def reset(self) -> None:
        with self._state_lock:
            self._app = None
            self._prog_id = None
            self._connected_at = None
            self.maps = []

    def call(self, function: str, *args: Any) -> Any:
        def _do() -> Any:
            marshaled = [_marshal(a) for a in args]
            for attempt in range(2):
                app = self._connect_direct()
                self.calls += 1
                try:
                    return app.Function(function, *marshaled)
                except Exception as exc:
                    message, code = _com_message(exc)
                    if attempt == 0 and _is_transient_rpc_error(message, code):
                        self.reset()
                        self.reconnects += 1
                        continue
                    raise GisdkError(function, message, code, args) from None
        return self._run_in_sta(_do)

    def try_call(self, function: str, *args: Any) -> tuple[bool, Any]:
        try:
            return True, self.call(function, *args)
        except GisdkError as exc:
            return False, exc

    def program(self) -> dict[str, Any]:
        try:
            values = self.call("GetProgram")
        except GisdkError:
            return {}
        keys = ("executable", "product", "edition", "build", "version", "major", "bits")
        return {k: v for k, v in zip(keys, values)} if isinstance(values, (list, tuple)) else {}

    def macro(self, name: str, ui_database: str, *args: Any) -> Any:
        if self._watchdog_starter is not None:
            self._watchdog_starter()
        def _do() -> Any:
            marshaled = [_marshal(a) for a in args]
            for attempt in range(2):
                app = self._connect_direct()
                self.calls += 1
                try:
                    return app.Macro(name, ui_database, *marshaled)
                except Exception as exc:
                    message, code = _com_message(exc)
                    if attempt == 0 and _is_transient_rpc_error(message, code):
                        self.reset()
                        self.reconnects += 1
                        continue
                    raise GisdkError(f"Macro({name})", message, code, args) from None
        return self._run_in_sta(_do)

    def signature(self, function: str) -> dict[str, Any]:
        try:
            self.call(function)
            return {
                "function": function,
                "exists": True,
                "min": 0,
                "max": None,
                "max_is_open": True,
                "note": "accepted zero arguments",
            }
        except GisdkError as exc:
            text = exc.message
            if exc.kind == "undefined_function":
                return {"function": function, "exists": False, "kind": exc.kind, "message": text}
            if exc.kind == "missing_required_argument":
                return {
                    "function": function,
                    "exists": True,
                    "min": None,
                    "max": None,
                    "kind": exc.kind,
                    "message": text,
                    "note": "takes GISDK named arguments; a positional COM call cannot supply them",
                }
            if exc.kind == "wrong_arity":
                raw = text.split("Expected", 1)[1].split("found", 1)[0].strip().rstrip(".")
                low, high = _parse_arity(raw)
                return {
                    "function": function,
                    "exists": True,
                    "min": low,
                    "max": high,
                    "kind": exc.kind,
                    "expected_args": raw,
                    "message": text,
                }
            return {
                "function": function,
                "exists": True,
                "min": None,
                "max": None,
                "kind": exc.kind,
                "message": text,
            }


DRIVER = Driver()
