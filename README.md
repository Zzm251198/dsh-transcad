# dsh-transcad

> **跨宿主（dsh · Antigravity · Codex · 任意 MCP 客户端）的 TransCAD 6.0 自动化建模、制图与离线交付验收插件。**
> 交代一句研究区域或建模目标，插件即可串联「地名/影像配准 → 路网与真实街区 TAZ → Frank-Wolfe BPR 用户均衡（UE）分配 → TransCAD COM/宏组合制图 → 像素级差分校验 → 离线三态交付门禁（`0 pass / 1 fail / 2 unknown`）」。

## 项目简介

TransCAD 是交通规划与交通工程领域的标准桌面软件，但日常操作高度依赖鼠标交互，且其 6.0 版本 COM 自动化接口仅开放迟到绑定入口 `Function(名称, ...参数)`。`dsh-transcad` 不使用 fragile 的模拟点击，而是以 **COM 迟到绑定 + `rscc` 动态编译 GISDK 宏 + 弹窗看门狗 + 外部几何/UE 求解管线** 构成完整闭环：

<!-- SSOT:BEGIN readme_surface_bullet -->
- **54 个 `tc_*` 工具 + 可选 4 入口 Discovery 精简模式 + Secure-by-Default 安全边界**：设置 `TRANSCAD_DISCOVERY=search` 后，`tools/list` 从 `49,202 B` 降至 `2,587 B`（常驻上下文压缩 **94.7%**）；内置 **Dedicated COM STA 独占工作线程**（瞬态 RPC 断线自愈 + `.lok` 锁检测）、异步 `JobManager` 票据队列（`async_mode=true` + `job_status`）、工具安全分级（**默认开启 `safe_mode`** 拦截高危任意执行逃生舱 `tc_call`/`tc_macro`/`tc_run_macro`/`tc_macro_build`，仅设 `TRANSCAD_ALLOW_RAW_EXEC=1` 或 `TRANSCAD_SAFE_MODE=0` 放行）与**默认开启 `strict_workdir`** 路径沙箱（支持 `TRANSCAD_ALLOWED_DIRS` 读写白名单与 `TRANSCAD_ALLOWED_READ_DIRS` 只读白名单，仅 `TRANSCAD_ALLOW_OUTSIDE_WORKDIR=1` 可关闭）。
<!-- SSOT:END readme_surface_bullet -->
- **AequilibraE + GMNS 对齐的高性能进程内后端（`engine/`，零子进程开销）**：
  - **单一数据契约与特征真源（`engine/schema.py` + `engine/features.py`）**：统一 `RoadClass` / `NetworkBundle`、支持 GeoJSON / JSON / SQLite / **GMNS（`node.csv`/`link.csv`/`zone.csv`）** 读写，模型产物强制携带 `feature_schema_version` + `feature_checksum` 防 Training-Serving Skew；
  - **SQLite 单文件拓扑模型库（`engine/project.py`）**：通过 `PRAGMA foreign_keys = ON` 与数据库触发器锁死节点-路段-连杆拓扑完整性（禁止自环、禁止删除被引用节点、节点移动自动同步相邻几何、硬拦截内部小区连杆直连快速路）；
  - **Open Matrix v0.2（`engine/omx.py`）**：原生 HDF5（`h5py`）+ 零依赖 ZIP-NPY 双后端自动魔数识别；
  - **CSR + Bi-conjugate Frank-Wolfe (BFW) + 完整四阶段 & Quasi-DTA（`engine/graph.py`, `assignment.py`, `network_builder.py`, `demand.py`, `dta.py`）**：自动探测 SciPy C `csgraph` 内核（本机 SciPy 参考实测 5,000 节点 19,700 弧 BFW 亚秒收敛 `615ms`；CI 由 `test/test_golden_and_perf.py` 强制校验 Sioux Falls / Anaheim Golden Beckmann 基线与 2,025 节点合成网格 BFW vs FW 性能预算），支持路网拓扑清洗（立交保护/毛刺修剪/交叉口聚类）、出行发生吸引 + Skim + 双约束重力分布（`four_step`）、多时段残余排队结转（`dta`）、特定瓶颈路段 OD 溯源（`select_link`）及可选 `Path4GMNS` 外挂适配。
<!-- SSOT:BEGIN readme_gisdk_bullet -->
- **93 个 GISDK 函数实机分级与 67 个编译宏**：`ready 52 / macro 10 / blocked 19 / untested 2 / undefined 10`；新增 COM `OpenTable("FFB")` + `ExportView("CSV")` 直出整表（`tc_export_table(kind="ffb")`），并自动校验无 `>1e15` 错位垃圾值；`CreateMatrixFromView`（`tc_matrix_from_csv` 宏）支持无模板凭空创建任意非连续区号与多 Core `.mtx`。
<!-- SSOT:END readme_gisdk_bullet -->
- **分层 TAZ 划分 + 交互式微调原语**：支持 `--boundary-classes`（仅用快速路/主干道/水系/铁路构面，支路留小区内部）、碎面自动合并（`min_area_km2`）、超大面按内部路/正交细分（`max_area_km2`）、**极点内点（Pole of Inaccessibility）+ POI 加权质心**（保证 100% 落于凹多边形内部）、`k=1..4` 合规中段连杆（避开高速/快速路与交叉口端点）、边界出入口自动生成外部小区（`external_taz`），以及 **`merge` / `split` / `rewire_connector`** 增量编辑原语。
- **TAZ ↔ OD ↔ Fratar ↔ 分等级 BPR UE 联合管线**：将连杆作为带虚拟阻抗的有向边并入分配图（禁止质心过境穿行），支持 `zone_id` 形式 OD 表（`.csv` 方阵/长表、`.json` 及自动桥接原生 TransCAD `.mtx`）、内置 **Fratar 双约束平衡**（前置或 `only_balance` 独立模式）、**分道路等级 BPR 参数表**（快速路/主干道/次干道/支路/连杆）与结构化 **异常诊断 `diagnostics`**（`V/C > 1.5` 热点、连杆过载、未连通 OD 对与可执行的 `merge/split/rewire_connector` 反调建议）。
- **过程像素校验 + 断点续跑 + 离线三态交付门禁**：
  - `tc_plan_run` 支持 `$map`/`$layer`/`$artifact` 引用、像素差分 `changed` 契约、SHA-256 递归输入指纹缓存与损坏 checkpoint 自动隔离。
  - `dsh-transcad deliver <目录> --require map,png,shp,csv,analysis` 不启动 TransCAD 纯离线核查落盘产物，输出带每文件 SHA-256 的 `delivery.json`，严格区分 **`0` pass / `1` fail / `2` unknown(blocked)**。
- **场景自适应参数模板（`profiles/`）与轻量级学习打分器**：内置 4 套基于 6 城 TNTP 实测 + NCHRP 716/HCM/CJJ 37 先验 + 184 样本分等级 BPR 拟合（5-fold CV RMSE `0.0517`，样本内 RMSE `2.18 → 0.051`）固化的场景模板（`cbd_high_density` / `urban_mixed` / `suburban_newtown` / `river_barrier_corridor`），以及纯 Python L2 逻辑回归边界/连杆打分器（`profiles/learned_scorers.json`，实时 LOCO 泛化验证快速路硬屏蔽违规率 `0%`）；配套 4 道单调防退化离线回归门禁（`test/planner-regression.test.mjs`，Gate 2 实时复算 BPR 5-fold `cv_rmse` 与边/节点 LOCO F1/AUC）。**样本局限透明标注**：`param-fitting-v1` 中 `Bridge` 仅含 `n=3` 条跨河案例样本（采用 3-fold LOO 验证），且案例 `03–05` 为基于工程先验生成的合成曲线（与真实 TNTP 的 Anaheim / SiouxFalls / Chicago-Sketch 路段样本混合），因此生产项目应结合实测卡口流量按需微调。
- **多宿主与工程化护航**：一套仓库同时支持 **dsh**（`cordis.patch.yml`）、**Antigravity**（`.antigravity-plugin/plugin.json` + `mcp_config.json` + 静默 `SessionStart` 预检钩子）、**Codex**（`.codex-plugin/plugin.json` + `.mcp.json`）及通用 MCP；内置 `npm test` 零依赖离线契约单测与 GitHub Actions CI。

**验收状态（v0.31.1，TransCAD 6.0 build 6030）**：54 工具模块化架构（`server/server.py` 薄入口 + 6 个领域模块 + 进程内直调 `engine/` + 实机验证 `.dbd`/`.mtx` 多 Core 与 `CreateMatrixFromView` 任意区号动态建表桥接）、27/27 Python 原生单测通过（含 16 项红队对抗回归测试、Training-Serving Parity `atol=1e-9`、P1/P0/P2 全覆盖）、20/20 离线契约与规划师回归门禁在英文 Windows `cp1252` 下全绿（`01_sioux_falls` BFW 86 步收敛至 `rel_gap=8.4e-5`、`02_anaheim` `R²=0.9994`）。详细实机联调与卡点记录见 [docs/LIVE-BRIDGE-ISSUES.md](docs/LIVE-BRIDGE-ISSUES.md)，历史验收台账见 [docs/SELF-CHECK-REPORT.md](docs/SELF-CHECK-REPORT.md)，能力边界速查见 [docs/STATUS.md](docs/STATUS.md)。

```
.antigravity-plugin/  Antigravity 插件清单 + mcp_config.json + hooks.json
.codex-plugin/        Codex 插件清单 + .mcp.json
cordis.patch.yml      dsh Cordis bundle 注册补丁
lib/                  Cordis 入口、路径解析、纯读注册表探针、离线三态交付门禁
gisdk/tc_lib.rsc      67 个 GISDK 宏库（rscc.exe 动态编译）
engine/               高性能进程内建模后端（schema/network_builder/demand/project/omx/graph/assignment/dta/features/taz/pipeline）
server/               模块化 MCP 服务端（薄入口 server.py + context + registry + driver/{com,media,ui,helpers} + tools/* 6 域 54 工具）
scripts/              CLI 薄壳、SSOT 元数据漂移门禁（sync_metadata.py）与离线评估/参数拟合/制图辅助脚本
profiles/             4 套拟合场景参数模板 + 带契约校验指纹的 learned_scorers.json
bin/dsh-transcad.mjs  doctor / probe / serve / deliver / plan / install / config
skills/transcad-automation/SKILL.md  Agent 制图与规划师 8 规则 SOP 技能
test/                 离线契约/规划师回归门禁（npm test）+ Python 原生核心/红队单测（npm run test:py）+ 双模式握手
```

<!-- SSOT:BEGIN readme_en_summary -->
English: a cross-host (dsh / Antigravity / Codex / MCP) automation plugin driving TransCAD 6.0 via GISDK COM and compiled macros — 54 `tc_*` tools (or a 4-tool Discovery surface cutting `tools/list` by 94.7% from 49,202 B to 2,587 B), secure-by-default safe mode & strict workdir sandbox, hierarchical TAZ cutting & interactive edits (`merge`/`split`/`rewire_connector`), unified TAZ–OD(`.csv`/`.mtx`/`.omx`)–Fratar–class-BPR Bi-conjugate Frank-Wolfe (BFW) UE assignment with anomaly diagnostics, native FFB CSV export, dynamic `CreateMatrixFromView` multi-core `.mtx` bridge, SHA-256 cached plan execution, pixel-verified outputs, and an offline 3-state delivery gate (`dsh-transcad deliver`).
<!-- SSOT:END readme_en_summary -->

想直接看能力边界与验收方式，从 [docs/SELF-CHECK-REPORT.md](docs/SELF-CHECK-REPORT.md) 与 [docs/STATUS.md](docs/STATUS.md) 开始。

## 设计取舍 Design notes

The TransCAD automation server publishes almost nothing through its type library. What it does publish is late binding: `Function(name, ...args)` — the same entry point Caliper's .NET `CaliperForm.Connection.DoFunction` and the (Python 2 only) `caliper.Gisdk` sample use. So the server calls **GISDK functions by name** and discovers each function's arity from the engine's own error text (`Expected 2 to 4, found 0.`).

Three findings shaped the design, each of them measured rather than assumed:

* `SaveMapToImage` on a map that was never redrawn exports a perfectly valid, completely blank bitmap. Verification therefore is not "the file exists" but "the pixels are a drawing": size, distinct colours, blank ratio, and a pixel diff against the previous step.
* From-scratch creation is closed (`CreateMap` needs a native Scope object, and every `Scope(...)` form answers `The Python instance can not be converted to a COM object`), but **composition is open**: open an existing `.map`, add a `.dbd` as a new layer, redraw, save as a new `.map`. That path is verified end to end and is what `composition_path` in `tc_inspect` describes.
* One COM error code (`-2147352567`) carries wildly different faults — bad argument type, unsupported file type, query syntax, layer-operation failure. Returning it raw made every caller parse English. The server now classifies it into a `kind` and ships the arguments it sent.

## Install

Requires Windows, a TransCAD install with the automation server registered, and a Python that can `import win32com.client, PIL, numpy` (core Python modeling dependencies are declared in `pyproject.toml` and `requirements.txt`).

```powershell
cd <this package>
node bin\dsh-transcad.mjs install --pip     # verifies/installs requirements.txt (numpy + pillow + pywin32), writes ~/.dsh/transcad.json
node bin\dsh-transcad.mjs doctor            # every check, one line each, ends with an MCP handshake
```

Then register the bundle in a dsh profile (`~/.dsh/profiles/<name>/package.json`):

```json
{
  "dependencies": { "dsh-transcad": "file:C:/path/to/dsh-transcad" },
  "dsh": { "profile": { "bundles": ["dsh-sw-cad", "dsh-transcad"] } }
}
```

and put this package at `~/.dsh/profiles/<name>/node_modules/dsh-transcad` — a directory junction (`cmd /c mklink /J`) works and keeps edits live instead of copying a stale snapshot:

```powershell
cmd /c mklink /J "%USERPROFILE%\.dsh\profiles\desktop\node_modules\dsh-transcad" "<this package>"
```

Restart dsh: the session gains a `transcad` MCP server and its 54 `tc_*` tools (or 4 Discovery meta-tools when `TRANSCAD_DISCOVERY=search`). The server is spawned lazily by the MCP client, which also restarts it on its own: killing the `server.py` process makes the client reconnect within a second and the next tool call lands on fresh code — no dsh restart needed when only `server/server.py` changed. Tool *schemas* are registered at connect time, so a changed tool list needs the reconnect (or a dsh restart) to show up in an existing session.

The skill is discovered the same way `dsh-sw-cad`'s two skills are: `skills/<name>/SKILL.md` inside the package. Discovery happens at dsh start, so a package installed into a live profile adds its MCP tools immediately but its skill only after the next start.

Acceptance evidence for this build is recorded in [docs/VERIFICATION.md](docs/VERIFICATION.md); the audit closure (every item of the external problem list, with its re-check result) is in [docs/AUDIT-CLOSURE.md](docs/AUDIT-CLOSURE.md).

### Test & CI Verification Boundaries

| Verification Tier | Environment | What It Covers | Commands |
| --- | --- | --- | --- |
| **Offline + Headless Mock-COM CI** | `windows-latest` & `ubuntu-latest` (no TransCAD binary or `pywin32` required) | SSOT metadata/docs drift (`scripts/sync_metadata.py --check`), in-process `engine/` (SQLite triggers, OMX v0.2, BFW/FW, DTA, TAZ, Golden UE baselines), security sandbox & red-team tests, plus stateful `FakeAutomationServer` COM/GISDK bridge contracts (`test/test_com_bridge_mock.py`: STA thread affinity, `-2147418111` retry, `.lok` lock detection, `import_dbd`, `import_mtx`, `export_mtx`, `tc_open_map`/`tc_add_layer`/`tc_export_shapefile`/`tc_export_table(ffb)`/`tc_matrix_create`/`tc_matrix_set`) | `python scripts/sync_metadata.py --check`, `npm run test:py`, `npm test`, `npm run test:serve` |
| **Live TransCAD 6.0 Desktop Smoke** | Local Windows host with licensed TransCAD 6.0 Build 6030 (`TransCAD.AutomationServer`) + `pywin32` | Real COM dispatch, `rscc.exe` macro compilation, pixel diff rendering, real `.dbd`/`.mtx` desktop roundtrips (see [docs/LIVE-BRIDGE-ISSUES.md](docs/LIVE-BRIDGE-ISSUES.md)) | `node bin/dsh-transcad.mjs doctor`, `python -X utf8 server/selftest.py` |

Environment switches:
- `TRANSCAD_DISABLE=transcad|all` skips registration; `TRANSCAD_ASSUME=transcad` registers even when the registry probe is blind; `TRANSCAD_PYTHON=<path>` pins the interpreter.
- `TRANSCAD_DISCOVERY=search` reduces `tools/list` to 4 entry tools (`tc_search_tools`, `tc_describe_tool`, `tc_call_tool`, `tc_plan_run`).
- **Secure-by-default sandbox**:
  - `safe_mode` is **ON by default** (blocks raw execution escape hatches `tc_call`/`tc_macro`/`tc_run_macro`/`tc_macro_build`); set `TRANSCAD_ALLOW_RAW_EXEC=1` (or `TRANSCAD_SAFE_MODE=0`) to opt in.
  - `strict_workdir` is **ON by default** (confines paths to `TRANSCAD_WORKDIR` plus built-in read-only `profiles/`); grant extra roots via `TRANSCAD_ALLOWED_DIRS` (read+write) or `TRANSCAD_ALLOWED_READ_DIRS` (read-only), or opt out via `TRANSCAD_ALLOW_OUTSIDE_WORKDIR=1` (or `TRANSCAD_STRICT_WORKDIR=0`).

## Tools

| Group | Tools |
| --- | --- |
| Session | `tc_status`, `tc_inspect`, `tc_reset` |
| Escape hatch | `tc_call` (any GISDK function), `tc_signature` (arity as min/max), `tc_run_macro` |
| Environment | `tc_set_search_path`, `tc_set_units` |
| Maps | `tc_open_map` (with `reuse`), `tc_close_map`, `tc_close_all_maps`, `tc_list_layers`, `tc_layer_info`, `tc_add_layer`, `tc_zoom`, `tc_redraw`, `tc_save_map`, `tc_export_image` — PNG/JPEG/GIF/TIFF/BMP are written natively, the format follows the file extension. |
| Data | `tc_layer_records`, `tc_geofile_info`, `tc_import_shapefile`, `tc_coord_distance` |
| Drawing | `tc_draw_network` — JSON route spec → shapefiles → import → layer on a map → pixels; `tc_draw_features` — GeoJSON points/lines/polygons → layers; `tc_style_overlay` — class / volume / V-C thematic figure with a legend (layer styling is refused on this build); `tc_calibrate_image` — georeference the user's own picture from its edges or two control points; `tc_make_taz` — zones + centroids + connectors; `tc_raster_to_lines` — trace roads out of an image; `tc_geo_pixels` — pixels ↔ lon/lat; `tc_analysis` — shortest paths + assignment; `tc_place_resolve` — browser URL or lon/lat → GCJ-02/WGS-84/BD-09; `tc_fetch_tiles` — georeferenced mosaic for the area |
| Labelling | `tc_image_text` — draw titles/labels onto an exported PNG (`msyh`/`arial`/`times`/`consolas`), because TransCAD annotation text never reaches the pixels |
| Desktop | `tc_activate`, `tc_screenshot`, `tc_dialogs` |
| Verification | `tc_verify_image`, `tc_plan_run` |
| Coverage | `tc_functions` - the 93-name GISDK matrix (arity + status), prose in `docs/COVERAGE.md` |
| Finished map | `tc_export_image` + `tc_image_text` - one plan from an open map to a titled PNG (`examples/finished-map.json`) |

`tc_plan_run` is the tool a task instruction maps onto: `[{id, tool, args, expect}]`, executed in order, each step timed and verified, stopping at the first failure, journalled to `<journal_dir>/run-<id>.json` (default `<workdir>/.transcad-runs`).

## Composition: how a new drawing gets made

`CreateMap` is closed, so the usable path is composition — a supported workflow rather than a fallback:

```
set_search_path → open_map(base.map) → add_layer(map, name, data.dbd, view_in_dbd, null)
                → redraw → export_image(changed: true) → save_map(new.map)
```

Three measured constraints:

* argument 3 must be a **`.dbd`** — `.bin`/`.shp` answer `Unknown type: .BIN.`; convert a shapefile with `tc_import_shapefile` first;
* argument 4 is the **name of a table inside the `.dbd`**, not the layer name and not the file stem. It is recorded in the `.des` descriptor at byte 1659 (layer name at 1140, node table at 1243): `MAHighways.des` says `Highways`, while an imported shapefile says `Line`. Passing the stem answers `AddLayer returned an error. (1)` — the same sentence a wrong name always gets. **Omit the argument** and `tc_add_layer` reads it from the descriptor; `tc_geofile_info` shows what it found;
* argument 5 must be `null` — `true`/`false`/`0`/`1` answer `Parameter 5 has wrong type to function AddLayer.`

Pick a `.dbd` that shares the base map's extent: adding a city street file (a few kilometres long) to a national county map changes zero pixels, which reads as a broken layer but is a scale mismatch.

## Bring your own shapefile

```
tc_import_shapefile(shp, out.dbd)   → names{layer_name,node_table,feature_table}, layer_in_file
tc_open_map(base.map)               → tc_add_layer(map, layer, out.dbd)     # argument 4 optional
```

`tc_layer_info` then reads the attributes and record count (measured: 17 links with `ID/Length/Dir`); row bodies stay unreachable, which is why the probe tool for them was dropped in 0.27.0.

**If the new layer stays invisible**, the data and the base map live in different coordinate windows — measured case: a hand-authored network with bbox `0..3.4 × 0..2.9`. Framing is available now (`tc_frame_layer(layer)` uses `GetLayerScope` + `SetMapScope`, and `tc_zoom_scope` takes a centre and size in the map's own units: feet or metres on a projected sheet, 1e-7 degrees on a lat/long one). A layer whose geometry sits a whole projection away from the base map still needs translating, so `scripts/relocate_shp.py` moves the geometry into a window that can be framed:

```
python scripts/relocate_shp.py --src Roads.shp --dst view/Roads_in_view.shp --to -74.9 40.2
```

Record lengths do not change, so the `.shx` index and the `.dbf` attributes are copied verbatim and only coordinates plus the two bounding boxes are rewritten. The output is a **viewing aid**: say so when handing it over.

## Drawing routes from a spec

`tc_draw_network` is the drawing entry point: it takes a JSON route spec, compiles it to shapefiles, imports each one, and (when a map is given) adds them as layers — one command instead of five.

```
tc_draw_network(spec=routes/ne_corridors.json, map="$map", layer_prefix="Route ")
  → links 12, drawn[3] {Interstate, Arterial, Collector}, each confirmed by GetMapLayers
```

The spec holds `nodes{name: [lon, lat]}` and `links[{id, from, to, via[[lon, lat]…], klass, lanes, volume, capacity, speed}]`. `split_by: "klass"` writes one shapefile per class, which is how classes get different symbology on this build — `CreateTheme` is rejected, so per-class files are the working substitute. `volume/capacity` becomes `VC` in the attribute table, ready for a colour-by-class or width-by-volume theme driven from the desktop UI.

Coordinates are degrees, in the same window as the base map's layers. Measured end-to-end: 12 links over `NESOUTH.MAP` → 3 layers added (`Route Interstate`, `Route Arterial`, `Route Collector`), 1280×840 render, `distinct_colors 3948`, `blank_ratio 0.64`, saved `.map` at 108896 bytes.

Two shapefile facts learned the hard way, now enforced by `check_set()` inside the generator: the `.shx` record length counts the 4-byte part index, and a dBASE header carries **20** reserved bytes — writing 17 shifts every field descriptor by three bytes and TransCAD rejects the whole table with a bare `ImportShapefile returned an error. (0)`.

## Network modelling and OD matrices

Measured, and worth stating up front: `createNetwork` (6 args), `ShortestPath` (4), `CreateRouteSystem` (4), `LocateNearestRecords` (3), `rh2id` (1) and `GetPoint` (1) all **exist**, but `createNetwork` stops at `Cannot create file <layer>, location might be read-only`, `CreateMatrix` rejects its first argument in every form tried, and the rest need view or point objects this bridge cannot build. Building a network model or an OD matrix therefore belongs in the TransCAD desktop UI; this plugin contributes import, composition, attribute reads, distance measurement (`tc_coord_distance`) and pixel-checked output.

## The plan contract

`expect` is enforced, not decorative:

* The only legal keys are `ok`, `file_exists`, `min_bytes`, `min_colors`, `non_blank_ratio`, `min_size`, `changed`. **An unknown key is a failed check** (`expect_key:<name>`), because a typo would otherwise read as a pass — `{"not_error": true}` fails loudly and prints the legal keys.
* State-only steps (`set_search_path`, `set_units`, `open_map`, `add_layer`, `zoom`, `redraw`, `close_all_maps`) have no file product: verify them with `{"ok": true}`.
* `min_size` tolerates 2px: the map viewport is a client area, so a 1400x860 request lands at 1400x859.
* `changed` diffs the current image against the previous step's artifact — this is what proves a zoom, a layer addition, or a style change actually redrew.

Step arguments may reference earlier results: `$map`, `$view`, `$artifact`, or `$<step id>`. Use `$map` instead of copying a map name, because reopening the same `.map` in one session yields `U.S. Counties:2`, `:3`, … and a copied name goes stale on the second step.

## Error shape

Every failure is flat: `{ok: false, kind, message, hint, function, code, arguments}` — no nested `error` object, so a caller never has to branch on shape. `kind` is one of `undefined_function`, `wrong_arity`, `wrong_argument_type`, `missing_required_argument`, `missing_scope`, `unsupported_file_type`, `missing_file`, `query_syntax`, `invalid_row_handle`, `engine_rejected`, `engine_error`, `not_connected`. `arguments` summarises what was actually sent (`str('County')`, `null`, `array[2]`, `obj(Coord)`).

## Verified on this machine

TransCAD 6.0 build 6030, `TransCAD.AutomationServer`:

| Function | Shape |
| --- | --- |
| `GetProgram` | → `(tcw.exe, "TransCAD", "Full", 6030, 6.0, 1, 32)` |
| `SetSearchPath` | `(dirs)` — `;`-separated |
| `SetMapUnits` | `("Miles")` |
| `OpenMap` | `(path, null)` → map name — **`.map` only** |
| `GetMapNames` | `()` → every open map window |
| `GetMapLayers` | `(map, null)` → layer names |
| `AddLayer` | `(map, new_layer, file.dbd, view_in_dbd, null)` → new layer name |
| `GetLayerNames` / `GetLayerInfo` / `GetFields` / `GetRecordCount` | `()`, `(layer)`, `(layer, null)`, `(layer, null)` |
| `ZoomMap` | `(map, numeric)` |
| `RedrawMap` | `(map)` |
| `SetWindowSizePixels` | `("Map|<name>", w, h)` |
| `SaveMapToImage` | `(map, out.bmp, "BITMAP", null)` |
| `SaveMap` | `(map, out.map, null)` |
| `CloseMap` | `(map)` |

## Rejected by this build (verbatim, do not retry)

| Call | Engine answer |
| --- | --- |
| `CreateMap` | `An initial scope must be specified to create a map.` — no native Scope object is constructible over late binding |
| `SelectByQuery` | `Query has incorrect syntax` for every dialect tried (`ID>10`, `[ID]>10`, `select * where …`) |
| `GetRecordValues` | `Invalid row handle: 1.` — handles come from a selection, and selection is closed |
| `AddAnnotation` | argument checks pass, then `error (0)` on coordinates |
| `CreateTheme` | `Invalid classification method` / `Non-positive number of classes` |
| `CreateTable` | `Required argument 'Type' is missing.` — wants GISDK named arguments |
| `CreatePoint` / `CreateLine` / `AddFeature` / `AddPoints` / `DrawLine` | `Function undefined.` or a rejected first argument |
| `createNetwork` | `Cannot create file <layer>, location might be read-only.` — it builds its own `.dbd` and the layer file is held by the open map |
| `CreateRouteSystem` / `CreateMatrix` | argument types unresolvable over late binding (`Parameter N has wrong type`) |

## GUI hybrid: the window is the fallback

The automation server starts `tcw.exe` with its frame window **hidden**, and the frame has no menu bar. What the GISDK surface refuses (CreateNetwork, CreateMap, per-view selection, thematic maps, style editors) can still be clicked by a person — so the plugin exposes the window instead of faking automation:

| Tool | What it does | Proof on this machine |
| --- | --- | --- |
| `tc_activate` | foreground the `tcw.exe` frame and report whether it got there | `foreground: true` |
| `tc_screenshot` | capture the frame rectangle to a PNG with pixel statistics | PNG + `distinct_colors` |
| `tc_route_between` | `createNetwork` → `ShortestPath` → `PathCoords` → red polyline on the map | distance 13 632 472, 40 links, 901 nodes, path drawn |

Measured walls around full GUI automation: `GetMenu` is null (no menu to drive), `ShowDbox` answers `0x80010105 RPC server is busy` from the COM client, `RunUIMacro`/`RunMacro` are not GISDK `Function`s, and coordinate clicking lands on the harness chat window because it takes the foreground. The dependable shape is therefore **plugin shows the window → a person clicks the dialog → plugin reads the result back** (`GetViewNames`, `GetMapLayers`, `tc_export_image`). Details in [docs/GUI-HYBRID.md](docs/GUI-HYBRID.md).

## Limits worth knowing

* One process, one server: TransCAD is a single-instance desktop app; two sessions drive the same instance.
* The map window is the export surface, so `tc_export_image` sizes the window; there is no headless rasteriser. A request taller than the desktop comes back shorter, and the result reports the size actually produced in `clamped: {requested, actual, desktop, reason}`.
* Record bodies are unreadable (row handles need a selection). Field names and record counts are available.
* `.map` layers are whatever the file defines — layer names come from the map, not from the data file name.
* `tc_activate` / `tc_screenshot` only target top-level windows owned by `tcw.exe`; `tc_activate` both shows the hidden frame and reports whether it reached the foreground.
* This package ships no TransCAD binaries and no licence; it drives what is installed.

## The GISDK macro route (v0.5.0)

Half of TransCAD's surface is unreachable over COM: `Scope`, `CreateMap`, `CreateNetwork`,
`ShortestPath`, `GetFieldValues` all want objects or arrays the late-bound bridge cannot
build. A macro runs inside TransCAD, where they are ordinary functions.

```
tc_macro_build()                                   # rscc -> <workdir>\_trcad_ui\tc_lib.dbd
tc_macro("tc_ping")                                # "pong"
tc_macro("tc_rec_count", ["County"])               # [1, 27]
tc_macro("tc_scope_real_probe", [-735000000, 415000000, 1])   # [1, "scope built"]
tc_dialogs("list")                                 # what the watchdog caught and closed
```

Three facts make this usable rather than dangerous:

* the entry point is `Macro(name, ui_database, *args)`; `RunMacro` answers `Function undefined`;
* a failing call opens a modal box on the hidden window and blocks the caller — every macro
  body ends in `on Error goto failed`, and the server also runs a watchdog that reads the box
  and clicks No, so a hang becomes a `dialogs: [{text: [...]}]` payload;
* `rscc` reports `Unknown function X` and the true arity of everything else, so one compile
  maps the build's real surface.

Measured argument types: `Coord` takes 1e-7 degree **integers**; `Scope(Coord(x, y), zoom, null, null)`
builds; `CreateMap`'s second argument must be an **Array** (the scope's slot inside it is still
open); `GetRecordCount`/`GetFields` address **views**, not maps.

### Traffic modelling (v0.7.0)

`tc_route_between(layer, node_layer, x1, y1, x2, y2)` builds the network, routes between two
chosen points and draws the path in one call:

```
tc_route_between(layer="Highway", node_layer="CDF Node Layer",
                 x1=-70113300, y1=41295200, x2=-71060000, y2=42360000)
# distance 13632472.0, links 40, start_candidates 2, end_candidates 1, snap_radius 316800
```

It chains `createNetwork` → `LocateNearestRecords` + `rh2id` → `ShortestPath` →
`PathCoords` → a polyline annotation, which is the sequence the shipped samples use
(`LESSON1.RSC:23-127`, `LESSON3.RSC:217-225`). Two constraints were measured the hard way:
a `Coord` built from a macro argument does not resolve (only a literal `Coord(0, 0)` finds
the nodes, so the endpoints are the node layer's first and last node), and block-form
`if ... then` in this dialect does not behave like C — a guard `if nc <= 0 then` fired while
`nc` was 901 and hid the real result for several rounds.

Full evidence, including every engine sentence quoted verbatim: [docs/MACRO-ROUTE.md](docs/MACRO-ROUTE.md).
中文交接版（方法七步 SOP + 陷阱 5 类 24 条 + 边界速查 + 未验证项）：[docs/方法与陷阱.md](docs/方法与陷阱.md).

### Routing between two points (v0.8.0)

`tc_route_between` takes both endpoints explicitly, so the trip is whatever you ask for:

```python
tc_route_between(layer="Highway", node_layer="CDF Node Layer",
                 x1=-70113300, y1=41295200, x2=-71060000, y2=42360000)
# distance 13632472.0, links 40, start_candidates 2, end_candidates 1, snap_radius 316800
```

Coordinates are in the map's own units, which for lat/long data means 1e-7 degrees
(`-70113300` is -70.1133). Each point is snapped to the nearest node within 5 miles, then
`createNetwork -> ShortestPath -> PathCoords -> AddAnnotation` runs the same way each time. `tc_macro("tc_nodes_probe", ["CDF Node Layer"])` returns the `Lon`/`Lat` of
the first two nodes when you need a valid point to start from.

### Starting a drawing from nothing (v0.9.0, tool removed in 0.27.0)

```python
tc_create_map(name="Boston Test", x=-71060000, y=42360000, width=40000, height=40000)
tc_add_layer(map="Boston Test", layer="Highways", file=r"...\MAHighways.dbd")
tc_zoom_scope(x=-71060000, y=42360000, width=300000, height=300000)
tc_export_image(path="boston_test.png", width=1100, height=760)
```

The shape is `CreateMap(name, {{"Scope", Scope(Coord(x, y), w, h, 0)}})` - interior
nesting and a trailing zero, both required. Coordinates are integers in the map's units
(1e-7 degrees on lat/long). Until v0.9.0 every other arrangement answered `An initial
scope must be specified to create a map.`, which is why the plugin used to insist on
starting from an existing `.map`.


## Matrices (v0.10.0)

`tc_matrix_cell(path, row, column)` reads a single value out of a `.mtx`. The chain behind it
is `OpenMatrix` -> `CreateMatrixCurrency` -> `GetMatrixValue`, and each link has its own type
rule: the currency call wants the opened matrix as argument 1, and the value call wants String
ids rather than positions. Verified on the tutorial file `BASEOD.MTX`, cell `("1","1") =
6712.70751953125`.

`CreateMatrix` still rejects every row-specification shape tried, so historically matrices were created by copying a shipped `.mtx` template. Since v0.31.1, `tc_matrix_create` and `tc_project(action="export_mtx")` default to `CreateMatrixFromView` via the `tc_matrix_from_csv` macro (`OpenTable("CSV")` → `CreateMatrixFromView`), creating brand-new multi-core `.mtx` files with **arbitrary non-contiguous zone IDs** without any template ceiling (verified 4×4 multi-core `[10, 20, 105, 999]` in 18 ms with `0.0` roundtrip diff and 12×12 `144/144` cells). Passing an explicit `template` still uses the legacy copy-and-fill (`tc_matrix_fill`) path.

| `tc_matrix_values` | read a block of cells (rows x columns, both id arrays) |
| `tc_layer_records` | read record values: field list plus one value row per record |
| Data | `tc_export_table` — write a layer's attributes or chosen matrix cells to a UTF-8 CSV (`kind=layer` / `kind=matrix`) |
| `tc_export_shapefile` | write a layer out as `.shp` + `.shx` (measured: no `.dbf`), then report shape count, type and bbox; `rewrite: true` also writes an importable `_rw` set with a `.dbf` |

## Area geometry (v0.21.0)

`GetArea(id)` returns a polygon's rings, so one area record can be read without exporting
anything: `tc_area_draw(map, layer, id, frame=true)` reports the vertex count and draws the
outline for a visual check. Line and point records have no equivalent generic reader on this
build - use `tc_export_shapefile(..., rewrite=true)` for those.

<!-- SSOT:BEGIN readme_coverage_footer -->
`tc_functions()` reports the measured state of every GISDK name the plugin knows
(52 ready / 10 macro-only / 19 blocked / 2 untested / 10 undefined of 93).
<!-- SSOT:END readme_coverage_footer -->
