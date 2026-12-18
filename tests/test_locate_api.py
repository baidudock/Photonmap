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


def test_locate_api_writes_position(photo_dir, tmp_path):
    """确认位置后写入旁车文件，照片变成已定位。"""
    write_timed_photo(photo_dir / "no_gps.jpg", datetime(2024, 5, 1, 12, 40, 0))
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        key = next(p["key"] for p in server.library.rows()["pending"])
        token = _open_token(base, key, server.session)
        with _post_json(base, "/api/locate", {
            "key": key, "lat": 30.5, "lon": 120.2,
            "session": server.session, "token": token,
        }) as res:
            assert res.status == 200

        rows = server.library.rows()["photos"]
        row = next(r for r in rows if r["key"] == key)
        assert row["lat"] == pytest.approx(30.5, abs=1e-4)
        assert not server.library.rows()["pending"]
    finally:
        server.shutdown()
        server.server_close()


def test_locate_api_rejects_missing_token(photo_dir, tmp_path):
    """没打开过浮层的页面提交坐标 → 没有令牌，拒掉且不写盘。"""
    write_timed_photo(photo_dir / "no_gps.jpg", datetime(2024, 5, 1, 12, 40, 0))
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        key = next(p["key"] for p in server.library.rows()["pending"])
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _post_json(base, "/api/locate", {
                "key": key, "lat": 30.5, "lon": 120.2, "session": server.session,
            })
        assert excinfo.value.code == 409
        assert server.library.rows()["pending"]
    finally:
        server.shutdown()
        server.server_close()


def test_locate_token_is_one_time(photo_dir, tmp_path):
    """令牌用过一次就作废，重复提交要被拒掉。"""
    write_timed_photo(photo_dir / "no_gps.jpg", datetime(2024, 5, 1, 12, 40, 0))
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        key = next(p["key"] for p in server.library.rows()["pending"])
        token = _open_token(base, key, server.session)
        payload = {"key": key, "lat": 30.5, "lon": 120.2,
                   "session": server.session, "token": token}
        with _post_json(base, "/api/locate", payload):
            pass
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _post_json(base, "/api/locate", payload)
        assert excinfo.value.code == 409
    finally:
        server.shutdown()
        server.server_close()


def test_locate_open_rejects_stale_session(photo_dir, tmp_path):
    """旧页面连令牌都拿不到。"""
    write_timed_photo(photo_dir / "no_gps.jpg", datetime(2024, 5, 1, 12, 40, 0))
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        key = next(p["key"] for p in server.library.rows()["pending"])
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _post_json(base, "/api/locate/open", {"key": key, "session": "旧会话"})
        assert excinfo.value.code == 409
    finally:
        server.shutdown()
        server.server_close()


def test_locate_api_rejects_stale_session(photo_dir, tmp_path):
    """上一次运行留下的旧页面带着旧会话标识来提交，要拒掉。"""
    write_timed_photo(photo_dir / "no_gps.jpg", datetime(2024, 5, 1, 12, 40, 0))
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        key = next(p["key"] for p in server.library.rows()["pending"])
        body = json.dumps({"key": key, "lat": 30.5, "lon": 120.2,
                           "session": "旧会话"}).encode("utf-8")
        request = urllib.request.Request(
            base + "/api/locate", data=body, method="POST",
            headers={"Content-Type": "application/json"},
        )
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(request)
        assert excinfo.value.code == 409
        # 没有写入
        assert server.library.rows()["pending"]
    finally:
        server.shutdown()
        server.server_close()


def test_locate_open_group_issues_one_token_per_photo(photo_dir, tmp_path):
    """按簇打开浮层时，簇里每张待确认照片各拿到一个令牌。"""
    write_timed_photo(photo_dir / "no_gps.jpg", datetime(2024, 5, 1, 12, 40, 0))
    write_timed_photo(photo_dir / "no_gps2.jpg", datetime(2024, 5, 1, 12, 50, 0))
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/api/groups") as res:
            group = json.loads(res.read().decode("utf-8"))["groups"][0]
        tokens = _group_tokens(base, group["id"], server.session)
        assert set(tokens) == set(group["pending_members"])
        assert all(token for token in tokens.values())
    finally:
        server.shutdown()
        server.server_close()


def test_locate_batch_assign_writes_each_photo(photo_dir, tmp_path):
    """按各自坐标批量写入，每张照片落到自己那个点。"""
    write_timed_photo(photo_dir / "no_gps.jpg", datetime(2024, 5, 1, 12, 40, 0))
    write_timed_photo(photo_dir / "no_gps2.jpg", datetime(2024, 5, 1, 12, 50, 0))
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/api/groups") as res:
            group = json.loads(res.read().decode("utf-8"))["groups"][0]
        tokens = _group_tokens(base, group["id"], server.session)
        items = [
            {"key": key, "lat": 30.1 + i, "lon": 120.2, "token": token}
            for i, (key, token) in enumerate(sorted(tokens.items()))
        ]
        with _post_json(base, "/api/locate/batch", {
            "session": server.session, "system": "wgs84", "mode": "assign", "items": items,
        }) as res:
            payload = json.loads(res.read().decode("utf-8"))
        assert payload["ok"] is True
        assert len(payload["written"]) == 2
        assert not payload["errors"]
        assert not server.library.rows()["pending"]
        for row in server.library.rows()["photos"]:
            if row["name"].startswith("no_gps"):
                assert row["source"] == "sidecar"
    finally:
        server.shutdown()
        server.server_close()


def test_locate_batch_same_applies_one_point(photo_dir, tmp_path):
    """整簇钉在同一个点上。"""
    write_timed_photo(photo_dir / "no_gps.jpg", datetime(2024, 5, 1, 12, 40, 0))
    write_timed_photo(photo_dir / "no_gps2.jpg", datetime(2024, 5, 1, 12, 50, 0))
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/api/groups") as res:
            group = json.loads(res.read().decode("utf-8"))["groups"][0]
        tokens = _group_tokens(base, group["id"], server.session)
        items = [{"key": key, "token": token} for key, token in sorted(tokens.items())]
        with _post_json(base, "/api/locate/batch", {
            "session": server.session, "system": "wgs84", "mode": "same",
            "target": {"lat": 30.5, "lon": 120.5}, "items": items,
        }) as res:
            payload = json.loads(res.read().decode("utf-8"))
        assert len(payload["written"]) == 2
        for row in server.library.rows()["photos"]:
            if row["name"].startswith("no_gps"):
                assert row["lat"] == pytest.approx(30.5, abs=1e-4)
                assert row["lon"] == pytest.approx(120.5, abs=1e-4)
    finally:
        server.shutdown()
        server.server_close()


def test_locate_batch_shift_keeps_relative_positions(photo_dir, tmp_path):
    """整簇平移：组内照片的相对位置保持不变。"""
    write_sidecar(photo_dir / "IMG_0001.jpg", 30.0, 120.0)
    write_sidecar(photo_dir / "IMG_0002.jpg", 30.0, 120.1)
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/api/groups") as res:
            group = json.loads(res.read().decode("utf-8"))["groups"][0]
        anchor = asset_key(photo_dir / "IMG_0001.jpg")
        other = asset_key(photo_dir / "IMG_0002.jpg")
        tokens = {
            anchor: _open_token(base, anchor, server.session),
            other: _open_token(base, other, server.session),
        }
        with _post_json(base, "/api/locate/batch", {
            "session": server.session, "system": "wgs84", "mode": "shift",
            "target": {"lat": 31.0, "lon": 121.0}, "anchor_key": anchor,
            "items": [{"key": key, "token": token} for key, token in tokens.items()],
        }) as res:
            payload = json.loads(res.read().decode("utf-8"))
        assert len(payload["written"]) == 2
        rows = {row["key"]: row for row in server.library.rows()["photos"]}
        # 锚点被移到目标点
        assert rows[anchor]["lat"] == pytest.approx(31.0, abs=1e-4)
        assert rows[anchor]["lon"] == pytest.approx(121.0, abs=1e-4)
        # 另一张跟着平移，相对位置（经度差）不变
        assert rows[other]["lat"] == pytest.approx(31.0, abs=1e-4)
        assert rows[other]["lon"] == pytest.approx(121.1, abs=1e-4)
    finally:
        server.shutdown()
        server.server_close()


def test_locate_batch_rejects_missing_token(photo_dir, tmp_path):
    """缺令牌 → 整批拒掉，一张都不写。"""
    write_timed_photo(photo_dir / "no_gps.jpg", datetime(2024, 5, 1, 12, 40, 0))
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/api/groups") as res:
            group = json.loads(res.read().decode("utf-8"))["groups"][0]
        key = group["pending_members"][0]
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _post_json(base, "/api/locate/batch", {
                "session": server.session, "system": "wgs84", "mode": "assign",
                "items": [{"key": key, "lat": 30.0, "lon": 120.0, "token": "假令牌"}],
            })
        assert excinfo.value.code == 409
        assert server.library.rows()["pending"]
    finally:
        server.shutdown()
        server.server_close()


def test_locate_batch_rejects_reused_token(photo_dir, tmp_path):
    """令牌用过一次就作废，批量提交也要拒掉。"""
    write_timed_photo(photo_dir / "no_gps.jpg", datetime(2024, 5, 1, 12, 40, 0))
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/api/groups") as res:
            group = json.loads(res.read().decode("utf-8"))["groups"][0]
        key = group["pending_members"][0]
        token = _open_token(base, key, server.session)
        payload = {
            "session": server.session, "system": "wgs84", "mode": "assign",
            "items": [{"key": key, "lat": 30.0, "lon": 120.0, "token": token}],
        }
        with _post_json(base, "/api/locate/batch", payload):
            pass
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _post_json(base, "/api/locate/batch", payload)
        assert excinfo.value.code == 409
    finally:
        server.shutdown()
        server.server_close()


def test_locate_batch_converts_from_requested_system(photo_dir, tmp_path):
    """请求里的坐标按 system 换算回 WGS-84 再落盘。"""
    write_timed_photo(photo_dir / "no_gps.jpg", datetime(2024, 5, 1, 12, 40, 0))
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/api/groups") as res:
            group = json.loads(res.read().decode("utf-8"))["groups"][0]
        key = group["pending_members"][0]
        token = _open_token(base, key, server.session)
        gcj_lat, gcj_lon = coords.convert(30.0, 120.0, "gcj02")
        with _post_json(base, "/api/locate/batch", {
            "session": server.session, "system": "gcj02", "mode": "assign",
            "items": [{"key": key, "lat": gcj_lat, "lon": gcj_lon, "token": token}],
        }) as res:
            payload = json.loads(res.read().decode("utf-8"))
        written = payload["written"][0]
        assert written["lat"] == pytest.approx(30.0, abs=1e-4)
        assert written["lon"] == pytest.approx(120.0, abs=1e-4)
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------- 清除定位


def test_locate_clear_removes_sidecar(photo_dir, tmp_path):
    """清除定位后，照片回到相机 GPS 上（没有 GPS 的照片回到待确认）。"""
    write_sidecar(photo_dir / "IMG_0001.jpg", 30.5, 120.5)
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        key = asset_key(photo_dir / "IMG_0001.jpg")
        token = _open_token(base, key, server.session)
        with _post_json(base, "/api/locate/clear", {
            "session": server.session, "key": key, "token": token,
        }) as res:
            payload = json.loads(res.read().decode("utf-8"))
        assert payload["ok"] is True
        row = next(r for r in server.library.rows()["photos"] if r["key"] == key)
        assert row["lat"] == pytest.approx(31.2304, abs=1e-4)
        assert not (photo_dir / "IMG_0001.jpg.photonmap.json").exists()
    finally:
        server.shutdown()
        server.server_close()


def test_locate_clear_restores_exif_from_backup(photo_dir, tmp_path):
    """改写过 EXIF 的照片清除定位时，要从备份还原原文件。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0, write_exif=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        key = asset_key(photo_dir / "IMG_0001.jpg")
        token = _open_token(base, key, server.session)
        with _post_json(base, "/api/locate", {
            "key": key, "lat": 30.5, "lon": 120.2,
            "session": server.session, "token": token,
        }) as res:
            assert res.status == 200
        # EXIF 里已经是人工标定的坐标
        row = next(r for r in server.library.rows()["photos"] if r["key"] == key)
        assert row["lat"] == pytest.approx(30.5, abs=1e-4)

        token = _open_token(base, key, server.session)
        with _post_json(base, "/api/locate/clear", {
            "session": server.session, "key": key, "token": token,
        }) as res:
            payload = json.loads(res.read().decode("utf-8"))
        assert payload["ok"] is True
        assert payload["exif_restored"] is True
        row = next(r for r in server.library.rows()["photos"] if r["key"] == key)
        assert row["lat"] == pytest.approx(31.2304, abs=1e-4)
    finally:
        server.shutdown()
        server.server_close()


def test_locate_clear_rejects_missing_token(photo_dir, tmp_path):
    """没令牌不许清除。"""
    write_sidecar(photo_dir / "IMG_0001.jpg", 30.5, 120.5)
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        key = asset_key(photo_dir / "IMG_0001.jpg")
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _post_json(base, "/api/locate/clear", {
                "session": server.session, "key": key, "token": "假令牌",
            })
        assert excinfo.value.code == 409
        assert (photo_dir / "IMG_0001.jpg.photonmap.json").exists()
    finally:
        server.shutdown()
        server.server_close()


def test_locate_batch_shift_uses_candidate_for_pending_photos(photo_dir, tmp_path):
    """整簇平移时，待确认照片用请求里带的候选位置当平移起点。"""
    write_timed_photo(photo_dir / "no_gps.jpg", datetime(2024, 5, 1, 12, 40, 0))
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/api/groups") as res:
            group = json.loads(res.read().decode("utf-8"))["groups"][0]
        anchor = asset_key(photo_dir / "IMG_0001.jpg")
        pending = asset_key(photo_dir / "no_gps.jpg")
        tokens = {
            anchor: _open_token(base, anchor, server.session),
            pending: _open_token(base, pending, server.session),
        }
        # 待确认照片的候选位置（服务端给的是库基准，这里直接用 WGS-84）
        candidate = (31.2352, 121.4768)
        with _post_json(base, "/api/locate/batch", {
            "session": server.session, "system": "wgs84", "mode": "shift",
            "target": {"lat": 32.0, "lon": 122.0}, "anchor_key": anchor,
            "items": [
                {"key": anchor, "token": tokens[anchor]},
                {"key": pending, "lat": candidate[0], "lon": candidate[1],
                 "token": tokens[pending]},
            ],
        }) as res:
            payload = json.loads(res.read().decode("utf-8"))
        assert len(payload["written"]) == 2
        rows = {row["key"]: row for row in server.library.rows()["photos"]}
        # 锚点平移到目标点
        assert rows[anchor]["lat"] == pytest.approx(32.0, abs=1e-4)
        # 位移 = 目标点 − 锚点当前坐标；待确认照片按候选位置加上同样的位移
        delta_lat = 32.0 - 31.2304
        delta_lon = 122.0 - 121.4737
        assert rows[pending]["lat"] == pytest.approx(candidate[0] + delta_lat, abs=1e-4)
        assert rows[pending]["lon"] == pytest.approx(candidate[1] + delta_lon, abs=1e-4)
    finally:
        server.shutdown()
        server.server_close()


def test_locate_open_members_issues_tokens(photo_dir, tmp_path):
    """按成员列表签发令牌：整簇平移时簇里的照片既有已定位也有待确认。"""
    write_timed_photo(photo_dir / "no_gps.jpg", datetime(2024, 5, 1, 12, 40, 0))
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        keys = [asset_key(photo_dir / "IMG_0001.jpg"), asset_key(photo_dir / "no_gps.jpg")]
        with _post_json(base, "/api/locate/open", {"members": keys, "session": server.session}) as res:
            payload = json.loads(res.read().decode("utf-8"))
        assert set(payload["tokens"]) == set(keys)

        # 不存在的照片不签发
        with _post_json(base, "/api/locate/open", {
            "members": keys + ["不存在的照片"], "session": server.session,
        }) as res:
            payload = json.loads(res.read().decode("utf-8"))
        assert "不存在的照片" not in payload["tokens"]
        assert set(payload["tokens"]) == set(keys)
    finally:
        server.shutdown()
        server.server_close()


def test_locate_batch_keeps_going_when_one_write_fails(photo_dir, tmp_path, monkeypatch):
    """一张写盘失败不能把整批打断：已成功的要如实报出来，失败的进 errors。"""
    import photonmap.server as server_module

    write_timed_photo(photo_dir / "no_gps.jpg", datetime(2024, 5, 1, 12, 40, 0))
    write_timed_photo(photo_dir / "no_gps2.jpg", datetime(2024, 5, 1, 12, 50, 0))
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)

    real_write = server_module.write_sidecar
    bad_key = asset_key(photo_dir / "no_gps2.jpg")

    def flaky(source, lat, lon, *args, **kwargs):
        if str(source).endswith("no_gps2.jpg"):
            raise OSError("文件被占住了")
        return real_write(source, lat, lon, *args, **kwargs)

    monkeypatch.setattr(server_module, "write_sidecar", flaky)

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/api/groups") as res:
            group = json.loads(res.read().decode("utf-8"))["groups"][0]
        tokens = _group_tokens(base, group["id"], server.session)
        items = [
            {"key": key, "lat": 30.0, "lon": 120.0, "token": token}
            for key, token in tokens.items()
        ]
        with _post_json(base, "/api/locate/batch", {
            "session": server.session, "system": "wgs84", "mode": "assign", "items": items,
        }) as res:
            payload = json.loads(res.read().decode("utf-8"))
        assert len(payload["written"]) == 1
        assert len(payload["errors"]) == 1
        assert payload["errors"][0]["key"] == bad_key
        # 失败的那张没有写进去
        assert not (photo_dir / "no_gps2.jpg.photonmap.json").exists()
    finally:
        server.shutdown()
        server.server_close()


def test_locate_batch_rejects_out_of_range_coordinates(photo_dir, tmp_path):
    """坐标越界要当场拒掉：写进旁车的话，读的时候会被当成没有位置。"""
    write_timed_photo(photo_dir / "no_gps.jpg", datetime(2024, 5, 1, 12, 40, 0))
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/api/groups") as res:
            group = json.loads(res.read().decode("utf-8"))["groups"][0]
        key = group["pending_members"][0]
        token = _open_token(base, key, server.session)
        with _post_json(base, "/api/locate/batch", {
            "session": server.session, "system": "wgs84", "mode": "assign",
            "items": [{"key": key, "lat": 999.0, "lon": 120.0, "token": token}],
        }) as res:
            payload = json.loads(res.read().decode("utf-8"))
        assert payload["written"] == []
        assert len(payload["errors"]) == 1
        assert not (photo_dir / "no_gps.jpg.photonmap.json").exists()
    finally:
        server.shutdown()
        server.server_close()


def test_locate_batch_rejects_duplicate_keys(photo_dir, tmp_path):
    """同一张照片出现两次要拒掉：一个令牌不能写两遍。"""
    write_timed_photo(photo_dir / "no_gps.jpg", datetime(2024, 5, 1, 12, 40, 0))
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/api/groups") as res:
            group = json.loads(res.read().decode("utf-8"))["groups"][0]
        key = group["pending_members"][0]
        token = _open_token(base, key, server.session)
        item = {"key": key, "lat": 30.0, "lon": 120.0, "token": token}
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _post_json(base, "/api/locate/batch", {
                "session": server.session, "system": "wgs84", "mode": "assign",
                "items": [item, dict(item)],
            })
        assert excinfo.value.code == 400
        assert not (photo_dir / "no_gps.jpg.photonmap.json").exists()
    finally:
        server.shutdown()
        server.server_close()


def test_locate_batch_consumes_tokens_before_writing(photo_dir, tmp_path):
    """写盘失败的项，令牌也要作废——不能 5 分钟内被拿来重复提交。"""
    import photonmap.server as server_module

    write_timed_photo(photo_dir / "no_gps.jpg", datetime(2024, 5, 1, 12, 40, 0))
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)

    def boom(source, lat, lon, *args, **kwargs):
        raise OSError("写不了")

    original = server_module.write_sidecar
    server_module.write_sidecar = boom
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/api/groups") as res:
            group = json.loads(res.read().decode("utf-8"))["groups"][0]
        key = group["pending_members"][0]
        token = _open_token(base, key, server.session)
        with _post_json(base, "/api/locate/batch", {
            "session": server.session, "system": "wgs84", "mode": "assign",
            "items": [{"key": key, "lat": 30.0, "lon": 120.0, "token": token}],
        }) as res:
            payload = json.loads(res.read().decode("utf-8"))
        assert payload["written"] == []
        # 令牌已经作废，再来一次要 409
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _post_json(base, "/api/locate/batch", {
                "session": server.session, "system": "wgs84", "mode": "assign",
                "items": [{"key": key, "lat": 30.0, "lon": 120.0, "token": token}],
            })
        assert excinfo.value.code == 409
    finally:
        server_module.write_sidecar = original
        server.shutdown()
        server.server_close()


def test_locate_open_issues_tokens_for_selected_members(photo_dir, tmp_path):
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        keys = [row["key"] for row in server.library.rows()["photos"]][:2]
        with _post_json(base, "/api/locate/open", {
            "members": keys, "session": server.session,
        }) as res:
            payload = json.loads(res.read().decode("utf-8"))
        assert set(payload["tokens"]) == set(keys)
    finally:
        server.shutdown()
        server.server_close()


def test_locate_batch_same_moves_selected_members(photo_dir, tmp_path):
    """胶卷里多选的任意几张照片一起钉到同一个点（不依赖时间簇）。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        keys = [row["key"] for row in server.library.rows()["photos"]][:2]
        with _post_json(base, "/api/locate/open", {
            "members": keys, "session": server.session,
        }) as res:
            tokens = json.loads(res.read().decode("utf-8"))["tokens"]
        items = [{"key": key, "token": tokens[key]} for key in keys]
        with _post_json(base, "/api/locate/batch", {
            "session": server.session, "system": "wgs84", "mode": "same",
            "target": {"lat": 30.5, "lon": 120.5}, "items": items,
        }) as res:
            payload = json.loads(res.read().decode("utf-8"))
        assert len(payload["written"]) == 2
        rows = {row["key"]: row for row in server.library.rows()["photos"]}
        for key in keys:
            assert rows[key]["lat"] == pytest.approx(30.5, abs=1e-4)
            assert rows[key]["lon"] == pytest.approx(120.5, abs=1e-4)
    finally:
        server.shutdown()
        server.server_close()


def test_locate_writes_exif_when_requested(photo_dir, tmp_path):
    from photonmap.exif_reader import read_exif

    with _running(photo_dir, tmp_path) as (server, base):
        data = _get_json(base, "/api/photos")
        row = data["photos"][0]
        token = _open_token(base, row["key"], data["session"])
        _post_json(base, "/api/locate", {
            "key": row["key"], "lat": 31.5, "lon": 120.5, "system": "wgs84",
            "session": data["session"], "token": token, "write_exif": True,
        })
    assert round(read_exif(photo_dir / row["name"]).lat, 4) == 31.5


def test_locate_without_write_exif_keeps_original(photo_dir, tmp_path):
    from photonmap.exif_reader import read_exif

    original = read_exif(photo_dir / "IMG_0001.jpg").lat
    with _running(photo_dir, tmp_path) as (server, base):
        data = _get_json(base, "/api/photos")
        row = next(p for p in data["photos"] if p["name"] == "IMG_0001.jpg")
        token = _open_token(base, row["key"], data["session"])
        _post_json(base, "/api/locate", {
            "key": row["key"], "lat": 31.5, "lon": 120.5, "system": "wgs84",
            "session": data["session"], "token": token,
        })
    assert read_exif(photo_dir / "IMG_0001.jpg").lat == original


def test_switch_roots_does_not_block_the_server(photo_dir, tmp_path, monkeypatch):
    """换照片目录不能把服务堵死。

    2026-12-18 用户事故：设置里换目录后页面一直「正在载入…」，
    /api/photos 与 /api/loading 全部超时。根因是 switch_roots 里
    `new_library.refresh()` **同步**跑在请求线程里 —— 几千张照片的目录
    冷扫描要一两分钟，整个服务期间无响应。

    现在扫描放到后台，换完目录立刻返回。
    """
    other = tmp_path / "别的照片"
    other.mkdir()
    write_gps_photo(other / "IMG_9.jpg", 39.9, 116.4)

    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"

        # 把 refresh 换成慢的：模拟几千张的目录冷扫描
        original = server.library.refresh

        def slow_refresh(*args, **kwargs):
            time.sleep(2.0)
            return original(*args, **kwargs)

        server.library.refresh = slow_refresh

        started = time.monotonic()
        with _post_json(base, "/api/folders", {
            "session": server.session,
            "folders": [str(other)],
        }) as res:
            assert res.status == 200
        elapsed = time.monotonic() - started

        assert elapsed < 1.5, f"换目录被扫描堵住了，耗时 {elapsed:.1f}s"

        # 换完之后服务还得能应答：不能因为新库在扫描就全线超时
        with urllib.request.urlopen(base + "/api/folders", timeout=10) as res:
            payload = json.loads(res.read().decode("utf-8"))
        assert payload["roots"] == [str(other)]
    finally:
        server.shutdown()
        server.server_close()


def test_switch_roots_scans_in_background(photo_dir, tmp_path):
    """换完目录后照片要能自己出现（后台扫描），不用再手动触发。"""
    other = tmp_path / "另一个相册"
    other.mkdir()
    write_gps_photo(other / "IMG_9.jpg", 39.9, 116.4)

    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with _post_json(base, "/api/folders", {
            "session": server.session,
            "folders": [str(other)],
        }) as res:
            assert res.status == 200

        # 后台扫描会陆续把照片加进来
        deadline = time.monotonic() + 20
        names = []
        while time.monotonic() < deadline:
            names = [r["name"] for r in server.library.rows()["photos"]]
            if any("IMG_9" in n for n in names):
                break
            time.sleep(0.3)
        assert any("IMG_9" in n for n in names), f"新目录的照片没出现：{names}"
    finally:
        server.shutdown()
        server.server_close()
