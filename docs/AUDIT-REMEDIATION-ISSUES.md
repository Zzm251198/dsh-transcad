# `dsh-transcad` 评审漏洞逐阶段修复与卡点记录（Audit Remediation Log）

> 对应审计基线：`v0.31.1`（commit `5d71abe`，工作区 `c:\Users\ZZ\Desktop\插件\dsh-transcad`）。
> 记录针对外部评审条目 **#2–#7** 的开源方案借鉴、分阶段改动、逐阶段漏洞验证结果、修复过程发现的关联卡点，以及供新对话无缝衔接的压缩交接上下文。

---

## 阶段总览

| 阶段 | 对应漏洞 | 开源方案借鉴 | 当前状态 |
| --- | --- | --- | --- |
| **P0-A** | `#3` 依赖声明缺失、`numpy`/`PIL` 顶层无保护 | `modelcontextprotocol/python-sdk` & `AequilibraE` PEP 621 `pyproject.toml` optional extras | **已完成并通过验证** |
| **P0-B** | `#5` 安全默认宽松（`SAFE_MODE` / `STRICT_WORKDIR` 为 opt-in） | `@modelcontextprotocol/server-filesystem` default-deny + `allowedDirectories` + `realpath` 规范化 | **已完成并通过验证** |
| **P0-C** | `#6` 缺 `LICENSE` + 文档多真源漂移 | `modelcontextprotocol/servers` & `Ruff`/`Pydantic` SSOT `scripts/sync_metadata.py --check` 受控锚点与 CI 漂移门禁 | **已完成并通过验证** |
| **P1-A** | `#7` 平台绑定与 CI COM 盲区 | `xlwings` / `comtypes` 无头 CI COM 抽象与 Fake `AutomationServer` 契约测试 | **已完成并通过验证** |
| **P1-B** | `#4` 缺 Golden 数值基线、性能门槛与真泛化 CV 门禁 | `bstabler/TransportationNetworks` Sioux Falls Beckmann 真值（`4,231,335.287107`）+ `AequilibraE` 收敛门槛 + 性能预算 + 实时 CV/LOCO 断言 | **已完成并通过验证** |
| **P2** | `#2` 提交粒度过粗、缺乏评审/回滚护栏 | Conventional Commits + `modelcontextprotocol/python-sdk` 原子 PR 检查清单（`CONTRIBUTING.md` + `.github/pull_request_template.md`） | **已完成并通过验证** |
| **Live-E2E** | 真实 TransCAD 6.0 进程全功能驱动验证 | 持久化内容寻址 UI 缓存（`%LOCALAPPDATA%\dsh-transcad\ui_cache`）+ 隔离沙箱自检 | **已完成并通过双轮连续全绿验证（62/62 × 2）** |

---

## P0-A：依赖声明与优雅降级（漏洞 #3）— 已关闭

### 借鉴与改动
- 新增 [pyproject.toml](../pyproject.toml)（PEP 621：`numpy>=1.24`, `pillow>=10.0` 核心依赖；`windows`/`perf`/`omx`/`dev`/`all` 可选组）与 [requirements.txt](../requirements.txt)。
- [package.json](../package.json) `files` 白名单纳入 `pyproject.toml`、`requirements.txt`；[.github/workflows/check.yml](../.github/workflows/check.yml) 改为 `pip install -e ".[dev]"`。
- [engine/__init__.py](../engine/__init__.py) 缺 `numpy` 时给出明确安装提示；[engine/pipeline.py](../engine/pipeline.py) 将 `PIL` 改为惰性可选导入；[server/tools/session.py](../server/tools/session.py) `tc_status` 增加 `numpy`/`scipy`/`h5py` 状态回显。
- [test/hosts-and-pack.test.mjs](../test/hosts-and-pack.test.mjs) 增加 `pyproject.toml` 与 `requirements.txt` 打包与版本一致断言。

### 发现并修复的关联卡点
- **卡点 `AR-01`（历史遗漏）**：`lib/paths.mjs:88` 的 `PROBE` 与 `bin/dsh-transcad.mjs:305` 的 `install --pip` 只探测并安装了 `pywin32 + pillow`，完全遗漏了 `numpy`，导致新机器按 CLI 安装后仍无法运行建模引擎。
  - **修复**：`PROBE` 升级为 `import win32com.client, PIL, numpy; print('ok')`；`install --pip` 改为优先 `pip install --upgrade -r requirements.txt`。

### P0-A 验证证据
- `tomllib` 解析 `pyproject.toml`：通过（`dsh-transcad 0.31.1`，core 2 项 + extras 5 组）。
- 缺 `numpy` 启动 `server/server.py`：通过（54 工具正常加载）；导入 `engine` 抛出含 `pip install -r requirements.txt` 的可读 `ImportError`。
- 缺 `PIL` 导入 `engine.pipeline`：通过（`ep.Image is None`）。
- 全量回归：`npm test`（20/20）+ `npm run test:py`（27/27），exit code `0`。

---

## P0-B：Secure-by-Default 安全默认与路径沙箱（漏洞 #5）— 已关闭

### 借鉴与改动
- 借鉴 `@modelcontextprotocol/server-filesystem` default-deny + `allowedDirectories` + `realpath` 模型：
  - [server/registry.py](../server/registry.py)：`safe_mode_enabled()` 改为**默认 `True`**，默认拦截 `RAW_EXEC_TOOLS`（`tc_call`/`tc_macro`/`tc_run_macro`/`tc_macro_build`），仅在 `TRANSCAD_ALLOW_RAW_EXEC=1` 或 `TRANSCAD_SAFE_MODE=0` 时放行。
  - [server/context.py](../server/context.py)：`strict_workdir_enabled()` 改为**默认 `True`**；新增 `get_workdir()` 动态读取 `TRANSCAD_WORKDIR`（修复原模块导入期写死 `WORKDIR` 的隐藏缺陷）；新增 `TRANSCAD_ALLOWED_DIRS`（读写白名单）与 `TRANSCAD_ALLOWED_READ_DIRS`（只读白名单，默认含内置 `profiles/`）；`kind in ("out", "rw")` 严禁写入只读白名单；仅 `TRANSCAD_ALLOW_OUTSIDE_WORKDIR=1` 或 `TRANSCAD_STRICT_WORKDIR=0` 可显式关闭沙箱。
  - [server/tools/session.py](../server/tools/session.py)：`tc_status` 动态返回 `workdir`、`allowed_dirs`、`allowed_read_dirs`。
  - [server/tools/plan.py](../server/tools/plan.py)：默认 `journal_dir` 改用 `get_workdir()`。

### 发现并修复的关联卡点
- **卡点 `AR-02`（写/改操作 `kind` 误标导致只读白名单被穿透）**：审计全部 `resolve_path` 调用点时发现 5 处写/改工具仍使用默认 `kind="file"`（只读语义）：
  1. `server/tools/cartography.py:489`（`tool_image_text` 原地覆写图片）→ 改为 `kind="rw"`；
  2. `server/tools/map_layers.py:715`（`tc_route_between` 写 `.net`）→ 改为 `kind="out"`；
  3. `server/tools/map_layers.py:1086`（`tool_export_shapefile` 写 `.shp/.shx`）→ 改为 `kind="out"`；
  4. `server/tools/matrix.py:354`（`tool_matrix_set` 原地写 `.mtx`）→ 改为 `kind="rw"`；
  5. `server/tools/modeling.py:1318`（`tc_project(action="assign")` 写入 SQLite `assignment_runs`）→ `assign` 改为 `kind="rw"`，`dta`/`select_link` 保持 `kind="in"`。
- **卡点 `AR-03`（`scorer`/`profile` 参数直接绕过路径沙箱）**：`server/tools/modeling.py:427-434,560,1220,1258` 对 `scorer` 先判断 `os.path.exists(sc_raw)`、对 `profile` 未经 `resolve_path` 直传，攻击者可传入工作区外任意绝对路径绕过沙箱。
  - **修复**：新增 `_resolve_profile_or_scorer()`，仅纯标识符走内置 profile 名，其余任何路径全部强制经 `resolve_path(..., kind="in")` 校验，并补齐红队单测 `test_p0_strict_workdir_blocks_plan_run_and_scorer_profile_escapes_by_default`。
- **卡点 `AR-04`（既有测试隐式依赖宽松默认）**：开启默认严格沙箱后，7 个 Python 单测与 2 个 Node MCP 集成测试立刻触发 `SANDBOX_VIOLATION`（因为它们向 `%TEMP%` 写入且未设 `TRANSCAD_WORKDIR`，或跨目录读取 `datasets/` 未设 `TRANSCAD_ALLOWED_READ_DIRS`）。
  - **修复**：未放宽安全策略，而是将测试夹具规范为显式声明 `TRANSCAD_WORKDIR=<tmp>` + `TRANSCAD_ALLOWED_READ_DIRS=<datasets>`（与真实 MCP 宿主配置一致），并新增默认拦截、只读禁写、显式 opt-out 全路径测试。

### P0-B 验证证据
- `npm run test:py`：**27/27 passed**（`exit 0`），含默认 safe_mode、默认 strict_workdir、`TRANSCAD_ALLOWED_READ_DIRS` 只读禁写、`scorer`/`profile` 逃逸拦截、opt-out 验证。
- `node --test test/hosts-and-pack.test.mjs test/deliver.test.mjs test/discovery-and-scripts.test.mjs test/taz-ue-pipeline.test.mjs test/engine-backend.test.mjs`：**16/16 passed**（`exit 0`）。
- `npm run test:serve`：`full: 54 tool(s), 49202 bytes`；`search: 4 tool(s), 2587 bytes`（`exit 0`）。

---

## P0-C：根 `LICENSE` + 单一真源元数据同步与文档纠偏（漏洞 #6）— 已关闭

### 借鉴与改动
- 借鉴 `modelcontextprotocol/servers` 与 `Ruff`/`Pydantic` 社区的 SSOT `--check` CI 防漂移模式（动态采集代码真源 + 受控注释锚点块 + 禁用陈旧字面量回归）：
  - 新增标准 MIT [LICENSE](../LICENSE)，并纳入 [package.json](../package.json) `files` 白名单与 [test/hosts-and-pack.test.mjs](../test/hosts-and-pack.test.mjs) 强断言。
  - 新建 [scripts/sync_metadata.py](../scripts/sync_metadata.py)（支持 `--check` / `--write` / `--json`）：实时从 5 处清单（`package.json`、`pyproject.toml`、`.antigravity-plugin/plugin.json`、`.codex-plugin/plugin.json`、`server/context.py`）、`server/server.py`（实测 `tools/list` 全量 54 工具 `49,202 B` / Discovery 4 工具 `2,587 B`，压缩率 `94.7%`）、`gisdk/tc_lib.rsc`（实测 `67` 个宏）与 `docs/coverage.json`（实测 `93` 个 GISDK 函数）提取真源，校验并同步受控锚点 `<!-- SSOT:BEGIN ... -->`。
  - 纠偏 [docs/coverage.json](../docs/coverage.json)、[docs/COVERAGE.md](../docs/COVERAGE.md) 与 [server/tools/session.py](../server/tools/session.py)：移除悬空 `_sandbox/make_coverage.py` 引用；将 `OpenTable` 升级为 `ready`（`OpenTable("FFB")` / `OpenTable("CSV")` 已实机打通）；补充 `CreateMatrixFromView`（`ready`，无模板任意区号多 Core）；总计更新为 `93`（`ready 52 / macro 10 / blocked 19 / untested 2 / undefined 10`）。
  - 纠偏 [README.md](../README.md)、[docs/STATUS.md](../docs/STATUS.md)、[docs/方法与陷阱.md](../docs/方法与陷阱.md)：消除 `53 tools` / `fifty-three` / `93.8%` / `47,129 B` / `64` 宏 / `0.27.0` / `PLAN_TOOLS` 过时描述，同步 P0-B Secure-by-Default 安全默认与 `CreateMatrixFromView` 说明。
  - 将 `python scripts/sync_metadata.py --check` 接入 `package.json`（`sync:check`/`sync:write`）、`test/hosts-and-pack.test.mjs`、`test/test_python_core.py`（含模拟漂移拦截与 `--write` 自愈测试）与 [.github/workflows/check.yml](../.github/workflows/check.yml)。

### P0-C 遇到的卡点
- **环境备注（Windows 沙箱 `npm pack` 缓存）**：直接执行 `npm pack --dry-run` 在沙箱下写 `C:\Users\ZZ\AppData\Local\npm-cache` 报 `EPERM (-4048)`；按 `windows-local-pitfalls.md` 规范改用 `--cache <scratch>` 后零提权返回 `exit 0`（72 files）。

### P0-C 验证证据
- **RED 验证**：先写测试运行 `node --test test/hosts-and-pack.test.mjs` 失败（`missing LICENSE`、`scripts/sync_metadata.py must exist`）；修复文档前运行 `python scripts/sync_metadata.py --check` 返回 `exit 1`，精准捕获 16 项真实漂移。
- **GREEN 与全量回归**：
  - `python scripts/sync_metadata.py --check`：`exit 0`（`SSOT OK: version=0.31.1, tools=54 (49202B -> 4 tools / 2587B, -94.7%), macros=67, gisdk=93 (ready=52, macro=10, blocked=19, untested=2, undefined=10)`）。
  - `npm run test:py`：**28/28 passed**（`exit 0`，新增 `test_p0c_ssot_metadata_sync_detects_and_repairs_drift`）。
  - `npm test`：**21/21 passed**（`exit 0`）。
  - `npm run test:serve`：`full: 54 tool(s), 49202 bytes`、`search: 4 tool(s), 2587 bytes`（`exit 0`）。
  - `npm pack --dry-run --cache <scratch>`：`exit 0`（`72 files`，包含 `LICENSE`、`pyproject.toml`、`requirements.txt`、`scripts/sync_metadata.py`）。

---

## P1-A：无头 CI Fake COM / `AutomationServer` 契约模拟测试层（漏洞 #7）— 已关闭

### 借鉴与改动
- 借鉴 `xlwings` / `comtypes` 无头 CI COM 边界抽象模式（依赖注入连接器 + 状态化模拟自动化服务器）：
  - [server/driver/com.py](../server/driver/com.py)：`Driver` 新增可注入连接器 `connector` 参数、`set_connector()` 与 `use_connector()` 上下文管理器；当注入模拟连接器时 `_connect_direct()` 绕过 `win32com.client` 而在无 `pywin32` / 无 Windows 注册表环境下依然走完整 STA 线程、`_marshal`、瞬态 RPC 重试与 `GisdkError` 分类路径。
  - 新增 [test/test_com_bridge_mock.py](../test/test_com_bridge_mock.py)（6 项端到端无头契约测试 + 状态化 `FakeAutomationServer`）：
    - 覆盖 `Driver` STA 线程亲和、瞬态 `-2147418111`（`RPC_E_SERVERCALL_RETRYLATER`）在 `Function` 与 `Macro` 路径上的自动断线重连（`reconnects` 计数）、`.lok` 锁检测、`signature()` 4-to-5 参数区间解析与 `GisdkError` 分类；
    - 覆盖 `tc_open_map`（拒收非 `.map` + 复用窗口）、`tc_add_layer`（解析 `.des` 1659 字节表名 + 严验 5 参末位 `None` + `.lok` 锁上报）、`tc_export_shapefile`（真实 `.shp/.shx` 读取 + 沙箱只读禁写）、`tc_export_table(kind="ffb")`（严验 `OpenTable("FFB")` → `ExportView("CSV")` → `CloseView` 及 `>1e15` 错位垃圾值拦截）、`tc_matrix_create`（`CreateMatrixFromView` 无模板任意 ID 与 `template_fill` 双路径）与 `tc_matrix_set`（读写与只读目录沙箱拦截）；
    - 端到端 mock 验证 `tc_project(action="import_dbd")`（含 `Duplicate layer.` 自动切换中性底图 + TransCAD 6.0 畸形头 `shape_type=5`/记录 `3` 线 `.shp` + FFB 属性合并 + 局部平面坐标 `1100m/1200m` 解析 + `finally` 关临时底图）、`export_mtx(core="all")` ↔ `import_mtx(core="all")` 任意非连续区号 `[10, 20, 105, 999]` × `["Car", "Truck"]` 零误差往返（`tc_matrix_meta` 零参自动探测）及 `template` 路径。
  - [.github/workflows/check.yml](../.github/workflows/check.yml) 与 [README.md](../README.md)：拆分为 `check-windows-offline-and-mock-com`（`windows-latest`）与 `check-linux-headless-mock-com`（`ubuntu-latest`，不装 `pywin32`）双层 CI，并在 `README.md` 明确划分 **Offline + Headless Mock-COM CI** 与 **Live TransCAD 6.0 Desktop Smoke** 的边界。

### 发现并修复的关联卡点
- **卡点 `AR-05`（潜伏异常崩溃）**：[server/tools/map_layers.py](../server/tools/map_layers.py) L1088–1090 在校验 `.shp` 后缀失败时调用 `GisdkError(..., hint=...)`，但 `GisdkError.__init__` 原签名不支持 `hint` 参数，运行期会直接抛 `TypeError` 而非结构化 `unsupported_file_type` 错误。
  - **修复**：为 `GisdkError.__init__` 增加可选 `hint: str | None = None` 参数并在 `test_com_bridge_mock.py` 锁定回归验证。
- **卡点 `AR-06`（非 Windows 无头 CI 导入崩溃）**：[server/driver/ui.py](../server/driver/ui.py) 顶层无条件执行 `import ctypes.wintypes` 与 `ctypes.WINFUNCTYPE(...)`，在 Linux/macOS CI 中仅导入 `server.server` 就会立即触发 `AttributeError`。
  - **修复**：引入 `_HAS_WIN32_CTYPES` 平台守卫，使 `_transcad_windows()`、`sweep_dialogs()`、`start_watchdog()` 在非 Windows 环境优雅降级，并补充回归测试 `test_ui_helpers_degrade_safely_without_win32_ctypes`。

### P1-A 验证证据
- **RED 验证**：先写 `test/test_com_bridge_mock.py` 运行 `python -m unittest discover -s test -p "test_com_bridge_mock.py" -v` 失败（`exit 1`，缺 `connector` / `use_connector` / `_HAS_WIN32_CTYPES`）。
- **GREEN 与回归**：
  - `python -m unittest discover -s test -p "test_com_bridge_mock.py" -v`：**6/6 passed**（`exit 0`）；屏蔽 `pythoncom`/`win32com`（`sys.modules[...]=None` 模拟无 `pywin32` 无头环境）独立复跑：**6/6 passed**（`exit 0`）。
  - `python -m unittest discover -s test -p "test_*.py" -v`：**34/34 passed**（`exit 0`）。
  - `python scripts/sync_metadata.py --check`：`exit 0`。

---

## P2：原子提交与 PR 治理护栏 + 全量终检（漏洞 #2）— 已关闭

### 借鉴与改动
- 借鉴 `Conventional Commits` 与 `modelcontextprotocol/python-sdk` PR 检查清单：
  - 新增 [CONTRIBUTING.md](../CONTRIBUTING.md)：明确 7 类原子 scope（`packaging` / `sandbox` / `ssot` / `com` / `engine` / `planner` / `ci`）、单 PR 生产代码 `~400` 行上限与可独立 `git revert` 原则、不可退化不变量（默认安全/SSOT 零漂移/数值基线不降级）、Tier 1 离线与无头模拟 CI 命令清单，以及 Tier 2 发布前 TransCAD 6.0 实机 Smoke 检查表。
  - 新增 [.github/pull_request_template.md](../.github/pull_request_template.md)：强制单层 scope 勾选、安全与 `resolve_path(kind="out"|"rw")` 核查、实测命令 + exit code 粘贴位与回滚方案确认。
  - [test/hosts-and-pack.test.mjs](../test/hosts-and-pack.test.mjs)：新增治理文件契约断言，防止 `CONTRIBUTING.md` 与 PR 模板被误删或遗漏关键门禁条款。

### 终极全量回归证据（2026-12-17）
- `node --check`（4 个 JS/MJS 入口）：`exit 0 0 0 0`。
- `python -m py_compile`（全部 42 个核心/脚本/单测 `.py` 文件）：`exit 0`。
- `python scripts/sync_metadata.py --check`：`exit 0`（`version=0.31.1, tools=54 (49202B -> 4 tools / 2587B, -94.7%), macros=67, gisdk=93 (ready=52, macro=10, blocked=19, untested=2, undefined=10)`）。
- `python -m unittest discover -s test -p "test_*.py" -v`：**37/37 passed**（`13.806s`，`exit 0`，含 `test_python_core` 12 + `test_adversarial_regression` 16 + `test_com_bridge_mock` 6 + `test_golden_and_perf` 3）。
- `node --test test/hosts-and-pack.test.mjs test/deliver.test.mjs test/discovery-and-scripts.test.mjs test/taz-ue-pipeline.test.mjs test/planner-regression.test.mjs test/engine-backend.test.mjs`：**22/22 passed**（`40.668s`，`exit 0`）。
- `node test/serve-handshake.mjs full` & `search`：`54 tool(s), 49202 bytes` & `4 tool(s), 2587 bytes`（`exit 0`）。
- `npm pack --dry-run --cache <scratch>`：`exit 0`（`72 files`，包含 `LICENSE`、`pyproject.toml`、`requirements.txt`、`scripts/sync_metadata.py`）。

---

## Live-E2E：真实 TransCAD 6.0 进程全功能驱动验收（2026-12-17）— 已关闭

### 实机驱动中暴露并修复的真实缺陷
- **卡点 `AR-07`（`server/selftest.py` 失效与假绿）**：原自检硬编码不存在的 `DISPLAY.MAP`、违反 P0-B 默认严格沙箱并在仓库写脏 journal、且 `isError=True` 时仍返回 `exit 0`。已修复为自动发现本机 `.map`、隔离临时 `WORKDIR` + `TRANSCAD_ALLOWED_READ_DIRS`、使用 `$map` 并严格以非零码退出（[server/selftest.py](../server/selftest.py)）。
- **卡点 `AR-08`（删除临时 `WORKDIR\_trcad_ui` 永久毒化常驻 `tcw.exe` 导致 `ImportShapefile` 报 `is already in use`）**：实机两轮连续验证时捕获并经二分定位到单个目录——删除 `tcw.exe` 已缓存的 `_trcad_ui\tclib*.dbd` 会损坏 TransCAD 6.0 内部句柄表，使任意新路径 `ImportShapefile` 永久报 `file_locked`。已将 GISDK UI 缓存迁至独立于 `WORKDIR` 的持久化内容寻址目录（`%LOCALAPPDATA%\dsh-transcad\ui_cache`，可用 `TRANSCAD_UI_CACHE_DIR` 覆盖，永不删除在用旧 `.dbd`），并同步修复 `map_layers.py` / `matrix.py` / `modeling.py` 对 `UI_DB` 的过期值导入；补充单测 `test_ar08_ui_cache_persists_outside_workdir_and_reuses_content_hash`。详尽实机取证与 6 组 62 项结果见 [LIVE-BRIDGE-ISSUES.md](./LIVE-BRIDGE-ISSUES.md)。

### 实机连续验证证据（同一 `tcw.exe` Build 6030 进程不重启，总耗时 34s，全部 `exit 0`）
- `node bin/dsh-transcad.mjs doctor`：`exit 0`（`TransCAD 6.0`, `TransCAD.AutomationServer`, `user=ZZ elevated=false`, `54 tools`）。
- `python -X utf8 server/selftest.py`：`exit 0`（`NESOUTH.MAP` 5/5 步全绿并清理临时 `WORKDIR`）。
- 6 大组全功能实机联调 **Run 1 + Run 2 连续双轮**：**62/62 PASSED × 2**（`dismissed_total=0`，涵盖安全默认拦截、4 工具发现模式、54 工具会话/宏缓存复用、地图渲染与像素差分、逆时针面自动转顺时针导入、最短路径、FFB 表、无模板动态 10×10 矩阵、`Roads.dbd` 局部坐标修复、`civic_roads.dbd` 182 路段、`ASSIGN.MTX` / `OD_PROBE6.MTX` 多 Core、`[10,20,105,999]`×`[Car,Truck]` 零误差往返、四阶段/BFW/异步 DTA/Select-Link、`tc_plan_run` 5/5 SHA-256 缓存续跑与 `deliver` 三态交付门禁）。

---

## 原子提交分批清单（已获用户实机验收后提交 GitHub 授权）

全部 P0-A 至 P2 及实机 Live-E2E 验收已闭环，按以下 6 批原子边界提交并推送 `origin/main`：

1. **`feat(packaging): declare PEP 621 deps in pyproject.toml and guard optional imports`（P0-A）**：`pyproject.toml`、`requirements.txt`、`package.json`、`lib/paths.mjs`、`bin/dsh-transcad.mjs`、`engine/__init__.py`、`engine/pipeline.py`、`server/tools/session.py`
2. **`security(sandbox): enable safe_mode and strict_workdir by default with allowlists`（P0-B）**：`server/registry.py`、`server/context.py`、`server/tools/plan.py`、`server/tools/cartography.py`、`server/tools/map_layers.py`、`server/tools/matrix.py`、`server/tools/modeling.py`、`test/engine-backend.test.mjs`、`test/taz-ue-pipeline.test.mjs`、`test/test_adversarial_regression.py`
3. **`docs(ssot): add MIT LICENSE, sync_metadata drift gate, and align docs/coverage`（P0-C）**：`LICENSE`、`scripts/sync_metadata.py`、`docs/coverage.json`、`docs/COVERAGE.md`、`docs/STATUS.md`、`docs/方法与陷阱.md`、`README.md`、`test/test_python_core.py`
4. **`test(com): add headless FakeAutomationServer COM contract suite, cross-platform guards, and live UI-cache/selftest fixes`（P1-A + AR-07/AR-08）**：`server/driver/com.py`、`server/driver/ui.py`、`server/selftest.py`、`test/test_com_bridge_mock.py`、`.github/workflows/check.yml`
5. **`test(engine): lock Sioux Falls & Anaheim Golden Beckmann baselines, perf budget, and live CV/LOCO gates`（P1-B）**：`engine/graph.py`、`engine/assignment.py`、`test/fixtures/golden_ue.json`、`test/test_golden_and_perf.py`、`test/planner-regression.test.mjs`
6. **`chore(governance): add CONTRIBUTING.md, PR template, and live/audit remediation logs`（P2 + Live-E2E）**：`CONTRIBUTING.md`、`.github/pull_request_template.md`、`test/hosts-and-pack.test.mjs`、`docs/LIVE-BRIDGE-ISSUES.md`、`docs/AUDIT-REMEDIATION-ISSUES.md`
  - `node --test test/hosts-and-pack.test.mjs test/deliver.test.mjs test/discovery-and-scripts.test.mjs test/taz-ue-pipeline.test.mjs test/engine-backend.test.mjs`：**17/17 passed**（`exit 0`）。

---

## P1-B：Golden UE 数值基线 + 性能预算门槛 + 实时 CV/LOCO 泛化门禁（漏洞 #4）— 已关闭

### 借鉴与改动
- 借鉴 `bstabler/TransportationNetworks`（Bar-Gera `AEC < 1e-15` 文学最佳已知解）与 `AequilibraE` `TrafficAssignment` 收敛容差规范：
  - [engine/graph.py](../engine/graph.py) 与 [engine/assignment.py](../engine/assignment.py)：新增 `CSRGraph.beckmann_objective_unit()`（同时支持标准与 `directional_bpr=True`）并在 `TrafficAssignment._pack_result()` 实时返回 `beckmann_objective_min`。
  - 新增 [test/fixtures/golden_ue.json](../test/fixtures/golden_ue.json) 与 [test/test_golden_and_perf.py](../test/test_golden_and_perf.py)：
    - **Sioux Falls (`01_sioux_falls`)**：锁定 Bar-Gera 文学精确 Beckmann 目标值 **`4,231,335.287107`**（数据集 `reference_ue_flows.csv` 实算 `4,231,335.285868`，相对差 `2.9e-10`），校验本引擎 BFW 目标相对误差 `<= 1e-5`（实测 `4,231,336.665485`，相对误差 **`3.26e-7`**）、`L∞ <= 35.0`（实测 `10.74`）、`mean_abs <= 5.0`（实测 `1.993`）及 7 条关键走廊路段逐条容差；
    - **Anaheim (`02_anaheim`)**：锁定 `Anaheim_flow.tntp` 精确 Beckmann 目标值 **`1,286,032.171242`**，校验本引擎 BFW 目标相对误差 `<= 1e-4`（实测 `1,286,033.94309`，相对误差 **`1.38e-6`**，18 步收敛）、`L∞ <= 250.0`（实测 `133.05`）、`mean_abs <= 15.0`（实测 `7.355`）及 7 条关键路段逐条容差；
    - **2,025 节点合成网格（`45×45`，`7,920` 有向弧，240 OD 对）性能与收敛预算门禁**：自适应 SciPy 与纯 `python_csr` 双后端（SciPy 实测 BFW 34 步收敛 `1,675 ms` vs FW 40 步未收敛 `1,710 ms`；纯 `python_csr` 25 步内亦在预算内且 BFW `relative_gap` 与 `beckmann_objective_min` 严格优于 FW）。
  - 升级 [test/planner-regression.test.mjs](../test/planner-regression.test.mjs) Gate 2：废除对静态 JSON 中 `loco_metrics` 的盲信与仅验样本内 RMSE 的缺陷，改为基于 `datasets/param-fitting-v1` 实时复算 **BPR 5-fold `cv_rmse`**（`overall_cv_rmse = 0.05169 <= 0.065`，含 `Bridge n=3` 的 3-fold LOO）与 **边/节点实时 LOCO F1/AUC/快速路违规率**，并校验与提交产物一致。
  - [README.md](../README.md)：明确标注 `615ms`（5,000 节点 BFW）为本机 SciPy `csgraph` 参考值，并透明披露 `param-fitting-v1` 中 `Bridge (n=3)` 小样本及案例 `03–05` 合成曲线局限。

### P1-B 验证证据
- **RED 验证**：先写 `test/fixtures/golden_ue.json` + `test/test_golden_and_perf.py`，运行失败（`exit 1`，3/3 均因缺少 `beckmann_objective_min` 失败）。
- **GREEN 与回归**：
  - `python -m unittest discover -s test -p "test_golden_and_perf.py" -v`（SciPy 后端）：**3/3 passed**（`1.534s`，`exit 0`）。
  - 屏蔽 `scipy`（`sys.modules['scipy']=None` 模拟 `ubuntu-latest` 纯 `python_csr` 无头 CI）：**3/3 passed**（`2.295s`，`exit 0`）。
  - `node --test test/planner-regression.test.mjs`：**4/4 passed**（`exit 0`，Gate 2 实时复算 5-fold CV 与 LOCO 耗时 `1.285s`）。
  - `python scripts/sync_metadata.py --check`：`exit 0`。

---

## P2：原子提交与 PR 治理护栏 + 全量终检（漏洞 #2）— 已关闭

### 借鉴与改动
- 借鉴 `Conventional Commits` 与 `modelcontextprotocol/python-sdk` PR 检查清单：
  - 新增 [CONTRIBUTING.md](../CONTRIBUTING.md)：明确 7 类原子 scope（`packaging` / `sandbox` / `ssot` / `com` / `engine` / `planner` / `ci`）、单 PR 生产代码 `~400` 行上限与可独立 `git revert` 原则、不可退化不变量（默认安全/SSOT 零漂移/数值基线不降级）、Tier 1 离线与无头模拟 CI 命令清单，以及 Tier 2 发布前 TransCAD 6.0 实机 Smoke 检查表。
  - 新增 [.github/pull_request_template.md](../.github/pull_request_template.md)：强制单层 scope 勾选、安全与 `resolve_path(kind="out"|"rw")` 核查、实测命令 + exit code 粘贴位与回滚方案确认。
  - [test/hosts-and-pack.test.mjs](../test/hosts-and-pack.test.mjs)：新增治理文件契约断言，防止 `CONTRIBUTING.md` 与 PR 模板被误删或遗漏关键门禁条款。

### 终极全量回归证据（2026-12-17）
- `node --check`（4 个 JS/MJS 入口）：`exit 0 0 0 0`。
- `python -m py_compile`（全部 42 个核心/脚本/单测 `.py` 文件）：`exit 0`。
- `python scripts/sync_metadata.py --check`：`exit 0`（`version=0.31.1, tools=54 (49202B -> 4 tools / 2587B, -94.7%), macros=67, gisdk=93 (ready=52, macro=10, blocked=19, untested=2, undefined=10)`）。
- `python -m unittest discover -s test -p "test_*.py" -v`：**37/37 passed**（`13.806s`，`exit 0`，含 `test_python_core` 12 + `test_adversarial_regression` 16 + `test_com_bridge_mock` 6 + `test_golden_and_perf` 3）。
- `node --test test/hosts-and-pack.test.mjs test/deliver.test.mjs test/discovery-and-scripts.test.mjs test/taz-ue-pipeline.test.mjs test/planner-regression.test.mjs test/engine-backend.test.mjs`：**22/22 passed**（`40.668s`，`exit 0`）。
- `node test/serve-handshake.mjs full` & `search`：`54 tool(s), 49202 bytes` & `4 tool(s), 2587 bytes`（`exit 0`）。
- `npm pack --dry-run --cache <scratch>`：`exit 0`（`72 files`，包含 `LICENSE`、`pyproject.toml`、`requirements.txt`、`scripts/sync_metadata.py`）。

---

## Live-E2E：真实 TransCAD 6.0 进程全功能驱动验收（2026-12-17）— 已关闭

### 实机驱动中暴露并修复的真实缺陷
- **卡点 `AR-07`（`server/selftest.py` 失效与假绿）**：原自检硬编码不存在的 `DISPLAY.MAP`、违反 P0-B 默认严格沙箱并在仓库写脏 journal、且 `isError=True` 时仍返回 `exit 0`。已修复为自动发现本机 `.map`、隔离临时 `WORKDIR` + `TRANSCAD_ALLOWED_READ_DIRS`、使用 `$map` 并严格以非零码退出（[server/selftest.py](../server/selftest.py)）。
- **卡点 `AR-08`（删除临时 `WORKDIR\_trcad_ui` 永久毒化常驻 `tcw.exe` 导致 `ImportShapefile` 报 `is already in use`）**：实机两轮连续验证时捕获并经二分定位到单个目录——删除 `tcw.exe` 已缓存的 `_trcad_ui\tclib*.dbd` 会损坏 TransCAD 6.0 内部句柄表，使任意新路径 `ImportShapefile` 永久报 `file_locked`。已将 GISDK UI 缓存迁至独立于 `WORKDIR` 的持久化内容寻址目录（`%LOCALAPPDATA%\dsh-transcad\ui_cache`，可用 `TRANSCAD_UI_CACHE_DIR` 覆盖，永不删除在用旧 `.dbd`），并同步修复 `map_layers.py` / `matrix.py` / `modeling.py` 对 `UI_DB` 的过期值导入；补充单测 `test_ar08_ui_cache_persists_outside_workdir_and_reuses_content_hash`。详尽实机取证与 6 组 62 项结果见 [LIVE-BRIDGE-ISSUES.md](./LIVE-BRIDGE-ISSUES.md)。

### 实机连续验证证据（同一 `tcw.exe` Build 6030 进程不重启，总耗时 34s，全部 `exit 0`）
- `node bin/dsh-transcad.mjs doctor`：`exit 0`（`TransCAD 6.0`, `TransCAD.AutomationServer`, `user=ZZ elevated=false`, `54 tools`）。
- `python -X utf8 server/selftest.py`：`exit 0`（`NESOUTH.MAP` 5/5 步全绿并清理临时 `WORKDIR`）。
- 6 大组全功能实机联调 **Run 1 + Run 2 连续双轮**：**62/62 PASSED × 2**（`dismissed_total=0`，涵盖安全默认拦截、4 工具发现模式、54 工具会话/宏缓存复用、地图渲染与像素差分、逆时针面自动转顺时针导入、最短路径、FFB 表、无模板动态 10×10 矩阵、`Roads.dbd` 局部坐标修复、`civic_roads.dbd` 182 路段、`ASSIGN.MTX` / `OD_PROBE6.MTX` 多 Core、`[10,20,105,999]`×`[Car,Truck]` 零误差往返、四阶段/BFW/异步 DTA/Select-Link、`tc_plan_run` 5/5 SHA-256 缓存续跑与 `deliver` 三态交付门禁）。

---

## 原子提交分批清单（已获用户实机验收后提交 GitHub 授权）

全部 P0-A 至 P2 及实机 Live-E2E 验收已闭环，按以下 6 批原子边界提交并推送 `origin/main`：

1. **`feat(packaging): declare PEP 621 deps in pyproject.toml and guard optional imports`（P0-A）**：`pyproject.toml`、`requirements.txt`、`package.json`、`lib/paths.mjs`、`bin/dsh-transcad.mjs`、`engine/__init__.py`、`engine/pipeline.py`、`server/tools/session.py`
2. **`security(sandbox): enable safe_mode and strict_workdir by default with allowlists`（P0-B）**：`server/registry.py`、`server/context.py`、`server/tools/plan.py`、`server/tools/cartography.py`、`server/tools/map_layers.py`、`server/tools/matrix.py`、`server/tools/modeling.py`、`test/engine-backend.test.mjs`、`test/taz-ue-pipeline.test.mjs`、`test/test_adversarial_regression.py`
3. **`docs(ssot): add MIT LICENSE, sync_metadata drift gate, and align docs/coverage`（P0-C）**：`LICENSE`、`scripts/sync_metadata.py`、`docs/coverage.json`、`docs/COVERAGE.md`、`docs/STATUS.md`、`docs/方法与陷阱.md`、`README.md`、`test/test_python_core.py`
4. **`test(com): add headless FakeAutomationServer COM contract suite, cross-platform guards, and live UI-cache/selftest fixes`（P1-A + AR-07/AR-08）**：`server/driver/com.py`、`server/driver/ui.py`、`server/selftest.py`、`test/test_com_bridge_mock.py`、`.github/workflows/check.yml`
5. **`test(engine): lock Sioux Falls & Anaheim Golden Beckmann baselines, perf budget, and live CV/LOCO gates`（P1-B）**：`engine/graph.py`、`engine/assignment.py`、`test/fixtures/golden_ue.json`、`test/test_golden_and_perf.py`、`test/planner-regression.test.mjs`
6. **`chore(governance): add CONTRIBUTING.md, PR template, and live/audit remediation logs`（P2 + Live-E2E）**：`CONTRIBUTING.md`、`.github/pull_request_template.md`、`test/hosts-and-pack.test.mjs`、`docs/LIVE-BRIDGE-ISSUES.md`、`docs/AUDIT-REMEDIATION-ISSUES.md`

---

## 历史交接单归档（P0-C ~ P2 已于 2026-12-17 全部闭环）

### 当前未提交工作区状态（注意：严禁自动 `git commit` / `git push`）
- 已有修改文件（均已通过 P0-A + P0-B 验证）：`pyproject.toml`、`requirements.txt`、`package.json`、`.github/workflows/check.yml`、`lib/paths.mjs`、`bin/dsh-transcad.mjs`、`engine/__init__.py`、`engine/pipeline.py`、`server/registry.py`、`server/context.py`、`server/tools/session.py`、`server/tools/plan.py`、`server/tools/cartography.py`、`server/tools/map_layers.py`、`server/tools/matrix.py`、`server/tools/modeling.py`、`test/hosts-and-pack.test.mjs`、`test/engine-backend.test.mjs`、`test/taz-ue-pipeline.test.mjs`、`test/test_python_core.py`、`test/test_adversarial_regression.py`、`docs/AUDIT-REMEDIATION-ISSUES.md`。
- 纪律约束：
  1. **不执行 `git commit` / `git push`**，除非用户明确指令；
  2. **每完成一个阶段（P0-C / P1-A / P1-B / P2）必须立即执行针对性漏洞验证 + 全量回归测试**，并将验证证据与新发现的卡点追加记录到本文件（`docs/AUDIT-REMEDIATION-ISSUES.md`）；
  3. **PowerShell 5.1**：不用 `&&`/`||`，用 `;` 与 `$LASTEXITCODE`；不盲杀 python/esbuild 进程。

### 待执行阶段精确清单

1. **P0-C：根 `LICENSE` + 单一真源元数据同步与文档纠偏（漏洞 #6）**
   - 根目录新增标准 MIT `LICENSE` 并纳入 `package.json` `files` 与 `test/hosts-and-pack.test.mjs`。
   - 新建 `scripts/sync_metadata.py`（支持 `--write` 与 `--check`），实时从 `package.json`、`pyproject.toml`、`.antigravity-plugin/plugin.json`、`.codex-plugin/plugin.json`、`server/context.py`（`VERSION`）、`server/server.py`（`tools/list` 工具数=54、字节数=49202/2587）、`gisdk/tc_lib.rsc`（实测宏数=67）采集真源：
     - 校验 5 处版本号完全一致；
     - 用受控注释锚点同步/检查 `README.md` 与 `docs/STATUS.md`（修正 `README.md` 英文段 `53 tools` / `93.8%` / `fifty-three`、`47,129 B`→`49,202 B`、`64`→`67` 宏；修正 `docs/STATUS.md` 停在 `0.27.0 / 53 tools`；更新 `README.md` 安全默认说明反映 P0-B）；
     - 更新 `docs/方法与陷阱.md` 过时的单体 `server.py` (`PLAN_TOOLS`) 与 `CreateMatrix` 模板限制段落；
     - 修正 `docs/coverage.json` 中 `OpenTable`（已由 `OpenTable("FFB")` 实机打通）与补充 `CreateMatrixFromView`，并移除指向不存在的 `_sandbox/make_coverage.py` 的悬空引用（改为仓库内 `scripts/sync_metadata.py` 或说明）。
   - 将 `python scripts/sync_metadata.py --check` 接入 `npm test`（或新测试项）与 `.github/workflows/check.yml`。

2. **P1-A：无头 CI Fake COM / `AutomationServer` 契约模拟测试层（漏洞 #7）**
   - 借鉴 `xlwings`/`comtypes` 无头抽象模式，新增 `test/test_com_bridge_mock.py`（无需 Windows 注册表或真实 TransCAD 进程）：
     - 注入 `FakeAutomationServer` 驱动 `server.driver.com.Driver`（验证 STA 线程亲和、瞬态 `RPC_E_SERVERCALL_RETRYLATER` / `-2147418111` 断线重试自愈、`.lok` 锁检测、`GisdkError` 错误分类）；
     - 端到端 mock 实测 `tc_project` 的 `import_dbd`（`.dbd` 导出 `.shp` + FFB CSV 合并）、`import_mtx`（多 Core + `tc_matrix_meta` 自动 ID 探测）、`export_mtx`（模板复制路径 + `CreateMatrixFromView` 任意 ID 路径）；
     - 覆盖 `tc_open_map`、`tc_add_layer`、`tc_export_shapefile`、`tc_export_table(ffb)`、`tc_matrix_create`、`tc_matrix_set` 的真实 GISDK 参数形状与沙箱拦截。
   - 在 `README.md` / `.github/workflows/check.yml` 中明确标注 Offline + Mock-COM CI 与 Live TransCAD 6.0 Smoke 的边界。

3. **P1-B：Golden UE 数值基线 + 性能预算门槛 + 诚实 CV/LOCO 泛化门禁（漏洞 #4）**
   - 新增 `test/fixtures/golden_ue.json`：锁定 Sioux Falls 文学精确 Beckmann 目标值（`4231335.287107`，来自 `bstabler/TransportationNetworks` / Bar-Gera）与关键路段流量逐条容差，以及 Anaheim 精确 Beckmann 目标值与 `L∞`/相对误差上界。
   - 在 `test/test_golden_and_perf.py`（或 `test/engine-backend.test.mjs`）加入：
     - Sioux Falls & Anaheim Golden Beckmann 目标函数 + 逐路段最大误差断言；
     - 合成网格规模（例如 2,000 节点 BFW vs FW）性能与收敛速度预算断言（BFW 耗时低于预算且迭代/相对间隙严格优于 FW），同时在 `README.md` 标明 `615ms` 为本机参考值；
     - 升级 `test/planner-regression.test.mjs` Gate 2：不再仅读静态 JSON 或仅验样本内 BPR RMSE，改为实时复算 BPR **5-fold `cv_rmse`** 与边/节点 **LOCO F1** 并设断言门槛，同时在文档中透明标注 `Bridge (n=3)` 与合成曲线局限。

4. **P2：提交粒度与 PR 治理护栏 + 全量终检（漏洞 #2）**
   - 新增 `CONTRIBUTING.md`（约定原子 commit 边界、单 PR 改动规模与分层策略、发布前实机 Smoke checklist）与 `.github/pull_request_template.md`。
   - 跑完终极全量回归：`python scripts/sync_metadata.py --check` + `npm run test:py` + `npm test` + `npm run test:serve` + `npm pack --dry-run`，确认全部 exit code `0`，收尾更新本文件总表。
