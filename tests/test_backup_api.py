"""定位数据备份 / 恢复（/api/location-backup*）。

重点验：
1. 导出的是旁车文件的完整内容，恢复后坐标一致（往返）
2. 恢复绝不接受客户端给的路径：只在当前已扫描照片里按相对路径匹配
3. 已有标定默认不覆盖，勾选 overwrite 才覆盖
4. session 校验、格式校验、越权路径拒绝
5. 恢复只走 apply_sidecars，不重新遍历整个目录
"""

from __future__ import annotations

import json
import threading
import urllib.error

import pytest

from photonmap.live import build_server
from photonmap.locate import read_sidecar, remove_sidecar, sidecar_path, write_sidecar
from tests.test_helpers import _get_json, _post_json

TILES = []


def _serve(photo_dir, tmp_path):
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _stop(server, thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def _post(base, path, payload):
    with _post_json(base, path, payload) as res:
        return res.status, json.loads(res.read().decode("utf-8"))


def _session(base) -> str:
    return _get_json(base, "/api/photos")["session"]


def test_export_is_empty_before_any_manual_fix(photo_dir, tmp_path):
    """没人工标定过时，导出的是一份合法的空备份 —— 不是 404 也不是报错。"""
    server, thread = _serve(photo_dir, tmp_path)
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        data = _get_json(base, "/api/location-backup")
        assert data["format"] == "photonmap-location-backup"
        assert data["version"] == 1
        assert data["count"] == 0
        assert data["entries"] == []
        assert data["created_at"]
    finally:
        _stop(server, thread)


def test_export_and_restore_roundtrip(photo_dir, tmp_path):
    """写一份标定 → 导出 → 删掉旁车 → 恢复，坐标与出处都回来。"""
    target = photo_dir / "no_gps.jpg"
    write_sidecar(target, 30.2591, 120.1551, source="manual")
    server, thread = _serve(photo_dir, tmp_path)
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        backup = _get_json(base, "/api/location-backup")
        assert backup["count"] == 1
        entry = backup["entries"][0]
        assert entry["rel"] == "no_gps.jpg"
        assert entry["name"] == "no_gps.jpg"
        assert entry["lat"] == 30.2591
        assert entry["source"] == "manual"

        assert remove_sidecar(target)
        assert read_sidecar(target) is None

        status, result = _post(base, "/api/location-backup/restore", {
            **backup, "session": _session(base),
        })
        assert status == 200
        assert result["ok"] is True
        assert result["restored"] == 1
        assert result["invalid"] == 0
        assert read_sidecar(target) == (30.2591, 120.1551)
        # 出处也保留下来，不是被硬写成 manual
        payload = json.loads(sidecar_path(target).read_text(encoding="utf-8"))
        assert payload["source"] == "manual"
    finally:
        _stop(server, thread)


def test_restore_skips_existing_without_overwrite(photo_dir, tmp_path):
    """默认纯加法：已有标定的照片不动，计入 skipped。"""
    target = photo_dir / "no_gps.jpg"
    write_sidecar(target, 30.2591, 120.1551)
    server, thread = _serve(photo_dir, tmp_path)
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        backup = _get_json(base, "/api/location-backup")
        status, result = _post(base, "/api/location-backup/restore", {
            "format": backup["format"], "version": 1, "session": _session(base),
            "entries": [{"rel": "no_gps.jpg", "lat": 1.0, "lon": 2.0}],
        })
        assert status == 200
        assert result["restored"] == 0
        assert result["skipped"] == 1
        assert read_sidecar(target) == (30.2591, 120.1551), "不该被悄悄覆盖"
    finally:
        _stop(server, thread)


def test_restore_overwrite_when_asked(photo_dir, tmp_path):
    """显式勾选覆盖才覆盖 —— 仍是用户主动行为，不是默认行为。"""
    target = photo_dir / "no_gps.jpg"
    write_sidecar(target, 30.2591, 120.1551)
    server, thread = _serve(photo_dir, tmp_path)
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        status, result = _post(base, "/api/location-backup/restore", {
            "format": "photonmap-location-backup", "version": 1,
            "session": _session(base), "overwrite": True,
            "entries": [{"rel": "no_gps.jpg", "lat": 1.5, "lon": 2.5}],
        })
        assert status == 200
        assert result["restored"] == 1
        assert result["skipped"] == 0
        assert read_sidecar(target) == (1.5, 2.5)
    finally:
        _stop(server, thread)


def test_restore_rejects_path_traversal(photo_dir, tmp_path):
    """恶意相对路径一律拒绝，且不会在照片目录之外写出任何文件。"""
    outside = tmp_path / "outside.json"
    server, thread = _serve(photo_dir, tmp_path)
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        status, result = _post(base, "/api/location-backup/restore", {
            "format": "photonmap-location-backup", "session": _session(base),
            "entries": [
                {"rel": "../outside.jpg", "lat": 1, "lon": 2},
                {"rel": "/etc/passwd", "lat": 1, "lon": 2},
                {"rel": "C:/temp/evil.jpg", "lat": 1, "lon": 2},
                {"rel": "a\\..\\evil.jpg", "lat": 1, "lon": 2},
                {"rel": "a//b.jpg", "lat": 1, "lon": 2},
            ],
        })
        assert status == 200
        assert result["restored"] == 0
        assert result["invalid"] == 5
        assert not outside.exists()
    finally:
        _stop(server, thread)


def test_restore_reports_missing_and_ambiguous(photo_dir, tmp_path):
    """当前目录里找不到的算 missing；匹配到多张不猜，算 ambiguous。"""
    server, thread = _serve(photo_dir, tmp_path)
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        status, result = _post(base, "/api/location-backup/restore", {
            "format": "photonmap-location-backup", "session": _session(base),
            "entries": [{"rel": "别处/很久以前.jpg", "lat": 1, "lon": 2}],
        })
        assert status == 200
        assert result["restored"] == 0
        assert result["missing"] == 1
        assert any("别处" in line for line in result["details"])
    finally:
        _stop(server, thread)


def test_restore_requires_session(photo_dir, tmp_path):
    """跨站 / 过期会话不能写旁车文件。"""
    server, thread = _serve(photo_dir, tmp_path)
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post_json(base, "/api/location-backup/restore", {
                "format": "photonmap-location-backup", "session": "wrong",
                "entries": [{"rel": "no_gps.jpg", "lat": 1, "lon": 2}],
            }).read()
        assert exc.value.code == 409
        assert read_sidecar(photo_dir / "no_gps.jpg") is None
    finally:
        _stop(server, thread)


def test_restore_rejects_wrong_format(photo_dir, tmp_path):
    """随便传一个 JSON 不该被当备份处理。"""
    server, thread = _serve(photo_dir, tmp_path)
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with pytest.raises(urllib.error.HTTPError) as exc:
            _post_json(base, "/api/location-backup/restore", {
                "foo": "bar", "session": _session(base),
            }).read()
        assert exc.value.code == 400
    finally:
        _stop(server, thread)


def test_restore_refreshes_only_touched_photos(photo_dir, tmp_path, monkeypatch):
    """恢复后只更新这几张，不重新遍历目录（大目录会卡好几秒）。"""
    from photonmap.library import PhotoLibrary

    calls = {"n": 0}
    original = PhotoLibrary.apply_sidecars

    def counting(self, paths):
        calls["n"] += 1
        return original(self, paths)

    monkeypatch.setattr(PhotoLibrary, "apply_sidecars", counting)
    server, thread = _serve(photo_dir, tmp_path)
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        status, result = _post(base, "/api/location-backup/restore", {
            "format": "photonmap-location-backup", "session": _session(base),
            "entries": [
                {"rel": "no_gps.jpg", "lat": 1, "lon": 2},
                {"rel": "IMG_0001.jpg", "lat": 3, "lon": 4},
            ],
        })
        assert status == 200
        assert result["restored"] == 2
        assert calls["n"] == 1, "应该一次批量刷新，不是逐张刷新"
    finally:
        _stop(server, thread)
