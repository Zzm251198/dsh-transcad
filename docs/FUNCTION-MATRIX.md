# TransCAD 功能可用性矩阵

> 由 `_sandbox/capability_sweep.py` 逐函数实测生成，每个函数一个子进程，避免一次坏调用污染整张表。
> 判定口径：**引擎真的返回结果**才算可用；报错按引擎原句归类，不按函数名猜。

## 一句话结论

共测 66 项 GISDK 入口，其中 **28 项可用（42%）**。读取与出图这条线基本齐全，建模这条线（建图、建网、矩阵、专题图、几何原语）被引擎或本桥接方式挡住，插件对这些一律显式报错，不假装成功。

## 汇总

| 判定 | 数量 | 含义 |
| --- | --- | --- |
| 可用 | 28 | 引擎接受该调用并返回结果，插件有对应工具或可经 `tc_call` 直接使用。 |
| 不存在 | 14 | 本版 TransCAD 6.0 的 GISDK 里没有这个函数名（引擎回 `Function undefined.`），任何包装都无从调用。 |
| 引擎拒绝：参数类型 | 11 | 函数要求 view / coord / array 之类的 GISDK 内部对象，桥接侧造不出来，传元组或数字会被判 `Parameter N has wrong type`。 |
| 引擎拒绝：其他 | 8 | 引擎报错但不属于以上类别。 |
| 引擎拒绝 | 3 | 参数形态通过检查，引擎仍返回 `xxx returned an error. (0)`，语义层不可用。 |
| 引擎拒绝：需要原生 Scope | 1 | 函数要求一个原生 COM `Scope` 对象作参数；迟到绑定只能传字符串/数字，`Scope(...)` 各形态都回 `The Python instance can not be converted to a COM object`。 |
| 不稳定 | 1 | 同一条调用两次结果不同（一次成功、一次 `returned an error. (0)`），不能作为可靠能力依赖。 |

## 连接与程序

| 函数 | 判定 | 依据（引擎原句或返回） |
| --- | --- | --- |
| `GetProgram` | 可用 （arity 0） | `('C:\\Program Files (x86)\\TransCAD 6.0\\tcw.exe', 'TransCAD', 'Full', 6030, 6.0, 1, 32)` |
| `GetMapNames` | 可用 （arity 0） | `('New England Counties:72', 'New England Counties:71', 'New England Counties:70', 'New England Counties:69', 'New England Counties:68', 'New England C` |
| `GetLayerNames` | 可用 （arity 0） | `('County', 'CDF Node Layer', 'Highway')` |
| `GetViewNames` | 可用 （arity 0） | `('CDF Node Layer', 'Highway', 'County')` |
| `SetMapUnits` | 可用 （arity 1） | `None` |
| `GetMapUnits` | 可用 （arity 1） | `Miles` |
| `SetSearchPath` | 可用 （arity 1） | `None` |

## 文件与地图

| 函数 | 判定 | 依据（引擎原句或返回） |
| --- | --- | --- |
| `OpenMap` | 可用 （arity 2） | `New England Counties:79` |
| `SaveMap` | 可用 （arity 2–3） | `None` |
| `SaveMapAs` | 不存在 | `Function undefined` |
| `CreateMap` | 引擎拒绝：需要原生 Scope （arity 2） | `An initial scope must be specified to create a map.` |
| `OpenTable` | 引擎拒绝：其他 （arity 3–4） | `Required argument 'table type' is missing.` |
| `ImportShapefile` | 可用 （arity 3） | `None` |
| `ExportShapefile` | 可用 （arity 3） | `None` |
| `GetFileInfo` | 可用 （arity 1） | `('civic_zones.dbd', 'file', 'read/write', 'not hidden', 'not system', 4589.0, 'December 7, 2026', '0:29:54')` |
| `GetTableNames` | 可用 （arity 1） | `('', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '', '` |
| `CreateGeoFile` | 不存在 | `Function undefined` |
| `CloseMap` | 可用 （arity 1） | `None` |
| `CloseAllMaps` | 不存在 | `Function undefined` |

## 图层

| 函数 | 判定 | 依据（引擎原句或返回） |
| --- | --- | --- |
| `GetMapLayers` | 可用 （arity 2） | `(('County', 'CDF Node Layer', 'Highway'), -1, None)` |
| `AddLayer` | 可用 （arity 4–5） | `Probe Zone` |
| `GetLayerInfo` | 可用 （arity 1–2） | `(2, 'FFB', 'C:\\Users\\ZZ\\Desktop\\插件\\_sandbox\\transcad-data\\Nesouth.BIN', None, 'ID', 13, None, None, None, 'c:\\users\\zz\\desktop\\插件\\_sandbox` |
| `SetLayer` | 可用 （arity 1） | `None` |
| `GetLayer` | 可用 （arity 0） | `County` |
| `DeleteLayer` | 不存在 | `Function undefined` |
| `RenameLayer` | 引擎拒绝：参数类型 （arity 3） | `Parameter 3 has wrong type to function RenameLayer.` |

## 字段与记录

| 函数 | 判定 | 依据（引擎原句或返回） |
| --- | --- | --- |
| `GetFields` | 可用 （arity 2） | `(('ID', 'AREA', 'DATA', 'State', '[County Name]', 'Population', 'Families', 'Households', 'Male', 'Female', 'White', 'Black', '[Am.Indian/Esk./Aleut]'` |
| `GetRecordCount` | 可用 （arity 2） | `27` |
| `GetRecordValues` | 引擎拒绝：其他 （arity 3） | `Invalid row handle: 1.` |
| `GetFieldValues` | 引擎拒绝：参数类型 （arity 2） | `Parameter 1 has wrong type to function GetFieldValues.` |
| `AddRecord` | 引擎拒绝 （arity 2） | `AddRecord returned an error. (0)` |
| `AddRecords` | 引擎拒绝：参数类型 （arity 4） | `Parameter 3 has wrong type to function AddRecords.` |
| `SetRecord` | 可用 （arity 2） | `None` |
| `CreateTable` | 引擎拒绝：其他 （arity 4–5） | `Required argument 'Type' is missing.` |
| `AddField` | 不存在 | `Function undefined` |

## 选择与查询

| 函数 | 判定 | 依据（引擎原句或返回） |
| --- | --- | --- |
| `SelectByQuery` | 引擎拒绝：其他 （arity 3–4） | `Query has incorrect syntax.` |
| `SelectAll` | 不稳定 （arity 1） | `one probe returned 27 (selected count), the next identical call answered SelectAll returned an error. (0) - not dependable` |
| `SelectByPoint` | 不存在 | `Function undefined` |
| `GetSelection` | 不存在 | `Function undefined` |

## 网络与路径

| 函数 | 判定 | 依据（引擎原句或返回） |
| --- | --- | --- |
| `CreateNetwork` | 引擎拒绝：其他 （arity 6） | `Invalid layer type.` |
| `ShortestPath` | 引擎拒绝：参数类型 （arity 4） | `Parameter 1 has wrong type to function ShortestPath.` |
| `CreateRouteSystem` | 引擎拒绝 （arity 4） | `CreateRouteSystem returned an error. (0)` |
| `LocateNearestRecords` | 引擎拒绝：参数类型 （arity 3） | `Parameter 1 has wrong type to function LocateNearestRecords.` |
| `GetDistance` | 引擎拒绝：参数类型 （arity 2） | `Parameter 1 has wrong type to function GetDistance.` |

## 矩阵与 OD

| 函数 | 判定 | 依据（引擎原句或返回） |
| --- | --- | --- |
| `CreateMatrix` | 引擎拒绝：参数类型 （arity 3） | `Parameter 1 has wrong type to function CreateMatrix.` |
| `OpenMatrix` | 引擎拒绝：其他 （arity 2–3） | `File Probe Mat was not found.` |
| `GetMatrixNames` | 可用 （arity 0） | `None` |
| `SaveMatrix` | 不存在 | `Function undefined` |

## 专题图与注记

| 函数 | 判定 | 依据（引擎原句或返回） |
| --- | --- | --- |
| `CreateTheme` | 引擎拒绝：其他 （arity 5） | `Invalid classification method.` |
| `CreateLegend` | 引擎拒绝：参数类型 （arity 3） | `Parameter 2 has wrong type to function CreateLegend.` |
| `AddAnnotation` | 引擎拒绝：参数类型 （arity 3） | `Parameter 3 has wrong type to function AddAnnotation.` |
| `SetLineStyle` | 引擎拒绝：参数类型 （arity 2） | `Parameter 2 has wrong type to function SetLineStyle.` |
| `SetLineWidth` | 可用 （arity 2） | `None` |
| `SetMarkerStyle` | 不存在 | `Function undefined` |
| `SetAreaStyle` | 不存在 | `Function undefined` |

## 渲染与窗口

| 函数 | 判定 | 依据（引擎原句或返回） |
| --- | --- | --- |
| `RedrawMap` | 可用 （arity 1–2） | `None` |
| `ZoomMap` | 可用 （arity 2） | `None` |
| `SetWindowSizePixels` | 可用 （arity 3） | `None` |
| `SaveMapToImage` | 可用 （arity 4） | `None` |
| `PrintMap` | 引擎拒绝：参数类型 （arity 1） | `Parameter 1 has wrong type to function PrintMap.` |
| `SetMapExtents` | 不存在 | `Function undefined` |
| `ZoomToLayer` | 不存在 | `Function undefined` |
| `SetProjection` | 引擎拒绝 （arity 2） | `SetProjection returned an error. (0)` |

## GUI 与宏

| 函数 | 判定 | 依据（引擎原句或返回） |
| --- | --- | --- |
| `ShowDbox` | 引擎拒绝：其他 （arity 1） | `(-2147417851, '服务器出现意外情况。', None, None)` |
| `RunMacro` | 不存在 | `Function undefined` |
| `RunUIMacro` | 不存在 | `Function undefined` |

## 不能用的部分，原因归成四类

1. **函数不存在**：`CreateGeoFile`、`CreateLayer`、`CreatePoint/CreateLine`、`SetMapExtents`、`ZoomToLayer`、`CloseAllMaps`、`SelectByPoint` 等 —— 本版 GISDK 没注册这些名字，插件只能改用等价路径（开既有 `.map` + 叠 `.dbd` + `SaveMap` 另存）。
2. **要原生对象**：`CreateMap` 要 `Scope`；`ShortestPath`/`LocateNearestRecords`/`AddAnnotation`/`GetFieldValues` 要 view/coord/array —— 迟到绑定传不过去，属桥接方式的天花板。
3. **语义层被拒**：`SelectByQuery` 任何语句体都 `Query has incorrect syntax.`，`GetRecordValues` 任何行号都 `Invalid row handle: 1.`；记录正文因此读不到，只能读字段名与条数。
4. **会弹模态框**：`ShowDbox`、`CreateMap`、部分导入调用不返回 —— 表现为请求挂起，需要人在 TransCAD 窗口里点掉对话框；插件对此显式报 `挂起` 而不是静默超时。

## 插件实际怎么绕过

| 想要的 | 走不通的 | 插件里的替代 |
| --- | --- | --- |
| 新建一张图 | `CreateMap`（要 Scope） | 开既有 `.map` → `tc_add_layer` 叠 `.dbd` → `tc_save_map` 另存 |
| 画线/画面 | 无几何原语 | `tc_draw_features`/`tc_make_taz` 写 shapefile → `tc_import_shapefile` → 叠层 |
| 按条件选记录 | `SelectByQuery` 被拒 | `tc_analysis` 在插件内做最短路径与全有全无，不依赖引擎选择集 |
| 建路网/OD 矩阵 | `CreateNetwork`/`CreateMatrix` 要对象或撞锁 | 同上：Python 侧建拓扑、算分配，结果回写 shapefile |
| 配色/专题图 | `CreateTheme`/`CreateLegend` 被拒 | 按类别拆图层（`--split-by`）+ 按 V/C 分档出图 |
| 取景到某经纬度 | 无 `SetMapExtents`/`ZoomToLayer` | 出图用 `tc_raster_to_lines`+`tc_render_overlay` 的影像侧取景，`.map` 侧只保证数据落盘 |

## 复现

```powershell
& C:\Users\ZZ\cad-agents\venv-autocad\Scripts\python.exe -X utf8 _sandbox\capability_sweep.py --all
& C:\Users\ZZ\cad-agents\venv-autocad\Scripts\python.exe -X utf8 _sandbox\matrix_doc.py
```
