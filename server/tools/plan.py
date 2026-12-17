"""GISDK macro compilation/execution and checkpointed multi-step plan runner."""


from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from server.context import OUTPUT_KINDS, REPO_ROOT, WORKDIR, resolve_path
from server.driver.com import DRIVER, GisdkError, _arg_summary
from server.driver.helpers import _jsonable, _require, fail
from server.driver.media import verify_step
from server.driver.ui import DIALOG_LOCK, DIALOG_LOG, start_watchdog, sweep_dialogs
from server.registry import (
    A,
    DEFAULT_REGISTRY,
    N,
    O,
    S,
    invoke_handler_safely,
    strict_dumps as _strict_dumps,
)


def _plan_tool_specs() -> dict[str, dict[str, Any]]:
    """Index all registered tools by both full name (`tc_*`) and bare step name (`*`)."""
    out: dict[str, dict[str, Any]] = {}
    for name, spec in DEFAULT_REGISTRY.index.items():
        out[name] = spec
        bare = name.removeprefix("tc_")
        out.setdefault(bare, spec)
    return out


def _plan_tool_map() -> dict[str, Any]:
    return {name: spec["handler"] for name, spec in _plan_tool_specs().items()}


PKG_ROOT = REPO_ROOT


MACRO_LIB = os.path.join(PKG_ROOT, "gisdk", "tc_lib.rsc")


UI_DIR = os.path.join(WORKDIR, "_trcad_ui")


UI_DB = os.path.join(UI_DIR, "tc_lib.dbd")


def rscc_path() -> str:
    program = DRIVER.program() if hasattr(DRIVER, "program") else {}
    exe = (program or {}).get("executable") if isinstance(program, dict) else None
    if exe:
        candidate = os.path.join(os.path.dirname(exe), "rscc.exe")
        if os.path.exists(candidate):
            return candidate
    return ""


def ensure_macro_db() -> str:
    """Return a UI database that matches the macro library on disk.

    A database built before the last edit is stale: the macro simply would not be in
    it, and the engine answers "Couldn't find macro" instead of anything useful. So the
    library mtime decides, not just the file's existence.
    """
    stale = False
    if os.path.exists(UI_DB):
        try:
            stale = os.path.getmtime(MACRO_LIB) > os.path.getmtime(UI_DB)
        except OSError:
            stale = True
    if os.path.exists(UI_DB) and not stale:
        return UI_DB
    built = tool_macro_build({})
    if not built.get("ok"):
        raise GisdkError("tc_macro", "macro library not built: " + str(built.get("output"))[-300:])
    return UI_DB


def _subst(value: Any, state: dict[str, Any]) -> Any:
    """Replace $name / ${name} in step arguments with values from the run state.

    Opening a map that is already open yields a suffixed name ("U.S. Counties:2"),
    so a plan cannot hardcode the map name it read from the file. Writing
    {"map": "$map"} lets the run use whatever the previous step actually got.
    """
    if isinstance(value, str):

        def repl(match: re.Match[str]) -> str:
            key = match.group(1) or match.group(2)
            replacement = state.get(key)
            return str(replacement) if replacement is not None else match.group(0)

        return re.sub(r"\$\{(\w+)\}|\$(\w+)", repl, value)
    if isinstance(value, list):
        return [_subst(v, state) for v in value]
    if isinstance(value, dict):
        return {k: _subst(v, state) for k, v in value.items()}
    return value


def _step_fingerprint(step_id: str, tool: str, step_args: Any, cache_inputs: list[str]) -> str:
    """Recursive SHA-256 fingerprint over step args and optional input files/directories."""
    h = hashlib.sha256()
    h.update(step_id.encode("utf-8"))
    h.update(tool.encode("utf-8"))
    h.update(_strict_dumps(step_args, sort_keys=True).encode("utf-8"))
    for raw in sorted(cache_inputs or []):
        resolved, _ = resolve_path(str(raw), kind="in")
        h.update(str(raw).encode("utf-8"))
        if os.path.isfile(resolved):
            h.update(b"<file>")
            with open(resolved, "rb") as fh:
                h.update(hashlib.sha256(fh.read()).digest())
        elif os.path.isdir(resolved):
            h.update(b"<dir>")
            files = sorted(
                os.path.join(dp, fn)
                for dp, _dn, fns in os.walk(resolved)
                for fn in fns
            )
            if not files:
                h.update(b"<empty_dir>")
            for fpath in files:
                h.update(os.path.relpath(fpath, resolved).replace("\\", "/").encode("utf-8"))
                with open(fpath, "rb") as fh:
                    h.update(hashlib.sha256(fh.read()).digest())
        else:
            h.update(b"<absent>")
    return h.hexdigest()


def _load_plan_checkpoint(ckpt_path: str, plan_id: str, quarantined: list[str]) -> dict[str, Any]:
    if not os.path.exists(ckpt_path):
        return {"schema_version": "1", "plan_id": plan_id, "completed": {}}
    try:
        with open(ckpt_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if not isinstance(raw, dict) or raw.get("plan_id") != plan_id or not isinstance(raw.get("completed"), dict):
            raise ValueError("checkpoint schema mismatch")
        return raw
    except Exception:
        bak = f"{ckpt_path}.corrupt.{int(time.time() * 1000)}.bak"
        try:
            os.replace(ckpt_path, bak)
            quarantined.append(bak)
        except OSError:
            pass
        return {"schema_version": "1", "plan_id": plan_id, "completed": {}}


def _save_plan_checkpoint(ckpt_path: str, data: dict[str, Any]) -> None:
    tmp = ckpt_path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(_strict_dumps(data, indent=2) + "\n")
    os.replace(tmp, ckpt_path)


@DEFAULT_REGISTRY.tool(
    'tc_macro_build',
    "Compile gisdk/tc_lib.rsc into a private UI database with rscc. Every tc_macro call needs this database; rebuilding picks up edits to the library.",
    {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
)
def tool_macro_build(args: dict[str, Any]) -> dict[str, Any]:
    """Compile gisdk/tc_lib.rsc into a private UI database the macros can run from."""
    compiler = rscc_path()
    if not compiler:
        return fail({
            "kind": "missing_file",
            "message": "rscc.exe was not found next to the TransCAD executable",
            "hint": "rscc ships with TransCAD; if the program moved, set the path by hand",
        })
    os.makedirs(UI_DIR, exist_ok=True)
    # A UI database that TransCAD has loaded cannot be replaced: its .taf stays locked, so
    # rscc answers from a message box and prints nothing at all. Compiling into a fresh
    # name every time sidesteps the lock entirely, and each new path is a fresh library to
    # TransCAD, so the macros on disk are the macros that run.
    global UI_DB
    name = f"tclib{int(time.time()) % 1000000}"
    UI_DB = os.path.join(UI_DIR, name + ".dbd")
    for stale in sorted(glob.glob(os.path.join(UI_DIR, "tclib*.dbd")))[:-4]:
        try:
            os.remove(stale)
        except OSError:
            pass
    log_path = os.path.join(UI_DIR, name + ".log")
    with open(log_path, "w", encoding="utf-8", errors="replace") as sink:
        proc = subprocess.run(
            [compiler, "-u", name, MACRO_LIB],
            cwd=UI_DIR, stdout=sink, stderr=subprocess.STDOUT, timeout=180,
        )
    try:
        with open(log_path, encoding="utf-8", errors="replace") as fh:
            output = fh.read().strip()
    except OSError:
        output = ""
    # rscc exits 1 when it only prints warnings ("File generated warnings, but
    # compilation succeeded.") - a name scan relies on exactly those warnings, so a
    # non-zero exit is not a failure when the database was written and the compiler
    # says it succeeded.
    succeeded = "compilation succeeded" in output.lower()
    # rscc is unreliable at reporting through a pipe: launched from a process without a
    # console it can exit 1 having printed nothing at all, even though the database was
    # written. A database that appeared and is not empty is the durable evidence.
    wrote_db = os.path.exists(UI_DB) and os.path.getsize(UI_DB) > 0
    ok = wrote_db and (proc.returncode == 0 or succeeded or not output)
    warnings = [line.strip() for line in output.splitlines() if "Warning:" in line]
    silence = "" if output else "rscc printed nothing (no console to write to); success is judged by the database it wrote"
    return {
        "ok": ok,
        "compiler": compiler,
        "library": MACRO_LIB,
        "ui_database": UI_DB,
        "exit_code": proc.returncode,
        "warnings": warnings[:40],
        "output": output[-4000:],
        "note": silence or None,
        "kind": None if ok else "engine_rejected",
        "hint": None if ok else "rscc prints the exact line for every warning; fix and rebuild",
    }


@DEFAULT_REGISTRY.tool(
    'tc_macro',
    "Run a GISDK macro from the compiled library through AutomationServer.Macro(name, database, *arguments). This is the route to what the late-bound COM surface refuses: Scope, CreateMap, CreateNetwork, ShortestPath, GetFieldValues, AddAnnotation and the rest run inside TransCAD.",
    {
            "type": "object",
            "properties": {
                "name": S("macro name, e.g. tc_ping or tc_rec_count"),
                "arguments": {"type": "array", "description": "Positional arguments in macro order", "items": {}},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
)
def tool_macro(args: dict[str, Any]) -> dict[str, Any]:
    """Run a GISDK macro from gisdk/tc_lib.rsc with the arguments given."""
    name = _require(args.get("name"), "name")
    values = args.get("arguments") or []
    if not isinstance(values, list):
        return fail({
            "kind": "engine_rejected",
            "message": "arguments must be a list",
            "hint": "pass positional values in order, e.g. [\"County\", \"ID\"]",
        })
    db = ensure_macro_db()
    start_watchdog()
    before = len(DIALOG_LOG)
    started = time.time()
    try:
        result = DRIVER.macro(name, db, *values)
    except GisdkError as err:
        payload = fail(err)
        payload["dialogs"] = DIALOG_LOG[before:]
        payload["ui_database"] = db
        return payload
    elapsed = round(time.time() - started, 3)
    out = {
        "ok": not (isinstance(result, (list, tuple)) and len(result) == 2 and result[0] == 0),
        "macro": name,
        "arguments": _arg_summary(values),
        "result": _jsonable(result),
        "seconds": elapsed,
        "ui_database": db,
    }
    with DIALOG_LOCK:
        dialogs = DIALOG_LOG[before:]
    if dialogs:
        out["dialogs"] = dialogs
        out["hint"] = "a dialog was dismissed while running; the macro hit an error it did not catch"
    return out


@DEFAULT_REGISTRY.tool(
    'tc_plan_run',
    "Execute an ordered drawing plan: [{id, tool, args, expect}] where tool is a step tool (open_map, add_layer, set_search_path, layer_info, zoom, redraw, export_image, save_map, close_all_maps, activate, screenshot ...). Step arguments may use $map / $view / $artifact to pull values produced by earlier steps. Each step is verified against its expect block, the run is journalled to a JSON file, and execution stops on the first failure unless stop_on_error is false.",
    {
            "type": "object",
            "properties": {
                "steps": {
                    "type": "array",
                    "description": "ordered steps; each is {id, tool, args, expect?}",
                    "items": {"type": "object"},
                },
                "stop_on_error": {"type": "boolean", "description": "default true"},
                "journal_dir": S("where to write run-<id>.json, default <workdir>/.transcad-runs"),
                "plan_id": S("stable plan identifier for checkpoint caching; default 'default'"),
                "resume": {"type": "boolean", "description": "skip already-completed steps whose input fingerprint matches the checkpoint"},
                "use_cache": {"type": "boolean", "description": "enable SHA-256 input fingerprint caching and checkpoint persistence"},
            },
            "required": ["steps"],
            "additionalProperties": False,
        },
)
def tool_plan_run(args: dict[str, Any]) -> dict[str, Any]:
    steps = args.get("steps")
    if not isinstance(steps, list) or not steps:
        return {"ok": False, "error": {"message": "steps must be a non-empty array"}}
    stop_on_error = bool(args.get("stop_on_error", True))
    resume = bool(args.get("resume", False))
    use_cache = bool(args.get("use_cache", resume))
    plan_id = re.sub(r"[^A-Za-z0-9._-]+", "_", str(args.get("plan_id") or "default")).strip("_") or "default"
    raw_jdir = (
        args.get("journal_dir")
        or os.environ.get("TRANSCAD_JOURNAL_DIR")
        or os.path.join(WORKDIR, ".transcad-runs")
    )
    journal_dir, _ = resolve_path(str(raw_jdir), kind="out")
    os.makedirs(journal_dir, exist_ok=True)
    run_id = time.strftime("%Y%m%d-%H%M%S") + f"-{int(time.time() * 1000) % 1000:03d}"
    quarantined: list[str] = []
    ckpt_path = os.path.join(journal_dir, f"{plan_id}_checkpoint.json")
    ckpt = _load_plan_checkpoint(ckpt_path, plan_id, quarantined) if use_cache else {"schema_version": "1", "plan_id": plan_id, "completed": {}}
    completed = ckpt["completed"]
    journal: dict[str, Any] = {
        "run_id": run_id,
        "plan_id": plan_id,
        "use_cache": use_cache,
        "started": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "steps": [],
        "quarantined_checkpoints": quarantined,
    }
    previous_image: str | None = None
    any_failed = False
    state: dict[str, Any] = {}

    for index, raw in enumerate(steps, start=1):
        if not isinstance(raw, dict):
            journal["steps"].append({"index": index, "ok": False, "error": "step must be an object"})
            any_failed = True
            if stop_on_error:
                break
            continue
        step_id = str(raw.get("id") or f"step{index}")
        tool = str(raw.get("tool") or "").removeprefix("tc_").removeprefix("transcad_")
        step_args = _subst(raw.get("args") or {}, state)
        expect = raw.get("expect") or {}
        cache_inputs = raw.get("cache_inputs") or []
        fp = _step_fingerprint(step_id, tool, step_args, cache_inputs) if use_cache else None
        record: dict[str, Any] = {"index": index, "id": step_id, "tool": tool, "args": step_args}

        if use_cache and step_id in completed and isinstance(completed[step_id], dict) and completed[step_id].get("fingerprint") == fp:
            cached_entry = completed[step_id]
            cached_art = cached_entry.get("artifact")
            if not cached_art or os.path.exists(str(cached_art)):
                record.update({
                    "ok": True,
                    "cached": True,
                    "status": "CACHED_PASS",
                    "ms": 0,
                    "result": cached_entry.get("result") or {"ok": True, "cached": True},
                })
                for k, v in (cached_entry.get("state_patch") or {}).items():
                    state[k] = v
                if cached_art:
                    previous_image = str(cached_art)
                journal["steps"].append(record)
                continue

        started = time.time()
        spec = _plan_tool_specs().get(tool)
        if spec is None:
            known = sorted({n.removeprefix("tc_") for n in DEFAULT_REGISTRY.index})
            record.update({"ok": False, "error": f"unknown step tool {tool!r}", "known": known})
            any_failed = True
            record["ms"] = int((time.time() - started) * 1000)
            journal["steps"].append(record)
            if stop_on_error:
                break
            continue
        _step_ok, result = invoke_handler_safely(
            spec["handler"],
            step_args,
            tool_name=spec["name"],
            tier=spec.get("tier"),
            gisdk_error_cls=GisdkError,
            fail_fn=fail,
        )
        record["result"] = result
        record["ok"] = bool(_step_ok and result.get("ok"))
        record["cached"] = False
        record["ms"] = int((time.time() - started) * 1000)
        state_patch: dict[str, Any] = {}
        if isinstance(result, dict):
            for key in ("map", "view", "layer", "path", "layers", "search_path", "units"):
                if result.get(key):
                    state[key] = result[key]
                    state_patch[key] = result[key]
            artifact = (
                result.get("path")
                or result.get("image")
                or result.get("out")
                or result.get("matrix")
                or result.get("geojson")
            )
            if artifact:
                state["artifact"] = artifact
                state_patch["artifact"] = artifact
            if step_id:
                step_val = artifact or result.get("map") or result.get("layer") or state.get(step_id)
                state[step_id] = step_val
                state_patch[step_id] = step_val
        else:
            artifact = None
        if expect:
            record["verification"] = verify_step(result, expect, previous_image)
            record["ok"] = record["ok"] and record["verification"]["ok"]
        if record["ok"] and artifact:
            previous_image = artifact
        if record["ok"] and use_cache and fp:
            completed[step_id] = {
                "fingerprint": fp,
                "artifact": artifact,
                "state_patch": state_patch,
                "completed_at": time.time(),
            }
            _save_plan_checkpoint(ckpt_path, ckpt)
        if not record["ok"]:
            any_failed = True
        journal["steps"].append(record)
        if not record["ok"] and stop_on_error:
            break

    journal["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    journal["ok"] = not any_failed
    journal["state"] = state
    journal_path = os.path.join(journal_dir, f"run-{run_id}.json")
    with open(journal_path, "w", encoding="utf-8") as fh:
        fh.write(_strict_dumps(journal, indent=2))
    journal["journal_path"] = journal_path
    if use_cache:
        journal["checkpoint_path"] = ckpt_path
    return journal

