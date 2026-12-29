import base64
import contextlib
import io
import json
import logging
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


def test_google_and_amap_need_no_key(photo_dir, tmp_path):
    """Google 与高德走官方公开瓦片，没有密钥也能用。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        engines = _shell_engines(base)
        assert engines["google"]["available"] is True
        assert engines["amap"]["available"] is True
        # 百度仍然要自己的 AK
        assert engines["baidu"]["available"] is False
        assert engines["baidu"]["reason"] == "缺少密钥"
    finally:
        server.shutdown()
        server.server_close()


def test_baidu_available_with_ak(photo_dir, tmp_path):
    """给了百度 AK 就该能用。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0,
                          baidu_ak="测试AK")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        engines = _shell_engines(base)
        assert engines["baidu"]["available"] is True
    finally:
        server.shutdown()
        server.server_close()


def test_google_engine_serves_free_tiles(photo_dir, tmp_path):
    """Google 引擎用官方瓦片渲染，不需要 api_key。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/map/google") as res:
            page = res.read().decode("utf-8")
        assert "mt1.google.com" in page
        assert "lyrs=m" in page and "lyrs=s" in page
    finally:
        server.shutdown()
        server.server_close()


def test_amap_engine_serves_free_tiles(photo_dir, tmp_path):
    """高德引擎用公开瓦片渲染。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/map/amap") as res:
            page = res.read().decode("utf-8")
        assert "is.autonavi.com" in page
        assert '"subdomains"' in page
    finally:
        server.shutdown()
        server.server_close()


def test_google_engine_uses_gcj02(photo_dir, tmp_path):
    """Google / 高德在国内是 GCJ-02 基准，接口要按 gcj02 返回坐标。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/api/photos?system=gcj02") as res:
            payload = json.loads(res.read().decode("utf-8"))
        with urllib.request.urlopen(base + "/api/photos") as res:
            wgs = json.loads(res.read().decode("utf-8"))
        shifted = payload["photos"][0]
        origin = wgs["photos"][0]
        assert shifted["lat"] != origin["lat"] or shifted["lon"] != origin["lon"]
    finally:
        server.shutdown()
        server.server_close()


def test_rows_convert_from_library_system(photo_dir, tmp_path):
    """库基准不是 wgs84 时，换算只能做一次。

    行里的坐标已经是库基准了，再换算就得带上 source，
    否则偏移过的值会被当成 WGS-84 又偏一次。
    """
    library = PhotoLibrary(photo_dir, tmp_path / "files", coord_system="gcj02")
    library.refresh()

    row = library.rows("bd09")["photos"][0]
    origin = library.rows("wgs84")["photos"][0]
    expected_lat, expected_lon = coords.convert(origin["wgs_lat"], origin["wgs_lon"], "bd09")
    assert row["lat"] == pytest.approx(expected_lat, abs=1e-6)
    assert row["lon"] == pytest.approx(expected_lon, abs=1e-6)


def test_pending_candidates_follow_library_system(photo_dir, tmp_path):
    """待确认照片的候选位置要和照片坐标用同一个基准。"""
    write_timed_photo(photo_dir / "no_gps.jpg", datetime(2024, 5, 1, 12, 45, 0))
    library = PhotoLibrary(photo_dir, tmp_path / "files", coord_system="gcj02")
    library.refresh()

    candidate = library.rows("gcj02")["pending"][0]["candidate"]
    assert candidate is not None
    # 候选夹在两张已定位照片之间，WGS-84 下就是两者的中点
    wgs_lat = (31.2304 + 31.2400) / 2
    wgs_lon = (121.4737 + 121.4800) / 2
    expected_lat, expected_lon = coords.convert(wgs_lat, wgs_lon, "gcj02")
    assert candidate["lat"] == pytest.approx(expected_lat, abs=1e-6)
    assert candidate["lon"] == pytest.approx(expected_lon, abs=1e-6)


def test_sidecar_overrides_exif_gps(photo_dir, tmp_path):
    """人工标定的旁车位置要盖过相机 GPS。

    否则「随时改一下位置」对已经有 GPS 的照片根本不生效——旁车被忽略了。
    """
    library = PhotoLibrary(photo_dir, tmp_path / "files")
    library.refresh()
    key = asset_key(photo_dir / "IMG_0001.jpg")
    before = next(row for row in library.rows()["photos"] if row["key"] == key)
    assert before["lat"] == pytest.approx(31.2304, abs=1e-4)
    assert before["source"] == "exif"

    write_sidecar(photo_dir / "IMG_0001.jpg", 22.5, 114.0)
    library.refresh()
    after = next(row for row in library.rows()["photos"] if row["key"] == key)
    assert after["lat"] == pytest.approx(22.5, abs=1e-4)
    assert after["source"] == "sidecar"


def test_engine_tiles_declare_per_layer_system():
    """每片底图都要声明自己的坐标基准——Google 三层并不一致。"""
    google = {tile["name"]: tile for tile in GOOGLE_TILES}
    assert google["路网"]["coord_system"] == "gcj02"
    assert google["卫星"]["coord_system"] == "wgs84"
    assert google["混合"]["coord_system"] == "wgs84"

    amap = {tile["name"]: tile for tile in AMAP_TILES}
    assert set(amap) == {"路网", "卫星", "混合"}
    assert all(tile["coord_system"] == "gcj02" for tile in AMAP_TILES)
    # 混合层 = 卫星影像 + 一层透明的路网标注
    assert amap["混合"]["overlay"]["url"].startswith("https://webst0")
    assert "style=8" in amap["混合"]["overlay"]["url"]


def test_own_basemap_engine_ignores_user_tile_system(photo_dir, tmp_path):
    """自带底图的引擎基准由引擎定：百度的照片要落在 BD-09 的位置上，
    不能被 --tile 声明的基准覆盖（否则偏 500–900 米）。"""
    tiles = [dict(TILES[0], coord_system="wgs84")]
    server = build_server(photo_dir, tiles, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/map/baidu") as res:
            page = res.read().decode("utf-8")
        assert 'const COORD_SYSTEM = "bd09";' in page
    finally:
        server.shutdown()
        server.server_close()


def test_tile_engine_still_follows_user_tile_system(photo_dir, tmp_path):
    """Leaflet 系引擎照旧跟随 --tile 声明的基准，别被这次修改带偏。"""
    tiles = [dict(TILES[0], coord_system="gcj02")]
    server = build_server(photo_dir, tiles, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/map/leaflet") as res:
            page = res.read().decode("utf-8")
        assert 'const COORD_SYSTEM = "gcj02";' in page
    finally:
        server.shutdown()
        server.server_close()


def test_serve_serves_geo_import_js(photo_dir, tmp_path):
    """serve 模式也要能取到 geo_import.js——不然导入功能整个是死的。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/files/geo_import.js") as res:
            assert res.status == 200
            body = res.read().decode("utf-8")
        assert "PhotoMap.Geo" in body
    finally:
        server.shutdown()
        server.server_close()


def test_amap_engine_page_has_hybrid_overlay(photo_dir, tmp_path):
    """高德引擎的页面要带上混合层与逐层基准。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/map/amap") as res:
            page = res.read().decode("utf-8")
        assert '"overlay"' in page
        assert '"coord_system": "gcj02"' in page
        assert "baselayerchange" in page
        assert "layerSystems" in page
    finally:
        server.shutdown()


def test_leaflet_engine_page_has_geo_import_support(photo_dir, tmp_path):
    """Leaflet 引擎页面要接上地理文件导入。

    换底图会换坐标基准，已导入的线和点必须跟着重画，否则偏几百米。
    """
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/map/leaflet") as res:
            page = res.read().decode("utf-8")
        for name in (
            "createGeoPoint",
            "createGeoLine",
            "createGeoArea",
            "removeGeo",
            "fitBounds",
            "setGeoVisible",
        ):
            assert name in page
        assert "Geo.mount(" in page
        assert "geo_import.js" in page
        assert "geo.redraw(" in page
    finally:
        server.shutdown()
        server.server_close()


def test_baidu_engine_page_has_geo_import_support(photo_dir, tmp_path):
    """百度引擎也要能导入地理文件。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/map/baidu") as res:
            page = res.read().decode("utf-8")
        assert "Geo.mount(" in page
        assert "createGeoPoint" in page
        assert "createGeoLine" in page
        assert "createGeoArea" in page
    finally:
        server.shutdown()
        server.server_close()


def test_amap_js_engine_needs_key(photo_dir, tmp_path):
    """高德官方引擎缺 key 时置灰，与百度缺 AK 的表现一致。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        engines = _shell_engines(base)
        assert engines["amap-js"]["available"] is False
        assert engines["amap-js"]["reason"] == "缺少密钥"
        assert engines["amap-js"]["option"] == ["amap_js_key", "amap_js_code"]
    finally:
        server.shutdown()
        server.server_close()


def test_amap_js_engine_with_key(photo_dir, tmp_path):
    """有 key 时引擎可用，页面里带上 key 与安全密钥。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0,
                          amap_js_key="KEY123", amap_js_code="CODE456")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        engines = _shell_engines(base)
        assert engines["amap-js"]["available"] is True
        with urllib.request.urlopen(base + "/map/amap-js") as res:
            page = res.read().decode("utf-8")
        assert "KEY123" in page
        assert "CODE456" in page
        assert 'const COORD_SYSTEM = "gcj02";' in page
    finally:
        server.shutdown()
        server.server_close()


def test_amap_js_key_can_come_from_query(photo_dir, tmp_path):
    """页面里临时填的 key 走 query 参数，优先于启动时的配置。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/map/amap-js?amap_js_key=FROMURL") as res:
            page = res.read().decode("utf-8")
        assert "FROMURL" in page
    finally:
        server.shutdown()
        server.server_close()


def test_amap_js_page_has_controls_and_protocol(photo_dir, tmp_path):
    """高德官方页面要有官方控件与完整的消息协议。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0,
                          amap_js_key="K", amap_js_code="C")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(base + "/map/amap-js") as res:
            page = res.read().decode("utf-8")
        assert "AMap.ToolBar" in page
        assert "AMap.Scale" in page
        assert "AMap.MapType" in page
        assert "_AMapSecurityConfig" in page
        for msg in ("get-view", "goto", "edit-start", "edit-move", "edit-end",
                    "move-result", "thumb-ready", "open-photo"):
            assert msg in page
    finally:
        server.shutdown()
        server.server_close()


def test_request_log_redacts_credentials(photo_dir, tmp_path, caplog):
    """凭据在 iframe 的 URL 里带着，请求日志里必须脱敏。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with caplog.at_level(logging.DEBUG, logger="photonmap.server"):
            urllib.request.urlopen(base + "/map/baidu?ak=SUPERSECRET")
        assert "SUPERSECRET" not in caplog.text
        # query 整个不进日志（参数名可以百分号编码，脱敏靠不住）
        assert "ak=" not in caplog.text
        assert "/map/baidu" in caplog.text
    finally:
        server.shutdown()
        server.server_close()


def test_shell_has_amap_js_key_inputs(photo_dir, tmp_path):
    """设置面板要有高德 JS API Key 与安全密钥两个输入框。
    另外钉住一个曾经的回归：百度的凭据名是 ak，但它历史上存在
    photonmap.key.baidu 下 —— 存和取必须走同一个别名。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        shell = _shell_source(base)
        assert 'id="key-amap-js"' in shell
        assert 'id="key-amap-js-code"' in shell
        # 百度凭据名的别名：ak -> baidu（历史键 photonmap.key.baidu）
        assert "ak: 'baidu'" in shell
        assert "credential('ak')" in shell
        assert "storeKey('ak'" in shell
        # 别名之外不能还有按 'baidu' 直接取的地方（存和取会对不上）
        assert "credential('baidu')" not in shell
        assert "storeKey('baidu'" not in shell
    finally:
        server.shutdown()
        server.server_close()


def _map_page(base, route):
    with urllib.request.urlopen(base + route) as res:
        return res.read().decode("utf-8")


def test_amap_js_uses_async_sdk_loading(photo_dir, tmp_path):
    """高德官方页面的 SDK 必须异步加载。

    原先是一个同步 <script src="https://webapi.amap.com/maps?...">，挡在本地脚本
    之前：浏览器得等这份外网脚本下载执行完才继续解析页面，国内网络下整页白屏
    好几秒。现在改成动态插入 + 官方 callback 异步加载。
    """
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0,
                          amap_js_key="KEY123", amap_js_code="CODE456")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        page = _map_page(base, "/map/amap-js")

        # 不能还有同步的 SDK script 标签
        assert 'script src="https://webapi.amap.com' not in page
        assert '<script src="https://webapi.amap.com' not in page

        # 异步加载契约
        assert "callback=initAMap" in page
        assert "window.initAMap = function" in page
        assert "document.createElement('script')" in page
        assert "document.head.appendChild(script)" in page

        # 预建连、加载占位、失败兜底
        assert 'rel="preconnect" href="https://webapi.amap.com"' in page
        assert 'rel="dns-prefetch" href="https://webapi.amap.com"' in page
        assert 'id="pm-loading"' in page
        assert "正在加载高德地图" in page
        assert "LOAD_TIMEOUT_MS" in page

        # 主逻辑包在就绪回调里，且回调在最外层定义（异步脚本可能先于它返回）
        assert "window._pmOnAMapReady = function" in page
        assert "const map = new AMap.Map(" in page
        # 安全密钥仍要先于 SDK 生效
        assert page.index("_AMapSecurityConfig") < page.index("callback=initAMap")
    finally:
        server.shutdown()
        server.server_close()


def test_baidu_uses_async_sdk_loading(photo_dir, tmp_path):
    """百度页面的 SDK 同样改成异步加载。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0,
                          baidu_ak="BAIDUAK")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        page = _map_page(base, "/map/baidu")

        assert 'script src="https://api.map.baidu.com' not in page
        assert '<script type="text/javascript" src="https://api.map.baidu.com' not in page

        assert "callback=initBaidu" in page
        assert "window.initBaidu = function" in page
        assert "document.createElement('script')" in page
        assert "document.head.appendChild(script)" in page

        assert 'rel="preconnect" href="https://api.map.baidu.com"' in page
        assert 'rel="dns-prefetch" href="https://api.map.baidu.com"' in page
        assert 'id="pm-loading"' in page
        assert "正在加载百度地图" in page
        assert "LOAD_TIMEOUT_MS" in page

        assert "window._pmOnBaiduReady = function" in page
        assert 'const map = new BMap.Map("map")' in page
        assert "BAIDUAK" in page
    finally:
        server.shutdown()
        server.server_close()


def test_map_pages_buffer_messages_until_sdk_ready(photo_dir, tmp_path):
    """SDK 异步后，父页面可能在 iframe load 后立刻发消息，此时订阅还没建好。
    两个页面都要把就绪前要发给父页面的消息先缓冲，就绪后再回放。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0,
                          amap_js_key="K", amap_js_code="C", baidu_ak="A")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        for route in ("/map/amap-js", "/map/baidu"):
            page = _map_page(base, route)
            assert "_pmMsgBuffer" in page, route
            assert "_pmMsgFlushed" in page, route
            assert "_pmFlushBuffer()" in page, route
            # 回放必须在就绪回调内调用（SDK 那时才可用）
            ready = ("_pmOnAMapReady" if "amap" in route else "_pmOnBaiduReady")
            assert page.index(ready + " = function") < page.index("_pmFlushBuffer();")
    finally:
        server.shutdown()
        server.server_close()


def test_offline_tiles_replace_external_cdn(photo_dir, tmp_path):
    """offline_tiles=True 时，引擎页不能出现任何外网瓦片 URL。

    CI runner 连不上高德的瓦片 CDN（is.autonavi.com），瓦片请求一直挂着，
    iframe 的 load 事件迟迟不来 —— 端到端用例因此随机失败。e2e 服务改用
    本地空白瓦片，并打开这个开关，连引擎自带的外网瓦片也一起换掉。

    引擎 id 与坐标基准不变：有用例断言 engine=amap 和 GCJ-02 偏移后的坐标。
    """
    from tools.serve_for_ui import OFFLINE_TILES

    marker = "data:image/png;base64,"
    assert marker in OFFLINE_TILES[0]["url"]
    server = build_server(
        photo_dir, OFFLINE_TILES, workdir=tmp_path / "work", port=0,
        offline_tiles=True,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        # 这几个引擎平时各自带外网瓦片（高德/Google）或用传入的（leaflet）；
        # 离线模式下三者都必须只剩本地 data URI。
        for route in ("/map/amap", "/map/google", "/map/leaflet"):
            page = _map_page(base, route)
            assert marker in page, route
            assert "is.autonavi.com" not in page, route
            assert "tile.example" not in page, route
            assert "googleapis.com" not in page, route
        # 引擎身份和坐标基准没被换掉（GCJ-02 断言照样成立）
        amap_page = _map_page(base, "/map/amap")
        assert '"gcj02"' in amap_page
    finally:
        server.shutdown()
        server.server_close()


def test_baidu_waits_for_init_baidu_not_outer_script_onload(photo_dir, tmp_path):
    """百度 v3.0 的外层 api 脚本只建空壳，getscript 异步注入后才会有 BMap.Map。

    若把外层 script.onload 当就绪，主逻辑会在 BMap.Map 尚未定义时执行，
    抛 BMap.Map is not a constructor，地图层整块消失。
    """
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0,
                          baidu_ak="BAIDUAK")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        page = _map_page(base, "/map/baidu")
        assert "window.initBaidu = function () { finish(); };" in page
        assert "script.onload = function () { finish(); };" not in page
    finally:
        server.shutdown()
        server.server_close()


def test_amap_js_uses_lng_lat_order_and_overlay_fit_view(photo_dir, tmp_path):
    """高德官方引擎的 LngLat 是 (lng, lat)，setFitView 只吃覆盖物数组。

    写反坐标顺序会让聚类/热力图投到错误像素；传 LngLat 数组给 setFitView
    会抛 getBounds is not a function，照片与视频标记全部出不来。

    视野改成抗离群范围后，范围由临时透明多边形承载（而不是收集全部
    marker），但「setFitView 只吃覆盖物数组」这条契约不变。
    """
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0,
                          amap_js_key="AMAPKEY", amap_js_code="AMAPCODE")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        page = _map_page(base, "/map/amap-js")
        assert "new AMap.LngLat(lon, lat)" in page
        assert "new AMap.LngLat(lat, lon)" not in page
        assert "new AMap.LngLat(minLat, minLon)" not in page
        # setFitView 的参数必须是覆盖物数组，不能直接是 LngLat 数组
        assert "map.setFitView([rect]" in page
        assert "map.setFitView(markers" not in page
        assert "new AMap.Bounds([minLon, minLat], [maxLon, maxLat])" in page
    finally:
        server.shutdown()
        server.server_close()


def test_offline_tiles_default_off_keeps_external_cdn(photo_dir, tmp_path):
    """不开关时行为照旧：高德引擎还是用它自己的外网瓦片。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        page = _map_page(base, "/map/amap")
        assert "is.autonavi.com" in page
        assert "data:image/png;base64," not in page
    finally:
        server.shutdown()
        server.server_close()


def test_engine_pages_expose_app_version(photo_dir, tmp_path):
    """地图页要带上版本号。

    2026-12-29 用户报「导入文件夹还是看不到具体文件」，排查才发现
    他跑的是旧页面。有了版本号（前端显示在导入面板标题旁），
    一眼就能确认自己跑的是哪一版，不用再靠猜。
    """
    from photonmap import __version__

    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        for engine in ("leaflet", "amap", "baidu", "google"):
            with urllib.request.urlopen(base + f"/map/{engine}") as res:
                page = res.read().decode("utf-8")
            assert "const APP_VERSION = " in page, f"{engine} 页缺少 APP_VERSION"
            assert __version__ in page, f"{engine} 页没带上版本号 {__version__}"
            assert "appVersion: APP_VERSION" in page, f"{engine} 页没把版本传给 mount()"
    finally:
        server.shutdown()
        server.server_close()
