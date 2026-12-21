"""批量 AI 识别（/api/ai/locate-batch）。

重点验：
1. 一张失败不拖垮整批，逐张结果能区分成功/失败
2. 全部识别完只重建一次索引（逐张写会卡几分钟）—— 用 library 的
   set_ai_suggestions_batch 调用次数证明
3. 数量上限、去重、session 校验
4. 只认待确认照片，已定位的不猜
"""

from __future__ import annotations

import json
import threading
from datetime import datetime

import pytest
from PIL import Image

from photonmap.live import build_server
from tests.test_api import _get_json, _post_json

TILES = []


def _add_pending_photos(directory, n: int = 3) -> None:
    """再造几张无 GPS 照片，让夹具有多张待确认可批量识别。

    conftest 的 photo_dir 只有 1 张无 GPS；批量测试需要至少 2 张。
    给不同的拍摄时间，免得被当成同一张的副本折叠掉。
    """
    for i in range(n):
        Image.new("RGB", (64, 48), (i * 30, 10, 10)).save(
            directory / f"batch_{i}.jpg"
        )


class _FakeGeocoder:
    def __init__(self, fail_for: tuple[str, ...] = ()):
        self.calls: list[str] = []
        self.fail_for = fail_for

    def search(self, query, limit=5, engine=None, near=None):
        self.calls.append(query)
        if query in self.fail_for:
            return []
        return [{"lat": 30.24, "lon": 120.14, "label": query, "detail": ""}]


def _serve(photo_dir, tmp_path, geocoder, monkeypatch, suggest):
    from photonmap import ai

    monkeypatch.setattr(ai, "available", lambda: (True, ""))
    monkeypatch.setattr(ai, "suggest_places", suggest)
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    server.geocoder = geocoder
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


@pytest.fixture
def pending_keys(photo_dir, tmp_path):
    server = build_server(photo_dir, TILES,
                          workdir=tmp_path / "keys-work", port=0)
    keys = [row["key"] for row in server.library.rows()["pending"]]
    server.shutdown()
    server.server_close()
    return keys


def test_batch_recognizes_multiple_and_writes_once(photo_dir, tmp_path, monkeypatch):
    """多张一次识别成功，且只重建一次索引。"""
    from photonmap.library import PhotoLibrary

    _add_pending_photos(photo_dir)
    geocoder = _FakeGeocoder()
    calls = {"n": 0}

    def suggest(image, context=""):
        calls["n"] += 1
        return [f"地点{calls['n']}"]

    server, thread = _serve(photo_dir, tmp_path, geocoder, monkeypatch, suggest)
    original = PhotoLibrary.set_ai_suggestions
    write_calls = {"n": 0}

    def counting(self, key, places):
        write_calls["n"] += 1
        return original(self, key, places)

    monkeypatch.setattr(PhotoLibrary, "set_ai_suggestions", counting)
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        keys = [row["key"] for row in _get_json(base, "/api/photos")["pending"]][:2]
        assert len(keys) == 2, "夹具至少要有 2 张待确认照片"

        with _post_json(
            base,
            "/api/ai/locate-batch",
            {"keys": keys, "session": server.session},
        ) as res:
            payload = json.loads(res.read().decode("utf-8"))

        assert payload["ok"] is True
        assert payload["total"] == 2
        assert payload["succeeded"] == 2
        assert payload["failed"] == 0
        assert len(payload["results"]) == 2
        # 关键：批量写入路径不走逐张 set_ai_suggestions
        assert write_calls["n"] == 0, write_calls

        after = _get_json(base, "/api/photos")["pending"]
        kinds = {
            row["key"]: {c["kind"] for c in row["candidates"]} for row in after
        }
        for key in keys:
            assert "ai_name" in kinds[key], (key, kinds[key])
    finally:
        server.shutdown()
        server.server_close()


def test_batch_partial_failure_does_not_block_others(photo_dir, tmp_path, monkeypatch):
    """一张的模型调用抛异常，其它照常识别成功。"""
    _add_pending_photos(photo_dir)

    def suggest(image, context=""):
        if calls["n"] == 1:
            calls["n"] += 1
            raise RuntimeError("模型超时")
        calls["n"] += 1
        return ["西湖"]

    calls = {"n": 0}
    geocoder = _FakeGeocoder()
    server, thread = _serve(photo_dir, tmp_path, geocoder, monkeypatch, suggest)
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        keys = [row["key"] for row in _get_json(base, "/api/photos")["pending"]][:2]
        with _post_json(
            base,
            "/api/ai/locate-batch",
            {"keys": keys, "session": server.session},
        ) as res:
            payload = json.loads(res.read().decode("utf-8"))

        assert payload["succeeded"] == 1
        assert payload["failed"] == 1
        bad = [r for r in payload["results"] if not r["ok"]]
        good = [r for r in payload["results"] if r["ok"]]
        assert len(bad) == 1 and len(good) == 1
        assert "模型超时" in bad[0]["error"]
        assert good[0]["places"]
    finally:
        server.shutdown()
        server.server_close()


def test_batch_deduplicates_keys(photo_dir, tmp_path, monkeypatch):
    """同一个 key 传两次只识别一次，不白花两份钱。"""
    calls = {"n": 0}

    def suggest(image, context=""):
        calls["n"] += 1
        return ["西湖"]

    server, thread = _serve(photo_dir, tmp_path, _FakeGeocoder(),
                            monkeypatch, suggest)
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        key = _get_json(base, "/api/photos")["pending"][0]["key"]
        with _post_json(
            base,
            "/api/ai/locate-batch",
            {"keys": [key, key, key], "session": server.session},
        ) as res:
            payload = json.loads(res.read().decode("utf-8"))
        assert payload["total"] == 1
        assert calls["n"] == 1
    finally:
        server.shutdown()
        server.server_close()


def test_batch_skips_located_photos(photo_dir, tmp_path, monkeypatch):
    """已定位的照片不该再拿去猜地名（没有意义还花钱）。"""
    calls = {"n": 0}

    def suggest(image, context=""):
        calls["n"] += 1
        return ["西湖"]

    server, thread = _serve(photo_dir, tmp_path, _FakeGeocoder(),
                            monkeypatch, suggest)
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        data = _get_json(base, "/api/photos")
        located = data["photos"][0]["key"]
        pending = data["pending"][0]["key"]
        with _post_json(
            base,
            "/api/ai/locate-batch",
            {"keys": [located, pending], "session": server.session},
        ) as res:
            payload = json.loads(res.read().decode("utf-8"))
        assert payload["total"] == 2
        assert payload["succeeded"] == 1
        assert payload["results"][0]["ok"] is False
        assert calls["n"] == 1
    finally:
        server.shutdown()
        server.server_close()


def test_batch_enforces_limit(photo_dir, tmp_path, monkeypatch):
    """超过上限直接 400，不去调模型。"""
    calls = {"n": 0}

    def suggest(image, context=""):
        calls["n"] += 1
        return ["西湖"]

    server, thread = _serve(photo_dir, tmp_path, _FakeGeocoder(),
                            monkeypatch, suggest)
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        keys = [f"k{i}" for i in range(31)]
        with pytest.raises(Exception) as excinfo:
            with _post_json(
                base,
                "/api/ai/locate-batch",
                {"keys": keys, "session": server.session},
            ):
                pass
        assert excinfo.value.code == 400
        assert calls["n"] == 0
    finally:
        server.shutdown()
        server.server_close()


def test_batch_requires_session(photo_dir, tmp_path, monkeypatch):
    """没有 session 的批量请求要被拒（防跨站乱花钱）。"""
    calls = {"n": 0}

    def suggest(image, context=""):
        calls["n"] += 1
        return ["西湖"]

    server, thread = _serve(photo_dir, tmp_path, _FakeGeocoder(),
                            monkeypatch, suggest)
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with pytest.raises(Exception) as excinfo:
            with _post_json(base, "/api/ai/locate-batch", {"keys": ["x"]}):
                pass
        assert excinfo.value.code == 409
        assert calls["n"] == 0
    finally:
        server.shutdown()
        server.server_close()
