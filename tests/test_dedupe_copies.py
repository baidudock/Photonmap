"""副本去重：同一张图的多个副本在侧栏折叠成一条。

**为什么做**：同一张照片常有多个副本（`IMG_0001.jpg` 与 `IMG_0001.jpeg`、
转存压缩版、原图与微信保存版……）。它们内容相同但路径不同，
`asset_key()` 按路径哈希 → 侧栏上是好几条独立记录，用户得自己分辨哪条是原图。

**设计要点**：
* 去重是**非破坏性**的 —— 所有行都还在，只是副本多带 `dup_of` / `dup_count`；
* **只影响网页显示**，导出不受影响（CLI 走 `collect_photos()`，与库无关）；
* 有 GPS 的照片与它没 GPS 的副本**不算重复** —— 那个副本正是要靠前者定位的，
  折叠掉等于把线索藏起来；
* 判据复用 `Fingerprint.is_same_as()`（结构签名 + 颜色签名交叉验证），
  **宁可漏判不可误判**：漏判只是少折叠一张，误判是把不同照片藏起来。
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image

from photonmap.evidence import compute_fingerprints, group_duplicate_images
from photonmap.library import PhotoLibrary
from photonmap.models import PhotoRecord

from conftest import write_gps_photo

MANUAL = Path(__file__).resolve().parent.parent / "docs" / "images" / "manual"


def _real_photo(name: str = "01-overview.webp") -> Image.Image:
    """取一张真实照片（合成图没有结构信号，判据测不准）。"""
    return Image.open(MANUAL / name).convert("RGB")


class TestGroupDuplicateImages:
    def test_同图不同扩展名归一组(self, tmp_path):
        image = _real_photo()
        paths = []
        for name in ("a.jpg", "a.jpeg"):
            target = tmp_path / name
            image.save(target)
            paths.append(target)
        records = [
            PhotoRecord(path=p, lat=31.0, lon=121.0) for p in paths
        ]
        groups = group_duplicate_images(compute_fingerprints(records))
        assert len(groups) == 1
        members = list(groups.values())[0]
        assert len(members) == 1
        # 代表是另一个文件，副本指向它
        representative = next(iter(groups))
        assert representative not in members

    def test_不同的图不归一组(self, tmp_path):
        paths = []
        for name, source in (
            ("a.jpg", "01-overview.webp"),
            ("b.jpg", "02-settings.webp"),
        ):
            target = tmp_path / name
            _real_photo(source).save(target)
            paths.append(target)
        records = [
            PhotoRecord(path=p, lat=31.0, lon=121.0) for p in paths
        ]
        groups = group_duplicate_images(compute_fingerprints(records))
        assert groups == {}, f"不同的图被误判成重复：{groups}"

    def test_单张图不成组(self, tmp_path):
        target = tmp_path / "a.jpg"
        _real_photo().save(target)
        records = [PhotoRecord(path=target, lat=31.0, lon=121.0)]
        assert group_duplicate_images(compute_fingerprints(records)) == {}


class TestLibraryDedupeMarking:
    def test_副本行带dup_of标记(self, tmp_path):
        photos = tmp_path / "照片"
        photos.mkdir()
        image = _real_photo()
        image.save(photos / "IMG_0001.jpg")
        image.save(photos / "IMG_0001.jpeg")
        _real_photo("02-settings.webp").save(photos / "IMG_0002.jpg")

        lib = PhotoLibrary(photos, tmp_path / "work" / "files")
        lib.refresh()
        rows = lib.rows()["pending"]
        by_name = {row["name"]: row for row in rows}
        assert len(rows) == 3

        copies = [r for r in rows if r.get("dup_of")]
        assert len(copies) == 1, f"应只有一个副本：{[r['name'] for r in copies]}"
        assert copies[0]["name"] == "IMG_0001.jpeg"
        # 副本指向代表；代表优先选扩展名更常见的那个（.jpg）
        representative = by_name["IMG_0001.jpg"]
        assert copies[0]["dup_of"] == representative["key"]
        assert representative["dup_count"] == 1
        # 无关的照片不带标记
        assert "dup_of" not in by_name["IMG_0002.jpg"]

    def test_可以关掉去重(self, tmp_path):
        photos = tmp_path / "照片"
        photos.mkdir()
        image = _real_photo()
        image.save(photos / "IMG_0001.jpg")
        image.save(photos / "IMG_0001.jpeg")

        lib = PhotoLibrary(
            photos, tmp_path / "work" / "files", dedupe_copies=False
        )
        lib.refresh()
        rows = lib.rows()["pending"]
        assert all("dup_of" not in row for row in rows)

    def test_有GPS与无GPS的副本不算重复(self, tmp_path):
        """有坐标的那张与没坐标的副本**不能**折叠。

        没坐标的副本正是要靠有坐标的那张来定位的 —— 折叠掉等于把线索藏起来。
        """
        photos = tmp_path / "照片"
        photos.mkdir()
        image = _real_photo()
        image.save(photos / "IMG_0001.jpg")
        image.save(photos / "IMG_0001.jpeg")
        # 给其中一张写上坐标（用旁车，服务端会读）
        write_gps_photo(photos / "IMG_0001.jpg", 31.23, 121.47)

        lib = PhotoLibrary(photos, tmp_path / "work" / "files")
        lib.refresh()
        rows = lib.rows()
        located = {r["name"]: r for r in rows["photos"]}
        pending = {r["name"]: r for r in rows["pending"]}
        assert "IMG_0001.jpg" in located
        assert "IMG_0001.jpeg" in pending
        # 跨类不折叠
        assert "dup_of" not in pending["IMG_0001.jpeg"]
        assert "dup_of" not in located["IMG_0001.jpg"]

    def test_导出不受去重影响(self, tmp_path):
        """去重只影响网页显示 —— CLI 导出走 collect_photos，与库无关。

        collect_photos 只收**有 GPS** 的照片（无定位的不进导出），
        所以这里要给两份都写上坐标。
        """
        from photonmap.cli import collect_photos

        photos = tmp_path / "照片"
        photos.mkdir()
        image = _real_photo()
        image.save(photos / "IMG_0001.jpg")
        image.save(photos / "IMG_0001.jpeg")
        write_gps_photo(photos / "IMG_0001.jpg", 31.23, 121.47)
        write_gps_photo(photos / "IMG_0001.jpeg", 31.23, 121.47)

        found, _ = collect_photos(photos)
        assert len(found) == 2, f"导出不该丢照片：{[p.name for p in found]}"
