# -*- coding: utf-8 -*-
"""dsh-transcad MCP stdio server thin entrypoint.

Architecture (modularized, zero third-party MCP framework required):
- `server.context`        : session WORKDIR, path resolution, script paths, version
- `server.registry`       : @tool decorator catalog, safe stdout/SystemExit guard, search-mode discovery
- `server.driver.com`     : late-bound TransCAD COM/GISDK Driver, error classifier, .des/.dsc inspector
- `server.driver.media`   : image_stats, image_diff, plan-step artifact verification
- `server.driver.ui`      : Windows desktop window/PrintWindow capture & modal dialog watchdog
- `server.driver.helpers` : pre-flight validators, capability metadata, legacy subprocess helper
- `server.tools.*`        : 6 domain tool modules registering all 54 tc_* tools:
                            plan, session, map_layers, matrix, modeling (in-process engine), cartography
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any

_REPO_ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from server.context import (  # noqa: E402, F401
    ANALYSIS,
    CALIBRATE_IMAGE,
    FETCH_TILES,
    GENERATOR,
    GEOJSON_TO_SHP,
    MAKE_TAZ,
    OUTPUT_KINDS,
    PLACE_RESOLVE,
    RASTER_TO_LINES,
    REPO_ROOT,
    SCRIPTS,
    SERVER_NAME,
    STYLE_OVERLAY,
    VERSION,
    WORKDIR,
    _is_within,
    resolve_path,
)
from server.driver.com import (  # noqa: E402, F401
    DRIVER,
    ERROR_HINTS,
    ERROR_KINDS,
    Driver,
    GisdkError,
    classify,
    geofile_layout,
    pythoncom,
    win32,
)
from server.driver.helpers import (  # noqa: E402, F401
    CAPABILITIES,
    OPENED_PATHS,
    _require,
    _validate_network_spec,
    fail,
)
from server.driver.media import (  # noqa: E402, F401
    ARTIFACT_CHECKS,
    image_diff,
    image_stats,
    verify,
    verify_step,
)
from server.driver.ui import start_watchdog, sweep_dialogs  # noqa: E402, F401
from server.registry import (  # noqa: E402, F401
    A,
    DEFAULT_REGISTRY,
    N,
    O,
    S,
    SEARCH_SYNONYMS as _SEARCH_SYNONYMS,
    ToolRegistry,
    discovery_mode as _discovery_mode,
    invoke_handler_safely,
    sanitize_json as _sanitize_json,
    strict_dumps as _strict_dumps,
)

# Register all 54 domain tools across the 6 domain modules
import server.tools as _domain_tools  # noqa: E402, F401
from server.tools.cartography import (  # noqa: E402, F401
    tool_calibrate_image,
    tool_export_image,
    tool_fetch_tiles,
    tool_geo_pixels,
    tool_image_text,
    tool_place_resolve,
    tool_raster_to_lines,
    tool_style_overlay,
    tool_verify_image,
)
from server.tools.map_layers import (  # noqa: E402, F401
    tool_add_layer,
    tool_area_draw,
    tool_close_all_maps,
    tool_close_map,
    tool_coord_distance,
    tool_export_shapefile,
    tool_frame_layer,
    tool_geofile_info,
    tool_import_shapefile,
    tool_layer_info,
    tool_layer_records,
    tool_list_layers,
    tool_open_map,
    tool_redraw,
    tool_rename_layer,
    tool_route_between,
    tool_save_map,
    tool_set_layer_visibility,
    tool_zoom,
    tool_zoom_scope,
)
from server.tools.matrix import (  # noqa: E402, F401
    tool_export_table,
    tool_matrix_cell,
    tool_matrix_create,
    tool_matrix_set,
    tool_matrix_values,
)
from server.tools.modeling import (  # noqa: E402, F401
    tool_analysis,
    tool_draw_features,
    tool_draw_network,
    tool_make_taz,
    tool_project,
)
from server.tools.plan import (  # noqa: E402, F401
    tool_macro,
    tool_macro_build,
    tool_plan_run,
)
from server.tools.session import (  # noqa: E402, F401
    tool_activate,
    tool_call,
    tool_dialogs,
    tool_functions,
    tool_inspect,
    tool_reset,
    tool_run_macro,
    tool_screenshot,
    tool_set_search_path,
    tool_set_units,
    tool_signature,
    tool_status,
)

TOOLS: list[dict[str, Any]] = DEFAULT_REGISTRY.tools
TOOL_INDEX: dict[str, dict[str, Any]] = DEFAULT_REGISTRY.index


# ---------------------------------------------------------------------------
# On-demand tool discovery (TRANSCAD_DISCOVERY=search)
# ---------------------------------------------------------------------------


def tool_search_tools(args: dict[str, Any]) -> dict[str, Any]:
    return DEFAULT_REGISTRY.search(
        query=str(args.get("query") or ""),
        limit=int(args.get("limit") or 10),
    )


def tool_describe_tool(args: dict[str, Any]) -> dict[str, Any]:
    name = str(_require(args.get("name"), "name")).strip()
    tool = TOOL_INDEX.get(name) or TOOL_INDEX.get("tc_" + name)
    if tool is None:
        return fail(GisdkError("tc_describe_tool", f"unknown tool: {name}", kind_override="missing_file"))
    return {
        "ok": True,
        "name": tool["name"],
        "description": tool["description"],
        "inputSchema": tool["inputSchema"],
    }


def tool_call_tool(args: dict[str, Any]) -> dict[str, Any]:
    name = str(_require(args.get("name"), "name")).strip()
    inner_args = args.get("arguments") or {}
    if not isinstance(inner_args, dict):
        return fail(GisdkError("tc_call_tool", "arguments must be a JSON object", kind_override="wrong_argument_type"))
    tool = TOOL_INDEX.get(name) or TOOL_INDEX.get("tc_" + name)
    if tool is None:
        return fail(GisdkError("tc_call_tool", f"unknown tool: {name}", kind_override="undefined_function"))
    _ok, payload = invoke_handler_safely(
        tool["handler"],
        inner_args,
        tool_name=tool["name"],
        tier=tool.get("tier"),
        gisdk_error_cls=GisdkError,
        fail_fn=fail,
    )
    return payload


DISCOVERY_META_TOOLS: list[dict[str, Any]] = [
    {
        "name": "tc_search_tools",
        "description": "Search the 54-tool TransCAD catalog by English or Chinese keywords (e.g. 'open_map', 'ue', 'bfw', 'omx', 'sqlite', 'ffb', '矩阵', '出图') before calling tc_describe_tool / tc_call_tool.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": S("keywords to match tool names, parameters, or descriptions; omit to list top tools"),
                "limit": {"type": "integer", "description": "max matches to return (default 10)"},
            },
            "additionalProperties": False,
        },
        "handler": tool_search_tools,
    },
    {
        "name": "tc_describe_tool",
        "description": "Return the full description and inputSchema of one tc_* tool by exact name.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": S("tool name, e.g. tc_open_map or tc_analysis")},
            "required": ["name"],
            "additionalProperties": False,
        },
        "handler": tool_describe_tool,
    },
    {
        "name": "tc_call_tool",
        "description": "Invoke any of the 54 tc_* tools by name with its JSON arguments object.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": S("target tool name, e.g. tc_status"),
                "arguments": O("arguments object matching tc_describe_tool's inputSchema"),
            },
            "required": ["name"],
            "additionalProperties": False,
        },
        "handler": tool_call_tool,
    },
]

DISCOVERY_TOOLS: list[dict[str, Any]] = DISCOVERY_META_TOOLS + [TOOL_INDEX["tc_plan_run"]]
ALL_CALLABLE_INDEX: dict[str, dict[str, Any]] = {**TOOL_INDEX, **{t["name"]: t for t in DISCOVERY_META_TOOLS}}


# ---------------------------------------------------------------------------
# JSON-RPC over stdio
# ---------------------------------------------------------------------------


_PROTO_STDOUT = None


def _write(message: dict[str, Any]) -> None:
    data = _strict_dumps(message)
    out_stream = _PROTO_STDOUT if _PROTO_STDOUT is not None else sys.stdout
    out_stream.write(data + "\n")
    out_stream.flush()


def _error(msg_id: Any, code: int, message: str) -> None:
    _write({"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}})


def _result(msg_id: Any, result: Any) -> None:
    _write({"jsonrpc": "2.0", "id": msg_id, "result": result})


def handle(request: dict[str, Any]) -> None:
    method = request.get("method")
    msg_id = request.get("id")
    params = request.get("params") or {}

    if method == "initialize":
        _result(
            msg_id,
            {
                "protocolVersion": params.get("protocolVersion") or "2024-11-05",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": VERSION},
                "instructions": (
                    "TransCAD GISDK driver. Start with tc_status, then tc_inspect for the verified "
                    "surface and the measured argument contracts. Errors carry a kind, the arguments "
                    "sent, and a hint. Compose drawing tasks as tc_plan_run steps and verify with "
                    "tc_export_image; relative output paths resolve against the work directory reported by tc_status.workdir."
                ),
            },
        )
        return
    if method in ("notifications/initialized", "initialized"):
        return
    if method == "ping":
        _result(msg_id, {})
        return
    if method == "tools/list":
        listed = DISCOVERY_TOOLS if _discovery_mode() == "search" else TOOLS
        _result(
            msg_id,
            {
                "tools": [
                    {"name": t["name"], "description": t["description"], "inputSchema": t["inputSchema"]}
                    for t in listed
                ]
            },
        )
        return
    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        tool = ALL_CALLABLE_INDEX.get(name)
        if tool is None:
            _error(msg_id, -32602, f"unknown tool: {name}")
            return
        ok, payload = invoke_handler_safely(
            tool["handler"],
            arguments,
            tool_name=name,
            tier=tool.get("tier"),
            gisdk_error_cls=GisdkError,
            fail_fn=fail,
        )
        text = _strict_dumps(payload, indent=2)
        _result(msg_id, {"content": [{"type": "text", "text": text}], "isError": not ok})
        return
    if method == "resources/list":
        _result(msg_id, {"resources": []})
        return
    if method == "prompts/list":
        _result(msg_id, {"prompts": []})
        return
    if method in ("shutdown",):
        _result(msg_id, None)
        return
    _error(msg_id, -32601, f"method not found: {method}")


def main() -> int:
    global _PROTO_STDOUT
    for stream, kwargs in ((sys.stdin, {"errors": "replace"}), (sys.stdout, {"errors": "replace"})):
        try:
            stream.reconfigure(encoding="utf-8", **kwargs)  # type: ignore[attr-defined]
        except Exception:
            pass
    orig_stdout = sys.stdout
    _PROTO_STDOUT = orig_stdout
    # Route accidental bare print() from any library/thread to stderr while JSON-RPC uses _PROTO_STDOUT
    sys.stdout = sys.stderr
    if pythoncom is not None:
        pythoncom.CoInitialize()
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                request = json.loads(line)
            except json.JSONDecodeError as exc:
                _error(None, -32700, f"parse error: {exc}")
                continue
            if isinstance(request, list):
                for item in request:
                    handle(item)
                continue
            handle(request)
    finally:
        sys.stdout = orig_stdout
        _PROTO_STDOUT = None
        if pythoncom is not None:
            try:
                pythoncom.CoUninitialize()
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
