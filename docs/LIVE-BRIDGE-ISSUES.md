# TransCAD 6.0 COM 实机联调与卡点记录（`import_dbd` / `import_mtx` / `export_mtx`）

- **联调日期**：2026-12-16
- **实机环境**：Windows（用户 `ZZ`，非管理员标准权限） + TransCAD 6.0 Full Build `6030` (`TransCAD.AutomationServer`) + Python `3.11.9` + `pywin32` + `dsh-transcad v0.31.0`
- **联调目标**：驱动本机真实 TransCAD 6.0 COM 验证 `tc_project` 新增的 `.dbd` / `.mtx` 双向桥接（`import_dbd`、`import_mtx`、`export_mtx`）、`export_flows` 与 `tc_plan_run` 端到端闭环，定位并修复真实引擎卡点。

---

## 一、实机联调暴露的 6 个核心卡点（均附现场报错与修复方案）

### 卡点 1：`import_dbd` 调用 `tool_export_shapefile` 参数名错配 + 未挂载图层（已修复）
- **触发路径**：`tc_project(action="import_dbd", dbd="C:\\Users\\ZZ\\TransCAD\\deliver\\civic_2d\\civic_roads.dbd")`
- **实机报错**：`GisdkError: ExportShapefile: required argument 'layer' is missing`
- **根因**：
  1. 初版桥接向 `tool_export_shapefile` 传入了 `{"geo_file": ..., "out": ...}`，但实际契约为 `{"layer": ..., "path": ...}`；
  2. TransCAD 6.0 的 `ExportShapefile` 只能导出**已挂载在打开地图窗口中的图层**，不接受磁盘 `.dbd` 路径直接导出；
  3. 当 `.dbd` 已被当前地图加载时，`AddLayer` 会直接拒收并报 `Duplicate layer.`（实测在打开 `civic_taz_2d.map` 后挂载 `civic_roads.dbd` 触发）。
- **修复方案**（[modeling.py](file:///c:/Users/ZZ/Desktop/插件/dsh-transcad/server/tools/modeling.py)）：
  - 若当前无打开地图（或遇 `Duplicate layer.`），自动打开中立底图（支持显式 `base_map` 参数或自动发现 `NESOUTH.MAP` / `BESTROUT.MAP`），以唯一别名挂载 `.dbd` → `ExportShapefile` 导出几何 → 在 `finally` 中关闭临时底图或 `DropLayer` 清理现场。

### 卡点 2：TransCAD 6.0 `ExportShapefile` 二进制头畸形（`hdr_shape_type=5` 写错为面，记录体内却是 `rec_type=3` 线）+ 丢失 `.dbf` 属性（已修复）
- **触发路径**：在真实 TransCAD 6.0 上对 `Roads.dbd`（17 条）、`civic_roads.dbd`（182 条）、官方教程 `ColumbusRoads.dbd`（9,795 条）执行 `ExportShapefile`
- **实机十六进制取证**（`Roads.shp`）：
  ```text
  hdr_shape_type=5 (Polygon!)   rec1_num=1   rec1_type=3 (PolyLine!)   nparts=1   npts=2
  ```
  - 3 套真实线图层导出的 `.shp` 文件头第 32–35 字节**全部被 TransCAD 6.0 错写成 `5`（Polygon）**，但每条记录体类型都是 `3`（PolyLine）；
  - 且 3 套图层导出后均只有 `.shp` + `.shx`，**完全没有 `.dbf` 属性表**（`attributes_written: false`）。
- **修复方案**（[schema.py](file:///c:/Users/ZZ/Desktop/插件/dsh-transcad/engine/schema.py) + [modeling.py](file:///c:/Users/ZZ/Desktop/插件/dsh-transcad/server/tools/modeling.py)）：
  1. `_load_shapefile_network()` 不再仅凭文件头 `shape_type==5` 拒收，改为逐条校验 `rec_type in (3, 13, 23)`；
  2. `import_dbd` 在导出 `.shp` 之前先走免地图窗口的 `tc_export_table(kind="ffb")`（COM `OpenTable("FFB")` + `ExportView("CSV")`）将同目录 `.bin/.DCB` 全量属性导出为 CSV，再按 1-to-1 行序合并回每条要素，并扩展字段别名识别 `FROMNODE/TONODE/CLASS/LANES/SPEED/CAPACITY/AB_LANES/Capac_E/FFTS/Travel Time/Alpha/Beta`。

### 卡点 3：`import_mtx` 经位置 COM 调 `OpenMatrix` 类型拒收且无法跨调用持句柄（已修复）
- **触发路径**：`tc_project(action="import_mtx", mtx="...\\ASSIGN.MTX")`（不传 `od_zone_ids` 自动探测行列标签）
- **实机报错**：`OpenMatrix: Parameter 2 has wrong type to function OpenMatrix.`；此外 COM 位置调用无法在 Python 侧跨调用持有 TransCAD Matrix 句柄。
- **二次卡点（首次加宏时捕获）**：新建 `tc_matrix_meta` 宏直接传 `Matrix` 给 `GetMatrixRowLabels(m)` 时，TransCAD 弹出调试对话框（被 Dialog Watchdog 拦截）：
  ```text
  Parameter 1 has wrong type to function GetMatrixRowLabels. Expected Matrix Currency, found Matrix.
  ```
- **修复方案**（[tc_lib.rsc](file:///c:/Users/ZZ/Desktop/插件/dsh-transcad/gisdk/tc_lib.rsc) + [modeling.py](file:///c:/Users/ZZ/Desktop/插件/dsh-transcad/server/tools/modeling.py)）：
  - 新增 GISDK 宏 `tc_matrix_meta(path)`：先 `m = OpenMatrix(path, null, null)` → `cores = GetMatrixCoreNames(m)` → `cur = CreateMatrixCurrency(m, null, null, null, null)` → `GetMatrixRowLabels(cur)` / `GetMatrixColumnLabels(cur)`；
  - `import_mtx` 自动调用 `tc_matrix_meta` 读取真实行列 ID 与 core 名称，遇旧宏库自动重编译（`rscc.exe`）。

### 卡点 4：`export_mtx` 调用 `tc_matrix_create` / `tc_matrix_set` 参数契约错配（已修复）
- **触发路径**：`tc_project(action="export_mtx", omx="sample.omx", mtx="exported.mtx")`
- **实机报错**：`GisdkError: tc_matrix_create: give ids, for example ["1","2","3"] - the matrix id grid`
- **根因**：初版桥接误传 `{"path": ..., "rows": ..., "columns": ...}` 且试图给单格工具 `tc_matrix_set` 传 `cells` 列表；实际 `tc_matrix_create` 接收 `{"ids": [...], "out": ..., "values": [...], "template": ...}` 并在一次 `tc_matrix_fill` 宏调用内完成全矩阵写入 + 回读校验。
- **修复方案**（[modeling.py](file:///c:/Users/ZZ/Desktop/插件/dsh-transcad/server/tools/modeling.py)）：
  - 将 `n × n` OMX 矩阵按行优先展平为 `values` 列表，单次调用 `tool_matrix_create` 写入 `.mtx` 并返回 `cells_written` 与 `readback_ok`。

### 卡点 5：`tc_status` 首次调用误报 `com_sta_active: false`（已修复）
- **触发路径**：新会话首次调用 `tc_status({})`
- **实机现象**：返回 `"connected": true`、`build: 6030`，但 `"com_sta_active": false`、`"calls": 0`（因为两字段在 `DRIVER.call("GetProgram")` 触发 STA 线程懒启动之前读取）。
- **修复方案**（[session.py](file:///c:/Users/ZZ/Desktop/插件/dsh-transcad/server/tools/session.py)）：在 `GetProgram` 成功后刷新 `out["com_sta_active"]` 与 `out["calls"]`。

### 卡点 6：首轮残留的 3 项边界（已于 2026-12-17 二轮修复并全部实机验证通过）

1. **小数值局部平面坐标误判为经纬度（已修复）**
   - **现象**：`C:\Users\ZZ\TransCAD\Roads.dbd` 顶点范围为 `(0..3.4, 0..2.9)`（局部 km 坐标，绝对值 `< 180 / < 90`），而 `.bin` 含真实字段 `LENGTH=1100.0`（米）；初版 `_polyline_length_m` 忽略了 `LENGTH` 并用 Haversine 错算为 `122,314.4 m`。
   - **修复**（[schema.py](file:///c:/Users/ZZ/Desktop/插件/dsh-transcad/engine/schema.py) + [modeling.py](file:///c:/Users/ZZ/Desktop/插件/dsh-transcad/server/tools/modeling.py)）：新增 `_resolve_link_length_m()` 与 `coord_mode` / `length_unit` 参数，优先采信 `LENGTH_M` / `LEN_KM` 并自动比对 `LENGTH`、Haversine 与平面欧氏距离；识别出局部平面坐标后直接采信真实米制长度。
   - **实机复测**：`Roads.dbd` 3 条主干路导入后 `length_sources=["local_planar_attr_m"]`，`length_m` 精确为 **`1100.0 m / 1100.0 m / 1200.0 m`**。

2. **多 Core `.mtx` 仅能读首个 Core（已修复）**
   - **现象**：`tc_matrix_rows` 写死 `CreateMatrixCurrency(m, null, ...)`，无法指定读取 `OD_PROBE6.MTX` 中的 `HBNW` / `NHB` core。
   - **修复**（[tc_lib.rsc](file:///c:/Users/ZZ/Desktop/插件/dsh-transcad/gisdk/tc_lib.rsc) + [matrix.py](file:///c:/Users/ZZ/Desktop/插件/dsh-transcad/server/tools/matrix.py) + [modeling.py](file:///c:/Users/ZZ/Desktop/插件/dsh-transcad/server/tools/modeling.py)）：新增 GISDK 宏 `tc_matrix_rows_core(path, core, rows, cols)`，并在 `tc_matrix_values`、`tc_export_table(kind="matrix")`、`tc_project(action="import_mtx")` 中增加 `core` 参数，支持指定单 core 或传 `core="all"` 一次性导入全部 core 到同一 `.omx`。
   - **实机复测**：`OD_PROBE6.MTX` 单独读取 `HBNW`（`total=208988.0`）与 `core="all"` 一次性导入全部 3 个 core（`HBW=111665.0`, `HBNW=208988.0`, `NHB=188065.0`）零弹窗全绿。

3. **`export_mtx` / `tc_matrix_create` 受限于 `ASSIGN.MTX` 模板 `1..8` 区号上限（已彻底突破）**
   - **现象**：历史方案靠复制 `ASSIGN.MTX` 模板填充，导致导出区号超出 `1..8` 即失败。
   - **突破方案**（[tc_lib.rsc](file:///c:/Users/ZZ/Desktop/插件/dsh-transcad/gisdk/tc_lib.rsc) + [matrix.py](file:///c:/Users/ZZ/Desktop/插件/dsh-transcad/server/tools/matrix.py) + [modeling.py](file:///c:/Users/ZZ/Desktop/插件/dsh-transcad/server/tools/modeling.py)）：
     - 经 `tc_signature` 探明 TransCAD 6.0 Build 6030 原生支持 6 参 `CreateMatrixFromView`；
     - 新增 GISDK 宏 `tc_matrix_from_csv(csv_path, mtx_path, core_fields)`（`OpenTable("CSV")` → `CreateMatrixFromView` → `CloseView`），**彻底摆脱模板限制**，支持凭空创建**任意非连续区号集合 + 多 Core** 的全新 `.mtx`；同时保留显式传 `template` 时的兼容分支。
   - **实机复测**：
     - 4×4 双 Core（`Car` / `Truck`）+ 任意非连续区号 **`[10, 20, 105, 999]`**：`export_mtx(core="all")` 耗时 `18 ms` 凭空建出新 `.mtx`（`method="CreateMatrixFromView"`, `readback_ok=true`），再 `import_mtx(core="all")` 回读后 **`diff_Car = 0.0`、`diff_Truck = 0.0`、`lookup = [10, 20, 105, 999]`**；
     - `tc_matrix_create` 动态生成 12×12 矩阵（超出 8 区 `ASSIGN.MTX`）：`cells_written=144`, `readback_ok=true`。

---

## 二、修复后实机联调通过矩阵（TransCAD 6.0 Build 6030 实测证据）

| 测试项 | 真实输入文件 | 耗时 | 实测关键结果 | 结论 |
| --- | --- | --- | --- | --- |
| 1. `import_dbd`（龙岗路网 + 局部坐标修复） | `C:\Users\ZZ\TransCAD\Roads.dbd` | `227.7 ms` | `nodes=12, links=17`, 13 列 FFB 属性全量合并，`length_m=1100.0/1100.0/1200.0`（`local_planar_attr_m`）, `topology_ok=true` | **PASS** |
| 2. `import_dbd`（深圳 CBD） | `C:\Users\ZZ\TransCAD\deliver\civic_2d\civic_roads.dbd` | `121.1 ms` | `nodes=364, links=182`, FFB 属性合并成功, `topology_ok=true` | **PASS** |
| 3. `import_dbd`（万级官方路网） | `...\Tutorial\ColumbusRoads.dbd` | `2591.9 ms` | `nodes=6712, links=9780`（自动过滤 15 条自环）, 38 列 FFB 属性全量合并, `topology_ok=true` | **PASS** |
| 4a. `import_mtx`（零参自动探测） | `...\Tutorial\ASSIGN.MTX` | — | `tc_matrix_meta` 自动识别 `8×8`, core=`["LENGTH"]`, `nonzero=58`, `total=104.8129` | **PASS** |
| 4b. `import_mtx`（指定 Core & `core="all"`） | `C:\Users\ZZ\TransCAD\mtx\OD_PROBE6.MTX` | — | 单读 `HBNW=208988.0`；`core="all"` 一次全量导入 `["HBW","HBNW","NHB"]`（`111665 / 208988 / 188065`） | **PASS** |
| 5. `export_mtx` ↔ `import_mtx` 任意区号多 Core 往返 | `[10,20,105,999]` × `["Car","Truck"]` OMX | `18 ms` | `CreateMatrixFromView` 无模板动态建 `.mtx`，`readback_ok=true`，回读 **`diff_Car=0.0, diff_Truck=0.0`** | **PASS** |
| 6. `tc_matrix_create` 突破 8 区上限 | 12×12 矩阵（ID `1..12`） | — | `method="CreateMatrixFromView"`, `cells_written=144`, `readback_ok=true` | **PASS** |
| 7. `tc_plan_run` 端到端闭环 | `Roads.dbd` + 回读 OMX | `123 ms`（99+13+11） | `s1_import_dbd(tc_project)` → `s2_assign(project, bfw, directional_bpr=True, total_flow=883.0)` → `s3_export_flows(17 links CSV+GeoJSON)` 全绿 | **PASS** |
| 8. `tc_status` STA 状态探针 | 实时 COM 连接 | — | `connected=true, com_sta_thread=true, com_sta_active=true, build=6030` | **PASS** |

---

## 三、2026-12-17 全功能实机任务驱动联调与新发现卡点（`dsh-transcad v0.31.1`）

- **实机环境**：Windows（用户 `ZZ`, `elevated=false`） + TransCAD 6.0 Full Build `6030` (`TransCAD.AutomationServer`) + Python `3.11.9` (`pywin32`, `pillow`, `numpy`, `scipy`)
- **联调范围**：覆盖安全默认（`safe_mode` / `strict_workdir`）、4 工具搜索发现模式、54 工具会话/宏编译、地图/图层/像素差分/文字叠加/GUI 截图与弹窗看门狗、路网与逆时针面导入/重命名/导出重写/区域绘制/最短路径、`FFB` 表导出与动态多 Core 矩阵、`tc_project` 双向桥接与四阶段/BFW/异步 DTA/Select-Link、`tc_plan_run` 断点续跑缓存、地理配准/光栅追踪及 `dsh-transcad deliver` 三态交付门禁，共计 **6 大组 62 项实机检查**，外加 `doctor` 与 `server/selftest.py`。

### 新发现并修复的实机卡点（2 项）

#### 卡点 7（`AR-07`）：`server/selftest.py` 在默认安全沙箱与真实本机路径下失效且假绿返回 `exit 0`（已修复）
- **触发路径**：`python -X utf8 server/selftest.py`
- **实机现象**：
  1. 硬编码不存在的 `../_sandbox/transcad-data/DISPLAY.MAP`，并硬编码 `"map": "U.S. Counties"`（未用 `$map`）；
  2. 在 P0-B 默认启用 `strict_workdir=True` 后触发 `SANDBOX_VIOLATION` 且在仓库根 `.transcad-runs/` 写下脏 journal；
  3. 即便 `plan isError: True`，进程仍返回退出码 `0`。
- **修复方案**（[selftest.py](file:///c:/Users/ZZ/Desktop/插件/dsh-transcad/server/selftest.py)）：
  - 自动发现本机真实 `.map`（支持 `TRANSCAD_SELFTEST_MAP` 覆盖，默认优先 `NESOUTH.MAP` / `BESTROUT.MAP`）；
  - 为自检创建隔离临时 `TRANSCAD_WORKDIR` 并将底图目录写入 `TRANSCAD_ALLOWED_READ_DIRS`；
  - 改用 `"map": "$map"` 并在末尾执行 `close_all_maps` 清理窗口、`finally` 清理临时目录；
  - 任意步骤或自检失败严格 `return 1`。
- **实机复测**：`python -X utf8 server/selftest.py` 返回 **`exit 0`**，`NESOUTH.MAP` 5 步（`search/units/open/render/close`）全绿（`render` 经 `file_exists` / `min_colors` / `non_blank_ratio` / `min_size` 校验通过）。

#### 卡点 8（`AR-08`）：删除临时 `WORKDIR\_trcad_ui\tclib*.dbd` 永久毒化常驻 `tcw.exe` 句柄表，导致此后任意 `ImportShapefile` 报 `is already in use`（已彻底根治）
- **触发路径**：首轮 62 项实机验证全绿后清理临时工作目录（`shutil.rmtree(workdir)`），在不重启 `tcw.exe` 的情况下立即执行第二轮验证或任意新路径的 `ImportShapefile`。
- **实机报错**（即使目标 `.dbd` 为全新不存在路径、且 `GetMapNames()` / `GetViewNames()` / `GetLayerNames()` 均返回 `None`）：
  ```text
  GisdkError: ImportShapefile: File C:\Users\ZZ\AppData\Local\Temp\...\live_net_Arterial.dbd is already in use.
  ```
- **现场二分取证（定位到单个目录）**：
  - 逐项排查 `open_map` / `add_layer` / `close_all_maps` / `export_ffb` / `matrix_create` / `import_dbd` / `save_map` / `rename_layer` / `export_shp` / `route_between` / `draw_features` / `area_draw` / `export_mtx` / `import_mtx` 均正常（`import_ok=True`）；
  - 拆分临时目录删除阶段后实测精确复现：
    - 删除 `_dbd_bridge` → `import_ok=True`
    - 删除 `.mtx` / `.omx` / `.sqlite` → `import_ok=True`
    - **删除 `_trcad_ui`（正在被 `tcw.exe` 缓存的 `tclib*.dbd`）** → **`import_ok=False`（立即永久报错 `File <brand-new>.dbd is already in use.`，直至重启 `tcw.exe`）**！
- **关联次生缺陷**：
  1. `server/tools/plan.py` 原先不仅将 `UI_DIR` 放进易被清理的 `WORKDIR\_trcad_ui`，还在 `tool_macro_build` 中删除旧 `tclib*.dbd`，且因默认路径 `tc_lib.dbd` 与编译名 `tclib<ts>.dbd` 不一致导致每次新进程均重复编译；
  2. `server/tools/map_layers.py`（1035/1105 行）与 `server/tools/matrix.py`（614 行）通过值导入 `from server.tools.plan import UI_DB`，重编译后拿到仍是过期路径。
- **修复方案**（[plan.py](file:///c:/Users/ZZ/Desktop/插件/dsh-transcad/server/tools/plan.py) + [map_layers.py](file:///c:/Users/ZZ/Desktop/插件/dsh-transcad/server/tools/map_layers.py) + [matrix.py](file:///c:/Users/ZZ/Desktop/插件/dsh-transcad/server/tools/matrix.py) + [modeling.py](file:///c:/Users/ZZ/Desktop/插件/dsh-transcad/server/tools/modeling.py)）：
  1. 新增 `_ui_cache_dir()`，将编译后的 GISDK UI 数据库迁至独立于 `WORKDIR` 的持久化缓存目录（Windows 默认 `%LOCALAPPDATA%\dsh-transcad\ui_cache`，POSIX 默认 `$XDG_CACHE_HOME/dsh-transcad/ui_cache`，支持 `TRANSCAD_UI_CACHE_DIR` 覆盖）；
  2. 以 `gisdk/tc_lib.rsc` 内容 SHA-256 前 8 位命名（如 `tclibf04c8ca6.dbd`），跨进程/跨工作目录零编译复用，绝不在 `tcw.exe` 存活期间删除旧 `.dbd`；
  3. 新增 `rebuild_macro_db()` 供 `"couldn't find macro"` 自动重试路径使用，彻底消除各工具模块对 `UI_DB` 的过期值导入；
  4. 新增单测 `test_ar08_ui_cache_persists_outside_workdir_and_reuses_content_hash`（[test_com_bridge_mock.py](file:///c:/Users/ZZ/Desktop/插件/dsh-transcad/test/test_com_bridge_mock.py)）。

### 全功能实机验收结果（同一 `tcw.exe` 进程连续不重启 4 步一气呵成，总耗时 34s，全部 `exit 0`）

| 验收批次 | 检查项数 | 关键实测证据 | 结论 |
| --- | --- | --- | --- |
| `node bin/dsh-transcad.mjs doctor` | CLI 诊断 | `TransCAD 6.0`, `TransCAD.AutomationServer`, `user=ZZ elevated=false`, `54 tools`, `25` 项已验 GISDK | **PASS (`exit 0`)** |
| `python -X utf8 server/selftest.py` | 5 步自检 | `NESOUTH.MAP` 5/5 步全绿（`render 104ms`），随后删除临时 `WORKDIR` | **PASS (`exit 0`)** |
| 6 组全功能实机联调 **Run 1** | **62 / 62** | 覆盖 G1 安全与搜索发现(17) / G2 地图渲染与像素差分(17) / G3 几何绘制与路径(7) / G4 FFB 与动态矩阵(5) / G5 双向桥接与建模引擎(11) / G6 计划续跑、地理辅助与 `deliver` 门禁(5)；随后 `shutil.rmtree(workdir)` | **PASS (`exit 0`)** |
| 6 组全功能实机联调 **Run 2**（不重启 `tcw.exe`） | **62 / 62** | 复用持久化 `ui_cache\tclibf04c8ca6.dbd`，`dismissed_total=0`，`tc_draw_network`/`tc_draw_features`（逆时针面自动转顺时针）/ `tc_area_draw` / `tc_route_between`（22 路段 95.30 mi）/ `export_mtx↔import_mtx`（`[10,20,105,999]`×`[Car,Truck]`, `diff=0.0`）/ `tc_plan_run`（5/5 SHA-256 缓存命中）/ `deliver`（`exit 0`）全部一次全绿 | **PASS (`exit 0`)** |

---

## 四、2026-12-18 历史包袱实机证伪、清理实施与新增卡点记录（`54 → 53` 工具，`67 → 21` 宏）

### 1. 清理前本机进程检查与实机证伪证据（TransCAD 6.0 Build 6030）
- **遗留进程核查**：`Get-Process tcw` 返回空，确认本机无残留僵尸 `tcw.exe` 进程；持久化缓存目录 `%LOCALAPPDATA%\dsh-transcad\ui_cache` 仅保留一套有效文件。
- **实机证伪 1（`tc_run_macro` 实机彻底不可用且破坏 STA 亲和）**：
  - `tc_macro("tc_ping")`：`ok=true, result="pong", seconds=0.005`；
  - `tc_run_macro("tc_ping")` 与 `tc_run_macro("tc_ping", resource=ui_db)` 均直接返回 `ok=false, kind="engine_error", message="TransCAD.AutomationServer.RunMacro"`，且内部通过 `DRIVER.connect()` 把 STA 线程的 COM 对象拉回主线程直接调用，确认可彻底下线。
- **实机证伪 2（`scripts/relocate_shp.py` 存在前提已被消灭）**：
  - 对局部平面坐标 `C:\Users\ZZ\TransCAD\Roads.dbd`（bbox `0..3.4 × 0..2.9`）不做任何坐标平移，直接 `AddLayer + tc_frame_layer + tc_export_image`：`add_ok=true, records=17, rendering="ok", frame_ok=true, export_ok=true, colors=106`；直接 `tc_project(action="import_dbd")`：`ok=true, links=17, length_sources=["local_planar_attr_m"], topology_ok=true`。
- **实机证伪 3（67 宏编译日志中 16 条 Warning 100% 来自死探针宏）**：
  - 清理前 `tclibf04c8ca6.log` 含 16 条 `Warning:`，全部位于零运行时调用的历史盲探宏 `tc_matrix_scan`（450–461 行）与 `tc_matrix_scan2`（615–617 行）。

### 2. 三阶段清理内容与清理过程中发现的卡点（2 项）
- **清理实施**：
  1. 修复 [matrix.py](file:///c:/Users/ZZ/Desktop/插件/dsh-transcad/server/tools/matrix.py#L24) 静态 `WORKDIR` → `get_workdir()`；下线 `tc_run_macro`（`54 → 53` 工具，同步移除 `RAW_EXEC_TOOLS` / `server.py` re-export）；清理 `server/` 零引用死导入与 `v0.27` 遗留死常量 `QUERY_DIALECTS`、`ANALYSIS`、`MAKE_TAZ`；补齐 [lib/index.js](file:///c:/Users/ZZ/Desktop/插件/dsh-transcad/lib/index.js#L124) 漏检 `numpy` 的探针漂移；
  2. 将 [tc_lib.rsc](file:///c:/Users/ZZ/Desktop/插件/dsh-transcad/gisdk/tc_lib.rsc) 从 67 宏（931 行 / 29.5 KB）精简为 21 个有效宏（331 行 / 11.3 KB，删 46 个零调用探针宏），实机 `rscc.exe` 编译首次实现 **`exit_code=0`、0 条 Warning、`Compilation successful.`**，并触发 `AR-08` 内容寻址缓存自动编出隔离新库 `tcliba27c87e8.dbd`（热切换零重启）；删除 `scripts/relocate_shp.py`、`scripts/render_overlay.py`、`scripts/merge_strokes.py`、`scripts/_staging.py`，`scripts/make_routes.py` 改直导 `engine.staging` 并简化 `_coord_factor`；
  3. 将 9 份冻结历史研发日志归档至 [docs/archive/](file:///c:/Users/ZZ/Desktop/插件/dsh-transcad/docs/archive/README.md) 并更新全仓链接；将全部 5 个 `examples/*.json` 中的 `_sandbox` 与个人本机绝对路径改写为相对 `WORKDIR` 路径。

#### 卡点 9（`AR-09`）：`scripts/sync_metadata.py` 静态黑名单正则误杀合法精简后的新工具数 `53`（已修复）
- **触发路径**：下线 `tc_run_macro`（`54 → 53` 工具）后运行 `python scripts/sync_metadata.py --write` → `--check`
- **报错**：`STALE_DOC_TOKEN: README.md matched /\b53\s+`?tc_\*`?\s+tools\b/ (stale tool count '53 tc_* tools')`
- **根因**：P0-C 时期将 `53 tc_* tools` 与 `64 个编译宏` 写死为静态黑名单，导致工具面合法收敛回 `53` 时校验器与自身生成器冲突。
- **修复**（[sync_metadata.py](file:///c:/Users/ZZ/Desktop/插件/dsh-transcad/scripts/sync_metadata.py)）：改为基于实时 `ssot["mcp"]["full_tools"]` 与 `ssot["macros"]["count"]` 的动态数字一致性比对（凡文档声明数字不等于当前真源即报错），同时在动态检查下当场揪出 `README.md` 锚点外 3 处漏改的 `54` 并一并修正。

#### 卡点 10（`AR-10`）：`server/selftest.py` 硬编码工具数 `54` 导致精简后自检失败（已修复）
- **触发路径**：下线 `tc_run_macro` 后实机运行 `python -X utf8 server/selftest.py`
- **报错**：`FAIL: expected 54 tools, got 53`（尽管 5/5 渲染步骤全部通过）
- **修复**（[selftest.py](file:///c:/Users/ZZ/Desktop/插件/dsh-transcad/server/selftest.py) + 3 处单测断言）：同步更新为 `53`，并新增单测断言 `tc_run_macro` 已不在注册表且 `matrix._matrix_templates()` 动态跟随 `TRANSCAD_WORKDIR`。

### 3. 清理后终极全量回归证据（2026-12-18，全部 `exit 0`）
- **实机连续不重启验证**（同一 `tcw.exe` Build 6030，总耗时 25s）：
  - `node bin/dsh-transcad.mjs doctor`：`exit 0`（`53 tools`, `TransCAD.AutomationServer`）
  - `python -X utf8 server/selftest.py`：`exit 0`（`53 tools`, `NESOUTH.MAP` 5/5 步全绿）
  - 6 组全功能实机联调 **Run 1 + Run 2 连续双轮**：**62/62 PASSED × 2**（`dismissed_total=0`，`tc_macro_build` 1.1ms 命中持久化 `tcliba27c87e8.dbd`，`tc_ping` 3ms）
- **离线 + SSOT + 打包门禁**（总耗时 44s，`exit 0`）：
  - `node --check`（4 文件）+ `py_compile`（全部 `.py`）：`exit 0`
  - `python scripts/sync_metadata.py --check`：`exit 0`（`tools=53 (48707B -> 2587B, -94.7%), macros=21, gisdk=93`）
  - `python -m unittest discover -s test -p "test_*.py" -v`：**38/38 passed**
  - `node --test`（全部 6 个套件）：**22/22 passed**（24.79s）
  - `node test/serve-handshake.mjs full` / `search`：`53 tool(s), 48707 bytes` / `4 tool(s), 2587 bytes`
  - `npm pack --dry-run`：**`68 files, 285.0 kB`**（较清理前减少 4 个冗余脚本 / 9.6 kB，`exit 0`）

---

## 五、2026-12-18 连续 10 轮全流程实机压测（交通小区绘制 → 质心与连接杆构建 → TransCAD 三层叠图渲染 → 交通分配）

- **压测方式**：复用单个 MCP Server 与单个常驻本机 `tcw.exe` Build 6030 进程（**全程 10 轮不重启**），每轮覆盖完整闭环：`tc_make_taz` 生成小区/质心/连接杆 → 真实 TransCAD COM `tc_open_map` + 3 次 `tc_import_shapefile`（面/点/线）+ 3 次 `tc_add_layer` + 严格 Z/C/K 1-to-1 记录数对拍 + `tc_frame_layer` + `tc_export_image` + `tc_verify_image` + `tc_save_map` + `tc_close_all_maps` → 交通分配（覆盖 BFW / CFW / FW / UE / Fratar / 四阶段反馈 / 异步 DTA / 原生 `.mtx` 往返 / `tc_plan_run` 14 步编排与续跑）→ `tc_dialogs` 弹窗看门狗检查。

### 1. 10 轮压测新暴露并根治的 2 个实机卡点

#### 卡点 11（`AR-11`）：零长度退化连接杆被 TransCAD 6.0 `ImportShapefile` 静默丢弃（40→31、12→8）（已修复）
- **触发路径**：R02 / R06（深圳 CBD `03_shenzhen_cbd_hierarchy`，`tc_make_taz` 生成 40 条连接杆）与 R07（6 个定制 CCW 小区，12 条连接杆）将 `*_connectors.shp` 经 `ImportShapefile` 导入真实 TransCAD 6.0。
- **实机现象**：`AddLayer` 虽报 `ok=true, rendering="ok"`，但 `GetRecordCount` 实测 R02/R06 仅剩 **31 条**（丢失 9 条），R07 仅剩 **8 条**（丢失 4 条）。
- **根因取证**：当小区内部支路恰好经过小区质心（如 CBD `zone_id=2` 与 `R028`：`from=[114.23625, 22.706], to=[114.23625, 22.706], len_km=0.0`）时，写入 `*_connectors.shp` 的是一条首尾重合的零长度退化线段（实测 CBD 恰好 9 条 `zero_len`，`40 - 9 = 31`）；**TransCAD 6.0 `ImportShapefile` 会静默丢弃所有零长度退化线**。
- **修复方案**（[engine/taz.py](file:///c:/Users/ZZ/Desktop/插件/dsh-transcad/engine/taz.py) `emit_taz_bundle`）：写入 `*_connectors.shp` 时，若线段平面跨度 `< 2.5e-5` 度（约 `2.8 m`），沿其挂接目标路段的切线方向将 `.shp` 几何终点做 `2.5e-5` 度最小非退化微移（保持逻辑拓扑与 `len_km` 不变，并在 `connector_stats["degenerate_nudged_count"]` 计数）；新增回归单测 `test_ar11_and_ar12_taz_non_degenerate_connectors_and_gapped_roads_snapping`。
- **实机复测**：R02/R06 连接杆导入计数由 `31` 恢复至 **`40 / 40`**，R07 由 `8` 恢复至 **`12 / 12`**，全 10 轮 Z/C/K 1-to-1 零丢失。

#### 卡点 12（`AR-12`）：真实光栅矢量化 `.dbd` 路网存在 `1–15 m` 端点微缝，导致 `tc_make_taz(from_roads=...)` 无法闭合构面（已修复）
- **触发路径**：R09 先经真实 TransCAD `tc_project(action="import_dbd")` 提取 `C:\Users\ZZ\TransCAD\deliver\civic_2d\civic_roads.dbd`（182 条真实道路），再直接送入 `tc_make_taz(from_roads=...)` 切分小区。
- **实机报错**：`generator_failed: no enclosed blocks in ... - the network needs at least one closed loop`。
- **现场几何取证**：`civic_roads.dbd` 共 182 条路段、364 个端点，最近端点距离分布为 `min=1.03 m, p25=1.59 m, median=5.47 m, p75=14.46 m`（`<= 1 m: 0` 个，`<= 15 m: 280` 个）；而 `engine/taz.py` 原 `_faces_from_segments` 仅按 `round(coord, 8)`（`1.1 mm`）精确匹配节点，未做路口缝隙吸附。
- **修复方案**（[engine/taz.py](file:///c:/Users/ZZ/Desktop/插件/dsh-transcad/engine/taz.py) `faces_from_roads` + `_snap_roads_segments`）：
  - 保持默认精确平面构面优先（所有干净拓扑路网 100% 零改动、零性能损耗）；
  - 当精确构面为空时，自动按 `15.0 m → 30.0 m` 执行端点簇合并 + 悬垂 T 字端点投影吸附重试，并在小区记录标注 `_auto_snapped_m`。
- **实机复测**：`civic_roads.dbd` 自动在 `15.0 m` 吸附闭合出 **22 个小区 + 22 个质心 + 44 条连接杆**，并完整通过 TransCAD 导入（`Z:22, C:22, K:44`）、出图（185 色）与异步 DTA 配流。

### 2. 修复后 10 轮连续实机压测成绩表（总耗时 `11.43 s`，`273` 次真实 COM 调用，`0` 重连，`0` 弹窗）

| 轮次 | 场景与功能组合 | 耗时 | 生成 TAZ / 连接杆 | TransCAD `.dbd` 实测导入 (`Z / C / K`) | 实机渲染 | 交通分配与产物流转 | 弹窗 | 结论 |
| --- | --- | ---: | --- | --- | --- | --- | ---: | --- |
| **R01** | `4×4` 网格小区 + BFW UE + V/C 专题图 | `1390.8 ms` | `16z / 32c` | `16 / 16 / 32` | `1493 色` | `bfw flow=3840.0, rg=0.000941, conv=True` | 0 | **PASS** |
| **R02** | 深圳 CBD 分级切区（`profile+scorer`）+ BFW + `OMX↔.MTX` | `914.5 ms` | `22z / 40c` | `22 / 22 / 40` | `135 色` | `bfw flow=41634.8, rg=0.000663, mtx_zones=13` | 0 | **PASS** |
| **R03** | 河道阻隔凹面切区 + `tc_area_draw` 验环 + CFW | `560.6 ms` | `6z / 12c` | `6 / 6 / 12` | `110 色` | `cfw flow=25109.6, rg=0.000961, conv=True` | 0 | **PASS** |
| **R04** | 新城外部小区 + 交互 `merge`（10→9 区）+ FW | `575.1 ms` | `9z / 14c` | `9 / 9 / 14` | `107 色` | `fw flow=4160.0, rg=5e-05` | 0 | **PASS** |
| **R05** | Sioux Falls 切区 + 四阶段反馈 + 原生 `.MTX` 导出 | `617.4 ms` | `15z / 30c` | `15 / 15 / 30` | `179 色` | `4step fb=1, rg=0.0, mtx_z=15` | 0 | **PASS** |
| **R06** | POI 权重拉偏质心 + Fratar OD 平衡 + BFW | `866.1 ms` | `22z / 40c` | `22 / 22 / 40` | `130 色` | `fratar(3 it)+bfw flow=41925.5, rg=0.000756` | 0 | **PASS** |
| **R07** | 自定义逆时针（CCW）GeoJSON 面 + `tc_area_draw` + UE | `858.6 ms` | `6z / 12c` | `6 / 6 / 12` | `1609 色` | `ue flow=5100.0, rg=0.000381` | 0 | **PASS** |
| **R08** | 真实局部坐标 `Roads.dbd` 反向提取 → 切区 → BFW + `export_flows` | `669.1 ms` | `4z / 4c` | `4 / 4 / 4` | `105 色` | `17L→4z→bfw flow=3000.0, flows_csv=True` | 0 | **PASS** |
| **R09** | 真实光栅路网 `civic_roads.dbd`（182L）自动吸附切区 → 异步 DTA | `1472.7 ms` | `22z / 44c` | `22 / 22 / 44` | `185 色` | `182L→22z→async DTA completed` | 0 | **PASS** |
| **R10** | `tc_plan_run` 14 步端到端全链路编排 + 14/14 缓存续跑 | `1251.2 ms` | `22z / 40c` | `22 / 22 / 40` | `PNG ok` | `plan 14/14 + resume 14/14, flow=41634.8` | 0 | **PASS** |

- **离线零回归验证**（41s，全部 `exit 0`）：`python scripts/sync_metadata.py --check`（`tools=53, macros=21, gisdk=93`）+ Python 单元测试 **39/39 passed** + Node 测试套件 **22/22 passed**（含规划师 4 项单调回归门禁）。

---

## 六、2026-12-18 工程级深度 10 轮基准压测与国际标杆对标卡点（`AR-13` ~ `AR-17`）

在完成 10 轮连续稳定性压测后，参照 FHWA《Travel Model Validation and Reasonableness Checking Manual》、英国 DMRB、SCAG/SANDAG/CTPS TDM23 等区域 TransCAD 模型工程标准，针对本项目执行了 **10 轮深度工程能力与精度基准测试（D01–D10）**（同一常驻 `tcw.exe` 6.0 Build 6030 进程，累计 `167` 次真实 COM 调用、`0` 重连、`0` 弹窗，总耗时 `17.85 s`，另补充 D07 潮汐方向解耦单测核验）。本轮压测聚焦**求解精度、三层误差分解（求解器 vs 连接杆 vs 切区映射）、大规模拓扑连通性、潮汐/多车种边界与出图规范**，新暴露 5 项高价值工程卡点（`AR-13` ~ `AR-17`，当前记档待排期实施）。

### 1. 深度 10 轮实机基准成绩表（D01–D10）

| 轮次 | 测试维度与数据集 | 耗时 | 实测关键指标（全部来自实跑输出） | 弹窗 | 判定 |
| --- | --- | ---: | --- | ---: | --- |
| **D01** | Sioux Falls 严收敛（`rel_gap=1e-5`）BFW vs CFW vs FW + 24×24 `.MTX` | `1659.7 ms` | `BFW`: `213 it`, `157.1 ms`, `rg=1e-5`, `beck_rel_err=4.5e-7`, **`GEH<5=100.0%`**, **`%RMSE=0.05%`**, **`R²=1.00000`**；`CFW`: `250 it`, `rg=1.16e-4`（未收敛）；`FW`: `250 it`, `rg=4.91e-4`（未收敛）；原生 `.MTX` 往返 `max_diff=0.0`（`48.8 ms`） | 0 | **PASS** |
| **D02** | Anaheim 914 弧段 FHWA 校核 + 实机 914 路段导入 + 38×38 `.MTX` | `1213.6 ms` | `first_thru_node=39`: `8 it`, `85.4 ms`, `rg=8.2e-5`, **`GEH<5=95.08%`**, `GEH<10=99.45%`, `mean_GEH=0.85`, **`%RMSE=3.02%`**, **`R²=0.99944`**, `vol_ratio=1.0006`；未设 `first_thru_node`（**`AR-13`**）暴跌至 `R²=0.67969, %RMSE=72.15%, GEH<5=29.10%`；实机导入 `914/914` 路段（`655.8 ms`, `283 色`）；38×38 `.MTX` `43.2 ms` | 0 | **PASS** |
| **D03** | 官方真实路网 `ColumbusRoads.dbd`（9,780 路段）实机提取 + BFW 规模压测 | `6885.8 ms` | `import_dbd`: `2699.8 ms`（`6,712` 节点全连通, `9,780` 路段, `38` FFB 列）；20×20 OD BFW `80 it` 耗时 `4163.0 ms`, `total_flow=623,525.88`, `max_vc=2.7557`, 止步 `rg=0.001191`（`conv=False`）；同轮复现 **`AR-14`** 静默零需求陷阱 | 0 | **PASS**（揭露规模迭代预算不足） |
| **D04** | 深圳 CBD 三层误差分解（参考区+参考杆 vs 参考区+自动杆 vs 自动切区） | `1063.1 ms` | ① 参考区+参考杆：`R²=0.93976, %RMSE=15.39%, GEH<5=83.33%`；② 参考区+自动杆（**`AR-16`**）：**`R²=0.0989, %RMSE=59.53%, GEH<5=43.59%`**；③ 自动切区 22 区直配 13 区 OD（**`AR-15`**）：**`R²=-1.75211, %RMSE=104.04%, GEH<5=15.38%`**；实机挂载 `22z/22c/40k` 全通过 | 0 | **PASS**（定位精度主杀手） |
| **D05** | 河道阻隔跨河核查线（Screenline）与 FHWA 指标检验 | `580.3 ms` | 跨河 3 桥（`R021, R022, R023`）核查线流量：**参考杆与自动杆误差均为 `0.0%`（`9010.0 / 9010.0`）**，阻隔屏障生效；路段级：参考杆 `R²=0.9657, %RMSE=20.91%, GEH<5=60.87%` vs 自动杆 `R²=0.05649, %RMSE=109.69%, GEH<5=34.78%` | 0 | **PASS** |
| **D06** | 新城参考精度 + 交互 `merge`（10→9 区）实机像素差分 | `927.3 ms` | 参考杆 `R²=0.98178, %RMSE=35.75%, GEH<5=86.36%, vol_ratio=1.0000` vs 自动杆 **`R²=-1.79428, %RMSE=442.77%, vol_ratio=3.0352`**；合并前后 TransCAD 实机出图差分 `599` 像素变化 | 0 | **PASS** |
| **D07** | 潮汐方向解耦 BPR + 3-Core 非连续 ID 原生 `.MTX` 往返 | `70.0 ms` + 核验 | 3-Core（`AM_Car`/`AM_Truck`/`PM_Car`）6×6 `[101,102,205,310,450,999]` `.MTX` 往返 `max_diff=0.0`；补验方向 BPR 解耦：早高峰 `1→2=3000, 2→1=600` 时，`directional_bpr=True` 出城 `CORR_MAIN flow_ba=600.0`（`0` 误绕行，`vc_ab=2.13 / vc_ba=0.80`），而 `directional_bpr=False` 出城被误挤偏 `243.14 pcu/h`（`40.5%` 假绕行）；同期确认引擎暂缺同步多车种（Multi-Class VoT + 禁行集）分配 | 0 | **PASS**（初跑脚本键未带 `('node', id)` 已复验） |
| **D08** | 四阶段重力模型 + MSA 反馈闭环 + 原生 `.MTX` 落盘 | `469.3 ms` | `feedback_iters=3`, 分配 `rg=0.000257`, 原生 `.MTX` 输出 `22×22` | 0 | **PASS** |
| **D09** | `civic_roads.dbd` 拓扑诊断 + 4 时段过饱和 DTA + Select-Link | `873.2 ms` | **`AR-17`**：`import_dbd` 后 `civic_roads.dbd`（182 路段）分裂为 **182 个孤立连通分量（最大仅 2 节点 / 共 364 节点）**，未执行吸附无法直接配流；Sioux Falls 4 时段过饱和 DTA（`[0.7,1.35,1.15,0.8]`）捕获 `25` 处动态瓶颈，`SF_15_10` Select-Link = `23,141.27` | 0 | **PASS**（揭露 `import_dbd` 拓扑断链） |
| **D10** | 生产级交付包 + `deliver` 强门禁 + 制图规范审计 | `1852.9 ms` | `dsh-transcad deliver --require map,png,shp,csv,analysis` **`exit 0`**（13 文件）；审计发现制图差距：TransCAD 6.0 COM 拒绝 `SetLineWidth`/`SetLineStyle`/`CreateTheme` 致实机图（`1200×799, 134 色`）全为 1px 细线；`tc_style_overlay`（`1400×1000, 18,680 B`）双向路段重叠绘制，无双侧偏置带宽、无比例尺与指北针 | 0 | **PASS** |

### 2. 新暴露工程卡点登记（`AR-13` ~ `AR-17`，待后续按优先级修复）

#### 卡点 13（`AR-13`）：`tc_project(action="build")` 缺少质心禁穿（`first_thru_node`）自动防护，漏传致精度雪崩
- **实测证据（D02）**：Anaheim 914 弧段网络若调用方遗漏 `first_thru_node=39`，质心被当作普通过境节点抄近路，`R²` 由 `0.99944` 暴跌至 **`0.67969`**，`%RMSE` 由 `3.02%` 飙升至 **`72.15%`**，`GEH<5` 由 `95.08%` 骤降至 **`29.10%`**。
- **问题本质**：`build` 既未自动检测仅与 `Connector` 相连的质心节点并设为 `is_thru=0`，也未在存在疑似质心穿行（非零穿行流量经过度数为 1~3 的外部/小区节点）时发出告警。

#### 卡点 14（`AR-14`）：OD JSON 键名不匹配时静默返回 `ok=True, converged=True, total_flow=0.0`
- **实测证据（D03 初次试跑）**：传入 `{"pairs": [{"from_node": a, "to_node": b, "trips": 45.0}]}`（而非 `from_zone`/`to_zone`）时，`tc_project(action="assign")` 无任何报错或告警，直接返回 `ok=True, converged=True, total_flow=0.0`；另在直接调用 `TrafficAssignment.execute` 传入 `(1, 2, 3000.0)` 而非 `(('node', 1), ('node', 2), 3000.0)` 时亦静默输出全零流（D07 初跑触发）。
- **风险**：AI Agent 在自动化流中极易把“键名拼错导致的全零假收敛”误判为正常结果继续生成下游图表与交付报告。

#### 卡点 15（`AR-15`）：自动切区（`tc_make_taz(from_roads=...)`）生成任意序号小区与存量 OD 静默错位绑定
- **实测证据（D04）**：深圳 CBD 自动切区产出 `22` 个小区，与基准 `13` 区 `od_pairs.json` 直接按整数 `zone_id` 拼接后无任何空间校验告警，导致 `R²` 跌至 **`-1.75211`**、`%RMSE=104.04%`、`GEH<5=15.38%`。
- **问题本质**：缺少“小区面集合 ↔ OD 分区表”的一致性门禁（ID 集合差异率告警）与空间叠置重映射/面积权重拆分（Spatial OD Crosswalk）。

#### 卡点 16（`AR-16`）：自动连接杆挂接位置高度敏感 + 缺少反推（ODME）与交叉口延误，致自动杆场景路段精度远低于人工杆
- **实测证据（D04 / D05 / D06）**：在完全相同的 `taz_reference.geojson` 边界下，仅将人工参考连接杆替换为 `tc_make_taz` 自动连接杆：
  - CBD：`R²` 由 `0.93976` 跌至 **`0.0989`**（`%RMSE` `15.39% → 59.53%`）；
  - River Barrier：跨河核查线误差保持 `0.0%`，但路段 `R²` 由 `0.9657` 跌至 **`0.05649`**（`%RMSE` `20.91% → 109.69%`）；
  - Newtown：`R²` 由 `0.98178` 跌至 **`-1.79428`**，`vol_ratio` 虚高至 **`3.0352`**（`%RMSE` `35.75% → 442.77%`）。
- **问题本质**：自动连接杆把流量集中注入至边界主干道少数节点或产生长连接杆绕行，使局部路网负荷失真；且项目缺少实测断面校核闭环（ODME）与转向/交叉口节点延误。

#### 卡点 17（`AR-17`）：`tc_project(action="import_dbd")` 未对光栅矢量化路网执行端点吸附，导入后图拓扑完全断裂
- **实测证据（D09）**：对真实 `civic_roads.dbd`（182 路段）调用 `import_dbd` 后，SQLite 中 `nodes=364, links=182`，连通分量高达 **182 个（最大连通分量仅 2 个节点）**——虽然 `AR-12` 已修复 `engine/taz.py` 构面吸附，但 `import_dbd` 路径未共享该端点吸附能力，导致真实非拓扑 `.dbd` 导入后无法直接执行最短路与交通分配。
- **连带发现（D03 / D07 / D10）**：
  - 规模迭代预算：9,780 路段拥堵路网 BFW 在默认 `max_iter=60~80` 内仅到 `rg=1.19e-3`，无法达到 FHWA 现代要求 `1e-4`；
  - 多车种缺口：引擎当前仅支持单类当量小汽车（PCE）分配，无同步多车种（VoT + 货车禁行集）；
  - 制图短板：受 TransCAD 6.0 COM 限制需由 Python 侧补足双向偏置带宽图（Bandwidth Map）、比例尺、指北针与 V/C 图例。

---

## 七、2026-12-18 分批改造与 TransCAD 6.0 实机闭环验收（Batch 1 P0 → Batch 2 P1 → Batch 3 P2）— 全部闭环

针对第六节登记的 `AR-13` ~ `AR-17` 及 3 项中长期能力差距，严格按 **P0 → P1 → P2** 分三批实施，**每批完成后均独立跑通离线单测 + 真实常驻 TransCAD 6.0 进程闭环验收**：

### 1. Batch 1（P0）：4 项静默精度雪崩护栏（`AR-13 / AR-14 / AR-15 / AR-17`）— 已修复并实机验收
- **代码改动**：
  - **`AR-13`**（[engine/schema.py](../engine/schema.py)、[engine/project.py](../engine/project.py)、[engine/pipeline.py](../engine/pipeline.py)、[server/tools/modeling.py](../server/tools/modeling.py)）：`load_network` / `import_bundle` 自动识别仅邻接 `Connector` 的质心节点并强制 `is_centroid=1, is_thru=0`，并支持同目录 `meta.json` `first_thru_node` 自动发现。
  - **`AR-14`**（[engine/omx.py](../engine/omx.py)、[engine/assignment.py](../engine/assignment.py)、[engine/pipeline.py](../engine/pipeline.py)、[server/tools/modeling.py](../server/tools/modeling.py)）：扩展 `from_node`/`to_node`/`a_node`/`b_node` 等键名别名与裸整数节点 ID 自动解析；非空 OD 文件若有效匹配需求为 0 则显式抛出结构化错误 `od_zero_matched_demand`，杜绝静默 `total_flow=0.0` 假绿。
  - **`AR-15`**（[engine/taz.py](../engine/taz.py)、[engine/assignment.py](../engine/assignment.py)、[engine/pipeline.py](../engine/pipeline.py)、[server/tools/modeling.py](../server/tools/modeling.py)）：新增 `check_taz_od_parity` 一致性门禁（触发 `zone_id_mismatch` 告警）与 `remap_od_by_overlap`（`tc_project(action="remap_od")`）多边形面积重叠空间重映射（严格总出行量守恒 $T_{\text{dst}} = W^T T_{\text{src}} W$）。
  - **`AR-17`**（[engine/network_builder.py](../engine/network_builder.py)、[engine/project.py](../engine/project.py)、[server/tools/modeling.py](../server/tools/modeling.py)）：新增 `audit_topology_connectivity`、`snap_bundle_endpoints` 与渐进式 `auto_snap_bundle_if_fragmented`（`15m → 25m`）；`import_dbd` / `build` 自动返回 `connectivity` 并在碎片化时输出 `network_severely_fragmented` 告警或按 `auto_snap=true` 自动缝合。
- **TransCAD 6.0 实机闭环证据（`LIVE_B1_EXIT=0`，`6.75 s`）**：
  - `AR-13`：脱离 `meta.json` 单独导入 `02_anaheim/roads.geojson` 且**不传 `first_thru_node`** → `auto_blocked_centroids=38`，BFW 精度 **`R²=0.99944, GEH<5=95.08%, %RMSE=3.02%`**，原生 38×38 `.MTX` 实机导出成功；
  - `AR-14`：实机导入 `ColumbusRoads.dbd`（`6,712` 节点/`9,780` 路段/`1` 连通分量），`from_node/to_node` 正常配流 `56,579.72`，错键名 `bad_o/bad_d` 显式拦停 `kind=od_zero_matched_demand`；
  - `AR-15`：深圳 CBD 22 区直配 13 区 OD 触发 `zone_id_mismatch` 告警；经 `remap_od` 重映射总出行量 **`12,929.99 → 12,929.99`（`conservation_error=0.0`）**，原生 22×22 `.MTX` 实机导出与配流校验全绿；
  - `AR-17`：实机 `import_dbd` 导入 `civic_roads.dbd`：未开启吸附显式告警 `182 components (ratio=0.0055)`；开启 `auto_snap=true` 自动 `15m→25m` 缝合为 `20` 分量（主连通分量 `114/158, ratio=0.7215`），直接跑通 BFW（`rg=7.6e-5, total_flow=31,868.14`）并在真实 TransCAD 6.0 出图 `173` 色。

### 2. Batch 2（P1）：`AR-16` 自动连接杆精度治理 + FHWA `validate` & Select-Link `odme` + 双向偏置带宽图 — 已修复并实机验收
- **代码改动**：
  - **`AR-16` 连接杆去畸变**（[engine/taz.py](../engine/taz.py) `select_compliant_connectors`）：修复两大实测根因——① 外部小区（`is_external=True`）直接挂接最近外围道路门户端点，不再套用内部打分器跨过主干道跳入 `1.34 km` 内街支路；② 内部小区强制按 `snap_key` 去重与 `>= 55°` 方位角分散并增加多边形外溢罚项，根治 `k=2` 连接杆在显式拓扑下塌缩为同一角点的问题。
  - **FHWA 验证与 Select-Link 双层梯度 ODME**（新增 [engine/validation.py](../engine/validation.py)、[engine/odme.py](../engine/odme.py)，挂载至 `tc_project(action="validate"|"odme")`，保持 `53` 工具零膨胀）：实现 GEH / `%RMSE` / `R²` / Screenline 自动化校核，以及单趟多路径比例 Select-Link 矩阵 $P$ + 有界 FISTA 投影梯度 OD 反推。
  - **出版级双向偏置带宽专题图**（[scripts/style_overlay.py](../scripts/style_overlay.py)、[server/tools/cartography.py](../server/tools/cartography.py)）：新增 `style="bandwidth"`，沿右行法向量独立绘制 `flow_ab` / `flow_ba` 非重叠带宽带，采用 4 级 HCM V/C 配色并自动叠加比例尺、指北针、图例与高负荷路段标注。
- **TransCAD 6.0 实机闭环证据（`LIVE_B2_EXIT=0`，`8.44 s`）**：
  - **深圳 CBD（自动连接杆）**：`R²` 由原 `0.0989` 仅凭连接杆修复即跃升至 **`0.69568`**，经 `odme` 标定达 **`0.89040`（`%RMSE=20.76%`, `GEH<5=79.49%`）**；实机挂载 `13z / 13c / 22k` 零丢失；标定后原生 `.MTX` 往返 **`max_diff=0.0`**；双向偏置带宽图渲染 **`144` 条独立方向带、`264` 色**；
  - **河道阻隔（自动连接杆 + 核查线）**：`R²` 由 `0.0565 → 0.4156 → 0.7413`（`%RMSE 109.7% → 57.4%`），跨河 3 桥核查线 `CrossRiverBridges` 误差 **`0.50%`（`GEH=0.479, pass_fhwa=True`）**；
  - **Sioux Falls 扰动 OD（`0.65×..1.35×`）**：`odme` 耗时 `2.11 s` 将 `GEH<5` 由 `78.95%` 恢复至 **`100.0%`**（`%RMSE 3.28% → 0.55%`, `R² 0.9935 → 0.99982`, **`fhwa_verdict.overall_pass=True`**）并导出标定 24×24 `.MTX`。

### 3. Batch 3（P2）：万级路网自适应收敛与热启动 + 原生多车种 UE + 静态转向罚时/禁转 — 已修复并实机验收
- **代码改动**：
  - **自适应迭代与严格可行域热启动**（[engine/assignment.py](../engine/assignment.py)、[engine/project.py](../engine/project.py)）：默认 `rel_gap=1e-4`、自适应 `max_iter`（`>=5000` 路段 `250`、`>=2000` 路段 `200`、其余 `120`），`link_flows` 存储提升至 6 位小数；热启动（`warm_start_run_id`）自动比对归一化 OD 结构指纹（同结构等比缩放保持 100% 需求多胞体可行，异结构自动退化为拥堵阻抗 AON 热启动，避免非可行初值导致的假不收敛）。
  - **原生多车种 Multi-Class BFW UE**（[engine/graph.py](../engine/graph.py) `allowed_arc_mask` 过滤、[engine/assignment.py](../engine/assignment.py) `execute_multiclass` / `assign_project_multiclass`、`tc_project(action="assign", classes=...)`）：共享 PCE 拥堵（$X_{\text{pce}} = \sum_c \text{pce}_c x^{(c)}$）、分车种 VoT/收费广义费用与严格路段禁行集。
  - **选择性节点展开静态转向罚时/禁转**（[engine/project.py](../engine/project.py) `turn_penalties` 表与 `to_csr_graph(turns=...)`）：仅对受控交叉口展开 `turn_in → turn_out` 虚拟转向弧（无转向规则时零开销），严格执行禁转并自动合并双向路段 `__REV` 流向。
- **TransCAD 6.0 实机闭环证据（`LIVE_B3_EXIT=0`，`19.67 s`）**：
  - **`ColumbusRoads.dbd`（9,780 路段）**：默认自适应参数 `81` 轮收敛至 **`rg=9.1e-5 <= 1e-4`**（`4.25 s`）；`+5%` 扰动需求冷启动 `99` 轮（`5.12 s`）vs 热启动 `74` 轮（`3.93 s`，**迭代减少 `25.3%`、耗时减少 `23.1%`**）；
  - **深圳 CBD 2-Core 原生 `.MTX` → Multi-Class UE**：`AM_Car`（`pce=1.0`）+ `AM_Truck`（`pce=2.5, excluded_classes=["Expressway"]`）实机 `.MTX` 往返后 `31` 轮收敛（`rg=5.6e-5`, `48.2 ms`），**6 条快速路货车流量严格为 `0.0`**，总 PCE 守恒 `39,754.82 + 17,467.15 = 57,221.97`，实机渲染 `104` 色 + 带宽图 `142` 条方向带；
  - **Sioux Falls 静态转向禁转与罚时**：禁止 `SF_10_15 → SF_15_22` 并对 `SF_10_16 → SF_16_18` 施加重罚 `+180 s`，`85` 轮收敛（`rg=1e-4`, `79.1 ms`），`76/76` 路段完整落盘导出。
