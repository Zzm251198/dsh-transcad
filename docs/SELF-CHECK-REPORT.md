# `dsh-transcad` 全量功能自检与 Bug 台账报告（终版）

- **自检日期**：2026-12-14（续检更新）
- **目标版本**：`dsh-transcad 0.29.0`（在 `0.28.0` 基础上完成分层 TAZ 切分与合规质心/连杆/外部小区、TAZ ↔ OD(`.csv`/`.mtx`) ↔ Fratar ↔ 分等级 BPR UE 联合管线与异常诊断、以及 `merge`/`split`/`rewire_connector` 交互式微调原语升级）
- **实测环境**：Windows (`win32`) · TransCAD 6.0 (build 6030, `TransCAD.AutomationServer`) · Python 3.11.9 (`pywin32` + `Pillow` + `numpy`) · Node 22
- **总览结论**：
  - **实机 MCP 工具覆盖**：**53 / 53**（`missing: []`），全量通过（`Bugs found: 0`，exit `0`）
  - **跨工具联动链**：**9 / 9** 全部通过（含 `v0.29.0` 新增 Chain 9：分层 TAZ → TransCAD 实机导入渲染 → 原生 `.mtx` 桥接 + Fratar + 分等级 BPR UE + 诊断 → `rewire_connector` / `split` 重导 + V/C 专题图）
  - **离线契约单测 (`npm test`)**：**11 / 11** 全部通过（`2.35 s`）
  - **双模式协议握手 (`serve-handshake`)**：`full` 53 工具 `41,436 B` / `search` 4 元工具 `2,563 B`（压缩 **93.8%**）
  - **Antigravity 静默预检钩子**：`{"injectSteps":[]}`（exit `0`）
  - **累计捕获并记录 Bug**：**16 条**（15 条已修复并通过复测 + 1 条引擎特性记录）

---

## 一、11 项借鉴能力实现与实机验证证据

### A. 源自 `atsv-traffic-course-design`（6 项）

| # | 借鉴能力 | 落地文件 | 实机验证结果（TransCAD 6.0 build 6030） |
| --- | --- | --- | --- |
| A1 | `OpenTable("FFB", [bin, None])` + `ExportView("CSV")` 整表直出 + `>1e15` 垃圾值校验 | `server/server.py` (`tool_export_table`, `_verify_csv_integrity`) | `tc_export_table(kind="ffb", source="AIRPORTS.BIN")` 耗时 **23 ms**，写出 **280** 行数据（+表头共 281 行），`garbage_hits=0` |
| A2 | Frank-Wolfe BPR 用户均衡（UE）分配 + Fratar OD 双约束平衡 | `scripts/analysis_shortest_path.py`、`server/server.py` (`tool_analysis`) | `tc_analysis(method="ue", max_iter=40, rel_gap=0.001)` 耗时 **278 ms**，**14 轮收敛**，`relative_gap=0.000732, converged=true` |
| A3 | `allow_nan=False` 严格 JSON-RPC 序列化（清洗 `NaN`/`Inf`） | `server/server.py` (`_sanitize_json`, `_strict_dumps`, `_write`) | 全量 53 工具与 8 联动链零非法浮点泄漏 |
| A4 | 暂存-校验-原子提交（Staging-then-Commit）防半写锁死 | `scripts/_staging.py`、`scripts/make_routes.py`、`scripts/make_taz.py` | 四件套先写同级 `.tc_stage_*` 校验魔数与 `.shx` 偏移后再 `os.replace` 原子提交 |
| A5 | `tc_plan_run` SHA-256 递归指纹缓存、断点续跑与损坏 checkpoint 隔离 | `server/server.py` (`_step_fingerprint`, `_load_plan_checkpoint`, `tool_plan_run`) | 首跑 **616 ms** → 二跑全缓存命中 **3 ms** → 破坏 checkpoint 自动隔离为 `.corrupt.<ts>.bak` 并重建通过 |
| A6 | `%LOCALAPPDATA%\Temp\TransCAD\~*` 临时锁清理 + 路网不变量前置门禁 | `server/server.py` (`_cleanup_transcad_temp`, `_validate_network_spec`, `tool_reset`) | 悬空节点 `MISSING_NODE` 与负通行能力 `-100` 0 ms 拦截；`tc_reset(clean_temp=true)` 清理 **7** 项临时锁 |

### B. 源自 `dsh-sw-cad`（5 项）

| # | 借鉴能力 | 落地文件 | 实机验证结果 |
| --- | --- | --- | --- |
| B1 | 可选 Discovery 按需发现模式（`TRANSCAD_DISCOVERY=search`） | `server/server.py` (`tc_search_tools` / `tc_describe_tool` / `tc_call_tool` + `tc_plan_run`) | `tools/list` 从 `53` 工具 `37,841 B` 降至 `4` 入口 `2,563 B`（压缩 **93.2%**）；中文检索 `"出图"` 命中 `tc_export_image` 并经 `tc_call_tool("tc_status")` 实机连上 TransCAD 6.0 |
| B2 | Antigravity / Codex 多宿主插件壳 + 静默 `SessionStart` 预检钩子 | `.antigravity-plugin/plugin.json`、`mcp_config.json`、`hooks.json`、`scripts/antigravity-preflight.mjs`、`.codex-plugin/plugin.json`、`.mcp.json` | 宿主契约单测 4/4 通过；`node scripts/antigravity-preflight.mjs` 健康时静默返回 `{"injectSteps":[]}`（exit `0`）；注：`agy` CLI 未在本机 PATH，故 `agy plugin validate ./` 标为「未验证」 |
| B3 | 离线三态交付门禁命令 `dsh-transcad deliver`（`0 pass / 1 fail / 2 unknown` + SHA-256） | `lib/deliver.py`、`bin/dsh-transcad.mjs`、`lib/paths.mjs` | 实机导出 5 类产物（`.map`/`.png`/`.shp`/`.csv`/`ue.json`）→ `deliver` 返回 `rc=0, verdict=pass`，每文件带 64 位 SHA-256；模拟缺 Pillow 返回 `rc=2, verdict=unknown`；空目录/垃圾 CSV 返回 `rc=1, verdict=fail` |
| B4 | 离线零依赖测试套件 + 协议握手脚本 + GitHub Actions CI | `test/hosts-and-pack.test.mjs`、`test/deliver.test.mjs`、`test/discovery-and-scripts.test.mjs`、`test/serve-handshake.mjs`、`.github/workflows/check.yml`、`package.json` | `npm test` **9/9 PASS**（`2.66 s`）；`serve-handshake` 双模式全过；`npm pack --dry-run` `33` 文件干净无 `.pyc` |
| B5 | Windows COM 权限完整性级别诊断（`IsUserAnAdmin` + `tc_status` / `doctor` / `SKILL.md`） | `lib/probe.py`、`server/server.py`、`bin/dsh-transcad.mjs`、`skills/transcad-automation/SKILL.md` | `tc_status.privilege` 与 `doctor` 实报 `user=ZZ, elevated=False`，连接失败时自动附 UAC 完整性级别核对提示 |

### C. `v0.29.0` 交通建模闭环专项升级（3 大支柱）

| # | 升级项 | 落地文件 | 实机验证结果（TransCAD 6.0 build 6030） |
| --- | --- | --- | --- |
| C1 | 分层 TAZ 切分（`boundary_classes`/`min_area_km2`/`max_area_km2`）+ 极点内点/POI 质心 + 合规 `k=1..4` 中段连杆 + External TAZ | `scripts/make_taz.py`、`server/server.py` (`tool_make_taz`) | 实测 `NESOUTH.MAP` 区域分层构面生成 8 小区（4 内 + 4 外）、12 连杆（`avoided_fallback=0`）；L 形凹多边形 + POI 偏移实测内距 `signed_dist=0.001464 > 0`；导入 TransCAD `zone_records=8, conn_records=10, rendering=ok` |
| C2 | TAZ ↔ OD（`.csv`/`.json`/原生 `.mtx` 自动桥接）↔ Fratar ↔ 分等级 BPR UE 联合管线 + `diagnostics` | `scripts/analysis_shortest_path.py`、`server/server.py` (`tool_analysis`) | 实测 `tc_matrix_create` 创建 `od_demand.mtx` → `tc_analysis(taz, od=*.mtx, fratar_targets, method="ue")`：`od_source_mtx='od_demand.mtx'`, `fratar_ok=True`, `assigned_trips=4300.0`, `disconnected=0`, 检出 `vc_hotspots=8` / `overloaded_conns=8` / `max_vc=2.029`；分等级 BPR 精确命中 4 级参数 |
| C3 | 交互式增量编辑原语（`edit="merge" | "split" | "rewire_connector"`） | `scripts/make_taz.py`、`server/server.py` (`tool_make_taz`)、`skills/transcad-automation/SKILL.md` | 实测 `rewire_connector(k=3)` + `split` 将 8 小区增至 9 小区，重导 TransCAD `reimported_records=9, rendering=ok`，并同步输出 V/C 专题图（250 色） |

---

## 二、测试与自检遇到的全部 Bug 逐条台账（14 条）

| 编号 | 级别 | 所属模块 | 现象与触发方式 | 根因定位 | 修复/处置措施 | 复测实证 |
| --- | --- | --- | --- | --- | --- | --- |
| **BUG-01** | P0 | 打包分发 | `npm pack` 后宏工具与 `tc_functions` 报 `missing_file` | `package.json` `"files"` 漏写 `gisdk/tc_lib.rsc`、`docs/coverage.json` | 补齐 `"files"`、`missingPieces()` 与 `doctor` 检查 | `npm pack --dry-run` 包含全部 33 运行文件；单测通过 |
| **BUG-02** | P0 | `tc_route_between` | 指定 `(x1,y1,x2,y2)` 不生效，始终算首尾节点 | `server.py` 传 8 参，但 `tc_lib.rsc` 宏仅收 4 参且硬编码首尾节点 | 宏补齐 8 参并用 `Coord(R2I(x), R2I(y))` 捕捉 | `NESOUTH.MAP` 指定两点算路 `22 links, distance=95.30` |
| **BUG-03** | P0 | `tc_analysis` → `tc_style_overlay` | `assignment.json` 传给 `tc_style_overlay` 抛 `AttributeError: 'int' object has no attribute 'items'` | `assignment.json` 中 `nodes`/`links` 为整数且 `records` 无坐标 | `records` 保留 `points`/`klass`；`style_overlay.py` 新增 `records` 分支 | `tc_analysis(ue)` → `tc_style_overlay(vc)` 成功（`44458 px`） |
| **BUG-04** | P0 | `scripts/make_taz.py` | 写出的 `.shx` 索引损坏（2×2 网格 100B 而非 132B） | `.shx` 头漏 32B Z/M 框；`offset` 加字节未除 2；记录号全硬编码 `1` | 复用 100B 头、`offset += 4 + words`、记录号 `1..N` + 暂存校验 | `shp=644B, shx=132B` 4/4 匹配；`deliver` `.shx` 校验通过 |
| **BUG-05** | P0 | `scripts/json_to_shp.py` | 中文属性 `.dbf` 在外部 GIS 乱码 | `.dbf` 用 `gbk` 编码，`.cpg` 却写 `UTF-8` | `.cpg` 改为 `936` | `feat_line.cpg` 实测 `936` |
| **BUG-06** | **P0（自检新捕获）** | `server.py` 子进程传参 | 西/南半球负经纬度触发 `argparse: expected one argument` | 空格传参 `["--bbox", "-72.0,..."]` 被 `argparse` 误判为选项 | 5 处经纬度/bbox/bounds 参数统一改为 `--flag=value` | `tc_make_taz(bbox="-72.0,41.5,-71.0,42.5")` 通过 |
| **BUG-07** | P1 | 宏初始化与看门狗 | 冷启动首次调 `tc_layer_records`/`tc_export_shapefile` 裸传不存在的 `tc_lib.dbd` 且无看门狗 | 绕过 `ensure_macro_db()`，且 8 个宏工具未调 `start_watchdog()` | `Driver.macro()` 统一调 `start_watchdog()`；全部宏工具走 `ensure_macro_db()` | 新 `WORKDIR` 冷启动首次调 `tc_layer_records`：`ok=true, watchdog_running=true` |
| **BUG-08** | P1 | `tc_plan_run` | `style_overlay`/`matrix_create` 配 `expect` 误报无产物；无法用 `$layer` | `verify_step` 只认 `path`/`image`；`state` 未注入 `layer` | 扩展 `artifact` 键并在 `state` 注入 `layer` | `add_layer → frame_layer("$layer") → style_overlay(expect)` 通过 |
| **BUG-09** | P1 | 路径硬编码与 env 断层 | `MATRIX_TEMPLATES`/`selftest.py` 写死个人路径；忽略 `TRANSCAD_JOURNAL_DIR` | 未动态搜索模板、未读环境变量 | `_matrix_templates()` 动态搜索；读取 `TRANSCAD_JOURNAL_DIR`；`selftest.py` 去硬编码 | `selftest.py` exit `0`；自定义 `TRANSCAD_JOURNAL_DIR` 命中 |
| **BUG-10** | P1 | 建模精度 | `make_taz --from-roads` 用外接框算面积；`analysis` 忽略路段自带 `speed`/`capacity` | 未调已有 `ring_area_km2`；全网套单一标量 | 改调 `ring_area_km2`；优先读路段自身属性 | 三角街区面积比 `0.497`；三路段独立属性生效 |
| **BUG-11** | P2 | 护栏、闭环与文档漂移 | 未拦截 `coord_scale=1e7`；删 `tc_area_drop` 后句柄无清理入口；文档工具数漂移 | 缺前置护栏；缺清理参数；未同步 0.27.0 裁剪 | 增 `coord_scale>=1e5` 护栏、`tc_area_draw(clear_handle)`、`PrintWindow` 回退并同步文档 | `1e7` 拦截通过；`handle=3` 绘+清闭环通过 |
| **BUG-12** | **P1（全量自检新捕获）** | `tc_export_table(kind="layer")` | 省略 `x`/`y` 导出图层报 `macro returned no rows` | 缺省传 `Coord(0, 0)` 给 `tc_layer_values`，偏离当前图层范围 | 未传 `x`/`y` 时改调 `tc_layer_rows(layer, limit)` | 复测导出 `County` 5 行耗时 `11 ms`，`ok=true` |
| **BUG-13** | **P0（握手测试新捕获）** | `bin/dsh-transcad.mjs::serve()` | 所有经 `dsh-transcad serve` 启动的 MCP 握手全部 25s 超时（包括 Antigravity/Codex 配置） | 原版 `serve()` 仅 `spawn(...)` 未返回 `Promise`，主入口 `await handler()` 立即返回并 `process.exit(0)` | `serve()` 返回等待子进程 `exit` 的 `Promise` 并转发 `SIGINT`/`SIGTERM`、注入 `TRANSCAD_WORKDIR`/`TRANSCAD_JOURNAL_DIR` | `serve-handshake` (`full`+`search`) 与 `npm test` 9/9 瞬时通过 |
| **BUG-14** | **P2（引擎退出特性）** | `tcw.exe` COM 卸载耗时 | 持有 COM 连接的 `serve` 进程在 `stdin` 关闭后耗时 **11–21 s** 才退出（若宿主退出等待 <15s 会误判超时） | 取证证实无 COM 时 `serve` **0.02 s** 退出；有 COM 时 `CoUninitialize()` 触发 `tcw.exe` 清理隐藏实例需 11–21 s（与 `tc_reset` 20.5 s 吻合） | 保留优雅释放不强杀 `tcw.exe`（避免误杀他会话）；自检脚本退出等待放宽至 40 s，并在报告中显式建档 | 最终全量自检 exit `0` 干净退出 |
| **BUG-15** | **P1（v0.29.0 验收捕获）** | `scripts/make_taz.py` | 凹 L 形多边形 POI 加权偏移被夹紧在凹角顶点 `(0.01, 0.01)` 边线上；且 `roads_data` 未保留 `capacity`/`speed` | 二分夹紧判据 `> 1e-8` 贴边，且 `emit_taz_bundle` 省略了路网能力字段 | 夹紧保留 ≥25% 极点净距，且 `roads_data` 完整透传 `capacity`/`speed`/`one_way` | L 形凹多边形实测 `(0.00896, 0.00896)`（`signed_dist=0.001464`）；省略 `--network` 直读 `taz.json` 通行能力无损 |
| **BUG-16** | **P1（v0.29.0 验收捕获）** | `scripts/analysis_shortest_path.py` (`balance_od_fratar`) | 含整行/整列全零的稀疏 OD（如新拆分小区）经 Fratar 迭代 200–5000 轮仍难收敛（`max_residual=0.063`） | 仅加全局 `epsilon=1e-6` 时零行与非零格量级差 `9e8`，且先补行后判列导致空列漏检 | 变更矩阵前同步识别空行与空列，按目标吸引/发生量比例播种并写入 `empty_rows_seeded`/`empty_cols_seeded` 审计 | `npm test` 第 11 项 `fratar_only` 稀疏矩阵瞬时收敛（`ok=true`） |

---

## 三、9 条跨工具联动链实测结果

| 联动链 | 串联链路 | 结果 | 关键实测证据 |
| --- | --- | --- | --- |
| **Chain 1：组合出图 + 差分 + 标注 + 存盘** | `open_map → export_image(base) → add_layer → rename_layer → set_layer_visibility → frame_layer → export_image(composed) → verify_image(changed) → image_text → save_map` | **PASS** | `MAHighways.dbd` 加载 `49,972` 条记录，`verify_image(changed=true)` 通过，`image_text` 写中文标题通过 |
| **Chain 2：影像配准 → 提线/手绘 → 街区 TAZ → UE 分配 → V/C 专题图 → 加字** | `place_resolve → calibrate_image → raster_to_lines → geo_pixels(lines) → draw_features → make_taz(from_roads) → analysis(aon + ue) → style_overlay(vc) → image_text` | **PASS** | Frank-Wolfe UE `14` 轮收敛 (`RG=0.000732`)；`style_overlay` 改动 `44,458 px` |
| **Chain 3：矩阵全生命周期 + CSV 导出** | `matrix_create → matrix_set → matrix_cell → matrix_values → export_table(kind="matrix")` | **PASS** | 写入 `9` 格，改写 `(1,2)=250.5` 回读精确匹配，CSV 导出 `3` 行 |
| **Chain 4：Shapefile 导出 → 重写补 DBF → 回导 TransCAD** | `export_shapefile(rewrite=true) → import_shapefile(_rw.shp) → add_layer` | **PASS** | `Highway` 导出 `1,329` 条 → 重写补 `.dbf` → 回导叠加 `record_count=1329, rendering=ok` |
| **Chain 5：FFB 直出 + 路网不变量拦截 + 绘图** | `export_table(ffb) + export_table(layer) + draw_network(bad/good/coord_scale)` | **PASS** | `AIRPORTS.BIN` 直出 `280` 行 (`23 ms`)；`County` 导出 `5` 行 (`11 ms`)；脏数据与 `1e7` 均 0–1 ms 拦截 |
| **Chain 6：`tc_plan_run` 缓存续跑 + 损坏 checkpoint 隔离** | `plan_run(cold) → plan_run(cached) → 破坏 checkpoint → plan_run(quarantine)` | **PASS** | 冷跑 `616 ms` → 缓存命中 `3 ms` → 损坏文件自动隔离为 `.corrupt.*.bak` 并自愈重建 |
| **Chain 7：Discovery 精简模式实机 COM 链路** | `node bin/dsh-transcad.mjs serve` (`TRANSCAD_DISCOVERY=search`) → `tools/list` → `tc_search_tools("出图")` → `tc_describe_tool("tc_status")` → `tc_call_tool("tc_status")` | **PASS** | `entry_tools=4` (`2,563 B`), `connected=True`, `discovery_mode="search"`, `elevated=False` |
| **Chain 8：TransCAD 实机产物 → `deliver` 离线三态门禁** | 实机产物（`.map`/`.png`/`.shp`/`.csv`/`ue.json`）→ `dsh-transcad deliver --require map,png,shp,csv,analysis`（正常 + 模拟缺 Pillow） | **PASS** | 正常 `rc=0, verdict=pass, files=5`（全带 SHA-256）；缺 Pillow `rc=2, verdict=unknown` |
| **Chain 9：分层 TAZ → 原生 `.mtx` 桥接 Fratar+分等级 BPR UE → 诊断反调微调 → 重导渲染** | `make_taz(boundary_classes+poi+k=2+external) → import_shapefile+add_layer(NESOUTH) → matrix_create(.mtx) → analysis(taz+od=.mtx+fratar+ue) → make_taz(edit=rewire/split) → re-import → style_overlay(vc)` | **PASS** | 8 小区导入渲染 `144,802 B`（1,922 色）；`.mtx` 桥接 + Fratar + UE 分配 `4,300` 次、零未连通；`rewire`+`split` 后 9 小区重导成功 + V/C 图 250 色 |

---

## 四、53 个 MCP 工具逐一验证矩阵（终版实机跑测）

| # | 工具名 | 实测场景 | 耗时 (ms) | 实测输出摘要 | 状态 |
| --- | --- | --- | ---: | --- | --- |
| 1 | `tc_status` | 连接探活 + 权限上下文 | 4800 | `connected=true, elevated=False, prog=TransCAD.AutomationServer` | PASS |
| 2 | `tc_inspect` | 能力清单与契约查询 | 0 | `ok=true` | PASS |
| 3 | `tc_reset` | 释放 COM + 清理临时锁 | 20487 | `ok=true, temp_cleaned=7` | PASS |
| 4 | `tc_signature` | 探测 `AddLayer` 参数范围 | 1 | `exists=true, min=4, max=5` | PASS |
| 5 | `tc_call` | 直调 `GetProgram` | 0 | `ok=true` | PASS |
| 6 | `tc_run_macro` | 未知宏错误分类验证 | 2 | `ok=false, kind=undefined_function`（预期拒绝） | PASS |
| 7 | `tc_macro_build` | `rscc.exe` 编译 `tc_lib.rsc` | 45 | `ok=true` | PASS |
| 8 | `tc_macro` | 执行 `tc_ping` | 6 | `ok=true, result="pong"` | PASS |
| 9 | `tc_dialogs` | 查询看门狗状态 | 0 | `ok=true` | PASS |
| 10 | `tc_functions` | 查询 `status="ready"` | 1 | `ok=true, returned=50` | PASS |
| 11 | `tc_set_search_path` | 设置数据检索目录 | 1 | `ok=true` | PASS |
| 12 | `tc_set_units` | 设置单位 `Miles` | 0 | `ok=true` | PASS |
| 13 | `tc_open_map` | 打开 `.map` / 复用 / 拒 `.dbd` | 51 / 2 / 0 | 开图与复用 `ok=true`，`.dbd` 返回 `unsupported_file_type` | PASS |
| 14 | `tc_close_map` | 关闭指定地图窗口 | 92 | `ok=true` | PASS |
| 15 | `tc_close_all_maps` | 清空全部已开窗口 | 1 | `ok=true` | PASS |
| 16 | `tc_list_layers` | 列出地图图层 | 1 | `ok=true` | PASS |
| 17 | `tc_layer_info` | 查 `County` 字段与记录数 | 2 | `ok=true, record_count=27` | PASS |
| 18 | `tc_layer_records` | 读 `County` 前 3 条正文 | 7 | `ok=true, record_count=3` | PASS |
| 19 | `tc_set_layer_visibility` | 隐藏并恢复 `Highway` | 0 / 0 | `ok=true` | PASS |
| 20 | `tc_add_layer` | 叠加 `.dbd`（自动解 `.des`） | 22 | `ok=true, record_count=49972, rendering=ok` | PASS |
| 21 | `tc_rename_layer` | 重命名 `MA_Add → MA_Renamed` | 6 | `ok=true` | PASS |
| 22 | `tc_geofile_info` | 读取 `.dbd/.des` 描述符 | 3 | `ok=true, exists=true` | PASS |
| 23 | `tc_coord_distance` | 两点测距（1e-7 度） | 1 | `ok=true, distance=41.2433` | PASS |
| 24 | `tc_import_shapefile` | 导入 `_rw.shp → .dbd` | 160 | `ok=true` | PASS |
| 25 | `tc_export_shapefile` | 导出 `Highway` + `rewrite=true` | 266 | `ok=true, shapes=1329` | PASS |
| 26 | `tc_draw_network` | 合法路网 / 脏数据护栏 / `1e7` 护栏 | 481 / 0 / 1 | 合法 5 路段入图；两项护栏均拦截 | PASS |
| 27 | `tc_draw_features` | GeoJSON 折线入图 | 220 | `ok=true` | PASS |
| 28 | `tc_raster_to_lines` | 合成图提中心线 | 285 | `ok=true` | PASS |
| 29 | `tc_make_taz` | `from_roads` 真实街区切分 | 144 | `ok=true` | PASS |
| 30 | `tc_style_overlay` | 从 UE 分配结果出 V/C 专题图 | 356 | `ok=true, links=5, changed_pixels=44458` | PASS |
| 31 | `tc_analysis` | `method="aon"` 与 `method="ue"` | 261 / 278 | `aon` 与 `ue`（14 轮收敛，`RG=0.000732`）均 `ok=true` | PASS |
| 32 | `tc_geo_pixels` | 像素 ↔ 经纬度 + 手绘折线 | 1 | `ok=true` | PASS |
| 33 | `tc_fetch_tiles` | 高德 1×1 瓦片抓取与配准 | 733 | `ok=true` | PASS |
| 34 | `tc_calibrate_image` | 四至配准合成底图 | 164 | `ok=true` | PASS |
| 35 | `tc_place_resolve` | `lonlat` 三坐标系换算 | 86 | `ok=true` | PASS |
| 36 | `tc_zoom` | 相对缩放 `factor=0.8` | 0 | `ok=true` | PASS |
| 37 | `tc_frame_layer` | 按 `MA_Renamed` 范围取景 | 1 | `ok=true` | PASS |
| 38 | `tc_zoom_scope` | 按中心与宽高设置视野 | 1 | `ok=true` | PASS |
| 39 | `tc_route_between` | 指定起终点建网寻路 | 19 | `ok=true, links=22, distance=95.30` | PASS |
| 40 | `tc_redraw` | 重绘地图窗口 | 0 | `ok=true` | PASS |
| 41 | `tc_save_map` | 另存 `.map` | 31 | `ok=true` | PASS |
| 42 | `tc_export_image` | 导出底图与组合图 PNG | 101 / 751 | `ok=true`，像素统计正常 | PASS |
| 43 | `tc_image_text` | `msyh`/`arial` 叠加中英文标题 | 26 / 47 | `ok=true` | PASS |
| 44 | `tc_verify_image` | 像素差分校验 `changed=true` | 33 | `ok=true` | PASS |
| 45 | `tc_matrix_create` | 模板复制并填充 3×3 矩阵 | 15 | `ok=true, cells_written=9` | PASS |
| 46 | `tc_matrix_cell` | 读取单格 `(1,2)` | 3 | `ok=true, value=250.5` | PASS |
| 47 | `tc_matrix_set` | 改写单格 `(1,2)=250.5` | 2 | `ok=true, now=250.5` | PASS |
| 48 | `tc_matrix_values` | 批量回读 3×3 块 | 2 | `ok=true` | PASS |
| 49 | `tc_export_table` | `kind=ffb / layer / matrix` 三模式 | 23 / 11 / 4 | 写出 `280 / 5 / 3` 行 UTF-8 BOM CSV | PASS |
| 50 | `tc_area_draw` | 绘制 `County` 8325 + `clear_handle` | 4 / 1 | `handle=3` 绘制并清除均 `ok=true` | PASS |
| 51 | `tc_plan_run` | 冷跑 / 缓存命中 / 损坏隔离 | 616 / 3 / 630 | 全部 `ok=true` | PASS |
| 52 | `tc_activate` | 后台无窗环境探测 | 0 | 如实返回 `window_not_found`（不误指他窗） | PASS |
| 53 | `tc_screenshot` | 后台无窗环境探测 | 0 | 如实返回 `window_not_found`（注：有可见/遮挡窗口时的 `PrintWindow` 分支在无窗会话中「未验证」） | PASS |

---

## 五、复跑命令清单

```powershell
cd "C:\Users\ZZ\Desktop\插件\dsh-transcad"

# 1. 离线契约单测（9/9，不启动 TransCAD）
npm test

# 2. 双模式 MCP 握手（full 53 工具 / search 4 入口）
node test/serve-handshake.mjs full
node test/serve-handshake.mjs search

# 3. Antigravity 静默预检钩子与全项 doctor
node scripts/antigravity-preflight.mjs
node bin/dsh-transcad.mjs doctor

# 4. 离线三态交付门禁示例
node bin/dsh-transcad.mjs deliver <输出目录> --require map,png,shp,csv,analysis
```
