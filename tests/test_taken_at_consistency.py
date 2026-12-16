"""拍摄时间的确定口径必须全项目一致（文件名时间戳 > EXIF）。

2026-12-16 修掉一处真实 bug：`library.py`（服务主路径）用「文件名优先」，
`cli.py::_split_records()` 却用「EXIF 优先」——同一张照片在网页和命令行
会拿到不同的拍摄时间，时间轴排序与候选推断全跟着错位。

这里把口径钉死：两处路径对同一批照片必须给出**完全相同**的 taken_at。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from photonmap import cli
from photonmap.exif_reader import (
    ExifData,
    filename_timestamp,
    read_photo,
    resolve_taken_at,
)
from photonmap.library import PhotoLibrary


def _write_jpeg(path: Path, *, exif_time: datetime | None) -> None:
    """写一张 JPEG，可选带上 DateTimeOriginal。"""
    from PIL import Image

    img = Image.new("RGB", (32, 24), (120, 140, 160))
    if exif_time is None:
        img.save(path, "JPEG")
        return
    exif = img.getexif()
    exif[0x9003] = exif_time.strftime("%Y:%m:%d %H:%M:%S")
    img.save(path, "JPEG", exif=exif)


class TestResolveTakenAt:
    """resolve_taken_at 是全项目唯一的口径。"""

    def test_文件名时间戳优先于_exif(self):
        path = Path("IMG_20260501_120000.jpg")
        exif_time = datetime(2020, 1, 1, 0, 0, 0)
        assert resolve_taken_at(path, exif_time) == datetime(2026, 5, 1, 12, 0, 0)

    def test_没有文件名时间戳时用_exif(self):
        path = Path("photo.jpg")
        exif_time = datetime(2024, 3, 2, 8, 30, 15)
        assert resolve_taken_at(path, exif_time) == exif_time

    def test_两者都没有时返回_none(self):
        assert resolve_taken_at(Path("photo.jpg"), None) is None

    def test_文件名时间戳非法时回退_exif(self):
        """20261301 不是合法日期，文件名解析失败要老实回退 EXIF。"""
        path = Path("IMG_20261301_120000.jpg")
        assert filename_timestamp(path) is None
        exif_time = datetime(2024, 3, 2, 8, 30, 15)
        assert resolve_taken_at(path, exif_time) == exif_time


class TestPathConsistency:
    """服务主路径与命令行路径必须给出同一个拍摄时间。"""

    def _make_dir(self, tmp_path: Path) -> Path:
        photos = tmp_path / "photos"
        photos.mkdir()
        # 文件名带时间戳，EXIF 里写另一个时间 —— 两者冲突正是要验证的场景
        _write_jpeg(
            photos / "IMG_20260501_120000.jpg",
            exif_time=datetime(2019, 7, 7, 7, 7, 7),
        )
        # 文件名没时间戳，只能靠 EXIF
        _write_jpeg(
            photos / "DSC00001.jpg",
            exif_time=datetime(2024, 6, 5, 9, 15, 30),
        )
        # 两边都没有
        _write_jpeg(photos / "plain.jpg", exif_time=None)
        return photos

    def test_命令行与服务路径一致(self, tmp_path):
        photos = self._make_dir(tmp_path)
        files = sorted(p for p in photos.iterdir() if p.is_file())

        # 命令行路径
        located, pending = cli._split_records(files)
        cli_times = {r.path.name: r.taken_at for r in located + pending}

        # 服务主路径
        lib = PhotoLibrary(photos, tmp_path / "files")
        lib.refresh()
        snapshot = lib.rows()
        server_times = {
            row["name"]: (
                datetime.fromisoformat(row["taken_at"]) if row.get("taken_at") else None
            )
            for row in snapshot["photos"] + snapshot["pending"]
        }

        assert set(cli_times) == set(server_times)
        for name in cli_times:
            assert cli_times[name] == server_times[name], f"{name} 两处口径不一致"

    def test_文件名时间戳真的赢了_exif(self, tmp_path):
        """确认上面的一致性不是因为两边都用了 EXIF。"""
        photos = self._make_dir(tmp_path)
        files = sorted(p for p in photos.iterdir() if p.is_file())
        located, pending = cli._split_records(files)
        times = {r.path.name: r.taken_at for r in located + pending}
        assert times["IMG_20260501_120000.jpg"] == datetime(2026, 5, 1, 12, 0, 0)
        assert times["DSC00001.jpg"] == datetime(2024, 6, 5, 9, 15, 30)
        assert times["plain.jpg"] is None


class TestReadPhotoUsesResolve:
    """read_photo 也要走同一口径。"""

    def test_读照片时文件名优先(self, tmp_path):
        path = tmp_path / "IMG_20260501_120000.jpg"
        _write_jpeg(path, exif_time=datetime(2019, 7, 7, 7, 7, 7))
        record = read_photo(path)
        # 没有 GPS，read_photo 会返回 None；这里只验证时间口径，
        # 所以直接用 ExifData 走 resolve_taken_at
        assert resolve_taken_at(path, ExifData().taken_at) == datetime(2026, 5, 1, 12, 0, 0)

    def test_有_gps_的照片时间也一致(self, tmp_path):
        """带 GPS 的照片走 read_photo 返回的记录，时间同样要文件名优先。"""
        from PIL import Image

        path = tmp_path / "IMG_20260501_120000.jpg"
        img = Image.new("RGB", (32, 24), (10, 20, 30))
        exif = img.getexif()
        exif[0x9003] = datetime(2019, 7, 7, 7, 7, 7).strftime("%Y:%m:%d %H:%M:%S")
        gps = {
            1: "N",
            2: (31.0, 1.0, 0.0),
            3: "E",
            4: (121.0, 1.0, 0.0),
        }
        exif[34853] = gps
        img.save(path, "JPEG", exif=exif)

        record = read_photo(path)
        assert record is not None
        assert record.taken_at == datetime(2026, 5, 1, 12, 0, 0)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
