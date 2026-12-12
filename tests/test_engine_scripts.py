"""引擎页「渲染后的 JS」回归测试。

2026-12-03 的 SDK 异步加载改造（7585d03）留下两个一直没被发现的 bug：
  - 百度模板把主逻辑包进 _pmOnBaiduReady，漏了末尾的 `};` → 整段脚本
    SyntaxError，地图根本不初始化，表现出来是「AK 错误」；
  - 高德模板把主逻辑复制进 _pmOnAMapReady 后没删顶层旧版 → 顶层执行
    抛 `ReferenceError: map is not defined`，后面的热力图/聚类/消息全断。
原有测试只断言模板能渲染、文件存在，从不看渲染出来的 JS，所以全绿。

这里直接拿服务端渲染后的页面，逐个内联脚本做语法检查，并钉住上面
两类结构问题。没有 node 时语法检查跳过（结构断言照样跑），CI 的
frontend job 另有一份 JS 侧检查。
"""

from __future__ import annotations

import re
import shutil
import subprocess
import threading
import urllib.request

import pytest

from photonmap.server import build_server
from test_helpers import TILES

ROUTES = ("/map/amap-js", "/map/baidu", "/map/leaflet", "/map/google", "/map/amap")
OFFICIAL = ("/map/amap-js", "/map/baidu")

_SCRIPT_RE = re.compile(r"<script(?:\s[^>]*)?>(.*?)</script>", re.S)


def _inline_scripts(page: str) -> list[str]:
    """取出所有有内容的内联 <script> 块（外链的返回空串）。"""
    return [block for block in _SCRIPT_RE.findall(page) if block.strip()]


def _main_script(page: str) -> str:
    """主逻辑脚本块：包含就绪回调定义的那一个。"""
    for block in _inline_scripts(page):
        if "_pmOnAMapReady = function" in block or "_pmOnBaiduReady = function" in block:
            return block
    raise AssertionError("页面里找不到就绪回调所在的脚本块")


@pytest.fixture
def served_pages(photo_dir, tmp_path):
    server = build_server(
        photo_dir, TILES, workdir=tmp_path / "work", port=0,
        amap_js_key="TESTKEY", amap_js_code="TESTCODE", baidu_ak="TESTAK",
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        pages = {}
        for route in ROUTES:
            with urllib.request.urlopen(base + route, timeout=10) as res:
                pages[route] = res.read().decode("utf-8")
        yield pages
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("route", ROUTES)
def test_rendered_engine_scripts_parse(served_pages, tmp_path, route):
    """渲染后的每个内联脚本都要能被 JS 解析器接受。百度那次漏 `};` 就靠这条抓。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("本机没有 node，语法检查交给 CI 的 frontend job")
    blocks = _inline_scripts(served_pages[route])
    assert blocks, route + " 没有内联脚本"
    for i, block in enumerate(blocks):
        f = tmp_path / f"block_{i}.js"
        f.write_text(block, encoding="utf-8")
        proc = subprocess.run(
            [node, "--check", str(f)], capture_output=True, text=True,
        )
        assert proc.returncode == 0, f"{route} 第 {i} 个脚本块语法错误：{proc.stderr}"


@pytest.mark.parametrize("route", OFFICIAL)
def test_ready_callback_is_closed(served_pages, route):
    """就绪回调必须正确闭合，且整页只有一份主逻辑。"""
    main = _main_script(served_pages[route])
    ready = "_pmOnAMapReady" if route == "/map/amap-js" else "_pmOnBaiduReady"
    assert main.count(ready + " = function") == 1
    assert main.rstrip().endswith("};"), "就绪回调没有以 }; 闭合"
    # 顶层只允许一份 adapter / 聚类 / 热力图；高德修复前是两份
    assert main.count("const adapter = {") == 1
    assert main.count("new PhotoMap.ClusterView(") == 1
    assert main.count("PhotoMap.createHeatmap(") == 1


@pytest.mark.parametrize("route", OFFICIAL)
def test_parent_origin_is_outer_scope(served_pages, route):
    """PARENT_ORIGIN 要在顶层：postToParent / _pmFlushBuffer 定义在顶层，
    包进就绪回调会让它们取不到这个常量，发消息直接 ReferenceError。"""
    main = _main_script(served_pages[route])
    ready = "_pmOnAMapReady" if route == "/map/amap-js" else "_pmOnBaiduReady"
    assert main.index("const PARENT_ORIGIN =") < main.index(ready + " = function")
    assert main.count("const PARENT_ORIGIN =") == 1


def test_amap_activephotos_is_defined(served_pages):
    """高德页的 onDrag / onMarkerContext 按 activePhotos 映射下标，
    改造提交只加了引用却没加定义，关掉视频或拖动标记就会抛错。"""
    main = _main_script(served_pages["/map/amap-js"])
    assert "let activePhotos = PHOTOS.slice();" in main
    assert "new PhotoMap.ClusterView(activePhotos, adapter" in main
    assert "activePhotos = PHOTOS.slice();" in main  # applyPhotos 里同步
