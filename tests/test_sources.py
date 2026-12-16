"""来源判别与时间可信度分级（体检改进 ①）。

照片的时间并不总是可信：截图的时间是截屏时刻、微信转发件的时间是
接收时刻、下载件的时间是下载时刻。拿这些时间去推断位置，
不但自己错，还会把周围可信的照片一起带偏。

这一组测试钉住判别规则与时间可信度的分级。
"""

from __future__ import annotations

import pytest

from photonmap.sources import (
    SourceKind,
    TimeTrust,
    classify,
    extract_sequence,
)


class TestSourceKindDetection:
    def test_相机原片(self):
        for name in ("IMG_1234.jpg", "DSC00001.jpg", "PXL_20240315_1234.jpg"):
            info = classify(name, has_exif_time=True)
            assert info.kind is SourceKind.CAMERA, name

    def test_截图(self):
        for name in ("Screenshot_20240501-120000.png", "屏幕截图_20240501.png",
                     "截图_2024.png", "Screen Shot 2024.png"):
            info = classify(name, has_exif_time=True)
            assert info.kind is SourceKind.SCREENSHOT, name

    def test_转发件(self):
        for name in ("微信图片_20240501_120000.jpg", "mmexport_1714567890.jpg",
                     "wx_camera_1714567890.jpg", "QQ图片_2024.jpg"):
            info = classify(name, has_exif_time=True)
            assert info.kind is SourceKind.FORWARDED, name

    def test_下载件(self):
        for name in ("download_2024.jpg", "下载_照片.jpg"):
            info = classify(name, has_exif_time=True)
            assert info.kind is SourceKind.DOWNLOADED, name

    def test_修图软件字段优先于文件名(self):
        """Software 字段比文件名可靠：美图导出的文件可能叫 IMG_1234。"""
        info = classify("IMG_1234.jpg", software="美图秀秀", has_exif_time=True)
        assert info.kind is SourceKind.EDITED

    def test_转发软件字段(self):
        info = classify("IMG_1234.jpg", software="WeChat", has_exif_time=True)
        assert info.kind is SourceKind.FORWARDED

    def test_exif_有相机型号也算原片(self):
        info = classify("unknown_name.jpg", model="iPhone 15 Pro", has_exif_time=True)
        assert info.kind is SourceKind.CAMERA

    def test_认不出来就是_unknown(self):
        info = classify("mystery.jpg", has_exif_time=True)
        assert info.kind is SourceKind.UNKNOWN


class TestTimeTrust:
    def test_相机原片有_exif_时间是高可信(self):
        info = classify("IMG_1234.jpg", has_exif_time=True)
        assert info.time_trust is TimeTrust.HIGH
        assert info.time_trust.usable

    def test_相机原片只有文件名时间是中可信(self):
        info = classify("IMG_1234.jpg", has_filename_time=True)
        assert info.time_trust is TimeTrust.MEDIUM
        assert info.time_trust.usable

    def test_转发件时间是低可信且不可用(self):
        info = classify("微信图片_20240501.jpg", has_exif_time=True)
        assert info.time_trust is TimeTrust.LOW
        assert not info.time_trust.usable

    def test_截图时间是低可信且不可用(self):
        info = classify("Screenshot_2024.png", has_exif_time=True)
        assert info.time_trust is TimeTrust.LOW
        assert not info.time_trust.usable

    def test_下载件时间是低可信且不可用(self):
        info = classify("download_x.jpg", has_exif_time=True)
        assert info.time_trust is TimeTrust.LOW
        assert not info.time_trust.usable

    def test_完全没有时间是_none(self):
        info = classify("IMG_1234.jpg")
        assert info.time_trust is TimeTrust.NONE
        assert not info.time_trust.usable

    def test_修图件保留_exif_时间算中可信(self):
        info = classify("IMG_1234.jpg", software="Lightroom", has_exif_time=True)
        assert info.time_trust is TimeTrust.MEDIUM

    def test_认不出来保守算中可信(self):
        info = classify("mystery.jpg", has_exif_time=True)
        assert info.time_trust is TimeTrust.MEDIUM
        assert info.time_trust.usable


class TestExtractSequence:
    def test_取末段数字(self):
        assert extract_sequence("IMG_1234") == 1234
        assert extract_sequence("PXL_20240315_1234") == 1234
        assert extract_sequence("DSC00001") == 1

    def test_没有数字返回_none(self):
        assert extract_sequence("photo") is None


class TestDevice:
    def test_设备标识由_make_与_model_拼成(self):
        info = classify("IMG_1.jpg", make="Apple", model="iPhone 15 Pro",
                        has_exif_time=True)
        assert info.device == "Apple iPhone 15 Pro"

    def test_没有设备信息时为空串(self):
        info = classify("IMG_1.jpg", has_exif_time=True)
        assert info.device == ""


class TestToDict:
    def test_可以序列化(self):
        info = classify("IMG_1234.jpg", make="Canon", has_exif_time=True)
        data = info.to_dict()
        assert data["kind"] == "camera"
        assert data["time_trust"] == "high"
        assert data["device"] == "Canon"

    def test_往返(self):
        from photonmap.sources import SourceInfo

        info = classify("IMG_1234.jpg", has_exif_time=True)
        restored = SourceInfo(
            kind=SourceKind(info.kind),
            time_trust=TimeTrust(info.time_trust),
            reason=info.reason,
            device=info.device,
            sequence=info.sequence,
        )
        assert restored == info


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
