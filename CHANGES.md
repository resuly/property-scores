# 本对话改动说明

## 2026-12-24 噪声格网冷启动从约 30 秒降到约 10 秒（v1、v2 都生效，数值不变）

- 原因：9x9 格网的 81 个点各自重扫同一批 0.3 到 2 GB 的道路、建筑、兴趣点、水体文件，网站代理等 20 秒就断，返回 504。
- 改法：一次格网先把覆盖全部点的一小块数据读进内存（四个文件合计约 0.4 秒），81 个点都查这一块；
  查询框超出这一块时照旧读原文件。随机森林改为单线程预测，单行预测 44 毫秒降到 13 毫秒。
- 生产数据实测（同机同进程、结果缓存清空）：Ryde 200 米 9x9 为 30.40 秒对 9.55 秒；
  Ryde、Bondi、墨尔本市中心三处新旧格网和每个点的完整输出逐字段相同。缓存命中时新旧都是 0.03 秒。
- 单点评分不走这条路，只受单线程预测影响（预测值差最大 1.4e-14）。
- 上线：两个服务共用一份代码，都要重启；代码哈希变，两边下游缓存都会重算一次。

## 2026-12-23 飞机噪声线按地址本身查（只在 v2 生效）

- 原因：查官方线之前先把坐标取到三位小数，地址最多被挪约 70 米，靠近线的地址可能判到线的另一侧。
- v2 改为五位小数（约 1 米）；v1 仍是三位，输出不变。
- v2 的噪声结果缓存（24 小时）同时换键，否则上线后仍会返回旧取点的结果；v1 的键不变。
- 上线：两个服务共用一份代码，都要重启。

## 2026-12-23 山火评分按地址本身判定官方区内外（只在 v2 生效）

- 原因：约 330 米的格子共用整份结果，重启后第一个被问的地址决定了邻居的区内区外、分数和 BAL。
- v2：官方归属、植被、坡度、分数、BAL 都逐地址算；格子里只共用火史，按格子中心查，失败不存；
  对方返回 HTTP 200 但带 error 时算没查到，不算零次火灾。
- v1 不变：生产数据上 18 组同格先后请求加 12 个固定测试地址，新旧输出逐字段相同。
- 每次多出的本地栅格读取：植被中位 0.4 毫秒，坡度 2.5 毫秒，最大不到 10 毫秒。
- 上线：两个服务共用一份代码，都要重启；代码哈希变，两边下游缓存都会重算一次。

## 2026-12-23 洪水分不再随州政府高程服务时好时坏而跳动（v1、v2 都生效）

- 原因：5 m 底图之外的点现场查州政府高程，5 秒内没查到就改用 30 m DEM-H，同一地址前后两次可能用两种高程。
  对方报错时也返回 HTTP 200，旧代码会当成「没有数据」。
- 改法：每个坐标第一次查到的高程存进 `DATA_DIR/lidar_hand_store.sqlite`，两个服务共用；180 天后重查，
  查不到或对方说没有时继续用旧值。对方明确说「没有数据」的先只信 1 天，连续三次都没有才信 30 天。旧的 v1 读取代码（`lidar.open_window` 等）删除。
- v1 改前改后：没存过的点与 cd5c067 逐字节相同（`v1_golden.json` 没有重录），维州等高线超过 2000 条的格子除外（见下）；存过之后只有
  「服务断开后」「服务返回报错」「昆州目录改口」三种情形的输出不同，都等于第一次查到的结果。
- 80 点对照：能查到高程时新旧 v1 相同；N16 在 65（Moderate）与 75（Low）之间、Q05 在 7 与 5 之间的跳动停在 65 与 7。
- 清错值：两个服务都停、删行、再启动；逐个重启会被还没重启的进程写回旧值。知道正确值时直接 UPDATE 该行，不用重启。
- 坏文件修复锁最多等 2 秒，等不到就照常出分，不再无限等。
- 维州等高线超过 2000 条时改为翻页取全（旧代码只取前 2000 条）。会改分：山区抽 17 格 68 点，3 点变分，
  其中 1 点从 Moderate 变 High（52 到 38）。付费接口查过的地块里没有落在这种格子的。
  翻页累计超过单次超时（5 秒）就不再取下一页，这次先用 DEM-H，不存半截。
- 预热：`scripts/prewarm_lidar_store.py`（35 秒超时、限速、可续跑、`--dry-run`），上线前把常查的点先存好。
- 没解决的：第一次查就失败的点先给 DEM-H 的分，之后第一次查到时会变；180 天重查时州政府换了新高程也会再变。新州服务冷查实测 6 到 15 秒，常超过 5 秒。
- 上线顺序：先用 `ubuntu` 用户跑预热（用 root 跑，存储文件归 root，服务只能读不能写），
  再用同一条命令拉代码并重启 `property-scores` 与 `property-scores-v2`。旧代码不读这个文件，先预热不影响线上。
- 上线前须 Bo 批准通知信。

## 2026-12-18 NSW 两类非洪水用地在 v1 也不再算洪水命中（v1、v2 都生效）

- 接上一条：Transitional Land、Cultural Heritage Landscape Area 从 v2 专属改为两版都生效
  （`_NSW_NOT_FLOOD`）。Forbes Area 1 仍只在 v2 写成 flood，v1 保持默认 moderate。
- v1 改前改后（生产分片 12,300 个多边形逐个取点重放）：只有这两类的 42 个点变化，
  从「moderate，命中 1 区」变为「无官方命中」；其余 12,258 个点输出逐字节相同。
  按调查报告，现行 G-NAF 地址 4 个、地块代表点 6 个落在区内，Foundit 已查地块 0 个。
- 测试：v1 golden 只重录了这两类相关的条目，其余条目与 7f4bdc4 生成的逐字节相同。
- 上线前须 Bo 批准通知信；调查报告的读法是最贴近合同 8.4（当天 changelog、1 个工作日内书面通知），条款归属由 Bo 定。

## 2026-12-18 NSW 州洪水图层：两类非洪水用地不再算洪水命中，Forbes Area 1 写明为 flood（仅 v2）

### 问题

`nsw_hazard_flood`（Planning Portal Flood Planning Map 第 230 层）里没列在 `_NSW_CATEGORY_KIND`
的类别一律按 moderate 计分。其中 Transitional Land（SEPP Western Parkland City 2021 s 3.2，
增长区过渡地，30 块）和 Cultural Heritage Landscape Area（SEPP Central River City 2021 s 3.32，
Rouse Hill House 文化遗产景观区，12 块）根本不是洪水图，却被算成「有官方洪水命中」。
Forbes LEP 2013 cl 7.9 的 Area 1（高风险洪水地）也是靠默认值落到 moderate。

### 改法

- 新增 `_NSW_CATEGORY_KIND_V2`，只在 `model_version.at_least("v2")` 时查：两类非洪水用地返回
  None（不进 worst、不进 hit_zones、不加区数罚分），Area 1 为 `flood`（不升 floodway）。
- 同一点有别的洪水图层时照那个图层计分；Area 1 点都同时落在 Flood Planning Area，分数不变。
- v1（Foundit）不动：映射、默认值、文字都和改前一样。Section 3.27 等其他类别两版都不动。
- 远端回退（`ENDPOINTS["NSW"]` 第 230 层，只在本地库不可用时走）仍只数要素个数、不分类别，
  这次没改。
- 测试：`tests/test_flood_nsw_nonflood_categories.py`，夹具取自生产分片真实行；
  v1 与改前（7f4bdc4）生成的 `tests/fixtures/nsw_nonflood_v1_golden.json` 逐字节相同。
- 部署：代码哈希进 stamp，两个实例下次重启都会换戳、缓存重算一次；v1 数值不变。

## 2026-12-17 图层清单丢失时改读 last-good，不再静默转远程（v1、v2 都生效）

### 问题

洪水、山火评分靠 `/data/features/manifest.json` 找到各来源的分片。清单一丢，本服务就当作
「没有本地图层库」，静默改走远程接口，评分口径随之改变。旧的单文件库已于当天从生产删除。

### 改法

- 清单缺失而同目录 `manifest.json.last-good` 在：继续读分片，每次切换只打 warning，不逐次查询打。
- 清单损坏（戳 `unreadable`），或两份都丢而 `shards/` 在（戳 `absent`）：打 error 日志，不拿
  last-good 顶替损坏的清单，也不读残留的单文件库。原则：故障期间的分数不得比正常时更安全，做不到就不给分（`score: null`，
  带 `warnings` 和 `official_layer_note`；null 不进任何缓存）。按州处理：
  - 昆州、新州洪水：council 图层没有远程接口，不给分，`Official Flood Check Incomplete`。新州州级
    接口命中也不给分（州级命中 40，council H5 命中 20；生产现无 H 分级来源，H5 只在测试夹具里）；命中的图层仍列在 `flood_zones`。
  - 有水深数据也不给分，水深字段照常返回：布里斯班实测 0.08 m 水深处，正常 25 分，只凭水深 40 分。
  - 唯一例外是其余信号已经把分数压到 0：没读到的图层不可能让它更低。
  - 维州、首都领地洪水：远程图层相同，全部应答才给分；有一层没应答（含维州 SBO）就不给分。
  - 山火：维州、新州、南澳远程与本地逐点一致，应答完整就照常给分；西澳、塔州远程比本地少一部分
    区域，只认命中，未命中不给分；昆州远程条目已被发布方删除，不给分。不给分时标签为
    `Official Bushfire Check Incomplete`，同时不返回 `indicative_bal`。
  - 远程顶替的山火答案不进进程内缓存，本地恢复后的首个请求即回到本地图层。
  - 塔州、南澳洪水和首都领地山火平时就走远程，不受清单影响，行为不变。
- error 日志同一问题每个进程 5 分钟最多一条。
- 戳：分片没变时改读 last-good 前后同戳，缓存不失效；last-good 落后时以磁盘上的分片文件为准，
  不会沿用旧戳。清单恢复、缺的分片文件放回后都自动切回，不用重启。
- last-good 列出但磁盘上已没有的分片：昆州、新州只要缺一个洪水分片，整州洪水就按上面「本地答不了」
  处理，不让剩下的 council 分片冒充查过。反过来，磁盘上有 last-good 没列出的昆州、新州洪水分片
  （新图层刚发布、last-good 还没跟上时清单又丢了），同样处理，戳也不会退回该图层发布前的值。
- 清单完好但某个分片文件损坏或缺失：本服务只挂载评分用的分片，展示类图层坏了不影响任何分数。评分用的
  分片打不开时只影响它所在的州和类别：昆州、新州任一洪水分片打不开，该州洪水不给分；维州、首都领地
  洪水和各州山火按上面的规则走远程；其余照常。打 error 日志（写明分片名，5 分钟最多一条），文件换好后
  下一次请求即恢复，文件没变则每 60 秒重试一次。
- 已知问题（原来就有，未修）：评分用的分片能打开但内部数据块坏掉或被截断时，第一次查询失败、该州不给分，
  但再查同一分片可能在 DuckDB 里空转不返回，并占着锁，把这个进程里所有州的洪水和山火评分一起堵住。
  处理：先重新发布或换掉坏分片，再重启 8099、8100 两个实例。
- 改读 last-good 的告警会核对磁盘：一致才给出拷回命令，不一致则写明不要拷贝、哪些来源要重新发布。
- 山火进程内缓存的键加入分片戳：故障期的分数不会在恢复后继续返回，分片重建后也不再返回旧分数。
- 维州 SBO 检查读清单时补上锁，清单切换不再关掉别的线程正在用的连接。
- 单文件读取代码只为没有 `shards/` 的开发机和测试夹具保留。
- 正常情况下分数不变。模型戳含代码哈希，部署并重启 8099、8100 两个实例后会换戳一次。
- 测试：`tests/test_local_overlays_last_good.py`。

## 2026-12-16 噪声说明：标为 Moderate 或更响的点不再写「安静低密度区」（仅 v2）

### 问题

`confidence_note` 的「Quiet, low-density area」只看道路部分，铁路、飞机噪声大的点（如 65 dB，
Loud）也会带这句，与标签矛盾。

### 改法

- v2 且标签不是 Quiet / Very Quiet 时，改为说明道路部分低于模型校准范围、属外推；数值不变。
- v1（Foundit）文字与缓存 key 不变；v2 结果缓存 key 加 `:qn2`，两版不共用这句话。
- 测试：`tests/test_noise_quiet_note.py`。

## 2026-12-13 西澳洪水评分不再使用 DWER 官方洪水图（v1、v2 都生效）

- DWER-014/020（`wa_hazard_flood`）许可不允许商用或对外提供。`TRUST` 去掉 `wa`，`_classify`
  去掉该来源；`ENDPOINTS` 本来就没有西澳，所以不会改去远端查询。
- 西澳响应固定为 `official_layer: "none"`、`flood_zones: []`，不再有 `overlay_basis`，新增
  `official_layer_note` 说明官方洪水图未评估。地形、水体、设计降雨照旧计分。
- 生产只读实测（151 个西澳门牌）：61 个原未命中地址分数全部不变；90 个原命中地址 48 个不变、
  42 个升高，其中升到 Low Risk（70 分以上）v1 4 个、v2 2 个。
- 模型戳含代码哈希，部署并重启 8099、8100 两个实例后自动换戳。

## 2026-12-12 View quality / Heat island 公园信号改用 OSM 公园多边形（仅 v2）

### 问题

view_quality 的 green_space 与 heat_island 的绿地兜底（WorldCover 缺失时）读 1 km 内所有
类别名「包含」绿色关键词的 Overture 地点：Meta 页面按主页地址落点（"Loftus, Royal National
Park" 在 Crows Nest 25 m），且 parking、gardener、beer_garden 也算公园（Crows Nest 夹具
121 条关键词命中里 44 条是停车场）。walkability 11-10 已改用 OSM 公园多边形，这两项漏了。

### 改法

- `overture.green_places_near`：OSM 公园多边形（到公园边界距离）加非 Meta 的 Overture
  公园类地点，按公园名去重取最近；与 walkability 同源。
- view_quality green_space 与 heat_island `_greenspace_proxy` 在 v2 且公园文件已部署时用它；
  否则走原关键词流。green_space `signals_used` 增加 `osm_parks`，来源行补 OpenStreetMap（ODbL）署名。
- **只在 v2 生效**，v1（Foundit）不变：`tests/test_green_space_parks_v2.py` 固定 v1 旧值，
  服务器上 10 个真实地址 v1 新旧代码输出逐字段相同。
- 生产影响（v2，10 个地址）：view_quality 分数变化 -2 到 +1；heat_island 分数不变
  （生产有 WorldCover，兜底不触发）。

## 2026-12-09 Walkability「最近设施」：剔除错位 Overture 记录、收紧类别（仅 v2）

### 问题

墨尔本 CBD 面板列出的 18 个「最近设施」里 10 个是错的，错在 Overture 2026-04 原始记录：
地理编码失败的记录堆在城市中心一个点上（CBD 一点 176 条、36 个邮编），分店坐标落在别的
区（Busy Bees at Doncaster East 在 Southbank），以及类别错标（移民中介标成小学、中医标成
GP、酒店泳池、总部办公室等）。

### 改法

- 新侧车文件 `overture_pois_misplaced.parquet`（`scripts/build_poi_location_filter.py`，
  规则在 `common/poi_location_filter.py`）：coordinate_stack、postcode_far、
  duplicate_misplaced 三条规则只读 POI 文件本身，walkability 查询时反连接。
- postcode_far 豁免（复审 P2）：自然区域类整类豁免；名字含自身地址 locality 且坐标在该
  locality 记录中位点 3 km 内（locality d90 不超过 10 km）的记录豁免。全国标记
  27,886 → 24,933（postcode_far 24,323 → 21,334），Gumlu State School、Appin Public
  School 等乡镇学校放回，CBD 四个错位案例照旧剔除。
- AllThePlaces 分店名前补品牌；类别规则读 Overture 备选类别和地址行做否决。
- **以上全部只在 v2 生效**（`model_version.at_least("v2")`），v1（Foundit）逐字节不变，
  见 `docs/score-model-versions.md` 与 `tests/test_walkability_v1_frozen.py`。
- 侧车进 v2 的分数 stamp（size+mtime，缺失记 absent）；侧车损坏时记一次 ERROR、不过滤，
  请求不报错。
- 上线顺序见 `docs/walkability.md`「Deploying the sidecar」：先在服务器生成侧车并核对份额
  0.5%–6%，侧车就位后再部署代码，重启两个 unit，`/version` 核 stamp，抽样 CBD 地址。

### 夹具

`tests/fixtures/poi_location/overture_pois.parquet`（1,782 行）由生产 POI 文件切出，联系
字段清空：原 616 行加 Gumlu、Appin 两所学校，Appin 与 Doncaster East 各 12 条 locality
记录（hash 排序），邮编 4805、6321、3419 全部记录，邮编 2560 按 hash 取十分之一。
`tests/fixtures/walk_v1_golden/walkability_v1.json` 是 f43333c 代码在三个夹具点上的完整
walkability 输出。

## 2026-11-28 头顶航空活动（adsb.lol ADS-B 架次）接入评分服务

详细口径、接口字段与校准表见 `docs/aircraft-activity.md`。

- 新模块 `property_scores/aircraft_activity/`：读 14 城 12 个月网格（`AIRCRAFT_ACTIVITY_DIR`），
  按需加载（解包后 mmap，否则 2 城 LRU，每城约 43 MB），覆盖标签强制执行。
- 新只读接口 `/scores/aircraft-activity/{cities,lookup,grid,helipads}`，无数据时 503 `unavailable`。
- 噪声：`NOISE_AIRCRAFT_ACTIVITY`（默认 0，输出与缓存签名逐位不变）。`show` 只加
  `noise.aircraft_activity` 架次块；`estimate` 另在没有官方 ANEF 的地方用固定翼架次估航空声级
  （SEL 简表 + 侧向均匀分布 + 分时段），官方等值线优先，直升机不换算分贝。
- `/scores` 默认去掉 `noise.aircraft_activity`，`AIRCRAFT_ACTIVITY_API_EXPORT=1` 才对外（ODbL）。
- 实测（transfer 生产配置）：11 个测试点开关关着时与 origin/master 逐字节相同；主闸门 199 点里
  只有 17 个悉尼点变化，全体 bias +0.05 / MAE -0.01 dB，NSW MAE -0.035 dB。

## 2026-11-09 Walkability：重建车站表补回 Sydney Metro；公园改用 OSM 多边形

### 问题

- 车站：`build_rail_stops.py` 的 route_type 修复（b8c3435/04a4977，10-19/20，Metro 401
  保留、VIC 改按 route_type、电车归 tram_bus）已在 master 并已部署，但
  `data/au_rail_stops.parquet` 一直是 06-10 用旧脚本生成的版本（生产 md5 与仓库一致），
  所以生产仍没有 Crows Nest、Victoria Cross 等 Metro 站。
- 公园：只来自 Overture places，大悉尼 park 类 4,575 条里 4,280 条（94%）来自 Meta
  （Facebook 页面），按页面填的粗地址落点："Loftus, Royal National Park" 落在
  Crows Nest，"Ayers Rock, Uluru NT" 落在 CBD。confidence 分不开真假（这两个
  0.70/0.73；≥0.9 且落在 OSM 公园外的抽样 10 个里仍有 3 个错位）。

### 改法

- 用 master 的脚本重建 `data/au_rail_stops.parquet`（2026-11-09 feed，2,103 行；旧 3,648）。
  新增真实 NSW GTFS 字节夹具测试 `tests/test_build_rail_stops_nsw.py`。
- 新增 `scripts/build_osm_parks.py`：从 Overture 2026-10-21.0 base `land_use`
  （OSM 多边形，ODbL）取有名字的 park/village_green/national_park/nature_reserve/
  recreation_ground 及像公共花园的 garden，写 `data/au_osm_parks.parquet`
  （37,169 个，57 MB，本机 34 s、峰值 RSS 约 1 GB；不入 git，部署时生成或 scp）。
- `osm_parks_near()`：到公园边界的距离（在园内=0），同名多块只取最近一块。
- 有公园文件时，walkability 丢掉 Meta 来源的 park 类 Overture 点，并入 OSM 公园，
  `osm_amenity_categories` 增加 `park`。Foursquare/Microsoft 来源保留。没有文件时
  行为不变（逐步部署安全）。

### 遗留

- view_quality / heat_island 的 park-POI 兜底仍读未过滤的 Overture 点。

## 2026-08-25 API 服务进程管理从 uvicorn multiprocess 换成 gunicorn+UvicornWorker

### 问题（生产实证，2026-08-25 调研闭环）

uvicorn 0.30+ 的 multiprocess supervisor 每 0.5s 对 worker 做 pipe ping，
`timeout_worker_healthcheck` 默认 5s 收不到 pong 就对 worker `process.kill()`
（SIGKILL）。生产上从 8-19 起 worker 每 ~7.4h 被静默击杀一次（journal 只有
"Child process died"，无 traceback、无 core、无内核记录），三次死亡前 90 秒
journal 全是 noise 密集请求。机制：noise 冷请求单次 ~7.6s 重计算 + cgroup 骑上
memory.high(3200M) 后分配路径被内核 direct-reclaim 限速（拿着 GIL 卡顿），
pong 线程被饿死超过 5s。被杀瞬间在手的请求直接断连，重启后首个 noise 请求
又要 7.6s 冷加载，正好都落在请求高峰。另一半问题是 worker RSS 无限增长
（实测 +130MB/天，uvicorn 无回收机制），是 cgroup 爬上 memory.high 的根因。

### 改法

- `gunicorn_conf.py`（新增）：2 workers、`uvicorn_worker.UvicornWorker`、
  `max_requests 500 + jitter(0..100)`（gunicorn jitter 只加不减，实际
  500-600 请求即约 16.7-20h graceful 回收一次，两 worker 相位错开）、
  `accesslog "-"`（gunicorn 默认丢弃请求行，而 journal 请求行正是本次
  破案的证据链）、`timeout 60`（超时 arbiter 报 `WORKER TIMEOUT` + SIGABRT，
  有定性与 pid；`post_worker_init` 在 Gunicorn 重置信号后启用
  `faulthandler(all_threads=True)`，SIGABRT 会留下所有 Python 线程现场）、
  `control_socket_disable=True`（systemd-only 管理，不开放未使用的 gunicornc
  control socket）、不 preload
  （rf.pkl 是懒加载，preload 共享不到）。参数依据全部写在该文件注释里。
- `pyproject.toml`：`[api]` extra 要求 `gunicorn>=26.2`、`uvicorn-worker>=0.4`。
  实测组合：本地 gunicorn 26.2.0 + uvicorn-worker 0.4.0 + uvicorn 0.45.0；
  生产机隔离端口 uvicorn 0.47.0（回收行为在两个版本上都验证过）。
- 更简单的替代方案存在且被权衡过：uvicorn 0.45+ 自带
  `--timeout-worker-healthcheck`（一个 flag 消灭 5s 误杀）+ systemd
  `RuntimeMaxSec` 低峰整体重启管内存。gunicorn 方案的真实增量是：回收无
  listen 空窗（worker 逐个换）、僵死有 `WORKER TIMEOUT` 定性日志、避免
  整体 restart 后两个 worker 同时 7.6s 冷载。按此取舍选了 gunicorn。

### 部署影响（部署前必读）

- 生产 unit `ExecStart` 需改为
  `/var/www/property-scores/.venv/bin/gunicorn property_scores.api.main:app -c /var/www/property-scores/gunicorn_conf.py`（conf 用绝对路径，不依赖 WorkingDirectory）
  （unit 不入库；改前备份已存在 `~/property-scores.service.bak-20260825`）。
- 服务器 venv 需 `pip install 'gunicorn>=26.2' 'uvicorn-worker>=0.4'`。
- 输出数值零变化：不动模型、不动 env、不动版本串，restart 后 model_stamp 只随
  code hash 变（本改动不改 python 评分代码，code hash 不变）。
- 回滚：unit 恢复备份 + restart 即回到 uvicorn。

### 规则（新增，写在 score.py 的 NOISE_MODEL_VERSION 上方）

任何会改变 noise 输出数值的模型改动，必须二选一：**要么 bump
`NOISE_MODEL_VERSION` 里的日期段，要么改完立刻把所有区域的预计算格重烤**
（`scripts/precompute_noise.py`）。没有第三个选项，也没有“回头再烤”：在改动和
重烤之间，`cache.py` 会继续吐出版本串相同、数值不同的格点，全链路没有任何地方
会报警。

依据是 2026-08-04 的实证：melbourne-inner 的格是 06-12 烤的，07-26 的模型改进
既没动 env 也没 bump 版本，于是六周里地图 overlay 对外发的分数与实时模型最多差
3 分，而所有健康检查都是绿的。

### 配置这一半改成机制，不再靠人守规则

`NOISE_MODEL_VERSION` 原本只带 aadt / quiet / rail 三个开关的**有无**，盖不住
`NOISE_TRANSFER`、`NOISE_ML_CORRECTION`、`NOISE_RAIL_RECAL_DB`。也就是说一台
transfer 配置的服务，可以照单全收一份 physics 配置烤出来的格，两边版本串完全
相等。现在版本串按顺序拼接：

`2026-06-09-quincunx[-aadt{K}][-nswquiet][-nswrail{dB}][-transfer][-{模型id}][-ml]`

- 数值型 tunable 按**取值**入串（`-nswrail8` / `-aadt4`），不按开关入串：
  `NOISE_RAIL_RECAL_DB=8` 和 `=5` 是同一个开关下的两组分数，布尔后缀会让它们
  互相顶替。
- transfer 打开时还带上**实际解析到的模型 id**（`-eu.transfer.v1.dff726`：id 里的
  dash 换成点以免撞分隔符，后面接原始 id 的 6 位 blake2s，保证不同 id 不会因为
  只差标点而映射成同一个戳）。换模型是
  唯一一个任何 env 都看不见的改数值动作：`scripts/noise_model.py activate` 只改
  `registry.json` 然后重启，环境变量一个字都没变。所以这个 token 走
  `model_registry.resolve()`，与真正加载模型的是同一个来源；解析失败（例如
  `NOISE_MODEL_ID` 打错，registry 按设计直接 raise）落到 `-mdlerr`，不与健康的
  transfer 进程共用同一个戳。transfer 关闭时该 token 为空（物理路径根本不读 RF）。
- 每个后缀在对应 flag 关闭时为空串，所以**全默认配置下版本串与改动前逐字节相同**
  （`2026-06-09-quincunx`），默认配置的部署不会因为这次改动而失效重烤。

### 只收紧格子这一层，不牵动下游缓存

sqlite 结果缓存的 `_CONFIG_SIG` 改用**折叠前**的版本串组合
（`_CONFIG_SIG_VERSION`），因此**任何配置下 `_CONFIG_SIG` 与改动前逐字节相同**，
`api/stamp.py` 的 model stamp 也不变，DA Leads 按 stamp 缓存的 per-parcel 分数
不会被冲掉。理由：这次改动不改任何数值，只是收紧"哪些格子可以被采信"；让它
去冲结果缓存和下游 parcel 缓存，等于全网重算一遍得到完全相同的数字。
`_CONFIG_SIG` 本来就用自己的 t/m/r/k token 守着这些 env，不损失任何保护。

日期段本身是**同一个常量 `_MODEL_DATE`**，两个串共同消费：所以"为真实打分改动
bump 日期"必然同时作废预计算格、结果缓存和下游 model stamp，"只 bump 一半"在
代码里无法表达。第一版把日期写了两遍并在注释里请求后人保持同步，那种口头约定
正是 08-04 事故的成因，已被复审打掉。

### 部署影响（部署前必读）

生产 `property-scores.service` 带 `NOISE_TRANSFER=1 NOISE_QUIET_RECAL=1
NOISE_RAIL_RECAL=1`，版本串因此从
`2026-06-09-quincunx-nswquiet-nswrail` 变成
`2026-06-09-quincunx-nswquiet-nswrail8-transfer-eu.transfer.v1.dff726`
（本机对着生产同款 registry 实测得到的串）。

- **所有现存 `noise_cache_*.parquet` 在部署后一律判失效**，`cache.py` 跳过，
  overlay 每格退回实时计算（结果正确，只是慢：transfer 密集区 1.7-2.2s/点，
  原缓存 0.0015s/cell）。这正是这次改动要暴露的那批格。
- 除 transfer 外，只跑 `NOISE_AADT_ADJUST=1` 或 `NOISE_RAIL_RECAL=1` 的部署也会
  失效一次，因为这两个后缀由布尔改成了带取值（`-aadt`→`-aadt4`，
  `-nswrail`→`-nswrail8`）。只跑 `NOISE_QUIET_RECAL=1` 或全默认的不受影响。
- 因此部署必须与重烤配对，挑无重活窗口：先 `precompute_noise.py`（**带 service
  同款 env**，否则新烤的格照样对不上）再 restart，或接受一段实时计算期。
- 结果缓存与下游 parcel 缓存不受影响（见上一节）。

## 2026-08-13 — PlanSA Flooding Evidence Required 不再当作安全证据

- 将 PlanSA `Hazards (Flooding Evidence Required)` layer 403 纳入 SA 官方
  洪水检查。
- 该控制是“需要地块级证据”的审批触发器，不是洪水范围或严重度。命中现在保留在
  `flood_zones`，但对分数作中性贡献；不会再因没有命中其余 SA 洪水层而得到
  `checked_no_hit` 对应的 90 分安全贡献。
- `official_layer_note` 明确说明风险未知、需要补充洪水证据。已有 General / Coastal
  等严重度层命中时仍按原规则计分。
## 2026-08-13 — Newcastle 洪水危险图层退出商业评分输入

- Newcastle 的 `nsw_hazard_flood_newcastle` 已从商业 flood score 输入白名单移除。
  该图层不再改变 Newcastle 地址的评分；评分继续使用其余获准的卫星、地形、水系与州级依据。
  这是授权边界修正，不删除源数据，也不改变 DA Leads 自有地图的图层展示。

## 基本信息
- 分支名: scores-model-stamp-20260806
- 从哪切的: master (6c89a8a)
- worktree 路径: /Users/bwwan3/Documents/GitHub/property-scores(原地,未开 worktree)
- demo 端口(如有): 无

## 这个对话做了什么(功能说明)

给这个服务加一个 `model_stamp`:一串短哈希,只要本服务的打分结果会变,它就变。

背景在下游。DA Leads 把 `/scores` 的结果按 parcel 缓存长期复用(组件键
`scores:v7`,TTL 原本 90 天)。缓存里的分数不带任何"是谁算的"记录,所以我们这边
换模型、翻 flag、替换输入产物之后,已经缓存的地址会继续吐旧数字,而**下游无从
察觉**。原本唯一的失效手段是人去改 DA Leads 源码里那个版本字符串再发一次版——
那行注释自己写着"否则错值最多存活 90 天"。跨仓库、靠人记,这不是机制。

改法:本服务公布自己的构建指纹,下游拿它当缓存判据(指纹不一致 = miss)。

指纹的组成(`components()` 原样列出,便于事后解释"为什么全体失效了"):

| 项 | 来源 | 什么时候会动 |
|---|---|---|
| `code` | `PROPERTY_SCORES_REV` 环境变量 → **打分代码的内容哈希**(`property_scores/**/*.py`,排除 `api/static/`) | 打分代码真的改了 |
| `noise_config` | `noise.score._CONFIG_SIG`(直接引用,不重新推导) | NOISE_TRANSFER / ML / 各州重标定 flag 及其调参 |
| `noise_model` | `model_registry.resolve()` 的 `id@source` | registry activate,或 NOISE_MODEL_ID 覆盖 |
| 各输入产物 | registry.json / calibration.json 走**内容哈希**;rf.pkl(114MB) / WorldCover lc.vrt 走 size+mtime | 换产物(含"文件不存在"这个状态本身) |

**它覆盖不到什么**(stamp.py 头注释里写清了):在 .vrt 底下就地重写的栅格瓦片,
以及不改 size 和 mtime 的原地修改。换镶嵌图是部署动作,配重启即可由 `code` 项兜住。

## 改了哪些文件(★Bo 合并时最看重这个)
```
 CHANGES.md                     |  (本文件)
 property_scores/api/stamp.py   |  新增。指纹计算 + components() 明细
 property_scores/api/main.py    |  +GET /version;/scores 响应加 model_stamp;
                                |    startup 事件里把 code revision 钉死
 tests/test_stamp.py            |  新增 20 个用例
```
(准确清单跑 `git diff master..scores-model-stamp-20260806 --stat`)

## 有没有要注意的

- **指纹由运行中的进程算,不由部署脚本写文件。** 部署脚本只知道"我拷了什么",
  不知道服务重启没有、这台机器上 `NOISE_MODEL_ID` 有没有覆盖 registry、拷过去的
  产物是不是真被加载了。这三种情况的后果都跟"根本没有指纹"一样。

- **code 项是打分代码的内容哈希,不是 repo 的 git HEAD**(第一版是 HEAD,review
  打掉了)。本 repo 里 docs/、CHANGES.md、scripts/、tests/、api/static/*.html 跟
  打分模块放在一起,近期 git log 里全是 docs-only 和静态页 commit。按 HEAD 算等于
  "改个 README 就把下游全部 parcel 的缓存分数清空"——每个地址 9 个模型重算一遍,
  而那次改动根本动不了任何数字。同理用内容哈希而不是 mtime:rsync / 重新 clone
  重写了一个没变的文件,不该算变更。`git HEAD` 仍在 `/version` 的 `repo_head`
  里(只给人看,不进指纹)。

- **code revision 在 startup 解析,不是第一次用的时候。** 部署 = `git pull` 然后
  重启,两者之间有个窗口:工作树已是新 commit,跑着的还是旧代码。在这个窗口里惰性
  解析会报出新 commit,下游于是清空缓存、**用旧代码重算一遍、盖上新指纹**;等真
  重启了指纹没变,那批旧代码算出来的值就被永久信任。
  `test_startup_pins_the_code_revision_before_first_use` 盯这条。

- **`/scores` 响应自带 model_stamp**,不是只让下游 poll `/version`。`/version` 回答
  "现在是什么",响应字段回答"这份数据是谁算的"——下游要存的是后者。poll 和实际打分
  之间隔着时间,中间可能重启过,两个必须分开。

- **`/version` 只对内。** 生产绑 127.0.0.1,且不在 DA Leads proxy 的 endpoint 白
  名单里(`web/property_scores_proxy.py`),所以 components 里的产物大小和 commit id
  不会公开出去。

- **指纹排序后再哈希**,所以往 components 里加一项的位置不会平白把下游缓存全清掉。

- 不涉及依赖、迁移。新增一个**可选**环境变量 `PROPERTY_SCORES_REV`(不设也能跑,
  退到打分代码内容哈希)。

## 验证情况

- `python3 -m pytest -q --ignore=tests/test_noise.py` → **170 passed, 2 failed**。
  两条 failed 都与本改动无关,都对着 master 复核过:
  ①`test_noise_surface.py::test_transfer_inputs_probe_reads_files_not_the_environment`
  —— 这台机器没装 rasterio(`tests/test_noise.py` 因同一原因 import 不了,故 ignore);
  ②`test_aircraft_anef.py::test_lga_comes_only_from_the_victorian_source`
  —— 实时打 VicPlan 外网,间歇性红(单跑也红,重跑就绿)。
- 新增用例逐条"先弄坏验红":把哈希改成常量、把"产物缺失"和"产物存在"映射成同一个
  token、删掉 `/scores` 的 model_stamp 字段、去掉 startup 钉死那步、把 repo HEAD
  塞回指纹、把静态页放回哈希、把 JSON 产物改回 mtime——各自都能让对应用例变红。
- 本机真产物实测 `components()`(连续调用指纹稳定):
  `code=py:cfd556ce1104ebc8 / noise_config=2026-06-09-quincunx:src2:t0:m0:r-:k-: /
  noise_model=eu-transfer-v1@registry / noise_registry=sha:… / noise_calibration=sha:… /
  noise_rf 与 lc.vrt 走 size:mtime`。
- **生产只读实测**(把 stamp.py 拷到 Oracle 临时跑,跑完删掉、`git status` 干净):
  生产 env 是 `NOISE_TRANSFER=1 NOISE_QUIET_RECAL=1 NOISE_RAIL_RECAL=1`,
  `noise_config` 因此是 `…-nswquiet-nswrail:src2:t1:m0:r8:k-:`,与本机不同 ——
  这正是指纹要抓的那类差异(2026-08-03 噪声导出事故同源)。

## 下游配套 + 发布顺序

DA Leads 分支 `cache-purge-hook-20260806`:`web/scores_stamp.py` poll `/version`
(每 worker 5 分钟一次,不在请求路径上)、给缓存 payload 套指纹信封、指纹不符即
miss(`surf:*` 面数据同样套信封 —— 它的噪声网格也来自本服务),并把 `scores:v7`
的 TTL 从 90 天降到 31 天(不是 14:按月计费下同址当月重查免费,TTL 短于最长月份
等于白算九个模型)。

**先发本服务,后发 DA Leads —— 这是成本问题,不是正确性问题。** DA Leads 拿不到
指纹时 fail-open(照常吃缓存),顺序反了不会坏。但生产 886 行缓存**全是旧格式的裸
payload**,没有信封,所以无论什么顺序,DA Leads 一上线它们就全部作废重算
(140 条 `scores:*` + 13 条 `surf:*`,每条首次访问要重跑九个模型)。先发本服务只是
省掉**第二次**重算:否则那批会先被写成 `wrap(scores, None)`,等 `/version` 能答了
再作废一次。
