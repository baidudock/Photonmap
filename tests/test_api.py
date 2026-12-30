import base64
import contextlib
import io
import json
import os
import threading
import time
import urllib.error
import urllib.parse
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
    _shell_source,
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


def test_server_serves_page_and_api(photo_dir, tmp_path):
    server = build_server(
        photo_dir,
        TILES,
        workdir=tmp_path / "work",
        port=0,
        poll_ms=500,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"

        shell = _shell_source(base)
        assert "照片地图" in shell
        assert "id=\"tabs\"" in shell
        assert "/map/" in shell

        with urllib.request.urlopen(base + "/map/leaflet") as res:
            page = res.read().decode("utf-8")
        assert "tile.example" in page
        assert "/files/vendor/leaflet.js" in page

        with urllib.request.urlopen(base + "/api/photos") as res:
            payload = json.loads(res.read().decode("utf-8"))
        assert len(payload["photos"]) == 3
        assert payload["version"] >= 1

        row = payload["photos"][0]
        with urllib.request.urlopen(base + row["marker"]) as res:
            assert res.status == 200
            assert res.headers["Content-Type"] == "image/jpeg"

        with urllib.request.urlopen(base + row["full"]) as res:
            assert res.status == 200
            assert res.headers["Content-Type"] == "image/jpeg"
            assert res.read()[:2] == b"\xff\xd8"  # JPEG magic
    finally:
        server.shutdown()
        server.server_close()


def test_server_rejects_path_traversal(photo_dir, tmp_path):
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(base + "/files/../../../secret.txt")
        assert excinfo.value.code == 404
    finally:
        server.shutdown()
        server.server_close()


def test_geocode_endpoint_passes_selected_engine(photo_dir, tmp_path):
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    calls = []

    def fake_search_all(query, limit=5, engine=None, near=None):
        calls.append((query, engine, near))
        return [{"label": "西湖", "detail": "", "lat": 30.25, "lon": 120.15, "source": "baidu"}]

    server.geocoder.search_all = fake_search_all
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/api/geocode?q=%E8%A5%BF%E6%B9%96&engine=amap") as res:
            data = json.loads(res.read().decode("utf-8"))
        assert data["ok"] is True
        assert data["results"][0]["label"] == "西湖"
        assert calls == [("西湖", "amap", None)]
    finally:
        server.shutdown()
        server.server_close()


def test_geocode_endpoint_passes_view_center(photo_dir, tmp_path):
    """前端会把当前视野中心传过来：同名地点要按它排优先级。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    calls = []

    def fake_search_all(query, limit=5, engine=None, near=None):
        calls.append((query, engine, near))
        return [{"label": "断桥", "detail": "", "lat": 30.26, "lon": 120.14, "source": "photon"}]

    server.geocoder.search_all = fake_search_all
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        url = base + "/api/geocode?q=%E6%96%AD%E6%A1%A5&engine=amap&lat=30.2465&lon=120.1477"
        with urllib.request.urlopen(url) as res:
            data = json.loads(res.read().decode("utf-8"))
        assert data["ok"] is True
        assert calls == [("断桥", "amap", (30.2465, 120.1477))]
    finally:
        server.shutdown()
        server.server_close()


def test_geocode_reverse_endpoint_returns_label(photo_dir, tmp_path):
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    calls = []

    def fake_reverse(lat, lon, engine=None):
        calls.append((lat, lon, engine))
        return {"label": "西湖区", "detail": "杭州市西湖区", "source": "nominatim"}

    server.geocoder.reverse = fake_reverse
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        url = base + "/api/geocode/reverse?lat=30.25&lon=120.13&engine=amap"
        with urllib.request.urlopen(url) as res:
            data = json.loads(res.read().decode("utf-8"))
        assert data["ok"] is True
        assert data["label"] == "西湖区"
        assert calls == [(30.25, 120.13, "amap")]
    finally:
        server.shutdown()
        server.server_close()


def test_geocode_reverse_endpoint_returns_hierarchy(photo_dir, tmp_path):
    """反查接口要给出分层地址：前端按它拼「省_市_区_地名」的文件名。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)

    def fake_reverse(lat, lon, engine=None):
        return {
            "label": "北山街道", "detail": "浙江省杭州市西湖区南山路",
            "source": "photon",
            "hierarchy": {
                "country": "中国", "state": "浙江省", "city": "杭州市",
                "district": "西湖区", "name": "南山路",
            },
        }

    server.geocoder.reverse = fake_reverse
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        url = base + "/api/geocode/reverse?lat=30.25&lon=120.13&engine=leaflet"
        with urllib.request.urlopen(url) as res:
            data = json.loads(res.read().decode("utf-8"))
        assert data["ok"] is True
        assert data["hierarchy"]["state"] == "浙江省"
        assert data["hierarchy"]["city"] == "杭州市"
        assert data["hierarchy"]["district"] == "西湖区"
        assert data["hierarchy"]["name"] == "南山路"
    finally:
        server.shutdown()
        server.server_close()


def test_geocode_reverse_endpoint_hierarchy_defaults_to_empty(photo_dir, tmp_path):
    """反查不到层级时给空字典（不是 null），前端拼名时才不用判空。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)

    def fake_reverse(lat, lon, engine=None):
        return {"label": "西湖区", "detail": "d", "source": "nominatim"}

    server.geocoder.reverse = fake_reverse
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        url = base + "/api/geocode/reverse?lat=30.25&lon=120.13&engine=leaflet"
        with urllib.request.urlopen(url) as res:
            data = json.loads(res.read().decode("utf-8"))
        assert data["hierarchy"] == {}
    finally:
        server.shutdown()
        server.server_close()


def test_geofiles_api_add_move_remove_and_content(photo_dir, tmp_path):
    """地理文件注册表：增删改只动配置，原文件始终保留。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    geo_file = tmp_path / "西湖.geojson"
    geo_file.write_text('{"type":"FeatureCollection","features":[]}', encoding="utf-8")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with _post_json(base, "/api/geofiles", {
            "action": "add", "paths": [str(geo_file)], "folder": "旅行",
            "session": server.session,
        }) as res:
            assert json.loads(res.read().decode("utf-8"))["added"] == 1

        data = _get_json(base, "/api/geofiles")
        assert data["entries"][0]["folder"] == "旅行"
        assert data["folders"] == ["旅行"]

        with urllib.request.urlopen(
            base + "/api/geofiles/content?path=" + urllib.parse.quote(str(geo_file))
        ) as res:
            assert json.loads(res.read().decode("utf-8"))["type"] == "FeatureCollection"

        with _post_json(base, "/api/geofiles", {
            "action": "move", "path": str(geo_file), "folder": "出差",
            "session": server.session,
        }):
            pass
        assert _get_json(base, "/api/geofiles")["entries"][0]["folder"] == "出差"

        with _post_json(base, "/api/geofiles", {
            "action": "remove", "path": str(geo_file), "session": server.session,
        }):
            pass
        assert _get_json(base, "/api/geofiles")["entries"] == []
        assert geo_file.exists()
    finally:
        server.shutdown()
        server.server_close()


def test_geofiles_api_remove_folder_deletes_copies_only(photo_dir, tmp_path):
    """删整个文件夹：导入副本连副本一起删，磁盘上的原文件一概不动。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    origin = tmp_path / "西湖.geojson"
    origin.write_text('{"type":"FeatureCollection","features":[]}', encoding="utf-8")
    payload = base64.b64encode(origin.read_bytes()).decode("ascii")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with _post_json(base, "/api/geofiles/upload", {
            "session": server.session,
            "files": [{
                "name": "西湖.geojson",
                "rel": "旅行/西湖.geojson",
                "folder": "旅行",
                "data": payload,
            }],
        }) as res:
            data = json.loads(res.read().decode("utf-8"))
        copy_path = data["entries"][0]["path"]
        assert Path(copy_path).exists()

        with _post_json(base, "/api/geofiles", {
            "action": "remove-folder", "folder": "旅行", "session": server.session,
        }) as res:
            removed = json.loads(res.read().decode("utf-8"))
        assert removed["ok"] is True
        assert removed["removed"] == 1
        assert removed["entries"] == []
        assert not Path(copy_path).exists()
        assert origin.exists()
    finally:
        server.shutdown()
        server.server_close()


def test_geofiles_api_undo_restores_removed_folder(photo_dir, tmp_path):
    """撤销：删掉的文件夹与副本原样回来，磁盘原文件从头到尾没动过。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    origin = tmp_path / "西湖.geojson"
    origin.write_text('{"type":"FeatureCollection","features":[]}', encoding="utf-8")
    payload = base64.b64encode(origin.read_bytes()).decode("ascii")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with _post_json(base, "/api/geofiles/upload", {
            "session": server.session,
            "files": [{
                "name": "西湖.geojson",
                "rel": "旅行/西湖.geojson",
                "folder": "旅行",
                "data": payload,
            }],
        }) as res:
            data = json.loads(res.read().decode("utf-8"))
        copy_path = data["entries"][0]["path"]
        copy_bytes = Path(copy_path).read_bytes()

        with _post_json(base, "/api/geofiles", {
            "action": "remove-folder", "folder": "旅行", "session": server.session,
        }) as res:
            removed = json.loads(res.read().decode("utf-8"))
        assert removed["removed"] == 1
        assert removed["entries"] == []
        assert not Path(copy_path).exists()
        # 删除后回收站里应当有一条记录，前端据此给撤销入口
        assert len(removed["trash"]) == 1
        token = removed["trash"][0]["token"]

        with _post_json(base, "/api/geofiles", {
            "action": "undo", "token": token, "session": server.session,
        }) as res:
            undone = json.loads(res.read().decode("utf-8"))
        assert undone["ok"] is True
        assert undone["restored"] == 1
        entries = undone["entries"]
        assert len(entries) == 1
        assert entries[0]["rel"] == "旅行/西湖.geojson"
        assert entries[0]["folder"] == "旅行"
        # 副本原样回来，内容一字不差
        assert Path(copy_path).exists()
        assert Path(copy_path).read_bytes() == copy_bytes
        assert origin.exists()
    finally:
        server.shutdown()
        server.server_close()


def test_geofiles_api_undo_requires_valid_token(photo_dir, tmp_path):
    """撤销也要带 session，token 认不出来时不许瞎改注册表。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with _post_json(base, "/api/geofiles", {
            "action": "undo", "token": "不存在的批次", "session": server.session,
        }) as res:
            data = json.loads(res.read().decode("utf-8"))
        assert data["ok"] is False
        assert data["restored"] == 0
        assert data["entries"] == []
    finally:
        server.shutdown()
        server.server_close()


def test_geofiles_api_lists_trash_items(photo_dir, tmp_path):
    """回收站区要能列出被删掉的地点（含还剩几天过期）。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    origin = tmp_path / "西湖.geojson"
    origin.write_text('{"type":"FeatureCollection","features":[]}', encoding="utf-8")
    payload = base64.b64encode(origin.read_bytes()).decode("ascii")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with _post_json(base, "/api/geofiles/upload", {
            "session": server.session,
            "files": [{
                "name": "西湖.geojson",
                "rel": "旅行/西湖.geojson",
                "folder": "旅行",
                "data": payload,
            }],
        }) as res:
            json.loads(res.read().decode("utf-8"))

        with _post_json(base, "/api/geofiles", {
            "action": "remove-folder", "folder": "旅行", "session": server.session,
        }) as res:
            removed = json.loads(res.read().decode("utf-8"))
        assert len(removed["trash_items"]) == 1
        item = removed["trash_items"][0]
        assert item["name"] == "旅行/西湖.geojson"
        assert item["days_left"] == 30
        assert item["token"]

        # 刷新页面时 GET /api/geofiles 也要带上回收站明细
        with urllib.request.urlopen(base + "/api/geofiles") as res:
            listing = json.loads(res.read().decode("utf-8"))
        assert len(listing["trash_items"]) == 1
    finally:
        server.shutdown()
        server.server_close()


def test_geofiles_api_purge_deletes_copy_for_good(photo_dir, tmp_path):
    """彻底删除：副本没了，条目也不会回来。"""
    work = tmp_path / "work"
    server = build_server(photo_dir, TILES, workdir=work, port=0)
    origin = tmp_path / "西湖.geojson"
    origin.write_text('{"type":"FeatureCollection","features":[]}', encoding="utf-8")
    payload = base64.b64encode(origin.read_bytes()).decode("ascii")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with _post_json(base, "/api/geofiles/upload", {
            "session": server.session,
            "files": [{
                "name": "西湖.geojson",
                "rel": "旅行/西湖.geojson",
                "folder": "旅行",
                "data": payload,
            }],
        }) as res:
            json.loads(res.read().decode("utf-8"))

        with _post_json(base, "/api/geofiles", {
            "action": "remove-folder", "folder": "旅行", "session": server.session,
        }) as res:
            removed = json.loads(res.read().decode("utf-8"))
        token = removed["trash"][0]["token"]

        with _post_json(base, "/api/geofiles", {
            "action": "purge", "token": token, "session": server.session,
        }) as res:
            purged = json.loads(res.read().decode("utf-8"))
        assert purged["trash"] == []
        assert purged["trash_items"] == []
        assert purged["entries"] == []
        assert not list((work / "geofiles-trash").rglob("*.geojson"))
    finally:
        server.shutdown()
        server.server_close()


def test_geofiles_api_purge_item_removes_only_that_file(photo_dir, tmp_path):
    """单条彻底删除：一次删了整个文件夹，也只扔掉指定的那一个文件。"""
    work = tmp_path / "work"
    server = build_server(photo_dir, TILES, workdir=work, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        features = '{"type":"FeatureCollection","features":[]}'
        files = []
        for name in ("西湖.geojson", "灵隐寺.geojson"):
            payload = base64.b64encode(features.encode("utf-8")).decode("ascii")
            files.append({
                "name": name,
                "rel": f"旅行/{name}",
                "folder": "旅行",
                "data": payload,
            })
        with _post_json(base, "/api/geofiles/upload", {
            "session": server.session, "files": files,
        }) as res:
            json.loads(res.read().decode("utf-8"))

        with _post_json(base, "/api/geofiles", {
            "action": "remove-folder", "folder": "旅行", "session": server.session,
        }) as res:
            removed = json.loads(res.read().decode("utf-8"))
        token = removed["trash"][0]["token"]
        assert len(removed["trash_items"]) == 2

        with _post_json(base, "/api/geofiles", {
            "action": "purge-item", "token": token,
            "rel": "旅行/西湖.geojson", "session": server.session,
        }) as res:
            purged = json.loads(res.read().decode("utf-8"))
        assert purged["ok"] is True
        assert purged["removed"] == 1
        assert len(purged["trash_items"]) == 1
        assert purged["trash_items"][0]["rel"] == "旅行/灵隐寺.geojson"
        # 副本：删掉的那个真没了，另一个还在
        copies = {p.name for p in (work / "geofiles-trash").rglob("*.geojson")}
        assert copies == {"灵隐寺.geojson"}
    finally:
        server.shutdown()
        server.server_close()


def test_geofiles_api_purge_all(photo_dir, tmp_path):
    """清空回收站。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    origin = tmp_path / "西湖.geojson"
    origin.write_text('{"type":"FeatureCollection","features":[]}', encoding="utf-8")
    payload = base64.b64encode(origin.read_bytes()).decode("ascii")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with _post_json(base, "/api/geofiles/upload", {
            "session": server.session,
            "files": [{
                "name": "西湖.geojson",
                "rel": "旅行/西湖.geojson",
                "folder": "旅行",
                "data": payload,
            }],
        }) as res:
            json.loads(res.read().decode("utf-8"))

        with _post_json(base, "/api/geofiles", {
            "action": "remove-folder", "folder": "旅行", "session": server.session,
        }) as res:
            json.loads(res.read().decode("utf-8"))

        with _post_json(base, "/api/geofiles", {
            "action": "purge-all", "session": server.session,
        }) as res:
            purged = json.loads(res.read().decode("utf-8"))
        assert purged["removed"] == 1
        assert purged["trash"] == []
        assert purged["trash_items"] == []
    finally:
        server.shutdown()
        server.server_close()


def test_geofiles_content_rejects_unregistered_path(photo_dir, tmp_path):
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    other = tmp_path / "secret.geojson"
    other.write_text("{}", encoding="utf-8")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(
                base + "/api/geofiles/content?path=" + urllib.parse.quote(str(other))
            )
        assert exc.value.code == 404
    finally:
        server.shutdown()
        server.server_close()


def test_browse_lists_geo_files_when_requested(photo_dir, tmp_path):
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    (tmp_path / "x.geojson").write_text("{}", encoding="utf-8")
    (tmp_path / "y.txt").write_text("x", encoding="utf-8")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with _post_json(base, "/api/browse", {
            "path": str(tmp_path), "files": True, "session": server.session,
        }) as res:
            data = json.loads(res.read().decode("utf-8"))
        assert [f["name"] for f in data["files"]] == ["x.geojson"]
    finally:
        server.shutdown()
        server.server_close()


def test_watcher_pauses_when_scan_is_slower_than_interval():
    """大目录一次扫描比轮询间隔还久：扫完要歇一下，不能不间断扫盘。"""
    from photonmap.server import Watcher

    watcher = Watcher(library=None, interval=0.5)
    watcher.interval = 0.05  # __init__ 会把间隔夹到 0.5 以上，测试里直接改小
    started = time.monotonic()
    watcher._pause(0.12)
    spent = time.monotonic() - started
    assert spent >= 0.09
    assert spent < 0.4

    started = time.monotonic()
    watcher._pause(0.01)
    assert time.monotonic() - started < 0.05


def test_photos_payload_is_gzipped_when_client_accepts(photo_dir, tmp_path):
    """照片列表动辄几 MB，压缩后只有几百 KB。"""
    import gzip

    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        request = urllib.request.Request(base + "/api/photos", headers={"Accept-Encoding": "gzip"})
        with urllib.request.urlopen(request) as res:
            assert res.headers.get("Content-Encoding") == "gzip"
            body = gzip.decompress(res.read())
        data = json.loads(body.decode("utf-8"))
        assert len(data["photos"]) == 3
    finally:
        server.shutdown()
        server.server_close()


def test_full_cache_evicts_by_total_bytes():
    from photonmap.live import _FullCache

    cache = _FullCache(maxsize=10, max_bytes=25)
    cache.put("a", b"x" * 10)
    cache.put("b", b"x" * 10)
    cache.put("c", b"x" * 10)  # 30 字节超过预算，最老的 a 被淘汰
    assert cache.get("a") is None
    assert cache.get("b") == b"x" * 10
    assert cache.get("c") == b"x" * 10


def test_images_are_not_gzipped(photo_dir, tmp_path):
    """JPEG 已经压过，再 gzip 一遍纯属浪费 CPU——一页几千张图时更明显。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        row = server.library.rows()["photos"][0]
        request = urllib.request.Request(base + row["marker"], headers={"Accept-Encoding": "gzip"})
        with urllib.request.urlopen(request) as res:
            assert res.headers.get("Content-Encoding") is None
            assert res.read()[:2] == b"\xff\xd8"  # JPEG 魔数
    finally:
        server.shutdown()
        server.server_close()


def test_rejects_dns_rebinding_host(photo_dir, tmp_path):
    """Host 不是本机地址时一律 403（防 DNS rebinding）。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        request = urllib.request.Request(base + "/api/photos", headers={"Host": "evil.example"})
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(request)
        assert excinfo.value.code == 403
    finally:
        server.shutdown()
        server.server_close()


def test_rejects_cross_origin_post(photo_dir, tmp_path):
    """跨站 POST 一律 403（Origin 不是本服务）。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        request = urllib.request.Request(
            base + "/api/locate/open",
            data=json.dumps({"key": "x", "session": server.session}).encode(),
            method="POST",
            headers={"Content-Type": "application/json", "Origin": "http://evil.example"},
        )
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(request)
        assert excinfo.value.code == 403
    finally:
        server.shutdown()
        server.server_close()


def test_post_requires_json_content_type(photo_dir, tmp_path):
    """非 application/json 的请求体直接 415，挡掉跨站「简单请求」。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        request = urllib.request.Request(
            base + "/api/locate/open",
            data=b"key=x",
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(request)
        assert excinfo.value.code == 415
    finally:
        server.shutdown()
        server.server_close()


def test_ai_endpoint_requires_session(photo_dir, tmp_path):
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _post_json(base, "/api/ai/locate", {"key": "x"})
        assert excinfo.value.code == 409
    finally:
        server.shutdown()
        server.server_close()


def test_rejects_cross_site_fetch_without_origin(photo_dir, tmp_path):
    """Sec-Fetch-Site: cross-site 即使没有 Origin 也要拒。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        request = urllib.request.Request(
            base + "/api/photos", headers={"Sec-Fetch-Site": "cross-site"}
        )
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(request)
        assert excinfo.value.code == 403
    finally:
        server.shutdown()
        server.server_close()


def test_exposed_server_allows_ip_host_but_not_domain(photo_dir, tmp_path):
    """--host 0.0.0.0 时局域网用 IP 能访问，域名（rebinding 用的）一律拒。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0, host="0.0.0.0")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        base = f"http://127.0.0.1:{port}"
        ok = urllib.request.Request(base + "/api/photos", headers={"Host": f"192.168.1.50:{port}"})
        with urllib.request.urlopen(ok) as res:
            assert res.status == 200

        bad = urllib.request.Request(base + "/api/photos", headers={"Host": f"evil.example:{port}"})
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(bad)
        assert excinfo.value.code == 403
    finally:
        server.shutdown()
        server.server_close()


def test_loopback_server_rejects_lan_ip_host(photo_dir, tmp_path):
    """只监听本机时，哪怕 Host 是 IP 字面量（局域网地址）也不认。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/photos",
            headers={"Host": f"192.168.1.50:{port}"},
        )
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(request)
        assert excinfo.value.code == 403
    finally:
        server.shutdown()
        server.server_close()


def test_bye_endpoint_flags_shutdown_and_new_request_clears_it(photo_dir, tmp_path):
    """页面关闭发 /api/bye；随后又有请求（刷新）就把关停信号清掉。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        request = urllib.request.Request(
            base + "/api/bye?session=" + server.session, data=b"", method="POST"
        )
        with urllib.request.urlopen(request) as res:
            assert res.status == 204
        assert server.bye_at is not None

        with urllib.request.urlopen(base + "/api/photos") as res:
            assert res.status == 200
        assert server.bye_at is None
    finally:
        server.shutdown()
        server.server_close()


def test_bye_requires_session(photo_dir, tmp_path):
    """关停信号要带 session，否则别的站点能把本地服务关掉。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(
                urllib.request.Request(base + "/api/bye", data=b"", method="POST")
            )
        assert excinfo.value.code == 403
        assert server.bye_at is None

        with urllib.request.urlopen(
            urllib.request.Request(
                base + "/api/bye?session=" + server.session, data=b"", method="POST"
            )
        ) as res:
            assert res.status == 204
        assert server.bye_at is not None
    finally:
        server.shutdown()
        server.server_close()


def test_geofiles_upload_stores_copy_and_keeps_relative_path(photo_dir, tmp_path):
    """浏览器导入的文件落到服务端副本：重启后仍在地图上，且保留相对路径。"""
    work = tmp_path / "work"
    server = build_server(photo_dir, TILES, workdir=work, port=0)
    payload = base64.b64encode(
        '{"type":"FeatureCollection","features":[]}'.encode("utf-8")
    ).decode("ascii")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with _post_json(base, "/api/geofiles/upload", {
            "session": server.session,
            "files": [{
                "name": "西湖.geojson",
                "rel": "旅行/2024/西湖.geojson",
                "folder": "旅行",
                "data": payload,
            }],
        }) as res:
            data = json.loads(res.read().decode("utf-8"))
        assert data["added"] == 1
        assert data["skipped"] == []
        entry = data["entries"][0]
        assert entry["rel"] == "旅行/2024/西湖.geojson"
        assert entry["folder"] == "旅行"
        assert entry["source"] == "import"
        assert Path(entry["path"]).exists()
        # 副本保留导入时的目录层级与文件名，不换哈希名
        copy = Path(entry["path"])
        assert copy.name == "西湖.geojson"
        assert copy.parent.name == "2024"
        assert copy.parent.parent.name == "旅行"
        # 侧栏显示路径：分组与顶层目录名相同就不重复一遍
        assert entry["display"] == "旅行/2024/西湖.geojson"

        with urllib.request.urlopen(
            base + "/api/geofiles/content?path=" + urllib.parse.quote(entry["path"])
        ) as res:
            assert json.loads(res.read().decode("utf-8"))["type"] == "FeatureCollection"

        # 换一个 server 实例（相当于重启），注册表与副本都还在
        server.shutdown()
        server.server_close()
        again = build_server(photo_dir, TILES, workdir=work, port=0)
        entries = again.geofiles.list()
        assert len(entries) == 1
        assert entries[0]["rel"] == "旅行/2024/西湖.geojson"
        assert Path(entries[0]["path"]).exists()
    finally:
        server.shutdown()
        server.server_close()


def test_geofiles_upload_skips_unsupported_and_keeps_session_guard(photo_dir, tmp_path):
    """不支持的文件类型要如实报跳过；没有 session 一律拒。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        payload = base64.b64encode(b"x").decode("ascii")
        with _post_json(base, "/api/geofiles/upload", {
            "session": server.session,
            "files": [{"name": "notes.txt", "rel": "notes.txt", "data": payload}],
        }) as res:
            data = json.loads(res.read().decode("utf-8"))
        assert data["added"] == 0
        assert data["skipped"] == ["notes.txt"]

        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(
                urllib.request.Request(
                    base + "/api/geofiles/upload",
                    data=json.dumps({"files": []}).encode("utf-8"),
                    method="POST",
                    headers={"Content-Type": "application/json"},
                )
            )
        assert excinfo.value.code == 409
    finally:
        server.shutdown()
        server.server_close()


def test_photos_payload_is_reused_when_nothing_changed(photo_dir, tmp_path):
    """库没变时两次轮询应当给同一份字节，不用每次都重新序列化。"""
    from photonmap.live import _PhotosCache

    cache = _PhotosCache()
    cache.put("wgs84", 3, b"payload")
    assert cache.get("wgs84", 3) == b"payload"
    # 代号变了说明数据变了，缓存不能再用
    assert cache.get("wgs84", 4) is None


def test_photos_cache_evicts_when_over_budget():
    from photonmap.live import _PhotosCache

    cache = _PhotosCache(max_bytes=20)
    cache.put("a", 1, b"x" * 15)
    cache.put("b", 1, b"y" * 15)
    # 超预算，最早写进去的那份被丢掉
    assert cache.get("a", 1) is None
    assert cache.get("b", 1) == b"y" * 15


def test_photos_response_is_byte_identical_between_polls(photo_dir, tmp_path):
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/api/photos") as res:
            first = res.read()
        with urllib.request.urlopen(base + "/api/photos") as res:
            second = res.read()
        assert first == second
    finally:
        server.shutdown()
        server.server_close()


def test_photos_response_reflects_new_thumbnail(photo_dir, tmp_path):
    """前端截帧上传后，下一次轮询就要看到新的缩略图。

    版本号不会因为换缩略图而变，但数据变了，缓存必须失效。
    """
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        before = _get_json(base, "/api/photos")
        row = before["photos"][0]
        key = row["key"]
        thumbs = server.library.assets_dir / "thumbs"
        markers = server.library.assets_dir / "markers"
        thumbs.mkdir(parents=True, exist_ok=True)
        markers.mkdir(parents=True, exist_ok=True)
        thumb = thumbs / f"{key}.jpg"
        marker = markers / f"{key}.jpg"
        Image.new("RGB", (16, 16), (1, 2, 3)).save(thumb)
        Image.new("RGB", (16, 16), (1, 2, 3)).save(marker)
        assert server.library.set_video_thumb(key, thumb, marker) is True

        after = _get_json(base, "/api/photos")
        assert after["version"] == before["version"]
        again = next(p for p in after["photos"] if p["key"] == key)
        assert again["thumb"].endswith(".jpg")
    finally:
        server.shutdown()
        server.server_close()


def test_ai_locate_returns_resolved_places(photo_dir, tmp_path, monkeypatch):
    """AI 猜的地名要被解析成坐标一起返回，并写进库成为候选。

    前端拿到坐标就能直接落点，不用再搜一次；写进库之后，
    这张照片的候选里会出现「AI 识别地名」这一类。
    """
    from photonmap import ai

    monkeypatch.setattr(ai, "available", lambda: (True, ""))
    monkeypatch.setattr(ai, "suggest_places", lambda image, context="": ["西湖", "断桥"])

    class _FakeGeocoder:
        def __init__(self):
            self.calls = []

        def search(self, query, limit=5, engine=None, near=None):
            self.calls.append(query)
            return [{"lat": 30.24, "lon": 120.14, "label": query, "detail": ""}]

    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    fake = _FakeGeocoder()
    server.geocoder = fake
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        pending = _get_json(base, "/api/photos")["pending"]
        assert pending, "应该有待确认照片"
        key = pending[0]["key"]

        with _post_json(base, "/api/ai/locate", {"key": key, "session": server.session}) as res:
            payload = json.loads(res.read().decode("utf-8"))

        assert payload["ok"] is True
        assert payload["suggestions"] == ["西湖", "断桥"]
        assert len(payload["places"]) == 2
        assert payload["places"][0]["name"] == "西湖"
        assert payload["places"][0]["lat"] == 30.24
        assert payload["places"][0]["lon"] == 120.14
        assert fake.calls == ["西湖", "断桥"]

        # 已经写进库 → 候选里出现 ai_name
        after = _get_json(base, "/api/photos")["pending"]
        row = next(p for p in after if p["key"] == key)
        kinds = {c["kind"] for c in row["candidates"]}
        assert "ai_name" in kinds, kinds
    finally:
        server.shutdown()
        server.server_close()


def test_ai_locate_keeps_suggestions_when_geocode_fails(photo_dir, tmp_path, monkeypatch):
    """地理编码查不到坐标时，地名本身仍然要返回。

    前端会把没坐标的地名填进搜索框，让用户自己搜。
    """
    from photonmap import ai

    monkeypatch.setattr(ai, "available", lambda: (True, ""))
    monkeypatch.setattr(ai, "suggest_places", lambda image, context="": ["虚构地名"])

    class _FailGeocoder:
        def search(self, query, limit=5, engine=None, near=None):
            return []

    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    server.geocoder = _FailGeocoder()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        key = _get_json(base, "/api/photos")["pending"][0]["key"]
        with _post_json(base, "/api/ai/locate", {"key": key, "session": server.session}) as res:
            payload = json.loads(res.read().decode("utf-8"))
        assert payload["suggestions"] == ["虚构地名"]
        assert payload["places"] == []
    finally:
        server.shutdown()
        server.server_close()


def test_ai_locate_returns_resolved_places(photo_dir, tmp_path, monkeypatch):
    """AI 猜的地名要被解析成坐标一起返回，并写进库成为候选。

    前端拿到坐标就能直接落点，不用再搜一次；写进库之后，
    这张照片的候选里会出现「AI 识别地名」这一类。
    """
    from photonmap import ai

    monkeypatch.setattr(ai, "available", lambda: (True, ""))
    monkeypatch.setattr(ai, "suggest_places", lambda image, context="": ["西湖", "断桥"])

    class _FakeGeocoder:
        def __init__(self):
            self.calls = []

        def search(self, query, limit=5, engine=None, near=None):
            self.calls.append(query)
            return [{"lat": 30.24, "lon": 120.14, "label": query, "detail": ""}]

    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    fake = _FakeGeocoder()
    server.geocoder = fake
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        pending = _get_json(base, "/api/photos")["pending"]
        assert pending, "应该有待确认照片"
        key = pending[0]["key"]

        with _post_json(base, "/api/ai/locate", {"key": key, "session": server.session}) as res:
            payload = json.loads(res.read().decode("utf-8"))

        assert payload["ok"] is True
        assert payload["suggestions"] == ["西湖", "断桥"]
        assert len(payload["places"]) == 2
        assert payload["places"][0]["name"] == "西湖"
        assert payload["places"][0]["lat"] == 30.24
        assert payload["places"][0]["lon"] == 120.14
        assert fake.calls == ["西湖", "断桥"]

        # 已经写进库 → 候选里出现 ai_name
        after = _get_json(base, "/api/photos")["pending"]
        row = next(p for p in after if p["key"] == key)
        kinds = {c["kind"] for c in row["candidates"]}
        assert "ai_name" in kinds, kinds
    finally:
        server.shutdown()
        server.server_close()


def test_ai_locate_keeps_suggestions_when_geocode_fails(photo_dir, tmp_path, monkeypatch):
    """地理编码查不到坐标时，地名本身仍然要返回。

    前端会把没坐标的地名填进搜索框，让用户自己搜。
    """
    from photonmap import ai

    monkeypatch.setattr(ai, "available", lambda: (True, ""))
    monkeypatch.setattr(ai, "suggest_places", lambda image, context="": ["虚构地名"])

    class _FailGeocoder:
        def search(self, query, limit=5, engine=None, near=None):
            return []

    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    server.geocoder = _FailGeocoder()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        key = _get_json(base, "/api/photos")["pending"][0]["key"]
        with _post_json(base, "/api/ai/locate", {"key": key, "session": server.session}) as res:
            payload = json.loads(res.read().decode("utf-8"))
        assert payload["suggestions"] == ["虚构地名"]
        assert payload["places"] == []
    finally:
        server.shutdown()
        server.server_close()
