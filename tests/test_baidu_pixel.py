"""百度地图的像素换算与移动事件绑定。

两个回归点（都是 2026-12-28 用户报障后定位的）：

1) **聚类角标不跟着地图走**（用户报「移动界面的时候，显示照片和视频的
   数字不会随着移动」）。
   百度 v3.0 的 `pointToOverlayPixel()` 在平移/缩放后**返回一个陈旧不变的
   值** —— 实测平移 208px 后标记的 DOM 位置正确跟随了（650,29 → 41,530），
   而 `pointToOverlayPixel` 始终返回同一个像素 (640,41)。
   用它算角标位置，角标就停在原地不动（实测位移为 0）。

   修法：改用 `map.pixelToPoint()`（这个会更新），用容器中心像素反算出
   中心经纬度，再按「每像素对应多少经纬度」把经纬度差换算成像素偏移。
   另绑 `moveend`：百度的 `moving` 事件只在拖动过程中触发，松手后不再
   触发，只绑它的话角标会停在拖动过程中的最后一个位置。

2) **`onMove` 必须同时绑 `moving` 与 `moveend`**。
"""
import urllib.request
from pathlib import Path

import threading

from test_helpers import TILES

from photonmap.server import build_server

BAIDU_TEMPLATE = (Path(__file__).resolve().parents[1] / "photonmap"
                   / "templates" / "baidu_maps.html")


def _baidu_page(base: str) -> str:
    with urllib.request.urlopen(base + "/map/baidu") as res:
        return res.read().decode("utf-8")


def test_baidu_to_pixel_does_not_use_stale_overlay_pixel(photo_dir, tmp_path):
    """百度的 toPixel 不能用 pointToOverlayPixel —— 它平移后不更新。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0,
                          baidu_ak="测试AK")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        page = _baidu_page(base)

        # 旧的（坏的）实现不许再出现
        assert "map.pointToOverlayPixel(" not in page, \
            "pointToOverlayPixel 平移后不更新，会让角标停在原地"

        # 新实现：用 pixelToPoint 反算
        assert "map.pixelToPoint" in page, "应当用 pixelToPoint 反算像素"
        assert "perLon" in page and "perLat" in page, "应当按每像素的经纬度跨度换算"
    finally:
        server.shutdown()
        server.server_close()


def test_baidu_binds_moveend_in_addition_to_moving(photo_dir, tmp_path):
    """百度的 moving 只在拖动过程中触发，松手后要靠 moveend 收尾。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0,
                          baidu_ak="测试AK")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        page = _baidu_page(base)

        assert 'map.addEventListener("moving", cb)' in page
        assert 'map.addEventListener("moveend", cb)' in page
        # 退订也要两个都退
        assert 'map.removeEventListener("moving", cb)' in page
        assert 'map.removeEventListener("moveend", cb)' in page
    finally:
        server.shutdown()
        server.server_close()


def test_other_engines_keep_their_own_pixel_api():
    """别的引擎别被这次改动带偏 —— 它们的 toPixel 本来就是对的。"""
    templates = Path(__file__).resolve().parents[1] / "photonmap" / "templates"

    leaflet = (templates / "leaflet.html").read_text(encoding="utf-8")
    assert "map.latLngToContainerPoint([lat, lon])" in leaflet
    assert "pixelToPoint" not in leaflet

    google = (templates / "google_maps.html").read_text(encoding="utf-8")
    assert "pixelToPoint" not in google

    amap = (templates / "amap_maps.html").read_text(encoding="utf-8")
    assert "map.lngLatToContainer" in amap
    assert "pixelToPoint" not in amap
