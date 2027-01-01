# HTML 前端（photonmap/templates）

`templates/photo_map.js` / `templates/photo_map.css` 是与 Python 无关的静态资源，导出时原样复制到 `<输出目录>/files/`，Leaflet / Google Maps / 百度地图三个模板共用同一份逻辑。

- 地图标记直接是照片缩略图（`files/markers/`），点开是灯箱大图（`files/full/`）；灯箱里显示拍摄时间 / 坐标（WGS-84 与地图系）/ 海拔 / 文件名，并提供「打开本地原图」——指向 `file://` URI，由 `html_base` 依据 `PhotoRecord.path` 生成。
- 侧边栏列表只有缩略图 + 文件名，**不显示坐标与时间**（这是产品要求，地图标记本身同理）。
- **按屏幕像素距离聚合**：当前缩放下像素距离小于 `gap`（三套模板统一 **80px**）的照片合并成一簇，地图上只显示「离簇中心最近」的那张作为代表标记，右下角叠数量角标；放大后距离拉开会自动拆成多个标记。标记实际占位 68px（CSS 64px + 2px 边框），`gap=80` 保证相邻簇不重叠。
- **关键约束**：两点的屏幕像素距离只取决于 zoom，与平移无关。所以聚类只在缩放结束后重算（`ClusterView.update()`），平移时只刷新角标位置（`syncBadges()`，必须用簇中心的经纬度重新换算当前像素，不能沿用缩放时算出的旧像素）。
- 聚类算法 `clusterByPixel()`：桶宽 = `gap` 的网格分桶 + 只查 3×3 邻桶 + union-find 单链合并（连通分量）。同一格子里照片超过 64 张（坐标几乎完全相同）时整格直接合并，避免两两比较退化成 O(n²)。
- **角标与胶卷统一用 body 级 `position: fixed` DOM 层**（`.pm-cluster-layer`），不依赖各家地图的 label API（Google `marker.setLabel` / 百度 `BMap.Label` 的行为与 z-index 差异大）。CSS 分层：cluster-layer 700 < strip 800 < 灯箱 9999。
- 点代表标记：簇内 1 张 → 直接打开灯箱；>1 张 → 底部弹出横向胶卷（`PhotoMap.Filmstrip`），列出该簇全部缩略图，点其中一张 → 灯箱切到该子集（`lightbox.setPhotos()`），页码变成簇内计数、←/→ 只在簇内循环。
- **胶卷多选移动**（只有 serve 模式给 `canMove: true`）：胶卷工具栏有「改变位置」按钮，点后进入选择态（缩略图打勾、可全选），点「移动到所选」通过 `photonmap:move-photos` 把照片 key 交给壳页面，复用定位浮层选点，确认后走 `/api/locate/batch`（`mode: "same"` + 每张各自的令牌）。静态导出没有写盘能力，不显示这个按钮。
- **单张照片标记可拖动**：`ClusterView` 只对「独占一个标记」的照片调用 `adapter.setMarkerDraggable(marker, true, onDrop)`（聚类代表标记拖走哪张说不清，保持不可拖）。拖完先弹 `.pm-drag-bar` 确认条，点「保存」才发 `photonmap:drag-move` 给壳页面；取消或写入失败时按记录的原始经纬度把标记放回去。
- **灯箱点图即关**：点图片本身、图片外空白或背景都关闭灯箱（不用去找 ×）；放大后拖动平移结束那一下不会被当成点击关闭（`movedPx > 3` 判定）。图片默认 `cursor: pointer`，放大后变 `grab`。
- Esc 只关闭最上层 UI：先关灯箱、再关胶卷（胶卷处于多选态时，Esc 先退出选择态）。归属在 `document` 的 **capture 阶段**判定（`event.__pmEscOwner` = `lightbox` / `strip`），灯箱与胶卷各自的 keydown 监听器据此决定是否响应——否则灯箱先关掉 DOM class 后，胶卷会误以为可以关闭，同一次 Esc 把两层一起关掉。
- **只有「高德官方」和「百度」两个引擎要联网加载外部 JS SDK**，其余三个（Leaflet / Google 瓦片 / 高德瓦片）用的都是本地 `leaflet.js`。这两家的 SDK **必须异步加载**，不能写成 `<script src="https://...">`：同步标签挡在所有本地脚本之前，浏览器得等外网脚本下载执行完才继续解析页面，国内网络下整页白屏好几秒；百度 v3.0 的同步加载还会用 `document.write` 串行注入子脚本，更慢。现在的形态：
  - 动态 `document.createElement('script')` + `appendChild`，带官方 `callback` 参数（高德 `callback=initAMap`、百度 `callback=initBaidu`），SDK 加载完会调用这个全局函数
  - `<link rel="preconnect">` + `dns-prefetch` 写在 `<head>` 最前，解析阶段就建好 DNS/TCP/TLS
  - 页面里有一个 `#pm-loading` 占位层，就绪后加 `.hidden` 淡出；失败或 15 秒超时把错误写进 `#warn`，不留白屏
  - 主逻辑整体包进 `window._pmOnAMapReady` / `window._pmOnBaiduReady`，SDK 就绪后才建图。**回调要在最外层定义**——异步脚本可能先于主脚本块返回
  - `postToParent()` 带消息缓冲：SDK 就绪前要发给壳页面的消息先入 `_pmMsgBuffer`，就绪时 `_pmFlushBuffer()` 回放。壳页面在 iframe `load` 后就发消息，异步化后订阅还没建好，不缓冲会丢
- **标记是懒建的**（`ClusterView`，2026-12-04 起）：以前 `init()` 给每张照片都调一次
  `adapter.createMarker`，几千张照片就是几千个标记（Leaflet 是 DOM 节点，高德/百度是重量级
  Overlay），这是大数据量下最重的一笔开销。现在只有「簇的代表」和「散开圈的成员」才建标记，
  视口外的还会被回收（`recycleMarker`），平移回来再重建。
  - **模板里不要直接摸 `clusterView.markers[i]`** —— 标记可能被回收过，那儿拿到的是 null。
    要用就调 `clusterView.getMarker(i)`，没有会现建。
  - 视口判定走 `adapter.container.getBoundingClientRect()`，外面留一圈
    `viewportMargin`（160px）缓冲，平移时不会立刻露白。
  - `lazy: false` 可以退回「标记常驻」的旧行为（测试用）。
  - 改这块前先看 `tests/js/lazy_markers.test.mjs`（单测）与
    `tools/e2e_lazy_markers.mjs`（真实浏览器数 DOM 里的标记节点）。
- **热力图**（`PhotoMap.Heatmap` / `createHeatmap`，在 `photo_map.js`）：照片密度层，四引擎共用一份 canvas 实现。
  - **不要接各引擎原生热力库**：Leaflet 要 `leaflet.heat`、Google 要 visualization、高德/百度各有 HeatMap 插件 —— 四份实现 + 新增 vendor 资源，还破坏「导出页完全离线可用」。现在统一走 `adapter.toPixel` 投影 + 自绘核密度（离屏算灰度网格 → 色标着色），零第三方依赖。
  - 纯函数 `heatDensity` / `heatColor` / `heatPaint` 不碰 DOM，node 侧 `tests/js/heatmap.test.mjs` 直接单测；`mount()` 才建 canvas 与工具列按钮。
  - 四个模板在 `Geo.mount()` 之后各加一行 `PhotoMap.createHeatmap(adapter.container, adapter, function () { return PHOTOS; })`；**必须用 getter 现取 PHOTOS**（serve 模式会整体替换）。amap 模板有异步 SDK 双路径，两处都要挂。
  - canvas 是覆盖层（`pointer-events: none`，z-index 650），缩放/平移走 `adapter.onZoomChange` / `onMove` 合并到一帧重绘；开关按钮复用 `.pm-map-tools` 列（`pm-tool` 同款）。`destroy()` 解绑监听并摘节点。
- 四个模板各自实现一份 `adapter`，把四套地图的 API 抹平。契约共 17 项：`container` / `getZoom` / `panTo` / `toPixel` / `fromPixel` / `createMarker` / `createVideoMarker` / `setMarkerPosition` / `setMarkerVisible` / `setMarkerDraggable` / `removeMarker` / `onZoomChange` / `onMove` / `createGeoPoint` / `createGeoLine` / `createGeoArea` / `removeGeo` / `fitBounds` / `setGeoVisible`：
  - `panTo(lat, lon, zoom)`：把地图移到某个点，zoom 不给就保持当前级别（轨迹播放用）。注意各家的坐标顺序不一样：Leaflet 是 `[lat, lon]`，Google 是 `{lat, lng}`，百度与高德是 `(lon, lat)`
  - Leaflet：`map.latLngToContainerPoint()` / `map.containerPointToLatLng()`，事件 `zoomend` / `move`
  - Google：**不要用 `MapProjection`**。它的方法名在版本间反复变动（`fromLatLngToDivPixel` / `fromLatLngToContainerPixel` / `fromLatLngToPoint` 轮流缺），当前版本原型上只有 `fromLatLngToPoint` / `fromPointToLatLng`，且无效 key 下还是 stub。改成自己按 Web Mercator 换算容器像素（`mercatorWorld()` / `mercatorLatLon()`），只依赖 `getCenter()` / `getZoom()` / `getDiv()`；实测与 Google 渲染出的标记位置误差 < 1px。事件 `idle`（缩放过程中投影还没更新，只能等 `idle`） / `bounds_changed`
  - 百度：`toPixel` / `fromPixel` 必须成对用**地图容器视口像素**坐标系：`map.pointToPixel(new BMap.Point(lon, lat))` 与 `map.pixelToPoint({ x, y })`（与标记 DOM 中心误差 0px，`moving` 中实时更新）。**严禁与 `pointToOverlayPixel` / `overlayPixelToPoint` 混用**——后两者是随地图平移的「图层局部坐标」，平移后同一屏幕像素两套 API 反算经纬度可相差数百公里，会把聚类质心和代表标记挪到别的地区；也不要用中心点 `perLon/perLat` 线性外推（离中心远非线性误差大）。`onMove` 同时绑 `moving`（拖动中跟手同步角标）与 `moveend`；另提供 `onMoveEnd`（`moveend`）让 `ClusterView` 在平移/程序跳转结束后重跑 `update()` 补齐新进入视口的懒加载代表标记，防止「只有数字没有缩略图」。
  - `onZoomChange` / `onMove` **必须返回解绑函数**（`ClusterView.destroy()` 靠它摘掉监听，否则每次重建视图都会多挂一组监听）。`removeMarker` 用于销毁标记。
- **胶卷按业务 key 记照片，不记数组下标**：`Filmstrip` 打开时把 `photo.key`（静态导出退到 marker+坐标）存进 `keys`，每次渲染/点击都用 `findIndex` 重新解析成当前 `PHOTOS` 里的下标。照片列表在 serve 模式随时会被整体替换（确认位置、轮询发现变化），存旧下标会让点击串位甚至打开空照片——表现就是「点了没反应」。`onPick(k, photoIndex, indices)` 的第三个参数是当前解析出的下标表，模板用它组灯箱子集，不要再依赖打开时记住的簇下标。
- **图片一律 `loading="lazy" decoding="async"`**（地图标记、侧栏缩略图、胶卷缩略图）：4000 张照片的目录一次会建几千个 `<img>`，不加懒加载就是几千个并发请求，服务端和浏览器都会被打爆（连接被拒、部分图片加载失败）。现在只有视口附近的那几十张真正下载。
  `loading` 要在设 `src` **之前**写好，否则浏览器已经开始下载了。
- **侧栏列表用文档片段一次性挂上去**（`PhotoMap.renderList` 与壳页面的 `renderLists`）：
  逐条 `appendChild` 会让浏览器每插一条就重排一次，几千张照片时页面会明显卡顿。
  列表项也**不要拼 HTML 字符串**：用 `createElement` + `textContent` 搭，省掉每条一次 HTML 解析。
- **地图「隐藏照片」**：Leaflet 系引擎（叶子/Google/高德）把「照片标记」作为**右上角图层控件里的一项**（`L.control.layers` 的 overlay，默认勾选；取消勾选切 `body.pm-hide-markers`，CSS 隐藏 `.leaflet-marker-pane` / `.pm-cluster-layer`）。百度没有图层控件，用左上角一个紧凑的 `.pm-tool` 按钮（文字「照片」）切换。
- **点地图收起胶卷**：地图 click 事件里调 `strip.close()`（Leaflet/Google 直接连；百度忽略 `event.overlay`，点标记不算）。点代表标记打开胶卷不会被立刻关掉——Leaflet marker 默认不冒泡到 map click。
- **胶卷支持滚轮横向滚动**：`.pm-strip-track` 的 `wheel` 监听把纵向 delta 加到 `scrollLeft`（`passive:false` + `preventDefault`），照片超出屏幕时不用拖滚动条；内容没超出时不拦截。
- **放大后把同点位的少数几张散开（spiderfy）**：`ClusterView.update()` 里，簇内 2–16 张且 `adapter.getZoom() >= 15` 时，按圆周把成员摆开（半径 `max(72, n*76/2π)`），每张单独可点、可拖；此时点标记直接开灯箱而不是弹胶卷（`select()` 里 `cluster.spidered` 分支）。照片更多或缩放不够时仍按整体显示 + 数量角标。
- **圈内导航只在圈里循环**：散开的圈里点一张，`select()` 传整簇下标 + 第三参 `scoped=true`；四个模板的 `onSelect` 据此把整簇子集交给 `lightbox.setPhotos(subset, at)`（`at` 是点中那张在子集里的位置），而不是 `lightbox.open()` 打开完整图集。灯箱的 `show()/step()` 按 `this.photos.length` 取模，于是上一张/下一张、键盘 ←/→ 都只在圈内循环，页码显示圈内计数。**别把 `spidered` 误当成单张**：只传 `[photoIndex]` 会让模板走 `open()`，翻页就跳到圈外。关掉灯箱后从侧栏再打开走 `open()`，恢复完整图集。
- **照片列表可动态替换**（`serve` 模式需要）：`ClusterView.setPhotos(photos)` 内容没变只重算聚类，变了就 `destroy()` 后整体重建标记；`Lightbox.setAllPhotos(photos)` 更新完整图集（正在看某一簇子集时不动它）；`Filmstrip.setPhotos(photos)` 更新胶卷引用的照片表。比较是否变化用 `photoKey()`（标记图路径 + 坐标），不能用对象引用——服务端每次都返回新对象。
- **待确认定位的标记**（`PhotoMap.PendingView`）：位置还没定的照片按候选位置显示，角标是虚线「?」。**不参与聚类**——位置本来就不确定，聚在一起没有意义。这些标记用 `createMarker(..., zIndexOffset=-1000)` 压在已定位照片下面（Leaflet 用 `zIndexOffset`，Google 用 `zIndex`，百度尽量 `setTop(false)`），否则候选点常常和已定位点重合，「?」会盖住真位置、把点击截走。
- **`createMarker(lat, lon, photo, onClick)` 传的是照片对象不是下标**：`PendingView` 有自己的照片数组，用下标会跟 `ClusterView` 的下标冲突。图标 URL 从 `photo.marker` 取。
- **Leaflet 随包发布**：`templates/vendor/` 下是 Leaflet 1.9.4 的 js/css 与配图，导出时复制到 `files/vendor/`，页面引用 `files/vendor/leaflet.js`。这样导出的页面完全离线可用。
- `PhotoMap.coordCount()`：所有照片挤在同一个坐标时 `fitBounds` 会缩到街道级别，模板里改用固定 zoom 15 兜底。

## 地理文件导入（`templates/geo_import.js`）

四个地图模板都能导入 KML / KMZ / GPX / GeoJSON，把点位、轨迹线、面画到地图上。

- **`geo_import.js` 是唯一的新模块**：UMD 形态，浏览器挂 `window.PhotoMap.Geo`，node 侧 `module.exports`。
  - `photo_map.js` 结尾必须用 `Object.assign` 合并（不能整体覆盖），否则先加载的 `PhotoMap.Geo` 会被抹掉；
  - **加载时顶层不许碰 `document`**（node 里没有 DOM），DOM 操作全放在函数内部；
  - **不引用 `PhotoMap.coord`**：坐标换算由调用方（模板）注入。
- **XML 解析器是自己写的**（约 200 行）：因为 node 里没有 `DOMParser`，自己写才能用 `node --test` 给 KML/GPX 解析写自动化测试。解析只处理 KML/GPX 用得到的结构（CDATA、注释、实体、命名空间前缀），不处理 DTD/外部实体。
- **导入的坐标一律先折成 WGS-84 存储**（`Geo.createLayer`），画的时候按当前底图基准换算；底图切换时**必须** `geo.redraw(system)` 重画，否则线会偏几百米。
- **文本一律纯文本**：名称/描述只能经 `textContent` 渲染；要放进 HTML 必须用 `photo_map.js` 里的 `PhotoMap.esc()`。
  `stripHtml` 的三步顺序不能换：**反转义实体 → 删标签 → 去掉残留的 `<`**（HTML 里只有 `<` 能开启标记；`>` 单独出现是普通文本，正文里的「温度 > 30」不该掉符号）。
- **颜色必须经既有校验**才准进 style；KML 的 `aabbggrr` 转 `#rrggbb`；`styleUrl` 引用文档级 `<Style>` / `<StyleMap>`。
- **源坐标基准默认 WGS-84**：国内不少工具导出的 KML/GPX 其实是 GCJ-02。地图上**不再给基准切换的下拉框**，统一按规范取 WGS-84；确实要按 GCJ-02 读时由调用方传 `options.sourceSystem`（`'wgs84'` / `'gcj02'`）。
- **导入的要素不参与照片聚类**，单独一层（Leaflet 的图层控件里有一项「地理文件」）。
- **左上角工具列** `.pm-map-tools`：所有地图小按钮（3D、照片/视频开关、导出、导入）都排在这一列里，按钮本身不绝对定位。**「导入」按钮排在「导出」下面**（serve 模式交壳页面入库，静态导出模式临时画在地图上）。
  「定位」「清空」两个按钮已撤掉（清空会误伤导入图层，定位在侧栏点地点时本来就会做），但 **`geo.fit()` / `geo.clear()` 两个 API 必须留着** —— 四个引擎页收到 `photonmap:load-geofiles` 快照时是 `geo.clear(); geo.loadEntries(...)` 这样用的。
  **这一列的控件要同宽同高**：导出格式原来是个原生 `<select>`，下拉箭头加上「GeoJSON」字样实测有 81px 宽，而同列按钮只有 38px，比例全乱；现在换成一个 `.pm-tool pm-export-format` 小按钮，显示当前格式（KML / JSON），点一下轮换，完整格式名放在 title 里。`.pm-export-format` 只留 `min-width` 与居中，其余样式跟 `.pm-tool` 共用。
  整列统一宽度由 `.pm-map-tools .pm-tool { min-width: 60px; text-align: center; }` 给。**按钮文案不要超过四个字** —— 同列宽度上限 64px，`tools/e2e_heatmap.mjs` 会断言这一条。
- **名称标签默认不画，要看名字得自己打开**（2026-12-29 用户反馈「把照片和视频的名称也显示出来了，太乱」）：
  导入的 KML 里 `<name>` 常常就是照片/视频的文件名（PhotonMap 自己导出的就是「2026-09-30 145921.mov」这种），一屏几百个文件名会把地图糊成一片。
  - 图层开关：`layer.setLabelsVisible(bool)` / `layer.labelsVisible()`；**切换要重画**（标签画在图标里，不是另开一层 DOM），重画时逐项显隐状态照旧保留。
  - 界面开关：地图工具列的「名称」按钮（`.pm-tool-labels`，打开时加 `.pm-tool-on`）+ 侧栏「地点」标题旁的「名称」按钮（`#geo-labels-toggle`）。**两边状态一致**：地图页每次回报地图项时带上 `{ labels: 开没开 }`（`onItems(items, state)` 的第二个参数），壳页面靠它回显。
  - 协议：`photonmap:geo-control` 的 `action: 'labels'`（`visible`）。
  - 单测 `tests/js/geo_import.test.mjs`；端到端 `tools/e2e_kml_folders.mjs`。
- **视野导出**（serve 模式，`geo_import.js`）：工具列「导出」按钮把当前视野内已定位的照片/视频写成 KML / GeoJSON 下载，仅坐标与元数据（不含缩略图/媒体）。
  - 只在 `opts.live` 且模板传入 `getPhotos` 时才显示；四个模板都在 `Geo.mount` 里传 `live: LIVE` 和 `getPhotos: function () { return PHOTOS; }`。
  - **必须用 getter 现取 PHOTOS**：serve 轮询/切底图会整体替换 `PHOTOS`，挂载时缓存引用会导出旧数据。
  - 视野范围由 `adapter.fromPixel(0,0)` 与 `fromPixel(w,h)` 取角点，与 rows 里的 `lat/lon` 同基准（Leaflet 系 WGS-84、高德 GCJ-02、百度 BD-09），筛选不换算；写入文件时取 `wgs_lat/wgs_lon` 折回 WGS-84。
  - 待确认照片不导出（坐标是候选值）；跨 180° 经线的视野按两段区间判断。
  - **按地点命名**：导出时取视野中心（折回 WGS-84）调 `/api/geocode/reverse` 反查地名做文件名，失败退回 `photos-viewport`；`safeFileName()` 去掉 Windows 非法字符。反查走 `opts.fetch`，node 测试可注入桩。
  - **分层地址命名（2026-12-30）**：文件名改为按「省_市_区_地名」拼（国外同构逐级拼：州/省_市_区_街道名）。
    - 层级来自服务端 `/api/geocode/reverse` 的 `hierarchy` 字段（`country`/`state`/`city`/`district`/`street`/`name`），由多源合并而成（Photon 最全；Nominatim 常超时、百度网页版被人机验证拦、高德需 key），**缺级直接少一段，不补占位符**。
    - **中国地址层级归一化（2027-01-01）**：OSM 的 `city`/`county`/`district` 在中国错位严重（景德镇把「珠山区」填进 city、「景德镇市」填进 county；江苏把「平江街道」填进 district）。`geocode.normalize_cn_hierarchy()` 用内置民政部 2025 年末省/市/区县表（`cn_admin.py`，CC0）定级并由区县补地级市，再用街道→区县表（`cn_towns.py`，MIT，同省唯一命中才用）补区县；国外地址与既有 `label` 不受影响。单测 `tests/test_cn_hierarchy.py`。
    - 前端纯函数 `placeFileBase(levels)` 拼基名、`placeFileName(levels, ext)` 出完整文件名；段内空格也换下划线（`San_Francisco`），同值只保留一段（直辖市不拼成「上海市_上海市」）。
    - `reversePlaceFull()` 取完整反查结果（`reversePlace()` 只取短标签，保留给既有调用方）。
  - **视角元数据**：KML 写到 `<ExtendedData><Data name="photonmap">`，GeoJSON 写到顶层 `photonmap`，含 place / lat / lon / zoom / system（视角坐标固定 WGS-84）；`readViewMeta()` 读回。
  - **桌面导出落盘（2026-12-29）**：桌面 WebView2 的 pywebview 默认 `ALLOW_DOWNLOADS=False` 会静默取消 `<a download>`，所以四个模板给 `Geo.mount` 传 `onSaveExport`（`postToParent` 发 `photonmap:export-file`），由 `shell.js` 按环境分流：
    - **桌面窗口（`isDesktopShell()`）且未勾「每次询问」**：POST `/api/export/save` 服务端写盘到 `launcher.json` 的 `export_dir`（未配置则写系统「下载」目录，`export_settings.py` 负责排他 `-2` 防覆盖、后缀白名单 `.kml/.geojson/.json`），弹右下角 `#export-notice` 提示完整路径 + 「打开所在文件夹」（POST `/api/export/reveal`，仅限导出目录内文件）。设置面板末尾 `#export-block` 改 `export_dir` / `ask_each_time`（持久化在 `launcher.json`，GET `/api/export/prefs` 读、POST `/api/export/settings` 写并校验 session）。
    - **桌面勾选「每次询问」或浏览器网页模式**：壳页面回发 `photonmap:export-download` 给 iframe 走原 `downloadText` `<a download>`（浏览器模式默认行为保持不变；桌面每次询问依赖 pywebview 原生另存弹窗）。
    - 定位标定「导出备份」同样：桌面默认模式走 `/api/export/save` 写进导出目录，其余保持原下载。
  - 纯函数 `viewportBounds` / `selectInViewport` / `buildViewportKml` / `buildViewportGeoJson` / `readViewMeta` / `safeFileName` / `reversePlace` 挂在 `PhotoMap.Geo` 上，node 侧可直接单测。
- **右键导出先选保存文件夹（2026-12-31）**：右键「导出此点 / 此簇 / 此照片」在桌面模式下**先弹目录浏览面板让用户选文件夹**，选完才落盘。
  - 用户原话：「右键导出，文件直接下载到了某人文件夹，我希望可以让我选择文件夹再下载」。
  - **做法**：右键导出在 `deliverViewportExport` 的 meta 里带 `pickFolder: true` → 壳页面 `handleMapExport` 看到 `info.pickFolder` 就先 `await pickExportFolder()`，拿到目录后带着 `target_dir` 调 `/api/export/save`。
  - **复用已有面板**：用的是设置面板那套目录浏览面板（`#browse` + `/api/browse`），新增 `BROWSE_MODE = 'export-once'` 分支 —— 与 `'export'`（改全局导出位置）分开：这次导出**只影响这一次**，不改 `launcher.json` 的 `export_dir`。面板标题「选择这次导出的保存文件夹」，按钮「保存到这个文件夹」。
  - **取消 = 不落盘**：用户点「取消」或按 Esc → resolve null → 提示「已取消导出，没有保存文件」，**不静默写回下载目录**（那正是用户嫌的行为）。取消/确定都要清掉一次性回调 `EXPORT_ONCE_RESOLVE`，否则 Promise 悬挂、导出流程卡死。
  - **视野导出（工具条「导出」）不带 `pickFolder`** —— 行为与原来一致（直接落全局导出目录）。工具条「导出」是高频操作，右键才是「这次要单独放个地方」。
  - **服务端**：`/api/export/save` 新增可选 `target_dir`（不传 = 落全局导出目录，老行为不变）；目录不存在 → 400 中文错误。`reveal_export_file` 新增 `extra_roots` 参数 —— 「打开所在文件夹」只放行**服务端自己写过的目录**（`server.export_dirs`），不放行客户端传的任意路径。
  - **浏览器模式**：网页没法弹自定义目录选择器，仍走浏览器下载通道（行为不变）。
  - 单测 `tests/js/export_pick_folder.test.mjs`（4 例）；端到端 `tools/e2e_export_point.mjs` / `tools/e2e_export_photo_cluster.mjs`（共享辅助模块 `tools/e2e_export_pick_folder_helper.mjs`，后缀 `_helper.mjs` 的文件不会被 `run_e2e.mjs` 当测试脚本跑）。
- **右键「导出此点」（2026-12-30）**：右键地图空白处 → 菜单「导出此点」，反查该点地名、按分层地址命名，导出一个只含该坐标的 KML / GeoJSON。
  - 三个引擎模板（Leaflet / 百度 / 高德）都加了菜单项，调 `geo.exportPoint(lat, lon, 'kml')`；**谷歌模板不启用右键菜单**（只服务静态导出，没有写盘通路，保持原样）。
  - `exportPoint` 返回 Promise（反查是异步的）；`buildPointKml` / `buildPointGeoJson` 生成单点文件，`<ExtendedData>` 同样写视角元数据，导入后侧栏能照常显示地点。
  - 保存位置与视野导出同一条通路（`onSaveExport` → 壳页面 → 导出目录 / 另存为弹窗 / 浏览器下载）。
  - 反查失败时退回坐标兜底名 `point-<lat>_<lon>`，不报错。
  - 单测 `tests/js/export_point.test.mjs`；端到端 `tools/e2e_export_point.mjs`。
- **右键「导出此簇 / 此照片」（2026-12-31）**：右键簇代表标记 → 「导出此簇（N 个）」导出簇内全部照片/视频；右键单张标记 → 「导出此照片」只导出这一张。
  - `ClusterView.clusterOf(i)` 反查所属簇，`onMarkerContext` 第四参把簇交给模板；`spidered` 散开的圈按单张处理。
  - `geo.exportPhotoRows(rows, center, format)` 统一生成 KML（按拍摄日期分组、附拍摄轨迹与视角元数据），center 先折回 WGS-84 再反查分层地址命名；反查失败兜底 `cluster-N-<lat>_<lon>` / `photo-<lat>_<lon>`。
  - 三个实时引擎模板接线，保存位置与视野/单点导出共用 `deliverViewportExport`；谷歌静态模板不启用右键菜单。
  - 单测 `tests/js/export_photo_cluster.test.mjs`；端到端 `tools/e2e_export_photo_cluster.mjs`。
- **KML 标准视角元素 `<LookAt>`（2026-12-31）**：导出的 KML 带 Document 级 `<LookAt>`，Google Earth 打开文件即定位到导出时的视角（Pro 会从当前视角飞过去），**不需要 gx:Tour**。
  - `<LookAt>` 只有「视距 range（米）」没有「缩放级别」：按「可见地面宽度一致」换算 —— 墨卡托每像素米数 `156543.03392·cos(lat)/2^zoom` × 视口像素宽 = 地面宽度 W，再按 Google Earth 默认水平视场角 60° 反解 `range = (W/2)/tan(30°)`（tilt=0 时可视地面宽度 = 2·range·tan(hfov/2)）。
  - 依赖视口像素宽是**有意的**：同一 zoom 下视口越宽可见范围越大，「范围一致」比「zoom 数字一致」更贴近用户所见。
  - `<gx:horizFov>` 只在 tour 中生效，普通 LookAt 写了没用，故不写；换算直接采用 GE 默认 60°。
  - 三个 KML 生成入口（视野导出 / 单点 / 簇与照片）统一经 `lookAtXml(view)` 写；`range` 算不出（无 zoom 或取不到视口宽度）时**不写 `<LookAt>`** —— 不写错的视距比不写强。`zoomToRange` / `lookAtXml` 挂在 `PhotoMap.Geo` 上供 node 单测。
  - **陷阱**：`Number(null)` 是 0，把 null 的 zoom/range 当成有效值会写出「全球视角」的视距或 range=0；两处都要显式挡 null。
  - PhotonMap 自己的导入不受影响：解析器只认已知元素，`<LookAt>` 被忽略；自定义 `<ExtendedData>` 元数据照旧读回。
  - 单测 `tests/js/kml_lookat.test.mjs`；e2e `tools/e2e_export_point.mjs` 里加了落盘 `<LookAt>` 与 range 换算的断言。

## 导入地理文件与地点侧栏

- **导入入口在地图左上角工具列，不在侧栏**：工具列里只有「导入」一个按钮，排在「导出」下面。
  - **「导入」= 普通多选输入框（`.pm-geo-file-input`）**：系统对话框是浏览模式 —— 能进到文件夹里、看得见里面的文件、
    按住 Ctrl / Shift 原生多选，选完直接导入。
  - **浏览模式的输入框绝对不能加 `webkitdirectory`**：加了浏览器就把对话框切成「只能选文件夹」模式，列表区只显示子目录 —— 用户选的文件夹里只有 KML 文件时就是一片空白，非要点「确定」才看得到文件（2026-12-29 用户反馈）。
  - **输入框不要设 `accept`**：带扩展名过滤时目录选择器会藏掉不匹配的文件，整夹导入就漏东西了。过滤放到前端按后缀做（白名单与服务端 `geofiles.py` 的 `ALLOWED_SUFFIXES`、壳页面的 `GEO_SUFFIX` 一致）。
  - **「导入目录」入口已于 2026-12-31 下线**（用户要求取消）：它用 `webkitdirectory` 目录框 + 自建的 `.pm-geo-pick` 清单面板，与浏览模式功能重叠。相关代码、纯函数（`planImportRels` / `applyPickAction` / `rootOf` / `stripRoot` / `baseName`）、CSS、单测（`tests/js/geo_import_pick.test.mjs`）与 e2e （`tools/e2e_geo_pick_panel.mjs`）一并删除。**但服务端按相对路径第一段分组的逻辑要留着** —— 早先导入过的数据仍带层级。
  - **浏览模式没有目录层级**（浏览器不给），相对路径只能用文件名顶着；同名文件按 `plainRels()` 错开成 `名字 (2).kml`，否则服务端按同一路径存副本会互相覆盖。
  - serve 模式下地图页只负责**把选好的文件递给壳页面**（`opts.onPickFiles` → `postToParent({type:'photonmap:geo-files-picked', files})`），入库与登记仍由壳页面做（注册表在服务端）。**相对路径必须单独带上**：postMessage 的结构化克隆不保留 `File.webkitRelativePath`，只剩 name 与文件本体。
  - 静态导出的 HTML 没有服务端，按钮就地解析并临时画在地图上（`opts.persist` 为假时走这条路）。
  - 原来的「从磁盘添加」（服务端浏览对话框，只登记不复制）已经撤掉，登记入口改成导入后落到服务端的副本。
- **左栏新增设置项一律加在设置面板末尾**：设置面板里已有条目的顺序是 回收站 → 密钥 → 开关 → 照片文件夹；以后加设置项就往后接，不要插到中间。已导入的「地点」（`#places-head` + `#places-list`）不属于设置，独立放在侧栏主区、`#stats-block` 之前，设置收起时也得看得见。主区只留「地图切换 / 搜索 / 待确认 / 地点 / 照片」这类每天都要看的东西。
- **桌面原生菜单承载低频入口，侧栏只留核心照片流**：`photonmap/desktop.py::build_menu()`
  建左上角「文件 / 照片 / 视图 / 工具 / 设置」菜单，回调经 `window.evaluate_js` 调
  `shell.js::nativeMenuAction()`（挂在 `window.photonmapMenu`）。带 `data-native-migrated`
  的侧栏区块只在 `body.native-menu-mode` 下隐藏；浏览器回退模式没有原生菜单，入口照常可见。
  **用户说的「顶部菜单」是这个原生菜单栏，不是地图页面内的横条** —— 0.2.22 误加的 `#topbar`
  已在 0.2.23 撤销。
- **设置面板里的「照片文件夹」本身是可折叠的**（`<details id="folder-block">`）：平时用不着切文件夹，收起来设置面板短一大截；展开状态存 localStorage。
- **照片回收站保留 30 天，过了自动清理**：服务端 `photonmap/trash.py` 的 `TRASH_TTL_DAYS`，前端对应 `shell.js` 的 `PHOTO_TRASH_TTL_DAYS`，行尾 hint 写「N 天后自动清理」（`trashDaysLeft()`，向上取整）。**两个常量改一个就必须改另一个**，`tests/js/photo_trash_ttl.test.mjs` 会读 `trash.py` 校验。删除照片时提示语也说的是「30 天内可以恢复」，别再回到「永久保留」的措辞。
- **侧栏宽度的约束**：`SIDE_MIN = 120`、`SIDE_MAX = 窗口宽 - 32`（给地图留一条），宽度存 localStorage（`photonmap.sideWidth`）。
- **拖动分隔条必须让 iframe 停掉指针事件**（`body.side-dragging #mapframe { pointer-events: none }`）：指针压在 iframe 上时父文档收不到 pointermove，拖拽当场就断 —— 这是以前「左右移动不灵活」的真正原因。事件用 Pointer Events，不用 mouse 事件。
- **吸边有两套入口**：侧栏头部右上角的「⇤」按钮（`#side-dock`，只留箭头不写「靠边」二字，完整说明放在 title 里）单击收起；收起后左沿留把手（`#side-restore`），单击拉回、拖动直接定宽度。分隔条单击是吸边，双击回到默认宽度 —— 单双击在 pointerup 里判定（`tapCounter`），不听 click：拖完浏览器还会补一个 click，拿它当单击会莫名其妙地吸边。分隔条竖线中间用 `::before` 画常驻向左箭头 `‹`（镜像 `#side-restore` 的 `›` 外观，自身 `cursor: pointer` 避免与拉伸的 ↔ 光标重合）提示贴边；桌面原生窗口下靠边按钮已迁到菜单，这个箭头是唯一常驻提示。
- **已定位照片的层级是两层**：所有文件夹收进一个一级折叠块（`details.photo-groups`，标题「文件夹（N 个）」），默认收起；展开一级块才列出各个文件夹（`details.photo-folder`），再点某个才看到照片。实测有两三百个文件夹，全平铺在侧栏里根本没法看。
  两层的展开状态都存 localStorage（`photonmap:open-photo-groups` 与 `photonmap:open-photo-folders`），重画后仍保持；而且**两层都是懒建**（`fillGroups()` / `fillItems()`）—— 一级块收起时连文件夹节点都不建，几千张照片更不会一次全建出来。
- 浏览器**不提供文件的绝对路径**（`file.path` 已被移除），所以导入的内容必须送到服务端落成副本才谈得上持久化与删除；这也是导入内容以前「刷新即失、删不掉」的根因。
- `mount()` 维护 `places` 列表：每个成功导入的文件一条，含 place / file / folder / rel / display / path / source / lat / lon / zoom / system；有视角元数据的用文件里的，没有的用要素范围中心、zoom 为空。
- 模板传 `onPlaces` 回调（四个模板都用 `postToParent` 发 `photonmap:places`）；壳页面 `shell.html` 收后在侧栏主区、**`#stats-block` 之前**的 `#places-list` 按「文件夹 → 子文件夹 → 文件 → 地点名」渲染，**文字一律 `textContent`**（文件名来自本地磁盘，不可信）。
- 点地点名 → `gotoPoint(lat, lon, zoom)` → `photonmap:goto` 给 iframe → 地图 `setView` 到该点并恢复导出时的缩放；无 zoom 时用默认 16。

### 地理文件管理（持久化）

- 服务端 `geofiles.py` 的 `GeoFileRegistry` 把条目写到工作目录的 `geofiles.json`。条目字段：`path`（磁盘路径）、`folder`（**分组标签**，可改）、`rel`（**导入时的相对路径，导入后不再改写**）、`source`（`import` = 服务端副本 / `disk` = 用户磁盘上的原文件）。
- 两种来源：**导入副本**（`store()` 落成 `<workdir>/geofiles/<原文件夹>/<原文件名>`，移除时副本**移进回收站**（保留 30 天，可恢复），**磁盘原文件一概不动**）与**磁盘登记**（`add()` 只记路径，不复制/不修改/不删除原文件）。
- **副本保留导入时的样子**：目录层级和文件名原样落盘，不再按内容哈希命名；同一份内容出现在两个路径下也是两条条目（按内容去重会让其中一个的名字凭空消失）；同一个相对路径再导入一次算**刷新**（覆盖副本、条目还是那一条）。早期按哈希命名的旧副本在同 rel 再导入时会被接管并清掉。
- API：`GET /api/geofiles`（列表、分组、回收站批次 `trash` 与逐条明细 `trash_items`）、`POST /api/geofiles`（`add`/`remove`/`move`/**`remove-folder`**/**`restore`**/**`purge`**/**`purge-all`**/**`purge-item`**；`undo` 是 `restore` 的旧名字，保留兼容，需 session）、`POST /api/geofiles/upload`（浏览器导入的内容，base64）、`GET /api/geofiles/content?path=`（只放行注册过的路径，防任意文件读取）。`/api/browse` 带 `files=true` 时额外返回地理文件。
- **删除进回收站**：副本不直接删，而是 `shutil.move` 进 `<workdir>/geofiles-trash/<批次号>/`（**移动不是复制**，恢复时能原样搬回来，字节一致），批次记录写在 `geofiles-trash.json`。`undo(token)` / `restore(token)` 把条目与副本搬回；副本在回收站里留 **30 天**（`TRASH_TTL_DAYS`），过期自动清理。磁盘登记的原文件（`source="disk"`）压根没被碰过，恢复只是把条目放回列表。
- **界面上是常驻的「地点回收站」，没有撤销提示条**：设置面板里 `#geo-trash-head`（点标题展开/收起）+ `#geo-trash-list`，`renderGeoTrash(items)` 按批次分组渲染（同批次只挂一个「恢复」按钮），每条显示文件名与 `days_left`；`#geo-trash-purge-all` 清空。`days_left` 在服务端用 `_days_left()` **向上取整**（刚删显示 30 天，与「保留一个月」对齐）。**2026-12-08 之前是左下角一条 30 秒倒计时的提示条（`showUndoBar` / `#geo-undo`），用户反馈很烦且过期后找不到入口，已整条移除** —— 别再加回来。文件名一律走 `textContent`（路径来自本地磁盘，不可信）。
- **批次里的单条可以彻底删除**（`purge-item`）：删整个文件夹会形成一个含多条明细的批次，只想扔掉其中一条时不该连带整批。`purge_trash_item(token, rel)` 删掉那一条的副本并重算批次 `label`（「… 等 N 项」），删到一条不剩才丢掉整个批次；界面上每条明细挂一个「彻底删除」（`button.danger`）。
- **地理文件参与 2 秒轮询**：`poll()` 每轮都调 `loadGeoFiles()`，回收站条目过期、别的标签页删了东西，本页面能自己跟上。`loadGeoFiles` 用 `geoFingerprint(entries, folders)` 比指纹，没变就只刷回收站、**不重发 `postMessage`**（否则地图每 2 秒白重画一遍）；iframe 刚载入必须 `loadGeoFiles({force: true})`（指纹没变不代表新 iframe 手上有数据）。往 iframe 发消息要放在**单独的 try** 里 —— iframe 正在重载时发不出去，不能连累回收站刷新。
- `add` 接受文件或文件夹：文件夹**递归**收其中全部地理文件，`rel` 记相对路径并**带上顶层目录名**（`旅行/2024/西湖.kml`），不然侧栏看不到最外层的文件夹。
- `move` **只改 `folder` 这个分组标签**，`rel` 一个字不动 —— 归类是归类，不是重命名。
- **侧栏显示路径由 `display_path(rel, folder)` 算出**：分组在最外层，导入时的目录层级与文件名原样保留。分组名与 `rel` 顶层目录名相同时不重复一遍（否则会出现 `旅行/旅行/西湖.kml`），不同时原目录名照旧留在里面（`归档/旅行/2024/西湖.kml`）。`list()` 给每条带上 `display`，前端直接用。
- 页面启动时 shell 拉注册表并发 `photonmap:load-geofiles` 给 iframe；三个 serve 模板（leaflet / amap_maps / baidu_maps）调用 `geo.clear()` + `geo.loadEntries()` 恢复地图，`loadEntries` 走 `/api/geofiles/content` 取文件内容（**并发取，再按注册表顺序画**，逐个等的话几十个文件会像卡住）。KMZ 走二进制解 zip，不能按文本解析。
- **给人看的文件名取 `rel` 末段**（`displayName()`）：副本落盘用原始文件名，不再是内容哈希。
- **侧栏地点行显示文件名，不显示文件内部记的地名**：KML 的 `ExtendedData` 里存着导出时写的地名（「云和梯田.kml」里记的是「崇头镇」），那多半是用户改名前的旧名 —— 显示要跟着文件名走。`addPlace()` 给每条地点记 `name`（文件名去扩展名）供显示，`place` 字段仍留着旧地名，只在悬停提示里出现（「原记录地名：崇头镇」）。
- 侧栏目录树：文件夹节点**可收起/展开**（状态存 localStorage，重绘后仍保持）、**可整个删除**（`remove-folder`，按显示路径匹配，导入副本移进回收站可恢复，磁盘原文件不动）；文件行带**归类下拉**与**移除**按钮。归类下拉要把当前分组补进选项：别处刚导入的分组此时还不在 `GEO_FOLDERS` 里，少了这一项浏览器会把选中值清空，看着像变成了「未分组」。
- 侧栏目录树的层级按**显示路径**（`group.display`）还原，不是按 `rel`：分组在最外层，内层目录与文件名原样保留。
- **侧栏目录树每一级都能整组隐藏**（2026-12-29 用户反馈「没有可以控制整个文件夹的隐藏按钮」）：
  目录行、文件行、KML 内部 `<Folder>` 行、单点行都有显隐复选框。
  - 协议：`photonmap:geo-control` 的 `action: 'group-visibility'`（`ids: [...]` + `visible`）——
    侧栏算好哪些点位归这个目录，**按 id 一批下发**，地图页不必再对一遍路径规则；
    `action: 'visibility'` 管单项，`action: 'folder-visibility'`（`owner` + `folder`）管 KML 内部文件夹。
  - 侧栏算 id 的规则是 `geoIdsUnder(node)`：目录节点下所有文件的所有点位（**含子目录**），一个不漏一个不多；
    单测 `tests/js/geo_group_visibility.test.mjs`，端到端 `tools/e2e_kml_folders.mjs`。
  - 目录行的复选框靠 `renderFolderRow(dir, depth, body, extra)` 的第四个参数挂上去 —— **普通的地点树不传这个参数**，行为与从前一致。
- **静态导出模式没有服务端**，`mount()` 的 `opts.persist` 为假时按钮就地解析文件、临时画在地图上（`persist: true` 由四个 serve 模板传入 —— 以前 google_maps.html 漏传，Google 引擎下的导入只临时生效，这一轮补上了）。
- **改了 `templates/` 后要重启 serve 才生效**：`install_static_files()` 在启动时把资源复制到工作目录，运行中的服务不会自动同步。所以端口上留着的旧进程会用**旧前端**骗你 —— `tools/run_e2e.mjs` 现在开跑前会逐字节比对服务提供的 JS/CSS 与工作区模板，不一致直接拒绝开跑（2026-12-08 就是被孤儿进程骗了大半天，见 `tools/serve_fixed.py` 头部）。
- **静态资源清单只有一份**：`exporters/html_base.STATIC_ASSETS` 与 `live.install_static_files()` 共用同一个常量，加新前端资源时只改这一处。
- **地址搜索的候选列表**（`#locate-hits`，2026-12-08 加）：定位浮层里搜地名**不要盲取第一条** ——
  「断桥」全国有十几个（杭州、榆林、大同、福州），各搜索服务按自己的相关性排序，
  第一条往往不是用户要去的那一个。现在把候选列出来让用户挑，点哪条落哪条，
  只有一条结果时才直接落点。列表里的地名要过 `PhotoMap.esc()`（地名里带 `<` `&` 是常事）。
  - 搜索请求要带上**当前视野中心**（`lat` / `lon`，WGS-84）——服务端靠它给同名地点排序，
    Nominatim 还会多发 `viewbox`、Photon 多发 `bbox` + `lat`/`lon`。
  - 侧栏的地址搜索（`geoSearch()`）同样带上视野中心，但那里一直是列结果让用户点，不用改。
  - 单测：`tests/js/locate_search.test.mjs`；端到端：`tools/e2e_locate_search.mjs`
    （用 CDP 拦截 `/api/geocode` 返回固定数据，**不依赖外网**，CI 上才稳）。
- **壳页面的脚本在 `shell.js` 里，不在 `shell.html` 里**（2026-12-04 搬出来的）：三千多行内联
  在 HTML 里，改代码要在模板里翻、也没法单测。现在：
  - `shell.html` 只剩结构 + 一个 `<script type="application/json" id="pm-config">` 配置块；
  - `shell.js` 是可执行脚本，IIFE 包起来，读 `pm-config` 拿配置。
  - **配置别放 `data-*` 属性上**：HTML 属性会把 JSON 里的引号转义成 `&quot;`，值被截断，
    `JSON.parse` 直接报错。要放 JSON 就用 `application/json` 的 script 块（内容不参与 HTML 转义）。
  - 语法体检在 `tests/test_shell_html.py`（`node --check` 过 `shell.js`）；
    `tests/js/photo_groups.test.mjs` 与 `tests/js/sidebar.test.mjs` 从 `shell.js` 抠代码段。
  - 端到端验证：`tools/e2e_shell_split.mjs`（真实浏览器查配置读到了、页面没报错、iframe 正常）。

- **轨迹播放**（`PhotoMap.TourPlayer` / `TourBar` / `createTour`，2026-12-04 加）：
  按拍摄时间依次走过每一张照片。壳页面侧栏的「▶ 播放轨迹」按钮发
  `photonmap:tour-start`，地图 iframe 那边用 `PhotoMap.createTour({adapter, onOpenPhoto})` 接。
  - **只收既有坐标又有拍摄时间的照片** —— 缺一个都排不出先后。
  - 播放顺序按 `taken_at` 排（ISO 字符串，字典序即时间序），**不按数组顺序**。
  - 四个模板共用 `photo_map.js` 里的实现，各模板只给适配器与「打开大图」的回调。
  - `window.__photonmap` 暴露了壳页面的内部状态（photos / knownDigests / setPhotos 等），
    端到端测试靠它注入数据 —— IIFE 把内部挡住了，只能这样给。
