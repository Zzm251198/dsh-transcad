# 地名取坐标：能做与不能做

研究区要落在地图上，第一步是把"某某小区"变成经纬度。这一页记录实测结论，以及在本机可用的交接方式。

## 最优路径：免密钥地名检索（Photon / OSM）

`tc_place_resolve(query="天安云谷 深圳")` 直接返回候选与三套坐标，**不需要浏览器、不需要人工点选**：

```
tc_place_resolve(query="天安云谷 深圳", pick=0)
  → label "天安云谷, 坂田街道, 深圳市, 广东省, 中国"
    wgs84 [114.0630515, 22.6633483]
    gcj02 [114.08081, 22.66943]          ← 取图用这个（高德瓦片是 GCJ-02）
    bd09ll / bd09mc                        ← 百度系比对时用
    candidates [...]                       ← 同名地物按索引挑，别按名字猜
```

三条注意事项（都是实测踩出来的）：

1. **同名多**：`天安云谷` 同时存在于坂田街道与新湖街道，坐标差 14 km。用 `pick` 明确指定，并用 `label` 里的街道/城市核对。
2. **基准不同源**：OSM 是 WGS-84，高德瓦片是 GCJ-02，差 ~600 m。插件已自动换算，但传 `lonlat` 时必须说清 `datum`。
3. **检索视图中心的陷阱**：百度地址栏里的 `@x,y,z` 是多结果被拉平后的视图中心。早前用它算出 `22.5335`，与真实小区差 14 km；Photon 给的 `22.6633` 才对。

## 站内检索为什么不用（三条实测）

| 源 | 检索是否可用 | 坐标能否取到 | 证据 |
| --- | --- | --- | --- |
| 高德 `amap.com` | 页面标题正确、有结果区 | 不能 | 站内接口返回 punish 滑块页；`AMap.PlaceSearch` 需 `AMap.plugin` 载入后 `status: "error"` |
| 百度 `map.baidu.com` | 可用，结果面板三条（天安云谷产业园等） | 不能 | 点击条目触发"百度安全验证"滑块；结果 DOM 无坐标；`map.getOverlays()` 恒空（标记画在 canvas）；`getBounds()` 在缩放后给出荒谬值；瓦片在本浏览器不渲染 |
| 腾讯 `map.qq.com` | `QQMap`/`Geocoder` 对象在 | 不能 | `tmapService` 只是网关地址 `https://mmapgwpc.map.qq.com`，v1 `Geocoder`/`SearchService` 回调不返回（缺 key） |
| Nominatim | — | 不能 | 本机连不通 |
| `geocode.maps.co` | — | 不能 | `401` 需要 key |
| 百度 / 天地图开放 API | — | 不能 | `status 101 AK参数不存在`；天地图 `418` 且需 tk |

结论：这三家站内检索在本网络下都拿不到坐标（滑块、key、瓦片不渲染），所以**默认走 Photon**；只有在需要精确到"某个小区某一期"时才回落到人工交接。

## 人工交接（精度要求高时）

1. **高德链接**（最准）：在高德里打开该小区，地址栏会出现 `...?lnglat=114.xxxx,22.xxxx`，把整条 URL 交给 `tc_place_resolve`。它按 GCJ-02 解析，直接给出取图命令。
2. **百度链接**：地址栏形如 `@12698864.62,2576416.97,15z`，也能换算，但那是**视图中心**（多结果时被拉平），不等于 POI 本身，只适合圈定范围。
3. **人工读坐标**：在高德/百度页面右下角右键"这是哪里"或复制坐标，手抄给 `tc_place_resolve(lonlat="114.06,22.53")`。

## 拿到坐标之后

```
tc_place_resolve(url="https://www.amap.com/?lnglat=114.2440,22.7179&zoom=16")
  → gcj02 [114.244, 22.7179] + next
tc_fetch_tiles(lon, lat, zoom=16, grid=5, provider="amap")        # 卫星底图
tc_fetch_tiles(lon, lat, zoom=16, grid=5, provider="amap_roadnet") # 提线用这一张
tc_raster_to_lines(image=路网.png, geo=路网.json)                   # 或用户的图 + calibrate
tc_make_taz(geo=卫星.json, roads=线.json, zones=小区.geojson, out=taz.shp)
tc_analysis(network=线.json, auto_od=9, geo=卫星.json, base=卫星.png)
```

坐标基准必须成套：高德瓦片是 GCJ-02，百度是 BD-09，GPS/OSM 是 WGS-84；混用会整体偏几百米。`tc_place_resolve` 一次返回三套，按下游数据源选。
