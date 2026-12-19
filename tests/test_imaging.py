"""图像解码路径的测试：降采样、方向校正、livp 视频落盘。"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import piexif
import pytest
from PIL import Image

from photonmap.imaging import (
    draft_downscale,
    extract_livp_video,
    extract_livp_video_to,
    fit_box,
    open_oriented,
    orient,
)


def _write_jpeg(path: Path, size=(4000, 3000), orientation: int | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, (30, 90, 160))
    if orientation is None:
        img.save(path, "JPEG", quality=90)
        return path
    exif = {"0th": {piexif.ImageIFD.Orientation: orientation}}
    img.save(path, exif=piexif.dump(exif))
    return path


def test_fit_box_keeps_aspect():
    assert fit_box((4000, 3000), 320) == (320, 240)
    assert fit_box((3000, 4000), 320) == (240, 320)
    # 比目标还小的图不动
    assert fit_box((100, 80), 320) == (100, 80)
    # 正方形
    assert fit_box((1000, 1000), 200) == (200, 200)


def test_open_oriented_decodes_at_reduced_resolution(tmp_path):
    """给了 max_size 就该按小图解码，而不是把原图整个读进内存。"""
    src = _write_jpeg(tmp_path / "big.jpg")
    with open_oriented(src, max_size=320) as img:
        assert img.size[0] <= 640
        assert img.size[1] <= 640
        assert img.size[0] < 4000
    with open_oriented(src) as img:
        assert img.size == (4000, 3000)


def test_open_oriented_without_max_size_keeps_full_size(tmp_path):
    src = _write_jpeg(tmp_path / "big.jpg", size=(640, 480))
    with open_oriented(src) as img:
        assert img.size == (640, 480)


def test_orient_applies_exif_rotation(tmp_path):
    """EXIF 说是转 90°，打开时就该转过来。"""
    src = _write_jpeg(tmp_path / "rot.jpg", size=(400, 200), orientation=6)
    with open_oriented(src) as img:
        assert img.size == (200, 400)


def test_orient_without_orientation_keeps_size(tmp_path):
    src = _write_jpeg(tmp_path / "plain.jpg", size=(400, 200))
    with Image.open(src) as img:
        assert orient(img).size == (400, 200)


def test_draft_downscale_is_noop_for_unknown_format(tmp_path):
    path = tmp_path / "x.png"
    Image.new("RGB", (100, 100)).save(path)
    with Image.open(path) as img:
        # PNG 没有 draft，函数要老实返回 False 而不是抛异常
        assert draft_downscale(img, (50, 50)) is False


def test_extract_livp_video_to_writes_file(tmp_path):
    payload = b"fake-mov-bytes" * 100
    livp = tmp_path / "a.livp"
    with zipfile.ZipFile(livp, "w") as archive:
        archive.writestr("IMG.LIVE.jpg", b"jpeg")
        archive.writestr("IMG.LIVE.mov", payload)
    dest = tmp_path / "out" / "a.mov"
    assert extract_livp_video_to(livp, dest) is True
    assert dest.read_bytes() == payload
    # 跟整读进内存的那个接口结果一致
    assert extract_livp_video(livp) == payload


def test_extract_livp_video_to_without_video(tmp_path):
    livp = tmp_path / "b.livp"
    with zipfile.ZipFile(livp, "w") as archive:
        archive.writestr("IMG.LIVE.jpg", b"jpeg")
    assert extract_livp_video_to(livp, tmp_path / "b.mov") is False


def test_make_thumbnail_keeps_orientation(tmp_path):
    """缩略图的方向要和原图一致（EXIF 转 90° 的照片，缩略图也得是竖的）。"""
    from photonmap.thumbnail import make_thumbnail

    src = _write_jpeg(tmp_path / "rot.jpg", size=(400, 200), orientation=6)
    dest = tmp_path / "t.jpg"
    assert make_thumbnail(src, dest) is not None
    with Image.open(dest) as img:
        assert img.height > img.width


def test_make_square_thumbnail_is_square(tmp_path):
    from photonmap.thumbnail import make_square_thumbnail

    src = _write_jpeg(tmp_path / "rot.jpg", size=(400, 200), orientation=6)
    dest = tmp_path / "m.jpg"
    assert make_square_thumbnail(src, dest) is not None
    with Image.open(dest) as img:
        assert img.size == (96, 96)


def test_encode_full_image_caps_long_side(tmp_path):
    from photonmap.live import encode_full_image

    src = _write_jpeg(tmp_path / "big.jpg", size=(4000, 3000))
    data = encode_full_image(src)
    with Image.open(io.BytesIO(data)) as img:
        assert max(img.size) <= 2000
        assert img.size == (2000, 1500)


# -- 解码护栏（纵深防御，2026-12-19） --------------------------------------


def _write_bomb_jpeg(path: Path, side: int = 12000) -> Path:
    """造一张「文件头很小、声明尺寸很大」的 JPEG。

    只改 header 里的 SOF0 尺寸字段，不真的造那么多像素 ——
    这样测的是「解码前的尺寸检查」，不是 Pillow 自己的告警。
    """
    import struct

    img = Image.new("RGB", (1000, 1000), (10, 20, 30))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=90)
    data = bytearray(buf.getvalue())
    offset = data.find(b"\xff\xc0")
    assert offset > 0, "没找到 SOF0 标记"
    # 结构：i+2..i+4 段长，i+4 精度，i+5..i+7 高，i+7..i+9 宽
    data[offset + 5 : offset + 7] = struct.pack(">H", side)
    data[offset + 7 : offset + 9] = struct.pack(">H", side)
    path.write_bytes(bytes(data))
    return path


def test_normal_photo_still_opens(tmp_path):
    """正常照片必须照旧能打开 —— 护栏不能误伤真实原图。"""
    from photonmap.imaging import open_image

    src = _write_jpeg(tmp_path / "normal.jpg", size=(4000, 3000))
    with open_image(src) as img:
        assert img.size == (4000, 3000)


def test_oversized_image_is_rejected(tmp_path):
    """像素数超上限的图要被拒，不能整份解码进内存。"""
    from photonmap.imaging import ImageTooLargeError, open_image

    src = _write_bomb_jpeg(tmp_path / "bomb.jpg", side=12000)  # 1.44 亿像素
    with pytest.raises(ImageTooLargeError):
        with open_image(src) as img:
            img.load()


def test_decode_limit_covers_real_photos():
    """上限要留足余量：真实手机原图（1200 万～5000 万像素）不能被拦。"""
    from photonmap.imaging import MAX_DECODE_PIXELS

    assert MAX_DECODE_PIXELS >= 50_000_000
    # 12000×4000 = 4800 万像素，是常见的高像素手机原图量级
    assert 12000 * 4000 <= MAX_DECODE_PIXELS


def test_livp_zip_bomb_is_rejected(tmp_path):
    """livp 容器里声明超大条目的要被拒（zip 炸弹）。"""
    from photonmap.imaging import MAX_LIVP_ENTRY_BYTES, extract_livp_image

    container = tmp_path / "bomb.livp"
    with zipfile.ZipFile(container, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("IMG_0001.JPG", b"\x00" * (MAX_LIVP_ENTRY_BYTES + 1024))
    with pytest.raises(ValueError, match="过大"):
        extract_livp_image(container)


def test_livp_normal_size_still_readable(tmp_path):
    """正常大小的 livp 条目照旧能读出来 —— 护栏不能误伤真实容器。"""
    from photonmap.imaging import extract_livp_image

    container = tmp_path / "ok.livp"
    payload = b"\xff\xd8\xff\xe0" + b"real jpeg payload"
    with zipfile.ZipFile(container, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("IMG_0001.JPG", payload)
    assert extract_livp_image(container) == payload


def test_livp_video_to_rejects_oversized_entry(tmp_path):
    """流式写盘的那条路也要有上限，否则能写爆磁盘。"""
    from photonmap.imaging import MAX_LIVP_ENTRY_BYTES, extract_livp_video_to

    container = tmp_path / "bomb.livp"
    with zipfile.ZipFile(container, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("VID_0001.MP4", b"\x00" * (MAX_LIVP_ENTRY_BYTES + 1024))
    with pytest.raises(ValueError, match="过大"):
        extract_livp_video_to(container, tmp_path / "out.mp4")
