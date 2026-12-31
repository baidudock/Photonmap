# AGENTS.md

PhotonMap：把带 GPS 的照片/视频导出成地图文件（KML/KMZ、GeoJSON、Leaflet / Google / 百度 HTML），
也能起本地服务实时显示照片目录、人工补录定位。纯 Python，无数据库。

## 底线：既有功能冻结（用户 2026-12-18 明确要求）

> **软件更新、添加新功能时，对于已经存在的功能，如果没有提出新的要求，不能受到影响。**
> 这条底线已经被违反过多次（按目录结构猜派生资源把用户照片目录整棵清空、
> 索引缓存命中后第二次打开页面空白、Watcher 抢跑把启动拖慢一倍），所以不靠自觉，靠流程 + 机器守卫。

### 出了事怎么办（预案，2026-12-18 用户要求「必须要有预案」）

排查最费的不是修，是**不知道退到哪**、**不知道问题出在哪个提交**。
四个工具把这三件事变成命令：

| 场景 | 命令 | 作用 |
|---|---|---|
| 想回到「上次确认能用的版本」 | `python tools/safepoint.py list` → `restore --to <名字>` | 一键回退（`reset --hard` 或开分支，不动 HEAD） |
| 想知道「是哪个提交改坏的」 | `python tools/bisect_regress.py --bad HEAD` | 自动二分，5 次检验定位元凶（约 40 秒） |
| 想快速搞清现场 | `python tools/triage.py` | 一条命令拿全：提交状态 / launcher 配置 / 数据目录 / 进程 / 端口 / 产物 / 日志 / 行为基线 |
| 怀疑用户拿到的 exe 是旧的 | `python tools/check_dist_fresh.py` | 产物比源码旧就报错（用户双击的 exe 里没有今天的修复） |

**规矩**：
- 改完一段、做完一轮验证 → 立刻 `python tools/safepoint.py mark --note "<这个版本是什么状态>"`。
  安全点要求工作区干净（没验证过的状态不许打成安全点）。
- 排查前先 `python tools/triage.py`，别再手工一个个查目录、查配置、查进程。
- 定位不到就 `bisect_regress.py` 试，别靠人工逐个提交对比（2026-12-18 就是这么浪费时间的）。
- 任何时候 `git reflog` 都能翻回被 reset 掉的提交 —— `reset --hard` 不是不可逆。

### 日常规矩（既有功能不许受影响）

1. **默认行为一律冻结**：默认值、默认路径、界面默认状态、接口字段与含义、导出内容、
   启动时序、已有开关的语义 —— 需求没点名要改就不许变。
   新功能只做**加法**：新开关默认关闭、默认走老路径；老路径的默认值一个都不许改。
   改共享核心（`library.py` / `live.py` / `server.py` / `api/*` / `evidence.py` / `templates/*`）
   之前，先列出所有调用方与受影响的用户旅程，逐条问「不改它会怎样」。
2. **不许顺手改无关代码**：修 A 就只动 A，别在同一个提交里重构 B 或改 B 的默认值。
3. **先跑基线再动手**：`python tools/guard.py --fast`（行为基线 + JS 单测 + 模板，几秒）。
   改完立刻再跑；**行为基线报差异 = 回归，先修代码，不许动基线**。
4. **只有用户明确要求改变既有行为时才允许更新基线**：
   `python tools/behavior_guard.py --update --reason "用户要求：……"`（没有 `--reason` 直接拒绝），
   并且必须把差异逐条告诉用户、由用户确认后才算数。
5. **交付前必须过门禁**：`python tools/guard.py`（行为基线 + pytest 全量 + JS 单测 + 模板校验）；
   动过前端交互 / 端到端链路 / 打包流程时跑 `python tools/guard.py --full`
   （加 e2e、产物新鲜度、密钥扫描）。门禁红了不许说「已完成」；
   也不许靠放宽断言、删测试、改基线让它变绿。
6. **改完共享核心要做一次真实旅程复验**：至少覆盖受影响的「第一次打开」「第二次打开（复用工作目录）」
   「设置/换文件夹」「导出」路径。合成夹具覆盖不到的场景要补进 `tools/behavior_guard.py` 的夹具或 pytest，
   别只写新功能的单测就收工。
7. **改了 `photonmap/` 下的代码就要重跑 `.\build_exe.ps1`**：用户双击的是 `dist/PhotonMap/PhotonMap.exe`，
   源码改了不重打包 = 用户拿到的还是旧版（2026-12-18 用户实际遇到的就是这个：
   「浏览器里能开，封装软件里开不了」）。`check_dist_fresh.py` 会查这件事。
8. **每次功能更新，一定核验所有功能正常后才算完工**（2026-12-28 用户明确要求）：
   不只测新功能——交付前必须跑 `python tools/guard.py --full` 全绿（行为基线 + pytest 全量 + JS 单测
   + 模板 + 产物新鲜度 + 真实浏览器 e2e 全量 + 密钥扫描）；改了桌面/WebView2 行为要重打 exe 并脱离沙箱
   实机启动核验；受影响的用户真实旅程一并复验。任何一项没过、或只验证了局部功能，都只能算未完成。

机器守卫（不依赖记忆）：

- `tools/behavior_guard.py`：固定夹具（`DSC_*.jpg` + GPS/无 GPS + 副本 + `thumbs` 目录 + Apple Double 垃圾文件）
  跑两遍「打开 → 后台加载完 → 抓接口」——第二次复用同一工作目录（索引/指纹/缩略图缓存命中），
  归一化后与金标准 `tests/golden/behavior_baseline.json` 逐字段比对，任何差异退出码 1。
  覆盖：照片/待确认行、文件夹计数与标签、分组与推断、候选位置、副本 `dup_of`/`dup_count`、
  WGS-84 与 GCJ-02 坐标、加载三态、静态资源 200、单次打开 20 秒预算。
  被测代码可用 `PHOTONMAP_PKG_ROOT` 切换（**必须插到 sys.path 最前面**，
  否则会 import 到当前代码 → 判定假阳性 → 二分失效）。
- `tools/bisect_regress.py`：拿基线当 oracle 在临时 worktree 里二分，定位「第一个改坏的提交」。
- `tools/safepoint.py`：安全点（`safe/*` 标签）标记可用版本，一键回退。
- `tools/triage.py`：现场体检，一条命令拿全现场信息。
- `tools/check_dist_fresh.py`：产物比源码旧就报错。
- `tests/test_behavior_guard.py`、`tests/test_guard.py`、`tests/test_recovery_tools.py`：
  把这些守卫接进每次 pytest（含「旧提交必须被判为回归」这条防假阳性的断言）。

## 定位推断（无 GPS 照片）

- **拍摄时间只有一个口径**：`exif_reader.resolve_taken_at(path, exif_time)` = **文件名时间戳 > EXIF**。
  任何地方都别再自己写 `filename_timestamp(path) or exif.taken_at`——
  2026-12-16 之前 `library.py`（服务主路径）与 `cli.py::_split_records()` 口径相反，
  同一张照片在网页和命令行拿到不同时间，时间轴与候选推断全错位。
  `tests/test_taken_at_consistency.py` 钉住两处必须一致。
- **先判来源再选证据**：`sources.classify()` 按 EXIF `Software`/`Make`/`Model` 与文件名模式
  判别 camera / screenshot / forwarded / downloaded / edited，给出 high/medium/low/none
  四档时间可信度。**时间不可信的照片不进 `geo.prepare_timeline()`**——
  否则一张 2025 年接收的转发件会把前后 2024 年的真实照片一起带偏。
- **不依赖时间的证据**（`evidence.py` 的 `EvidenceIndex`）：连拍序号（文件名末段数字，
  只在相同前缀下比）、图像副本（**对比度归一化结构签名**主判据，颜色签名/dHash 辅助）、
  目录线索、人工标定回流（中位数投票抗离群）。
- **目录名地名（place_name）是独立候选类型**（2026-12-17 接线）：
  `place_resolver` 由 `live.py` 注入 `geocode.FolderPlaceResolver`
  （token 缓存 + 熔断 + near 取已定位照片中心）；
  **CLI 与测试不传 resolver**——离线环境不去撞外网。
  `place_tokens()` 会剥修饰词（「西湖之旅」→「西湖」，含「N日游」后缀与
  「我的」前缀；剩余不足 2 字保留原词）——不剥的话整词 geocode 查不到。
  候选排序 place_name 排最末（外网可能指错地方）。
- **AI 识别地名（ai_name）是独立候选类型**（2026-12-17）：
  `/api/ai/locate` 让模型出地名后**服务端立刻解析成坐标**并写进库
  （`library.set_ai_suggestions()`），前端拿到坐标直接落点，不用二次搜索。
  候选里会出现「AI 识别地名」，与其它证据的候选一起排序。
  **AI 结果渲染进 `#locate-hits`（搜索结果栏），不要动 `#locate-cands`**——
  以前 AI 识别直接 `innerHTML` 覆盖候选栏，用户点一次就把证据候选全冲没了。
- **近点合并只发生在同一组内**（`geo.merge_near_candidates()`，阈值 3 km）：
  「位置相近 ≠ 语义相同」——时间插值与时间邻近位置可能相同但依据不同，
  合并掉就丢了依据。**只有 `place_name` 与 `ai_name` 这一组会合并**
  （都是「外网把一个词解析成坐标」），且该组允许同 kind 合并
  （AI 一次给「西湖」「断桥」，落在同一点就是同一个地方）。
- **图像副本的主判据是「对比度归一化结构签名」，不是颜色签名**（2026-12-16 实测）：
  颜色签名把每通道量化成 4 档，**暗色会被压成同一个值**（深灰 30 vs 深灰 62 签名差 0），
  同色系的不同照片签名差只有 10.45（低于阈值 12）→ 会误判成同一张。
  结构签名（32×32 网格，每格减均值除标准差）只保留空间结构：
  同一张缩放/重压/提亮 ≤ 0.018，不同两张 ≥ 0.12。
  **探针必须按真实链路测**（320px q80 缩略图 → 128px 输入），
  拿原图测会得出相反的结论。
- **分档按平坦度**（灰度标准差，**必须 64×64 网格**——32×32 会把规则纹理平均掉）：
  `< 2` flat 纯色（只比精确平均色，实测纯色缩放后平均色漂移恒为 0）
  / `< 15` weak 低对比度 / `≥ 15` normal。
- **两类图识别不了，宁可漏判不可误判**：
  高频规则纹理（点阵/条纹）缩放后结构必然走样（0→0.83），
  且 dHash 与颜色签名在纹理图上完全失效（**两张不同的点阵图 dHash 距离 0**），
  低通滤波只会更糟 → 一律不判同一张。
  检测靠结构签名的**相邻格子相关性**（自然照片 0.82~0.97 vs 纹理 0.04~0.60）。
- **测试素材别用合成规则纹理**：`tests/test_evidence.py` 原来的「绿底红点阵」
  是病态素材（所有信号都失效），已换成渐变+噪声；
  真实素材可用 `docs/images/manual/*.webp`。
- **候选排序按依据可靠度**（`geo.sort_candidates()`）：
  时间插值 > 时间邻近 > 同一张图 > 人工标定 > 连拍序号 > AI 识别地名 > 同目录 > 目录地名。
  时间插值优先于「同一张图」——后者可能是巧合。

## 地图视野与控件布局（2026-12-28 用户报障后定）

- **视野必须抗离群**：`PhotoMap.robustLatLngBounds()`（`photo_map.js`），四个引擎的 `fitAll` 统一用它。
  判据是**绝对距离**：离坐标中位数超过 200 公里的点不参与定视野。
  - 为什么不能按比例剔：e2e 夹具 86 张只落在 3 个坐标上（最远差 4.9 公里），
    按 10% 剔会剔掉 42 张、范围塌成一个点 → 地图变 zoom 18、热力图投影命中率掉到 95.3%。
  - 中位数必须取**真中位数**：取「极值框的中心」时那个中心本身被离群点拉偏，剔不干净。
  - 真实数据里有 989 张南极坐标的照片，离中位数 12000 公里 —— 与正常照片（差几公里）是量级差。
  - 被剔的点**仍然正常显示在地图上**，只是不参与决定视野。
- **百度的原生控件要挪开左上角**：v3.0 的 `NavigationControl` 硬编码锚在左上（DOM class 带 `anchorTL`），
  正好压在工具列 `.pm-map-tools`（导出/导入/热力/照片/视频）上面。
  **v3.0 不认 anchor 参数**（`anchor` / `addControl` 的 `position` / 直接改 `nav.anchor` 三种都实测无效），
  只能用 CSS 挪（`baidu_maps.html` 里的 `.BMap_stdMpCtrl.anchorTL` → 右下角）。
  比例尺与底图切换认 anchor，明确指定 `ANCHOR_BOTTOM_LEFT` / `ANCHOR_TOP_RIGHT`。
- 验收判据：控件盒与工具列**矩形不相交**；落点用 `pointToOverlayPixel` 反算，偏差应为 0 像素。

## Setup commands

- Install deps: `.venv/Scripts/python.exe -m pip install -e ".[dev]"`（Linux/macOS 用 `.venv/bin/python`）
- 可选依赖：`".[ai]"`（AI 猜地名）、`".[video]"`（自带 ffmpeg）、`".[build]"`（PyInstaller 打包）
- Start dev: `.venv/Scripts/python.exe -m photonmap.cli serve <照片目录> --port 8765`
- CLI: `... -m photonmap.cli {scan,export,locate,serve,yike,interactive}`；GUI 启动器 `... -m photonmap.launcher`
- 交互式菜单：`... -m photonmap.cli interactive`（等价于**双击** `dist/PhotonMap/PhotonMapCli.exe`；
  命令行程序没有子命令时会直接退出，双击就是「一闪而过」，所以打包入口检测到无参数就转菜单）
- 云相册（一刻相册）：`... -m photonmap.cli yike --list-albums --cookie-file cookie.txt`
- Build: `.\build_exe.ps1` → `dist/PhotonMap/`（onedir，含 ffmpeg）
- 绿色版 zip：`.\tools\build_portable_zip.ps1` → `dist/PhotonMap-<版本>-win32-x64-portable.zip`
  （发布页要和安装包一起给用户；发版脚本 `release_sync.py` 按这个名字找资产）
- 安装包: `.\tools\build_installer_portable.ps1`（**推荐，不需要管理员权限**；
  版本号只认 `packaging/photonmap.iss` 的 `MyAppVersion`，脚本从那里读，别在别处再写一份）
  - 它下载官方 Inno Setup 安装器 → 校验 SHA-256 + Authenticode 签名 → 用
    `/PORTABLE=1` **展开**到 `%LOCALAPPDATA%\PhotonMap\buildtools\innosetup-6.7.4`
    → 用展开出来的 `ISCC.exe` 编译。全程不注册、不写注册表、不碰 Program Files，
    也不需要管理员；能进 CI，结果可复现。
  - 依据是 Inno Setup 官方作者在 StackOverflow 的说明：命令行编译器不依赖注册表
    或任何注册，整份目录拷到哪都能跑。所需文件（`ISCC.exe` / `ISCmplr.dll` /
    `ISPP.dll` / `ISPPBuiltins.iss` / `Setup.e32` / `SetupLdr.e32` / `Default.isl` /
    `islzma*.exe` / `Languages\*.isl`）随展开一并带出。
  - `packaging\build_installer.ps1` 是旧版：把 Inno Setup **装进系统**，要管理员权限，
    末尾还有 `Read-Host` 等回车 —— CI 与后台任务里会卡住。新脚本取代它。
- **只推 GitHub（2026-12-13 用户约定）**：源码与 tag 只推 `origin`；Gitee 的源码/tag 由
  `.github/workflows/sync-gitee.yml` 在每次 push 后（及每日 02:30 定时）用 `--force --prune`
  自动镜像，**不要再手动 `git push gitee`**（重复且与 workflow 的强推互相覆盖）。
  该 workflow **只同步代码，不管 Release 与资产** —— 两端 Release 与安装包/绿色版仍由
  `release_sync.py` 建与传。因 Gitee Release 按 tag/commit 建，脚本推完 GitHub 后会用
  `wait_for_gitee_tag()` 只读轮询等 workflow 把 tag 镜像过去（默认最多 900s）再建 Release。
  workflow 的 `concurrency.cancel-in-progress: true` 会在新 push 时取消排队/运行中的旧同步
  （全量 force 镜像下只跑最新一次等价，每日 02:30 定时兜底）。
- **推送节奏（2026-12-13 用户约定）**：commit 随手做，但**攒着不要每次提交就 push**；
  在适当时候主动提醒用户推送（攒了若干提交、当天收尾、准备发版时），未经确认不主动 push。
  **有新 release 时加问一句**要不要把攒着的提交跟 release 一起推：发版预览里
  `release_sync.py` 会打印「待推送：本地有 N 个提交…」（`pending_commits()` 查
  `origin/main..HEAD`）；一起推只触发有限次 workflow，且发版本来就要推 main/tag。
- 发版同步：`GITEE_TOKEN=<令牌> .venv/Scripts/python.exe tools/release_sync.py --version <版本>`
  （先加 `--dry-run` 预览：完全离线、不联网不写）。脚本校验四处版本号一致、tag 指向 HEAD、
  dist 下两个包齐全，推 `origin` 的 main 与 tag，创建或更新两端 Release 并上传
  绿色版 + 安装版，最后从 Gitee 下载回传校验 sha256。重跑安全：同名同大小附件跳过，
  `--force` 强制覆盖。`--skip-github` / `--skip-gitee` / `--skip-git` 可只跑一端。
  `--fix-gitee-prerelease` 把 Gitee Release 从预发布改为正式发布（默认只提醒不改）：
  Gitee 的 PATCH 是整体更新，须回填 `tag_name` / `name` / `body` / `target_commitish`
  再只翻转 `prerelease`，否则报 400 —— 见 `Gitee.set_prerelease()`。
  Gitee 走 `gitee` SSH remote（`git@gitee.com:gastation/Photonmap.git`）与 OpenAPI
  `attach_files`；令牌只从环境变量读，绝不写进仓库、命令行参数或日志。
  **推 GitHub 建议走 SSH**（`git push git@github.com:baidudock/Photonmap.git main`）：
  本地 HTTPS 代理偶尔会对 `github.com` 主站返回 502 CONNECT tunnel failed
  （`api.github.com` 却正常），SSH 更稳。**遇到 502 先复测一次再下结论** ——
  那通常是代理节点的临时策略波动，不是配置坏了；别去改全局 `http.proxy`
  （会影响你所有仓库）。代理端口每个会话都会变，别硬编码任何端口。
  **推荐入口是 `tools/run_release_sync.ps1`**（用户在自己终端跑）；令牌自动发现，
  顺序：环境变量 → `tmp/.gitee_token` → **Windows 凭据管理器** → 用户级注册表
  `HKCU\Environment`。另有 `-SyncSource`（应急手动快进 gitee 源码，不碰资产；
  正常情况下源码靠 workflow 自动同步，不需要它）与 `-FixGiteePrerelease` 两个开关。
  - **令牌的根治办法**：`.\tools\setup_gitee_token.ps1` 在用户终端粘贴一次，
    令牌存入 Windows 凭据管理器（DPAPI 加密，当前用户+当前机器才解得开）。
    之后**任何进程**（含双击的 exe、从别处启动的工作台）都能自动取到，
    不用每次发版都重新授权。查看来源：`--show-token-source`。
  - **踩过的坑**：用户全局 gitconfig 里有 `credential.helper store`，它优先于
    `manager`，会把凭据**明文**写进 `~/.git-credentials`。所以读令牌要显式
    `-c credential.helper= -c credential.helper=manager`，写令牌要用 `cmdkey`
    ——**绝不能用 `git credential approve`**（那就是明文落盘）。
  - 凭据条目用专属 host `gitee-token.photonmap.local`，**不用 `gitee.com`**：
    那个 host 下有用户自己的账号密码条目，共用会互相覆盖。
- Test: `.venv/Scripts/python.exe -m pytest -q`
- JS 测试: `node --test tests/js/*.test.mjs`（14 个脚本；端到端用 `node tools/run_e2e.mjs`，13 个）
  - 端到端脚本放在 `tools/e2e_*.mjs`，`run_e2e.mjs` **按目录自动发现**，
    新增脚本不用改 CI 配置（`frontend` job 跑的就是它）。
  - 写 e2e 时注意两条：地图在 iframe 里，取 iframe 内的元素/像素要用
    `contentDocument` / `contentWindow`；`PHOTOS`、`adapter`、`map` 这些是
    顶层 `let`/`const`，属于全局词法绑定、**不在 `window` 上**，只能靠
    `iframe.contentWindow.eval('PHOTOS')` 取到。
  - **测试服务必须是当前代码**：`serve_fixed.py` 在启动时把 `templates/` 复制到
    工作目录，所以**端口上残留的旧进程提供的是旧前端**。2026-12-08 踩过：
    上一轮跑批被杀留下孤儿服务占着 8799，新跑批的服务绑不上，runner 的
    「等服务就绪」却连上了旧进程 —— 整套 e2e 静默地测着几小时前的代码，
    报出来的失败与代码毫无关系，排查了大半天。现在两头都堵住了：
    `serve_fixed.py` 发现端口被占就换系统分配的空闲端口并把真实 URL 打到 stdout，
    `run_e2e.mjs` 以这个 URL 为准、并在开跑前**逐字节比对**服务提供的
    `shell.js` / `photo_map.js` / `geo_import.js` / `photo_map.css` 与工作区模板，
    不一致直接报错退出。
- 重拍《使用说明书》配图：`node tools/run_manual_shots.mjs [--port 8877] [--quality 72]`
  - 一条命令起 `serve_fixed.py --online` → 无头 Chrome（`--remote-debugging-port=0`）
    → `shoot_manual.mjs` 拍 8 张 PNG → `compress_manual_images.py` 压成 WebP →
    校验说明书里 8 处图片引用；`finally` 按进程树结束 Chrome 与服务、删临时
    profile，不留孤儿进程。
  - **必须传 `--online`**：e2e 默认用 `OFFLINE_TILES`（1×1 透明图，CI 连不上
    高德瓦片 CDN），少了它 8 张图全是白板，文件还会从约 300 KB 缩到十几 KB，
    肉眼不逐张看根本发现不了。`serve_fixed.py` 默认仍离线，别动 CI 行为。
  - 开跑前同样逐字节比对服务静态资源，并查首页含 `id="activity"`，
    防止连到端口上残留的旧前端。
- **没有 lint / format 配置** —— 不要臆造 `ruff` / `black` 命令。
- **CI 在 `.github/workflows/ci.yml`**：push / PR 到 `main` 时跑五组 job ——
  `test`（pytest，Windows × Python 3.10/3.12/3.14）、`frontend`（`node --test` + 模板渲染校验）、
  `package`（构建 wheel/sdist，校验静态资源与 LICENSE 都进了包）、
  `windows-package`（Windows 上真打安装包：PyInstaller → 便携 Inno Setup → 静默安装 → 冒烟测试）、
  `security`（自写脚本扫工作树 + Git 历史密钥）。
  **没有 lint，但有 CI**。
  - **HTTP 契约测试别用裸 `urlopen(..., timeout=3)`**：Windows CI runner 偶尔报
    `ConnectionAbortedError [WinError 10053]`（本机软件中止了已建立的连接），
    与被测逻辑无关，2026-12-09 的 Python 3.14 job 就因此红过一次、重跑即绿。
    `tests/test_routes_contract.py` 的 `_http_status()` 统一把超时提到 10 秒、
    只对**连接层** `OSError` 重试 3 次；`HTTPError` 是服务端真回了响应，
    直接返回 code 不重试；次数用尽仍失败要抛出来，别把持续故障掩盖掉。
    新增同类测试一律走这个辅助函数。
  - **pytest 只在 Windows 上跑**：这个项目的运行形态是 Windows 桌面工具（PowerShell 打包脚本、
    Inno Setup 安装包、自绘的盘符选择器），有一批测试直接断言 Windows 路径分隔符与
    `LOCALAPPDATA`。跨平台的部分由 `frontend` / `package` 两个 job 覆盖。
  - **安装包冒烟测试用 `tools/smoke_install.ps1`**（CI 的 `windows-package` job 也调它）：
    静默安装 → 关键文件 → 模板逐字节比对 → CLI `--version` → `serve` 起服务 →
    静态资源 / 派生资源 200 → `/api/photos` 有真实 WGS-84 坐标 → `export` 出 KML。
    本地复验：`.venv\Scripts\python.exe -m pip install -e ".[build,video]"` 之后
    `.\tools\smoke_install.ps1`（默认用 `dist/` 下最新的安装包，
    `-Setup <路径>` 指定别的包，`-SkipRuntime` 只测安装与模板）。
    **它会真的安装程序**：Inno Setup 会写 `HKCU\Software\PhotonMap`、
    卸载注册项、开始菜单与桌面快捷方式 —— 脚本结束时会一并还原，
    但装测试包前最好确认正式安装状态是干净的。
  - 模板校验用 `tools/check_templates.py` —— 它**真渲染**每个模板，不能只 `parse()`：
    `parse()` 只认标签拼写错误，`{% if %}` 忘了 `{% endif %}` 照样通过。
    同一条命令还会核对 `photonmap/templates/` 与
    `dist/PhotonMap/_internal/photonmap/templates/` 是否逐字节一致（缺失 / 多余 / 内容不同都会报错）；
    **CI 上没有 dist 会自动跳过并打印说明**，不会让 CI 变红。本地可用
    `--dist-dir <别的安装副本>` 多查几处，`--no-dist-check` 只跑渲染。
  - **加 `--check-head` 能抓「产物里混进了未提交的改动」**：默认的比对基准是
    **工作区**，而工作区恰恰是可能出问题的地方（并行会话还没提交时打的包）。
    `--check-head` 改成与 **Git HEAD**（已提交的状态）比对 —— 这才是发布物
    声称对应的代码。`build_exe.ps1` 已内置这一步，打完包自检不过就报错退出。
    - 文本文件（js/html/css/…）**忽略行尾差异**：`.gitattributes` 把它们固定成
      `eol=lf`，但 PyInstaller 从工作区复制过来的是 CRLF。不归一化的话每个文本
      文件都会误报。二进制文件（png/woff）严格逐字节比。
    - `--head-ref <ref>` 可以比别的 ref（发版时要比的是 **tag**，不是 HEAD）。
  - **发版前校验产物来源**：`tools/release_sync.py` 默认会解压绿色版 zip，
    校验里面的模板与 **tag 指向的提交**一致，不一致就**中止发版**。
    基准是 tag 而不是工作区 —— 工作区正是可能混进未提交改动的地方。
    确实需要跳过时用 `--skip-origin-check`（默认不跳过；检查不出来也算失败，
    **静默跳过等于没检查**）。
  - 密钥扫描用 `tools/scan_secrets.py`（自写，不用 gitleaks-action：那个 action 不接受
    输入参数，内部固定的扫描命令与当前 gitleaks 版本不兼容）。它扫工作树 + Git 历史，
    规则针对本项目形态（地图 key、访问令牌、Cookie），并会放过 `TESTKEY` 这类占位符。
    改动它的规则要同步更新 `tests/test_scan_secrets.py`（16 项，含误报检查）。

## Project layout

- `photonmap/` — 核心包（scanner / exif_reader / coords / locate / live / server）
- `photonmap/api/` — HTTP 层按资源域拆开的处理器（2026-12-04 从 `LiveHandler` 里拆出）：
  `photos.py` / `locate.py` / `geofiles.py` / `trash.py` / `geocode.py` / `common.py`。
  它们是 mixin，`LiveHandler` 继承它们；共用常量（`ENGINES` / `MIME_TYPES` / 瓦片配置）
  住在 `common.py` —— 留在 `live.py` 会让 api 反向依赖 live，成环。
  路由分发（`do_GET` / `do_POST`）与响应发送（`_send_*`）仍在 `live.py`。
- `photonmap/exporters/` — KML、GeoJSON、Leaflet/Google/百度/高德 HTML 导出器
- `photonmap/templates/` — 前端页面与 `photo_map.js` / `shell.js`（与 Python 无关的静态资源）。
  壳页面的脚本已从 `shell.html` 搬到 `shell.js`；配置走 `<script type="application/json">`
  块，**别放 `data-*` 属性**（HTML 属性会转义 JSON 里的引号，值会被截断）
- `photonmap/cloud/` — 网络相册接入（`yike.py`：一刻相册只读客户端）
- `photonmap/interactive.py` — 交互式菜单（双击 CLI exe 的入口）；只收集参数，干活还是 `cli.py` 的子命令
- `photonmap/folder_picker.py` — 自绘的文件夹选择窗口（列盘符）；系统 `askdirectory` 左侧不列盘符
- `tests/` — pytest；`tests/js/` 另跑 node --test
- `packaging/` — PyInstaller spec、Inno Setup 安装包脚本（`create_master_setup.py` 管安装包私有目录的 ACL）
- `docs/architecture.md` — 架构与踩坑记录（比本文件详细，按需读对应章节）
- `build_exe.ps1` — Windows 打包脚本；`tools/` — 手册图片压缩等辅助脚本

## 关键约束（改代码前先看）

- **副本去重只折叠显示，不删数据**（2026-12-17）：
  服务端 `evidence.group_duplicate_images()` 按指纹用**并查集**分组
  （`A 像 B`、`B 像 C` → 三张归一组），代表优先选**扩展名更常见**的
  （`.jpg` 比 `.jpeg` 常见，符合「.jpg 那份才是原图」）。
  副本行带 `dup_of` / `dup_count`，前端折叠成「还有 N 份重复」，
  「显示重复」开关记在 `localStorage`。
  **CLI 导出走 `collect_photos()`，与库无关 —— 导出永远全量。**
  **有 GPS 的照片与它没 GPS 的副本不算重复**——那个副本正是要靠前者定位的。
  判据实测：HEIC↔JPG / 微信压缩版 / 大幅缩小都认得出；
  **裁剪 20%、连拍、纯色图差 2 色阶都认不出**（正确，宁可漏判不可误判）。
- **测试桩要补 `classList`**（2026-12-17）：`renderLists` 里用了
  `classList.toggle()`，抠 `renderLists` 的 JS 测试桩（`StubElement`）
  没有 `classList` 就会全部报错。已给 8 个桩文件补上 `StubClassList`。
  **往 `renderLists` 里加用新 DOM API 的代码时，记得同步补桩。**
- **扫描不要靠目录结构猜「派生资源」**（2026-12-17 真实事故）：`skip_derived`
  默认 **False**。`thumbs` + `markers` 是极常见的目录名组合，用户自己的照片目录
  里就可能有；若父目录又恰好有个 `.html`/`.kml`，整棵目录会被判成导出产物
  → **照片和视频一张都读不到**。用户显式指定的目录无论结构如何都要扫；
  要排除派生资源请用 `exclude_dirs` 明确告知。
- **扫描要排除文件维度的杂项**（2026-12-17）：上一条只管目录，文件本身也有坑：
  - **Apple Double**（`._IMG_0001.jpg`）：macOS 在非 HFS 卷（U 盘、exFAT、网络盘）
    给每个文件配一个资源分叉副本，**扩展名与原文件一样**。解不开码，但扫描时会
    真的去解码 —— 实测 200 张真照片 + 200 个幽灵文件 → 慢 41%（2.38s → 3.36s），
    刷 200 条「缩略图生成失败」。文件名以 `._` 开头的一律跳过。
  - **系统缓存目录**：`.thumbnails`、`.Trash`、`.Trash-1000`、`.Spotlight-V100`、
    `.fseventsd`、`.goutputstream-*`、`__MACOSX` → 跳过。
    **只跳这些已知名字，不跳所有隐藏目录** —— 用户可能自建 `.我的相册` 存照片，
    一律跳过会让人找不到自己的照片。隐藏**文件**本身要保留。
  - 旁车文件（`.xmp`/`.aae`/`.json`）扩展名不在清单里，天然不会扫到，
    `tests/test_scan_files.py` 钉住这个事实。
- **扫描要排除派生资源目录**（2026-12-17）：用户把工作目录（缩略图、标记图、
  vendor 图标、导出产物）设在照片目录里时，里面的图片会被当照片扫进来
  （实测 5 张真照片 + 工作目录内 44 个派生图 → 扫出 49 张）。
  两道防线：
  1. `scan_directory(exclude_dirs=...)` 跳过整棵子树；
  2. `PhotoLibrary._excluded_dirs()` 排除 `assets_dir`（= `<工作目录>/files`）、
     工作目录本身（**仅当它不等于照片根目录** —— 否则把照片也排掉了）、
     备份目录；CLI 的 `scan`/`export`/`locate` 走 `cli._excluded_dirs()`。
  **没有第三道「自动识别」**——曾试过按 `thumbs`+`markers`+父目录有导出文件
  来猜，结果把用户设好的照片目录整棵清空（见上一条），已废弃。
- **坐标一律 WGS-84**：`PhotoRecord.lat/lon` 永远存 WGS-84，GCJ-02 / BD-09 只在展示时转换（`coords.py`）。
  新增导出器不要在读取阶段做偏移，也不要把偏移结果写回记录。
- **写文件要扛住 OneDrive / 百度云锁定**：用 `fsutil.replace_with_retry()`；派生资源原子写（`.part` → 改名），
  `asset_key()` 用路径哈希而不是序号。
- **改 EXIF 按文件内容判断格式**：iPhone 的 `.heic` 其实是 MPO。
- **前端四个引擎的 `adapter` 契约要一致**（清单见 `photonmap/templates/CLAUDE.md`）；
  `onZoomChange` / `onMove` 必须返回解绑函数，否则每次重建视图都会多挂一组监听。
- **地图标记是懒建的**（`ClusterView`）：几千张照片不能一次全建成标记 —— Leaflet 是几千个
  DOM 节点，高德/百度是重量级 Overlay。现在只建「簇的代表」与「散开圈的成员」，视口外的回收。
  **模板里要标记一律用 `clusterView.getMarker(i)`，别直接摸 `clusterView.markers[i]`**
- **惰性单例要上锁**：`ai.py` 的 `_client` 与 `ffmpeg_tools.py` 的 `_ffmpeg_path` 都是
  「检查-赋值」式的惰性初始化 —— 两个线程同时首次进来会各建一份（白费连接/重复探测）。
  现在都用模块级 `threading.Lock` 圈住。**新增同类全局时照做**
- **删照片不许重扫目录**：用户反馈「删除照片反应太慢」，根因是 `library.refresh()`
  会遍历整个照片目录（800 张要 137.8 ms，几千张就是好几秒），不是文件搬运慢。
  现在走定点机制：`remove_keys()` 摘索引 → **立刻返回** → 文件在后台线程搬
  （`LiveServer.submit_job`）→ 搬完 `forget_keys()` 清缓存。还原用 `add_one()`。
  **两个坑**：
  - `remove_keys` **不能**顺手删 `_stamps` / `_entries` —— 搬完前文件还在磁盘上，
    删了会让下次 `refresh()` 触发全量重扫并重新生成缩略图，省下的时间全赔回去。
  - `add_one` 要**增量插入**（在记录列表上二分），不能整表 `_reindex()` ——
    `photo_row()` 里有 `path.resolve()` 这个磁盘调用，整表重算几百张就要几十毫秒。
- **f-string 里别写 `time.strftime('%H:%M:%S')`**：Python 3.12+ 的 f-string 允许
  表达式里复用外层引号，解析器会把格式串里的 `:` 当成格式说明符的分隔符，
  后面的 `]` 被算进表达式 —— 报「f-string: unmatched ']'」，而且**只在真实文件里炸**，
  单行试不出来。相邻 f-string 的**隐式拼接**（`f"..." + (f"..." if x else "")`）
  更危险：少一个逗号，报的却是 f-string 的错，排查极其困难。
  **时间戳提前算好放到变量里**，格式化用 `%` 而不是 f-string。
- **启动路径上不许同步 `import anthropic`**：`_ai_available()` 以前直接在
  `build_server()` 里调 `ai.available()`，实测 **6.5 秒**（拖进来三千多个模块），
  与照片多少无关，是「打开软件慢」的一大来源。现在结果存在
  `_AI_AVAILABLE_CACHE`，由后台线程 `_ai_available_async()` 算；`/api/ai`
  必须同时返回 **`ready`** —— 前端只查一次的话，页面打开瞬间拿到的永远是
  `False`，「AI 识别地名」按钮永远不显示。前端 `probeAi()` 要重试到 ready。
- **「服务先起来、后台加载」的扫描必须延后到浏览器打开之后**：
  `build_server(background_scan=True)` 只把 `deferred_scan` 置位，**不启动线程**；
  调用方开完浏览器再 `start_deferred_scan()`。在 `build_server` 里启动线程
  （哪怕放在函数最后）也不行 —— 后台解码图片会跟主线程抢 GIL，
  `build_server` 自己仍要等好几秒才返回，「提前建好服务」就白做了。
  实测：延后前 16.9 秒 → 延后后 475 ms。
- **并行会话共用一个仓库时，打包与发版必须先确认工作区干净**：
  同一个仓库可能被**另一个会话同时改**。2026-12-09 踩过：对方为了验证自己
  新写的测试，在 `shell.js` 里**故意注入了一个 bug**（「BUG 模拟：发出去就算数，
  指纹立刻记上」）。这边在它提交之前打了包，把那份**带 bug 的未提交版本**
  装进了产物；对方随后提交并撤销了 bug，工作区又变干净 —— 于是
  「工作区干净」这个检查在事后完全看不出问题，冒烟测试报「模板不一致」
  却列不出差异项（差异来自「打包源不是当前状态」，不是打包出错）。
  **规则**：
  - 打包前：`git status --short` 空、`git diff HEAD` 空，且**确认这段时间
    没有别的会话正在改同一个文件**；
  - 打包后：比对产物模板的 sha256 与源码的 sha256（`build_exe.ps1` 已内置
    这一步，不一致会直接报错退出）；
  - 产物里的文件若**不在 git 历史里**（`git hash-object` 后查不到该 blob），
    就是混进去的工作区版本，必须重打；
  - **要改别人的文件时先问**，别默默改；也别在对方未提交的改动上打包。
- **并行会话各自用 `git worktree` 开隔离检出**（`tools/wt.ps1`）：
  主工作区是共享的，一个会话改了文件还没提交，另一个会话就会看到那份
  半成品 —— 上面的事故就是这么发生的。隔离检出之间不共享工作树，
  「误把别人的中间状态打进包」这一类问题就没有了。
  - `.\tools\wt.ps1 new <名字>` —— 开一个基于当前 HEAD 的独立检出
    （分支 `wt/<名字>`，落在 `tmp/worktrees/`）；
  - `.\tools\wt.ps1 list` —— 列出所有检出与各自状态；
  - `.\tools\wt.ps1 clean <名字>` —— 删一个检出（**有未提交改动会拒绝**）；
  - `.\tools\wt.ps1 clean-all` —— 只删「已合入 main 且工作树干净」的，
    有价值的东西不会被误删。
  - **主工作区只用来合并与发版**；合并时同样别用 `git stash`。
  - 注意：`tmp/worktrees/` 在 `tmp/` 里（已被 gitignore）。**不要放到
    `.workbuddy/` 下** —— 那是项目记忆目录，不许删。
- **`git stash` 在并行会话下是禁区**：stash 的是「当时的工作树」，对方在这期间
  的新改动会导致 pop 冲突与**半应用**（pop 部分成功，工作树变成混合状态）。
  要验证某个 commit 的状态，用 `git worktree add` 开独立检出。
  （旧版本在 `%TEMP%\pm_wt2` / `pm_wt3` 留过检出残留，已清理；
  现在统一用 `tools/wt.ps1`，检出落在 `tmp/worktrees/`。）
- **`photonmap.server` 只导出公开名**：下划线前缀表示「模块内部」，兼容层再导出等于取消约定。
  要私有名就从 `photonmap.library` / `photonmap.live` 直接导入
  （后者可能是 null，标记已被回收）。
- **外部地图 SDK 必须异步加载**：「高德官方」与「百度」是仅有的两个要联网拉 SDK 的引擎，
  绝不能写成同步 `<script src="https://...">` —— 它挡在所有本地脚本前，国内网络下整页白屏
  好几秒。用动态 `createElement` + 官方 `callback`（`initAMap` / `initBaidu`），
  主逻辑包进 `_pmOnAMapReady` / `_pmOnBaiduReady`，配 `preconnect`、`#pm-loading` 占位、
  失败/超时兜底，以及 `_pmMsgBuffer` 消息缓冲（壳页面在 iframe `load` 后就发消息，
  SDK 没就绪时订阅还没建好）。
- **服务说 HTTP/1.1，响应必须带正确的 `Content-Length`**：
  `LiveHandler.protocol_version = "HTTP/1.1"`（2026-12-09 改）。连接可复用
  （keep-alive）省一次握手，也消掉了「响应发完就断」那类时序问题。
  **前提是每个响应都带对的 Content-Length** —— 客户端按它读数据，
  长度不对要么读多了（串到下一条响应），要么一直等下去（挂起）。
  已核对过所有响应路径：`_send_bytes`（gzip 后用压缩后长度）、
  `_stream_file`（与 Range 一致）、`send_error()`（标准库自带）、
  204（按规范不带 body 也不带 Content-Length）。
  **新增响应路径时记得带上 Content-Length。**
- **「客户端断开连接」不是错误，别刷栈**：HTTP/1.1 下浏览器关页面、
  空闲超时、用户切走都会直接断开连接，服务端写响应时收到
  `BrokenPipeError` / `ConnectionResetError` / `ConnectionAbortedError`。
  两处都要接住，漏一处就 `log.exception` 打一整屏栈：
  - `LiveHandler.do_GET` / `do_POST` 的 `except` —— 三种异常都要列上
    （原来只捕 `BrokenPipeError`，另外两种漏了）；
  - `LiveServer.handle_error` —— 覆写点在这里。
    **注意 `handle_error` 是 `socketserver.BaseServer` 的方法**
    （标准库在 `process_request_thread` 里 `except Exception:
    self.handle_error(...)`，`self` 是**服务端**），
    不是 `BaseHTTPRequestHandler` 的方法 —— 覆写点搞错过两次。
  判异常类型用 `sys.exc_info()[1]`。
- **HTML 的 `hidden` 属性会被 CSS 的 `display` 覆盖掉**：
  `hidden` 靠浏览器默认样式表的 `display: none` 生效，
  作者样式里任何 `display` 声明都会盖掉它 ——
  于是 JS 设了 `el.hidden = true` 也藏不住，元素照样显示。
  **凡是给 `hidden` 元素配了 `display` 的，都要补一条 `[hidden] { display: none; }`**
  （本项目里 `#browse` / `#photo-preview` / `#locate` 都是这么写的）。
  2026-12-10 就踩过：`#activity { display: flex; }` 让侧栏的
  「处理中…」永远转圈停不掉。
- **前端轮询的守卫要覆盖「还没开始」**：
  只看 `active`（服务端此刻在处理）会漏掉「服务先起来、浏览器后打开」
  这时序 —— 服务端报 `active=false`，轮询就永远不开始。
  用「曾开始（started）|| 还没确认结束（!finished）」这类**正交标志**。
- **静态资源清单只有一份**：`exporters/html_base.STATIC_ASSETS` 与 `live.install_static_files()` 共用同一常量，
  加新前端资源只改这一处，否则 serve 模式会 404。
- **ffmpeg 不可用时整体降级**：不抽帧、不转码，照片功能不受影响。查找顺序是 imageio-ffmpeg 自带二进制 → PATH 里的系统 ffmpeg。
- **无 GPS 的照片进「待确认」；无 GPS 的视频直接跳过。**
- **解码顺序不能改**：先用 `imaging.open_oriented(path, max_size=…)`（内部先 `draft()` 再
  `exif_transpose(in_place=True)`）打开，再缩放、再转色彩模式。
  - `draft()` **必须在 `load()` 之前**调用，否则整张原图先进内存，白忙一场；
  - `exif_transpose()` 默认会 `image.copy()` 再加一份全尺寸副本，**必须用 `in_place=True`**；
  - `Image.thumbnail()` 自带的 `draft` 目标是目标尺寸的 2 倍（`reducing_gap=2.0`），
    要更省内存就自己先 `draft` 到实际需要的尺寸。
  - 降采样目标要用 `imaging.fit_box()` 按比例算，不能直接拿 `(max, max)`：
    4000×3000 配 `(2000, 2000)` 算出的缩放比是 1，等于没降。
- **导入的地理文件不能改名**：副本按导入时的目录层级与文件名落盘（`geofiles/<文件夹>/<原文件名>`），
  `rel` 导入后不再改写；归类（`move`）只动 `folder` 这个分组标签，侧栏显示路径由
  `display_path(rel, folder)` 算出。删条目或删文件夹都只动服务端副本，磁盘原文件一概不动。
- **删除进回收站，不弹「可撤销」提示条**：副本不直接删，而是**移动**进
  `<workdir>/geofiles-trash/<批次号>/`（移动不是复制，恢复时能原样搬回，字节一致），
  批次记在 `geofiles-trash.json`；`undo(token)` 恢复条目与副本，留 **30 天**后自动清理。
  界面上是设置面板里**常驻的「地点回收站」**（`#geo-trash-head` / `#geo-trash-list`），
  逐条列出被删的文件与剩余天数，带「恢复」与「清空」。
  **2026-12-08 之前是左下角弹一条 30 秒倒计时的提示条** —— 用户明确反馈「老出现可撤销提示」
  很烦，且 30 秒后页面上再也找不到入口，所以整条去掉（不是藏起来），改成常驻列表。
- **批次里可以逐条彻底删除**：删整个文件夹会产生一个含多条明细的批次，
  用户往往只想扔掉其中一条。所以每个文件行都有「彻底删除」（`purge-item`），
  删掉最后一条时整个批次才消失，批次的 `label`（「… 等 N 项」）随之重算。
- **地理文件参与 2 秒轮询，但靠指纹挡住重画**：`poll()` 每轮都调 `loadGeoFiles()`，
  这样回收站条目过期、别的标签页删了东西，本页面能自己跟上。
  `loadGeoFiles` 内部用 `geoFingerprint(entries, folders)` 比对，没变就只刷回收站、
  不重发 `postMessage`（否则每 2 秒让地图白重画一遍）。iframe 刚载入时必须
  `loadGeoFiles({ force: true })` —— 指纹没变不代表新 iframe 手上有数据。
  往 iframe 发消息要**单独 try**：iframe 正在重载时发不出去，不能连累回收站刷新。
- **照片回收站同样保留 30 天**（`photonmap/trash.py` 的 `TRASH_TTL_DAYS`）：
  以前是永久保留，`_load_locked()` 现在先跑 `_expire_locked()` 把过期条目连同原图、
  旁车文件一起删掉；`deleted_at` 解析不了的一律**跳过不删**（宁可留着，别误删）。
  前端 `PHOTO_TRASH_TTL_DAYS` 与之对应，行尾写「N 天后自动清理」。
  两处常量改动必须同步 —— `tests/js/photo_trash_ttl.test.mjs` 会读 `trash.py` 校验。
- **侧栏地点行显示文件名，不显示文件内部记的地名**：KML `ExtendedData` 里的地名是导出时写的
  （常是用户改名前的旧名），显示跟文件名走；`addPlace()` 的 `name` 字段供显示，
  `place` 只在悬停提示里出现。
- **「顶部菜单」指桌面窗口左上角的原生菜单栏，不是网页内顶栏**（2026-12-27 用户明确）：
  菜单在 `photonmap/desktop.py::build_menu()` 定义，分「文件 / 照片 / 视图 / 工具 / 设置」五项，
  通过 `window.evaluate_js` 调 `shell.js` 的 `window.photonmapMenu(action)`。
  桌面模式给 `body` 加 `native-menu-mode`，侧栏中带 `data-native-migrated` 的低频入口隐藏
  （靠边按钮、地址搜索、按时间分组、统计）；点菜单对应动作时加 `data-native-shown` 恢复。
  **浏览器回退模式没有原生菜单，不加 `native-menu-mode`，侧栏入口全部保留**。
  不要再往地图页面内加 `#topbar` 横条（0.2.22 曾误加，0.2.23 已撤销）。
- **设置面板只放设置项，地点常驻在统计之上**：设置面板（`#settings`）默认收起，
  里面只留 回收站 → 密钥 → 开关 → 照片文件夹；以后新增设置项一律加在面板末尾，
  不要插到中间。已导入的「地点」（`#places-head` + `#places-list`）不属于设置，
  独立放在侧栏主区、`#stats-block` 之前 —— 设置收起时也得看得见。
- **设置面板的「占满一行」按钮规则只认直接子按钮**（`#settings > button`）：
  文件夹管理、回收站里的次级按钮是行内小控件，各有各的类规则；那条规则是 ID 级权重，
  一旦无差别地套上去，小控件就会被压成整行蓝条（实测 253px / 229px，
  正常是 32px）。新加行内控件时用类规则，别用 ID 级规则去压。
- **地点树的展开/收起按钮自带文件夹名**（`.place-toggle` = 箭头 + 名字）：
  一个控件两件事，名字不再单独占一块。按钮按内容宽度收缩，名字过长时省略号截断。
- **地图工具列里的控件要同宽同高**：导出格式原来用原生下拉框，
  箭头加「GeoJSON」字样有 81px 宽，同列按钮只有 38px，比例完全不对；
  现在换成一个同尺寸的小按钮（显示当前格式，点一下轮换）。
  整列统一用 `.pm-map-tools .pm-tool { min-width: 60px; text-align: center; }`：
  新增的「导入目录」有四个字，不统一的话一列里长短不齐。
  **注意宽度上限 64px** —— `tools/e2e_heatmap.mjs` 断言同列按钮等宽且不超过 64px，
  按钮文案超过四个字就会把列撑宽、那条断言会红。
- **右键导出先选保存文件夹，别静默落到下载目录**（2026-12-31 用户反馈：
  「右键导出，文件直接下载到了某人文件夹，我希望可以让我选择文件夹再下载」）：
  - 右键「导出此点 / 此簇 / 此照片」在桌面模式下**先弹目录浏览面板**（复用设置面板那套
    `#browse` + `/api/browse`），用户选好文件夹才落盘；**取消或 Esc = 不落盘**，
    不许退回「静默写回下载目录」——那正是用户嫌的行为。
  - 新增 `BROWSE_MODE = 'export-once'` 分支，与 `'export'`（改全局导出位置）分开：
    这次导出**只影响这一次**，不改 `launcher.json` 的 `export_dir`。
  - 面板标题「选择这次导出的保存文件夹」，按钮「保存到这个文件夹」。
    一次性回调 `EXPORT_ONCE_RESOLVE` 在确定/取消/Esc 三条路径上都要清掉，
    否则 Promise 悬挂、导出流程卡死。
  - **工具条「导出」（视野导出）不带这个标记** —— 它是高频操作，仍直接落全局导出目录。
  - 服务端 `/api/export/save` 收可选 `target_dir`（不传 = 老行为，落全局目录）；
    目录不存在 → 400 中文错误。`reveal_export_file` 的 `extra_roots` 只放行
    **服务端自己写过的目录**（`server.export_dirs`），不放行客户端传的任意路径。
  - 浏览器模式不变（网页没法弹自定义目录选择器，仍走浏览器下载通道）。
- **导入入口在地图左上角工具列，不在侧栏**：工具列里只有「导入」一个按钮，排在「导出」下面。
  - **「导入」= 普通文件选择框（浏览模式）**：能进到文件夹里、看得见文件、按住 Ctrl / Shift 原生多选，
    选完直接导入。**不能给这个输入框加 `webkitdirectory`** —— 加了浏览器就把对话框切成
    「只能选文件夹」模式，列表区只显示子目录，用户看到的文件夹里只有 KML 时就是一片空白
    （2026-12-29 用户反馈：「选中某个文件夹时显示空，点击确定后才会看到可上传的文件」）。
  - **「导入目录」入口已于 2026-12-31 下线**（用户要求取消）：它用 `webkitdirectory` 目录框 +
    自建的 `.pm-geo-pick` 清单面板，与浏览模式功能重叠。相关代码、纯函数
    （`planImportRels` / `applyPickAction` / `rootOf` / `stripRoot` / `baseName`）、
    CSS、单测（`tests/js/geo_import_pick.test.mjs`）与 e2e（`tools/e2e_geo_pick_panel.mjs`）一并删除。
    **但服务端按相对路径第一段分组的逻辑要留着** —— 早先导入过的数据仍带层级，
    侧栏要继续还原得出文件夹层级（`folderOfRel`）。
  - 浏览模式没有目录层级（浏览器不给），相对路径只能用文件名顶着；同名文件（可能来自不同目录）
    按 `plainRels()` 错开成 `名字 (2).kml`，否则服务端按同一路径存副本会互相覆盖。
  - serve 模式下地图页只把选好的文件递给壳页面（`photonmap:geo-files-picked`），
    入库与登记仍归壳页面；**相对路径必须单独带上**，postMessage 的结构化克隆
    不保留 `File.webkitRelativePath`。
- **拖动侧栏分隔条时必须让 iframe 停掉指针事件**（`body.side-dragging #mapframe { pointer-events: none }`）：
  指针压在 iframe 上时父文档收不到 pointermove，拖拽当场就断 —— 这是以前
  「左右移动不灵活」的真正原因。事件用 Pointer Events，单双击在 pointerup 里判定，
  不听 click（拖完浏览器会补一个 click，拿它当单击会莫名其妙地吸边）。
- **侧栏的照片列表是两层折叠**：所有文件夹收进一个一级折叠块（`details.photo-groups`），
  默认收起，展开一级块才列出各个文件夹，再点某个才看到照片。实测有两三百个文件夹，
  全平铺在侧栏里根本没法看。两层都懒建（`fillGroups()` / `fillItems()`）：
  一级块收起时连文件夹节点都不建，几千张照片更不会一次全建出来。
- **侧栏头部右上角的「靠边」按钮只留箭头**（`#side-dock`，`⇤`），不写「靠边」二字 ——
  头部宽度就那么点，四个字挤在标题旁边很难看；完整说明放在 `title` 里。
  分隔条（`#splitter`）竖线中间另有常驻向左箭头（`::before`，`‹`，与 `#side-restore` 的 `›` 镜像同款，
  自身 `cursor: pointer` 避免与拉伸的 ↔ 光标重合）提示贴边；桌面原生窗口里靠边按钮已迁到菜单，
  这个箭头是唯一常驻提示，别删。
- **改了 `templates/` 或任何源码后，要让用户用新 exe 必须重跑 `.\build_exe.ps1`**，
  否则 `dist/PhotonMap/_internal/` 里还是旧代码（打包产物是 onedir 目录）。
  `tools/check_templates.py` 会把源码模板与这个副本逐字节比对，不一致就退出码 1
  并提示重跑构建 —— 交付前跑一遍，别只改源码就报「已完成」。
- **双击启动的进程拿不到 `setx` 写的用户级环境变量**（继承的是资源管理器的环境块），
  Cookie 这类配置要兜一份默认路径，别只认环境变量。
- **选文件夹要能选任意盘符**：系统 `askdirectory` 左侧不列盘符；网页端 `/api/browse`
  在盘符根（`C:\`）时 `parent` 要给 `""`（上一层是磁盘列表），给 `None` 会让「↑」
  被禁用、用户永远看不到 D 盘。细节见 `docs/architecture.md`。

## Code style

- Python 3.10+，标准库优先；新增依赖前先看 `pyproject.toml`
- 中文注释与文档字符串（与仓库现状一致），4 空格缩进
- 没有 formatter/linter 配置，保持周边代码风格；不要顺手重排无关代码
- 前端：`geo_import.js` 是 UMD 形态，用 `Object.assign` 合并进 `PhotoMap`（不能整体覆盖），
  加载时顶层不碰 `document`，不引用 `PhotoMap.coord`
- **前端文本两条路，别混**：
  - 纯文本（文件名、计数、提示语）→ `textContent`，不要拼字符串
  - 必须带 HTML 结构（要带 class、要放图标）→ 用 `innerHTML`，但**每个插值都要过
    `PhotoMap.esc()`**（它转义 `& < > " '`，放在双引号属性里也安全）
  - 现状：`shell.js` 里 31 处 `innerHTML` 全是静态 HTML 或已转义的插值，
    `textContent` 92 处。`geo_import.js` 完全没有 `innerHTML`

## Testing instructions

- **回归门禁（先跑这个）**：`python tools/guard.py --fast`（几秒）→ 改完再跑；交付前 `python tools/guard.py`。
  它包含行为基线（`tools/behavior_guard.py`）、pytest、JS 单测、模板校验，任何一项红都算没完成
- Unit tests: `.venv/Scripts/python.exe -m pytest -q`（pytest）
- 定向跑：改 `coords.py` → `-k "coords"`；改导出器/前端 → `-k "baidu or html"`
- JS tests: `node --test tests/js/*.test.mjs`
- 新行为都要加测试，放在 `tests/`；测试里写 `from conftest import write_gps_photo`
  （`tests/` 不是包，相对导入会失败）
- 写 DMS 时秒要 `round()` 取整写成有理数对，否则 1e-5 误差会让断言失败
- 全部测试通过再开 PR（CI 也会跑一遍，本地先跑更快）
- **CI 产物与本地 `dist/` 不要直接比 sha256**：行尾（`.gitattributes` 的 LF vs
  本地 CRLF）与 Inno Setup 编译时间戳都会让摘要不同；归一化行尾后逐文件比内容。
  另有「显式 SSH URL push 不更新 `origin/main`」导致的假未推送坑，
  详见 `docs/architecture.md` 的「校验 CI 产物」一节
- **导出页前端要验两层**：① 把 `tests/js/*.test.mjs` 的路径常量改指向导出产物里的
  `files/photo_map.js` 再跑 `node --test`；② 真实浏览器打开导出页实点「热力」按钮，
  确认按钮状态与 canvas 像素都变化。只验「文件在不在」不够，
  细节见 `docs/architecture.md` 的「导出页热力图的验证要分两层」
- **地址搜索（`photonmap/geocode.py`）的三个坑**：
  ① Photon 传 `lang=zh` 直接 400（只支持 default/de/en/fr），走常量 `PHOTON_LANG`；
  ② 百度网页搜索挂了人机验证（`content` 是 `[[]]` 空壳），不能当兜底主源；
  ③ 同名地点遍地都是（「断桥」全国十几个），前端要把**当前视野中心**传上来，
  服务端按距离排序。别再盲取第一条结果落点 ——
  细节见 `docs/architecture.md` 的「地址搜索（地理编码）」一节

## PR & commit conventions

- 从 `main` 切分支，不要直接推 `main`
- Commit message: conventional commits（`feat:` / `fix:` / `docs:` / `refactor:`），描述用中文，
  例如 `fix(livp): 按视频轨探测编码，别把音轨当视频`
- 改动 `templates/` 或打包流程时，在 PR 里说明是否需要重跑 `.\build_exe.ps1`

## Security

- 地图 key 走环境变量（`GOOGLE_MAPS_API_KEY` / `AMAP_API_KEY` / `AMAP_JS_KEY` / `AMAP_JS_CODE`），
  不要写进代码或提交；日志里密钥已脱敏，别削弱 `_redact_secrets`
- `serve` 默认只监听 `127.0.0.1`；`--host 0.0.0.0` 会暴露到局域网并打印告警
- 已有的防护不要削弱：跨站请求一律拒、`Host` 只认本机地址 / IP 字面量（防 DNS rebinding）、
  定位写操作走一次性 token
- `.gitignore` 已排除 `.claude/`、`.remember/`、`.superpowers/`、`.playwright-mcp/`、
  本地照片目录（`iphone-photo/`、`out_photos/`）、`build/`、`dist/`、`.venv/`
- 用户照片是隐私数据：不要外传、不要写进测试夹具
- 仓库已采用 MIT 许可（`LICENSE`，© 2026 BaiduDock）。分发前确认 `pyproject.toml`
  的 `license` / `authors` 与之一致

## More context

`CLAUDE.md`、`photonmap/exporters/CLAUDE.md`、`photonmap/templates/CLAUDE.md` 与 `docs/architecture.md`
记着更细的约定与踩坑，动手前按需读对应章节。本文件要跟着命令与约定一起更新。
