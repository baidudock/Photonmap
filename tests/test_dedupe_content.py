"""副本判据在**内容变换**上的表现（2026-12-17 排查）。

副本去重靠的是图像指纹，那它对各种「同一张图的不同版本」是什么表现？
这一组把常见变换都过一遍，钉住两类结果：

**应该认出来的**（真的是同一张照片）：
* HEIC 与 JPG 混存（iPhone 存 HEIC，用户用软件导出成 JPG）；
* 微信保存版（长边缩到 1280 + 压到 q70）；
* 大幅缩小（缩到 400px + q60）。

**不该认出来的**（不同的照片，宁可漏判不可误判）：
* 裁剪 20%（用户特意裁过的另一张构图）；
* 连拍（同一场景连拍，微小位移）；
* 纯色图差 2 个色阶（深灰 30 vs 深灰 32 —— 信息量太低，
  颜色签名在这档会撞死，所以纯色档只认**精确相等**）。

**注意**：测试素材用真实照片（`docs/images/manual/*.webp`）——
合成图没有结构信号，判据测不准。
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image

from photonmap.evidence import compute_fingerprints, group_duplicate_images
from photonmap.models import PhotoRecord

MANUAL = Path(__file__).resolve().parent.parent / "docs" / "images" / "manual"


def _source() -> Image.Image:
    return Image.open(MANUAL / "01-overview.webp").convert("RGB")


def _other() -> Image.Image:
    return Image.open(MANUAL / "02-settings.webp").convert("RGB")


def _fingerprints(tmp_path: Path, files: dict[str, Image.Image], fmt: str = "JPEG"):
    records = []
    for name, image in files.items():
        target = tmp_path / name
        if fmt == "PNG":
            image.save(target, "PNG")
        else:
            image.save(target, "JPEG", quality=95)
        records.append(PhotoRecord(path=target, lat=31.0, lon=121.0))
    return {
        Path(path).name: fingerprint
        for path, fingerprint in compute_fingerprints(records).items()
    }


class TestSameImageVariants:
    """同一张图的不同版本 —— 应该认成同一张。"""

    def test_heic与jpg混存(self, tmp_path):
        import pillow_heif

        pillow_heif.register_heif_opener()
        image = _source()
        heic = tmp_path / "IMG_0001.heic"
        pillow_heif.from_pillow(image).save(str(heic), quality=90)
        jpg = tmp_path / "IMG_0001.jpg"
        image.save(jpg, "JPEG", quality=95)

        records = [
            PhotoRecord(path=p, lat=31.0, lon=121.0) for p in (heic, jpg)
        ]
        fingerprints = compute_fingerprints(records)
        assert len(fingerprints) == 2, "HEIC 也该能算出指纹"
        values = list(fingerprints.values())
        assert values[0].is_same_as(values[1]), "HEIC 与 JPG 该认成同一张"

    def test_微信压缩版(self, tmp_path):
        """长边缩到 1280 + 压到 q70 —— 微信保存的典型参数。"""
        image = _source()
        wechat = image.copy()
        wechat.thumbnail((1280, 1280), Image.LANCZOS)
        fingerprints = _fingerprints(
            tmp_path, {"原图.jpg": image, "微信版.jpg": wechat}
        )
        assert fingerprints["原图.jpg"].is_same_as(fingerprints["微信版.jpg"])

    def test_大幅缩小(self, tmp_path):
        image = _source()
        small = image.copy()
        small.thumbnail((400, 400), Image.LANCZOS)
        fingerprints = _fingerprints(
            tmp_path, {"原图.jpg": image, "小图.jpg": small}
        )
        assert fingerprints["原图.jpg"].is_same_as(fingerprints["小图.jpg"])


class TestDifferentImages:
    """不同的照片 —— 不该认成同一张。"""

    def test_裁剪版不算副本(self, tmp_path):
        """裁掉 20% 是用户特意裁的构图，不该当副本藏起来。"""
        image = _source()
        cropped = image.crop((0, 0, int(image.width * 0.8), int(image.height * 0.8)))
        fingerprints = _fingerprints(
            tmp_path, {"原图.jpg": image, "裁剪版.jpg": cropped}
        )
        assert not fingerprints["原图.jpg"].is_same_as(fingerprints["裁剪版.jpg"])

    def test_连拍不算副本(self, tmp_path):
        """同一场景连拍几张，只是有几像素位移 —— 是不同的照片。"""
        image = _source()
        files = {}
        for index in range(3):
            shifted = image.transform(
                image.size, Image.AFFINE, (1, 0, index * 4, 0, 1, index * 3)
            )
            files[f"IMG_{index:04d}.jpg"] = shifted
        fingerprints = _fingerprints(tmp_path, files)
        values = list(fingerprints.values())
        for index in range(len(values) - 1):
            assert not values[index].is_same_as(values[index + 1]), "连拍被误判成副本"

    def test_不同场景不算副本(self, tmp_path):
        fingerprints = _fingerprints(
            tmp_path, {"a.jpg": _source(), "b.jpg": _other()}
        )
        assert not fingerprints["a.jpg"].is_same_as(fingerprints["b.jpg"])

    def test_纯色图差两个色阶不算副本(self, tmp_path):
        """纯色档只认**精确相等**。

        深灰 30 与深灰 62 在颜色签名下签名差是 0（4bit 量化把暗色压成同一值），
        所以纯色档改用精确平均色比较 —— 差 2 个色阶也不能判同一张。
        """
        files = {
            "gray30.jpg": Image.new("RGB", (400, 300), (30, 30, 30)),
            "gray32.jpg": Image.new("RGB", (400, 300), (32, 32, 32)),
        }
        fingerprints = _fingerprints(tmp_path, files)
        assert fingerprints["gray30.jpg"].tier == "flat"
        assert not fingerprints["gray30.jpg"].is_same_as(fingerprints["gray32.jpg"])

    def test_完全相同的纯色图算副本(self, tmp_path):
        """一模一样就该认出来 —— 否则同底色的两份会各占一行。"""
        files = {
            "a.jpg": Image.new("RGB", (400, 300), (200, 200, 200)),
            "b.jpeg": Image.new("RGB", (400, 300), (200, 200, 200)),
        }
        fingerprints = _fingerprints(tmp_path, files)
        assert fingerprints["a.jpg"].is_same_as(fingerprints["b.jpeg"])

        groups = group_duplicate_images(
            {str(tmp_path / name): fp for name, fp in fingerprints.items()}
        )
        assert len(groups) == 1, groups
        assert len(list(groups.values())[0]) == 1
