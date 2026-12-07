# 审计问题清单 → 修复回执（v0.2.0）

对象：`TransCAD插件问题清单.md`（P0×4 / P1×5 / P2×3）。
复检脚本：`_sandbox\audit_recheck.py`（用独立进程拉起 `server/server.py`，按清单的最小复现用例逐条重放）。
复检报告：`_sandbox\audit_recheck.json` — **12/12 pass**。
复检时间：2026-12-06，TransCAD 6.0 build 6030，`TransCAD.AutomationServer`，Python 3.11.9 + pywin32 + Pillow。

## 结论一览

| 编号 | 原问题 | 性质 | 状态 |
| --- | --- | --- | --- |
| P0-1 | 没有可用的"创建"路径 | 引擎限制 + 未找到替代路径 | **已解决（组合出图）** |
| P0-2 | `tc_add_layer` 少参数必失败 | 包装器缺陷 | **已修复** |
| P0-3 | `tc_open_map` 只认 `.map` 却不明说 | 契约未声明 | **已修复（明确拒绝 + 指路）** |
| P0-4 | 错误码不分类 | 包装器缺陷 | **已修复（12 个 kind）** |
| P1-1 | 查询全失效 | 引擎限制 | **已修口径（如实上报 + 证据）** |
| P1-2 | 相对路径被改写到 profile | 包装器缺陷 | **已修复** |
| P1-3 | `tc_signature` 返回不可编程字符串 | 包装器缺陷 | **已修复（min/max）** |
| P1-4 | `tc_status.maps` 与真实不一致 | 包装器缺陷 | **已修复（GetMapNames）** |
| P1-5 | 无幂等无回收 | 包装器缺陷 | **已修复（reuse + close_all）** |
| P2-1 | verified 清单标注不实 | 文档缺陷 | **已修复** |
| P2-2 | plan 表达力描述不足 | 文档缺陷 | **已修复** |
| P2-3 | 无 GUI 兜底支撑 | 功能缺失 | **已补（含误指缺陷修复）** |

其中 3 条（P0-1 的"从零建图"、P1-1、记录正文）是**引擎本身的能力边界**，改不掉；已经做到的是把边界说准、把错误说清、把替代路线跑通。其余 9 条是实现缺陷，已按清单建议修复。

---

## P0-1 创建路径：从零建图不可行，组合出图可行

**根因（实测）**：`CreateMap` 的真实 arity 是 2，第 2 参要原生 COM Scope 对象。`Scope(...)` 的每一种形态都失败：

- `app.Scope()` / `Scope(None)` / `CreateObject("Scope")` → `无效的参数数目`
- `Scope("")` / `Scope(map_name)` / `Scope(0)` / `Scope("County")` → `The Python instance can not be converted to a COM object`
- `Scope(0.0,0.0)` / `Scope(0.0,0.0,1.0)` / `Scope(-74.0,40.0,-71.0,42.0)` → 同上
- `Scope(None,None)` → `float() argument must be a string or a real number, not 'NoneType'`

对照：`app.Coord(0,0)` 能正常返回 `<COMObject Coord>` —— 所以不是 COM 桥坏了，是 `Scope` 这一个原语造不出来。`CreateGeoFile` 直接 `Function undefined.`。

**替代路径（已验证）**：开底图 → 加 `.dbd` 图层 → 重绘 → 出图 → 另存 `.map`。

复检计划（`audit_recheck.json` 中 `P0-1` 用例）：

| 步骤 | 结果 |
| --- | --- |
| `close_all_maps` / `set_search_path` / `open_map(NESOUTH.MAP)` | ok，地图名 `New England Counties` |
| `export_image(base.png, 1100×760)` | ok，225531 字节 |
| `add_layer(MAHighways.dbd, view="Highways")` | ok，图层 `MAHighways` 被 `GetMapLayers` 确认 |
| `export_image(composed.png, changed: true)` | ok，465583 字节，`changed_pixels 21603 / ratio 0.2813` |
| `save_map(composed.map)` | ok，436259 字节 |

journal：`.transcad-runs\run-20261206-195154-891.json`。成图 `_sandbox\audit\composed.png`（新英格兰县界 + 麻省高速网 + 州际盾标，右下角自动图例列出 `County / Highway / L_Highways`）。

**注意一个曾被误判为 bug 的现象**：把 `ColumbusRoads.dbd`（几公里长的城市街道）加到 `DISPLAY.MAP`（全国县界）上，导出字节数三次完全相同 = 像素零变化。图层确实加进去了（`confirmed: true`），只是尺度差太远画不出像素。**选 `.dbd` 要和底图同区域。**

## P0-2 `tc_add_layer` 少参数

**根因**：`tc_signature("AddLayer")` → `4 to 5`，而旧包装器只发 3 个参数。

**修复**：改为真实契约 `AddLayer(map, layer, geo_file, layer_in_file, null)`，并把三条实测约束写进工具描述与代码注释：

| 第 3 参 | 结果 |
| --- | --- |
| `.dbd`（绝对或相对路径） | 成功 |
| `.bin` | `Unknown type: .BIN.` → `kind: unsupported_file_type` |

| 第 4 参 | 结果 |
| --- | --- |
| `.dbd` 内的真实视图名（`MAHighways.dbd` → `Highways`） | 成功 |
| `None` / 猜错的名字 | `AddLayer returned an error. (1)` → `kind: engine_rejected` |

| 第 5 参 | 结果 |
| --- | --- |
| `null` | 成功 |
| `true` / `false` / `0` / `1` / `"yes"` | `Parameter 5 has wrong type to function AddLayer.` |

复检证据：`{"dbd": {"ok": true, "layer": "Roads911", "confirmed": true, "layers": ["County","CDF Node Layer","Highway","Roads911"]}, "bin": {"kind": "unsupported_file_type"}, "missing_layer_in_file": {"kind": "missing_required_argument"}}`

## P0-3 `tc_open_map` 只认 `.map`

**修复**：入口处按扩展名判型，非 `.map` 直接返回 `kind: unsupported_file_type` 并给出替代路线，不再把 `OpenMap returned an error. (0)` 抛给调用方去猜。

返回示例：
```json
{"ok": false, "kind": "unsupported_file_type",
 "message": "OpenMap on this build opens .map files only; got '.dbd'",
 "hint": "OpenMap was measured to fail with 'OpenMap returned an error. (0)' for .shp, .dbd and .bin. Add a .dbd to an existing map with tc_add_layer, save it as a .map with tc_save_map, then open that."}
```

## P0-4 错误码不分类

**修复**：`classify()` 按引擎原句判别，`GisdkError` 携带 `kind` + `hint` + `arguments` 摘要；失败结构统一摊平为 `{ok:false, kind, message, hint, function, code, arguments}`（不再把 `kind` 藏在 `error` 里，调用方不需要按形状分支）。

12 个 kind：`undefined_function` / `wrong_arity` / `wrong_argument_type` / `missing_required_argument` / `missing_scope` / `unsupported_file_type` / `missing_file` / `query_syntax` / `invalid_row_handle` / `engine_rejected` / `engine_error` / `not_connected`。

同一个 `-2147352567` 现在能被分成三类（复检证据）：
```json
{"CreateMap":  {"kind": "missing_scope", "message": "An initial scope must be specified to create a map.",
                "arguments": ["str('AuditProbe')", "null"]},
 "unknown":    {"kind": "undefined_function", "message": "Function undefined."},
 "wrong_arity":{"kind": "wrong_arity",
                "message": "Wrong number of arguments to function GetRecordCount. Expected 2, found 1."}}
```

## P1-1 查询全失效（引擎边界，改的是口径）

`SelectByQuery` 类型层可用、语义层全废。九种语句体全部 `Query has incorrect syntax`：`ID > 10`、`ID>10`、`ID >= 10`、`[ID]>10`、`ID = 10`、`select * where ID>10`、`State = 'RI'`、`[State] = 'RI'`、`Population > 1000`；第 3 参传非字符串会先报 `Parameter 3 has wrong type`。

**修复**：不再把兜底推给调用者 —— 返回 `kind: query_syntax` + `measured.bodies_tried`（8 种语句体）+ `measured.outcome` + 明确 hint（改用 `tc_layer_info` 读元数据、记录级工作在桌面端做）。

## P1-2 相对路径落到 profile

**根因**：`os.path.abspath()` 按进程 cwd 解析，而 MCP 进程的 cwd 是 profile 目录。

**修复**：所有文件参数统一走 `resolve_path()`，基准是 `WORKDIR`（`TRANSCAD_WORKDIR` 或会话工作目录）；返回值带 `path_info`：`requested / resolved / base / rebased_from_cwd / outside_workdir / directory_created`。

复检证据：`{"requested": "work/relative_check.png", "resolved": "C:\\Users\\ZZ\\Desktop\\插件\\work\\relative_check.png", "base": "C:\\Users\\ZZ\\Desktop\\插件", "rebased_from_cwd": true, "directory_created": true}` —— 不再落到 `C:\Users\ZZ\.dsh\profiles\desktop\work\`。

## P1-3 `tc_signature` 不可编程

**修复**：返回 `{"function","exists","min","max","expected_args","kind","message"}`，`_parse_arity()` 解析 `4 to 5,` 与 `2,`。
复检证据：`AddLayer → {"exists": true, "min": 4, "max": 5}`；`CreateMap → {"min": 2, "max": 2}`；`NoSuchGisdkFunction → {"exists": false}`。

## P1-4 `tc_status.maps` 与真实不一致

**修复**：`maps` 改为 `GetMapNames` 实测值，并带 `maps_source: "GetMapNames"`；查询失败时回落插件自记账并带 `maps_error`，绝不静默。
复检证据：`{"maps_source": "GetMapNames", "maps": ["New England Counties"], "open_count": 1, "workdir": "C:\\Users\\ZZ\\Desktop\\插件"}`（此前是 `maps: []` 而实际开着 8 个窗口）。

## P1-5 无幂等无回收

**修复**：`tc_open_map` 增加 `reuse`（默认 `true`，命中已开窗口直接返回 `reused: true`）；新增 `tc_close_all_maps`（遍历 `GetMapNames` 逐个关闭并回报 `closed/failed/open_after`）。
复检证据：`{"first": "New England Counties:1", "reuse_true": {"map": "New England Counties:1", "reused": true}, "reuse_false": {"map": "New England Counties:2", "reused": false}}`

## P2-1 verified 清单标注不实 / P2-2 plan 表达力

**修复**：`tc_inspect` 改为五段 —— `verified_on_this_machine`（`OpenMap` 明确标 `Measured: .map only`）、`argument_contracts_measured`（六条实测参数契约）、`rejected_by_this_build`、`composition_path`、`gui_fallback`、`workaround`。plan 的可用步骤工具在工具描述里列全（含 `add_layer`、`close_all_maps`、`activate`、`screenshot`）。
复检证据：`{"sections": ["argument_contracts_measured","composition_path","gui_fallback","rejected_by_this_build","verified_on_this_machine","workaround"], "open_map_note": "(path, null) -> map name. Measured: .map only"}`

## P2-3 GUI 兜底（并修掉一个自己引入的误指缺陷）

**已补**：`tc_activate`（`ShowWindow` + `SetForegroundWindow`，随后用 `GetForegroundWindow` 比对，如实回报 `foreground`）与 `tc_screenshot`（`GetWindowRect` + `ImageGrab` 存 PNG 并给像素统计）。

**复检时发现的真缺陷**：第一版按标题含 `"TransCAD"` 匹配窗口，而当前前台窗口标题是 `"TransCAD 插件问题清单 — DeepSeek Harness"` —— 那是 DSH 聊天窗口，只是打开的文档名里含 TransCAD。它会去激活一个完全无关的程序，正是清单里 P2-3 描述的那类事故。

**修复**：改为按拥有进程判断 —— `GetWindowThreadProcessId` + `QueryFullProcessImageNameW`，只认 `tcw.exe` 的顶层窗口；找不到就返回 `window_not_found` 并说明"TransCAD 可能完全在自动化服务后面运行"。

复检证据：
```json
{"foreground_title_contains_TransCAD": true,
 "foreground_title": "TransCAD 插件问题清单 — DeepSeek Harness",
 "foreign_windows_matched": 0,
 "aimed_at_foreign_window": false,
 "activate": {"ok": false, "kind": "window_not_found",
   "hint": "TransCAD has no window here, or it runs fully behind the automation server. ..."}}
```
即：能让它误指的那类窗口就在前台，而它没有指过去。

**环境事实**：本机 `tcw.exe`（pid 31932）存在但没有可见顶层窗口（`MainWindowHandle: 0`），TransCAD 完全被自动化服务在后台驱动。所以这一项的"成功激活"在本环境无法演示，能验证的是"不误指 + 如实报告"。

---

## 复检方式（可复现）

```powershell
& 'C:\Users\ZZ\cad-agents\venv-autocad\Scripts\python.exe' 'C:\Users\ZZ\Desktop\插件\_sandbox\audit_recheck.py'
```

脚本自行拉起 `server/server.py` 子进程、走完整 MCP 握手、逐条重放 12 个用例，输出 `_sandbox\audit_recheck.json`；全部 pass 才返回 0。当前结果 **12/12 pass**。

同一份回执的原始证据还包括：`_sandbox\probe_fixes.json`、`probe_fixes2.json`、`probe_fixes3.json`、`probe_fixes4.json`、`probe_fixes5.json`（能力探测）、`_sandbox\probe_ne.py`（选区组合实验）、`_sandbox\audit\ne_base.png` 与 `ne_Highways.png`（加层前后）。
