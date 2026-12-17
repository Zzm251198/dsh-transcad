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
