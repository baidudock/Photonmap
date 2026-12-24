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


def test_folders_api_switches_roots(photo_dir, tmp_path):
    other = tmp_path / "other"
    write_gps_photo(other / "x.jpg", 30.0, 120.0, datetime(2024, 6, 1, 9, 0, 0))
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/api/folders") as res:
            data = json.loads(res.read().decode("utf-8"))
        assert data["roots"] == [str(photo_dir)]

        with _post_json(base, "/api/folders", {
            "session": server.session, "folders": [str(other)],
        }) as res:
            payload = json.loads(res.read().decode("utf-8"))
        assert payload["ok"] is True
        assert payload["roots"] == [str(other)]

        # **切换后的扫描在后台跑**（2026-12-18 改）：几千张照片的目录
        # 冷扫描要一两分钟，放在请求线程里同步做会把整个服务堵死。
        # 所以这里要等照片自己出现，而不是立刻就能查到。
        deadline = time.monotonic() + 20
        names = []
        while time.monotonic() < deadline:
            with urllib.request.urlopen(base + "/api/photos") as res:
                rows = json.loads(res.read().decode("utf-8"))
            names = [row["name"] for row in rows["photos"]]
            if names:
                break
            time.sleep(0.3)
        assert names == ["x.jpg"], f"新目录的照片没出现：{names}"
    finally:
        server.shutdown()
        server.server_close()


def test_folders_api_rejects_missing_dir(photo_dir, tmp_path):
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _post_json(base, "/api/folders", {
                "session": server.session, "folders": [str(tmp_path / "nope")],
            })
        assert excinfo.value.code == 400
    finally:
        server.shutdown()
        server.server_close()


def test_browse_lists_subdirectories(photo_dir, tmp_path):
    (photo_dir / "sub1").mkdir()
    (photo_dir / "sub2").mkdir()
    (photo_dir / "file.jpg").write_bytes(b"x")
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with _post_json(base, "/api/browse", {
            "session": server.session, "path": str(photo_dir),
        }) as res:
            data = json.loads(res.read().decode("utf-8"))
        names = [item["name"] for item in data["dirs"]]
        assert "sub1" in names and "sub2" in names
        assert "file.jpg" not in names
    finally:
        server.shutdown()
        server.server_close()


def test_browse_requires_session_and_is_post_only(photo_dir, tmp_path):
    """目录浏览要 session，而且不再是 GET（避免被当成普通链接/预取）。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _post_json(base, "/api/browse", {"path": str(photo_dir)})
        assert excinfo.value.code == 409

        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(
                base + "/api/browse?path=" + urllib.parse.quote(str(photo_dir))
            )
        assert excinfo.value.code == 404
    finally:
        server.shutdown()
        server.server_close()


def test_browse_rejects_unc_paths(photo_dir, tmp_path):
    """目录浏览不接受 UNC / 设备路径（避免被拿来探测内网共享）。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with _post_json(base, "/api/browse", {
            "session": server.session, "path": r"\server\share",
        }) as res:
            data = json.loads(res.read().decode("utf-8"))
        assert data["ok"] is False
    finally:
        server.shutdown()
        server.server_close()


def test_browse_caps_listing(photo_dir, tmp_path):
    """目录里条目再多也只返回 500 个，不会把整个目录排序一遍。"""
    for index in range(520):
        (photo_dir / f"d{index:04d}").mkdir()
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with _post_json(base, "/api/browse", {
            "session": server.session, "path": str(photo_dir),
        }) as res:
            data = json.loads(res.read().decode("utf-8"))
        assert data["ok"] is True
        assert len(data["dirs"]) == 500
    finally:
        server.shutdown()
        server.server_close()


def test_browse_parent_of_plain_dir(photo_dir, tmp_path):
    """普通目录的 parent 就是上一级，不受影响。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with _post_json(base, "/api/browse", {
            "session": server.session, "path": str(photo_dir),
        }) as res:
            data = json.loads(res.read().decode("utf-8"))
        assert data["ok"] is True
        assert data["parent"] == str(photo_dir.parent)
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.skipif(os.name != "nt", reason="盘符根目录是 Windows 特有的")
def test_browse_drive_root_can_go_back_to_drive_list(photo_dir, tmp_path):
    """盘符根（C:\\）的 parent 要指向「磁盘列表」，不能是 None。

    以前这里给 None，前端把「↑」按钮就禁用了 —— 用户卡在 C 盘根上，
    永远回不到磁盘列表那一层，D 盘根本不出现（反馈：只能选 C 盘）。
    """
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with _post_json(base, "/api/browse", {
            "session": server.session, "path": "C:\\",
        }) as res:
            data = json.loads(res.read().decode("utf-8"))
        assert data["ok"] is True
        assert data["parent"] == ""
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.skipif(os.name != "nt", reason="磁盘列表是 Windows 特有的")
def test_browse_drive_list_includes_other_drives(photo_dir, tmp_path):
    """磁盘列表那层要把 D 盘也列出来（用户要的就是能选 D 盘）。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with _post_json(base, "/api/browse", {
            "session": server.session, "path": "",
        }) as res:
            data = json.loads(res.read().decode("utf-8"))
        assert data["ok"] is True
        assert data["parent"] is None  # 磁盘列表就是最上层
        names = [item["name"] for item in data["dirs"]]
        assert "C:" in names
        if Path("D:/").is_dir():
            assert "D:" in names
    finally:
        server.shutdown()
        server.server_close()


def test_exclude_subfolder_skips_scan_but_keeps_files(photo_dir, tmp_path):
    """排除子文件夹：不扫描、不索引，但磁盘文件一个字节不动。"""
    from photonmap.api.photos import _settings_path
    from photonmap.launcher import _config_path

    # 与 launcher 共用同一个配置文件（两份实现不能分叉）
    assert _settings_path() == _config_path()

    excluded = photo_dir / "skip-me"
    write_gps_photo(photo_dir / "keep.jpg", 30.0, 120.0, datetime(2024, 6, 1, 9, 0, 0))
    write_gps_photo(excluded / "skip.jpg", 31.0, 121.0, datetime(2024, 6, 1, 10, 0, 0))
    # 排除目录的子目录也要一起跳过
    write_gps_photo(
        excluded / "nested" / "deep.jpg", 32.0, 122.0,
        datetime(2024, 6, 1, 11, 0, 0),
    )

    lib = PhotoLibrary(photo_dir, tmp_path / "work" / "files", exclude_dirs=[excluded])
    assert excluded in lib._excluded_dirs()
    lib.refresh()
    names = [row["name"] for row in lib.rows()["photos"]]
    assert "keep.jpg" in names
    assert "skip.jpg" not in names and "deep.jpg" not in names, (
        f"被排除子目录里的照片仍被扫到：{names}"
    )
    assert (excluded / "skip.jpg").is_file(), "排除不该删磁盘文件"
    assert (excluded / "nested" / "deep.jpg").is_file()


def test_folders_api_excludes_subfolder_and_persists(photo_dir, tmp_path):
    """设置里排除子文件夹：API 生效、后台重扫生效、重启后仍生效。"""
    excluded = photo_dir / "skip-me"
    write_gps_photo(photo_dir / "keep.jpg", 30.0, 120.0, datetime(2024, 6, 1, 9, 0, 0))
    write_gps_photo(excluded / "skip.jpg", 31.0, 121.0, datetime(2024, 6, 1, 10, 0, 0))

    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        # 默认没有排除项时，接口保持原字段（纯加法、基线零差异）
        with urllib.request.urlopen(base + "/api/folders") as res:
            assert json.loads(res.read().decode("utf-8")) == {
                "ok": True, "roots": [str(photo_dir)]
            }

        # 先等初始全量扫描完成：此时排除目录里的照片确实在库里
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            with urllib.request.urlopen(base + "/api/photos") as res:
                rows = json.loads(res.read().decode("utf-8"))
            if "skip.jpg" in [row["name"] for row in rows["photos"]]:
                break
            time.sleep(0.3)
        assert "skip.jpg" in [row["name"] for row in rows["photos"]]

        with _post_json(base, "/api/folders", {
            "session": server.session,
            "folders": [str(photo_dir)],
            "excludes": [str(excluded)],
        }) as res:
            payload = json.loads(res.read().decode("utf-8"))
        assert payload["ok"] is True
        assert payload["excludes"] == [str(excluded)]
        assert server.exclude_dirs == [excluded]

        # 持久化到 launcher.json（重启后 launcher 会读回来）
        saved = json.loads(
            (tmp_path / "localappdata" / "photonmap" / "launcher.json").read_text(encoding="utf-8")
        )
        assert saved["folders"] == [str(photo_dir)]
        assert saved["exclude_dirs"] == [str(excluded)]

        # 等后台重扫完成
        deadline = time.monotonic() + 20
        names = []
        while time.monotonic() < deadline:
            with urllib.request.urlopen(base + "/api/photos") as res:
                rows = json.loads(res.read().decode("utf-8"))
            names = [row["name"] for row in rows["photos"]]
            if names:
                break
            time.sleep(0.3)
        assert "keep.jpg" in names and "skip.jpg" not in names, f"排除未生效：{names}"
        assert (excluded / "skip.jpg").is_file()
    finally:
        server.shutdown()
        server.server_close()


def test_folders_api_rejects_invalid_excludes(photo_dir, tmp_path):
    """排除项必须是已选文件夹下的真实子目录，不接受 root 自身或外部目录。"""
    outside = tmp_path / "outside"
    outside.mkdir()
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        for bad in (
            str(photo_dir),          # root 自身
            str(outside),            # 外部目录
            str(photo_dir / "nope"), # 不存在的子目录
            "..",                    # 路径穿越
        ):
            with pytest.raises(urllib.error.HTTPError) as excinfo:
                _post_json(base, "/api/folders", {
                    "session": server.session,
                    "folders": [str(photo_dir)],
                    "excludes": [bad],
                })
            assert excinfo.value.code == 400, f"非法排除项未被拒：{bad}"
        assert server.exclude_dirs == []
    finally:
        server.shutdown()
        server.server_close()
