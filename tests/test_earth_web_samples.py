# -*- coding: utf-8 -*-
"""Phase 0 四份对照样本的离线校验。

本机连不上 earth.google.com，网页版实测做不了；能在这儿钉住的是：
四份样本确实只有「图片引用形态」不同，结构、坐标、宽高、白底弹窗都一致，
KMZ 里的图能解压、Base64 能解回 JPEG。这样拿到能访问 Google 的机器上导入时，
出现差异就只能归因于图片形态，不会是样本本身没造对。

用例直接 import tools/ 下的真实生成脚本，不复制逻辑。
"""

from __future__ import annotations

import base64
import importlib.util
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "make_earth_web_samples.py"
KML_NS = "http://www.opengis.net/kml/2.2"


@pytest.fixture(scope="module")
def samples_mod():
    spec = importlib.util.spec_from_file_location("make_earth_web_samples", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def generated(samples_mod, tmp_path):
    out = tmp_path / "samples"
    return out, samples_mod.generate(out)


def _tag(name: str) -> str:
    return f"{{{KML_NS}}}{name}"


def _kml_of(path: Path) -> ET.Element:
    if path.suffix == ".kmz":
        with zipfile.ZipFile(path) as archive:
            assert "doc.kml" in archive.namelist()
            return ET.fromstring(archive.read("doc.kml"))
    return ET.fromstring(path.read_bytes())


def _descriptions(root: ET.Element) -> list[str]:
    return [node.text or "" for node in root.iter(_tag("description"))]


def _img_srcs(root: ET.Element) -> list[str]:
    return [
        match.group(1)
        for text in _descriptions(root)
        for match in re.finditer(r'<img src="([^"]+)"', text)
    ]


def test_four_samples_generated(generated):
    _, paths = generated
    assert [p.name for p in paths] == [
        "01_kmz_local_files.kmz",
        "02_public_url.kml",
        "03_base64.kml",
        "04_ground_overlay.kmz",
    ]
    assert all(p.stat().st_size > 500 for p in paths)


def test_every_sample_has_one_point_and_explicit_size(generated, samples_mod):
    """控制变量：每份都是 1 个地标 + 显式宽高 + 白底 BalloonStyle。"""
    _, paths = generated
    for index, path in enumerate(paths, 1):
        root = _kml_of(path)
        points = list(root.iter(_tag("Point")))
        assert len(points) == 1, path.name
        lat, lon, _ = samples_mod.SAMPLES[index - 1][1:4]
        assert points[0].find(_tag("coordinates")).text == f"{lon:.6f},{lat:.6f},0"
        desc = _descriptions(root)[0]
        assert f'width="{samples_mod.IMAGE_WIDTH}"' in desc
        assert f'height="{samples_mod.IMAGE_HEIGHT}"' in desc
        assert f"样本 {index}" in desc
        balloon = list(root.iter(_tag("BalloonStyle")))
        assert balloon and balloon[0].find(_tag("bgColor")).text == "ffffffff"


def test_only_image_src_differs(generated):
    """把 src 摘掉后，四份 description 必须逐字相同。"""
    _, paths = generated
    normalized = []
    for path in paths:
        text = _descriptions(_kml_of(path))[0]
        text = re.sub(r'<img src="[^"]+"', '<img src="SRC"', text)
        text = re.sub(r"样本 \d+：[^<]*", "样本 N：LABEL", text)
        normalized.append(text)
    assert len(set(normalized)) == 1, normalized


def test_kmz_local_files_is_a_real_kmz(generated):
    _, paths = generated
    path = paths[0]
    with zipfile.ZipFile(path) as archive:
        assert sorted(archive.namelist()) == ["doc.kml", "files/sample.jpg"]
        assert archive.read("files/sample.jpg").startswith(b"\xff\xd8")
    assert _img_srcs(_kml_of(path)) == ["files/sample.jpg"]


def test_public_url_is_absolute_and_not_local(generated):
    _, paths = generated
    srcs = _img_srcs(_kml_of(paths[1]))
    assert len(srcs) == 1
    assert srcs[0].startswith(("https://", "http://"))
    assert "files/" not in srcs[0]


def test_base64_decodes_to_jpeg(generated):
    _, paths = generated
    srcs = _img_srcs(_kml_of(paths[2]))
    assert len(srcs) == 1 and srcs[0].startswith("data:image/jpeg;base64,")
    assert base64.b64decode(srcs[0].split(",", 1)[1]).startswith(b"\xff\xd8")


def test_ground_overlay_sample_has_both_shapes(generated):
    _, paths = generated
    root = _kml_of(paths[3])
    overlays = list(root.iter(_tag("GroundOverlay")))
    assert len(overlays) == 1
    assert overlays[0].find(f"{_tag('Icon')}/{_tag('href')}").text == "files/sample.jpg"
    box = overlays[0].find(_tag("LatLonBox"))
    assert box is not None
    assert all(box.find(_tag(side)) is not None for side in ("north", "south", "east", "west"))
    # 同一个 zip 里还留着一个地标弹窗，用来和 01 对照
    assert _img_srcs(root) == ["files/sample.jpg"]
    with zipfile.ZipFile(paths[3]) as archive:
        assert "files/sample.jpg" in archive.namelist()


def test_readme_and_plain_image_are_in_the_package(generated):
    out, _ = generated
    readme = (out / "README.md").read_text(encoding="utf-8")
    assert "记录表" in readme and "earth.google.com/web" in readme
    assert "01_kmz_local_files.kmz" in readme and "03_base64.kml" in readme
    assert (out / "sample.jpg").read_bytes().startswith(b"\xff\xd8")


def test_zip_contains_everything(generated, samples_mod, tmp_path):
    out, paths = generated
    zip_path = samples_mod.pack_zip(out)
    assert zip_path.name == "samples.zip"
    with zipfile.ZipFile(zip_path) as archive:
        names = set(archive.namelist())
        for path in paths:
            assert f"{out.name}/{path.name}" in names
        assert f"{out.name}/README.md" in names
        assert f"{out.name}/sample.jpg" in names


def test_public_url_is_configurable(samples_mod, tmp_path):
    """换成自己图床的直链时，样本 02 只改 src，别的样本不受影响。"""
    out = tmp_path / "custom"
    paths = samples_mod.generate(out, public_url="https://cdn.example.com/photos/a.jpg")
    assert _img_srcs(_kml_of(paths[1])) == ["https://cdn.example.com/photos/a.jpg"]
    assert _img_srcs(_kml_of(paths[0])) == ["files/sample.jpg"]
