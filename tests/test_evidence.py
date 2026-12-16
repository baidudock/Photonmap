"""不依赖时间的定位证据（体检改进 ②③④）。

时间推断有个前提：拍摄时间可信。截图、转发件、下载件的时间只是流转时刻，
拿它们当锚点会把周围可信的照片一起带偏。

这一组测试钉住四类不依赖时间的证据：
序号连续性、图像副本（感知哈希）、目录线索、人工确认回流。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from photonmap.evidence import (
    LUMA_MAX_DIFF,
    EvidenceIndex,
    compute_fingerprints,
    dhash,
    hamming,
    mean_luma,
    place_tokens,
    sequence_key,
)
from photonmap.models import PhotoRecord


def _record(tmp_path: Path, name: str, lat: float, lon: float, **kwargs) -> PhotoRecord:
    return PhotoRecord(
        path=tmp_path / name,
        lat=lat,
        lon=lon,
        taken_at=kwargs.pop("taken_at", datetime(2024, 5, 1, 12, 0, 0)),
        **kwargs,
    )


class TestSequenceKey:
    def test_取末段数字(self):
        assert sequence_key(Path("IMG_1234.jpg")).sequence == 1234
        assert sequence_key(Path("PXL_20240315_1234.jpg")).sequence == 1234

    def test_前缀区分不同设备(self):
        assert sequence_key(Path("IMG_1234.jpg")).prefix == "IMG"
        assert sequence_key(Path("DSC_1234.jpg")).prefix == "DSC"

    def test_没有序号的文件名返回_none(self):
        assert sequence_key(Path("微信图片_20240501.jpg")) is None


class TestPlaceTokens:
    def test_剔除日期(self):
        assert place_tokens("20240501") == []

    def test_剔除节日词(self):
        assert place_tokens("2024五一云南") == ["云南"]

    def test_保留地名(self):
        assert "西湖" in place_tokens("西湖 vacation")

    def test_剔除常见非地名词(self):
        assert place_tokens("照片导出") == []

    def test_剥离尾部修饰词(self):
        """「西湖之旅」不剥的话整词丢给 geocode，外网基本查不到。"""
        assert place_tokens("西湖之旅") == ["西湖"]
        assert place_tokens("云南行程") == ["云南"]
        assert place_tokens("巴黎游记") == ["巴黎"]
        assert place_tokens("四川风光") == ["四川"]

    def test_剥离数字日游后缀(self):
        assert place_tokens("大理三日游") == ["大理"]
        assert place_tokens("新疆十日游") == ["新疆"]

    def test_剥过头宁可不剥(self):
        """「郊游」剥成「郊」就废了——剩余不足 2 字要保留原词。"""
        assert place_tokens("郊游") == ["郊游"]
        # 「太行山」以「山」结尾不受单字后缀影响
        assert place_tokens("太行山") == ["太行山"]

    def test_剥离前缀修饰词(self):
        assert place_tokens("我的西藏行") == ["西藏"]

    def test_常见旅行目录名剥出真地名(self):
        """按真实目录名验证——修饰词必须剥干净。"""
        cases = {
            "杭州西湖一日游": ["杭州西湖"],
            "海南环岛游": ["海南"],
            "日本京都之旅": ["日本京都"],
            "2024五一云南游": ["云南"],
            "国庆北京游": ["北京"],
            "三亚度假": ["三亚"],
            "成都美食": ["成都"],
            "香港购物": ["香港"],
        }
        for name, expected in cases.items():
            assert place_tokens(name) == expected, f"{name!r} 剥词结果不对"

    def test_非地名目录整词丢弃不剥成怪词(self):
        """单字后缀曾把「毕业旅行」削成「毕业旅」——怪词会骗 geocode，宁可丢弃。"""
        for name in (
            "毕业旅行", "家庭出游", "公司团建", "周末郊游", "宝宝周岁",
            "2023春节回家", "手机相册", "微信图片", "照片备份",
            "旅行", "行李",
        ):
            assert place_tokens(name) == [], f"{name!r} 不该产生地名 token"

    def test_真地名不被误伤(self):
        """单字后缀「游/行」不能误伤本身带这些字的地名。"""
        for name in ("太行山", "西湖", "南京", "厦门", "大理", "宜昌",
                     "上海迪士尼", "厦门鼓浪屿"):
            assert place_tokens(name) == [name], f"{name!r} 被误剥"


class TestDHash:
    def test_同一张图哈希相同(self, tmp_path):
        from PIL import Image

        path = tmp_path / "a.png"
        Image.new("RGB", (100, 80), (200, 30, 60)).save(path)
        from photonmap.imaging import open_image

        with open_image(path) as img:
            first = dhash(img)
        with open_image(path) as img:
            second = dhash(img)
        assert first == second
        assert hamming(first, second) == 0

    def test_缩放后哈希仍接近(self, tmp_path):
        """改过尺寸的同一张图，哈希距离应仍在阈值内。"""
        from PIL import Image

        img = Image.new("RGB", (200, 160), (10, 200, 90))
        for x in range(0, 200, 7):
            for y in range(0, 160, 5):
                img.putpixel((x, y), (250, 20, 20))
        big = tmp_path / "big.png"
        small = tmp_path / "small.png"
        img.save(big)
        img.resize((80, 64)).save(small)

        from photonmap.imaging import open_image

        with open_image(big) as im:
            a = dhash(im)
        with open_image(small) as im:
            b = dhash(im)
        assert hamming(a, b) <= 8

    def test_不同图哈希差得远(self, tmp_path):
        """内容完全不同的两张图，哈希距离要大。"""
        from PIL import Image

        left = tmp_path / "l.png"
        right = tmp_path / "r.png"
        img = Image.new("RGB", (64, 64), (0, 0, 0))
        for x in range(64):
            for y in range(64):
                img.putpixel((x, y), (255, 0, 0) if x < 32 else (0, 255, 0))
        img.save(left)
        # 竖条纹 vs 横条纹：相邻像素的明暗关系正好相反
        other = Image.new("RGB", (64, 64), (0, 0, 0))
        for x in range(64):
            for y in range(64):
                other.putpixel((x, y), (255, 0, 0) if y < 32 else (0, 255, 0))
        other.save(right)
        from photonmap.imaging import open_image

        with open_image(left) as im:
            a = dhash(im)
        with open_image(right) as im:
            b = dhash(im)
        assert hamming(a, b) > 8

    def test_纯色图哈希相同但亮度不同(self, tmp_path):
        """dHash 的已知局限：纯色图的哈希恒为 0。

        所以副本匹配必须再比平均亮度，否则全黑图和全白图
        会被误判成同一张。
        """
        from PIL import Image

        black = tmp_path / "b.png"
        white = tmp_path / "w.png"
        Image.new("RGB", (64, 64), (0, 0, 0)).save(black)
        Image.new("RGB", (64, 64), (255, 255, 255)).save(white)
        from photonmap.imaging import open_image

        with open_image(black) as im:
            black_hash = dhash(im)
            black_luma = mean_luma(im)
        with open_image(white) as im:
            white_hash = dhash(im)
            white_luma = mean_luma(im)

        assert hamming(black_hash, white_hash) == 0  # 哈希分不开
        assert abs(black_luma - white_luma) > LUMA_MAX_DIFF  # 亮度分得开


class TestEvidenceIndex:
    def test_序号连续给出候选(self, tmp_path):
        """IMG_1235 与 IMG_1234 是连拍：即使时间完全不对，也能定位。"""
        located = [_record(tmp_path, "IMG_1234.jpg", 31.0, 121.0)]
        target = _record(tmp_path, "IMG_1235.jpg", 0.0, 0.0,
                         taken_at=datetime(1999, 1, 1))
        index = EvidenceIndex(located)
        candidates = index.suggest(target)
        assert candidates
        seq = [c for c in candidates if c.kind == "sequence"]
        assert seq, "应该给出序号候选"
        assert seq[0].lat == 31.0
        assert seq[0].confidence == "很可能"

    def test_序号差太远不给出候选(self, tmp_path):
        located = [_record(tmp_path, "IMG_1000.jpg", 31.0, 121.0)]
        target = _record(tmp_path, "IMG_9999.jpg", 0.0, 0.0)
        index = EvidenceIndex(located)
        candidates = [c for c in index.suggest(target) if c.kind == "sequence"]
        assert not candidates

    def test_不同前缀的相同序号不算连拍(self, tmp_path):
        located = [_record(tmp_path, "DSC_1234.jpg", 31.0, 121.0)]
        target = _record(tmp_path, "IMG_1235.jpg", 0.0, 0.0)
        index = EvidenceIndex(located)
        candidates = [c for c in index.suggest(target) if c.kind == "sequence"]
        assert not candidates

    def test_同目录给出候选(self, tmp_path):
        folder = tmp_path / "云南"
        folder.mkdir()
        located = [
            PhotoRecord(path=folder / "a.jpg", lat=31.0, lon=121.0),
            PhotoRecord(path=folder / "b.jpg", lat=31.001, lon=121.001),
        ]
        target = PhotoRecord(path=folder / "c.jpg", lat=0.0, lon=0.0)
        index = EvidenceIndex(located)
        candidates = [c for c in index.suggest(target) if c.kind == "folder"]
        assert candidates
        assert candidates[0].confidence == "很可能"

    def test_同目录但散得太开不给候选(self, tmp_path):
        """同一个文件夹混了两次出行（相距几百公里）时不能给位置。"""
        folder = tmp_path / "mix"
        folder.mkdir()
        located = [
            PhotoRecord(path=folder / "a.jpg", lat=31.0, lon=121.0),
            PhotoRecord(path=folder / "b.jpg", lat=39.9, lon=116.4),
        ]
        target = PhotoRecord(path=folder / "c.jpg", lat=0.0, lon=0.0)
        index = EvidenceIndex(located)
        candidates = [c for c in index.suggest(target) if c.kind == "folder"]
        assert not candidates

    def test_目录名地名线索(self, tmp_path):
        folder = tmp_path / "云南"
        folder.mkdir()
        target = PhotoRecord(path=folder / "x.jpg", lat=0.0, lon=0.0)
        index = EvidenceIndex(located=[], place_resolver=lambda t: (25.0, 101.0))
        candidates = [c for c in index.suggest(target) if c.kind == "place_name"]
        assert candidates, "目录名地名应该给出候选"
        assert "云南" in candidates[0].source_name
        assert candidates[0].lat == 25.0
        # 地名候选与「同目录」是两种证据：不能混在 folder 里
        assert not [c for c in index.suggest(target) if c.kind == "folder"]

    def test_人工确认回流给候选(self, tmp_path):
        folder = tmp_path / "trip"
        folder.mkdir()
        located = [
            PhotoRecord(path=folder / "a.jpg", lat=31.0, lon=121.0, source="sidecar"),
            PhotoRecord(path=folder / "b.jpg", lat=31.002, lon=121.002, source="sidecar"),
        ]
        target = PhotoRecord(path=folder / "c.jpg", lat=0.0, lon=0.0)
        index = EvidenceIndex(located)
        candidates = [c for c in index.suggest(target) if c.kind == "anchor"]
        assert candidates
        assert candidates[0].confidence == "很可能"
        assert 30.9 < candidates[0].lat < 31.1

    def test_人工确认用中位数抗离群(self, tmp_path):
        """一个跑偏的锚点不该把中位数带偏。"""
        folder = tmp_path / "trip"
        folder.mkdir()
        located = [
            PhotoRecord(path=folder / "a.jpg", lat=31.0, lon=121.0, source="sidecar"),
            PhotoRecord(path=folder / "b.jpg", lat=31.001, lon=121.0, source="sidecar"),
            PhotoRecord(path=folder / "c.jpg", lat=31.002, lon=121.0, source="sidecar"),
            PhotoRecord(path=folder / "d.jpg", lat=45.0, lon=120.0, source="sidecar"),
        ]
        target = PhotoRecord(path=folder / "e.jpg", lat=0.0, lon=0.0)
        index = EvidenceIndex(located)
        candidates = [c for c in index.suggest(target) if c.kind == "anchor"]
        assert candidates
        assert 30.9 < candidates[0].lat < 31.1, candidates[0].lat

    def test_图像副本继承位置(self, tmp_path):
        """同一张图，一份带 GPS 一份没带——位置直接继承。

        素材用**自然感的渐变 + 噪声**：早先这个测试用的是
        「绿底红点阵」那种高频规则纹理，结果缩放后结构必然走样
        （点阵缩放一半，结构距离从 0 涨到 0.83），
        dHash 与颜色签名在纹理图上也完全失效——
        实测两张**不同的**点阵图 dHash 距离 0、颜色签名差 0。
        这类图识别不了是信息论极限，不是判据写错了。
        """
        import math
        import random

        from PIL import Image

        rng = random.Random(11)
        img = Image.new("RGB", (160, 120))
        pixels = img.load()
        for y in range(120):
            for x in range(160):
                wave = 0.5 + 0.5 * math.sin(x / 21.0) * math.cos(y / 17.0)
                pixels[x, y] = (
                    min(255, max(0, int(60 + 150 * wave + rng.randrange(-10, 11)))),
                    min(255, max(0, int(90 + 90 * wave + rng.randrange(-10, 11)))),
                    min(255, max(0, int(140 + 70 * wave + rng.randrange(-10, 11)))),
                )
        with_gps = tmp_path / "IMG_1.jpg"
        without = tmp_path / "IMG_2.jpg"
        img.save(with_gps)
        img.resize((80, 60)).save(without)

        located = [PhotoRecord(path=with_gps, lat=31.0, lon=121.0)]
        target = PhotoRecord(path=without, lat=0.0, lon=0.0)
        fingerprints = compute_fingerprints(located + [target])
        index = EvidenceIndex(located, fingerprints=fingerprints)
        candidates = [c for c in index.suggest(target) if c.kind == "duplicate"]
        assert candidates, "应该认出这是同一张图"
        assert candidates[0].lat == 31.0
        assert candidates[0].confidence == "很可能"

    def test_完全不同的图不会误判成副本(self, tmp_path):
        from PIL import Image

        left = tmp_path / "IMG_1.jpg"
        right = tmp_path / "IMG_2.jpg"
        Image.new("RGB", (80, 60), (0, 0, 0)).save(left)
        Image.new("RGB", (80, 60), (255, 255, 255)).save(right)
        located = [PhotoRecord(path=left, lat=31.0, lon=121.0)]
        target = PhotoRecord(path=right, lat=0.0, lon=0.0)
        fingerprints = compute_fingerprints(located + [target])
        index = EvidenceIndex(located, fingerprints=fingerprints)
        candidates = [c for c in index.suggest(target) if c.kind == "duplicate"]
        assert not candidates

    def test_自然照片不同则不判副本_相同则判副本(self, tmp_path):
        """用自然图像（渐变+噪声）验证：不同照片分得开，同一张缩放版分不开。

        这是副本匹配最容易出错的地方——颜色签名相近但内容不同的两张图
        不能被判成同一张，而同一张的缩放版必须被认出来。
        """
        import math
        import random

        def natural(path: Path, base: tuple[int, int, int], seed: int) -> Path:
            rng = random.Random(seed)
            img = Image.new("RGB", (320, 240))
            pixels = img.load()
            for y in range(240):
                for x in range(320):
                    wave = 0.5 + 0.5 * math.sin((x + seed * 20) / 40.0) * math.cos(y / 35.0)
                    pixels[x, y] = (
                        min(255, max(0, int(base[0] * wave + rng.randrange(-8, 9)))),
                        min(255, max(0, int(base[1] * wave + rng.randrange(-8, 9)))),
                        min(255, max(0, int(base[2] * wave + rng.randrange(-8, 9)))),
                    )
            img.save(path, "JPEG")
            return path

        from PIL import Image

        first = natural(tmp_path / "IMG_1.jpg", (200, 120, 60), 1)
        second = natural(tmp_path / "IMG_2.jpg", (60, 120, 200), 2)
        scaled = tmp_path / "IMG_3.jpg"
        Image.open(first).resize((160, 120)).save(scaled)

        records = [PhotoRecord(path=p, lat=0.0, lon=0.0) for p in (first, second, scaled)]
        fingerprints = compute_fingerprints(records)
        fp_first = fingerprints[str(first)]
        fp_second = fingerprints[str(second)]
        fp_scaled = fingerprints[str(scaled)]

        assert not fp_first.is_same_as(fp_second), "不同的自然照片不该判成同一张"
        assert fp_first.is_same_as(fp_scaled), "同一张的缩放版应该判成同一张"
        assert fp_first.confidence_of_match(fp_scaled) == "很可能"


class Test纯色图:
    """纯色图是最容易骗过颜色签名的场景（2026-12-16 实测）。

    颜色签名把每通道量化成 4 档，**所有暗色都被压成同一个值**：
    深灰 30 与深灰 62 的颜色签名差是 0，会被误判成同一张。
    """

    def test_不同深色不被判成同一张(self, tmp_path):
        from PIL import Image

        dark = tmp_path / "dark.jpg"
        darker = tmp_path / "darker.jpg"
        Image.new("RGB", (120, 90), (30, 30, 30)).save(dark)
        Image.new("RGB", (120, 90), (62, 62, 62)).save(darker)

        records = [
            PhotoRecord(path=dark, lat=0.0, lon=0.0),
            PhotoRecord(path=darker, lat=0.0, lon=0.0),
        ]
        fingerprints = compute_fingerprints(records)
        fp_dark = fingerprints[str(dark)]
        fp_darker = fingerprints[str(darker)]

        assert fp_dark.tier == "flat", "纯色图应该落在 flat 档"
        assert not fp_dark.is_same_as(fp_darker), "深灰 30 与深灰 62 不是同一张"

    def test_纯色图缩放版仍判同一张(self, tmp_path):
        from PIL import Image

        solid = tmp_path / "solid.jpg"
        scaled = tmp_path / "scaled.jpg"
        Image.new("RGB", (120, 90), (30, 30, 30)).save(solid)
        Image.new("RGB", (120, 90), (30, 30, 30)).resize((60, 45)).save(scaled)

        records = [
            PhotoRecord(path=solid, lat=0.0, lon=0.0),
            PhotoRecord(path=scaled, lat=0.0, lon=0.0),
        ]
        fingerprints = compute_fingerprints(records)
        assert fingerprints[str(solid)].is_same_as(fingerprints[str(scaled)])

    def test_相邻纯色不被判成同一张(self, tmp_path):
        """RGB(30,90,160) 与 RGB(31,91,161) 只差 1 个色阶——也得分开。"""
        from PIL import Image

        first = tmp_path / "a.jpg"
        second = tmp_path / "b.jpg"
        Image.new("RGB", (120, 90), (30, 90, 160)).save(first)
        Image.new("RGB", (120, 90), (31, 91, 161)).save(second)

        records = [
            PhotoRecord(path=first, lat=0.0, lon=0.0),
            PhotoRecord(path=second, lat=0.0, lon=0.0),
        ]
        fingerprints = compute_fingerprints(records)
        assert not fingerprints[str(first)].is_same_as(fingerprints[str(second)])


class Test规则纹理:
    """高频规则纹理（点阵、条纹）识别不了，这是信息论极限。

    实测：两张**不同的**点阵图 dHash 距离 0、颜色签名差 0；
    缩放后的点阵结构距离高达 0.83（走样）。
    所以这类图一律不判同一张——宁可漏判，不可误判。
    """

    def test_纹理缩放版不判同一张(self, tmp_path):
        from PIL import Image

        def pattern(size: tuple[int, int]) -> Image.Image:
            img = Image.new("RGB", size, (30, 180, 90))
            for x in range(0, size[0], 5):
                for y in range(0, size[1], 3):
                    img.putpixel((x, y), (200, 30, 30))
            return img

        big = tmp_path / "big.jpg"
        small = tmp_path / "small.jpg"
        pattern((120, 90)).save(big)
        pattern((60, 45)).save(small)

        records = [
            PhotoRecord(path=big, lat=0.0, lon=0.0),
            PhotoRecord(path=small, lat=0.0, lon=0.0),
        ]
        fingerprints = compute_fingerprints(records)
        fp_big = fingerprints[str(big)]
        fp_small = fingerprints[str(small)]

        assert fp_big.is_texture, "点阵图应该被识别成高频纹理"
        assert not fp_big.is_same_as(fp_small), "走样图不该判成同一张"

    def test_自然图不被误判成纹理(self, tmp_path):
        """自然照片的相邻格子高度相关，不能被当成纹理图。"""
        import math
        import random

        from PIL import Image

        rng = random.Random(3)
        img = Image.new("RGB", (160, 120))
        pixels = img.load()
        for y in range(120):
            for x in range(160):
                wave = 0.5 + 0.5 * math.sin(x / 20.0) * math.cos(y / 16.0)
                pixels[x, y] = (
                    min(255, max(0, int(50 + 160 * wave + rng.randrange(-8, 9)))),
                    min(255, max(0, int(80 + 100 * wave + rng.randrange(-8, 9)))),
                    min(255, max(0, int(130 + 80 * wave + rng.randrange(-8, 9)))),
                )
        path = tmp_path / "natural.jpg"
        img.save(path, "JPEG")

        fingerprints = compute_fingerprints([PhotoRecord(path=path, lat=0.0, lon=0.0)])
        fp = fingerprints[str(path)]
        assert not fp.is_texture, "自然照片不该被当成规则纹理"
        assert fp.tier == "normal"


class TestComputeHashes:
    def test_解不开的文件被跳过(self, tmp_path):
        bad = tmp_path / "bad.jpg"
        bad.write_bytes(b"not an image")
        record = PhotoRecord(path=bad, lat=1.0, lon=2.0)
        assert compute_fingerprints([record]) == {}


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
