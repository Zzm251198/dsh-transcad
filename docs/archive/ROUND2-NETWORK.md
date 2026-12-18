# 第二轮：路网建模问题清单回执（v0.2.1）

对象：`C:\Users\ZZ\Documents\deepseek-harness\default-workspace\TransCAD自动化遇到的问题.md`（9 条）。
取证时间：2026-12-06 20:03–20:20，环境同前（TransCAD 6.0 build 6030 / Python 3.11.9 / pywin32）。

## 总览

| 编号 | 清单主张 | 实测结论 | 状态 |
| --- | --- | --- | --- |
| 1 | 导入的 `.dbd` 无法 AddLayer，是坐标系/索引侧问题 | 根因是第 4 参取错：导入产物在 `.des` 里的要素表名是 `Line`，不是 `Roads` | **已解决，且已自动化** |
| 2 | `CreateMap` 缺 Scope，无法从零建图 | 成立。`Scope(...)` 九种形态全 `The Python instance can not be converted to a COM object`；`CreateObject` 未定义 | 引擎边界 |
| 3 | `OpenMap` 有格式白名单，只吃 `.map` | 成立，但清单的诊断顺序要改：引擎先查锁，再判格式 | 已澄清 |
| 4 | `tc_activate` 报 `window_not_found`，点击落到聊天窗口 | 成立且是环境事实：`tcw.exe` 在本机以无顶层窗口方式运行 | 如实上报 |
| 5 | `SelectByQuery` 报 syntax | 成立（九种语句体全拒） | 引擎边界 |
| 6 | 同一个 COM 码承载四类错误 | 成立，0.2.0 起已分 13 个 `kind` | 已修复 |
| 7 | 相对路径被改写 | 成立，0.2.0 起统一落到 `workdir` 并回传 `path_info` | 已修复 |
| 8 | 没有读 `.dbd` 内部名/设坐标系的能力 | 一半不成立：view 名可读（`GetViewNames` + `.des` 三槽位），坐标系仍未打通 | 部分解决 |
| 9 | 签名字符串不可编程 | 成立，0.2.0 起返回 `{min,max}` | 已修复 |

## 1. AddLayer 拒绝导入产物：根因是"表名"，不是坐标系

清单做了 8 组对照实验（换图层名、换底图、换坐标系、整组改名），全部得到 `AddLayer returned an error. (1)`，因此断定"失败发生在查名之前"和"缺坐标系/索引侧文件"。

这个推断不成立：**错误 (1) 就是名字不对时的唯一报错**，它对任何错名字都一致。

证据链：

1. `.dbd` 头 256 字节只有伴随文件名（偏移 22 `.des`、82 `.grp`、142 `.cdd`、202 `.r0`…），没有图层名、没有坐标系。
2. 真正的名字在 `.des`（Raima Database Manager 4.5）：
   - 1140 = 图层全名，1243 = 节点表名，1659 = 要素表名；
   - `MAHighways.des` → `Massachusetts Highways / Endpoints / Highways`；
   - `Amarillo Streets.des` → `Amarillo Streets / Amarillo Nodes / Amarillo Streets`；
   - 导入生成的 `Roads.des` → `Roads / Node / **Line**`。
3. 直接验证：

```
tc_add_layer(map="New England Counties", layer="Longgang Roads",
             file="C:\Users\ZZ\TransCAD\Roads.dbd", layer_in_file="Line")
→ {"ok": true, "confirmed": true,
   "layers": ["County","CDF Node Layer","Highway","MAHighways","Amarillo On States","Longgang Roads"]}
```

4. 旁证：`GetLayerInfo("Longgang Roads")` 报文件 `c:\users\zz\transcad\roads.dbd`、表 `Line`；`GetFields` 给 `ID/Length/Dir`；`GetRecordCount` = **17**。

**0.2.1 的修法**：`tc_add_layer` 的第 4 参改为可选，缺省时读 `.des` 解析；显式传错也不再只有一句 (1)——会依次试候选名并回报 `candidates_tried`。配套新增 `tc_geofile_info`（侧文件、锁状态、三槽位名字、建议的 `layer_in_file`）与 `tc_import_shapefile`（导入后直接给出下一步该用的 `layer_in_file`）。

## 3. OpenMap 的格式判断排在锁检查之后

```
OpenMap("C:\Users\ZZ\TransCAD\Roads.dbd", null)   # 该数据正被一张已打开的地图占用
→ File ... is being written to by another user. Please try again shortly.

# 关掉所有地图、把整组拷到别的目录、删掉 .lok 之后
OpenMap("...\_opentest\Roads.dbd", null)
→ OpenMap returned an error. (0)          # 这一步才是格式判断
```

所以 `.dbd` 确实不能开成地图（清单结论成立），但"文件被占用"会伪装成格式问题。0.2.1 为此新增 `kind: file_locked`，hint 写明"先关地图或换目录，僵死实例要重启 TransCAD"。

## 4/5/2. 三条引擎边界（照原样保留，不再硬试）

- **从零建图**：`CreateMap` 真 arity 2，第 2 参要原生 Scope；`Scope` 九种形态全失败（`The Python instance can not be converted to a COM object`；`Scope(None,None)` 是 `float() argument must be...`）；`CreateObject` 未定义；`CreateGeoFile` 不存在。
- **查询**：`SelectByQuery` 第 3 参必须是字符串，然后九种语句体（裸式、方括号、SQL 式、带引号值）全部 `returned an error. (0)`。行句柄因此拿不到，`GetRecordValues` 对任何行号都报 `Invalid row handle`。
- **窗口**：本机 `tcw.exe`（pid 31932）`MainWindowHandle = 0`，自动化服务在后台驱动它，没有可激活的顶层窗口。0.2.0 修过一次误指风险：原来按标题含 "TransCAD" 匹配会命中 DSH 聊天窗口（标题 `TransCAD 插件问题清单 — DeepSeek Harness`），现改为按进程镜像名过滤（`QueryFullProcessImageNameW`，只认 `tcw.exe`），复检 `foreign_windows_matched: 0`。

## 8. 能读的东西比清单说的多，但坐标系确实没通

**可用**（本轮新增实测）：

| 函数 | 实测结果 |
| --- | --- |
| `GetViewNames()` | 返回全部 view 名：`('CDF Node Layer','Highway','MAHighways','Amarillo On States','State','Longgang Network','County')` |
| `GetFileInfo(path)` | `('Roads.dbd','file','read/write','not hidden','not system',4288.0,'December 6, 2026','20:03:22')` |
| `.des` 三槽位 | 图层名/节点表/要素表，见上 |
| `GetDistance(Coord, Coord)` | 可用，但返回原始坐标单位（`Coord(0,0)`→`Coord(34000000,29000000)` 得 190278283.32，即 19.03 度×1e7） |
| `Coord(x, y)` | **要整数、1e-7 度**；`Coord(1.7, 1.45)` 报 `Parameter 1 has wrong type` |

**仍不可用**：`SetCoordSystem`/`SetLayerCoordSystem`/`GetCoordSystem`/`GetLayerNamesInFile`/`GetFileLayers`/`GetGeoFileViews` 全部 `Function undefined.`；`SetProjection("Longgang Network","LatLong")` → `returned an error. (0)`；`GetTableNames(<dbd 路径>)` → `(None,)`；`GetViews(<dbd 路径>)` → `None`。

## 网络分析与 OD 矩阵：函数在，路不通

`createNetwork`(6)、`ShortestPath`(4)、`CreateRouteSystem`(4)、`LocateNearestRecords`(3)、`rh2id`(1)、`GetPoint`(1)、`AddNode`(2)、`AddLink`(3)、`SetRecord`(2)、`SetRecordValues`(3)、`CreateMatrix`(3)、`OpenMatrix`(2-3) 都存在。

实测卡点：

```
createNetwork("NetP", "Longgang Network", "Node", null, null, null)
→ Cannot create file Longgang Network, location might be read-only.
   （换 path 作 arg1/arg4/arg6：arg4/arg6 是 wrong type，arg1 换成路径后仍是同一句）

CreateMatrix("OD_Probe", 3, 3)         → Parameter 1 has wrong type to function CreateMatrix.
CreateMatrix("OD_Probe2", [1,2,3],[1,2,3]) → Parameter 1 has wrong type
OpenMatrix("OD_Probe", null)           → File OD_Probe was not found.
CreateRouteSystem("RS1", null,null,null) → CreateRouteSystem returned an error. (0)
GetPoint("Longgang Network")           → Parameter 1 has wrong type
rh2id(1)                               → Parameter 1 has wrong type
LocateNearestRecords("Longgang Network", Coord(0,0), 1) → Parameter 1 has wrong type
SetRecord("Longgang Network", null)    → ok（类型层通过）
```

结论：**在本机这套迟到绑定桥接里，网络模型与 OD 矩阵建不起来**。可用替代：属性与结构用 `tc_layer_info`/`tc_geofile_info` 读，距离用 `tc_coord_distance`，网络建模在 TransCAD 桌面端做，再用本插件出图与复核。

## 取景：自建坐标的路网怎么看到

自建 `Roads.shp` 的 bbox 是 `0..3.4 × 0..2.9`（局部小坐标），而所有演示底图都是美国经纬度。本版没有取景控制（`SetMapExtents`/`ZoomToLayer`/`ZoomToFull` 全 `Function undefined.`，`ZoomMap` 只按因子围绕窗口中心缩放：`ZoomMap(map, 60)` 之后出图 blank_ratio 0.9939）。

新增 `scripts/relocate_shp.py`：平移几何到可取景的范围，只改坐标与两个包围盒，记录长度不变所以 `.shx`/`.dbf` 原样复制。

```
python scripts/relocate_shp.py --src ...\shp\Roads.shp --dst C:\Users\ZZ\TransCAD\view\Roads_in_view.shp --to -74.9 40.2
→ {"source_bbox":[0.0,0.0,3.4,2.9], "output_bbox":[-74.9,40.2,-71.5,43.1], "records":17, "copied":[".shx",".dbf",".cpg"]}
```

链路验证：导入 `Net2.dbd`（`Net2.bin` 1904 字节，与原件一致）→ `AddLayer` → 叠到 `LOWER48.MAP` → 出图，17 条路段以方格网形式出现在 NY/MA/VT 一带（`_sandbox/audit2/view_overlay_us.png`）。**这是示意位置，不是真实地理。**

## 本轮新踩到的两个坑

1. **`is already in use` / `being written to by another user` 可能是僵死实例。** 导入连续失败三次（含全新路径），杀掉 `tcw.exe`、`tc_reset` 后同一调用立刻成功。归入 `kind: file_locked`，处置：重启 TransCAD，别改数据。
2. **失败导入留残件**：0 字节 `.bin` 与 `.DCB`。重试前先删同名残件，否则继续报占用。

## 复现命令集

```
tc_geofile_info(file="C:\Users\ZZ\TransCAD\Roads.dbd")
  → names{layer_name:"Roads", node_table:"Node", feature_table:"Line"}, layer_in_file:"Line"

tc_open_map(path="...\NESOUTH.MAP")
tc_add_layer(map="New England Counties", layer="Longgang Roads", file="C:\Users\ZZ\TransCAD\Roads.dbd")
  → layer_in_file:"Line", layer_in_file_source:".des feature table", confirmed:true

tc_import_shapefile(shp="C:\Users\ZZ\TransCAD\v2\Net2.shp", dbd="C:\Users\ZZ\TransCAD\v2\Net2.dbd")
  → files_written: 15 个, layer_in_file:"Line"

tc_coord_distance(x1=-749000000, y1=402000000, x2=-715000000, y2=431000000)
  → 147209176.67（原始坐标单位 = 14.72 度）

tc_call(function="createNetwork", args=["NetP","Longgang Network","Node",null,null,null])
  → kind: engine_error, "Cannot create file Longgang Network, location might be read-only."
```
