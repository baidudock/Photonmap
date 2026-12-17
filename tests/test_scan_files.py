"""扫描时的文件维度过滤（旁车文件、Apple Double、系统缓存目录）。

上一轮查的是「目录维度」（工作目录、导出产物会被当成照片）。
这次查「文件维度」——单个文件本身不是照片却被扫进来。

三个真实来源：

1. **Apple Double 文件**（``._IMG_0001.jpg``）：macOS 在非 HFS 卷
   （U 盘、exFAT、网络盘）上给每个文件配一个资源分叉副本，
   **扩展名与原文件一样**。它们解不开码，但扫描时会真的去解码：
   实测 200 张真照片 + 200 个幽灵文件 → 慢 41%（2.38s → 3.36s），
   外加刷 200 条「缩略图生成失败」日志。相机卡上幽灵文件是成倍的。
2. **系统缓存目录**：``.thumbnails``（缩略图库）、``.Trash``（Linux 回收站）、
   ``.Spotlight-V100``（macOS 索引）——里面全是应用产物。
3. **``__MACOSX`` 目录**：macOS 解压压缩包时产生，里面全是 ``._`` 文件。

**不跳所有隐藏目录**：用户完全可能自己建 ``.我的相册`` 存照片，
一律跳过会让人找不到自己的照片。只跳已知的那几个名字。
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image

from photonmap.scanner import MEDIA_EXTENSIONS, scan_directory

from conftest import write_gps_photo


def _names(paths, root: Path) -> list[str]:
    """相对路径（统一用 / 分隔），便于跨平台断言。"""
    return sorted(str(p.relative_to(root)).replace("\\", "/") for p in paths)


class TestAppleDouble:
    def test_资源分叉文件不被扫(self, tmp_path):
        photos = tmp_path / "相机卡"
        photos.mkdir()
        write_gps_photo(photos / "IMG_0001.jpg", 31.0, 121.0)
        # 真实的 Apple Double：magic 0x00051607 + 填充
        (photos / "._IMG_0001.jpg").write_bytes(b"\x00\x05\x16\x07" + b"\x00" * 512)

        found = scan_directory(photos, extensions=MEDIA_EXTENSIONS)
        assert _names(found, photos) == ["IMG_0001.jpg"]

    def test_各种扩展名的资源分叉都跳(self, tmp_path):
        photos = tmp_path / "相机卡"
        photos.mkdir()
        # 只放资源分叉文件（没有对应的原文件）
        for name in ("a.jpg", "b.heic", "c.png", "d.mp4", "e.webp"):
            (photos / f"._{name}").write_bytes(b"\x00\x05\x16\x07" + b"\x00" * 64)

        found = scan_directory(photos, extensions=MEDIA_EXTENSIONS)
        assert found == [], "全是资源分叉文件，不该扫出任何东西"


class TestSystemCacheDirs:
    def test_已知缓存目录被跳过(self, tmp_path):
        photos = tmp_path / "照片"
        photos.mkdir()
        write_gps_photo(photos / "真照片.jpg", 31.0, 121.0)
        for name in (
            ".thumbnails",
            ".Trash",
            ".Trash-1000",
            ".Spotlight-V100",
            ".fseventsd",
            ".goutputstream-abc123",
        ):
            (photos / name).mkdir()
            Image.new("RGB", (8, 8), (1, 2, 3)).save(photos / name / "x.jpg")

        found = scan_directory(photos, extensions=MEDIA_EXTENSIONS)
        assert _names(found, photos) == ["真照片.jpg"]

    def test_macOSX目录被跳过(self, tmp_path):
        photos = tmp_path / "照片"
        photos.mkdir()
        write_gps_photo(photos / "真照片.jpg", 31.0, 121.0)
        macosx = photos / "__MACOSX"
        macosx.mkdir()
        (macosx / "._真照片.jpg").write_bytes(b"\x00\x05\x16\x07" + b"\x00" * 64)

        found = scan_directory(photos, extensions=MEDIA_EXTENSIONS)
        assert _names(found, photos) == ["真照片.jpg"]

    def test_用户自建的隐藏目录要保留(self, tmp_path):
        """只跳已知名字，不跳所有隐藏目录——用户的 ``.我的相册`` 得能扫到。"""
        photos = tmp_path / "照片"
        photos.mkdir()
        album = photos / ".我的相册"
        album.mkdir()
        write_gps_photo(album / "y.jpg", 31.0, 121.0)

        found = scan_directory(photos, extensions=MEDIA_EXTENSIONS)
        assert _names(found, photos) == [".我的相册/y.jpg"]

    def test_隐藏文件本身要保留(self, tmp_path):
        photos = tmp_path / "照片"
        photos.mkdir()
        write_gps_photo(photos / ".隐藏照片.jpg", 31.0, 121.0)

        found = scan_directory(photos, extensions=MEDIA_EXTENSIONS)
        assert _names(found, photos) == [".隐藏照片.jpg"]


class TestSidecarFiles:
    """旁车文件：扩展名不在清单里，本就不该被扫——钉住这个事实。"""

    def test_常见旁车不会被扫(self, tmp_path):
        photos = tmp_path / "照片"
        photos.mkdir()
        write_gps_photo(photos / "IMG_0001.jpg", 31.0, 121.0)
        # 各家软件写的旁车
        (photos / "IMG_0001.xmp").write_text("<x:xmpmeta/>", encoding="utf-8")
        (photos / "IMG_0001.aae").write_text("<aae>x</aae>", encoding="utf-8")
        (photos / "IMG_0001.photonmap.json").write_text(
            '{"lat":1,"lon":2}', encoding="utf-8"
        )
        (photos / ".DS_Store").write_bytes(b"\x00\x00\x00\x01Bud1")

        found = scan_directory(photos, extensions=MEDIA_EXTENSIONS)
        assert _names(found, photos) == ["IMG_0001.jpg"]
