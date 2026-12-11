"""导出给 Google Earth 网页版（earth.google.com/web）导入的 KML。

跟 :mod:`photonmap.exporters.kml` 的差别只有一处：**图片怎么给**。

- 桌面版 Google Earth Pro 会解开 KMZ 里的 ``files/``，按相对路径读图，所以
  ``kml`` 格式用 ``<img src="files/0001_a.jpg">`` 就够。
- 网页版（earth.google.com/web）是纯浏览器应用：不解压 KMZ、也读不到用户本机文件，
  KMZ 内嵌图片在弹窗里不显示。官方 KML Import Guide 的图片规格只针对
  「来自互联网的图片」，要求给**公开可访问的地址**。

因此这里另开一个格式，把图片引用形态做成可选项，而不是改动 ``kml`` 格式
（桌面版用户不该被牵连）：

- ``url``（默认）：``<img src="{image_base_url}/{文件名}">``。照片必须能被公网访问，
  导出目录里的 ``files/`` 就是需要上传的那批缩略图。
- ``base64``：把缩略图编码进 ``data:image/jpeg;base64,...``，单文件、照片不出本机。
  Google Earth 网页版**是否认这种形态未经实证**，属于可用性待验证的选项。
- ``none``：只出点位与轨迹，不带图片。

另外补了两条网页版特有的要求：

- 弹窗图片必须**显式写 width/height** —— 网页版不会在图片加载完后重排弹窗，
  不给尺寸第一次打开就是错的；
- 统一挂 ``BalloonStyle``（白底黑字），否则照片弹窗的背景是半透明的，看不清。
"""

from __future__ import annotations

import base64
import html
import logging
from collections import defaultdict
from pathlib import Path
from urllib.parse import quote
from xml.etree import ElementTree as ET

from ..models import PhotoRecord
from ..thumbnail import ensure_thumbnails
from .base import BaseExporter
from .kml import _build_route, _coordinates, _tag

log = logging.getLogger(__name__)

IMAGE_MODES = ("url", "base64", "none")
# 网页版弹窗里不给尺寸就不重排（见模块注释），这两个值同时用作 img 的宽高
IMAGE_WIDTH = 480
IMAGE_HEIGHT = 360
# 「每次导入最多 50 张轮播图」是官方帮助里的上限，超了只提醒、不拦截：
# 上限的具体口径随版本变过，硬失败会让大相册完全用不了。
CAROUSEL_HINT = 50


class EarthWebExporter(BaseExporter):
    """生成能被 earth.google.com/web 导入的 .kml。"""

    name = "earth_web"
    extension = ".kml"

    def __init__(
        self,
        image_mode: str = "url",
        image_base_url: str | None = None,
        group_by_date: bool = True,
        with_route: bool = True,
        **options,
    ):
        super().__init__(
            image_mode=image_mode,
            image_base_url=image_base_url,
            group_by_date=group_by_date,
            with_route=with_route,
            **options,
        )
        if image_mode not in IMAGE_MODES:
            raise ValueError(
                f"未知的图片模式 {image_mode!r}，可选：{'、'.join(IMAGE_MODES)}"
            )
        if image_mode == "url":
            base = (image_base_url or "").strip()
            if not base:
                raise ValueError(
                    "url 模式需要 image_base_url：Google Earth 网页版只认公网可访问的图片地址。"
                    "不想公开照片时改用 base64 模式，或 none 只出点位。"
                )
            if not base.lower().startswith(("http://", "https://")):
                raise ValueError(f"image_base_url 必须是 http(s) 地址，收到 {image_base_url!r}")
            base = base.rstrip("/") + "/"
        else:
            base = None

        self.image_mode = image_mode
        self.image_base_url = base
        self.group_by_date = group_by_date
        self.with_route = with_route

    # ------------------------------------------------------------------ 图片
    def _image_src(self, photo: PhotoRecord) -> str | None:
        """按图片模式给出 ``<img src>`` 的值；none 模式或没有缩略图时返回 None。"""
        if self.image_mode == "none" or not photo.thumbnail:
            return None
        if self.image_mode == "url":
            return self.image_base_url + quote(Path(photo.thumbnail).name)
        data = Path(photo.thumbnail).read_bytes()
        return "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")

    def _description(self, photo: PhotoRecord) -> str:
        # 这里返回的是 HTML 字符串，由 ElementTree 当普通文本写出去时做 XML 转义
        # （XML 解析回来正好是原样的 HTML，见 kml._description 的说明）。
        # 所以只有「HTML 属性里的引号」需要预先转义，其余的 & < > 交给 XML 那一层，
        # 预先转一遍反而会变成 &amp;amp; 这类双重转义。
        parts = []
        src = self._image_src(photo)
        if src:
            parts.append(
                f'<img src="{src}"'
                f' width="{IMAGE_WIDTH}" height="{IMAGE_HEIGHT}"'
                f' alt="{html.escape(photo.name, quote=True)}" />'
            )
        if photo.kind == "video":
            # 网页版不播本地视频，只能给封面帧 + 一句说明
            parts.append("视频封面（网页版不支持播放本地视频）")
        meta = [f"文件：{photo.name}"]
        if photo.taken_at:
            meta.append(f"拍摄时间：{photo.taken_at:%Y-%m-%d %H:%M:%S}")
        if photo.altitude is not None:
            meta.append(f"海拔：{photo.altitude:.1f} m")
        meta.append(f"坐标：{photo.lat:.6f}, {photo.lon:.6f} (WGS-84)")
        parts.append("<br/>".join(html.escape(line) for line in meta))
        return "<br/>".join(parts)

    # ------------------------------------------------------------------ 文档
    def _build_document(self, photos: list[PhotoRecord]) -> ET.Element:
        doc = ET.Element(_tag("Document"))
        ET.SubElement(doc, _tag("name")).text = "照片位置"

        style = ET.SubElement(doc, _tag("Style"), {"id": "photo-style"})
        # 白底黑字：照片弹窗默认背景是半透明的，压在卫星图上字看不清
        balloon = ET.SubElement(style, _tag("BalloonStyle"))
        ET.SubElement(balloon, _tag("bgColor")).text = "ffffffff"
        ET.SubElement(balloon, _tag("textColor")).text = "ff000000"
        ET.SubElement(balloon, _tag("text")).text = "$[description]"
        icon = ET.SubElement(style, _tag("IconStyle"))
        ET.SubElement(icon, _tag("scale")).text = "0.8"

        if self.group_by_date:
            groups: dict[str, list[PhotoRecord]] = defaultdict(list)
            for photo in photos:
                key = photo.taken_at.strftime("%Y-%m-%d") if photo.taken_at else "未知日期"
                groups[key].append(photo)
            containers = [
                (doc, key, groups[key]) for key in sorted(groups)
            ]
        else:
            containers = [(doc, None, photos)]

        for parent, key, items in containers:
            target = parent
            if key is not None:
                folder = ET.SubElement(parent, _tag("Folder"))
                ET.SubElement(folder, _tag("name")).text = key
                target = folder
            for photo in items:
                placemark = ET.SubElement(target, _tag("Placemark"))
                ET.SubElement(placemark, _tag("name")).text = photo.title
                ET.SubElement(placemark, _tag("styleUrl")).text = "#photo-style"
                ET.SubElement(placemark, _tag("description")).text = self._description(photo)
                point = ET.SubElement(placemark, _tag("Point"))
                ET.SubElement(point, _tag("coordinates")).text = _coordinates(
                    photo.lat, photo.lon, photo.altitude
                )

        if self.with_route and len(photos) > 1:
            _build_route(doc, photos)
        return doc

    # ------------------------------------------------------------------ 导出
    def export(self, photos: list[PhotoRecord], output_dir: Path) -> Path:
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)

        if self.image_mode == "none":
            prepared = list(photos)
        else:
            # 缩略图落在 files/：url 模式下这就是要上传给图床的那批文件
            prepared = ensure_thumbnails(photos, output_dir / "files")
            if len(prepared) > CAROUSEL_HINT:
                log.warning(
                    "本次带 %d 张图片，超过 Google Earth 帮助里提到的 %d 张上限，"
                    "导入后可能只显示其中一部分；必要时按日期或文件夹分批导出",
                    len(prepared),
                    CAROUSEL_HINT,
                )

        root = ET.Element(_tag("kml"))
        root.append(self._build_document(prepared))
        ET.indent(root, space="  ")
        path = output_dir / f"{self.name}.kml"
        ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)
        return path
