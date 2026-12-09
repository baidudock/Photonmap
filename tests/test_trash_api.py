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


def test_trash_moves_photo_out_of_library(photo_dir, tmp_path):
    with _running(photo_dir, tmp_path) as (server, base):
        key = server.library.rows()["photos"][0]["key"]
        source = server.library.source_of(key)
        write_sidecar(source, 31.0, 121.0)
        before = server.library.version

        data = _post_trash(base, server, [key])

        assert data["ok"] is True
        assert len(data["moved"]) == 1 and data["errors"] == []
        assert not source.exists()
        assert not sidecar_path(source).exists()
        trash_dir = tmp_path / "work" / "trash"
        assert (trash_dir / data["moved"][0]["id"]).is_file()
        assert (trash_dir / (data["moved"][0]["id"] + ".photonmap.json")).is_file()
        assert key not in {row["key"] for row in server.library.rows()["photos"]}
        assert server.library.version > before


def test_trash_rejects_whole_batch_on_one_bad_token(photo_dir, tmp_path):
    """一张令牌不合法就整批 409，一张都不能动。"""
    with _running(photo_dir, tmp_path) as (server, base):
        keys = [row["key"] for row in server.library.rows()["photos"][:2]]
        tokens = _open_tokens(base, keys, server.session)
        tokens[keys[1]] = "deadbeef"
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _post_json(base, "/api/photos/trash", {
                "session": server.session, "items": _trash_items(base, keys, tokens),
            })
        assert excinfo.value.code == 409
        for key in keys:
            assert server.library.source_of(key).exists()
        assert (tmp_path / "work" / "trash").exists() is False or not list(
            (tmp_path / "work" / "trash").glob("*")
        )


def test_trash_token_is_consumed(photo_dir, tmp_path):
    with _running(photo_dir, tmp_path) as (server, base):
        key = server.library.rows()["photos"][0]["key"]
        tokens = _open_tokens(base, [key], server.session)
        payload = {"session": server.session, "items": _trash_items(base, [key], tokens)}
        with _post_json(base, "/api/photos/trash", payload):
            pass
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _post_json(base, "/api/photos/trash", payload)
        assert excinfo.value.code == 409


def test_trash_requires_session(photo_dir, tmp_path):
    with _running(photo_dir, tmp_path) as (server, base):
        key = server.library.rows()["photos"][0]["key"]
        tokens = _open_tokens(base, [key], server.session)
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _post_json(base, "/api/photos/trash", {
                "session": "wrong", "items": _trash_items(base, [key], tokens),
            })
        assert excinfo.value.code == 409
        assert server.library.source_of(key).exists()


def test_trash_reports_per_key_errors(photo_dir, tmp_path):
    """单张失败不影响其它张：文件已被外部删掉的那张进 errors。"""
    with _running(photo_dir, tmp_path) as (server, base):
        keys = [row["key"] for row in server.library.rows()["photos"][:2]]
        tokens = _open_tokens(base, keys, server.session)
        server.library.source_of(keys[0]).unlink()      # 模拟被资源管理器删掉

        with _post_json(base, "/api/photos/trash", {
            "session": server.session, "items": _trash_items(base, keys, tokens),
        }) as res:
            data = json.loads(res.read().decode("utf-8"))

        assert data["ok"] is True
        assert [item["key"] for item in data["moved"]] == [keys[1]]
        assert [item["key"] for item in data["errors"]] == [keys[0]]
        assert server.library.source_of(keys[1]) is None or not server.library.source_of(keys[1]).exists()


def test_trash_list_endpoint(photo_dir, tmp_path):
    """删照片不删缩略图：回收站列表还要靠它显示。"""
    with _running(photo_dir, tmp_path) as (server, base):
        row = server.library.rows()["photos"][0]
        _post_trash(base, server, [row["key"]])

        with urllib.request.urlopen(base + "/api/trash") as res:
            data = json.loads(res.read().decode("utf-8"))

        assert data["ok"] is True
        assert len(data["items"]) == 1
        item = data["items"][0]
        assert item["name"] == row["name"]
        assert item["origin"]
        assert item["deleted_at"]
        assert item["size"] > 0
        assert item["thumb"].startswith("/files/thumbs/")
        thumb = tmp_path / "work" / "files" / "thumbs" / f"{row['key']}.jpg"
        assert thumb.is_file()

        with urllib.request.urlopen(base + item["thumb"]) as res:
            assert res.status == 200


def test_trash_restore_puts_photo_back(photo_dir, tmp_path):
    with _running(photo_dir, tmp_path) as (server, base):
        row = server.library.rows()["photos"][0]
        key, source = row["key"], server.library.source_of(row["key"])
        original = source.read_bytes()
        _post_trash(base, server, [key])
        assert not source.exists()

        with urllib.request.urlopen(base + "/api/trash") as res:
            item = json.loads(res.read().decode("utf-8"))["items"][0]
        with _post_json(base, "/api/trash/restore", {
            "session": server.session, "id": item["id"],
        }) as res:
            data = json.loads(res.read().decode("utf-8"))

        assert data["ok"] is True
        assert source.read_bytes() == original
        assert key in {r["key"] for r in server.library.rows()["photos"]}
        with urllib.request.urlopen(base + "/api/trash") as res:
            assert json.loads(res.read().decode("utf-8"))["items"] == []


def test_trash_purge_deletes_for_good(photo_dir, tmp_path):
    with _running(photo_dir, tmp_path) as (server, base):
        key = server.library.rows()["photos"][0]["key"]
        _post_trash(base, server, [key])
        with urllib.request.urlopen(base + "/api/trash") as res:
            item = json.loads(res.read().decode("utf-8"))["items"][0]

        with _post_json(base, "/api/trash/purge", {
            "session": server.session, "id": item["id"],
        }) as res:
            assert json.loads(res.read().decode("utf-8"))["ok"] is True

        assert not (tmp_path / "work" / "trash" / item["id"]).exists()
        with urllib.request.urlopen(base + "/api/trash") as res:
            assert json.loads(res.read().decode("utf-8"))["items"] == []


@pytest.mark.parametrize("bad", ["nope", "../../etc/passwd", "", ".."])
def test_trash_restore_rejects_unknown_id(photo_dir, tmp_path, bad):
    """回收站里有真条目时，非法 id 仍要被拒，且不能动到那条真条目。"""
    with _running(photo_dir, tmp_path) as (server, base):
        key = server.library.rows()["photos"][0]["key"]
        _post_trash(base, server, [key])

        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _post_json(base, "/api/trash/restore", {"session": server.session, "id": bad})
        assert excinfo.value.code in (400, 404)

        with urllib.request.urlopen(base + "/api/trash") as res:
            assert len(json.loads(res.read().decode("utf-8"))["items"]) == 1


def test_trash_endpoints_require_session(photo_dir, tmp_path):
    with _running(photo_dir, tmp_path) as (server, base):
        for path in ("/api/trash/restore", "/api/trash/purge"):
            with pytest.raises(urllib.error.HTTPError) as excinfo:
                _post_json(base, path, {"session": "wrong", "id": "x"})
            assert excinfo.value.code == 409


def test_trash_purge_all_endpoint(tmp_path):
    """一键清空回收站。

    清空是**后台**做的（2026-12-09）：接口立刻返回，文件一个个删。
    响应里的 deleted 是 0（还没删），pending 是「一共要删几张」；
    真正删完要等后台任务跑完。
    """
    photos = tmp_path / "photos"
    photos.mkdir()
    write_gps_photo(photos / "a.jpg", 31.0, 121.0, datetime(2024, 5, 1, 10, 0, 0))
    write_gps_photo(photos / "b.jpg", 31.1, 121.1, datetime(2024, 5, 1, 11, 0, 0))
    server = build_server(photos, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        rows = _get_json(base, "/api/photos")["photos"]
        keys = [row["key"] for row in rows]
        _post_trash(base, server, keys)
        assert len(_get_json(base, "/api/trash")["items"]) == 2

        with _post_json(base, "/api/trash/purge-all", {"session": server.session}) as res:
            body = json.loads(res.read().decode("utf-8"))
        assert body["ok"] is True
        # 接口立刻返回：要删几张是 pending，不是 deleted
        assert body["pending"] == 2

        # 等后台删完
        server.wait_jobs()
        assert _get_json(base, "/api/trash")["items"] == []
        # 回收站目录里不该再有照片（index.json 是索引本身，一直在）
        trash_dir = tmp_path / "work" / "trash"
        leftovers = [
            p for p in trash_dir.glob("*")
            if p.name != "index.json"
        ]
        assert not leftovers, "还有照片没删掉：%s" % [p.name for p in leftovers]
    finally:
        server.shutdown()
        server.server_close()


def test_trash_purge_all_requires_session(tmp_path):
    photos = tmp_path / "photos"
    photos.mkdir()
    write_gps_photo(photos / "a.jpg", 31.0, 121.0, datetime(2024, 5, 1, 10, 0, 0))
    server = build_server(photos, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _post_json(base, "/api/trash/purge-all", {})
        assert excinfo.value.code == 409
    finally:
        server.shutdown()
        server.server_close()
