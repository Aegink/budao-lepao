# 校园路网数据

发布包的 `campus-example.geojson` 是原点附近的虚构几何，只演示文件格式，不对应真实学校、用户位置或校准结果。它有 `example_only=true` 和 `reviewed=false`，不能用于真实规划。私有路网不随发行版发布；升级时保留自己的本地文件。

真实路网须为 GeoJSON `FeatureCollection`，WGS-84 坐标按 **[经度, 纬度]** 排列。顶层 `properties` 包含 `source`、`attribution`、文字 `provenance` 和人工核对标记 `reviewed=true`；核对标记表示已检查图面，不代表现场开放或获得通行许可。

| `properties.kind` | 几何类型 | 含义 |
| --- | --- | --- |
| `campus_boundary` | 单个 Polygon | 校园允许范围，须闭合 |
| `road` | LineString | 道路中心线，路口须实际相交 |
| `building` / `obstacle` | Polygon | 禁行障碍，保留完整轮廓 |

提供完整边界、障碍及连通道路后，在 WebUI 设置自己的文件路径，核对坐标和校准点位，再规划。不能只更改示例文件名或核对标记完成适配。若使用 OpenStreetMap 数据，保留 [© OpenStreetMap contributors](https://www.openstreetmap.org/copyright) 归属和 ODbL 等相应许可。

1 档允许在无障碍空地完成打卡，再接入最近可达道路补距。2 档严格沿路。补距与延长环均要求有道路闭环，不能用空地三角形替代。整条路线、前向位置浮动及与其他未确认点的间距都会检查；失败时调整起点、地图或任务要求后重新规划。

文件、校准或规划参数变化会使旧缓存失效。不要把本地坐标、截图、校准路线或包含个人标识的 GeoJSON 提交到公开仓库。
