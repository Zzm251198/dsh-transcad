# Historical Research Archive (`docs/archive/`)

本目录保存 `dsh-transcad` 在早期探索期（`v0.10`–`v0.29`，2026-12-07 至 2026-12-14）逐轮实机试错留下的原始实验记录与历史报告。

> **注意**：以下文档均已冻结为只读历史依据，其中提及的部分早期工具（如 `v0.27.0` 已移除的 `tc_create_map`/`tc_query`、`v0.31.1` 后已移除的 `tc_run_macro` 及 46 个早期探针宏）与旧路径 `_sandbox/` 不再代表当前实现。

## 现行权威文档（位于 `docs/` 顶层）

- [docs/STATUS.md](../STATUS.md) — 当前能力边界与工具面总览（SSOT 自动校验）
- [docs/COVERAGE.md](../COVERAGE.md) & [docs/coverage.json](../coverage.json) — 93 个 GISDK 函数实测分级矩阵
- [docs/方法与陷阱.md](../方法与陷阱.md) — 现行中文操作指南与引擎踩坑汇总
- [docs/LIVE-BRIDGE-ISSUES.md](../LIVE-BRIDGE-ISSUES.md) — 真实 TransCAD 6.0 Build 6030 实机联调与卡点记录
- [docs/AUDIT-REMEDIATION-ISSUES.md](../AUDIT-REMEDIATION-ISSUES.md) — 外部评审 P0–P2 修复与验证台账

## 归档清单

| 文件 | 冻结版本/日期 | 历史价值 |
| --- | --- | --- |
| [MACRO-ROUTE.md](./MACRO-ROUTE.md) | `v0.23.0` (12-07) | 32 节 GISDK 宏机制与 `ImportShapefile`/`ExportShapefile` 原始探针实证 |
| [FUNCTION-MATRIX.md](./FUNCTION-MATRIX.md) | `v0.23.0` (12-07) | 早期 COM 函数签名扫描记录（现已由 `docs/coverage.json` 替代） |
| [GUI-HYBRID.md](./GUI-HYBRID.md) | `v0.23.0` (12-07) | Windows 桌面人机混合交互与弹窗看门狗实验记录 |
| [PLACE-LOOKUP.md](./PLACE-LOOKUP.md) | `v0.23.0` (12-07) | 坐标系（GCJ-02/WGS-84/BD-09）与免密钥地名检索早期验证 |
| [ROUND2-NETWORK.md](./ROUND2-NETWORK.md) | `v0.23.0` (12-07) | 第 2 轮路网导入与 `file_locked` 僵死句柄初探 |
| [ROUND3-DRAWING.md](./ROUND3-DRAWING.md) | `v0.23.0` (12-07) | 第 3 轮绘图与 `ImportShapefile` 边界验证 |
| [AUDIT-CLOSURE.md](./AUDIT-CLOSURE.md) | `v0.23.0` (12-07) | 早期外部问题单复测闭环记录 |
| [VERIFICATION.md](./VERIFICATION.md) | `v0.23.0` (12-07) | 早期 `v0.23.0` 验收报告 |
| [SELF-CHECK-REPORT.md](./SELF-CHECK-REPORT.md) | `v0.29.0` (12-14) | `v0.28–v0.29` 阶段性自检台账 |
