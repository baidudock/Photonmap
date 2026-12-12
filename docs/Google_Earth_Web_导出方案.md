# 让本地照片显示在 Google Earth Web 上：可行性与实行方案

> 需求：把文件夹里的照片/视频转成 https://earth.google.com/web/ 能导入的文件（KMZ？），
> 并在 Google Earth 网页上显示本地文件夹的照片。
>
> 结论先行：**有条件可行**。坐标点位没问题，但「本地照片」这一步有硬限制，
> 需要先做一次实证再定实现方向。本文给出证据、方案对比与分阶段实行步骤。

## 实现状态（2026-12-11）

**Phase 1 已实现**：新增 `-f earth_web` 格式（`photonmap/exporters/earth_web.py`），
按 `--image-mode={url,base64,none}` 切换图片形态，`--image-base-url` 指定公开地址前缀。
**现有 `kml` 格式一行没动**（桌面版用户不受影响）。测试在 `tests/test_earth_web.py`，
钉住三件事：图片引用的形态、图片必须带显式宽高、点位与轨迹同桌面版 KML 完全一致。
`url` 模式另加了图片直链自检（`check_image_url` / `--skip-image-url-check`，用例在
`tests/test_image_url_check.py`）：导出时探一张真实会写进 KML 的缩略图，地址不通、
返回 404 或返回的不是图片就提前提醒，避免「导入不报错但弹窗全空白」；失败只警告、
不拦导出，库调用者默认也不发这个请求。

**Phase 0 样本包已就绪、实证待做**：`base64` 模式（照片编进 KML、不上传）到底能不能在
网页版弹窗里渲染，仍没有实测结论，所以默认仍是 `url`。
`tools/make_earth_web_samples.py` 已产出四份**控制变量**样本（默认落在
`tmp/earth_web_samples/`，同时打一份 zip），离线结构校验在 `tests/test_earth_web_samples.py`：
四份只改图片引用形态，坐标结构、显式宽高、白底 `BalloonStyle`、编号图完全一致。
生成机访问 `earth.google.com` 返回 000（本机代理不转发 Google 域名），网页版导入这一步
必须在能访问 Google 的网络上按包内 `README.md` 完成，结论回填记录表后再定默认模式。

**实测材料怎么带去别的网络**：`tmp/earth_web_samples.zip`（约 28 KB，含 4 份样本 +
包内 `README.md` 记录表 + `sample.jpg`）；`tmp/` 不入版本库，换机器时用生成脚本现做也行：

```bash
python tools/make_earth_web_samples.py                       # 默认输出 tmp/earth_web_samples/
python tools/make_earth_web_samples.py --out D:/samples      # 指定目录，同时打 zip
python tools/make_earth_web_samples.py --public-image-url https://你的图床/sample.jpg
```

脚本只依赖 Pillow + 标准库，生成的样本**自带编号图**（01/02/03/04），
点开弹窗看编号就知道哪种形态出图；包内 `README.md` 逐步操作与判定口径都写好了，
实测结果回填记录表即可，不用再读本文前半段的调研细节。

---

## 一、结论速览

| 想做的事 | 可行性 | 说明 |
|---|---|---|
| 把照片 GPS 做成地标，导入 earth.google.com/web | ✅ 可行 | 官方支持 KML/KMZ 导入，现有导出器已具备全部要素 |
| 在 Google Earth Web 里显示**拍摄轨迹** | ✅ 可行 | `gx:Track` 属支持范围；本地 KML 模式还支持简单游览 |
| KMZ 里内嵌的缩略图在弹窗里显示 | ❌ 不支持 | 官方论坛明确答复；2026-10 用户实测与本项目的 KMZ 结构完全一致，缩略图不显示 |
| 照片用「本机路径 / localhost / file://」显示 | ❌ 不可能 | 浏览器应用不能读本地文件；HTTPS 页面加载 http://127.0.0.1 会被混合内容与 CORS 拦下；云端导入时 Google 服务端更访问不到用户本机 |
| 改托管成**公开 URL** 后显示 | ✅ 可行 | 官方导入指南对「来自互联网的图片」有明确规格；项目功能里的 +Media 也是粘贴 URL |
| 用 **base64 内嵌**（单文件、无需公网托管） | ⚠️ 待实证 | Google Earth Web 自己导出的项目 KML 就是把图片编码成 Base64 的，但「导入时是否认」必须实测 |

**一句话**：Google Earth Web 能显示的是「有公开可访问地址的图片」，不是「本机文件夹里的图片文件」。
项目现有的 KMZ 导出器（`photonmap/exporters/kml.py`）用的是 KMZ 内嵌 + 相对路径 `<img src="files/xxx.jpg">`，
这套在 **Google Earth Pro 桌面版**完全正常，在**网页版**必然看不到图 —— 这正是需求里最关键的落差。

---

## 二、调研证据

### 官方：支持 KML/KMZ 导入，且有「本地 KML 文件」模式

来源：Google for Developers《将数据导入 Google 地球》 / 《了解 Google 地球中的数据类型》

- 云项目可接受 `.kml` / `.kmz` / GeoJSON / Shapefile.zip / CSV；三种落点：
  **地图项**（可编辑，单次 ≤10,000 项、≤250,000 顶点）、**数据层**（只读，适合超大数据集）、
  **本地 KML 文件**（存在浏览器本地存储，仅本设备可见，不需要登录云端项目）。
- 「本地 KML 文件」模式支持的 KML 要素最多：地标、线/路径、多边形、**图像叠加层（地面叠加层）**、
  简单网络链接、超级叠加层、简单 KML 游览（无音频）。

### 官方：KML Import Guide 的图片规格

来源：Google 帮助中心《Google Earth: KML Import Guide》

- 解压后的 KML/KMZ 最大 **1GB**；单次导入 ≤10,000 要素，项目总计 ≤20,000 要素。
- **「Images: Files from the internet (e.g., icons) are limited to 32MB」** —— 规格只针对来自互联网的图片。
- 图标最大 **128×128**；非图标图片最大 **2048×2048**。
- 每次导入最多 **100 个图标、50 张轮播图（carousel images）、20 个叠加层**。
- 支持的要素：Placemark、GroundOverlay、Folder/Document、Point/LineString/LinearRing/Polygon/MultiGeometry、
  Style/StyleMap（仅 normal）、BalloonStyle、LineStyle/PolyStyle/IconStyle/LabelStyle、Network Links 等。
- 不支持：KML Tours、Screen/photo overlays、3D Models。
- 数据层导入时，**KMZ 内或外部 URL 的自定义图标**会回退成圆形；自定义信息窗口模板不保留。

### 官方论坛：内嵌图片不显示，必须托管

- 《Local images are not displayed in KML/KMZ files》：Product Expert 答复
  「images zipped in a kmz are not supported in Google Earth Web... You will have to host the images
  for them to work across all platforms」，并建议用 Google Drive 直链。
- 2026-10-30《Loss of functionality importing local KMZ files to Web Version》：用户报告
  「缩略图放在 KMZ 内的单独文件夹，Web 版不显示；自定义图标把 style.kml 内容并进主 KML 后能显示，
  但缩略图无论如何都不行」—— 与本项目 `files/` 目录 + `doc.kml` 的结构几乎一模一样，是最直接的证据。
- 《Google Earth not displaying images in Google Drive》：Product Expert 说明
  「Google Earth Pro 是**链接**到图片，Google Earth web 是**编码**（encodes it）」；
  在 Web 项目里用 **+ Media** 粘贴 `https://drive.google.com/uc?id=...` 可以看到照片，
  导出项目为 KML 时图片以 **Base64** 出现在标签里，或变成 `https://earth.usercontent.google.com/hostedimage/` 链接。
  → 这暗示一条「Base64 内嵌、无需公网托管」的潜在路径，但导入侧是否认，官方没有承诺。
- 该帖还给出一条绕道：把 KML 导入 **My Maps**（`https://www.google.com/maps/d/`），图片能显示，
  My Maps 有「在 Google Earth 网页版查看」的入口。

### 第三方实测（Google Earth Blog）

- 网页版**不能访问本地文件**（浏览器安全模型）：KML 里链本地图片的弹窗/叠加层都看不到。
- 压成 KMZ 后，「图像叠加层可用，但地标弹窗的照片不行」。
- 图片上传到公网后，地标弹窗与图像叠加层都正常；**photo overlays 当时不工作**。
- 弹窗图片必须**显式写 width/height**（网页版不会在图片加载后重新调整弹窗尺寸），
  否则第一次打开尺寸不对；也可用 `<div>` 显式样式或 `card` / `panel` / `fullscreen` 弹窗模式。

---

## 三、核心矛盾

```
现在（桌面版，已实现）                        目标（网页版）
─────────────────────────────              ─────────────────────────────
photos.kmz                                 earth.google.com/web
├─ doc.kml  <img src="files/a.jpg">   →    HTTPS 云端页面
└─ files/a.jpg  (zip 内嵌)                 ├─ 浏览器读不到用户本机文件
                                           ├─ 服务端导入时更访问不到
Google Earth Pro 解压 zip、                └─ 服务端/前端会剥离 KMZ 内嵌资源
按相对路径读图 → 弹窗显示照片                  ⇒ 图片必须是「公开 URL」或「被编码进 KML」
```

所以这个需求不是「加一个导出格式」那么简单，而是要在**照片来源**上做一次决策：
是把缩略图托管到公网，还是找到网页版认可的编码方式。

---

## 四、方案对比

### 方案 A（推荐，确定性最高）：新增 `earth_web` 格式，图片指向公开 URL

- 做法：复用 `KmlExporter` 的文档构建，把 `_description()` 的图片引用从相对路径改成
  `<用户给的 URL 前缀>/<文件名>`；补 `BalloonStyle`、显式 `width`/`height`；图标走 `IconStyle`（≤128×128）；
  输出 `.kml`（纯文本，网页版直接导入）+ 可选的缩略图目录。
- CLI：`-f earth_web --image-base-url https://xxx/photos/`
- 优点：官方规格明确支持；改动小；不上传任何文件（由用户自己决定托管方式）。
- 代价：使用者要自己有图床 / Google Drive 直链；受「每次导入最多 50 张轮播图」限制，
  照片多时要分批或只挑代表图。
- 隐私：照片要公开可访问 —— 必须在文档与 CLI 提示里讲清楚。

### 方案 B（最贴合「本地」语义，但需实证）：Base64 / data URI 内嵌

- 做法：`_description()` 里写 `<img src="data:image/jpeg;base64,....">`，把缩略图编码进 KML，
  仍然是单文件、完全离线、照片不出本机。
- 依据：Google Earth Web 自己导出的项目 KML 就用 Base64 承载图片，说明它的解析链路认这个形态。
- 风险：导入时是否把 `data:` URI 当图片渲染**未经证实**；可能被 HTML 白名单剥离，也可能受
  「单文件 32MB / 50 张轮播图」限制；100 张 30KB 缩略图 ≈ 4MB KML，体积可接受但解析性能未知。
- 结论：**作为 Phase 0 的头号实验项**。若通过，它比方案 A 更好（无需托管、无隐私外泄）。

### 方案 C（半自动托管）：上传到 Google Drive / 图床后生成 KML

- 做法：加 `--upload-to-drive` 之类的桥接，拿直链再生成方案 A 的 KML。
- 代价：引入 OAuth / 第三方依赖 / 令牌管理，与项目「纯 Python、无数据库、无密钥落盘」的取向冲突，
  还会碰到本项目已经在刻意规避的凭据存储问题。**不建议在第一期做。**

### 方案 D（偏离需求，但完全可控）：不走 Google Earth Web

- 用现有 `serve` + 一个 3D 地球前端（Cesium/Leaflet 球面上贴照片），本地文件随取随用。
- 优点：真正做到「本地文件夹照片」；缺点：不是用户指定的 earth.google.com/web。
- 定位：备选，仅当 A/B 都被实证否掉时再提。

---

## 五、推荐实行路径（分阶段）

### Phase 0：实证（决定后续所有实现，先做这一步）

依次导入 4 份最小样本，点开地标看弹窗是否出图：
1. `01_kmz_local_files.kmz` — KMZ 内嵌 + 相对路径 `files/sample.jpg`（预期不显示）
2. `02_public_url.kml` — 公开 URL（对照组，预期显示）
3. `03_base64.kml` — `data:image/jpeg;base64,...`（关键实验项）
4. `04_ground_overlay.kmz` — 同一张内嵌图改挂 `GroundOverlay`（验证 2017 年博客说的兜底形态）

样本由 `python tools/make_earth_web_samples.py` 生成，包内 `README.md` 有逐步操作与记录表；
`tests/test_earth_web_samples.py` 先在离线侧钉住「四份只有 src 不同」，避免样本本身造错
导致误判。同时记录：是否需要登录 Google 账号；「本地 KML 文件」模式与「项目导入」模式
表现是否不同。**据此确定 `earth_web` 导出器的默认图片模式**。

### Phase 1：实现导出器（低风险、独立）

| 文件 | 改动 |
|---|---|
| `photonmap/exporters/earth_web.py`（新） | `EarthWebExporter`，复用 `kml.py` 的 `_build_document` / `_build_route` / `_ordered_by_time`；按 `--image-mode={url,base64,none}` 改写图片引用；补 `BalloonStyle` 与显式尺寸 |
| `photonmap/exporters/__init__.py` | 注册导出器 |
| `photonmap/cli.py` | `FORMATS`（第 27 行）加 `earth_web`；`_build_exporters`（第 121 行）加分支；`p_export` 加 `--image-base-url` / `--image-mode`，并在无 URL 时给出明确提示 |
| `photonmap/interactive.py` | 第 235 行的格式列表加 `earth_web` |
| `tests/test_earth_web.py`（新） | 断言图片引用形态、尺寸属性、无 URL 时的降级行为、与既有 KML 要素（分组/轨迹）不冲突 |
| `tests/test_exporters.py` | 若需要，补一条格式注册的参数化用例 |

保持现有 `kml` 格式**完全不变**（桌面版用户不受影响），新增格式是纯增量。

### Phase 2：文档与验收

- `docs/使用说明书.md` 加「在 Google Earth 网页版查看照片」小节：
  导出 → 打开 earth.google.com/web → 新建/导入 → 选择本地 KML 文件 → 点地标看弹窗；
  明确写出「图片需公开 URL（或按实证结果说明 Base64 模式）」与 50 张轮播图上限。
- `README.md` 格式清单加 `earth_web`。
- 验收：pytest 全量 + JS 测试 + `check_templates.py --check-head`；
  人工用 Phase 0 的浏览器流程再走一遍真实导入。

### Phase 3（可选，视 Phase 0 结果与用户反馈）

- 批量切分（超过 50 张图时按文件夹/日期拆成多个 KML）。
- 视频：网页版不播本地视频，只能放**封面帧缩略图 + 说明文字**（复用项目已有的视频取封面逻辑），
  或链接到公开视频 URL。
- `GroundOverlay` 形态：把照片按拍摄方位贴到地面上（如果实证支持内嵌图片）。

---

## 六、验收标准

1. `-f earth_web` 产出的文件能被 earth.google.com/web 导入且不报错。
2. 地标数量、坐标、日期分组、拍摄轨迹与现有 KML 一致。
3. 点开地标弹窗能看到对应照片（按 Phase 0 选定的图片模式）。
4. 现有 `kml` / `geojson` / 各 HTML 导出器行为不变，全部测试通过。
5. 文档写清限制与操作步骤，不给使用者「本地照片自动上云」的错误预期。

## 七、主要风险

- **Phase 0 可能否掉 Base64**：那「完全本地、不托管」就不成立，必须让使用者接受图片公开托管，
  或退到方案 D。这是需要用户拍板的产品决策，不是纯技术问题。
- 网页版 KML 支持随 Google 版本演进（历史上多次变化），方案要写成「可配置图片模式」而非写死一种。
- 50 张轮播图 / 100 图标 / 20 叠加层的上限会让大相册无法一次性展示，需要分批策略。
- 公开托管涉及照片隐私，必须在 CLI 与文档显著提示。
