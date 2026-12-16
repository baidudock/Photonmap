"""从照片 EXIF 中提取 GPS 坐标、拍摄时间与海拔。

GPS 在 EXIF 里以「度分秒」（DMS）存放，例如 (31, 14, 24.5)，
并带 N/S、E/W 方向标记，需要还原成十进制度（南纬、西经为负）。
"""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass
from datetime import datetime, time
from pathlib import Path

from PIL import ExifTags

from .imaging import HEIF_AVAILABLE, extract_livp_video, open_image
from .models import PhotoRecord
from .scanner import VIDEO_EXTENSIONS
from .sources import classify
from .video_meta import read_video_location, read_video_location_bytes

log = logging.getLogger(__name__)

# EXIF GPS IFD 内的标签号
_GPS_LAT_REF = 1
_GPS_LAT = 2
_GPS_LON_REF = 3
_GPS_LON = 4
_GPS_ALT_REF = 5
_GPS_ALT = 6
_GPS_TIMESTAMP = 7
_GPS_DATESTAMP = 29

# Exif 子 IFD 内的标签号
_EXIF_DATETIME_ORIGINAL = 0x9003
_EXIF_DATETIME_DIGITIZED = 0x9004

# 文件名里的拍摄时间，如 2026-10-01 100701 / 20261001_120000 / IMG_20261001_120000
_FILENAME_STAMP = re.compile(
    r"(?<!\d)(\d{4})-?(\d{2})-?(\d{2})[\s_]?(\d{2})(\d{2})(\d{2})(?!\d)"
)


@dataclass
class ExifData:
    """从一张照片中解析出的原始信息。"""

    lat: float | None = None
    lon: float | None = None
    altitude: float | None = None
    taken_at: datetime | None = None
    # 设备与软件信息：判断照片来源（相机原片 / 截图 / 转发件 / 修图导出）用
    make: str | None = None
    model: str | None = None
    software: str | None = None

    @property
    def has_gps(self) -> bool:
        return self.lat is not None and self.lon is not None


def _to_float(value) -> float | None:
    """把 EXIF 的 Rational / tuple / 数值统一成 float。

    坏 ENEX 里会出现 nan/inf（例如 0/0 的 Rational），这种值一路写进 JSON 会让
    浏览器的 JSON.parse 直接报错，所以这里统一当「没有这个值」处理。
    """
    if value is None:
        return None
    if isinstance(value, (tuple, list)):
        if not value:
            return None
        # Rational 元组的 (num, den) 要先相除
        if len(value) == 2 and all(isinstance(v, (int, float)) for v in value):
            try:
                number = float(value[0]) / float(value[1]) if value[1] else None
            except (TypeError, ZeroDivisionError):
                return None
            return number if number is not None and math.isfinite(number) else None
        return _to_float(value[0])
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def dms_to_decimal(dms, ref: str | None) -> float | None:
    """(31, 14, 24.5) + 'N' → 31.240138…，南纬/西经为负。"""
    if dms is None:
        return None
    parts = [_to_float(p) for p in dms]
    if not parts or parts[0] is None:
        return None
    while len(parts) < 3:
        parts.append(0.0)
    value = parts[0] + parts[1] / 60.0 + parts[2] / 3600.0
    if ref and str(ref).strip().upper()[:1] in ("S", "W"):
        return -value
    return value


def _clean_text(value) -> str | None:
    """把 EXIF 里的文本字段清干净；没有值返回 None。"""
    if value is None:
        return None
    text = str(value).strip().strip("\x00").strip()
    return text or None


def _parse_exif_datetime(raw) -> datetime | None:
    if not raw:
        return None
    text = str(raw).strip().rstrip("\x00")
    for fmt in ("%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y:%m:%d %H:%M"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _parse_gps_datetime(gps_ifd: dict) -> datetime | None:
    """用 GPSDateStamp + GPSTimeStamp 拼出 UTC 时间。"""
    date_raw = gps_ifd.get(_GPS_DATESTAMP)
    time_raw = gps_ifd.get(_GPS_TIMESTAMP)
    if not date_raw:
        return None
    date_text = str(date_raw).strip().rstrip("\x00")
    try:
        date_part = datetime.strptime(date_text, "%Y:%m:%d")
    except ValueError:
        return None
    time_part = datetime.min.time()
    if time_raw:
        values = [_to_float(v) for v in time_raw]
        if len(values) >= 3 and all(v is not None for v in values[:3]):
            time_part = time(
                int(values[0]),
                int(values[1]),
                int(values[2]),
                tzinfo=datetime.now().astimezone().tzinfo,
            )
    return datetime.combine(date_part.date(), time_part)


def _read_with_pillow(path: Path) -> ExifData:
    data = ExifData()
    with open_image(path) as img:
        exif = img.getexif()
        if not exif:
            return data

        gps_ifd = exif.get_ifd(ExifTags.IFD.GPSInfo) or {}
        if gps_ifd:
            lat = dms_to_decimal(gps_ifd.get(_GPS_LAT), gps_ifd.get(_GPS_LAT_REF))
            lon = dms_to_decimal(gps_ifd.get(_GPS_LON), gps_ifd.get(_GPS_LON_REF))
            if lat is not None and lon is not None:
                data.lat, data.lon = lat, lon
            alt = _to_float(gps_ifd.get(_GPS_ALT))
            if alt is not None:
                ref = gps_ifd.get(_GPS_ALT_REF)
                data.altitude = -alt if ref in (1, b"\x01") else alt

        exif_ifd = exif.get_ifd(ExifTags.IFD.Exif) or {}
        for tag in (_EXIF_DATETIME_ORIGINAL, _EXIF_DATETIME_DIGITIZED):
            data.taken_at = data.taken_at or _parse_exif_datetime(exif_ifd.get(tag))
        if data.taken_at is None:
            data.taken_at = _parse_exif_datetime(exif.get(0x9003))
        if data.taken_at is None:
            data.taken_at = _parse_exif_datetime(exif.get(0x0132))

        # 设备与软件信息：来源判别要靠它们区分「相机原片」和「转发/修图件」
        data.make = _clean_text(exif.get(0x010F))
        data.model = _clean_text(exif.get(0x0110))
        data.software = _clean_text(exif.get(0x0131))

    if data.taken_at is None and gps_ifd:
        data.taken_at = _parse_gps_datetime(gps_ifd)
    return data


def _read_with_piexif(path: Path) -> ExifData:
    """piexif 兜底：部分相机写出的 Exif 子 IFD 结构不标准时更可靠。"""
    import piexif

    data = ExifData()
    exif_dict = piexif.load(str(path))
    gps = exif_dict.get("GPS") or {}
    if gps:
        lat = dms_to_decimal(gps.get(piexif.GPSIFD.GPSLatitude), gps.get(piexif.GPSIFD.GPSLatitudeRef))
        lon = dms_to_decimal(gps.get(piexif.GPSIFD.GPSLongitude), gps.get(piexif.GPSIFD.GPSLongitudeRef))
        if lat is not None and lon is not None:
            data.lat, data.lon = lat, lon
        alt = _to_float(gps.get(piexif.GPSIFD.GPSAltitude))
        if alt is not None:
            data.altitude = -alt if gps.get(piexif.GPSIFD.GPSAltitudeRef) == 1 else alt
    exif = exif_dict.get("Exif") or {}
    for tag in (piexif.ExifIFD.DateTimeOriginal, piexif.ExifIFD.DateTimeDigitized):
        data.taken_at = data.taken_at or _parse_exif_datetime(exif.get(tag))
    return data


def filename_timestamp(path: str | Path) -> datetime | None:
    """从文件名里的时间戳还原拍摄时间（很多手机相册导出后会丢 EXIF 时间）。"""
    match = _FILENAME_STAMP.search(Path(path).stem)
    if not match:
        return None
    year, month, day, hour, minute, second = (int(v) for v in match.groups())
    try:
        return datetime(year, month, day, hour, minute, second)
    except ValueError:
        return None


def resolve_taken_at(
    path: str | Path,
    exif_taken_at: datetime | None,
) -> datetime | None:
    """确定一张照片的拍摄时间——**全项目唯一的口径**。

    优先级：**文件名时间戳 > EXIF 时间**。

    为什么文件名优先：照片从相册导出、微信转发、跨设备同步之后，
    EXIF 里的时间常被系统改写成「导入/转存时刻」，而文件名里的
    `20260501_120000` 往往是相机或相册导出时保留的原始拍摄时刻。
    反过来，写进文件名的也可能是下载工具随便编的号——
    但那种情况（`Screenshot_20260501_120000`）至少时间不会凭空
    变成「今天」，量级错误比 EXIF 的量级错误少。

    历史上 `library.py`（服务主路径）用「文件名优先」，
    `cli.py::_split_records()` 却用「EXIF 优先」，
    同一张照片在网页和命令行会得到不同的拍摄时间——
    排序、时间轴、候选推断全都会跟着错位。这里收敛成一个函数。
    """
    return filename_timestamp(path) or exif_taken_at


def read_exif(path: str | Path) -> ExifData:
    """读取单张照片的 EXIF 信息，失败时返回空结果而不是抛异常。"""
    path = Path(path)
    try:
        data = _read_with_pillow(path)
    except Exception as exc:
        log.debug("Pillow 读取 %s 失败: %s", path, exc)
        data = ExifData()

    if not data.has_gps or data.taken_at is None:
        try:
            fallback = _read_with_piexif(path)
        except Exception as exc:
            log.debug("piexif 读取 %s 失败: %s", path, exc)
            fallback = ExifData()
        if not data.has_gps and fallback.has_gps:
            data.lat, data.lon = fallback.lat, fallback.lon
            data.altitude = data.altitude if data.altitude is not None else fallback.altitude
        if data.taken_at is None:
            data.taken_at = fallback.taken_at
    return data


def read_photo(
    path: str | Path,
    fallback: tuple[float, float] | None = None,
) -> PhotoRecord | None:
    """把照片读成 PhotoRecord。

    EXIF 里没有 GPS 时，若给了 fallback 就用它代替坐标；两者都没有则返回 None。
    视频走另一条解析路径：没有 GPS 直接返回 None（不进待确认，也不用 fallback 兜底）。
    """
    path = Path(path)
    if path.suffix.lower() in VIDEO_EXTENSIONS:
        location = read_video_location(path)
        if location is None:
            return None
        taken_at = resolve_taken_at(path, location.taken_at)
        return PhotoRecord(
            path=path,
            lat=location.lat,
            lon=location.lon,
            altitude=location.altitude,
            # 文件名是时间格式时以它为准：转存后的容器时间常被改错
            taken_at=taken_at,
            kind="video",
            source_info=classify(
                path.name,
                has_exif_time=location.taken_at is not None,
                has_filename_time=filename_timestamp(path) is not None,
            ),
        )

    data = read_exif(path)
    altitude = data.altitude
    if data.has_gps:
        lat, lon = data.lat, data.lon
    else:
        # livp 的静态图可能没 GPS，但内嵌视频里有：有明确位置就直接定位
        video = extract_livp_video(path) if path.suffix.lower() == ".livp" else None
        location = read_video_location_bytes(video) if video else None
        if location is not None:
            lat, lon = location.lat, location.lon
            if location.altitude is not None:
                altitude = location.altitude
        elif fallback is not None:
            lat, lon = fallback
        else:
            return None

    # 文件名是时间格式时以它为准：转存后的 EXIF 时间常被改错
    taken_at = resolve_taken_at(path, data.taken_at)
    return PhotoRecord(
        path=path,
        lat=lat,
        lon=lon,
        altitude=altitude,
        taken_at=taken_at,
        livp=path.suffix.lower() == ".livp",
        source_info=classify(
            path.name,
            make=data.make,
            model=data.model,
            software=data.software,
            has_exif_time=data.taken_at is not None,
            has_filename_time=filename_timestamp(path) is not None,
        ),
    )
