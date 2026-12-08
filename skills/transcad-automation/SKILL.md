---
name: transcad-automation
description: "TransCAD 自动化绘图与地图生产技能。当任务涉及打开/保存 TransCAD 地图（.map）、把地理数据（.dbd/.bin）加成图层组合成新图、导入 shapefile 建图层、设置地图单位与视野、缩放/重绘、渲染出图（BMP/PNG）、读取图层字段与记录数、或按自然语言任务指示分步完成制图时使用。通过 transcad MCP 工具（tc_*）执行，每一步必须用导出的图像复核。触发词：TransCAD、GISDK、.map、地图、制图、图层、渲染、出图、组合出图、shapefile 导入、路网、OD 矩阵、缩放。"
metadata: { "os": ["win32"], "requires": { "anyBins": ["python", "py"], "pythonPackages": ["pywin32", "pillow"] } }
---

# TransCAD 自动化技能（transcad-automation）

通过 MCP 工具操控本机已安装的 TransCAD（实测：TransCAD 6.0，build 6030）。工具不预加载：会话里先 `tc_status` 确认连接，再 `tc_inspect` 拿到本机真实能力清单。

## 一句话工作原理

TransCAD 的自动化服务器只暴露迟到绑定的 `Function(函数名, ...参数)`。插件把 GISDK 函数名包装成 `tc_*` 工具，**所有调用都用导出的图像复核**——没有像素证据的步骤不算完成。

## 每次任务开始的三步预检

1. `tc_status` — 看 `connected`、`prog_id`、`program.executable`、`maps`（来自 `GetMapNames` 实测）、`search_path`、`units`、`workdir`。
2. `tc_inspect` — 读 `verified_on_this_machine`（能用的）、`argument_contracts_measured`（**参数契约实测值**）、`composition_path`（新图怎么产出）、`rejected_by_this_build`（这版拒绝的）。不要凭记忆调用 rejected 里的东西。
3. 需要新函数时 `tc_signature` — 返回可编程的 arity：`{"exists": true, "min": 4, "max": 5, "expected_args": "4 to 5,"}`。`exists: false` 就是这版没有。

## 先问清"这个版本到底有什么"

`tc_functions` 提供 92 个函数名的矩阵（由资源编译器扫出）：每个函数带 arity、状态
（ready / macro / blocked / untested / undefined）与判据。许下能力承诺前先查它：
`tc_functions(status="ready")` 看已有工具覆盖了什么，`tc_functions(status="blocked")` 看本版拒绝
了什么，`tc_functions(name="ShowTheme")` 看单个函数。散文版：`docs/COVERAGE.md`。

## 能力四档

| 档位 | 内容 | 用法 |
| --- | --- | --- |
| 已验证 | `SetSearchPath` / `SetMapUnits` / `OpenMap`（**仅 .map**）/ `GetMapNames` / `GetMapLayers` / `GetLayerNames` / `GetViewNames` / `GetLayerInfo` / `GetFields` / `GetRecordCount` / `AddLayer` / `ImportShapefile` / `GetFileInfo` / `GetDistance` / `ZoomMap` / `RedrawMap` / `SetWindowSizePixels` / `SaveMapToImage` / `SaveMap` / `CloseMap` | 直接用 `tc_*` 工具 |
| 组合出图（推荐主路径） | 开底图 → `tc_add_layer` 加 `.dbd` 图层 → `RedrawMap` → 出图 → `SaveMap` 另存 | 这是本版"造新图"的唯一可用路径，已端到端验证 |
| 本版拒绝 | `CreateMap`（需原生 Scope，迟到绑定造不出来）、`SelectByQuery`（任何方言都报 syntax）、记录正文读取、`AddAnnotation`、`CreateTheme`、`CreateLegend`、`CreateTable`、几何/样式原语、`CreateMatrix`（第 1 参要 COM 对象）、`createNetwork`/`CreateRouteSystem`（卡在 "location might be read-only"） | 返回引擎原文错误 + `kind`；换路线，别硬试 |
| GUI 兜底（人机混合） | `tc_gui_show`（把隐藏的 `tcFrame` 窗口亮出来，不抢前台）、`tc_gui_capture`（PrintWindow 截图，窗口被盖住也拿得到）、`tc_activate`、`tc_screenshot` | API 不肯做的对话框（建网络、建图、专题图、样式）由人点，插件负责亮窗口 + 截图 + 回读状态 |
| 逃生口 | 其余全部 GISDK 函数 | `tc_signature` 探 arity → `tc_call` 传位置参数；坐标写成 `[x, y]` |
| **宏路线（新，覆盖另一半）** | 宏在 TransCAD 进程内跑，`Scope` / `CreateMap` / `CreateNetwork` / `ShortestPath` / `GetFieldValues` 这些 COM 够不着的函数在这里是一等公民 | `tc_macro_build`（rscc 编译 `gisdk/tc_lib.rsc`）→ `tc_macro("tc_rec_count", ["County"])`；失败时看返回里的 `dialogs` |

## 宏路线要点（2026-12-07 实测）

- 入口是 `Macro(name, ui_database, *args)`，**不是** `RunMacro`（后者回 `Function undefined`）。
- 每次改完 `gisdk/tc_lib.rsc` 要 `tc_macro_build` 重编译，宏才生效。
- 宏里必须 `on Error goto failed` + `failed: return({0,"error"})`，否则运行期错误会弹模态框把调用方挂死。
- **类型错误绕过 `on Error`**，仍会弹框——插件自带看门狗线程会读出框里的原文再点"否"，所以 `tc_macro` 的返回里会出现 `dialogs: [{text: [...]}]`，那就是失败原因（比 message 有用）。
- 文字注记的字体是**一个字符串**：`{"Font name", "Arial|10"}`（竖线连名字与字号，`tcw.exe` 里就有 `Arial|6` 这个字面量），分开传 `{"Font size", …}` 会报 `Font size is not valid.`。但本版即使接受了该选项也不出像素，`"Label"`/`"Symbol"` 类型直接报错——地图上的文字目前不可用，能渲染的注记只有 `{"Points", …}` + `{"Line color"}` + `{"Line width"}` 的线。
- `Coord` 要**整数**（1e-7 度），`Scope(Coord(x,y), zoom, null, null)` 可以造出来；`CreateMap` 第 2 参要**数组**，塞 scope 进去还没找到正确形状（见 `docs/MACRO-ROUTE.md`）。
- `GetRecordCount` / `GetFields` 认的是**视图名**（`County`），不是地图名（`U.S. Counties` → `Cannot find view`）。
- 编译期就是最快的探针：`rscc` 对未知名报 `Unknown function X`，对其他函数报真实 arity——一次编译能扫几十个函数。

## 造新图的正确姿势（组合出图）

`CreateMap` 走不通，但"在既有图上加层再另存"完全可用，实测有效：

```
set_search_path → open_map(底图.map) → add_layer(map, 新层名, 数据.dbd, 视图名, null) → redraw → export_image → save_map
```

三条硬约束（都实测过，错一条就失败）：

1. **第 3 参必须是 `.dbd`**。传 `.bin`/`.shp` 一律报 `Unknown type: .BIN.` / `Unknown type: .shp.`。`.shp` 先走 `tc_import_shapefile` 转成 `.dbd`。
2. **第 4 参是 `.dbd` 内部某个表的名字，不是文件名、也不是图层名**。它记在 `.des` 描述符的第 1659 字节（图层全名在 1140、节点表在 1243）：`MAHighways.des` 里是 `Highways`，导入生成的 `Roads.des` 里是 **`Line`**。传文件名一律 `AddLayer returned an error. (1)`。**这一参现在可以不传**，`tc_add_layer` 会读 `.des` 自动解析；要确认解析结果用 `tc_geofile_info`。
3. **第 5 参必须是 `null`**。`true`/`false`/`0`/`1`/`"yes"` 都报 `Parameter 5 has wrong type`。

选数据集要看地理范围：把哥伦布市的街道加到全国县界底图上，像素差是 0（画不进去，尺度差太远），这不代表实现坏了。**用和底图同一区域的 `.dbd`**，才能得到可复核的 `changed`。

## 把自建的 `.shp` 变成可叠层的图层

```
tc_import_shapefile(shp, dbd)   → 返回 names{layer_name,node_table,feature_table} 与 layer_in_file
tc_open_map(底图)                → tc_add_layer(map, 层名, dbd)      # 第 4 参可省
```

- 导入器把要素表命名为 `Line`（点层是 `Point`、面层是 `Area`），所以「猜视图名」这一步已经不需要了。
- 导入前确认没有同名残件：失败过的导入会留下 **0 字节 `.bin` + `.DCB`**，重试时先删掉，否则继续报 `is already in use`。
- **坐标要落在底图的取景范围内**。`(0,0)–(3.4,2.9)` 这种局部坐标叠到大范围底图上，图层会加进去但一个像素都画不出来。要示意效果时用插件自带的平移脚本，并明确告诉用户这是示意位置：

```
python \path\to\dsh-transcad\scripts\relocate_shp.py 原.shp 新.shp --to -74.9 40.2
```

  它只平移坐标、同步两个 bbox，`.shx`/`.dbf`/`.cpg` 原样复制（记录长度不变），输出带 `warning: geometry was translated for framing only`。

## 从图（瓦片或用户截图）画路网、切小区、做分析

这条链是「用户给一张图或一个地名 → 出小区 + 路网 + 质心 + 流量」。用户自己带来的图（截图、扫描、照片）走 `tc_calibrate_image` 补上配准，其余步骤一字不改：

```
tc_place_resolve(query="天安云谷 深圳")     # 免密钥地名检索（Photon/OSM）→ GCJ-02 + WGS-84 + BD-09 + 候选列表
#   同名地物常见，用 pick 指定索引，用 label 里的街道/城市核对；没有把握就别猜
tc_place_resolve(url=地址栏URL)      # 或从浏览器地址栏解析：百度 @x,y,z 墨卡托 / 高德 lnglat=
tc_fetch_tiles(lon=, lat=, zoom=16, grid=5, out=tiles/area.png)          # 出瓦片 + 同名 .json（含 bounds）
tc_calibrate_image(image=用户.png, bounds="w,s,e,n")                       # 或 pixels=[{lon,lat,px,py},{…}] 两点控制点
tc_raster_to_lines(image=瓦片.png, geo=瓦片.json, out=draw/roads.json)   # 提中心线，出折线 JSON
tc_geo_pixels(geo=瓦片.json, points=[{px:[x,y]}])                        # 像素 ↔ 经纬度（用户点在图上时用）
tc_make_taz(geo=瓦片.json, roads=draw/roads.json, rows=4, cols=4, out=draw/taz.shp)
#   小区边界如果是用户给的（规划图/自己画的 GeoJSON），改传 zones=zones.geojson，行列参数就失效：
#   每个面一片小区，质心取包围盒中心，面积按局部米制投影 + 鞋带公式算（实测 4 个 0.772 km² 象限）
#   分区面一律按 ESRI 方向写出（外环顺时针、洞逆时针），导入后记录数应与 zones 相等：
#   实测 4×4 网格 = 16 条、导入日志无 inside-out。想让面之间留缝再传 gap=0.006（占格边长比例）。
tc_make_taz(from_roads=net.geojson, out=taz/blocks.shp)
#   小区按**真实线网结构**切：路网当平面图，每个有界面（街区）一个小区，
#   边界就是路段本身（不等距、带弯曲 via 都行），质心是面积加权中心、必在块内，
#   连杆接到最近路网顶点。实测 4×4 规则网 → 9 小区；不规则弯曲网 → 9 小区、质心全在块内。
#   不要在真实作业里用规则网格糊过去——网格只是没有路网数据时的占位。
tc_draw_features(source=用户.geojson, map="$map", layer_prefix="Study ")
tc_analysis(network=draw/roads.json, auto_od=10, geo=瓦片.json, base=瓦片.png, out=draw/a.json)
```

配准两条路：知道图的四至就传 `bounds`；只知道两个地物的坐标就传两个控制点，脚本用最小二乘拟合并回报 `residual_degrees`（正北朝上是前提，图被旋转/倾斜时残差会变大而不是悄悄歪掉）。实测两点拟合残差 `1.4e-14` 度，`degrees_per_pixel` 与原拼图完全一致。

**要自己画线时**：在图上按像素给折线，交给 `tc_geo_pixels(lines=[[{px:[x,y]},…],…], out=draw/hand.geojson)`，它写成经纬度 GeoJSON，再用 `tc_draw_features` 变成图层。实测两条像素折线 → `Hand line` 图层 `confirmed: true`。这条路覆盖自动提线抓不到的东西（立交、地下段、用户自己知道的线）。

**地名怎么变成坐标**：默认用 `tc_place_resolve(query="…")`——它走 Photon（OSM，免密钥），直接给出候选与三套坐标，不需要浏览器也不需要人工点选。三家中文地图的站内检索都拿不到坐标（高德返回 punish 滑块页、百度检索能出结果但点击触发滑块、腾讯缺 key、Nominatim 不通），所以只在需要精确到"某小区某一期"时才回落到人工：人在自己浏览器里打开该小区，把带 `lnglat=` 的高德链接交给 `tc_place_resolve(url=…)`。

换算必须成套：GCJ-02 给高德瓦片、WGS-84 给 GPS/OSM、BD-09 给百度，混用会让研究范围偏几百米（GCJ 与 WGS 差约 600 m）。OSM 检索结果是 WGS-84，插件已自动换算成 GCJ-02，但自己传 `lonlat` 时要指明 `datum`。

百度检索 URL 里的中心点是**视图中心**（多个结果被拉平后的位置），不一定就是 POI 本身——实测它给的 `22.5335` 与真实小区差 14 km，而 Photon 给的 `22.6633` 才对。同名地物也多（`天安云谷` 在坂田与新湖各有一个），用 `pick` 明确指定并用 `label` 核对街道。

- 瓦片用 `scripts\fetch_tiles.py`（高德 `style=6` 卫星、`style=8` 路网），它写出的 `.json` 里带 bounds 与 `pixel_size`，**这就是配准**：不需要 GCP，像素线性映射到经纬度。实测 z16 每像素 `2.1458e-05°`（东西）。
- `tc_raster_to_lines` 的 `close` 决定「一条路的两条描边是否并成一条」：城市图用 2，细线图用 1。参数不改就出 800+ 条碎片，看着像画完了其实没连上。
- `tc_raster_to_lines` 的 `mask` 要跟底图配对：`roads` 抓浅色路网底图，卫星影像用 `dark`。同一张卫星瓦片实测 `roads` 只出 9 条、`dark` 出 367 条——配错会误判「提不出线」。
- `tc_analysis` 默认 `snap_m=15` 把折线端点并成节点；不并的话每条折线是独立连通分量，Dijkstra 找不到路，结果会是**「0 条链路被赋值」而不报错**——必须看 `link_trips_assigned`。
- `tc_draw_features` 按几何族拆成 `_point/_line/_area` 三套 shapefile，因为一个 shapefile 不能混几何类型；每族单独成层，方便分级配色。
- 自写 shapefile 只有三点会致命：`PolyLine`/`Polygon` 每条记录开头必须带 **4 个 double 的 bbox**（缺了 TransCAD 弹模态框，表现为导入超时）、`.shp` 头长度是 **总字节/2**、DBF 字段名槽位是 **11 字节**。

## 任务 → 步骤的分解法

把自然语言任务拆成「设置环境 → 开图 → 加工 → 出图 → 存盘」，写成 `tc_plan_run` 的 steps。每步只做一件事，任何产出图像/文件的步骤都带 `expect`。

```json
{
  "stop_on_error": true,
  "steps": [
    { "id": "path", "tool": "set_search_path", "args": { "paths": "D:\\transcad-data" }, "expect": { "ok": true } },
    { "id": "units", "tool": "set_units", "args": { "units": "Miles" }, "expect": { "ok": true } },
    { "id": "open", "tool": "open_map", "args": { "path": "D:\\transcad-data\\NESOUTH.MAP" }, "expect": { "ok": true } },
    { "id": "base", "tool": "export_image",
      "args": { "map": "$map", "path": "D:\\TransCAD\\export\\base.png", "width": 1100, "height": 760 },
      "expect": { "min_colors": 50, "non_blank_ratio": 0.02 } },
    { "id": "add", "tool": "add_layer",
      "args": { "map": "$map", "layer": "MAHighways", "file": "D:\\transcad-data\\MAHighways.dbd", "layer_in_file": "Highways" },
      "expect": { "ok": true } },
    { "id": "render", "tool": "export_image",
      "args": { "map": "$map", "path": "D:\\TransCAD\\export\\composed.png", "width": 1100, "height": 760 },
      "expect": { "file_exists": true, "min_colors": 5000, "non_blank_ratio": 0.02, "changed": true } },
    { "id": "save", "tool": "save_map", "args": { "map": "$map", "path": "D:\\TransCAD\\export\\result.map" },
      "expect": { "file_exists": true, "min_bytes": 1000 } }
  ]
}
```

**用 `$map` 而不是手抄地图名。** 同一次会话里重复打开同名 `.map`，TransCAD 会给出 `U.S. Counties:2`、`U.S. Counties:3` 这样的后缀。`$map`、`$view`、`$artifact` 自动取上一步的真实产物；也可以用 `$<step id>` 取某一步的结果。`tc_open_map` 默认 `reuse: true`，命中已开窗口就不再堆新窗口。

`tc_plan_run` 会逐步计时、逐步校验、失败即停（`stop_on_error: false` 可继续），并把整次运行写成 `journal_dir/run-<id>.json`。**把这个 journal 路径回报给用户**，它是可复现的证据。

## `expect` 是契约，不是注释

- 合法键只有 7 个：`ok`、`file_exists`、`min_bytes`、`min_colors`、`non_blank_ratio`、`min_size`、`changed`。
- **写错键名会当场判失败**，报错里列出全部合法键（防止 `not_error` 这类拼写被当成通过）。
- 纯状态步骤（`set_search_path`、`set_units`、`open_map`、`add_layer`、`zoom`、`redraw`、`close_all_maps`、`gui_show`）没有文件产物，用 `{"ok": true}` 校验；对它们写 `min_bytes` 会明确报「这一步没有产物」。

## 错误分类（`kind`），别只看 message

失败返回一律是扁平结构：`{ok: false, kind, message, hint, function, code, arguments}`。同一个 COM 码 `-2147352567` 会承载完全不同的故障，靠 `kind` 分辨：

| kind | 含义 | 处置 |
| --- | --- | --- |
| `undefined_function` | 这版没有这个 GISDK 函数 | 换函数，别再试 |
| `wrong_arity` | 参数个数不对（message 带 `Expected 4 to 5`） | 按 `tc_signature` 的 min/max 补参 |
| `wrong_argument_type` | 参数个数对、类型错（`Parameter 4 has wrong type`） | 看 `arguments` 里发出的摘要，换类型 |
| `missing_required_argument` | 引擎要 GISDK 具名参数（如 `CreateTable`） | 位置式调用供不上，换路线 |
| `missing_scope` | `CreateMap`/`Scope` 缺原生 COM 对象 | 改用组合出图 |
| `unsupported_file_type` | 扩展名不被这个入口接受 | 先转换格式，或换入口 |
| `missing_file` | 路径不存在，或 .map 引用的数据文件找不到 | 先 `tc_set_search_path` |
| `file_locked` | 表文件被别的进程/已开地图占着（`is already in use` / `being written to by another user`） | 重启 TransCAD、删 0 字节残件后重试 |
| `query_syntax` | `SelectByQuery` 语义层不可用 | 别写查询，改读元数据 |
| `invalid_row_handle` | 行句柄无效（句柄须来自选中集） | 记录正文读不到，交给桌面端 |
| `engine_rejected` | 引擎接受了参数但拒绝执行（`AddLayer returned an error. (1)`） | 核对视图名/图层是否存在 |
| `engine_error` | 未分类的引擎失败 | 读原文 + `arguments` 定位 |
| `not_connected` | COM 没连上 | `tc_reset` 后重试 |

## 复核规则（硬性）

- 每个 `export_image` 必须带 `expect`；推荐下限：`min_colors >= 200`、`non_blank_ratio >= 0.05`、`min_size` 与请求尺寸一致（允许 2px 误差）、`file_exists`。
- 只比较「文件存在」不算复核：空白位图同样存在。空白图的特征是 `distinct_colors <= 2`。
- 连续两步都出图时，第二步加 `"changed": true`，用像素差证明画面真的变了（组合出图的成败就看这个）。
- 想单独复查已有图片用 `tc_verify_image`（支持 `previous` 做差分）。

## 已知坑（都是实测）

- **长度单位必须成套**：`tc_analysis` 的输出曾经把「米」当「公里」写进 `LEN_KM`/`total_km`（已修）；判断是否正常，用 `tc_raster_to_lines` 的 `total_km` 交叉核对——两个独立产物的总长应同量级（实测 14.7 km 对 15.4 km）。

1. **必须先 `RedrawMap` 再 `SaveMapToImage`。** 不重绘导出的是一张全白位图，且文件大小一模一样——最容易被当成「成功」。
2. **开图前设 search path。** 否则报 `Cannot find geographic file "…\xxx.Cdf"`；TransCAD 自带的 `InitialMap.map` 就引用了不存在的 CCData 目录。
3. **`OpenMap` 只吃 `.map`。** `.shp`/`.dbd`/`.bin` 都报 `OpenMap returned an error. (0)`；要加数据用 `tc_add_layer`。注意 `.dbd` 被占用时先报的是 `is being written to by another user`（锁检查在格式校验之前），别把它当成"支持 .dbd"。
4. **`ZoomMap` 的第二个参数是数值**（如 `0.5`，小于 1 是放大）。传 `"Full"` 报 `Parameter 2 has wrong type`。没有 `SetMapExtents` 这类函数，`ZoomMap(map, 60)` 会把画面缩到几乎全空。

   **取景用 `tc_frame_layer(layer)`**：它走 `GetLayerScope` + `SetMapScope`，是唯一不用算投影的定位方式（实测 `tc_frame_layer("Highway")` 后出图 151 212 字节、3 047 色、blank 0.47）。要按中心点取景用 `tc_zoom_scope(x, y, width, height)`——**坐标单位跟随地图投影**：投影地图是英尺/米，经纬度地图是 1e-7 度；传错量级的点会得到 `you have entered a point that is not valid`。

   7. **在图上画线用 `tc_annotate_line(map, points=[x1,y1,x2,y2], color=[r,g,b], width)`**：走宏里的 `AddAnnotation "Polyline"`，COM 路线永远只会回 `error (0)`。三个实测约束——`Points` 必须是 `Coord` 对象（传 `{x,y}` 数组报 `must be of type coordinate`）、地图参数必须写成 `Map|窗口名`（空首参不报错但画不到导出图里）、`ColorRGB` 是 0–65535 通道（工具会把 0–255 自动 ×257；直接传 255 会得到近黑色）。画完 `tc_export_image` 才能看到，注解不会写进 `SaveMap` 的 .map。

   8. **最短路用 `tc_route(layer, node_layer)`**：一次调用完成 `createNetwork` → 取节点 → `ShortestPath` → `PathCoords` → 把路径画成红线。实测 `tc_route(layer="Highway", node_layer="CDF Node Layer")` 返回 `distance 13632472.0 / links 40 / nodes 901`。两个坑：`createNetwork` 要求链接层是当前层，且第 1 参必须留空（写 `"Map|名字"` 报 `Could not load set`）；宏里**不要用块式 `if ... then`**——`if nc <= 0 then` 在 `nc = 901` 时也会进分支，曾让我误判"节点层为空"好几轮。终点目前取节点层首尾节点（宏参数传进来的 `Coord` 不生效，字面量 `Coord(0,0)` 才找得到节点）。
5. **窗口尺寸受桌面限制**：客户区比请求少 1–2 像素（`min_size` 已内置 ±2px 容差）；超过桌面工作区时结果给出 `clamped: {requested, actual, desktop, reason}`。看到 `clamped` 就按 `actual` 重写 `min_size`。
6. **图层名来自 `.map`/`.dbd` 内容，不是文件名。** `DISPLAY.MAP` 打开后地图名是 `U.S. Counties`，图层是 `County / Highway / Place / Railroad …`。用 `tc_list_layers` 拿真实名字。
7. **相对路径落到 `tc_status.workdir`**（由 `TRANSCAD_WORKDIR` 或 `~/.dsh/transcad.json` 决定，本机是 `C:\Users\ZZ\TransCAD`），不落到 MCP 进程的 cwd。结果里的 `path_info` 会写清 `requested/resolved/base/rebased_from_cwd`；`outside_workdir: true` 表示写到了该目录之外。要写到别处就给绝对路径。
8. **记录正文读不到。** `GetRecordValues` 要行句柄，句柄来自 `SelectByQuery`，而后者语义层全废。`tc_records` 会如实返回 `ok: false` + `kind: invalid_row_handle`，字段名与条数仍然可读（`tc_layer_info`）。
9. **`tc_status.maps` 是真的窗口列表**（`GetMapNames`），不是插件自己记的账；`current_layers` 只是当前工作地图的层。
10. **本机 TransCAD 的窗口默认是隐藏的**（`tcw.exe` 被自动化服务在后台启动）。`tc_activate` 因此常报 `window_not_found`——不是没窗口，是没显示。用 `tc_gui_show` 亮出来（`ShowWindow` + `SWP_NOACTIVATE`，不抢前台），再用 `tc_gui_capture`（`PrintWindow`，窗口被盖住也能截到）取证。两者都只认 `tcw.exe` 进程的顶层窗口，不会去动标题里恰好含 "TransCAD" 的其他程序。
11. **`tcFrame` 没有菜单栏**（`GetMenu` 为 null），`ShowDbox` 从 COM 客户端调会返回 `0x80010105 RPC server is busy`，`RunUIMacro`/`RunMacro` 也不是 GISDK `Function`。所以「全自动点对话框」不成立；正确姿势是插件亮窗口 → 人点 → 插件用 `GetViewNames`/`GetMapLayers`/`tc_export_image` 回读。
12. **`is already in use` 是僵死的 TransCAD 实例在占表。** 同一句也会用 `being written to by another user` 出现。实测：把 `tcw.exe` 杀掉、`tc_reset` 后，同一个导入调用立刻成功。遇到这个 `kind: file_locked` 先重启 TransCAD，别去改数据。
13. **失败导入会留下 0 字节 `.bin` + `.DCB` 残件。** 重试前先删掉同名的这些残件，否则它继续报占用。
14. **`Coord` 要整数、量纲是 1e-7 度**：`Coord(37757563, -122437162)` = 37.757563, -122.437162；`Coord(1.7, 1.45)` 报 `Parameter 1 has wrong type`。`GetDistance(Coord, Coord)` 可用（`tc_coord_distance`），但返回的是原始坐标单位，经纬度数据要除 1e7 才是度。
15. **同一 `.dbd` 第二次加进另一张图时，层名沿用第一次的**（实测要 `Net2 On States` 却得到 `Longgang Network`），所以 `confirmed` 会是 `false`——按返回的 `layer` 为准。
16. **手写 shapefile 有两处必错点**：`.shx` 的记录长度要把 4 字节部件索引算进去；dBASE 头有 **20** 个保留字节（写 17 会让字段描述表整体前移 3 字节，字段名读成 `M`/`SS`/`UME` 碎片，TransCAD 只回一句 `ImportShapefile returned an error. (0)`）。`scripts/make_routes.py` 的 `check_set()` 会自校验，别再复制粘贴那套字节拼接。

## 典型任务的落地写法

**「把某张地图渲染成图给我看」**
`tc_status` → `tc_set_search_path` → `tc_open_map` → `tc_export_image(带 expect)` → 回报图片路径与像素统计。

**「在这张图上加某某数据，做成新图」**
`tc_open_map(底图)` → `tc_add_layer(map, 层名, 数据.dbd)` → `tc_redraw` → `tc_export_image(带 changed: true)` → `tc_save_map(新路径)`。像素没变就说明数据集与底图不在同一尺度/区域。

**「我自建的路网画不出来」**
先 `tc_geofile_info` 看 `names`/`candidates`（第 4 参该传什么一目了然）→ `tc_add_layer` 不传第 4 参让它自动解析 → 出图带 `changed`。像素没变时对比 `.shp` 的 bbox 与底图范围：坐标在 `(0,0)` 附近的局部数据需要 `scripts/relocate_shp.py` 平移后才能看见（示意位置，要跟用户说明）。

**「按我给的线路把路网画到底图上」**
一条命令：`tc_draw_network(spec=路网.json, map="$map", layer_prefix="Route ")` → 它把 JSON 编译成 shapefile、逐组 `ImportShapefile`、再逐组 `AddLayer`（第 4 参自动解析）。spec 里 `nodes{名:[经度,纬度]}`、`links[{id,from,to,via[[经度,纬度]…],klass,lanes,volume,capacity,speed}]`；`split_by:"klass"` 按等级拆文件。坐标必须写**度**：内部会把度原样写进 shapefile（`coordinate_scale` 回显 1.0）；传 `coord_scale=1e7` 会得到 1e9 量级坐标、导入后 0 条记录。加完层会**自动 frame 到最后一个新图层**（`frame:false` 保留原视图），所以「一次 draw + 一次 export」就能看到几何——不 frame 时导出的是底图，字节数会和加层前一模一样。

**「要做连通性/最短路/OD 矩阵」**
`createNetwork`/`CreateMatrix`/`ShortestPath` 在本版都停在参数类型或建文件阶段（`Cannot create file …, location might be read-only`）。走 GUI 兜底：`tc_gui_show` → 人在 Network ▸ Create Network 里建网络 → 插件用 `tc_get` 回读 `GetViewNames`/`GetFields`/`GetRecordCount` 确认，再 `tc_export_image` 出图复核。

**「放大到某区域再看」**
在 plan 里插入若干 `zoom` 步（相对缩放），每步后 `redraw`，最后一步 `export_image` 带 `changed: true`。本版没有按范围缩放，只能相对缩放。

**「看看这个图层有什么数据」**
`tc_layer_info(layer)` 给字段与记录数；`tc_records(layer, limit)` 会明确告诉你记录正文能不能读。

**「这个函数到底能不能用」**
`tc_signature(fn)`：`exists: false` = 这版没有；`exists: true, min/max` = 能调，按这个 arity 传参。

## 交付清单

完成一次制图任务时向用户交代：① 打开的 `.map` 与地图名、加了哪些层（含 `layer_in_file` 的来源）；② 执行的步骤序列（journal 路径）；③ 出图路径 + 像素统计（尺寸/颜色数/空白比/与前一张的差异）；④ 若某步被本版能力拒绝，写明 `kind`、拒绝原文与替代路线；⑤ 用了 GUI 兜底时，写明哪些动作是人做的、插件验证了什么。

9. **Point-to-point routing needs `R2I` and a small radius.** `tc_route_between(x1, y1,
   x2, y2)` snaps each point to the nearest node within 5 miles. Two traps behind it:
   macro arguments arrive as Reals and `Coord` wants Integers (so `Coord(x1, y1)` finds
   nothing while `Coord(R2I(x1), R2I(y1))` works), and a huge snapping radius returns
   every node in storage order, which silently makes the point meaningless. To learn what
   a point on the current map looks like, run `tc_macro("tc_nodes_probe",
   ["<node layer>"])` and read `Lon`/`Lat` off the returned coords — they are 1e-7 degrees
   and the coord object has no `x`/`y` properties.

10. **A drawing can start from nothing now.** `tc_create_map(name, x, y, width, height)`
    opens an empty map, then `tc_add_layer` puts data in it. The recipe is
    `CreateMap(name, {{"Scope", Scope(Coord(x, y), w, h, 0)}})`: one level of nesting, the
    scope's trailing `0`, and integer coordinates in the map's own units (1e-7 degrees on
    lat/long, so Boston is `-71060000 / 42360000`). Frame the result before judging it - a
    fresh 40 000-unit window around Boston is 99.9% blank simply because the data is not
    in view; `tc_frame_layer` or a 300 000-unit `tc_zoom_scope` shows the network.


10. **Matrices**: `tc_matrix_cell` reads one cell of a `.mtx`; row and column are the file's
   String ids, so `"1"` works and `1` answers `Expected String, found Integer`. Opening a
   matrix is `OpenMatrix`, but a value needs `CreateMatrixCurrency(matrix, null, null, null,
   null)` first - that function takes the opened matrix as argument 1, not a name.
- Matrix write: `tc_matrix_set(path, row, column, value)` builds a currency object and returns `previous`/`now` as self-evidence. Row and column are String ids from the file. `if ... then ... endIf` does not compile in this build (`Unknown function endIf`); only the single-line `if` works.
- Record values are readable: `tc_layer_records(layer, limit=10)` returns the field list plus one value row per record, and without `x`/`y` it searches from the layer's own scope centre. The chain is `LocateNearestRecords` (yields record **handles**) → `SetRecord(, rh)` → `GetRecordValues(layer, rh, null)`; handing it a row *number* is what answered `Invalid row handle: 1`. Block syntax in the macro dialect is `if ... then do ... end` and `for i = 1 to n do ... end` - `endIf` is not a keyword here.
- Geometry can leave the map: `tc_export_shapefile(layer, path)` writes `.shp` + `.shx` and reports `shapes`/`shape_type`/`bbox` read back from the file. On this build it writes **no `.dbf`** (`attributes_written: false`). Pass `rewrite: true` and the tool also writes `<name>_rw.shp/.shx/.dbf/.cpg` through `scripts/shp_rewrite.py` - that set **is** importable (`tc_import_shapefile` then `tc_add_layer`), verified with a 1329-record round trip. A missing destination folder is created for you.
- Shapefile records carry `numparts` **and** `numpoints` before the part-index table. Both used to be missing in this project's writer, so TransCAD imported the files as empty tables while still reporting success - `213516 - 208200 = 4 x 1329` bytes was the tell. Always check `record_count` after an import, never the `ok` flag alone.
- `already in use` on a brand-new `.dbd` is a map handle, not that file: `tc_close_all_maps` first; killing `tcw.exe` costs a relaunch that can block later calls.
- 导出图：tc_export_image 按扩展名直写 PNG/JPEG/GIF/TIFF/BMP（PNG 比 BMP 小两个数量级，不再经 Pillow 转码）；EMF 不支持。
- 文字注记在本版不出像素（8 种字号键全被拒，"Arial|40" 虽返回 drawn 但导出图逐字节不变）；标题/标注请在导出后用 PIL 合成。
- 图面文字：TransCAD 的 `AddAnnotation` 文字不出像素、版面图元也不可达；标题与注记改用 `tc_image_text` 在导出的 PNG 上合成（`font="msyh"` 可写中文，返回里会写明实际用到的字体文件）。
- 分级配色走 `tc_style_overlay`：层本身改不了样式（`SetLineStyle`/`SetLineWidth` 被拒），且导入后只剩 ID/Length/Dir，所以宽度与颜色在画布上合成。`style=class` 一等级一色、`style=volume` 按流量渐变并加宽、`style=vc` 出通行能力图；叠瓦片底图用 `base` + `geo`，只给 `bbox` 就自建画布，图例与标题随图输出。实测 12 条线：class 改 38 266 px、vc 改 64 425 px。
- `tc_make_taz` / `tc_analysis` / `tc_style_overlay` 三个入口都**直读 GeoJSON 真实线网**（`FeatureCollection` + `LineString`/`MultiLineString`），属性名不区分大小写（`LANES`/`Vol`/`Class`）。所以真实路网文件原样传入即可，不必先转成插件的 nodes+links 格式。
- 矩阵：`tc_matrix_create(ids=["1"…"6"], values=[36 个数], out=…)` 复制 `Tutorial\ASSIGN.MTX` 后一次写满 n×n（实测 36 格、回读逐格相同）。id 必须是模板里已有的标签，不是位置；没有 `ids` 的矩阵仍然建不出来。
- 底图脏了就隐藏图层：`tc_set_layer_visibility(layer="Highway", visible=false, map=…)` 会顺带 `RedrawMap`。**隐藏本身不重绘就导出，字节数一模一样**——这正是它过去看起来无效的原因。`DropLayer` 第二参永远被拒，删除图层这条路不通。

### 画一个面要素的轮廓（v0.21.0 新增）

- `tc_area_draw(map, layer, id, frame=true)`：取该记录的环几何并画成注记，返回顶点数与句柄；
  实测 `County` 8325 → 20 个顶点、句柄 5，导出图上是橙色县界轮廓。
- 用完要 `tc_area_drop(map, handle)` 清掉——注记句柄是**整数**，不是名字
  （传名字回 `Expected Integer, found String.`）。
- 这条通道只对**面**要素成立；线/点记录的通用几何读取函数在本版不存在，
  要几何就 `tc_export_shapefile(rewrite=true)`。
- 版本覆盖度随时查：`tc_functions(status="ready")`（当前 92 个名字里 48 个直接可用）。

## 出成品图（不用版面图元）

`examples/finished-map.json` 是"取景 → 导出 → 写字"的一条完整计划，直接 `tc_plan_run` 即可。
三步要点：`tc_frame_layer` 先把视野落到图层范围；`tc_export_image` 按扩展名直出 PNG；
`tc_image_text` 用 `font="msyh"` 写中文标题（`arial` 写英文副标题），`y` 取接近图高即可压脚注。
不要改用 `CreateFigure`（会挂死引擎）或 `SaveLayoutToImage`（进程崩溃），
也不要为了加标题去调 `PrintMap`（会真的发打印任务）。

**导出数值**：`tc_export_table` 直接落 CSV（UTF-8 带 BOM，Excel 中文表头不乱码）。
`kind="layer"` 抓图层属性（`layer`、`limit`、可选 `x`/`y`），`kind="matrix"` 抓矩阵单元格
（`source`、`rows[]`、`columns[]`）。注意 `tc_layer_values` 返回的行是 `[字段名, 值]` 对数组，
不是扁平值数组；矩阵文件不存在时看返回里的 `dialogs`，顶层 message 只有一句泛化错误。

**导入不会带属性**：	c_import_shapefile 的第三参传字段数组与传 null 结果完全相同，生成的表永远是 ID/Length/Dir（1329 条记录两种导入一致）；属性只存在于 .dbf 里供外部 GIS 用，TransCAD 内部要用的量必须重新计算或用 	c_export_table 导出核对。
