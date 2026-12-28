# CLAUDE.md

photonmap：把带 GPS 的照片/视频导出成地图文件（KML/KMZ、GeoJSON、Leaflet / Google / 百度 HTML），
也能起本地服务实时显示照片目录、人工补录定位。纯 Python，无数据库。

包名 **`photonmap`**（p-h-o-t-o-**n**-m-a-p），不存在 `photomap`。
**详细架构与踩坑记录见 `docs/architecture.md`**（比这份长，按需读对应章节）。
**底线（2026-12-18 用户明确要求）：没有新要求的既有功能不能受任何影响。** 规则与机器守卫见
`AGENTS.md` 顶部「底线：既有功能冻结」；改代码前后跑 `python tools/guard.py --fast`，
交付前跑 `python tools/guard.py`，行为基线差异先当回归修，不许改基线。
**每次功能更新，一定核验所有功能正常后才算完工**（2026-12-28 用户明确要求）：交付前须过
`python tools/guard.py --full` 全绿并复验受影响的真实旅程，改了桌面行为须重打 exe 实机核验，不能只测新功能。

**出事的预案（省时间的关键）**：

- `python tools/triage.py` —— 一条命令拿全现场（提交 / launcher 配置 / 数据目录 / 进程 / 端口 / 产物 / 日志 / 基线）。
- `python tools/bisect_regress.py --bad HEAD` —— 自动二分出「第一个改坏既有功能的提交」（约 40 秒）。
- `python tools/safepoint.py list` / `restore --to <名字>` —— 一键回到「上次确认能用的版本」；
  改完一轮验证就 `mark --note "…"` 打一个安全点。
- `python tools/check_dist_fresh.py` —— 查用户双击的 exe 是不是旧版（改了 `photonmap/` 就要重跑 `build_exe.ps1`）。
导出器细节见 `photonmap/exporters/CLAUDE.md`，前端细节见 `photonmap/templates/CLAUDE.md`。

## 环境与命令

虚拟环境 `.venv/`（Windows：`.venv/Scripts/python.exe`），命令都在仓库根目录执行。

```bash
# 安装（可编辑 + 开发依赖）
.venv/Scripts/python.exe -m pip install -e ".[dev]"
.venv/Scripts/python.exe -m pip install -e ".[ai]"     # 可选：AI 识别地名
.venv/Scripts/python.exe -m pip install -e ".[video]"  # 可选：自带 ffmpeg（抽帧/转码）

# 测试
.venv/Scripts/python.exe -m pytest -q
.venv/Scripts/python.exe -m pytest tests/test_coords.py -q
.venv/Scripts/python.exe -m pytest -k "baidu or html" -q

# CLI
.venv/Scripts/python.exe -m photonmap.cli scan <照片目录> [--coord-system gcj02]
.venv/Scripts/python.exe -m photonmap.cli export <照片目录> -o <输出目录> -f kml -f leaflet -f amap
.venv/Scripts/python.exe -m photonmap.cli locate <照片目录> --apply-candidates
.venv/Scripts/python.exe -m photonmap.cli locate <照片目录> --set 30.1,120.2 --files a.jpg,b.jpg
.venv/Scripts/python.exe -m photonmap.cli locate <照片目录> --clear --all --dry-run
.venv/Scripts/python.exe -m photonmap.cli locate <照片目录> --embed-sidecars [--delete-sidecar]

# 本地服务
.venv/Scripts/python.exe -m photonmap.cli serve <照片目录> --port 8765 --interval 2 \
  --tile "路网=https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png"

# 「高德官方」引擎（AMap JS API 2.0，自带工具条）需要 key + 安全密钥
.venv/Scripts/python.exe -m photonmap.cli serve <照片目录> --amap-js-key <KEY> --amap-js-code <CODE>

# 启动器（双击版）与打包
.venv/Scripts/python.exe -m photonmap.launcher [照片目录]
.\build_exe.ps1        # 产出 dist/PhotonMap/（onedir，无控制台、不含 AI 依赖；含 ffmpeg，HEVC 动图要靠它转码）
#   产物有两个 exe：PhotonMap.exe（图形界面，双击用）
#                     PhotonMapCli.exe（命令行版，带控制台，跑 scan/export/serve/locate/yike）
#   PhotonMapCli.exe **双击（不带参数）** → 交互式菜单，不会「一闪而过」

# 云相册（一刻相册）：拉相册到本地，顺带体检 EXIF GPS
.venv/Scripts/python.exe -m photonmap.cli yike --list-albums --cookie-file cookie.txt
.venv/Scripts/python.exe -m photonmap.cli yike --album <相册id或标题> -o out --limit 20 --cookie-file cookie.txt

# 交互式菜单（等价于双击 PhotonMapCli.exe）
.venv/Scripts/python.exe -m photonmap.cli interactive
```

**没有 lint / format 配置。不要臆造 `ruff` / `black` 命令。CI 在 `.github/workflows/ci.yml`。**

改完 `photonmap/templates/*.html` 记得跑 `python tools/check_templates.py`（或
`pytest tests/test_templates.py`）—— 模板是嵌在 HTML 里的 Jinja2，改坏了平时没感觉，
只有打开那个引擎的页面时才炸。

## 关键约束

- **坐标一律 WGS-84**：`PhotoRecord.lat/lon` 永远存 WGS-84，GCJ-02/BD-09 只在展示时转换
  （`coords.py`）。新增导出器不要在读取阶段做偏移，也不要把偏移结果写回记录。
- **改完 `templates/` 或任何源码后，要让用户用新 exe 时必须重跑 `.\build_exe.ps1`**，
  否则 `dist/PhotonMap/_internal/` 里还是旧代码（打包产物是 onedir 目录）。
- **两种形态**：export 一次产出静态文件；serve 实时轮询。静态导出不含视频/livp 播放。
- **解码顺序不能改**：`draft()` 必须在 `load()` 之前，`exif_transpose()` 要用 `in_place=True`，
  缩放要在转色彩模式之前。细节见 `docs/architecture.md` 的「内存与解码效率」。
- **ffmpeg 不可用时整体降级**：不抽帧、不转码，照片功能不受影响。找 ffmpeg 的顺序是
  imageio-ffmpeg 自带二进制 → PATH 里的系统 ffmpeg（`get_ffmpeg()`）；两者都没有才算降级。
- 无 GPS 的照片进「待确认」；无 GPS 的**视频直接跳过**。

## 模块索引

| 模块 | 一句话 |
|---|---|
| `scanner.py` | 目录遍历与扩展名集合（`MEDIA_EXTENSIONS` 含视频） |
| `models.py` | `PhotoRecord`（`kind`=photo/video、`livp` 标记） |
| `exif_reader.py` | EXIF GPS/时间；**文件名时间优先**；livp 静态图无 GPS 时回退内嵌视频 |
| `video_meta.py` | 纯标准库解析 MOV：坐标、时间、编码、宽高、PCM 音频；`probe_video()` 一次扫描拿全 |
| `ffmpeg_tools.py` | 抽帧/转码（无窗口）；不可用降级 |
| `imaging.py` | `open_image()` 统一入口；livp 解压；`open_oriented()` 负责降采样解码与方向校正 |
| `geo.py` / `groups.py` | 候选推断、时间簇推断（视频不参与） |
| `locate.py` | 旁车、写 EXIF、备份 |
| `importer.py` / `trash.py` | 导入、回收站 |
| `server.py` | 入口：把 `library` / `live` / `api.common` 的**公开名**再导出一次。**只导公开名** —— 下划线开头的私有名请从 `photonmap.library` / `photonmap.live` 直接导入 |
| `live.py` | HTTP 服务本体：路由分发（`do_GET` / `do_POST`）、响应发送（`_send_*`）、安全校验（`_request_allowed`）。各资源域的处理在 `api/` 下，以 mixin 继承 |
| `api/` | 按资源域拆开的处理器：`photos.py` / `locate.py` / `geofiles.py` / `trash.py` / `geocode.py`；`common.py` 放共用常量（`ENGINES` / `MIME_TYPES` / 瓦片配置）与 `encode_full_image`。**别把常量放回 live.py** —— api 会反过来依赖 live，成环 |
| `_deps.py` | `server_dep(name)`：运行时从 `photonmap.server` 取协作者（测试的 monkeypatch 点）。**只能有一处实现** —— 之前 library / live / api.common 各写了一遍 |
| `geocode.py` | 地址搜索与坐标反查地名（源跟随引擎，反查接口 `/api/geocode/reverse`） |
| `geofiles.py` | 地理文件注册表：持久化路径与分组到 `geofiles.json`；导入的内容落成副本存 `<workdir>/geofiles/`（**保留导入时的目录层级与文件名**），移除时副本移进 `<workdir>/geofiles-trash/`（**可撤销**，7 天后清理），磁盘原文件一概不动 |
| `ai.py` | 可选 AI 地名识别 |
| `launcher.py` | tkinter 启动器 |
| `folder_picker.py` | 自绘的文件夹选择窗口：左侧列盘符（C:/D:…）、右侧列子目录、底下粘路径 |
| `tiles.py` | 默认底图（ArcGIS 卫星/街道，免密钥 WGS-84；不用 OSM 官方瓦片会被 403） |
| `cloud/yike.py` | 一刻相册（百度网盘云相册）只读客户端：列相册、拉原图到本地、EXIF GPS 体检 |
| `interactive.py` | 交互式菜单（双击 PhotonMapCli.exe 的入口）：只收集参数，活的还是交给 `cli.py` 的子命令 |
| `exporters/` / `templates/` | 见各自的 CLAUDE.md |

## 最常踩的坑（完整列表在 docs/architecture.md）

- 写文件要能扛住 OneDrive/百度云锁定：用 `fsutil.replace_with_retry()`。
- 派生资源原子写（`.part` → 改名）；`asset_key()` 用路径哈希，不用序号。
- 改 EXIF 要按**文件内容**判断格式（iPhone 的 `.heic` 其实是 MPO）。
- 前端四个引擎的 `adapter` 契约要一致；`onZoomChange`/`onMove` 必须返回解绑函数。
- 页面间消息只认同源；iframe 不向不透明 origin 发敏感消息。
- 视频转码判断：非 H.264 / 分辨率 >1080p / PCM 音频 → 都走转码。
- 打包脚本调 PowerShell 要**自己指定 `PSModulePath`**：继承机器环境变量时，
  5.1 会先找到 PS7 的 `Microsoft.PowerShell.Security` 而加载失败，`Get-Acl` 直接失效。
- 改 PyInstaller spec 时**别把运行时钩子丢了**：`pyi_rth_*` 和入口脚本混在同一个
  `a.scripts` 里，按名字只挑入口脚本，tkinter 的钩子就没了 → GUI 报
  "Can't find a usable init.tcl" 直接起不来。
- 一刻相册接口靠**网页登录态**（Cookie + bdstoken），没有正式开放平台；下载直链要带
  `Referer: https://photo.baidu.com/`，`bdstoken` 能用 Cookie 自动换。
- **双击启动的进程拿不到 `setx` 写的用户级环境变量**：它继承的是「资源管理器」的
  环境块，而资源管理器在 `setx` 之前就启动了。Cookie 之类要兜一份默认路径
  （`~/.photonmap/yike-cookie.txt`），别只认环境变量。
- 命令行程序**双击必然「一闪而过」**：没有子命令时 argparse 报错退出，进程一结束
  控制台窗口就被系统收掉。要双击可用，得自己进交互菜单并等用户看完输出。
- **选文件夹别用系统的 `askdirectory`**：它左侧只有「快速访问」，不列盘符，
  用户找不到 D 盘就以为只能选 C 盘。同理，网页端 `/api/browse` 在盘符根（`C:\`）
  时 `parent` 要给 `""`（上一层是磁盘列表），给 `None` 会让「↑」被禁用、
  永远回不到磁盘列表那一层。
- 一刻相册链路慢：**必须自己复用 TLS 连接**（urllib 每次新建连接翻 10 页要 73 秒，
  复用连接只要 7.8 秒），且**网络会偶发握手超时**，要自己重试。
- 一刻相册取直链走 `file/v2/download`（相册文件也有效），**别用 `album/v1/download`**
  （对 HEAD 回 400）。直链约 8 小时有效，**403 是链接过期不是没登录** → 重新取直链再下。
- **CDN 断流会静默下出半个文件**（`copyfileobj` 不报错）：必须拿云端的 `size` 校验，
  对不上就删掉重试——不然库里会混进缺尾巴的图。
- 一刻相册拉下来的图里，**相机原图 96% 保留 EXIF GPS，导出/后期处理过的 PNG、JPEG 保留率
  0%~25%**（那些图本来就没 EXIF，不是云端剥掉的）。
- 浏览器里的 `BDUSS` 是 **HttpOnly + v20 App-Bound Encryption**，普通进程解不开；
  Edge/Chrome **136+ 默认 profile 下 `--remote-debugging-port` 会被忽略**，要显式
  `--user-data-dir=<真实路径>` 才能开调试端口。**别用 profile 副本或目录联接**——
  ABE 跟路径绑定，换路径 Chromium 会把解不开的 cookie 直接删掉（用户的登录态会没）。

## 测试

`tests/` 用 pytest。`tests/conftest.py` 提供：

- `write_gps_photo(path, lat, lon, taken_at=None, altitude=None)`
- `write_timed_photo(path, taken_at=None)`
- `write_mov(...)` / `write_livp(...)`
- `photo_dir` fixture（3 张带 GPS + 1 张无 GPS）

测试里 `from conftest import write_gps_photo`（`tests/` 不是包，相对导入会失败）。
写 DMS 时秒要 `round()` 取整写成有理数对，否则 1e-5 误差会让断言失败。
