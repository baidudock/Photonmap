"""无 GPS 照片的多证据定位（体检改进 ①②③④ 的端到端场景）。

用户描述的真实痛点：
「没有地理信息的照片，除了根据拍摄时间（有时候往往是不准确的，
因为这些照片有可能是从其他地方导入到手机或电脑的，或者是截屏的，
如果是同一设备拍摄的照片，时间因素就会起很大作用）」

这一组测试覆盖四种典型场景：

1. **同设备原片**：时间可信，按时间推断（原有行为不变）。
2. **转存片**（时间被改写）：时间不可信，改用序号/目录证据。
3. **截图**：时间完全无关，靠目录与图像副本。
4. **副本**：同一张图一份带 GPS 一份没带，直接继承。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from photonmap.evidence import EvidenceIndex
from photonmap.geo import prepare_timeline, time_is_trustworthy
from photonmap.library import PhotoLibrary
from photonmap.models import PhotoRecord
from photonmap.sources import SourceKind, TimeTrust, classify


def _write_photo(path: Path, *, exif_time: datetime | None = None) -> None:
    from PIL import Image

    img = Image.new("RGB", (64, 48), (80, 120, 160))
    if exif_time is None:
        img.save(path, "JPEG")
        return
    exif = img.getexif()
    exif[0x9003] = exif_time.strftime("%Y:%m:%d %H:%M:%S")
    img.save(path, "JPEG", exif=exif)


def _write_with_gps(path: Path, lat: float, lon: float, exif_time: datetime | None) -> None:
    """写一张带 GPS 的照片。

    EXIF 的 GPS 坐标是**度分秒**，所以十进制度要先拆开：
    31.23° → 31°13′48″。
    """
    from PIL import Image

    def to_dms(value: float) -> tuple[float, float, float]:
        deg = int(value)
        rest = (value - deg) * 60
        minute = int(rest)
        second = round((rest - minute) * 60, 4)
        return (float(deg), float(minute), float(second))

    img = Image.new("RGB", (64, 48), (200, 60, 90))
    exif = img.getexif()
    if exif_time is not None:
        exif[0x9003] = exif_time.strftime("%Y:%m:%d %H:%M:%S")
    exif[34853] = {1: "N", 2: to_dms(lat), 3: "E", 4: to_dms(lon)}
    img.save(path, "JPEG", exif=exif)


class TestTimeTrustIntegration:
    def test_同设备原片时间可信(self):
        info = classify("IMG_1234.jpg", make="Apple", model="iPhone 15",
                        has_exif_time=True)
        assert info.kind is SourceKind.CAMERA
        assert info.time_trust is TimeTrust.HIGH
        assert info.time_trust.usable

    def test_转存片时间不可信(self):
        """从别处导入的文件名没有相机前缀，时间也不可信。"""
        info = classify("微信图片_20240501_120000.jpg", has_exif_time=True)
        assert info.time_trust is TimeTrust.LOW

    def test_不可信的照片不进时间线(self):
        """时间不可信的照片不能当时间锚点，否则会把别人带偏。"""
        trustworthy = PhotoRecord(
            path=Path("IMG_1.jpg"), lat=31.0, lon=121.0,
            taken_at=datetime(2024, 5, 1, 12, 0),
            source_info=classify("IMG_1.jpg", has_exif_time=True),
        )
        untrustworthy = PhotoRecord(
            path=Path("微信图片_1.jpg"), lat=31.0, lon=121.0,
            taken_at=datetime(2024, 5, 1, 12, 0),
            source_info=classify("微信图片_1.jpg", has_exif_time=True),
        )
        assert time_is_trustworthy(trustworthy)
        assert not time_is_trustworthy(untrustworthy)

        stamps, photos = prepare_timeline([trustworthy, untrustworthy])
        assert len(photos) == 1
        assert photos[0] is trustworthy

    def test_没判别过来源的记录照旧可用(self):
        """调用方自造的记录不该因为缺判别信息就失去推断能力。"""
        record = PhotoRecord(path=Path("x.jpg"), lat=1.0, lon=2.0,
                             taken_at=datetime(2024, 5, 1))
        assert time_is_trustworthy(record)


class TestEndToEnd:
    def test_同一设备原片靠时间定位(self, tmp_path):
        """场景一：同一台手机连拍，GPS 只在其中一张上，时间能救另一张。"""
        photos = tmp_path / "trip"
        photos.mkdir()
        _write_with_gps(photos / "IMG_1001.jpg", 31.23, 121.47,
                        datetime(2024, 5, 1, 10, 0, 0))
        _write_photo(photos / "IMG_1002.jpg", exif_time=datetime(2024, 5, 1, 10, 5, 0))

        lib = PhotoLibrary(photos, tmp_path / "files")
        lib.refresh()
        snapshot = lib.rows()
        pending = snapshot["pending"]
        assert len(pending) == 1
        assert pending[0]["candidate"], "同设备原片应该能按时间推断出候选"
        assert abs(pending[0]["candidate"]["lat"] - 31.23) < 0.01

    def test_转存片靠序号定位(self, tmp_path):
        """场景二：文件名没有相机前缀、时间也不可信，靠序号连续性。"""
        photos = tmp_path / "mixed"
        photos.mkdir()
        _write_with_gps(photos / "IMG_2001.jpg", 31.23, 121.47, None)
        # 时间被改写成完全错误的日子，来源判别要看出它不可信
        _write_photo(photos / "IMG_2002.jpg", exif_time=datetime(1999, 1, 1, 0, 0))

        lib = PhotoLibrary(photos, tmp_path / "files")
        lib.refresh()
        snapshot = lib.rows()
        pending = snapshot["pending"]
        assert len(pending) == 1
        candidates = pending[0]["candidates"]
        assert candidates, "应该给出候选"
        kinds = {c["kind"] for c in candidates}
        assert "sequence" in kinds, kinds

    def test_截图靠目录定位(self, tmp_path):
        """场景三：截图的时间与拍摄地无关，靠同目录的已定位照片。"""
        folder = tmp_path / "云南行程"
        folder.mkdir()
        _write_with_gps(folder / "photo1.jpg", 25.04, 102.72, None)
        from PIL import Image

        Image.new("RGB", (64, 48), (12, 34, 56)).save(folder / "Screenshot_20240501.png")

        lib = PhotoLibrary(photos_dir := tmp_path, tmp_path / "files")
        lib.refresh()
        snapshot = lib.rows()
        pending = snapshot["pending"]
        assert len(pending) == 1
        candidates = pending[0]["candidates"]
        assert candidates
        kinds = {c["kind"] for c in candidates}
        assert "folder" in kinds, kinds

    def test_副本继承位置(self, tmp_path):
        """场景四：同一张图，一份带 GPS 一份没带。"""
        photos = tmp_path / "dups"
        photos.mkdir()
        from PIL import Image

        img = Image.new("RGB", (120, 90), (40, 180, 90))
        for x in range(0, 120, 6):
            for y in range(0, 90, 4):
                img.putpixel((x, y), (230, 40, 40))
        img.save(photos / "IMG_3001.jpg")
        img.resize((60, 45)).save(photos / "IMG_3002.jpg")

        # 给 IMG_3001 写旁车位置（模拟带过 GPS 的那份）
        from photonmap.locate import write_sidecar

        write_sidecar(photos / "IMG_3001.jpg", 31.23, 121.47)

        lib = PhotoLibrary(photos, tmp_path / "files")
        lib.refresh()
        snapshot = lib.rows()
        pending = snapshot["pending"]
        assert len(pending) == 1
        candidates = pending[0]["candidates"]
        assert candidates
        kinds = {c["kind"] for c in candidates}
        assert "duplicate" in kinds, kinds
        best = pending[0]["candidate"]
        assert abs(best["lat"] - 31.23) < 0.001


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


class TestPlaceNameResolverWiring:
    def test_目录名地名给出候选并标注类型(self, tmp_path):
        """服务层注入 resolver 后，目录名地名要成为独立类型的候选。"""
        folder = tmp_path / "西湖之旅"
        folder.mkdir()
        from PIL import Image

        Image.new("RGB", (64, 48), (12, 34, 56)).save(folder / "Screenshot_20240501.png")

        calls: list[str] = []

        def fake_resolver(token: str) -> tuple[float, float] | None:
            calls.append(token)
            if token == "西湖":
                return (30.24, 120.14)
            return None

        lib = PhotoLibrary(photos_dir := tmp_path, tmp_path / "files",
                           place_resolver=fake_resolver)
        lib.refresh()
        snapshot = lib.rows()
        pending = snapshot["pending"]
        assert len(pending) == 1
        candidates = pending[0]["candidates"]
        matched = [c for c in candidates if c["kind"] == "place_name"]
        assert matched, f"应该有目录地名候选，实际 kinds={[c['kind'] for c in candidates]}"
        assert matched[0]["kind_label"] == "目录地名"
        assert matched[0]["lat"] == 30.24
        assert calls == ["西湖"], f"resolver 只该被调一次（token 级），实际 {calls}"

    def test_没传resolver就没有地名候选(self, tmp_path):
        """CLI / 测试默认不传 resolver：离线环境不该出现地名候选。"""
        folder = tmp_path / "西湖之旅"
        folder.mkdir()
        from PIL import Image

        Image.new("RGB", (64, 48), (12, 34, 56)).save(folder / "Screenshot_20240501.png")

        lib = PhotoLibrary(tmp_path, tmp_path / "files")
        lib.refresh()
        pending = lib.rows()["pending"]
        assert len(pending) == 1
        kinds = {c["kind"] for c in pending[0]["candidates"]}
        assert "place_name" not in kinds, kinds


class TestPlaceNameResolverWiring:
    def test_目录名地名给出候选并标注类型(self, tmp_path):
        """服务层注入 resolver 后，目录名地名要成为独立类型的候选。"""
        folder = tmp_path / "西湖之旅"
        folder.mkdir()
        from PIL import Image

        Image.new("RGB", (64, 48), (12, 34, 56)).save(folder / "Screenshot_20240501.png")

        calls: list[str] = []

        def fake_resolver(token: str) -> tuple[float, float] | None:
            calls.append(token)
            if token == "西湖":
                return (30.24, 120.14)
            return None

        lib = PhotoLibrary(photos_dir := tmp_path, tmp_path / "files",
                           place_resolver=fake_resolver)
        lib.refresh()
        snapshot = lib.rows()
        pending = snapshot["pending"]
        assert len(pending) == 1
        candidates = pending[0]["candidates"]
        matched = [c for c in candidates if c["kind"] == "place_name"]
        assert matched, f"应该有目录地名候选，实际 kinds={[c['kind'] for c in candidates]}"
        assert matched[0]["kind_label"] == "目录地名"
        assert matched[0]["lat"] == 30.24
        assert calls == ["西湖"], f"resolver 只该被调一次（token 级），实际 {calls}"

    def test_没传resolver就没有地名候选(self, tmp_path):
        """CLI / 测试默认不传 resolver：离线环境不该出现地名候选。"""
        folder = tmp_path / "西湖之旅"
        folder.mkdir()
        from PIL import Image

        Image.new("RGB", (64, 48), (12, 34, 56)).save(folder / "Screenshot_20240501.png")

        lib = PhotoLibrary(tmp_path, tmp_path / "files")
        lib.refresh()
        pending = lib.rows()["pending"]
        assert len(pending) == 1
        kinds = {c["kind"] for c in pending[0]["candidates"]}
        assert "place_name" not in kinds, kinds


class TestAiNameCandidates:
    """AI 猜的地名要能作为候选出现，并与目录地名去重。"""

    def test_ai建议变成候选(self, tmp_path):
        """set_ai_suggestions 之后，候选里出现 kind=ai_name。"""
        from PIL import Image

        Image.new("RGB", (64, 48), (12, 34, 56)).save(tmp_path / "Screenshot_20240501.png")
        lib = PhotoLibrary(tmp_path, tmp_path / "files")
        lib.refresh()
        pending = lib.rows()["pending"]
        assert len(pending) == 1
        key = pending[0]["key"]

        lib.set_ai_suggestions(key, [(30.24, 120.14, "西湖")])
        pending = lib.rows()["pending"]
        kinds = {c["kind"] for c in pending[0]["candidates"]}
        assert "ai_name" in kinds, kinds
        matched = [c for c in pending[0]["candidates"] if c["kind"] == "ai_name"]
        assert matched[0]["kind_label"] == "AI 识别地名"
        assert matched[0]["lat"] == 30.24
        assert "西湖" in matched[0]["source_name"]

    def test_ai地名与目录地名合并成一条(self, tmp_path):
        """同一个词经两条链路落到同一处 → 只列一条，来源都写上。"""
        from PIL import Image

        folder = tmp_path / "西湖"
        folder.mkdir()
        Image.new("RGB", (64, 48), (12, 34, 56)).save(folder / "Screenshot_20240501.png")

        # 目录名「西湖」解析到杭州西湖
        lib = PhotoLibrary(
            tmp_path, tmp_path / "files", place_resolver=lambda t: (30.24, 120.14)
        )
        lib.refresh()
        pending = lib.rows()["pending"]
        assert len(pending) == 1
        key = pending[0]["key"]
        place_candidates = [c for c in pending[0]["candidates"] if c["kind"] == "place_name"]
        assert place_candidates, [c["kind"] for c in pending[0]["candidates"]]

        # AI 也猜「西湖」，落到几乎同一个点（差 0.5 公里）
        lib.set_ai_suggestions(key, [(30.235, 120.14, "西湖")])
        pending = lib.rows()["pending"]
        merged = [
            c for c in pending[0]["candidates"]
            if c["kind"] in ("place_name", "ai_name")
        ]
        assert len(merged) == 1, f"应合并成一条，实际 {[(c['kind'], c['source_name']) for c in merged]}"
        assert "另有依据" in merged[0]["source_name"], merged[0]["source_name"]

    def test_离得远的ai地名不合并(self, tmp_path):
        """AI 猜到另一个城市 → 不该被并进目录地名那条。"""
        from PIL import Image

        folder = tmp_path / "西湖"
        folder.mkdir()
        Image.new("RGB", (64, 48), (12, 34, 56)).save(folder / "Screenshot_20240501.png")

        lib = PhotoLibrary(
            tmp_path, tmp_path / "files", place_resolver=lambda t: (30.24, 120.14)
        )
        lib.refresh()
        key = lib.rows()["pending"][0]["key"]
        # 上海外滩：离杭州西湖 160 公里以上
        lib.set_ai_suggestions(key, [(31.24, 121.49, "外滩")])
        pending = lib.rows()["pending"]
        kinds = [c["kind"] for c in pending[0]["candidates"]]
        assert "place_name" in kinds and "ai_name" in kinds, kinds

    def test_清掉ai建议后候选也消失(self, tmp_path):
        """AI 建议是空列表 → 候选回到原样。"""
        from PIL import Image

        Image.new("RGB", (64, 48), (12, 34, 56)).save(tmp_path / "Screenshot_20240501.png")
        lib = PhotoLibrary(tmp_path, tmp_path / "files")
        lib.refresh()
        key = lib.rows()["pending"][0]["key"]
        lib.set_ai_suggestions(key, [(30.24, 120.14, "西湖")])
        assert any(c["kind"] == "ai_name" for c in lib.rows()["pending"][0]["candidates"])
        lib.set_ai_suggestions(key, [])
        kinds = {c["kind"] for c in lib.rows()["pending"][0]["candidates"]}
        assert "ai_name" not in kinds, kinds

    def test_内容没变不重建版本(self, tmp_path):
        """同样的内容再记一次 → 版本号不动，前端不用重绘。"""
        from PIL import Image

        Image.new("RGB", (64, 48), (12, 34, 56)).save(tmp_path / "Screenshot_20240501.png")
        lib = PhotoLibrary(tmp_path, tmp_path / "files")
        lib.refresh()
        key = lib.rows()["pending"][0]["key"]
        assert lib.set_ai_suggestions(key, [(30.24, 120.14, "西湖")]) is True
        version = lib.version
        assert lib.set_ai_suggestions(key, [(30.24, 120.14, "西湖")]) is False
        assert lib.version == version


class TestAiNameCandidates:
    """AI 猜的地名要能作为候选出现，并与目录地名去重。"""

    def test_ai建议变成候选(self, tmp_path):
        """set_ai_suggestions 之后，候选里出现 kind=ai_name。"""
        from PIL import Image

        Image.new("RGB", (64, 48), (12, 34, 56)).save(tmp_path / "Screenshot_20240501.png")
        lib = PhotoLibrary(tmp_path, tmp_path / "files")
        lib.refresh()
        pending = lib.rows()["pending"]
        assert len(pending) == 1
        key = pending[0]["key"]

        lib.set_ai_suggestions(key, [(30.24, 120.14, "西湖")])
        pending = lib.rows()["pending"]
        kinds = {c["kind"] for c in pending[0]["candidates"]}
        assert "ai_name" in kinds, kinds
        matched = [c for c in pending[0]["candidates"] if c["kind"] == "ai_name"]
        assert matched[0]["kind_label"] == "AI 识别地名"
        assert matched[0]["lat"] == 30.24
        assert "西湖" in matched[0]["source_name"]

    def test_ai地名与目录地名合并成一条(self, tmp_path):
        """同一个词经两条链路落到同一处 → 只列一条，来源都写上。"""
        from PIL import Image

        folder = tmp_path / "西湖"
        folder.mkdir()
        Image.new("RGB", (64, 48), (12, 34, 56)).save(folder / "Screenshot_20240501.png")

        # 目录名「西湖」解析到杭州西湖
        lib = PhotoLibrary(
            tmp_path, tmp_path / "files", place_resolver=lambda t: (30.24, 120.14)
        )
        lib.refresh()
        pending = lib.rows()["pending"]
        assert len(pending) == 1
        key = pending[0]["key"]
        place_candidates = [c for c in pending[0]["candidates"] if c["kind"] == "place_name"]
        assert place_candidates, [c["kind"] for c in pending[0]["candidates"]]

        # AI 也猜「西湖」，落到几乎同一个点（差 0.5 公里）
        lib.set_ai_suggestions(key, [(30.235, 120.14, "西湖")])
        pending = lib.rows()["pending"]
        merged = [
            c for c in pending[0]["candidates"]
            if c["kind"] in ("place_name", "ai_name")
        ]
        assert len(merged) == 1, f"应合并成一条，实际 {[(c['kind'], c['source_name']) for c in merged]}"
        assert "另有依据" in merged[0]["source_name"], merged[0]["source_name"]

    def test_离得远的ai地名不合并(self, tmp_path):
        """AI 猜到另一个城市 → 不该被并进目录地名那条。"""
        from PIL import Image

        folder = tmp_path / "西湖"
        folder.mkdir()
        Image.new("RGB", (64, 48), (12, 34, 56)).save(folder / "Screenshot_20240501.png")

        lib = PhotoLibrary(
            tmp_path, tmp_path / "files", place_resolver=lambda t: (30.24, 120.14)
        )
        lib.refresh()
        key = lib.rows()["pending"][0]["key"]
        # 上海外滩：离杭州西湖 160 公里以上
        lib.set_ai_suggestions(key, [(31.24, 121.49, "外滩")])
        pending = lib.rows()["pending"]
        kinds = [c["kind"] for c in pending[0]["candidates"]]
        assert "place_name" in kinds and "ai_name" in kinds, kinds

    def test_清掉ai建议后候选也消失(self, tmp_path):
        """AI 建议是空列表 → 候选回到原样。"""
        from PIL import Image

        Image.new("RGB", (64, 48), (12, 34, 56)).save(tmp_path / "Screenshot_20240501.png")
        lib = PhotoLibrary(tmp_path, tmp_path / "files")
        lib.refresh()
        key = lib.rows()["pending"][0]["key"]
        lib.set_ai_suggestions(key, [(30.24, 120.14, "西湖")])
        assert any(c["kind"] == "ai_name" for c in lib.rows()["pending"][0]["candidates"])
        lib.set_ai_suggestions(key, [])
        kinds = {c["kind"] for c in lib.rows()["pending"][0]["candidates"]}
        assert "ai_name" not in kinds, kinds

    def test_内容没变不重建版本(self, tmp_path):
        """同样的内容再记一次 → 版本号不动，前端不用重绘。"""
        from PIL import Image

        Image.new("RGB", (64, 48), (12, 34, 56)).save(tmp_path / "Screenshot_20240501.png")
        lib = PhotoLibrary(tmp_path, tmp_path / "files")
        lib.refresh()
        key = lib.rows()["pending"][0]["key"]
        assert lib.set_ai_suggestions(key, [(30.24, 120.14, "西湖")]) is True
        version = lib.version
        assert lib.set_ai_suggestions(key, [(30.24, 120.14, "西湖")]) is False
        assert lib.version == version
