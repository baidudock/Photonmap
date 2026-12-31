# PhotonMap 架构细节

> 这份文档承接 `CLAUDE.md` 省略的实现细节。需要深入某一块时再读对应章节，
> 不要一次性全读（它比 CLAUDE.md 长得多）。

## 两种运行形态

- **export**：一次性产出静态文件，照片列表内嵌在 HTML 里。
- **serve**：本地服务，后台轮询照片目录，页面按版本号增量拉 `/api/photos`。

两者共用 `templates/photo_map.js`，差别只在照片列表从哪来。

## 模块地图

| 模块 | 职责 |
|---|---|
| `scanner.py` | 目录遍历（`os.scandir`），`IMAGE_EXTENSIONS` / `VIDEO_EXTENSIONS` / `MEDIA_EXTENSIONS` |
| `models.py` | `PhotoRecord`（`kind` 为 photo/video，`livp` 标记 Live Photo） |
| `exif_reader.py` | EXIF GPS/时间；视频走 `video_meta`；文件名时间优先 |
| `video_meta.py` | 纯标准库解析 MOV/MP4：ISO6709 坐标、mvhd 时间、stsd 编码/宽高、PCM 音频检测 |
| `ffmpeg_tools.py` | ffmpeg 抽帧、转码 H.264；`CREATE_NO_WINDOW` 避免弹窗；找 ffmpeg 顺序＝imageio-ffmpeg 自带二进制 → PATH 里的系统 ffmpeg，都没有时全部降级 |
| `imaging.py` | `open_image()` 统一入口；`.livp` 解压静态图/视频 |
| `geo.py` / `groups.py` | 候选推断、时间簇与簇级推断 |
| `locate.py` | 旁车读写、写 EXIF（按文件内容判断 JPEG/MPO/HEIF）、备份 |
| `importer.py` / `trash.py` | 导入照片、回收站（移入/还原/彻底删除，**保留 30 天后自动过期**） |
| `library.py` | `PhotoLibrary`：扫描/缓存/行数据（`rows_snapshot()` / `rows_delta()` / 分组推断） |
| `live.py` | HTTP 服务本体：路由分发（`do_GET` / `do_POST`）、响应发送（`_send_*`）、安全校验（`_request_allowed`） |
| `api/` | 按资源域拆开的处理器：`photos.py` / `locate.py` / `geofiles.py` / `trash.py` / `geocode.py`；`common.py` 放共用常量与 `encode_full_image` |
| `_deps.py` | `server_dep(name)`：运行时从 `photonmap.server` 取协作者（测试的 monkeypatch 点）。**只有这一处实现** |
| `server.py` | 入口：把 `library` / `live` / `api.common` 的**公开名**再导出一次（私有名不导） |
| `geocode.py` | 地址搜索，数据源跟随引擎，坐标折回 WGS-84（见「地址搜索」一节） |
| `ai.py` | 可选：AI 识别地名（只出地名，不出坐标） |
| `launcher.py` | tkinter 启动器（exe 入口） |
| `folder_picker.py` | 自绘的文件夹选择窗口（列盘符、记上次位置）；系统 `askdirectory` 不列盘符 |
| `cli.py` | 命令行子命令（`scan`/`export`/`serve`/`locate`/`yike`/`interactive`） |
| `interactive.py` | 交互式菜单（双击 CLI exe 的入口）：只收集参数，干活还是 `cli.py` 的子命令 |
| `cloud/yike.py` | 一刻相册只读客户端：列相册、拉原图到本地、EXIF GPS 体检 |
| `exporters/` | KML / GeoJSON / Leaflet / Google / 百度导出（见该目录 CLAUDE.md） |
| `templates/` | 壳页面（`shell.html` + `shell.js`）+ 四套地图模板（Leaflet / Google / 百度 / 高德）+ 共享前端 JS/CSS（见该目录 CLAUDE.md） |

## 定位

- `geo.suggest()`：按时间找最近的已定位照片；夹在两张已定位之间时给时间插值点（跨度 ≤2h、距离 ≤50km）。
- 置信度：≤30min 很可能 / ≤3h 可能 / 同一天 存疑；跨天不给。
- 存储默认写旁车 `<照片名>.photonmap.json`；`--write-exif` 或页面开关「定位后直接写入照片 EXIF」时改写原图（先备份）。
- 备份按路径哈希命名（`locate.backup_name()`），只备份第一次，避免把带人工坐标的版本当成原文件。
- 改写 EXIF 按**文件内容**判断格式：iPhone 的 `.heic` 实际是 MPO（JPEG 基底），走 piexif；真 HEIF 走 pillow_heif；`.livp` 只写旁车。
- 一次性令牌：`/api/locate/open` 签发（绑定 key、5 分钟过期），确认必须带；`TokenStore` 用掉即作废。
- 批量 `/api/locate/batch` 三种模式：`assign` / `same` / `shift`。批量写旁车，请求带 `write_exif=true` 时也写 EXIF。

## 时间簇

- `groups.build_groups()`：已定位与待确认混排，相邻 >2h 才分簇；无时间单独一簇。
- `groups.infer()`：时间插值 → 簇内中位数（彼此 ≤5km）→ 最近邻 → 全库最近邻（≤24h）。
- 侧栏只列 `pending_count > 0` 的簇；支持按文件夹合并、手动合并、多簇同点。
- **视频不参与定位推断**（时间口径不同，避免污染照片候选）。

## 视频与 livp

- 扫描纳入 `.mov/.mp4/.m4v`（仅 serve）。
- 坐标：`moov/udta/©xyz` 或 `moov/meta/ilst`（meta 有无 version/flags 两种布局都支持）。
- 缩略图：服务端 ffmpeg 抽首帧；前端截帧作为兜底。
- 播放：`/api/transcode/<key>`——H.264 且 ≤1080p 且非 PCM 音频时直接流式；否则转码成 H.264 并缓存到 `assets/transcoded/`（超过 2GB 按 mtime 清理）。
- `/api/media/<key>` 仍是原始文件流式（供「打开原文件」）。
- livp：静态图为主显示，灯箱有 LIVE 按钮播放内嵌视频（`/api/livp/<key>`，解压到 `assets/livp/` 后按需转码）。
- **编码探测要按视频轨取**：`video_codec()` 不能取 moov 里第一个 stsd —— 很多手机（vivo 的 livp 尤其明显）把**音轨**排在视频轨前面，取第一个会读到音频编码（`mp4a`），误判成「不是 H.264」而白白走一遍转码；没有 ffmpeg 时就干脆播不出来。正确做法是按 `trak/mdia/hdlr` 的 handler 找 `vide` 的轨，文件没写 hdlr 时退回「挑一个像视频编码的」。
- 视频和照片一起聚类；「照片标记/视频标记」开关控制是否参与聚类。

## 地图引擎

| 引擎 | 底图 | 密钥 | 坐标基准 |
|---|---|---|---|
| 原始坐标（id 仍是 `leaflet`） | ArcGIS 卫星/街道（默认）或 `--tile` 瓦片 | 不需要 | WGS-84 |
| Google | 官方瓦片 `mt1.google.com/vt/lyrs=m\|s\|y` | 不需要 | 逐层不同（路网 GCJ-02 / 卫星·混合 WGS-84） |
| 高德 | `webrd0*`（路网）/ `webst0*`（卫星·混合） | 不需要 | GCJ-02 |
| 百度 | 百度 JS API | 要 AK | BD-09 |
| 高德官方 | 高德 JS API 2.0（自带工具条/比例尺/路网卫星切换） | 要 key + 安全密钥 | GCJ-02 |

- 壳页面默认高德（`PREFERRED_ENGINE='amap'`），`AMAP_TILES` 混合层排第一。
- **默认底图不用 OSM 官方公共瓦片**：它们的瓦片使用政策不许应用嵌入，被识别出来直接
  403「Access blocked」整屏黄黑图（早期「Leaflet」页签就是这么废的）。
  改用 ArcGIS World Imagery / World Street Map（免密钥、WGS-84、国内可达，
  见 `photonmap/tiles.py`）。**ArcGIS 的瓦片路径是 `{z}/{y}/{x}`**，与 OSM 的
  `{z}/{x}/{y}` 相反，写反了会拿到错位置的瓦片。
- 引擎标签「原始坐标」而不是「Leaflet」：这一页的价值是**零偏移看原始 WGS-84 坐标**
  （高德是 GCJ-02、百度是 BD-09，都有几百米偏移）；渲染器仍是 Leaflet。
- Google/高德都用 `leaflet.html` 渲染；切换底图必须按新基准重新取坐标并重建标记。
- 高德「混合」= 卫星瓦片 + 透明路网叠加（`overlay` 字段）。
- `--tile "名称=URL@gcj02"` 可带基准。
- **`own_basemap`**：自带底图的引擎（百度、高德官方）坐标基准由引擎自己声明，不被 `--tile` 覆盖；
  吃 `--tile` 的引擎（Leaflet 系）照旧跟随瓦片声明的基准。
- **「高德官方」要两个凭据**：JS API Key 与安全密钥（2021-12-02 之后申请的 key 必须配）。
  安全密钥要写进页面的 `window._AMapSecurityConfig`，且必须在高德脚本**之前**赋值。
  凭据在 iframe 的 URL 里带着，所以访问日志里要脱敏（`live._redact_secrets`）。
- 地图页可以导入 KML/KMZ/GPX/GeoJSON，解析与绘制都在前端 `templates/geo_import.js`。
- 百度无 AK 时置灰；齿轮里可填 AK。
- **JS SDK 必须异步加载**：百度与高德官方原来都是同步 `<script src="https://...">`，
  挡在所有本地脚本之前 —— 浏览器要等外网脚本下载执行完才继续解析页面，国内网络下
  整页白屏数秒。现在改用官方 `callback` 契约动态插入，另加 `preconnect` / `dns-prefetch`、
  加载中占位、失败与 15s 超时兜底、消息缓冲（SDK 就绪前的消息先入队）。
  **别改回同步加载** —— 那是最容易踩回来的性能坑。

## 页面与前端

- 四套地图模板（Leaflet / Google / 百度 / 高德）各占一个 iframe 隔离，postMessage 通信，只认同源消息。
- **壳页面的脚本在 `shell.js` 里**（不在 `shell.html` 里）：三千多行内联 JS 拆出来才测得到。
  配置走 `<script type="application/json" id="pm-config">` 块 —— **别放 `data-*` 属性**，
  HTML 属性会把 JSON 里的引号转义成 `&quot;`，值会被截断。
- 消息：`pending-click`、`goto`、`move-photos`、`drag-move`、`move-result`、`thumb-ready`、`geo-files-picked`。
- 侧栏宽度可拖（120px ~ 窗口宽-32），单击吸边、双击回默认宽度；`#mapframe` 宽度自己算（`calc(100% - var(--side-w) - var(--split-w))`）。拖动期间给 iframe 加 `pointer-events: none`，否则指针压在 iframe 上时父文档收不到 pointermove，拖拽当场就断。
- **侧栏结构**：主区只留地图切换、搜索、待确认、**地点（常驻在统计之上）**、照片；其余（回收站、密钥、开关、照片文件夹）都在齿轮打开的设置面板里，且**新设置项一律加在面板末尾**。地点不属于设置，设置收起时也得看得见。
- **吸边入口**：侧栏头部右上角的「⇤」按钮（`#side-dock`，只留箭头，文字说明放在 title 里）单击收起；收起后左沿留把手（`#side-restore`），单击拉回、拖动直接定宽度。单双击在 pointerup 里判定，不听 click。
- **导入入口在地图工具列**：`.pm-map-tools` 里「导出」下面是「导入」与「导入目录」两个按钮。
  「导入」用普通多选输入框（浏览模式：能进目录、看得见文件、Ctrl / Shift 原生多选，选完直接导入）；
  「导入文件夹」用带 `webkitdirectory` 的输入框（整夹收进来，先弹 `.pm-geo-pick` 清单面板再挑）。
  一个输入框没法既是浏览模式又带目录层级 —— 带 `webkitdirectory` 会让浏览器只显示子目录。
  serve 模式下地图页把选好的文件 postMessage 给壳页面（`photonmap:geo-files-picked`），入库与登记归壳页面；结构化克隆不保留 `File.webkitRelativePath`，相对路径要单独带上。
- **按钮比例**：设置面板的「占满一行」规则只认直接子按钮（`#settings > button`）。地点列表的行内小控件各用类规则 —— `#settings button` 是 ID 级权重，无差别套上去会把展开/删除/移除压成整行蓝条（实测 253px / 229px，正常 32px）。
  地图工具列同理要同宽同高：导出格式曾用原生 `<select>`，箭头加「GeoJSON」字样有 81px 宽，同列按钮只有 38px；现改成 `.pm-tool pm-export-format` 小按钮，点一下轮换格式。
  `tools/check_button_sizes.mjs` 用 CDP 实测各控件宽度并对照上限，守住这两条线。
- 模板变量：`asset_prefix`、`coord_system`、`tiles`、`pending`、`version`、`poll_ms`。

## 地理文件注册表（`geofiles.py`）

- 浏览器**不提供文件的绝对路径**（`file.path` 已被移除），导入的内容必须送到服务端落成副本才谈得上持久化与删除。注册表把条目写到工作目录的 `geofiles.json`：`path` / `folder`（分组标签）/ `rel`（导入时的相对路径）/ `source`（`import` 副本 / `disk` 原文件）。
- **副本保留导入时的样子**：落成 `geofiles/<原文件夹>/<原文件名>`，不按内容哈希命名；同一份内容出现在两个路径下也是两条条目（按内容去重会让其中一个的名字凭空消失）；同一个相对路径再导入一次算刷新（覆盖副本、条目还是那一条）。
- **`rel` 导入后不再改写**，`move` 只动 `folder` 这个分组标签 —— 归类是归类，不是重命名。侧栏显示路径由 `display_path(rel, folder)` 算出：分组在最外层，导入时的目录层级与文件名原样保留；分组名与 `rel` 顶层目录名相同就不重复一遍。
- **删只删副本**：移除条目、移除文件夹（`remove-folder`，按显示路径匹配）都只清服务端副本，磁盘上登记的原文件一概不动；副本目录里空掉的子目录一并清掉。
- **删除进回收站（30 天），不弹撤销提示条**：副本不是直接 `unlink`，而是 `shutil.move` 进 `<workdir>/geofiles-trash/<批次号>/` —— **移动不是复制**，恢复时能原样搬回（字节一致）。批次记录写在 `geofiles-trash.json`，`undo(token)` 恢复条目与副本；副本在回收站留 **30 天**后自动清理。界面是设置面板里常驻的「地点回收站」：逐条列出被删文件与剩余天数（`trash_items()`，向上取整），带「恢复」（`restore`）与「清空」（`purge-all`）。2026-12-08 之前是左下角一条 30 秒倒计时的「可撤销」提示条，用户反馈很烦且过期后找不到入口，已整条移除。
- **批次里的单条可以彻底删除**（`purge-item`）：删整个文件夹会形成一个含多条明细的批次，只想扔掉其中一条时不该连带整批。`purge_trash_item(token, rel)` 删掉那一条的副本、重算批次 `label`（「… 等 N 项」），删到一条不剩才把批次整个丢掉；界面在每条明细上挂「彻底删除」（`button.danger`）。
- **地理文件参与侧栏 2 秒轮询**：`poll()` 每轮都调 `loadGeoFiles()`，回收站过期或别的标签页改动能自动同步过来。`loadGeoFiles` 用 `geoFingerprint(entries, folders)` 比对，没变就只刷回收站、不重发 `postMessage`（否则地图每 2 秒白重画一遍）；iframe 载入时必须 `{force: true}`。往 iframe 发消息放在**单独的 try** 里 —— iframe 正在重载时发不出去，不能连累回收站刷新列表。
- 内容读取端点只放行注册过的路径（`content_path()`），防被当成任意文件读取的入口。
- 侧栏目录树照**显示路径**还原层级：文件夹节点可收起/展开（状态存 localStorage），可整个删除；文件行带归类下拉与移除按钮。
- **地点行显示文件名，不显示文件内部记的地名**：KML 的 `ExtendedData` 里存着导出时写的地名（「云和梯田.kml」里记的是「崇头镇」），那通常是用户改文件名之前的旧名。`addPlace()` 另给一条 `name`（文件名去扩展名）供显示，`place` 字段保留旧地名，只出现在悬停提示里。

## 服务端要点

- `PhotoLibrary`：按 `(mtime, size, 旁车 mtime)` 判变化；`asset_key()` 路径哈希；`index.json` 缓存（`_INDEX_VERSION` 变了整份重扫）。
- 大图 `/files/full/<key>` 按需转码，内存缓存 32 项 + 64MB 双封顶。
- `TrashStore`（照片回收站）：`_load_locked()` 每次都先跑 `_expire_locked()`，把超过
  `TRASH_TTL_DAYS`（30 天）的条目连同原图、旁车文件一起删掉（不可恢复）。
  `deleted_at` 解析不了的一律**跳过不删** —— 宁可留着，别因为时间戳坏了就误删照片。
- 静态资源复制到工作目录 `%LOCALAPPDATA%\photonmap\<hash>`。
- 安全：目录穿越防护、Host/Origin/Sec-Fetch-Site 校验、POST 只收 JSON、安全响应头、iframe 不向不透明 origin 发消息、`/api/bye` 带 session。
- 响应 gzip（≥1KB 文本）；`request_queue_size=128`；分组结果按版本缓存；`/api/photos?system=` 按引擎换基准。
- `/api/photos` 的序列化结果按数据代号缓存（见「内存与解码效率」）。
- 定位接口的 `write_exif` 可由请求覆盖（页面开关）。

### 选文件夹（两处，别混）

项目里有**两个**「选文件夹」的入口，之前的毛病出在两个身上：

1. **网页端设置面板 → 添加文件夹**（`templates/shell.html` 的 `#browse`）
   走 `POST /api/browse`，返回 `{path, parent, dirs}`。这里有个关键约定：
   - `parent` 为 `null` → 已经在最上层（磁盘列表），没有上一级；
   - `parent` 为 `""` → **上一层是磁盘列表**（盘符根 `C:\` 就是这种情况）。

   以前盘符根返回的是 `None`，前端 `up.disabled = !data.parent` 把「↑」禁用了，
   用户卡在 `C:\` 上再也回不到磁盘列表那一层，**D 盘根本不出现**（反馈：只能选 C 盘）。
   现在前端多了一排盘符按钮（C:、D: …）、路径框可粘贴直接回车跳转。
2. **启动器的选择框**（`photonmap/folder_picker.py`）
   自绘的 tkinter 窗口：左边列盘符、右边列子目录、底下能粘路径。
   不用系统自带的 `filedialog.askdirectory()`——它左侧只有「快速访问」，**不列盘符**，
   想选 D 盘得先点开「此电脑」，用户找不到就以为只能选 C 盘。
   位置记在 `%LOCALAPPDATA%\photonmap\last-dir.txt`，下次打开停在上次那儿。

## 地址搜索（地理编码）

`/api/geocode?q=…&engine=…&lat=…&lon=…` → `Geocoder.search_all()` →
按引擎排好的数据源并发取 → 合并去重 → 按距离排序。坐标一律 WGS-84。

### 各数据源的真实脾气（踩过的坑）

| 源 | 要密钥 | 坐标 | 现在的状态 |
|---|---|---|---|
| 高德 `restapi.amap.com` | 要 | GCJ-02 | 有 key 才用，折回 WGS-84 |
| 百度网页版 `map.baidu.com/?qt=s` | 不要 | BD-09 墨卡托 | **要人机验证**，拿不到就当失败 |
| Nominatim | 不要 | WGS-84 | 支持中文，但每秒限 1 次 |
| Photon | 不要 | WGS-84 | **只支持 default/de/en/fr** |

- **Photon 传 `lang=zh` 会直接 400**（`Supported are: default, de, en, fr`）——
  搜索和反查都中招，表现为「这一源没结果」。现在统一走常量 `PHOTON_LANG`。
  别再手写 `lang=zh`。
- **百度网页搜索现在挂人机验证**：不挂浏览器 Cookie 时 `content` 里只回
  `[[]]` 空壳，`result.anti_session.need_recaptcha` 为 true。
  所以它**不能当兜底主源**——高德没配 key 时直接用 OSM。
  用户选了百度引擎时仍然先试它（命中就用，它对国内 POI 最准）。
- **同名地点遍地都是**：「断桥」在杭州、榆林、大同、福州都有好几个。
  各家搜索服务按自己的相关性排序，第一条往往不是用户要去的那一个。
  所以：前端把**当前视野中心**（WGS-84）一起传上来 → 服务端用它排序
  （`_sort_by_distance`），Nominatim 额外发 `viewbox`、Photon 额外发
  `bbox` + `lat`/`lon` 让框内的排前面。

### 「一个源失败就整个搜不到」太脆

原来的 `search()` 是「按顺序试，第一个有结果的源就用」。
Nominatim 经代理经常超时（实测 urllib 走代理必挂、curl 走同一代理正常），
于是搜索经常空着返回。

现在改成 `search_all()`：**各源并发去取，合并去重**。
一个源挂掉不影响其他源，Photon 的结果照样能用。
去重按坐标取 6 位小数（约 10cm）——同一个 OSM way 在两个源里坐标略有差别。

### 前端别再盲取第一条

定位浮层里搜地名，以前是直接取第一条结果落点。现在把候选列出来
（`#locate-hits`）让用户挑，点哪条落哪条，只有一条时才直接落点。
列表里的地名要过 `PhotoMap.esc()`——地名里带 `<` `&` 是常事。

## 坐标系

- `PhotoRecord.lat/lon` 永远 WGS-84；转换只在展示时（`coords.py`）。
- GCJ-02 只在中国境内生效（境外原样返回）；GCJ→WGS 用 30 步迭代。
- BD-09 偏移常量：正向 `+0.006`（lat）/ `+0.0065`（lon），逆向反之。
- 导入的地理文件同样按 WGS-84 存储：文件自己的基准由 `sourceSystem` 标明，
  画的时候按当前底图基准换算；底图换了要重画（`geo.redraw(system)`）。

## 容器格式与 EXIF

- `open_image()` 统一入口；`.livp` 是 zip（含 HEIC + MOV）。
- 拍摄时间：文件名时间优先（`2026-10-01 100701` 等格式），其次 EXIF/容器。
- `read_exif()` 不抛异常；`read_photo()` 无 GPS 且无 fallback 返回 None（视频无 GPS 直接跳过）。
- 派生资源原子写（`.part` → 改名）；写入/改名遇同步软件锁定用 `fsutil` 重试。

## 缩略图与导出

- `thumbnail.ensure_thumbnails()` 序号命名（导出用）；serve 用路径哈希（照片增删不漂移）。
- 导出器契约见 `photonmap/exporters/CLAUDE.md`。
- 前端聚类/adapter/胶卷/灯箱细节见 `photonmap/templates/CLAUDE.md`。

## 内存与解码效率

这一节的规矩都是踩过坑换来的，改解码路径前先看一遍。

### 解码顺序

```python
with open_oriented(path, max_size=320) as img:   # imaging.py
    img.thumbnail((320, 320), Image.LANCZOS)
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
```

三步的顺序不能换：

1. **`draft()` 必须在 `load()` 之前**。Pillow 的 `draft` 只影响「还没开始的解码」，
   图片一旦读进内存就晚了。JPEG 走 DCT 域缩放（1/2、1/4、1/8），
   HEIF 直接取容器里的内嵌缩略图。
   代价是 Huffman 解码仍然跑满全图 —— 省下的是 IDCT、色彩转换与内存带宽。
2. **`exif_transpose()` 默认会 `image.copy()`**（多一份全尺寸副本），
   要用 `in_place=True`；它内部第一件事就是 `image.load()`，所以必须排在 `draft` 之后。
3. **先缩后转色彩模式**：`convert("RGB")` 处理的是缩小后的像素，不是原图。

### 降采样目标怎么算

`draft()` 内部是 `scale = min(W // w, H // h)`，所以目标得按比例算：

| 目标 | 4000×3000 原图的解码分辨率 |
|---|---|
| `draft((320, 320))` | 500×375（1/8） |
| `draft((2000, 2000))` | 4000×3000（**没降**，因为 `3000 // 2000 = 1`） |
| `draft((2000, 1500))` | 2000×1500（1/2） |

`imaging.fit_box(size, max_size)` 就是干这个的；方形标记图要按 `(size, size)` 算
（`open_oriented(..., square=True)`），因为最后是从中心裁正方形。

实测（4000×3000 高熵 JPEG，5 轮平均，两次运行的抖动在 ±15% 左右）：

| 路径 | 旧 | 新 | 提速 |
|---|---|---|---|
| 缩略图 320px | ~110 ms | ~105 ms | 持平（解码缓冲 2.25MB → 0.5MB） |
| 方形标记 96px | ~210 ms | ~95 ms | **约 2 倍** |
| 大图 2000px | ~355 ms | ~163 ms | **约 2.2 倍** |

标记图与大图的提速主要来自不再做整图副本（旧路径峰值约 95MB / 78MB，
新路径约 1MB / 9MB）。

### 轮询路径

- `/api/photos` 的 JSON 按**数据代号**缓存（`library.rows_snapshot()` 返回
  `version` + `token` + 数据）。3000 张照片时一次轮询：
  旧 9.5ms（WGS-84）/ 28.4ms（BD-09），新 0ms；tracemalloc 峰值 3.57MB → 0MB。
- **代号 ≠ 版本号**：版本号只在库结构变化时加一（决定分组要不要重算），
  代号在行内容有任何变化时加一。`set_video_thumb()` 只换缩略图、不动版本号，
  但必须让代号加一，否则缓存会拿旧数据糊弄前端。
- 非库基准（百度 BD-09）的坐标换算结果按代号缓存，不再每 2 秒重算一遍。
- **一轮轮询做两件事**：先 `refreshNow()` 拉照片增量，再 `loadGeoFiles()` 拉地理文件
  （含回收站明细）。两者各自 `try/catch` —— 一边失败不能拖死另一边。
  地理文件靠 `geoFingerprint` 挡重画，稳定态下每轮只是多一个本地 GET。

### 增量拉取（`POST /api/photos/delta`）

几千张照片的全量 JSON 有好几 MB，每两秒传一遍是纯浪费。现在：

- 客户端带上已有的 `{key: 摘要}`，服务端只回 `changed`（变了或新增的）与 `removed`（没了的）。
  没有 `known` 时按全量返回（首次加载）。
- **摘要算法只在服务端一处**（`library._row_digest`），客户端不重复实现 —— 两边算法
  不一致就会一直判定「有变化」，增量悄悄退化成全量。摘要只算前端真正在用的字段。
- 实测 86 张照片：增量 3.3 KB vs 全量 44 KB，省 92%。
- key 是资源名（路径哈希），定位前后不变 —— 「待确认 → 已定位」走同 key 的内容变更路径。

### 打开软件为什么要等那么久（2026-12-09 第二轮改造）

用户反馈「第一次加载文件夹照片用时较长，不一定要等到全部加载」。两个独立的
阻塞点：

1. **服务要等扫描全部完成才建起来**：`build_server()` 内部同步
   `library.refresh()`，几千张照片生成缩略图要几十秒到一两分钟，这段时间内
   浏览器根本打不开。
2. **`import anthropic` 要 6.5 秒**：`_ai_available()` 在 `build_server()` 里
   直接调 `ai.available()`，拖进来三千多个模块，与照片多少无关。

改造后的启动顺序：

```
build_server(background_scan=True)
  → 只把 deferred_scan 置位，**不启动扫描线程**
  → 立刻返回（实测 475 ms，此前 16.9 秒）
  → 启动器开浏览器（页面马上能看）
  → start_deferred_scan() 才真正扫描
  → 每处理完 40 张就 _commit_partial() 提交一次，照片陆续出现
```

**扫描线程绝不能在 `build_server` 里启动**（哪怕放在函数最后）：后台解码图片
会跟主线程抢 GIL，`build_server` 自己仍要等好几秒才返回。这是实测踩出来的，
不是理论推测。

AI 可用性改由后台线程 `_ai_available_async()` 算，结果缓存在
`_AI_AVAILABLE_CACHE`。`/api/ai` **必须同时返回 `ready`**：前端只查一次的
话，页面打开瞬间后台还没算完，拿到的永远是 `False`，「AI 识别地名」按钮
就永远不显示。前端 `probeAi()` 每 1.5 秒重试到 ready 为止（最多 20 次）。

用户可见的提示分两条通道，都画在侧栏顶部的活动条上：

| 来源 | 端点 | 文案 |
|---|---|---|
| 后台任务（删/清空回收站） | `/api/trash` 的 `jobs` | 「正在搬进回收站 3/12 张」 |
| 启动加载 | `/api/loading` | 「正在加载照片 120/800 张，可以先看地图，后台会继续加载。」 |

启动器窗口另有一行 `_eta_text()` 估算的「预计还需 N 秒」，按已加载速度
实时推算，越往后越准；窗口在加载完成前不收起，`monitor` 负责网页关掉后
收掉服务。

### 删除照片为什么曾经很慢（2026-12-09 改造）

用户反馈「删除照片时反应太慢」。根因不是文件搬运，而是**索引更新方式**：

旧流程（`/api/photos/trash` 同步做完才返回）：

1. `trash.move()` 复制文件进回收站 + 删原文件（几十 MB 要几百毫秒）
2. `library.refresh()` **重扫整个照片目录** —— 几千张要好几秒

第 2 步是主因。实测 800 张的目录，一次 `refresh()` 要 **137.8 ms**，
而定点摘除只要 **0.1 ms**（**1047 倍**差距；目录越大差距越夸张）。

新流程：

1. 令牌全部验过（毫秒级）
2. `library.remove_keys()` —— **只把被删的那几张从索引里摘掉**（行、记录、来源表）
3. **立刻回响应**；前端同时做乐观更新（照片马上从列表消失）
4. 文件搬运放到**后台线程**（`LiveServer.submit_job`），搬完再 `forget_keys()` 清缓存

配套的三个库方法（`library.py`）：

| 方法 | 作用 |
|---|---|
| `remove_keys(keys)` | 定点摘掉几张照片的索引条目，返回被摘的记录（失败时要放回去） |
| `forget_keys(keys)` | 文件真被搬走后清掉缩略图缓存与 stamp |
| `add_one(path)` | 还原一张照片时定点加回（不重扫目录） |

**两个必须记住的坑**：

- **`remove_keys` 不能顺手删 `_stamps` 与 `_entries`**。删除是「先从界面消失、
  后台再搬文件」，搬完前文件还在磁盘上。stamp 一起删了，下一次 `refresh()`
  会发现文件还在、缓存没了 —— 触发全量重扫，还把这几张的缩略图重新生成一遍
  （几千张要很久），删除省下的时间全赔回去。所以 stamp 与缩略图缓存留到
  `forget_keys()` 再清。
- **加回照片要走增量插入，不能整表重排**。`_reindex()` 会给每张已定位照片
  重算 `photo_row`，而 `photo_row` 里有 `path.resolve()` 这个磁盘调用 ——
  400 张就要 40 ms。`add_one()` 改成只给新增的这一张算行，
  在**记录列表**上二分出位置（`_bisect_records`）再插进 `_rows`
  （`_rows` 与 `_located_records` 一一对应且同序）。实测 400 张：86.8 ms → 14.2 ms。

还原（`/api/trash/restore`）以前也走 `library.refresh()`，同样改成 `add_one()`，
失败时退回 `refresh()` 兜底。

### 地图标记是懒建的

`ClusterView` 以前给每张照片建一个标记：几千张就是几千个 DOM 节点（Leaflet）
或重量级 Overlay（高德/百度）。现在只建「簇的代表」与「散开圈的成员」，
视口外的回收、平移回来再重建。

- **模板里要标记一律用 `clusterView.getMarker(i)`**，别直接摸 `clusterView.markers[i]`
  —— 那里可能是 null（已回收）。
- 视口判定走容器 `getBoundingClientRect()`，外留 160px 缓冲。

### 轨迹播放与带时间的轨迹导出

- `photo_map.js` 里 `TourPlayer`（走到第几张）、`TourBar`（显示什么）、`createTour`
  （接起来 + 接壳页面的消息）。四个引擎共用，各模板只给适配器与开图回调。
- adapter 契约有 `panTo(lat, lon, zoom)`。**各家坐标顺序不一样**：
  Leaflet `[lat, lon]`、Google `{lat, lng}`、百度/高德 `(lon, lat)`。
- **只收既有坐标又有拍摄时间的照片** —— 缺一个都排不出先后。播放顺序按 `taken_at`
  （ISO 字符串，字典序即时间序），不按数组顺序。
- 导出的 KML 带 `gx:Track`（`<when>` + `<gx:coord>`），拖时间轴就能重走一遍；
  同时保留一条普通 `LineString` 兜底（gx 是 Google 扩展，不认它的软件会整个忽略那个 Placemark）。
- **Python 端与前端各生成一份 KML，改一处记得改另一处。**

### 视频

- `video_meta.probe_video()` 一次扫描拿到编码、宽高、音频类型，
  按 `(路径, 修改时间, 大小)` 缓存。旧路径一次请求要扫三遍 MP4 的 box 树。
- livp 内嵌视频用 `extract_livp_video_to()` 流式落盘，不整个读进内存。

### 侧栏渲染

- 已定位照片按文件夹分组，但**文件夹本身再收进一个一级折叠块**（`details.photo-groups`，
  标题「文件夹（N 个）」）。实测有两三百个文件夹，全平铺在侧栏里根本没法看：
  先点开一级块才列出各个文件夹，再点某个才看到照片。
  一级块的展开状态存 localStorage（`photonmap:open-photo-groups`）。
- 二级分组默认收起（`details.photo-folder`）：展开状态存
  localStorage（`photonmap:open-photo-folders`），列表每轮重画后仍保持。
- **两层都是懒建**：一级块收起时连文件夹节点都不建（`fillGroups()`），
  文件夹收起时不建里面的照片节点（`fillItems()`）—— 几千张照片
  一次全建出来，侧栏既长又卡，而用户多数时候只想看文件夹名字。
- 设置面板里的「照片文件夹」是 `<details>`，同样默认收起、状态存 localStorage。

## CLI

- 子命令：`scan` / `export` / `serve` / `locate` / `yike` / `interactive`。
- 密钥走环境变量：`GOOGLE_MAPS_API_KEY`、`BAIDU_MAP_AK`。
- `--location` / `--locations` 兜底坐标；`locate` 支持 `--apply-candidates/--set/--clear/--embed-sidecars`。
- 退出码：0 成功、1 没有带 GPS 的照片、2 路径不存在。

### 交互式菜单（`photonmap/interactive.py`）

`PhotonMapCli.exe` 是**带控制台的命令行程序**：不给子命令时 argparse 直接报错退出
（退出码 2），进程一结束控制台窗口就被系统收掉——双击就是「一闪而过」，
用户什么都来不及看。

所以打包入口 `packaging/cli_entry.py` 检测到「没给任何参数」就转交互式菜单：

```
PhotonMapCli.exe            → 菜单（跑完停一下等用户看完输出）
PhotonMapCli.exe interactive → 同一个菜单，但**不停**（给脚本用）
```

菜单的分工很明确：**只收集参数，真正干活的还是 `cli.py` 的各子命令**——
菜单把用户的选择拼成 argv 交给 `cli.main()`，所以命令行和界面的行为完全一致，
不会出现「界面能做、命令行不能做」。

- 一刻相册那一项会把 Cookie 落到临时文件再交给 `--cookie-file`，
  **明文 Cookie 不进 argv**（命令行里的明文会被任务管理器、`wmic process` 看见）。
- Cookie 的查找顺序：`YIKE_COOKIE_FILE` 环境变量 → `~/.photonmap/yike-cookie.txt`
  → `YIKE_COOKIE` 环境变量 → 问用户要文件路径。
  **默认路径这条不能省**：双击启动的进程继承的是「资源管理器」的环境块，
  而 `setx` 写的用户级变量在已经开着的资源管理器里不生效，双击时根本读不到
  `YIKE_COOKIE_FILE`。
- 拉完会问「要现在打开地图看看吗」，是的话直接起同目录下的 `PhotonMap.exe`。

## 云相册（一刻相册）

`photonmap/cloud/yike.py`：把百度一刻相册里的原图拉到本地目录，拉完顺手体检
EXIF GPS。**只读**——不删、不移、不传。

- 一刻相册没有面向第三方的正式开放平台，用的是它网页版自己的接口，鉴权靠
  **浏览器登录态**（Cookie）。`bdstoken` 可以用 Cookie 去百度网盘自动换。
  接口形态照着 AList 的 `baidu_photo` 驱动写（它也用 Cookie）。
- **链路很慢，必须自己复用连接**：urllib 每次请求都新建 TLS 连接，到百度光握手
  就要好几秒。实测翻 10 页相册列表，urllib 用 73 秒，用 `http.client` 复用连接
  只用 7.8 秒（快 9 倍多）。所以 `_KeepAliveOpener` 按 host 复用 `HTTPSConnection`，
  接口不跟随跳转（要 Location 里的直链），下载才跟随（CDN 会 302 换节点）。
- **网络会抖**：偶发 TLS 握手超时（实测 60 秒超时一次）。`_read_all()` /
  `_download()` 对 `URLError` 重试 3 次（间隔 1 秒、3 秒），HTTP 错误码不重试。
- 关键接口（都在 `https://photo.baidu.com/youai` 下）：
  - `album/v1/list` → 相册列表（`album_id` / `tid` / `title`）
  - `album/v1/listfile?album_id=` → 相册里的文件（`fsid` / `path` / `size` / `mtime` / `md5`）
  - `file/v2/download?fsid=` → 返回 `dlink`（**相册里的文件也走这个，实测有效**）
  - `album/v1/download?fsid=&album_id=&tid=&uk=` → 302 到 CDN 直链（**实测对 HEAD 回 400，不可靠**）
- `album/v1/listfile` 的游标是**签名的键值分页令牌**（`{"lov":…,"fov":…,"lfsid":…}` 的
  base64），不能自己造偏移，伪造会被服务端拒（`errno=2`）。要抽样就得老实翻页。
- 下载直链要带 `Referer: https://photo.baidu.com/` 和浏览器 UA，否则被拒。
  直链自签（`bkt`/`sign`/`expires`，约 8 小时），**免 Cookie 也能直连 CDN 下原图**。
- **直链会过期**：拿到 403 不是登录态的问题，是这条链接过期了。`download_file()`
  的做法是「重新取一次直链再下」，而不是换个请求头重试（`YikeDownloadError` 和
  `YikeAuthError` 分开就是为了这个区分）。
- **CDN 中途断流会静默下出半个文件**：`shutil.copyfileobj` 读到 EOF 就结束，不报错，
  文件却缺一截（实测 5.1MB 的文件只下了 3.6MB，EXIF 还在、GPS 判定没错，所以很难发现）。
  现在 `_download()` 会拿云端给的 `size` 对一下，**对不上就删掉重试**，不完整的文件
  绝不落地。
- 一刻相册没有多级目录（相册就是一级目录），`path` 里那一层是云端自己的结构。
- 断点续跑靠 `.photonmap-yike.json` 清单：记 `fsid → (size, mtime)`，云端没变就跳过。
- **PNG / WebP 在传输中会丢掉创建时间**，云端的 `shoot_time` 字段能补上（清单里存了）。
  实测这个字段跟本地 EXIF/文件名时间对得上（84 个样本里 83 个差 <2 分钟）。
- 体检用 `exif_reader.read_exif`，跟 `scan` / `serve` 是同一套逻辑，所以结论就是
  「photonmap 眼里这些照片有没有位置」。

### 怎么把 Cookie 搞到手

Cookie 里的 `BDUSS` / `STOKEN` 是 **HttpOnly + v20 App-Bound Encryption**（Chromium
127+ 的 ABE，密钥在 `Local State` 的 `os_crypt.app_bound_encrypted_key`，靠系统提权服务
校验调用方是不是浏览器本体）。普通进程解不开，`browser_cookie3` 之类也用不了。

能用的办法：

1. **手动复制（最省事）**：浏览器登录 photo.baidu.com → F12 → Network → 刷新 →
   点任意请求 → Request Headers → 复制整串 Cookie → 存成文件，
   `--cookie-file` 指过去（别写命令行，会进历史）。
2. **用调试端口让浏览器自己解密**：Edge/Chrome **136+ 在默认 profile 下会忽略
   `--remote-debugging-port`**，但**显式传 `--user-data-dir=<真实路径>` 就能开**：

   ```
   msedge.exe --remote-debugging-port=9222 --user-data-dir="C:\Users\<你>\AppData\Local\Microsoft\Edge\User Data"
   ```

   然后用 CDP 的 `Storage.getCookies` 拿明文。注意：**不要用 profile 副本或目录联接**——
   ABE 的解密跟路径绑定，换了路径 Chromium 会把解不开的 cookie 直接删掉（用户的登录态
   就这么没了）。同理，别用 `--user-data-dir` 指向副本。

3. Cookie 只在 `photo.baidu.com` / `.baidu.com` / `.photo.baidu.com` 域下才有意义，
   拼 Cookie 头时按域过滤并按名字去重（同名会有好几个，取更具体的那个域）。

### 实测：EXIF GPS 保留率

真实相册抽 93 个文件下载后体检（80 张普通照片 + 10 个 livp + 3 个 mov）：

| 格式 | 样本 | 带 GPS | 保留率 |
|---|---|---|---|
| `.jpg` | 69 | 62 | 89.9% |
| `.jpeg` | 4 | 1 | 25.0% |
| `.png` | 6 | 0 | 0% |
| `.heic` | 1 | 1 | 100% |
| `.livp` | 10 | 10 | 100% |
| `.mov` | 3 | 2 | 66.7% |
| 普通照片合计 | 80 | 64 | **80.0%** |
| 总计 | 93 | 76 | **81.7%** |

按命名形态细分更能说明问题：

| 命名形态 | 样本 | 带 GPS | 保留率 |
|---|---|---|---|
| 相机原图 `IMG<时间戳>.jpg` | 56 | 54 | **96.4%** |
| 导出命名 `2019-04-17 142040.jpg` | 13 | 8 | 61.5% |
| 毫秒时间戳 `1553046668619.jpeg` | 4 | 1 | 25.0% |
| 导出命名 `2021-02-26 205929.png` | 6 | 0 | **0%** |

**没有 GPS 的那些文件，EXIF 里本来就是空的**（Model/Software 都是 None，也没有
GPSInfo）——是被导出或后期处理过的图（PNG 截图、Adobe Photos 处理过的 JPEG），
不是云端把位置剥掉了。所以后面要给它们补位置，只能靠 `locate` 人工补录或用
云端的「地点相册」，改读取逻辑没用。

结论：**「云相册原图直接当本地照片目录用」这条路是通的**——相机原图 96% 保留位置，
拿到手就能喂给 `scan` / `serve` / `export`。

### 实测：纯 Python 路径（带真实 Cookie）

整条链路都用项目自己的 `photonmap.cloud.yike` 走了一遍，没有浏览器帮忙：

- `list_albums` / `list_album_files` / `file/v2/download` → 真实接口正常返回。
- `photonmap.cli yike --album 网盘导入 -o <目录> --limit 30` → **30/30 下载成功，
  0 失败，164.1 MB**，CLI 自带的体检输出「21 个带 GPS（70.0%）」（这批是 livp/mov
  为主，格式构成不同）。
- 分层抽样 70 个文件（jpg 30 / jpeg 12 / png 12 / heic 8 / livp 8）→ **70/70 下载
  成功，0 失败**，按格式：heic 100%、livp 100%、jpeg 25%、png 0%、jpg 26.7%
  （这批 jpg 全是导出命名的，没有相机原图，所以比全相册数字低）。
- **md5 逐字节校验**：CLI 那 30 个 + 分层样本那 70 个，共 100 个文件，本地 md5 与
  云端 `listfile` 给的 md5 **全部一致** → Python 路径下到的就是原图本身，
  上面那张保留率表对 Python 路径同样成立。
- 和最早那批（浏览器取 dlink）下载的文件逐个对比：同名文件的 GPS 判定与坐标
  **完全一致**。

## 打包（Windows 安装包）

- `build_exe.ps1` → `dist\PhotonMap\`（onedir）。产物有**两个 exe**：
  - `PhotonMap.exe`：图形界面，无控制台，双击用。入口是 `packaging/entry.py`
    → `photonmap.launcher`。
  - `PhotonMapCli.exe`：**带控制台的命令行版**，入口是 `packaging/cli_entry.py`
    → `photonmap.cli`。GUI 的 launcher 只把第一个参数当目录，跑不了子命令，
    所以 `scan` / `export` / `serve` / `locate` / `yike` 都得走这个。
    **双击（无参数）走交互式菜单**（见上面「交互式菜单」一节），跑完停一下
    等用户看完输出再收窗口。
  - 两个入口共用一份 PYZ，`photonmap.cli` 和 `photonmap.cloud.yike` 都在包里。
- **spec 里挑脚本时别把运行时钩子丢了**：PyInstaller 把 `pyi_rth_*`（运行时钩子）
  和入口脚本混在同一个 `a.scripts` 里（`self.scripts = rhtook_toc + program_toc`）。
  按名字只挑入口脚本，钩子就没了——最典型的是 `pyi_rth__tkinter`，它负责设
  `TCL_LIBRARY`，缺了 tkinter 就报「Can't find a usable init.tcl」，GUI 直接起不来。
  正确做法：`[s for s in a.scripts if str(s[0]).startswith("pyi_rth")] + 入口脚本`。
- 三份 Python 脚本（`create_master_setup.py` / `setup_builder.py` / `setup_launcher.py`）
  各自独立、代码基本一致：下载 Inno Setup → 校验 SHA-256 → 校验 Authenticode 签名 →
  收紧 ACL。`packaging/*.ps1` 是同一套逻辑的 PowerShell 版本。
- **调 PowerShell 必须自己指定 `PSModulePath`**：机器上的环境变量常常把
  PowerShell 7 的模块目录排在 Windows PowerShell 前面（装过 PS7 就有）。5.1 先在
  那个目录里找到 `Microsoft.PowerShell.Security`，程序集不兼容加载失败，
  `Get-Acl` 直接变成「找不到命令」——属主被解析成空串，ACL 检查误报成
  「目录不可信」，真正的错误还被 stderr 丢掉。三个脚本统一走 `run_powershell()`
  （5.1 配 WindowsPowerShell 模块目录，再退回 `pwsh`）；`.ps1` 脚本自己改
  `$env:PSModulePath`。
- **`Get-Acl` 失败要报错，不能静默当成「不可信」**：属主为空时直接抛异常，
  否则真正的错误会被一句误导性的结论盖掉。
- **安装包用便携版 Inno Setup，不装进系统**：`tools/build_installer_portable.ps1`
  下载官方安装器（版本与 SHA-256 写死）→ 校验 SHA-256 + Authenticode 签名 →
  用 `/PORTABLE=1` 展开到 `%LOCALAPPDATA%` → 用展开出的 `ISCC.exe` 编译。
  - 为什么不用 `packaging/build_installer.ps1`：它把 Inno Setup 装进 Program Files，
    要管理员权限；末尾 `Read-Host` 在 CI 与后台任务里会挂死。
  - 依据：Inno Setup 官方作者在 StackOverflow 明确说明 —— 命令行编译器不依赖
    注册表或任何注册，整份安装目录拷到任意位置都能跑；官方安装器也支持
    `/PORTABLE=1` 展开模式。
  - 展开目录默认 `%LOCALAPPDATA%\PhotonMap\buildtools\innosetup-<版本>`：
    `%LOCALAPPDATA%` 只有自己和管理员能动（`%TEMP%` 常对别的账户开放 Modify）。
  - 官方只发布安装器 exe、**没有便携 zip**，所以必须用展开模式，不能直接解压。
  - 校验摘要见 `tools/scan_secrets.py` 之外另有一处写死的期望值 —— 换版本时
    要同步改脚本里的 `$expectedSha256` 与 `$innoTag`（tag 里点是下划线：
    6.7.4 → `is-6_7_4`）。
  - 下载用 `curl.exe -L --retry 3` 而不是 `Invoke-WebRequest`：后者跟随 GitHub
    跨域重定向时偶发「连接被意外关闭」。
  - **签名校验以「发布者 Subject 匹配官方」为硬门槛，不以 `Status == Valid` 为门槛**：
    CI runner 上吊销列表（CRL/OCSP）经常连不上，`Get-AuthenticodeSignature` 会返回
    `UnknownError`/`NotTrusted`，把官方文件判成假的 —— 这种失败没法区分「被篡改」
    和「查不到」。真正的防篡改保证是写死的 SHA-256，所以签名只用来确认
    「签名者确实是 Pyrsys / JR Software」；吊销状态查不到时降级为警告并继续。
- **绿色版 zip 单独一条脚本**：`tools/build_portable_zip.ps1` 把 `dist\PhotonMap\`
  压成 `dist\PhotonMap-<版本>-win32-x64-portable.zip`（顶层目录固定叫 `PhotonMap`，
  解压后直接就是程序目录）。发版脚本 `release_sync.py` 的 `ASSET_TEMPLATES`
  按这个名字找资产 —— 少这一步，下载页上的绿色版链接会静默 404。
- **「打包成功」不等于「包是好的」**：PyInstaller 遇到缺失的 hiddenimport
  只在 `warn-*.txt` 里留一行，**打包照样成功**，于是打出来的程序少一个功能
  却没有任何报错。典型例子是 `piexif`（「把定位写回照片」靠它）—— 它一度只在
  `dev` extras 里，打包环境不装它，`locate.py` 里 `import piexif` 失败只在日志里
  留一句 warning，功能悄悄没了。现在：
  - `piexif` 在 `build` extras 里（`pyproject.toml`），`build_exe.ps1` 也显式装一次；
  - `tools/verify_package.py` 打开 exe 里的 PYZ 归档，断言 `piexif` / `PIL` /
    `pillow_heif` / `jinja2` / `imageio_ffmpeg` 都在，另外查 `_internal` 里
    有没有 ffmpeg 二进制。
  - CI 的 `windows-package` job 把这条校验当硬门槛。
- **CI 的 Windows runner 默认编码是 cp1252，中文输出会炸**：
  `print("模块齐备：…")` 在 CI 上抛 `UnicodeEncodeError`，而本地中文 Windows
  是 UTF-8，**永远复现不出来**；subprocess 读中文输出还会
  `UnicodeDecodeError`。`PYTHONUTF8=1` 不够（`PYTHONIOENCODING` 优先级更高），
  必须显式设 `PYTHONIOENCODING=utf-8`（CI 顶层 `env` 已加）。
  光靠环境变量也不够稳 —— `tools/verify_package.py` 导入时就调
  `sys.stdout.reconfigure(encoding="utf-8", errors="replace")` 自己兜住，
  换到任何编码环境都能跑。
- **跨 job 的测试要标清依赖**：`tests/test_verify_package.py` 里读 exe 归档的
  用例需要 PyInstaller，而 `test` job 只装 `[dev]`，跑不了。
  用 `needs_pyinstaller` 标记**逐个**跳过，别用整文件的 `pytestmark` ——
  否则清单检查、编码回归这些纯逻辑用例会被连带跳过，等于没测。
  真跑这些用例的是装了 `[build,video]` 的 `windows-package` job（它单独
  `pip install pytest` 后跑一遍）。

### 校验 CI 产物：别拿 sha256 直接比

- **CI artifact 与本地 `dist/` 的 sha256 必然不同，不代表产物坏了。**
  `.gitattributes` 把 `*.html/js/css` 钉成 `eol=lf`，CI checkout 得到 LF；
  本地 `core.autocrlf=true` 工作区是 CRLF（`git ls-files --eol` 显示
  `i/lf w/crlf attr/text eol=lf`）。另外 Inno Setup 每次编译都带新的时间戳。
  要核对就把 `\r\n` 归一化成 `\n` 后**逐文件比内容**（实测 14 个模板
  0 处真实差异、0 处缺失），不要直接比安装包 / 绿色版 zip 的摘要。
- **`git push git@github.com:... main`（显式 URL）不会更新 `origin/main`
  远程跟踪引用**，`git log origin/main..HEAD` 会假报「有未推送提交」。
  用 `git ls-remote <远端> refs/heads/main` 核对真实 HEAD；需要时
  `git fetch origin main` 同步引用即可。
- `gh run download` 必须在 git 仓库目录内跑（它从 remote 推断 repo）；
  用 `gh api .../artifacts/<id>/zip > file` 经 git-bash 重定向会被截断。

### 导出页热力图的验证要分两层

打进安装包的前端代码（`files/photo_map.js`）不能只看「文件在不在」，分两层验：

1. **算法层**：把 `tests/js/heatmap.test.mjs` 里的 `PHOTO_MAP_JS` 常量改指向
   **导出产物**里的 `files/photo_map.js`，再 `node --test`。既复用沙箱桩，
   又证明随包发布的那份代码本身是对的（11 项全通过，上海密集区密度
   0.999 > 分散区 0.243、像素已绘制）。
2. **交互层**：真实浏览器打开导出的 `leaflet.html`（本地起 http 服务托管，
   别用 `file://`），**实点**工具列「热力」按钮：title 在
   「显示照片密度热力图」↔「隐藏热力图」切换、class 加 / 去 `pm-tool-on`、
   `canvas.pm-heatmap` 的 display 在 `''` / `none` 之间切换。再做一个同源
   探针页用 `getImageData` 统计非零 alpha 像素（实测 800×760 画布
   6016 个、maxAlpha 255），确认 canvas 真被绘制，而不只是 class 变了。

   视图变化也要验：`onZoomChange` / `onMove` → `_schedule()` → 一帧后
   `redraw()`。实测 zoom 4→6 热力从 8448 个非零像素变 5120 个；
   `panBy([220,120])` 后密度质心正好位移 x−220 / y−120，
   说明是按新投影重算，不是残留图像。

   浏览器自动化的几个坑：
   - DOM 快照通常不列 canvas 这类非交互元素；按节点点击可能超时，
     改用坐标点击更稳；截图偶发取不到帧时，把量化结果写进
     `document.title` 再读取比依赖截图可靠。
   - **后台标签的 `requestAnimationFrame` 会被浏览器暂停**：热力重绘
     调度走 rAF，于是 `zoomend` / `move` 都触发了、canvas 却一直不更新，
     极易误判成「重绘坏了」。验证时让标签保持前台，或在探针页把
     iframe 的 rAF 换成 `setTimeout(cb, 16)`；`setZoom` / `panBy`
     一律加 `{animate:false}`，否则 iframe 里的默认动画可能卡住、
     连 `zoomend` 都不触发。


## 网络与代理（发版时的坑）

- **推 GitHub 走 SSH 更稳**：`git push git@github.com:baidudock/Photonmap.git main`。
  本地 HTTPS 代理（全局 `http.proxy`）偶尔对 `github.com` 主站返回
  `502 CONNECT tunnel failed`，而 `api.github.com` 同时是 200 ——
  看起来像"代理坏了"，其实是节点的分流策略波动。
  **遇到 502 先复测一次再下结论**：同一天晚些时候复测，全部通道都正常。
- **别为了让推送成功去改全局代理配置**：全局 `http.proxy` 影响你所有仓库，
  而代理端口每个会话都会变（WorkBuddy 环境变量里的端口每轮不同），
  硬编码任何端口到配置里都是错的。SSH 绕过即可，不需要动配置。
- **Gitee 走 SSH remote**（`git@gitee.com:gastation/Photonmap.git`）直推，
  不受上述代理波动影响。
- **查 CI 日志用 `gh` CLI**：`gh run view <run-id> --log-failed` 能读到失败步骤
  的完整输出；REST 的 `/actions/jobs/<id>/logs` 反而要求 admin 权限（403）。
  本地装了 `gh` 且已认证时，这是最快的定位手段。
