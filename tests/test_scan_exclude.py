"""扫描时排除目录（工作目录放在照片目录里的情况）。

**真实场景**：用户把工作目录（缩略图、标记图、vendor 图标、导出产物）
设在照片目录里面——想着「放一起方便管理」——扫描会把里面几千张派生图
当成照片扫进来。实测 5 张真实照片 + 工作目录内 44 个派生图片 → 扫出 49 张，
用户得逐张删掉那些假照片。

本组测试钉住两件事：
1. ``scan_directory(exclude_dirs=...)`` 真的跳过目录（含子目录）；
2. ``PhotoLibrary`` 与 CLI 都会把工作目录排除掉。
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image

from photonmap.library import PhotoLibrary
from photonmap.scanner import scan_directory

from conftest import write_gps_photo


def _make_work_dir_inside(photos: Path, work: Path, derived: int = 20) -> Path:
    """在照片目录里造一个工作目录，塞满派生图片。"""
    (work / "files" / "thumbs").mkdir(parents=True, exist_ok=True)
    (work / "files" / "markers").mkdir(parents=True, exist_ok=True)
    (work / "files" / "vendor" / "images").mkdir(parents=True, exist_ok=True)
    for index in range(derived):
        Image.new("RGB", (320, 320), (10, 10, 10)).save(
            work / "files" / "thumbs" / f"x{index}.jpg"
        )
        Image.new("RGB", (64, 64), (10, 10, 10)).save(
            work / "files" / "markers" / f"x{index}.jpg"
        )
    for name in ("layers-2x.png", "layers.png", "marker-icon.png"):
        Image.new("RGB", (26, 26), (1, 2, 3)).save(
            work / "files" / "vendor" / "images" / name
        )
    return work


class TestScanDirectoryExclude:
    def test_排除目录整个跳过(self, tmp_path):
        photos = tmp_path / "旅行照片"
        photos.mkdir()
        write_gps_photo(photos / "IMG_1.jpg", 31.0, 121.0)
        work = _make_work_dir_inside(photos, photos / ".photonmap", derived=5)

        found = scan_directory(photos, extensions={".jpg", ".png"})
        # 不排除时：1 张真照片 + 10 张派生图 + 3 个 PNG
        assert len(found) > 5, "没排除时应该扫出派生图"

        filtered = scan_directory(
            photos, extensions={".jpg", ".png"}, exclude_dirs=[work]
        )
        assert [p.name for p in filtered] == ["IMG_1.jpg"]

    def test_排除目录的子目录也算跳过(self, tmp_path):
        photos = tmp_path / "旅行照片"
        photos.mkdir()
        write_gps_photo(photos / "IMG_1.jpg", 31.0, 121.0)
        work = _make_work_dir_inside(photos, photos / ".photonmap", derived=3)
        # 再往深处塞一层
        deep = work / "files" / "export" / "thumb"
        deep.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (64, 64), (5, 5, 5)).save(deep / "a.jpg")

        filtered = scan_directory(
            photos, extensions={".jpg", ".png"}, exclude_dirs=[work]
        )
        assert [p.name for p in filtered] == ["IMG_1.jpg"]

    def test_排除不存在的目录也没事(self, tmp_path):
        write_gps_photo(tmp_path / "a.jpg", 31.0, 121.0)
        found = scan_directory(
            tmp_path, extensions={".jpg"}, exclude_dirs=[tmp_path / "不存在"]
        )
        assert [p.name for p in found] == ["a.jpg"]

    def test_不传排除参数时行为不变(self, tmp_path):
        write_gps_photo(tmp_path / "a.jpg", 31.0, 121.0)
        write_gps_photo(tmp_path / "sub" / "b.jpg", 32.0, 122.0)
        found = scan_directory(tmp_path, extensions={".jpg"})
        assert {p.name for p in found} == {"a.jpg", "b.jpg"}


class TestDerivedDirDetection:
    """自动识别导出产物目录 —— **默认关闭，仅供显式开启**。

    2026-12-17 事故：默认开启时，用户设好的照片目录只因含有常见的
    `thumbs`/`markers` 子目录、父目录又恰好有个 `.html`，就被整棵判成
    导出产物 → **照片和视频一张都读不到**。现在默认关，
    要排除派生资源请用 `exclude_dirs` 明确告知。
    """

    def _export_output(self, photos: Path, name: str = "导出结果") -> Path:
        """造一个真实的导出产物目录：<output>/index.html + files/{thumbs,markers,full}。"""
        output = photos / name
        files = output / "files"
        for sub in ("thumbs", "markers", "full"):
            (files / sub).mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (320, 320), (9, 9, 9)).save(files / sub / "x.jpg")
        (output / "index.html").write_text("<html></html>", encoding="utf-8")
        return output

    def test_显式开启时才跳过导出目录(self, tmp_path):
        photos = tmp_path / "旅行照片"
        photos.mkdir()
        write_gps_photo(photos / "IMG_1.jpg", 31.0, 121.0)
        self._export_output(photos)

        found = scan_directory(
            photos, extensions={".jpg", ".png"}, skip_derived=True
        )
        assert [p.name for p in found] == ["IMG_1.jpg"]

    def test_默认不猜结构用户照片目录照常读到(self, tmp_path):
        """回归：用户设的目录含 thumbs/markers、父目录有 html → 仍要读到照片。"""
        photos = tmp_path / "旅行照片"
        photos.mkdir()
        write_gps_photo(photos / "IMG_1.jpg", 31.0, 121.0)
        for sub in ("thumbs", "markers"):
            (photos / sub).mkdir()
            Image.new("RGB", (64, 48), (3, 3, 3)).save(photos / sub / "a.jpg")
        (tmp_path / "index.html").write_text("<html></html>", encoding="utf-8")

        found = scan_directory(photos, extensions={".jpg"})
        assert "IMG_1.jpg" in [p.name for p in found], "用户的照片不能因目录结构被清空"

    def test_默认配置下视频也照常读到(self, tmp_path):
        photos = tmp_path / "照片视频"
        photos.mkdir()
        for name in ("IMG_1.jpg", "VID_1.mp4", "VID_2.MOV"):
            (photos / name).write_bytes(b"x" * 100)
        (photos / "thumbs").mkdir()
        (photos / "markers").mkdir()
        (tmp_path / "index.html").write_text("<html></html>", encoding="utf-8")

        found = {p.name for p in scan_directory(photos, extensions={".jpg", ".mp4", ".mov"})}
        assert {"IMG_1.jpg", "VID_1.mp4", "VID_2.MOV"} <= found, found

    def test_没有导出产物文件时不当派生资源(self, tmp_path):
        """只有 thumbs + markers 两个同名目录，但同级没有导出文件 → 用户的相册，不该丢。"""
        album = tmp_path / "我的相册"
        album.mkdir()
        for sub in ("thumbs", "markers"):
            (album / sub).mkdir()
            Image.new("RGB", (64, 48), (3, 3, 3)).save(album / sub / "a.jpg")
        write_gps_photo(album / "b.jpg", 31.0, 121.0)

        found = scan_directory(album, extensions={".jpg"})
        assert {p.name for p in found} == {"a.jpg", "b.jpg"}

    def test_只有thumbs一个目录不算派生资源(self, tmp_path):
        album = tmp_path / "我的相册"
        album.mkdir()
        (album / "thumbs").mkdir()
        Image.new("RGB", (64, 48), (3, 3, 3)).save(album / "thumbs" / "a.jpg")
        write_gps_photo(album / "b.jpg", 31.0, 121.0)

        found = scan_directory(album, extensions={".jpg"})
        assert {p.name for p in found} == {"a.jpg", "b.jpg"}

    def test_kml导出目录不被误判(self, tmp_path):
        """KML 导出没有 files/ 目录，也不该影响照片扫描。"""
        photos = tmp_path / "旅行照片"
        photos.mkdir()
        write_gps_photo(photos / "IMG_1.jpg", 31.0, 121.0)
        out = photos / "kml导出"
        out.mkdir()
        (out / "photos.kml").write_text("<kml></kml>", encoding="utf-8")

        found = scan_directory(photos, extensions={".jpg"})
        assert [p.name for p in found] == ["IMG_1.jpg"]

    def test_可以关掉自动识别(self, tmp_path):
        photos = tmp_path / "旅行照片"
        photos.mkdir()
        write_gps_photo(photos / "IMG_1.jpg", 31.0, 121.0)
        self._export_output(photos)

        found = scan_directory(
            photos, extensions={".jpg", ".png"}, skip_derived=False
        )
        assert len(found) > 1, "关掉自动识别后应该扫到派生图"


class TestLibraryExcludesWorkDir:
    def test_工作目录在照片目录里时不扫派生图(self, tmp_path):
        photos = tmp_path / "旅行照片"
        photos.mkdir()
        for index in range(3):
            write_gps_photo(photos / f"IMG_{index}.jpg", 31.0 + index, 121.0)
        work = _make_work_dir_inside(photos, photos / ".photonmap", derived=8)

        lib = PhotoLibrary(photos, work / "files")
        lib.refresh()
        rows = lib.rows()
        names = {row["name"] for row in rows["photos"]}
        assert len(names) == 3, f"派生图被当成照片扫进来了：{names}"
        assert all(name.startswith("IMG_") for name in names), names

    def test_工作目录在别处时一切照旧(self, tmp_path):
        photos = tmp_path / "旅行照片"
        photos.mkdir()
        write_gps_photo(photos / "IMG_1.jpg", 31.0, 121.0)
        lib = PhotoLibrary(photos, tmp_path / "work" / "files")
        lib.refresh()
        assert len(lib.rows()["photos"]) == 1

    def test_派生目录正好是照片根时不能把照片也排掉(self, tmp_path):
        """``assets_dir`` 直接是照片目录下的 ``files`` 时，工作目录正好是照片根。

        这时候不能排除整个工作目录——那会把照片本身也排掉。
        只排除派生资源目录（``files``）本身。
        """
        photos = tmp_path / "旅行照片"
        photos.mkdir()
        write_gps_photo(photos / "IMG_1.jpg", 31.0, 121.0)
        # assets_dir = 照片目录下的 files —— 它的上一级正好是照片根
        work = photos
        _make_work_dir_inside(photos, work, derived=5)

        lib = PhotoLibrary(photos, work / "files")
        lib.refresh()
        names = {row["name"] for row in lib.rows()["photos"]}
        assert names == {"IMG_1.jpg"}, f"照片被误排了：{names}"
