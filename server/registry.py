"""Tool registry, safety tiers, async JobManager, safe invocation, and search-mode discovery.

Guards in-process tool handlers against desktop-MCP production hazards:
1. Stdout protocol pollution: wraps every call in `contextlib.redirect_stdout(sys.stderr)`.
2. `SystemExit` crash: converts legacy CLI `SystemExit` into structured error payloads.
3. Safety tiers (`readonly` | `compute` | `desktop_write` | `raw_exec`): **secure-by-default** —
   `raw_exec` escape hatches (`tc_call`, `tc_macro`, `tc_run_macro`, `tc_macro_build`) are blocked
   by default until explicitly enabled via `TRANSCAD_ALLOW_RAW_EXEC=1` (or `TRANSCAD_SAFE_MODE=0`).
4. Workspace sandbox enforcement: **strict-by-default** — `resolve_path()` rejects escapes outside
   `TRANSCAD_WORKDIR` / `TRANSCAD_ALLOWED_DIRS` / `TRANSCAD_ALLOWED_READ_DIRS` and converts
   `PermissionError` into structured `sandbox_violation` error payloads.
5. `JobManager` (`DEFAULT_JOBS`): background async execution with progress tracking & job tokens
   so long-running UE/DTA or desktop operations never time out MCP clients.
"""
from __future__ import annotations

import concurrent.futures
import contextlib
import json
import math
import os
import re
import sys
import threading
import time
import traceback
import uuid
from typing import Any, Callable


def S(description: str) -> dict[str, Any]:
    return {"type": "string", "description": description}


def N(description: str) -> dict[str, Any]:
    return {"type": "number", "description": description}


def A(description: str) -> dict[str, Any]:
    return {"type": "array", "description": description}


def O(description: str) -> dict[str, Any]:
    return {"type": "object", "description": description}


def sanitize_json(value: Any) -> Any:
    """Replace non-finite floats (NaN/Inf) with None so JSON-RPC never emits invalid JSON."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: sanitize_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize_json(v) for v in value]
    return value


def strict_dumps(obj: Any, *, indent: int | None = None, sort_keys: bool = False) -> str:
    return json.dumps(
        sanitize_json(obj),
        ensure_ascii=False,
        allow_nan=False,
        indent=indent,
        sort_keys=sort_keys,
    )


def discovery_mode() -> str:
    val = (os.environ.get("TRANSCAD_DISCOVERY") or "full").strip().lower()
    return "search" if val in ("search", "discovery", "compact", "1", "true") else "full"


def safe_mode_enabled() -> bool:
    """Secure-by-default: disable raw_exec escape-hatch tools unless explicitly opted out.

    Precedence:
      1. Explicit `TRANSCAD_SAFE_MODE` (`0/false/no/off` disables; `1/true/yes/strict` enables).
      2. Explicit `TRANSCAD_ALLOW_RAW_EXEC` (`1/true/yes` disables safe mode).
      3. Default: True (safe mode ON).
    """
    explicit = (os.environ.get("TRANSCAD_SAFE_MODE") or "").strip().lower()
    if explicit:
        return explicit not in ("0", "false", "no", "off")
    allow_raw = (os.environ.get("TRANSCAD_ALLOW_RAW_EXEC") or "").strip().lower()
    if allow_raw in ("1", "true", "yes"):
        return False
    return True


RAW_EXEC_TOOLS = frozenset({"tc_call", "tc_macro", "tc_run_macro", "tc_macro_build"})
READONLY_TOOLS = frozenset({
    "tc_status", "tc_inspect", "tc_signature", "tc_functions",
    "tc_list_layers", "tc_layer_info", "tc_layer_records", "tc_geofile_info",
    "tc_coord_distance", "tc_verify_image", "tc_dialogs", "tc_geo_pixels",
})
COMPUTE_TOOLS = frozenset({
    "tc_make_taz", "tc_analysis", "tc_project", "tc_style_overlay",
    "tc_raster_to_lines", "tc_calibrate_image", "tc_place_resolve",
    "tc_fetch_tiles", "tc_image_text",
})


def classify_tool_tier(name: str) -> str:
    if name in RAW_EXEC_TOOLS:
        return "raw_exec"
    if name in READONLY_TOOLS:
        return "readonly"
    if name in COMPUTE_TOOLS:
        return "compute"
    return "desktop_write"


SEARCH_SYNONYMS: dict[str, list[str]] = {
    "路网": ["network", "route", "links", "road", "draw_network", "draw_features", "clean_network"],
    "小区": ["taz", "zone", "centroid", "make_taz"],
    "矩阵": ["matrix", "mtx", "omx", "od", "skim", "gravity", "matrix_create", "matrix_cell", "matrix_set", "matrix_values", "project"],
    "分配": ["analysis", "assignment", "ue", "bfw", "cfw", "dta", "select_link", "frank", "wolfe", "shortest", "vc", "project"],
    "模型库": ["project", "sqlite", "topology", "omx", "bfw", "gmns", "four_step", "dta", "job_status"],
    "出图": ["export_image", "image_text", "style_overlay", "verify_image", "png"],
    "专题": ["style_overlay", "vc", "volume", "class", "legend"],
    "瓦片": ["fetch_tiles", "tile", "mosaic", "place_resolve", "calibrate_image"],
    "地名": ["place_resolve", "gcj", "wgs", "bd09"],
    "图层": ["layer", "add_layer", "list_layers", "layer_info", "layer_records", "rename_layer", "set_layer_visibility", "frame_layer"],
    "缩放": ["zoom", "zoom_scope", "frame_layer"],
    "表": ["export_table", "ffb", "csv", "layer_records"],
    "宏": ["macro", "macro_build", "dialogs", "run_macro"],
    "窗口": ["activate", "screenshot", "dialogs"],
    "导入": ["import_shapefile", "draw_network", "draw_features"],
    "导出": ["export_image", "export_shapefile", "export_table"],
    "计划": ["plan_run", "cache", "resume"],
}


_REDIRECT_TLS = threading.local()
_STDOUT_WRAP_LOCK = threading.Lock()


class _ThreadAwareStdout:
    """Thread-safe stdout proxy: routes writes to sys.stderr ONLY on threads that opted in."""

    def __init__(self, wrapped: Any) -> None:
        self._wrapped = wrapped

    def _target(self) -> Any:
        return sys.stderr if getattr(_REDIRECT_TLS, "to_stderr", False) else self._wrapped

    def write(self, s: str) -> int:
        return self._target().write(s)

    def flush(self) -> None:
        self._target().flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._target(), name)


@contextlib.contextmanager
def redirect_thread_stdout_to_stderr():
    """Redirect stdout->stderr strictly for the calling thread without hijacking MCP main stdout."""
    with _STDOUT_WRAP_LOCK:
        if not isinstance(sys.stdout, _ThreadAwareStdout):
            sys.stdout = _ThreadAwareStdout(sys.stdout)
    prev = getattr(_REDIRECT_TLS, "to_stderr", False)
    _REDIRECT_TLS.to_stderr = True
    try:
        yield
    finally:
        _REDIRECT_TLS.to_stderr = prev


def invoke_handler_safely(
    handler: Callable[[dict[str, Any]], Any],
    arguments: dict[str, Any],
    *,
    tool_name: str | None = None,
    tier: str | None = None,
    gisdk_error_cls: type[BaseException] | None = None,
    fail_fn: Callable[[Any], dict[str, Any]] | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Invoke a tool handler with safety tier guard, thread-safe stdout isolation, and SystemExit/sandbox trapping."""
    eff_tier = tier or (classify_tool_tier(tool_name) if tool_name else "compute")
    if safe_mode_enabled() and eff_tier == "raw_exec":
        return False, {
            "ok": False,
            "kind": "blocked_by_safe_mode",
            "tool": tool_name,
            "tier": eff_tier,
            "message": (
                f"tool {tool_name!r} (tier='raw_exec') is disabled under default safe mode; "
                "set TRANSCAD_ALLOW_RAW_EXEC=1 (or TRANSCAD_SAFE_MODE=0) to opt in"
            ),
        }
    try:
        with redirect_thread_stdout_to_stderr():
            payload = handler(arguments)
        if isinstance(payload, dict):
            return bool(payload.get("ok", True)), payload
        return True, {"ok": True, "result": payload}
    except PermissionError as exc:
        return False, {"ok": False, "kind": "sandbox_violation", "message": str(exc)}
    except SystemExit as exc:
        code = exc.code
        msg = code if isinstance(code, str) else f"tool raised SystemExit({code})"
        return False, {"ok": False, "kind": "system_exit", "message": msg}
    except BaseException as exc:
        if gisdk_error_cls is not None and isinstance(exc, gisdk_error_cls):
            return False, (fail_fn(exc) if fail_fn is not None else {"ok": False, "message": str(exc)})
        if isinstance(exc, (KeyboardInterrupt,)):
            raise
        return False, {
            "ok": False,
            "error": {"message": f"{type(exc).__name__}: {exc}"},
            "trace": traceback.format_exc(limit=4),
        }


class JobManager:
    """Thread-safe async background job queue with bounded history & thread-isolated stdout."""

    def __init__(self, max_workers: int = 2, max_jobs: int = 200) -> None:
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="dsh-job")
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._max_jobs = max(10, int(max_jobs))

    def _evict_locked(self) -> None:
        if len(self._jobs) <= self._max_jobs:
            return
        finished = sorted(
            (j for j in self._jobs.values() if j["status"] in ("completed", "failed")),
            key=lambda j: j.get("finished_at") or j["created_at"],
        )
        while len(self._jobs) > self._max_jobs and finished:
            old = finished.pop(0)
            self._jobs.pop(old["job_id"], None)

    def submit(self, label: str, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> dict[str, Any]:
        job_id = f"job-{uuid.uuid4().hex[:10]}"
        now = time.time()
        entry: dict[str, Any] = {
            "job_id": job_id,
            "label": str(label),
            "status": "queued",
            "progress": {},
            "created_at": now,
            "started_at": None,
            "finished_at": None,
            "result": None,
            "error": None,
        }
        with self._lock:
            self._jobs[job_id] = entry
            self._evict_locked()

        def _runner() -> None:
            with self._lock:
                if job_id in self._jobs:
                    self._jobs[job_id]["status"] = "running"
                    self._jobs[job_id]["started_at"] = time.time()
            try:
                with redirect_thread_stdout_to_stderr():
                    res = fn(*args, **kwargs)
                with self._lock:
                    if job_id in self._jobs:
                        self._jobs[job_id]["status"] = "completed"
                        self._jobs[job_id]["result"] = res
                        self._jobs[job_id]["finished_at"] = time.time()
            except Exception as exc:
                with self._lock:
                    if job_id in self._jobs:
                        self._jobs[job_id]["status"] = "failed"
                        self._jobs[job_id]["error"] = f"{type(exc).__name__}: {exc}"
                        self._jobs[job_id]["finished_at"] = time.time()

        self._pool.submit(_runner)
        return {
            "ok": True,
            "async": True,
            "job_id": job_id,
            "label": entry["label"],
            "status": "queued",
        }

    def status(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            entry = self._jobs.get(str(job_id))
            if entry is None:
                return {"ok": False, "kind": "missing_job", "message": f"unknown job_id: {job_id}"}
            out = dict(entry)
        if out["started_at"] is not None:
            end_t = out["finished_at"] or time.time()
            out["elapsed_ms"] = round((end_t - out["started_at"]) * 1000.0, 2)
        out["ok"] = out["status"] != "failed"
        return out

    def list_jobs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            items = sorted(self._jobs.values(), key=lambda j: -j["created_at"])[: max(1, int(limit))]
            return [
                {
                    "job_id": j["job_id"],
                    "label": j["label"],
                    "status": j["status"],
                    "created_at": j["created_at"],
                    "finished_at": j["finished_at"],
                    "error": j["error"],
                }
                for j in items
            ]


DEFAULT_JOBS = JobManager()


class ToolRegistry:
    """Composable tool catalog with decorator registration, safety tiers, and search-mode discovery."""

    def __init__(self) -> None:
        self.tools: list[dict[str, Any]] = []
        self.index: dict[str, dict[str, Any]] = {}

    def register(
        self,
        name: str,
        description: str,
        input_schema: dict[str, Any],
        handler: Callable[[dict[str, Any]], Any],
        *,
        tier: str | None = None,
    ) -> dict[str, Any]:
        spec = {
            "name": name,
            "description": description,
            "inputSchema": input_schema,
            "handler": handler,
            "tier": tier or classify_tool_tier(name),
        }
        if name in self.index:
            idx = next(i for i, t in enumerate(self.tools) if t["name"] == name)
            self.tools[idx] = spec
        else:
            self.tools.append(spec)
        self.index[name] = spec
        return spec

    def tool(
        self,
        name: str,
        description: str,
        input_schema: dict[str, Any],
        *,
        tier: str | None = None,
    ) -> Callable[[Callable[[dict[str, Any]], Any]], Callable[[dict[str, Any]], Any]]:
        def _decorator(fn: Callable[[dict[str, Any]], Any]) -> Callable[[dict[str, Any]], Any]:
            self.register(name, description, input_schema, fn, tier=tier)
            return fn
        return _decorator

    def search(self, query: str = "", limit: int = 10) -> dict[str, Any]:
        raw_q = str(query or "").strip()
        lim = max(1, min(int(limit or 10), max(1, len(self.tools))))
        tokens = [tok for tok in re.split(r"[\s,;/|]+", raw_q.lower()) if tok]
        expanded: list[str] = list(tokens)
        for tok in tokens:
            for cn, syns in SEARCH_SYNONYMS.items():
                if cn in tok or tok in cn:
                    expanded.extend(syns)
        scored: list[tuple[int, dict[str, Any]]] = []
        for t in self.tools:
            name = t["name"].lower()
            desc = t["description"].lower()
            props = " ".join((t.get("inputSchema") or {}).get("properties", {}).keys()).lower()
            if not expanded:
                score = 1
            else:
                score = 0
                for tok in expanded:
                    if tok == name or tok == name.removeprefix("tc_"):
                        score += 20
                    elif tok in name:
                        score += 8
                    if tok in props:
                        score += 4
                    if tok in desc:
                        score += 2
            if score > 0:
                scored.append((score, t))
        scored.sort(key=lambda pair: (-pair[0], pair[1]["name"]))
        hits = [
            {
                "name": t["name"],
                "tier": t.get("tier", classify_tool_tier(t["name"])),
                "score": sc,
                "summary": t["description"].split(".")[0].strip(),
                "required": (t.get("inputSchema") or {}).get("required") or [],
            }
            for sc, t in scored[:lim]
        ]
        return {
            "ok": True,
            "query": raw_q,
            "safe_mode": safe_mode_enabled(),
            "total_catalog": len(self.tools),
            "returned": len(hits),
            "tools": hits,
        }


DEFAULT_REGISTRY = ToolRegistry()
