"""无 GPS 的视频：以前被直接丢掉，现在必须进待确认区。

背景（2026-12-20 用户要求 ①）：
本机照片目录里有 570 个视频，其中 386 个有坐标（显示在地图上），
另外 **184 个（合计 13 GB）一个都看不见** —— 不在地图上、不在侧栏计数里、
不在待确认区。原因是 `library._read_record` 遇到没有 GPS 的视频直接
`return None, None`，把它们整个丢掉。

用户视角就是「目录里的视频少了一大截」，却不知道少了什么、为什么少。
所以改成：没有 GPS 的视频进待确认区，跟没有 GPS 的照片一样 ——
用户能看到它、也能给它人工标位置。

这些测试钉住这条行为，防止以后有人「顺手优化」又把它们丢掉。
"""

from datetime import datetime
from pathlib import Path

from conftest import write_mov, write_timed_photo

from photonmap.server import PhotoLibrary


def _library(tmp_path: Path, photos: Path) -> PhotoLibrary:
    """建一个库并把目录扫一遍（同步，等价于 refresh 的效果）。"""
    lib = PhotoLibrary(photos, tmp_path / "files")
    lib.refresh()
    return lib


def test_video_without_gps_goes_to_pending(tmp_path):
    """没有 GPS 的视频必须进待确认区，而不是被丢掉。"""
    photos = tmp_path / "photos"
    photos.mkdir()
    write_mov(photos / "VID_0001.mov", lat=0.0, lon=0.0, with_location=False)

    lib = _library(tmp_path, photos)
    rows = lib.rows()

    pending = rows["pending"]
    assert len(pending) == 1, f"没有 GPS 的视频应该进待确认区，实际 {len(pending)} 条"
    assert pending[0]["name"].endswith("VID_0001.mov")
    assert pending[0]["kind"] == "video", "待确认的视频必须标成 kind=video"
    assert not rows["photos"], "没有 GPS 的视频不该出现在已定位列表里"


def test_video_without_gps_joins_photo_in_pending(tmp_path):
    """待确认的视频与无 GPS 照片一起进待确认区。

    侧栏计数与分组是 HTTP API 层（/api/photos、/api/groups）聚合的，
    由行为基线夹具钉住（pending 2→3、groups 3→4）；这里只钉 rows 层面
    视频与照片都能正确落进待确认区。
    """
    photos = tmp_path / "photos"
    photos.mkdir()
    write_mov(photos / "VID_0001.mov", lat=0.0, lon=0.0, with_location=False)
    write_timed_photo(photos / "DSC_0001.jpg", datetime(2024, 1, 1, 10, 0, 0))

    lib = _library(tmp_path, photos)
    rows = lib.rows()

    kinds = sorted(row["kind"] for row in rows["pending"])
    assert kinds == ["photo", "video"], f"待确认区应同时含照片和视频，实际 {kinds}"
    assert not rows["photos"], "两者都无 GPS，不该进已定位区"


def test_pending_video_is_not_ffmpeg_extracted(tmp_path, monkeypatch):
    """待确认的视频**不要**在后台抽首帧。

    为什么钉这条：几百个视频抽帧实测要几十秒，打包版第一次还会触发
    70 MB 的 ffmpeg 下载 —— 用户双击 exe 就看到程序在下载几十兆，
    明显不合适。待确认的视频在前端有播放三角占位，不需要封面；
    等用户给它标完位置，它变成已定位视频，那时再抽帧。
    """
    photos = tmp_path / "photos"
    photos.mkdir()
    write_mov(photos / "VID_0001.mov", lat=0.0, lon=0.0, with_location=False)

    called = []
    import photonmap.library as library_module

    def _boom(path, dest):
        called.append(str(path))
        return False

    monkeypatch.setattr(library_module, "extract_frame", _boom)

    lib = _library(tmp_path, photos)

    assert not called, f"待确认的视频不该抽帧，却调用了 {len(called)} 次"
    assert len(lib.rows()["pending"]) == 1


def test_video_with_gps_still_located(tmp_path):
    """有 GPS 的视频照旧进已定位区 —— 这是既有行为，不能被改坏。"""
    photos = tmp_path / "photos"
    photos.mkdir()
    write_mov(
        photos / "VID_0002.mov",
        lat=30.25,
        lon=120.15,
        taken_at=datetime(2024, 1, 1, 10, 0, 0),
    )

    lib = _library(tmp_path, photos)
    rows = lib.rows()

    assert len(rows["photos"]) == 1, "有 GPS 的视频必须进已定位区"
    assert not rows["pending"], "有 GPS 的视频不该进待确认区"
    assert rows["photos"][0]["kind"] == "video"


def test_photo_without_gps_unaffected(tmp_path):
    """没有 GPS 的**照片**本来就进待确认区 —— 这次改动不能影响它。"""
    photos = tmp_path / "photos"
    photos.mkdir()
    write_timed_photo(photos / "DSC_0001.jpg", datetime(2024, 1, 1, 10, 0, 0))

    lib = _library(tmp_path, photos)
    rows = lib.rows()

    assert len(rows["pending"]) == 1
    assert rows["pending"][0]["kind"] == "photo"


def test_pending_video_skips_geocode_candidates(tmp_path, monkeypatch):
    """待确认视频不算「目录地名」候选 —— 否则 184 个视频逐个撞外网 geocode 卡死启动。

    2026-12-20 实测：无 GPS 视频进 pending 后，_reindex 对每个 pending 算候选，
    目录地名走 nominatim（每次 6 秒超时），启动卡在 4488/4676 好几分钟。
    修法是对视频跳过 place_name 这一类候选；folder/sequence 等**本地**证据
    照常算，所以这里钉住「resolver 没被调用」，而不是「完全没有候选」。
    """
    photos = tmp_path / "photos"
    photos.mkdir()
    write_mov(photos / "VID_0001.mov", lat=0.0, lon=0.0, with_location=False)

    def _boom(token):
        raise AssertionError("待确认视频不该触发目录地名 geocode")

    # 给库注入一个会炸的 resolver，任何 geocode 调用都会失败
    lib = PhotoLibrary(photos, tmp_path / "files", place_resolver=_boom)
    lib.refresh()
    rows = lib.rows()
    assert len(rows["pending"]) == 1
    assert rows["pending"][0]["kind"] == "video"
    assert all(
        c.get("kind") != "place_name" for c in rows["pending"][0].get("candidates", [])
    )


def test_pending_video_skips_fingerprint_decode(tmp_path, monkeypatch):
    """待确认视频（无缩略图）不进指纹计算 —— 否则用原视频解码，13 GB 卡死。"""
    photos = tmp_path / "photos"
    photos.mkdir()
    write_mov(photos / "VID_0001.mov", lat=0.0, lon=0.0, with_location=False)

    import photonmap.library as library_module

    def _boom(records, *a, **kw):
        for r in records:
            assert r.kind != "video", "无缩略图的视频不该进 compute_fingerprints"
        return {}

    monkeypatch.setattr(library_module, "compute_fingerprints", _boom)

    lib = _library(tmp_path, photos)
    assert len(lib.rows()["pending"]) == 1


def test_many_pending_videos_folder_candidates_fast(tmp_path):
    """大量待确认视频 + 大目录时，候选计算不能退化成 O(n²) 卡死启动。

    2026-12-20 实测：184 个视频分散在含上千张已定位照片的目录里，
    _folder_candidates 的 spread 全配对 O(n²)×184 个待确认项 = CPU 卡死几分钟。
    改成 O(n) 边界框后同量级结果。这里用 40 张照片 + 12 个视频钉住耗时。
    """
    import time as _time
    from datetime import timedelta
    from conftest import write_gps_photo

    photos = tmp_path / "photos"
    photos.mkdir()
    for i in range(40):
        write_gps_photo(
            photos / f"DSC_{i:04d}.jpg",
            30.0 + i * 0.0001, 120.0 + i * 0.0001,
            datetime(2024, 1, 1, 10, 0, 0) + timedelta(seconds=i),
        )
    for i in range(12):
        write_mov(photos / f"VID_{i:04d}.mov", 0, 0, with_location=False)

    t0 = _time.monotonic()
    lib = _library(tmp_path, photos)
    elapsed = _time.monotonic() - t0

    rows = lib.rows()
    assert len(rows["pending"]) == 12
    assert elapsed < 15, f"候选计算退化成 O(n²)，耗时 {elapsed:.1f}s"
