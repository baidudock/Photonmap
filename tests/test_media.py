import base64
import contextlib
import io
import json
import os
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

import pytest
from conftest import write_gps_photo, write_livp, write_mov, write_timed_photo
from PIL import Image

from photonmap import coords
from photonmap import server as server_module
from photonmap.exif_reader import read_photo
from photonmap.locate import remove_sidecar, sidecar_path, write_sidecar
from photonmap.server import (
    AMAP_TILES,
    GOOGLE_TILES,
    PhotoLibrary,
    asset_key,
    build_server,
)
from test_helpers import (
    TILES,
    _get_json,
    _group_tokens,
    _import,
    _jpeg_b64,
    _library,
    _open_token,
    _open_tokens,
    _post_json,
    _post_thumb,
    _post_trash,
    _raw_get,
    _running,
    _shell_engines,
    _trash_items,
    _video_root,
)


def test_video_appears_as_located_without_thumb(tmp_path):
    root = tmp_path / "media"
    write_gps_photo(root / "a.jpg", 30.0, 120.0)
    write_mov(root / "clip.mov", 31.0, 121.0)
    with _running(root, tmp_path) as (server, base):
        payload = _get_json(base, "/api/photos")
        video = next(p for p in payload["photos"] if p["name"] == "clip.mov")
        assert video["kind"] == "video"
        assert video["thumb"] == ""
        assert video["media"] == "/api/transcode/" + video["key"]


def test_photo_row_has_kind(photo_dir):
    from photonmap.exporters.html_base import photo_row

    record = read_photo(next(Path(photo_dir).glob("*.jpg")))
    assert photo_row(record, Path(photo_dir))["kind"] == "photo"


def test_media_route_streams_with_range(tmp_path):
    root = tmp_path / "media"
    write_mov(root / "clip.mov", 31.0, 121.0)
    with _running(root, tmp_path) as (server, base):
        video = _get_json(base, "/api/photos")["photos"][0]
        status, headers, body = _raw_get(base, "/api/media/" + video["key"])
        assert status == 200
        assert headers["Accept-Ranges"] == "bytes"
        assert headers["Content-Type"] in ("video/quicktime", "video/mp4")

        status, headers, body = _raw_get(
            base, "/api/media/" + video["key"], {"Range": "bytes=0-9"}
        )
        assert status == 206
        assert len(body) == 10
        assert headers["Content-Range"].startswith("bytes 0-9/")


def test_media_route_rejects_bad_range(tmp_path):
    root = tmp_path / "media"
    write_mov(root / "clip.mov", 31.0, 121.0)
    with _running(root, tmp_path) as (server, base):
        video = _get_json(base, "/api/photos")["photos"][0]
        status, headers, _ = _raw_get(
            base, "/api/media/" + video["key"], {"Range": "bytes=999999999-"}
        )
        assert status == 416
        assert headers["Content-Range"].startswith("bytes */")


def test_media_route_404_for_photo_key(tmp_path):
    root = tmp_path / "media"
    write_gps_photo(root / "a.jpg", 30.0, 120.0)
    with _running(root, tmp_path) as (server, base):
        photo = _get_json(base, "/api/photos")["photos"][0]
        status, _, _ = _raw_get(base, "/api/media/" + photo["key"])
        assert status == 404


def test_thumb_upload_writes_cache_and_keeps_version(tmp_path):
    root = _video_root(tmp_path)
    with _running(root, tmp_path) as (server, base):
        before = _get_json(base, "/api/photos")
        video = next(p for p in before["photos"] if p["kind"] == "video")
        with _post_thumb(base, before["session"], video["key"], _jpeg_b64()) as res:
            body = json.loads(res.read().decode("utf-8"))
        assert body["ok"]
        after = _get_json(base, "/api/photos")
        assert after["version"] == before["version"]
        again = next(p for p in after["photos"] if p["key"] == video["key"])
        assert again["thumb"].endswith(".jpg")
        assert again["marker"].endswith(".jpg")


def test_thumb_rejects_photo_key(tmp_path):
    root = tmp_path / "media"
    write_gps_photo(root / "a.jpg", 30.0, 120.0)
    with _running(root, tmp_path) as (server, base):
        data = _get_json(base, "/api/photos")
        photo = next(p for p in data["photos"] if p["kind"] == "photo")
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _post_thumb(base, data["session"], photo["key"], _jpeg_b64())
        assert excinfo.value.code == 400


def test_thumb_rejects_bad_session(tmp_path):
    root = _video_root(tmp_path)
    with _running(root, tmp_path) as (server, base):
        data = _get_json(base, "/api/photos")
        video = next(p for p in data["photos"] if p["kind"] == "video")
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _post_thumb(base, "wrong", video["key"], _jpeg_b64())
        assert excinfo.value.code == 409


def test_thumb_rejects_non_jpeg(tmp_path):
    root = _video_root(tmp_path)
    with _running(root, tmp_path) as (server, base):
        data = _get_json(base, "/api/photos")
        video = next(p for p in data["photos"] if p["kind"] == "video")
        bad = base64.b64encode(b"not a jpeg").decode("ascii")
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _post_thumb(base, data["session"], video["key"], bad)
        assert excinfo.value.code == 400


def test_video_sidecar_edit_keeps_kind(tmp_path):
    root = _video_root(tmp_path)
    with _running(root, tmp_path) as (server, base):
        data = _get_json(base, "/api/photos")
        video = next(p for p in data["photos"] if p["kind"] == "video")
        path = server.library.source_of(video["key"])
        write_sidecar(path, 32.0, 122.0)
        server.library.refresh()
        again = next(
            p for p in server.library.rows()["photos"] if p["key"] == video["key"]
        )
        assert again["kind"] == "video"
        assert round(again["wgs_lat"], 3) == 32.0


def test_videos_excluded_from_groups(tmp_path):
    root = tmp_path / "media"
    write_gps_photo(root / "a.jpg", 30.0, 120.0, taken_at=datetime(2024, 5, 1, 12, 0, 0))
    write_mov(root / "clip.mov", 31.0, 121.0, taken_at=datetime(2024, 5, 1, 12, 30, 0))
    with _running(root, tmp_path) as (server, base):
        rows = _get_json(base, "/api/photos")["photos"]
        video_key = next(p["key"] for p in rows if p["kind"] == "video")
        groups = _get_json(base, "/api/groups")["groups"]
        members = {
            key
            for group in groups
            for key in group["members"] + group["located_members"] + group["pending_members"]
        }
        assert video_key not in members


def test_record_json_roundtrip_keeps_kind(tmp_path):
    from photonmap.models import PhotoRecord
    from photonmap.library import _entry_from_json, _record_to_json

    record = PhotoRecord(path=tmp_path / "clip.mov", lat=1.0, lon=2.0, kind="video")
    raw = {
        "name": "k",
        "stamp": [1, 2.0, str(record.path)],
        "pending": False,
        "record": _record_to_json(record),
    }
    back = _entry_from_json(raw)
    assert back is not None
    assert back["record"].kind == "video"


def test_video_kind_survives_index_restart(tmp_path):
    root = tmp_path / "media"
    write_mov(root / "clip.mov", 31.0, 121.0)
    workdir = tmp_path / "work"
    first = PhotoLibrary(root, workdir / "files")
    first.refresh()
    key = first.rows()["photos"][0]["key"]
    for sub in ("thumbs", "markers"):
        directory = workdir / "files" / sub
        directory.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (16, 16), (10, 20, 30)).save(directory / f"{key}.jpg")
    first.refresh()
    second = PhotoLibrary(root, workdir / "files")
    second.refresh()
    assert second.rows()["photos"][0]["kind"] == "video"


def test_media_route_handles_non_ascii_filename(tmp_path):
    root = tmp_path / "media"
    write_mov(root / "视频.mov", 31.0, 121.0)
    with _running(root, tmp_path) as (server, base):
        video = _get_json(base, "/api/photos")["photos"][0]
        status, headers, body = _raw_get(base, "/api/media/" + video["key"])
        assert status == 200
        assert headers.get("Content-Type") in ("video/quicktime", "video/mp4")


def test_video_thumb_survives_directory_change(tmp_path):
    root = tmp_path / "media"
    write_mov(root / "clip.mov", 31.0, 121.0)
    with _running(root, tmp_path) as (server, base):
        data = _get_json(base, "/api/photos")
        video = data["photos"][0]
        _post_thumb(base, data["session"], video["key"], _jpeg_b64())
        write_gps_photo(root / "b.jpg", 30.0, 120.0)
        server.library.refresh()
        again = next(
            p for p in server.library.rows()["photos"] if p["key"] == video["key"]
        )
        assert again["thumb"].endswith(".jpg")


def test_photo_row_has_size(tmp_path):
    root = tmp_path / "media"
    write_mov(root / "clip.mov", 31.0, 121.0)
    with _running(root, tmp_path) as (server, base):
        row = _get_json(base, "/api/photos")["photos"][0]
        assert row["size"] > 0


def test_no_gps_video_pending_without_stale_thumb(tmp_path):
    """无 GPS 的视频进待确认区；残留的旧缩略图不能被当成已定位封面。

    2026-12-20 行为变更（用户要求 ①）：以前无 GPS 视频整个丢掉，旧测试钉的是
    「即使有 stale thumb 也不进 pending」。现在视频要可见、可人工标位置，
    所以改为进 pending；但原测试防的「stale thumb 误判为已定位」仍要守住——
    因此断言 pending 里的视频 thumb 为空、不在已定位列表里。
    """
    root = tmp_path / "media"
    write_mov(root / "clip.mov", 0, 0, with_location=False)
    workdir = tmp_path / "work"
    key = asset_key(root / "clip.mov")
    for sub in ("thumbs", "markers"):
        directory = workdir / "files" / sub
        directory.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (16, 16), (5, 5, 5)).save(directory / f"{key}.jpg")
    with _running(root, tmp_path) as (server, base):
        data = _get_json(base, "/api/photos")
        assert data["photos"] == [], "无 GPS 视频不该出现在已定位列表"
        assert len(data["pending"]) == 1, "无 GPS 视频要进待确认区"
        row = data["pending"][0]
        assert row["kind"] == "video"
        assert not row.get("thumb"), "残留的旧缩略图不能当成待确认视频的封面"


def test_video_thumbnail_generated_by_ffmpeg(tmp_path):
    import subprocess

    from photonmap.ffmpeg_tools import get_ffmpeg

    ffmpeg = get_ffmpeg()
    if not ffmpeg:
        pytest.skip("no ffmpeg")
    root = tmp_path / "media"
    root.mkdir()
    src = root / "v.mp4"
    subprocess.run(
        [
            ffmpeg, "-y", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=10",
            "-t", "1", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(src),
        ],
        check=True, timeout=120, capture_output=True,
    )
    write_sidecar(src, 30.0, 120.0)
    library = PhotoLibrary(root, tmp_path / "work" / "files")
    library.refresh()
    row = next(p for p in library.rows()["photos"] if p["name"] == "v.mp4")
    assert row["thumb"].endswith(".jpg")


def test_transcode_route_serves_h264_directly(tmp_path):
    import subprocess

    from photonmap.ffmpeg_tools import get_ffmpeg

    ffmpeg = get_ffmpeg()
    if not ffmpeg:
        pytest.skip("no ffmpeg")
    root = tmp_path / "media"
    root.mkdir()
    subprocess.run(
        [
            ffmpeg, "-y", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=10",
            "-t", "1", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(root / "v.mp4"),
        ],
        check=True, timeout=120, capture_output=True,
    )
    write_sidecar(root / "v.mp4", 30.0, 120.0)
    with _running(root, tmp_path) as (server, base):
        video = _get_json(base, "/api/photos")["photos"][0]
        assert video["media"].startswith("/api/transcode/")
        status, headers, body = _raw_get(base, video["media"])
        assert status == 200
        assert headers.get("Content-Type") in ("video/mp4", "video/quicktime")
        transcoded = tmp_path / "work" / "files" / "transcoded"
        assert not transcoded.exists() or not list(transcoded.iterdir())


def test_transcode_route_503_when_ffmpeg_missing(tmp_path, monkeypatch):
    monkeypatch.setattr("photonmap.ffmpeg_tools.get_ffmpeg", lambda: None)
    root = tmp_path / "media"
    write_mov(root / "clip.mov", 31.0, 121.0, codec=b"hvc1")
    with _running(root, tmp_path) as (server, base):
        video = _get_json(base, "/api/photos")["photos"][0]
        status, _, _ = _raw_get(base, video["media"])
        assert status == 503


def test_transcode_route_transcodes_large_avc1(tmp_path, monkeypatch):
    root = tmp_path / "media"
    write_mov(root / "big.mov", 31.0, 121.0, codec=b"avc1", width=3840, height=2160)
    calls = []

    def fake_transcode(src, dst):
        calls.append(src)
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(b"\x00\x00\x00\x08mdat")
        return True

    monkeypatch.setattr("photonmap.server.transcode_h264", fake_transcode)
    with _running(root, tmp_path) as (server, base):
        video = _get_json(base, "/api/photos")["photos"][0]
        status, _headers, _body = _raw_get(base, video["media"])
        assert status == 200
        assert calls, "4K 的 avc1 也应该走转码"


def test_prune_cache_removes_oldest(tmp_path):
    import os

    from photonmap.live import _prune_cache

    cache = tmp_path / "cache"
    cache.mkdir()
    paths = []
    for i in range(5):
        p = cache / f"f{i}.mp4"
        p.write_bytes(b"x" * 100)
        os.utime(p, (1000 + i, 1000 + i))
        paths.append(p)
    keep = paths[-1]
    _prune_cache(cache, 250, keep=keep)
    remaining = sorted(p.name for p in cache.iterdir())
    assert keep.name in remaining
    assert len(remaining) <= 3


def test_livp_row_and_video_route(tmp_path):
    root = tmp_path / "media"
    write_livp(root / "live.livp", 30.0, 120.0)
    with _running(root, tmp_path) as (server, base):
        row = _get_json(base, "/api/photos")["photos"][0]
        assert row["kind"] == "photo"
        assert row["livp"] is True
        assert row["livp_media"] == "/api/livp/" + row["key"]
        status, headers, body = _raw_get(base, row["livp_media"])
        assert status == 200
        assert headers.get("Content-Type") in ("video/quicktime", "video/mp4")
        assert b"moov" in body
