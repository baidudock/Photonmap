"""后台加载与进度提示的测试。

2026-12-09 改的三件事：
  1. 启动时目录大 → 服务**先起来**，照片在后台一批批出现（不等全部扫完）
  2. import anthropic 要 6.5 秒 → 挪到后台算，别挡着启动
  3. 删除/清空回收站是后台任务 → 前端要有「正在搬运 N/M」的提示
"""

import json
import threading
import time
import urllib.request
from pathlib import Path

from PIL import Image

from photonmap.launcher import _eta_text, _progress_text, _show_progress
from photonmap.live import build_server
from photonmap.server import asset_key
from tools.serve_for_ui import TILES


def _make_photos(root: Path, count: int) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        Image.new("RGB", (48, 48), (i % 255, 100, 200)).save(root / f"p{i:03d}.jpg")


def _get_json(base: str, path: str):
    with urllib.request.urlopen(base + path, timeout=15) as res:
        return json.loads(res.read().decode("utf-8"))


def _post_json(base: str, path: str, payload: dict):
    req = urllib.request.Request(
        base + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=30) as res:
        return json.loads(res.read().decode("utf-8"))


# ------------------------------------------------------------------ 启动：服务先起来


def test_background_scan_returns_before_photos_are_ready(tmp_path):
    """服务必须先起来 —— 不能等全部缩略图生成完。"""
    photos = tmp_path / "photos"
    _make_photos(photos, 40)

    server = build_server(
        photos, TILES, workdir=tmp_path / "work", port=0, background_scan=True
    )
    try:
        # 服务对象已经在手上了 —— 调用方现在就能开浏览器
        assert server.deferred_scan is True
        # 扫描还没开始，所以照片还没加载
        assert server.library.loading_state()["total"] == 0
    finally:
        server.server_close()


def test_deferred_scan_loads_photos_in_batches(tmp_path):
    """延后启动的扫描会把照片一批批加载出来。"""
    photos = tmp_path / "photos"
    _make_photos(photos, 60)

    server = build_server(
        photos, TILES, workdir=tmp_path / "work", port=0, background_scan=True
    )
    try:
        server.start_deferred_scan()
        library = server.library
        # 等扫描结束
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            state = library.loading_state()
            if not state["active"] and state["done"] > 0:
                break
            time.sleep(0.05)
        state = library.loading_state()
        assert state["active"] is False
        assert state["done"] == 60
        assert state["total"] == 60
        rows = library.rows()
        assert len(rows["photos"]) + len(rows["pending"]) == 60
    finally:
        server.server_close()


def test_refresh_does_not_run_while_background_scan_in_progress(tmp_path):
    """后台扫描还在跑时，Watcher 的 refresh() 不能跟着再扫一遍。

    2026-12-18 踩到：Watcher 每 2 秒轮询，启动那十几秒里撞上后台扫描，
    跑完整 _rebuild（几千张重读、缩略图再刷失败日志），启动被拖慢。
    """
    photos = tmp_path / "photos"
    _make_photos(photos, 4)
    server = build_server(
        photos, TILES, workdir=tmp_path / "work", port=0, background_scan=True
    )

    class _Running:
        def is_alive(self):
            return True

    try:
        server.library._loading_thread = _Running()
        assert server.library.refresh() is False
    finally:
        server.library._loading_thread = None
        server.server_close()


def test_second_open_with_cached_index_still_shows_photos(tmp_path):
    """第二次打开（索引缓存命中）也必须把照片行建出来。

    2026-12-18 踩到：_load_index 恢复 entries/stamps 后，
    后台扫描一看「目录没变化」就直接 return，_rows 一直是空的 ——
    页面一张照片都没有。修法：只有行数据建好过（_rows_ready）才允许短路。
    """
    photos = tmp_path / "photos"
    _make_photos(photos, 24)
    workdir = tmp_path / "work"

    def wait_ready(server):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            state = server.library.loading_state()
            rows = server.library.rows()
            if not state["active"] and state["done"] > 0:
                return rows
            time.sleep(0.05)
        raise AssertionError("后台扫描超时")

    first = build_server(
        photos, TILES, workdir=workdir, port=0, background_scan=True
    )
    try:
        first.start_deferred_scan()
        rows = wait_ready(first)
        assert len(rows["photos"]) + len(rows["pending"]) == 24
    finally:
        first.server_close()

    second = build_server(
        photos, TILES, workdir=workdir, port=0, background_scan=True
    )
    try:
        second.start_deferred_scan()
        rows = wait_ready(second)
        assert len(rows["photos"]) + len(rows["pending"]) == 24
    finally:
        second.server_close()


def test_loading_endpoint_reports_progress(tmp_path):
    """/api/loading 能报出加载进度。"""
    photos = tmp_path / "photos"
    _make_photos(photos, 30)

    server = build_server(
        photos, TILES, workdir=tmp_path / "work", port=0, background_scan=True
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        server.start_deferred_scan()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            data = _get_json(base, "/api/loading")
            if not data["active"] and data["done"] > 0:
                break
            time.sleep(0.05)
        data = _get_json(base, "/api/loading")
        assert data["ok"] is True
        assert data["done"] == 30
        assert data["total"] == 30
    finally:
        server.shutdown()
        server.server_close()


# ------------------------------------------------------------------ 加载状态的三态
#
# 2026-12-10 用户报「侧栏一直显示处理中…，也没有总数」。
# 查出来根因之一是「扫描还没开始」与「已经扫完」在接口上分不开 ——
# 两者都是 active=false、elapsed=null，前端没法判断还要不要继续轮询。
#
# 现在用三个正交标志：
#   active   —— 服务端此刻还在处理
#   started  —— 加载**曾经开始过**（区分「还没开始」与「已结束」）
#   finished —— 加载**已经结束**


def test_loading_state_distinguishes_not_started_from_finished(tmp_path):
    """扫描没开始时 started/finished 都要是 False —— 前端据此继续等。"""
    photos = tmp_path / "photos"
    _make_photos(photos, 5)

    server = build_server(
        photos, TILES, workdir=tmp_path / "work", port=0, background_scan=True
    )
    try:
        state = server.library.loading_state()
        assert state["active"] is False, "还没扫描，不该说在处理"
        assert state["started"] is False, "还没扫描，不该说已经开始"
        assert state["finished"] is False, "还没扫描，不该说已经结束"
        assert state["elapsed"] is None
    finally:
        server.server_close()


def test_loading_state_reports_started_and_finished_after_scan(tmp_path):
    """扫完之后 started 与 finished 都要为 True —— 前端据此收起提示条。"""
    photos = tmp_path / "photos"
    _make_photos(photos, 5)

    server = build_server(
        photos, TILES, workdir=tmp_path / "work", port=0, background_scan=True
    )
    try:
        server.start_deferred_scan()
        library = server.library
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            state = library.loading_state()
            if state["finished"]:
                break
            time.sleep(0.05)
        state = library.loading_state()
        assert state["finished"] is True, "扫完了该报 finished"
        assert state["started"] is True, "扫过了该报 started"
        assert state["active"] is False
        assert state["done"] == state["total"] == 5
    finally:
        server.server_close()


def test_loading_endpoint_exposes_started_and_finished(tmp_path):
    """/api/loading 要把三个标志都透出来。"""
    photos = tmp_path / "photos"
    _make_photos(photos, 3)

    server = build_server(
        photos, TILES, workdir=tmp_path / "work", port=0, background_scan=True
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        data = _get_json(base, "/api/loading")
        assert "started" in data, "接口缺 started"
        assert "finished" in data, "接口缺 finished"
        assert data["started"] is False
        assert data["finished"] is False
    finally:
        server.shutdown()
        server.server_close()


# ------------------------------------------------------------------ 后台任务进度


def test_trash_endpoint_reports_job_progress(tmp_path):
    """删除照片时 /api/trash 要报出「正在搬运」的进度。"""
    photos = tmp_path / "photos"
    _make_photos(photos, 3)

    server = build_server(photos, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        data = _get_json(base, "/api/photos")
        # 没写坐标的照片在「待确认」里，两个列表都要看
        rows = data["photos"] + data["pending"]
        key = rows[0]["key"]
        tokens = _post_json(
            base, "/api/locate/open", {"members": [key], "session": server.session}
        )["tokens"]
        _post_json(
            base,
            "/api/photos/trash",
            {
                "session": server.session,
                "items": [{"key": key, "token": tokens[key]}],
            },
        )
        # 搬运期间（或刚结束时）都应该能看到 jobs 字段
        data = _get_json(base, "/api/trash")
        assert "jobs" in data
        server.wait_jobs()
        # 搬完了 jobs 就该空了
        data = _get_json(base, "/api/trash")
        assert data["jobs"] == {}
    finally:
        server.shutdown()
        server.server_close()


def test_job_progress_is_cleared_when_done(tmp_path):
    """任务跑完后进度要从表里摘掉（不然前端会一直显示「正在搬运」）。"""
    photos = tmp_path / "photos"
    _make_photos(photos, 1)
    server = build_server(photos, TILES, workdir=tmp_path / "work", port=0)
    try:
        server.submit_job("测试任务", lambda: None, total=3)
        server.wait_jobs()
        assert server.job_progress() == {}
    finally:
        server.server_close()


# ------------------------------------------------------------------ AI 可用性探测


def test_ai_endpoint_reports_ready_flag(tmp_path, monkeypatch):
    """/api/ai 要带 ready —— 前端靠它决定要不要继续重试。

    只查一次是不够的：后台 import anthropic 要几秒，页面打开那一瞬间
    问到的永远是 False，「AI 识别地名」按钮就永远不显示。
    """
    import photonmap.live as live

    # 别让真的后台探测线程来搅局（它可能在中途翻转 ready）
    monkeypatch.setattr(live, "_ai_available_async", lambda: None)
    cache = {"value": False, "ready": False}
    monkeypatch.setattr(live, "_AI_AVAILABLE_CACHE", cache)

    photos = tmp_path / "photos"
    _make_photos(photos, 1)
    server = build_server(photos, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        first = _get_json(base, "/api/ai")
        assert first["ok"] is True
        assert first["ready"] is False, "探测没完成时不该说 ready"
        assert first["available"] is False

        # 模拟后台线程算完了
        cache.update({"value": True, "ready": True})
        done = _get_json(base, "/api/ai")
        assert done["ready"] is True
        assert done["available"] is True
    finally:
        server.shutdown()
        server.server_close()


# ------------------------------------------------------------------ ETA 文案


def test_eta_text_scales_with_progress():
    now = time.monotonic()
    assert _eta_text(0, 100, now) == ""
    assert _eta_text(100, 100, now - 5) == ""
    assert "预计还需" in _eta_text(50, 100, now - 2)


def test_eta_text_says_almost_done():
    now = time.monotonic()
    assert _eta_text(99, 100, now - 2) == "即将完成"


def test_progress_text_mentions_can_look_now():
    """进度文案必须告诉用户「可以先看」—— 这是本次改动的核心。"""
    text = _progress_text({"done": 10, "total": 100, "started": time.monotonic() - 1})
    assert "10/100" in text
    assert "可以先看" in text


def test_progress_text_without_total():
    text = _progress_text({"done": 0, "total": 0, "started": None})
    assert "正在扫描" in text or "正在加载" in text
