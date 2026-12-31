# PhotonMap

[![CI](https://github.com/baidudock/Photonmap/actions/workflows/ci.yml/badge.svg)](https://github.com/baidudock/Photonmap/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

把带 GPS 信息的照片变成可以在地图上浏览的东西：一次导出成 KML / KMZ / GeoJSON / HTML，
或者起一个本地服务实时盯着一个照片目录。没有 GPS 的照片会综合**拍摄时间、连拍序号、
图像副本、目录线索与人工标定**推断出候选位置，人工确认后写回坐标。

纯 Python 命令行工具，不依赖数据库；地图底图只用到瓦片 URL，不调用任何地图服务商的 JS API（百度除外，需要自己的 AK）。

## 功能

- **导出**：KML / KMZ / GeoJSON / Leaflet 网页 / Google Maps 网页 / 百度地图网页 /
  Google Earth 网页版（`earth_web`）
  - KML 里带**带时间的拍摄轨迹**（`gx:Track`）：拖时间轴就能看这一趟是怎么走的，
    Google Earth / 高德 / 百度都认；同时保留一条普通轨迹线给不认该扩展的软件
  - `earth_web` 是给 earth.google.com/web **导入**用的：网页版不解压 KMZ、也读不到本机文件，
    图片得用公开地址（`--image-base-url`，把导出目录里的 `files/` 传上去）或编进 KML
    （`--image-mode base64`，照片不出本机，网页版是否显示尚待实测）。详见
    [方案文档](docs/Google_Earth_Web_导出方案.md)
- **本地服务**（`serve`）：浏览器里实时看照片目录，往目录里丢照片会自动出现
- **补录定位**：多证据推断候选位置，支持逐张确认、批量定位、时间簇推断、拖动标记改位置、地图上多选后整批移动
  - **先判来源再选证据**：截图、微信转发件、下载件的时间只是「截屏/接收/下载时刻」，
    拿来推断会自己出错、还会把旁边的真实照片带偏——这些照片会被判出来，
    改用连拍序号、图像副本、目录线索这些不依赖时间的证据。
    详见 [无 GPS 照片定位](docs/无GPS照片定位.md)
- **多地图引擎**：Leaflet / Google Maps / 高德（免密钥） / 百度（需 AK），支持底图切换与「照片标记」显隐
- **多格式**：JPEG / PNG / HEIC / WebP / TIFF / vivo `.livp`（Live Photo 容器）

## 安装

需要 Python 3.10+（开发用的版本是 3.14）。

**不想装 Python？** 前往 [Releases](https://github.com/baidudock/Photonmap/releases) 下载：
`PhotonMap_Setup_<版本>.exe`（安装版，普通用户即可安装）或
`PhotonMap-<版本>-win32-x64-portable.zip`（绿色版，解压即用）。

```bash
python -m venv .venv
.venv/Scripts/python.exe -m pip install -e ".[dev]"   # Windows
# 或：.venv/bin/python -m pip install -e ".[dev]"      # Linux / macOS
```

可选：`pip install -e ".[ai]"` 装上 AI 识别地名（用视觉模型猜照片大概在哪儿，只是提供候选地名）。

## 快速开始

```bash
# 扫一眼目录里有多少带 GPS 的照片
python -m photonmap.cli scan <照片目录>

# 导出成网页地图
python -m photonmap.cli export <照片目录> -o out -f leaflet -f kml

# 给 Google Earth 网页版（earth.google.com/web）导入：图片走公开地址
# 导出后把 out/files 里的缩略图传到这个地址对应的目录下
# 默认会自检第一张图片直链（失败只提醒）；离线时加 --skip-image-url-check
python -m photonmap.cli export <照片目录> -o out -f earth_web \
  --image-base-url https://cdn.example.com/photos/

# 起本地服务，浏览器里实时查看
python -m photonmap.cli serve <照片目录> --port 8765

# 批量补位置：按各自候选 / 钉到指定点 / 清除
python -m photonmap.cli locate <照片目录> --apply-candidates
python -m photonmap.cli locate <照片目录> --set 30.1,120.2 --files a.jpg,b.jpg
python -m photonmap.cli locate <照片目录> --clear --all --dry-run
```

## 桌面窗口（双击 PhotonMap.exe）

双击 `PhotonMap.exe` 会弹出一个**原生桌面窗口**（系统 WebView2，没有浏览器地址栏和标签页）。
不给目录参数就弹文件夹选择框；窗口菜单「文件」里可以换照片目录、在浏览器中打开、退出。
地图设置（key、底图等）存在窗口本地数据里，关掉再开不用重填。

没有 WebView2 / pywebview 时会自动退回「Tk 小面板 + 系统浏览器」的老方式；
也可以显式 `--browser` 强制退回。

安装包**不再捆绑 101 MB 的 ffmpeg**：第一次处理视频时会自动下载官方便携版
（约 70 MB，带 SHA-256 校验）到 `%LOCALAPPDATA%\photonmap\ffmpeg` 并缓存，
照片功能完全不受影响。想关掉自动下载设 `PHOTONMAP_FFMPEG_NO_DOWNLOAD=1`；
源码环境手动装可跑 `python -m photonmap.ffmpeg_download --install`。

```bash
# 桌面窗口入口（不给目录就弹文件夹选择框）
python -m photonmap.desktop [照片目录]

# 老方式：小面板 + 浏览器
python -m photonmap.launcher [照片目录]

# 打包成 Windows 可执行文件（需要 PyInstaller）
./build_exe.ps1                       # 产出 dist/PhotonMap/（onedir 目录版）
.\tools\build_portable_zip.ps1        # 再打成绿色版 zip（解压即用）
.\tools\build_installer_portable.ps1  # 再打包成安装包（便携版 Inno Setup，不需要管理员权限）
```

## 使用小贴士

- **默认打开高德混合底图**，右上角图层控件可以切路网 / 卫星 / 混合，也能勾掉「照片标记」只看底图
- 侧栏「按时间分组」里，**待确认 0 张的簇会自动隐藏**；可以「按地点合并」（按文件夹归并）、「全选」、「合并所选」、「所选同点」
- 点分组行可以展开缩略图看照片，点缩略图看大图，用来判断推断位置准不准
- 地图上**单张照片的标记可以拖动**，松手确认；聚在一起的点放大到 15 级以上会自动散开
- 侧栏「照片」列表点一行 = 地图跳到那张照片的位置。照片先收进**一个「文件夹（N 个）」一级块**（默认收起），点开它才列出各个文件夹，再点某个文件夹才看到照片 —— 照片多了文件夹能有几百个，全平铺出来侧栏没法看。两层的展开状态都会记住
- 侧栏宽度可以随意拖动（最窄 120px，最宽几乎占满整屏）；拖到左沿会**自动吸边收起**，双击分隔条回到默认宽度
- 侧栏头部右上角有个「**⇤**」按钮，单击即收起侧栏（鼠标悬停有说明）；收起后屏幕左沿留一个把手，点它或往右拖都能把侧栏拉回来
- 侧栏「照片」那一行右边有个「**▶ 播放轨迹**」按钮：按**拍摄时间**依次走过每一张照片，
  地图跟着移动，底部播放条显示当前照片、拍摄时间与进度，可以暂停、上一张、下一张。
  只有**既有坐标又有拍摄时间**的照片能进播放列表 —— 缺一个都排不出顺序；
  照片没有 EXIF 拍摄时间时按钮就不出现
- 地图左上角工具列的「导出」按钮：把**当前视野内**的照片与视频导成 KML / GeoJSON 下载（只有坐标和拍摄信息，WGS-84；待确认的照片不导出）。文件名按视野中心的**地点名**自动命名，文件里还记着当前中心点和缩放。导出的 KML 里也有**带时间的拍摄轨迹**
- 「导出」上面那个小按钮是**导出格式**：显示当前用的格式（KML / JSON），点一下换一个，鼠标悬停能看到完整格式名
- **右键地图**还有「导出此点」「导出此簇」「导出此照片」：这些会**先弹出文件夹选择面板**让你挑保存位置，选好（或取消）才落盘。取消 = 这次不保存文件，不会悄悄落到下载目录里。这一次选的文件夹**只影响这一次**，不改设置里的默认导出位置
- 同一个工具列里，「导出」**下面**是「导入」和「导入目录」两个按钮：导入 KML / KMZ / GPX / GeoJSON
  - **「导入」**是普通的文件选择框：可以**进到文件夹里挑文件**，看得见里面的文件，按住 Ctrl / Shift 原生多选，选完直接导入 —— 就是平时在资源管理器里挑文件的习惯
  - **「导入目录」**是目录选择框：整个文件夹连子目录一起收进来，**先列出文件清单**（可按住 Ctrl / Shift 挑要哪几个），全部选中时保留文件夹层级，只选一部分时不带文件夹
- 左上角齿轮打开**设置面板**，里面依次是：回收站、地图密钥、定位后写 EXIF、照片文件夹。设置面板默认收起，以后新增设置项都加在面板末尾，不堆到侧栏主区
- 导入的内容会存进服务端并登记，**刷新或重启后仍在地图上**；侧栏「地点」区（常驻在「统计」之上，不随设置面板收起）按「文件夹 → 子文件夹 → 文件 → 地点名」列出，点地点名即回到导出时的位置与缩放
- 地点那几行显示的是**文件名**（`云和梯田.kml` → 「云和梯田」），不是文件内部记的旧地名 —— 导出时写进文件的地名多半是你改名前的旧名，鼠标悬停能看到它
- **导入后文件夹和文件名原样保留**：副本按你导入时的目录层级落盘（`geofiles/旅行/2024/西湖.kml`），不换哈希名；同一份内容出现在两个地方也是两条，不会合并成一个
- 每个文件行带**归类下拉**（改分组，不动文件）与**移除**（删掉导入的副本，磁盘原文件不受影响）；**文件夹节点可以收起/展开** —— 展开/收起按钮上就写着文件夹名，点一下切换；也能整个**删除**（同样只动副本，磁盘上的原文件不动）
- **删错了能撤销**：删除后左下角弹一条「可撤销」提示，点一下就原样恢复（文件内容一字不差）；提示条 30 秒后收起，但东西还在回收站里 —— **刷新页面仍能撤销**
- 归类只改分组标签，**不改文件所在的目录与文件名**：归到「归档」后显示成「归档 / 旅行 / 2024 / 西湖.kml」，原来的目录名还在里面

## 目录结构

```
photonmap/          核心包（扫描、EXIF、坐标、定位推断、服务、导出器）
photonmap/templates 前端页面（壳页面 + 四套地图模板 + Leaflet vendor）
tests/              pytest 测试
packaging/          PyInstaller 打包配置
build_exe.ps1       Windows 一键打包脚本
tools/              打包、校验与发版辅助脚本
docs/               架构说明与使用说明书
```

## 文档

- **[使用说明书](docs/使用说明书.md)** —— 面向使用者：安装、界面导览、补录定位、
  导出格式、两个回收站、常见问题；含 8 张界面截图（`docs/images/manual/`）。
  界面改版后重拍配图：`node tools/run_manual_shots.mjs`
- [架构说明](docs/architecture.md) —— 面向开发者：模块划分与踩坑记录
- [版本公告](docs/版本公告.md) —— 面向使用者：每个版本的新变化与下载链接
- [发版记录](docs/发版记录.md) —— 面向维护者：发版流程、校验点与踩过的坑
- [Google Earth Web 导出方案](docs/Google_Earth_Web_导出方案.md) —— 让照片显示在网页版地球上的可行性调研与实行计划

## 测试

```bash
python tools/guard.py --fast     # 回归门禁（行为基线 + 前端 + 模板，几秒）
python tools/guard.py             # 交付前跑这个（加上 pytest 全量）
python tools/guard.py --full      # 发版前跑这个（加上端到端、产物新鲜度、密钥扫描）
```

门禁里的「行为基线」是既有功能的金标准快照：固定夹具跑「第一次打开」与
「第二次打开（命中索引缓存）」两遍，与 `tests/golden/behavior_baseline.json`
逐字段比对。**没有明确要求时，既有行为不许变** —— 报差异就是回归。

单项检查：

```bash
python -m pytest -q              # Python 测试
node --test tests/js/*.test.mjs   # 前端测试（需要 node）
python tools/check_templates.py   # 模板渲染体检
python tools/scan_secrets.py      # 密钥扫描（工作树 + Git 历史）
```

改完 `photonmap/templates/*.html` 记得跑一下模板检查 —— 模板是嵌在 HTML 里的
Jinja2，改坏了平时没感觉，只有打开那个引擎的页面时才炸。

推送到 GitHub 会自动跑 CI（pytest 多 Python 版本、前端测试、打包校验、密钥扫描）。

## 出问题时（预案）

```bash
python tools/triage.py                          # 一条命令拿全现场：代码状态 / 配置 / 缓存目录 / 进程 / 端口 / 产物 / 日志
python tools/bisect_regress.py --bad HEAD       # 自动二分：找出是哪个提交改坏了（约 40 秒）
python tools/safepoint.py list                  # 看有哪些「确认可用」的安全点
python tools/safepoint.py restore --to <名字>   # 一键回到那个安全点
python tools/check_dist_fresh.py                # 查当前 exe 是不是旧版（改了源码没重打包）
```

安全点用 `python tools/safepoint.py mark --note "这个版本是什么状态"` 打，
要求工作区干净 —— 没验证过的状态不该被当成「可用版本」。

## 发版同步

改好四处版本号、提交并打 `v<版本>` tag、构建出绿色版与安装版之后，用一条命令同步两端：

```bash
set GITEE_TOKEN=<你的 Gitee 私人令牌>
python tools/release_sync.py --version <版本> --dry-run   # 只看计划：完全离线、不写任何东西
python tools/release_sync.py --version <版本>             # 实际执行
```

脚本会先校验四处版本号一致、tag 指向 HEAD、`dist/` 下两个包齐全，然后推 `origin`（GitHub）
与 `gitee`（SSH remote）的 main/tag，创建或更新两端 Release 并上传资产，最后从 Gitee 下载
回传做 SHA-256 比对。重跑安全：已存在且大小一致的附件直接跳过，`--force` 可强制覆盖。

Release 说明默认取 `tmp/release_notes_v<版本>.md`（`tmp/` 已被 git 忽略），没写就按
`git log` 生成简版。`--skip-github` / `--skip-gitee` / `--skip-git` 可以只跑其中一段。
令牌只从环境变量读取，不会写进任何文件或日志。

## 说明

- 照片坐标一律以 **WGS-84** 存储，只在展示时按底图基准换算成 GCJ-02 / BD-09
- 人工补录默认只写旁车文件 `<照片名>.photonmap.json`，原图不动；加 `--write-exif` 才会改写 EXIF（改前自动备份）

## 许可

[MIT](LICENSE) © 2026 BaiduDock。照片数据归你自己 —— 默认路径下工具不外传、不上传任何一张照片。

> **唯一的例外**：可选的「AI 识别地名」功能（`pip install -e ".[ai]"`）会把**你选中的那一张照片**
> 压缩后发给 Anthropic 的模型接口，让它猜地名。这需要你主动点击「AI 识别」才会发生，
> 装了这个可选依赖不等于开启它 —— 不点就不发。其余功能（扫描、定位、导出、地名搜索）
> 都不上传照片；地名搜索只把你输入的搜索词发给地理编码服务，不涉及照片本身。
