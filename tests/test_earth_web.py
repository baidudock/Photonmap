# -*- coding: utf-8 -*-
"""earth_web 导出格式：给 Google Earth 网页版（earth.google.com/web）导入用。

**回归点**：网页版不解压 KMZ、也读不到本机文件，图片必须是公开 URL 或内嵌 data URI。
早先把 `kml` 格式的 KMZ（`files/` + 相对路径）直接丢给网页版，弹窗里一张图都没有；
这些用例把「图片引用形态」钉住，避免以后有人顺手把它改回相对路径。
"""

from __future__ import annotations

import base64
import re
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from photonmap.cli import FORMATS, main
from photonmap.exif_reader import read_photo
from photonmap.exporters import EarthWebExporter, KmlExporter
from photonmap.exporters.earth_web import IMAGE_HEIGHT, IMAGE_WIDTH
from photonmap.exporters.kml import KML_NS, GX_NS


def _photos(photo_dir: Path):
    return [p for p in (read_photo(f) for f in sorted(photo_dir.glob("*.jpg"))) if p]


def _export(photo_dir: Path, out: Path, **options) -> tuple[Path, ET.Element]:
    path = EarthWebExporter(**options).export(_photos(photo_dir), out)
    return path, ET.fromstring(path.read_text(encoding="utf-8"))


def _descriptions(root: ET.Element) -> list[str]:
    return [
        node.text or ""
        for node in root.iter(f"{{{KML_NS}}}description")
    ]


def _img_srcs(root: ET.Element) -> list[str]:
    return [
        match.group(1)
        for text in _descriptions(root)
        for match in re.finditer(r'<img src="([^"]+)"', text)
    ]


# --------------------------------------------------------------------- url
def test_url_mode_points_at_public_url(photo_dir, tmp_path):
    """url 模式：地址是「前缀 + 缩略图文件名」，不是本机相对路径。"""
    out = tmp_path / "out"
    path, root = _export(
        photo_dir, out, image_mode="url", image_base_url="https://cdn.example.com/trip"
    )

    srcs = _img_srcs(root)
    assert len(srcs) == 3
    assert all(s.startswith("https://cdn.example.com/trip/") for s in srcs)
    assert all(s.endswith(".jpg") for s in srcs)
    # 前缀末尾的斜杠由导出器统一，不会拼出 https://host//file 这种
    assert not any(s[8:].count("//") for s in srcs)
    # 落地页能照着文件名上传，所以缩略图必须真的写出来
    assert sorted(p.name for p in (out / "files").glob("*.jpg")) == sorted(
        s.rsplit("/", 1)[-1] for s in srcs
    )


def test_url_mode_gives_explicit_image_size(photo_dir, tmp_path):
    """网页版不会在图片加载后重排弹窗，宽高必须写死。"""
    _, root = _export(
        photo_dir, tmp_path / "out", image_mode="url", image_base_url="https://a.example.com/p/"
    )
    html = _descriptions(root)[0]
    assert f'width="{IMAGE_WIDTH}"' in html
    assert f'height="{IMAGE_HEIGHT}"' in html


def test_url_mode_requires_base_url(photo_dir, tmp_path):
    with pytest.raises(ValueError) as excinfo:
        EarthWebExporter(image_mode="url")
    assert "image_base_url" in str(excinfo.value)


def test_url_mode_rejects_local_path(photo_dir, tmp_path):
    """本机路径填进来必须当场挡掉：网页版读不到，导出的东西会静默没图。"""
    with pytest.raises(ValueError):
        EarthWebExporter(image_mode="url", image_base_url=r"C:\photos\files")


# ------------------------------------------------------------------ base64
def test_base64_mode_embeds_thumbnail(photo_dir, tmp_path):
    """base64 模式：单文件、照片不出本机，KML 里不能再出现 files/ 相对路径。"""
    out = tmp_path / "out"
    path, root = _export(photo_dir, out, image_mode="base64")

    srcs = _img_srcs(root)
    assert len(srcs) == 3
    for src in srcs:
        assert src.startswith("data:image/jpeg;base64,")
        raw = base64.b64decode(src.split(",", 1)[1])
        assert raw.startswith(b"\xff\xd8")  # JPEG SOI

    # 注意 description 里的 HTML 在文件里是 XML 转义过的（&lt;img ...&gt;），
    # 所以要按 XML 解析回来再断言，别直接 grep 原始文本
    text = path.read_text(encoding="utf-8")
    assert "data:image/jpeg;base64," in text


def test_base64_kml_is_single_file(photo_dir, tmp_path):
    """base64 模式只产出 .kml，不该顺手塞一个 kmz 或让人以为还得带目录。"""
    out = tmp_path / "out"
    EarthWebExporter(image_mode="base64").export(_photos(photo_dir), out)
    assert [p.suffix for p in out.iterdir() if p.is_file()] == [".kml"]


# -------------------------------------------------------------------- none
def test_none_mode_keeps_points_without_images(photo_dir, tmp_path):
    out = tmp_path / "out"
    _, root = _export(photo_dir, out, image_mode="none")

    assert _img_srcs(root) == []
    points = list(root.iter(f"{{{KML_NS}}}Point"))
    assert len(points) == 3
    # 不生成缩略图：这个模式就是为了「只要点位」的轻量导出
    assert not (out / "files").exists()


# ------------------------------------------------------------ 结构与一致性
def test_groups_by_date_and_draws_route(photo_dir, tmp_path):
    _, root = _export(photo_dir, tmp_path / "out", image_mode="none")
    names = [
        folder.find(f"{{{KML_NS}}}name").text
        for folder in root.iter(f"{{{KML_NS}}}Folder")
    ]
    assert "2024-05-01" in names and "2024-05-02" in names
    assert list(root.iter(f"{{{GX_NS}}}Track"))


def test_coordinates_match_kml_exporter(photo_dir, tmp_path):
    """点位与轨迹必须和桌面版 KML 完全一致，两个格式不能各说各话。"""
    photos = _photos(photo_dir)
    _, web_root = _export(photo_dir, tmp_path / "web", image_mode="none")
    KmlExporter().export_kml_only(photos, tmp_path / "kml")
    desktop_root = ET.fromstring(
        (tmp_path / "kml" / "photos.kml").read_text(encoding="utf-8")
    )

    def coords(root: ET.Element) -> list[str]:
        return [n.text for n in root.iter(f"{{{KML_NS}}}coordinates")]

    assert coords(web_root) == coords(desktop_root)


def test_no_group_by_date_flattens_folders(photo_dir, tmp_path):
    _, root = _export(
        photo_dir, tmp_path / "out", image_mode="none", group_by_date=False
    )
    assert not list(root.iter(f"{{{KML_NS}}}Folder"))
    # 3 个照片点位 + 2 个轨迹地标（gx:Track 与兜底 LineString）
    assert len(list(root.iter(f"{{{KML_NS}}}Placemark"))) == 5


def test_balloon_style_present(photo_dir, tmp_path):
    """白底弹窗：不挂 BalloonStyle 时照片弹窗压在卫星图上根本看不清。"""
    _, root = _export(
        photo_dir, tmp_path / "out", image_mode="url", image_base_url="https://a.example.com/p/"
    )
    balloon = list(root.iter(f"{{{KML_NS}}}BalloonStyle"))
    assert balloon and balloon[0].find(f"{{{KML_NS}}}bgColor").text == "ffffffff"
    style_urls = [n.text for n in root.iter(f"{{{KML_NS}}}styleUrl")]
    assert style_urls and all(u == "#photo-style" for u in style_urls)


# --------------------------------------------------------------------- CLI
def test_earth_web_is_a_registered_format():
    assert "earth_web" in FORMATS


def test_cli_missing_base_url_exits_with_message(photo_dir, tmp_path, capsys):
    """默认 url 模式但没给地址：给一句人话 + 退出码 2，不要 traceback。"""
    code = main(["export", str(photo_dir), "-o", str(tmp_path / "out"), "-f", "earth_web"])
    captured = capsys.readouterr()
    assert code == 2
    assert "image_base_url" in captured.err
    assert "Traceback" not in captured.err


def test_cli_earth_web_with_base_url(photo_dir, tmp_path, capsys):
    out = tmp_path / "out"
    code = main(
        [
            "export",
            str(photo_dir),
            "-o",
            str(out),
            "-f",
            "earth_web",
            "--image-base-url",
            "https://cdn.example.com/p/",
            # 这个用例只验 KML 内容，别让它真去探一个不存在的域名
            "--skip-image-url-check",
        ]
    )
    assert code == 0
    text = (out / "earth_web.kml").read_text(encoding="utf-8")
    assert "https://cdn.example.com/p/" in text
    # 提醒使用者还得把 files/ 传上去，否则导入后是空白弹窗
    assert "files" in capsys.readouterr().out


def test_cli_kml_format_unchanged(photo_dir, tmp_path):
    """桌面版 KML 不能被这次改动带跑：仍然是 KMZ + 相对路径。"""
    out = tmp_path / "out"
    assert main(["export", str(photo_dir), "-o", str(out), "-f", "kml"]) == 0
    root = ET.fromstring((out / "photos.kml").read_text(encoding="utf-8"))
    assert all(src.startswith("files/") for src in _img_srcs(root))
    assert (out / "photos.kmz").exists()
