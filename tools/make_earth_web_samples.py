# -*- mode: python ; coding: utf-8 -*-
"""生成 Google Earth 网页版 Phase 0 的四份对照样本。

目的：实测「地标弹窗里的图片到底哪种形态能被 earth.google.com/web 渲染」。
四份样本**只改图片引用形态**，其余（坐标结构、description 结构、显式宽高、
BalloonStyle 白底、文件名前缀）完全一致，导入后出现的差异只能归因于图片形态。

    01_kmz_local_files.kmz   KMZ 内嵌 files/sample.jpg + 相对路径 <img>
    02_public_url.kml        公网图片 URL（对照组，预期能显示）
    03_base64.kml            data:image/jpeg;base64,...（关键实验项）
    04_ground_overlay.kmz    同一张内嵌图改挂 GroundOverlay（弹窗 + 地面叠加层同时给）

生成物默认落在仓库 ``tmp/earth_web_samples/``，同时打一份 zip 方便拷到别的机器。
脚本只依赖 Pillow（项目已有）+ 标准库，不联网、不登录、不改仓库里任何正式资源。

用法：
    python tools/make_earth_web_samples.py
    python tools/make_earth_web_samples.py --public-image-url https://your.cdn/photos/sample.jpg
"""

from __future__ import annotations

import argparse
import base64
import io
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from PIL import Image, ImageDraw, ImageFont

KML_NS = "http://www.opengis.net/kml/2.2"
# 不注册的话 ElementTree 会写 ns0: 前缀，虽然合法但跟项目正式导出物不一致
ET.register_namespace("", KML_NS)
IMAGE_WIDTH = 480
IMAGE_HEIGHT = 360

# 四个地标挨得很近，一次导入能在同一视野里逐个点开；名字带编号便于记录。
SAMPLES = (
    ("01_kmz_local_files", 31.2304, 121.4737, "KMZ 内嵌 / 相对路径"),
    ("02_public_url", 31.2310, 121.4750, "公网 URL"),
    ("03_base64", 31.2298, 121.4760, "Base64 内嵌"),
    ("04_ground_overlay", 31.2300, 121.4720, "GroundOverlay"),
)
# 默认给一个国内可直接访问的图片直链，保证「公网 URL」这一组有确定结果。
# 要测自己图床上的照片，用 --public-image-url 换成托管后的 sample.jpg 地址。
DEFAULT_PUBLIC_URL = "https://www.baidu.com/img/flexible/logo/pc/result.png"


def _tag(name: str) -> str:
    return f"{{{KML_NS}}}{name}"


def make_sample_image(index: int) -> bytes:
    """画一张带大号编号的 JPEG，弹窗里一眼能认出是哪份样本出图了。"""
    colors = ((24, 92, 168), (176, 48, 48), (40, 132, 72), (150, 96, 32))
    img = Image.new("RGB", (IMAGE_WIDTH, IMAGE_HEIGHT), colors[index - 1])
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("arial.ttf", 200)
        small = ImageFont.truetype("arial.ttf", 20)
    except OSError:  # 非 Windows 或没装 Arial
        font = ImageFont.load_default()
        small = ImageFont.load_default()
    draw.text((150, 60), str(index), fill=(255, 255, 255), font=font)
    draw.text((24, 310), f"PHOTONMAP SAMPLE {index}", fill=(255, 255, 255), font=small)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _img_tag(src: str, index: int, label: str) -> str:
    """所有样本共用的 HTML：只有 src 不同。"""
    # alt 里不带编号：四份样本除了 src 之外连 HTML 属性都要逐字一致
    return (
        f'<img src="{src}" width="{IMAGE_WIDTH}" height="{IMAGE_HEIGHT}" '
        f'alt="PhotonMap sample" />'
        f"<br/>样本 {index}：{label}"
        f"<br/>弹出这张编号图 = 该形态可用；空白/破图 = 不可用"
        f"<br/>坐标：见地标位置 (WGS-84)"
    )


def build_kml(src: str, index: int, label: str, lat: float, lon: float) -> bytes:
    """一份最小但要素齐全的 KML：Style + 一个 Placemark。"""
    root = ET.Element(_tag("kml"))
    doc = ET.SubElement(root, _tag("Document"))
    ET.SubElement(doc, _tag("name")).text = f"PhotonMap 样本 {index}"

    style = ET.SubElement(doc, _tag("Style"), {"id": "photo-style"})
    balloon = ET.SubElement(style, _tag("BalloonStyle"))
    ET.SubElement(balloon, _tag("bgColor")).text = "ffffffff"
    ET.SubElement(balloon, _tag("textColor")).text = "ff000000"
    ET.SubElement(balloon, _tag("text")).text = "$[description]"

    placemark = ET.SubElement(doc, _tag("Placemark"))
    ET.SubElement(placemark, _tag("name")).text = f"{index} {label}"
    ET.SubElement(placemark, _tag("styleUrl")).text = "#photo-style"
    ET.SubElement(placemark, _tag("description")).text = _img_tag(src, index, label)
    point = ET.SubElement(placemark, _tag("Point"))
    ET.SubElement(point, _tag("coordinates")).text = f"{lon:.6f},{lat:.6f},0"
    return _kml_bytes(root)


def build_ground_overlay_kml(index: int, lat: float, lon: float) -> bytes:
    """内嵌图同时挂到弹窗和 GroundOverlay，看同一个 zip 里两种要素的差别。"""
    root = ET.Element(_tag("kml"))
    doc = ET.SubElement(root, _tag("Document"))
    ET.SubElement(doc, _tag("name")).text = f"PhotonMap 样本 {index}"

    style = ET.SubElement(doc, _tag("Style"), {"id": "photo-style"})
    balloon = ET.SubElement(style, _tag("BalloonStyle"))
    ET.SubElement(balloon, _tag("bgColor")).text = "ffffffff"
    ET.SubElement(balloon, _tag("textColor")).text = "ff000000"
    ET.SubElement(balloon, _tag("text")).text = "$[description]"

    placemark = ET.SubElement(doc, _tag("Placemark"))
    ET.SubElement(placemark, _tag("name")).text = f"{index} GroundOverlay / 弹窗对照组"
    ET.SubElement(placemark, _tag("styleUrl")).text = "#photo-style"
    ET.SubElement(placemark, _tag("description")).text = _img_tag(
        "files/sample.jpg", index, "KMZ 内嵌 / 相对路径"
    )
    point = ET.SubElement(placemark, _tag("Point"))
    ET.SubElement(point, _tag("coordinates")).text = f"{lon:.6f},{lat:.6f},0"

    overlay = ET.SubElement(doc, _tag("GroundOverlay"))
    ET.SubElement(overlay, _tag("name")).text = f"{index} 地面叠加层（内嵌图）"
    icon = ET.SubElement(overlay, _tag("Icon"))
    ET.SubElement(icon, _tag("href")).text = "files/sample.jpg"
    box = ET.SubElement(overlay, _tag("LatLonBox"))
    ET.SubElement(box, _tag("north")).text = f"{lat + 0.002:.6f}"
    ET.SubElement(box, _tag("south")).text = f"{lat - 0.002:.6f}"
    ET.SubElement(box, _tag("east")).text = f"{lon + 0.002:.6f}"
    ET.SubElement(box, _tag("west")).text = f"{lon - 0.002:.6f}"
    return _kml_bytes(root)


def _kml_bytes(root: ET.Element) -> bytes:
    ET.indent(root, space="  ")
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(
        root, encoding="utf-8"
    )


def write_kmz(path: Path, kml: bytes, image: bytes) -> None:
    """KMZ = 一个 zip，主文档叫 doc.kml，图片放在 files/ 下。"""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("doc.kml", kml)
        archive.writestr("files/sample.jpg", image)


README = """# Google Earth 网页版 · 四样本实测包

> 由 `tools/make_earth_web_samples.py` 生成。用途：验证 **地标弹窗里的图片**
> 在 <https://earth.google.com/web/> 导入后，哪种引用形态真能渲染出来。

## 为什么是这四份

四份样本**只改图片引用形态**：坐标结构、`description` 结构、显式
`width="480" height="360"`、白底 `BalloonStyle`、编号图都完全一样。
所以导入后出现的差异只能归因于图片形态，不会被别的因素带偏。

| 文件 | 图片形态 | 依据 / 预期 |
|---|---|---|
| `01_kmz_local_files.kmz` | KMZ 内嵌 `files/sample.jpg`，`<img src="files/sample.jpg">` | 官方论坛明确说网页版不支持内嵌本地图片；**预期不显示**。项目现有 `kml` 格式就是这种，用来确认「为什么直接导入现有导出物没图」 |
| `02_public_url.kml` | `<img src="公网图片直链">` | 官方 KML Import Guide 的图片规格只针对「来自互联网的图片」；**预期显示**。这是对照组，用来证明导入流程本身没问题 |
| `03_base64.kml` | `<img src="data:image/jpeg;base64,...">` | Google Earth Web 自己导出的项目 KML 用 Base64 承载图片，但**导入时认不认没有官方承诺**。关键实验项 |
| `04_ground_overlay.kmz` | 同一张内嵌图，一份挂地标弹窗、一份挂 `GroundOverlay` | 第三方博客说「压成 KMZ 后图像叠加层可用、但地标弹窗不行」；用来验证这条绕道是否还成立，并和 01 对照 |

`sample.jpg` 也在包里：把它传到自己的图床 / 对象存储，把直链填进
`--public-image-url` 重新生成，就能测「自己的照片」而不是示例图。

> 02 默认用的是国内可达的示例 PNG（生成机上验证过 200 / `image/png`）。
> 换到 Google 网络后若这张图被挡，务必换一个确定能在该网络打开的公网 JPG 直链
> （例如 Wikimedia Commons 的图片，或你自己图床上的 `sample.jpg`）再重新生成 ——
> 02 是对照组，它不出图的话这一轮结果整体作废。

## 实测步骤

1. 打开 <https://earth.google.com/web/>（需要能访问 Google 的网络；本机代理不转发
   Google 域名，`earth.google.com` 返回 000，所以这一步要在别的网络环境做）。
2. 建议先用**本地 KML 文件**模式：左侧菜单 → 项目/「本地 KML 文件」→ 导入，
   选下面的文件。这个模式不需要登录云端项目，支持的 KML 要素最多。
3. 按 01 → 02 → 03 → 04 顺序逐个导入，**一次只导一份**，避免互相干扰。
   `.kml` 和 `.kmz` 都能选；导入没报错 ≠ 图片显示，必须点开地标看弹窗。
4. 点开每个地标，看弹窗里有没有那张带大号编号的图；04 还要看地面上有没有出现贴图。
5. 如果项目导入模式（云端项目）结果不同，把两种模式各记一遍。

## 记录表（实测后填）

| 样本 | 导入是否报错 | 弹窗出图 | 地面叠加层出图 | 备注（登录态、模式、控制台报错） |
|---|---|---|---|---|
| 01 KMZ 内嵌 | | | — | |
| 02 公网 URL | | | — | |
| 03 Base64 | | | — | |
| 04 GroundOverlay | | | | |

判定口径：**出图 = 看到对应编号的清晰图片**；空白弹窗、破图图标、
只有文字都算「不出图」。02 若也不出图，说明导入流程或网络有问题，
这一轮结果整体作废，别拿它否掉 03。

## 结论怎么用

- 03 出图 → 把 `earth_web` 导出器的默认 `image_mode` 从 `url` 改成 `base64`，
  用户不用托管照片就能在网页版看到图（隐私最好）。
- 03 不出图、02 出图 → 维持 `url` 默认，文档与 CLI 继续明确要求公网直链。
- 04 叠加层出图 → 可以加一个 `--image-mode overlay` 作为「不托管图片」的兜底形态，
  但它是把照片贴在地面上，不是弹窗看照片，体验不同。

## 重新生成

```bash
python tools/make_earth_web_samples.py
python tools/make_earth_web_samples.py --public-image-url https://your.cdn/photos/sample.jpg
python tools/make_earth_web_samples.py --out /path/to/output
```
"""


def generate(out_dir: Path, public_url: str = DEFAULT_PUBLIC_URL) -> list[Path]:
    """生成四份样本 + sample.jpg + README.md，返回样本文件列表。"""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "README.md").write_text(README, encoding="utf-8")

    produced: list[Path] = []
    for index, (stem, lat, lon, label) in enumerate(SAMPLES, 1):
        image = make_sample_image(index)
        if index == 1:
            path = out_dir / f"{stem}.kmz"
            write_kmz(path, build_kml("files/sample.jpg", index, label, lat, lon), image)
        elif index == 2:
            path = out_dir / f"{stem}.kml"
            path.write_bytes(build_kml(public_url, index, label, lat, lon))
        elif index == 3:
            src = "data:image/jpeg;base64," + base64.b64encode(image).decode("ascii")
            path = out_dir / f"{stem}.kml"
            path.write_bytes(build_kml(src, index, label, lat, lon))
        else:
            path = out_dir / f"{stem}.kmz"
            write_kmz(path, build_ground_overlay_kml(index, lat, lon), image)
            (out_dir / "sample.jpg").write_bytes(image)
        produced.append(path)
    return produced


def pack_zip(out_dir: Path) -> Path:
    """把整个样本目录打成一个 zip，方便拷到能访问 Google 的机器。"""
    zip_path = out_dir.parent / f"{out_dir.name}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(out_dir.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(out_dir.parent))
    return zip_path


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=root / "tmp" / "earth_web_samples")
    parser.add_argument("--public-image-url", default=DEFAULT_PUBLIC_URL)
    args = parser.parse_args()

    out_dir = Path(args.out)
    paths = generate(out_dir, args.public_image_url)
    zip_path = pack_zip(out_dir)
    print(f"样本目录：{out_dir}")
    for path in paths:
        print(f"  {path.name:<32} {path.stat().st_size:>8} B")
    print(f"打包：{zip_path}")
    print("本机若访问不了 earth.google.com，请把 zip 拷到能访问 Google 的机器按 README 实测。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
