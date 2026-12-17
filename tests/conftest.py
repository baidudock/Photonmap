"""测试用的样例照片生成。"""

from __future__ import annotations

import struct
from datetime import datetime
from pathlib import Path

import piexif
import pytest
from PIL import Image


@pytest.fixture(autouse=True)
def _isolate_localappdata(tmp_path):
    """测试不许写进真实的 %LOCALAPPDATA%\\photonmap。

    2026-12-17 的事故：桌面切目录的测试（test_menu_change_dir_swaps_server）
    没有设 LOCALAPPDATA，把 C:\\Users\\...\\AppData\\Local\\photonmap\\launcher.json
    改成了测试临时目录——用户下次双击 exe 读的就是那个空目录，一张照片都看不到。

    这里每个测试把 LOCALAPPDATA 指到 tmp_path，launcher 配置、日志、
    缓存全部落在测试自己的目录里，跑完随 tmp_path 一起清掉。
    """
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    yield
    monkeypatch.undo()


def _dms(value: float) -> tuple:
    """十进制度 → EXIF 的度分秒三元组（秒以有理数表示）。"""
    a = abs(value)
    total = a * 3600
    d = int(total // 3600)
    m = int((total - d * 3600) // 60)
    s = total - d * 3600 - m * 60
    return ((d, 1), (m, 1), (int(round(s * 10000)), 10000))


def write_gps_photo(
    path: Path,
    lat: float,
    lon: float,
    taken_at: datetime | None = None,
    altitude: float | None = None,
    size: tuple[int, int] = (320, 240),
) -> Path:
    """写一张带 GPS EXIF 的 JPEG。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, (40, 110, 180))

    gps = {
        piexif.GPSIFD.GPSLatitudeRef: b"N" if lat >= 0 else b"S",
        piexif.GPSIFD.GPSLatitude: _dms(lat),
        piexif.GPSIFD.GPSLongitudeRef: b"E" if lon >= 0 else b"W",
        piexif.GPSIFD.GPSLongitude: _dms(lon),
    }
    if altitude is not None:
        gps[piexif.GPSIFD.GPSAltitude] = (int(abs(altitude) * 100), 100)
        gps[piexif.GPSIFD.GPSAltitudeRef] = 0 if altitude >= 0 else 1

    stamp = taken_at.strftime("%Y:%m:%d %H:%M:%S") if taken_at else "2024:01:01 00:00:00"
    exif = {
        "0th": {piexif.ImageIFD.Make: b"TestCam", piexif.ImageIFD.DateTime: stamp.encode()},
        "Exif": {piexif.ExifIFD.DateTimeOriginal: stamp.encode()},
        "GPS": gps,
    }
    img.save(path, exif=piexif.dump(exif))
    return path


def write_timed_photo(
    path: Path,
    taken_at: datetime | None = None,
    size: tuple[int, int] = (320, 240),
) -> Path:
    """写一张有拍摄时间但没有 GPS 的 JPEG。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, (40, 110, 180))

    stamp = taken_at.strftime("%Y:%m:%d %H:%M:%S") if taken_at else "2024:01:01 00:00:00"
    exif = {
        "0th": {piexif.ImageIFD.Make: b"TestCam", piexif.ImageIFD.DateTime: stamp.encode()},
        "Exif": {piexif.ExifIFD.DateTimeOriginal: stamp.encode()},
    }
    img.save(path, exif=piexif.dump(exif))
    return path


def _qt_box(typ: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + typ + payload


def _codec_trak(
    codec: bytes,
    width: int = 0,
    height: int = 0,
    handler: bytes | None = None,
) -> bytes:
    """一个含 stsd 样本描述的 trak（type 即编码，宽高在 payload 偏移 24/26）。

    handler 给了就写 mdia/hdlr（真实文件靠它区分视频轨与音轨）。
    """
    entry_payload = (
        b"\x00" * 24 + struct.pack(">HH", width or 0, height or 0) + b"\x00" * 4
    )
    entry = _qt_box(codec, entry_payload)
    stsd = _qt_box(b"stsd", b"\x00\x00\x00\x00" + struct.pack(">I", 1) + entry)
    stbl = _qt_box(b"stbl", stsd)
    minf = _qt_box(b"minf", stbl)
    parts = [minf]
    if handler is not None:
        # hdlr：version/flags(4) + pre_defined(4) + handler_type(4)
        parts.insert(
            0, _qt_box(b"hdlr", b"\x00\x00\x00\x00" + b"\x00" * 4 + handler)
        )
    mdia = _qt_box(b"mdia", b"".join(parts))
    return _qt_box(b"trak", mdia)


def _mov_bytes(
    lat: float,
    lon: float,
    taken_at: datetime | None = None,
    altitude: float | None = None,
    with_location: bool = True,
    via_meta: bool = False,
    meta_fullbox: bool = False,
    codec: bytes | None = None,
    width: int = 0,
    height: int = 0,
    audio_codec: bytes | None = None,
    audio_first: bool = False,
    video_handler: bytes | None = None,
    audio_handler: bytes | None = None,
    extra_mdat_bytes: int = 0,
    mdat_64bit: bool = False,
) -> bytes:
    """构造一个最小 MOV 的字节：ftyp + moov(mvhd + udta/©xyz)，可选大 mdat。"""
    parts = []
    if taken_at is not None:
        creation = int(taken_at.timestamp()) + 2082844800  # 1904 纪元
        parts.append(_qt_box(b"mvhd", b"\x00\x00\x00\x00" + struct.pack(">I", creation)))
    if with_location:
        iso = f"{lat:+.4f}{lon:+.4f}"
        if altitude is not None:
            iso += f"{altitude:+.3f}"
        iso += "/"
        data = _qt_box(
            b"data", b"\x00\x00\x00\x01" + b"\x00\x00\x00\x00" + iso.encode("ascii")
        )
        if via_meta:
            # meta 有的是 FullBox，有的直接是子 box；ilst 下面是「编号 item box」
            item = _qt_box(b"\x00\x00\x00\x01", data)
            ilst = _qt_box(b"ilst", item)
            prefix = b"\x00\x00\x00\x00" if meta_fullbox else b""
            parts.append(_qt_box(b"meta", prefix + ilst))
        else:
            parts.append(_qt_box(b"udta", _qt_box(b"\xa9xyz", data)))
    # 真实文件里音轨常排在视频轨前面（vivo 的 livp 就是这样），
    # 所以要能造出「音轨在前」的情况
    video_trak = (
        _codec_trak(codec, width, height, video_handler) if codec is not None else None
    )
    audio_trak = (
        _codec_trak(audio_codec, handler=audio_handler)
        if audio_codec is not None
        else None
    )
    ordered = (
        (audio_trak, video_trak) if audio_first else (video_trak, audio_trak)
    )
    for trak in ordered:
        if trak is not None:
            parts.append(trak)
    moov = _qt_box(b"moov", b"".join(parts))

    blob = _qt_box(b"ftyp", b"qt  \x00\x00\x00\x00") + moov
    if extra_mdat_bytes:
        if mdat_64bit:
            blob += (
                struct.pack(">I", 1)
                + b"mdat"
                + struct.pack(">Q", 16 + extra_mdat_bytes)
                + b"\x00" * extra_mdat_bytes
            )
        else:
            blob += _qt_box(b"mdat", b"\x00" * extra_mdat_bytes)
    return blob


def write_mov(
    path: Path,
    lat: float,
    lon: float,
    taken_at: datetime | None = None,
    altitude: float | None = None,
    with_location: bool = True,
    via_meta: bool = False,
    meta_fullbox: bool = False,
    codec: bytes | None = None,
    width: int = 0,
    height: int = 0,
    audio_codec: bytes | None = None,
    audio_first: bool = False,
    video_handler: bytes | None = None,
    audio_handler: bytes | None = None,
    extra_mdat_bytes: int = 0,
    mdat_64bit: bool = False,
) -> Path:
    """写一个最小的 MOV（不是可播放的真实视频）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        _mov_bytes(
            lat, lon, taken_at=taken_at, altitude=altitude,
            with_location=with_location, via_meta=via_meta,
            meta_fullbox=meta_fullbox, codec=codec, width=width, height=height,
            audio_codec=audio_codec, audio_first=audio_first,
            video_handler=video_handler, audio_handler=audio_handler,
            extra_mdat_bytes=extra_mdat_bytes, mdat_64bit=mdat_64bit,
        )
    )
    return path


def write_livp(
    path: Path,
    lat: float,
    lon: float,
    taken_at: datetime | None = None,
    static_gps: bool = True,
) -> Path:
    """写一个 .livp：zip 里是静态图 + 一段 mov。

    static_gps=False 时静态图不带 GPS（只在内嵌视频里有），用于验证回退。
    """
    import zipfile

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.stem + ".tmp.jpg")
    if static_gps:
        write_gps_photo(tmp, lat, lon, taken_at=taken_at)
    else:
        write_timed_photo(tmp, taken_at=taken_at)
    jpeg = tmp.read_bytes()
    tmp.unlink()
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("IMG.LIVE.jpg", jpeg)
        archive.writestr("IMG.LIVE.mov", _mov_bytes(lat, lon, taken_at, codec=b"avc1"))
    return path


@pytest.fixture
def photo_dir(tmp_path: Path) -> Path:
    """一个包含 3 张带 GPS 照片和 1 张无 GPS 照片的目录。"""
    directory = tmp_path / "photos"
    write_gps_photo(directory / "IMG_0001.jpg", 31.2304, 121.4737, datetime(2024, 5, 1, 12, 30, 0))
    write_gps_photo(directory / "IMG_0002.jpg", 31.2400, 121.4800, datetime(2024, 5, 1, 13, 0, 0), 12.5)
    write_gps_photo(directory / "IMG_0003.jpg", 39.9042, 116.4074, datetime(2024, 5, 2, 9, 15, 0))
    Image.new("RGB", (64, 48), (10, 10, 10)).save(directory / "no_gps.jpg")
    return directory
