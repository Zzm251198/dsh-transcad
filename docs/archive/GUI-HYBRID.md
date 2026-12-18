# GUI hybrid: what the window can and cannot do

Measured on 2026-12-06 against TransCAD 6.0 (Demo, build 6030), driven from `dsh-transcad` 0.2.2.
Every line below is an observation, not a plan.

## The window exists, it is just hidden

`tcw.exe` (pid 31604 at the time of writing) owns a `tcFrame` window titled `TransCAD 6.0 破解版`,
rect `[26, 26, 1466, 779]`, `visible: false`. That is the whole reason `tc_activate` used to answer
`window_not_found`: the window was there, simply not shown.

After `tc_gui_show`:

| Observation | Value |
| --- | --- |
| `IsWindowVisible` | `true` |
| foreground handle | unchanged (`foreground_unchanged: true`) |
| child windows | `MDIClient`, `tcGIS` ("round2_result.map - States of the United States"), `msctls_statusbar32`, two control bars (`Drawing`, `Display Manager`), `ToolbarWindow32`, `ListBox` |
| menu handle | **null** |

The null menu matters: there is no menu bar to drive. Anything that has to be reached through
`File ▸ …` cannot be automated by walking a menu tree.

## Capture works without focus

`tc_gui_capture` uses `PrintWindow(hwnd, memdc, 0)` followed by `GetDIBits`. Result on the live
window while the harness chat window held the foreground:

```
ok: true, print_window: true, width: 1440, height: 753,
distinct_colors: 1195, bytes: 68720
```

Two ctypes traps were hit and fixed on the way:

1. `GetDIBits` without `argtypes` truncates the 64-bit `HBITMAP` → `OverflowError: int too long to convert`.
   Declare `argtypes` for `CreateCompatibleDC`, `CreateCompatibleBitmap`, `SelectObject`, `GetDIBits`.
2. `GetWindowRect` declared as `POINTER(POINTER(c_long))` rejects `byref(RECT)` →
   `ArgumentError: expected LP_LP_c_long instance instead of pointer to RECT`.
   Declare it as `POINTER(RECT)` **after** the `RECT` class exists.

## What full GUI automation runs into

| Attempt | Answer |
| --- | --- |
| drive the menu bar | `GetMenu` → null; there is no menu |
| `ShowDbox("About" / "Import" / "Network" / "Legend" …)` | `ShowDbox: (-2147417851, …, None, None)` = `0x80010105 RPC server is busy` |
| `RunUIMacro` / `RunMacro` / `Macro` as GISDK functions | `Function undefined.` — they are AutomationServer methods, not GISDK functions |
| coordinate clicking (`SetCursorPos` + `mouse_event`) | lands on the harness chat window, which takes the foreground |
| `createNetwork(name, path, …, arg4, arg5, arg6)` | `arg4` must not be a string (all strings → `Parameter 4 has wrong type`); with `arg4 = null` the engine answers `Cannot create file Longgang Network, location might be read-only.` — it builds its own `.dbd`, and that layer file is held by the open map |
| `createNetwork` with a path in `arg1` | accepted, but the layer file it wants to write is still locked by the map that has the layer open |

So "click a dialog and let a script finish the network" is not reachable through this surface today.

## The shape that does work

```
tc_gui_show                      # window on screen, foreground untouched
  → a person clicks: Network ▸ Create Network, picks the layer, ID fields, OK
  → tc_gui_capture(path)         # proof of what the dialog showed / what the map now shows
  → tc_list_layers / tc_layer_info / tc_get ViewNames   # read the result back
  → tc_export_image(path, w, h, expect={...})           # recertify with pixels
```

The plugin never pretends to have done the clicking. It prepares the window, records the evidence,
and reads the state afterwards — which is exactly the guarantee `tc_plan_run` gives for the API side.

## Trying it in one call

```json
{
  "steps": [
    {"id": "layers", "tool": "list_layers", "args": {"map": "States of the United States"}, "expect": {"ok": true}},
    {"id": "show", "tool": "gui_show", "args": {}, "expect": {"ok": true}},
    {"id": "look", "tool": "gui_capture", "args": {"path": "gui/hybrid.png"}, "expect": {"ok": true, "min_colors": 50}}
  ]
}
```

A run with `gui_show` on a hidden-window instance answers `window_not_found`, which is the honest
result: on that instance there is nothing to show yet.
