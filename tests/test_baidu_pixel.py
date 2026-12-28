"""百度地图的像素换算与移动事件绑定。

百度 v3.0 有两套像素坐标系（2026-12-28 实测确认）：
- `pointToOverlayPixel` / `overlayPixelToPoint`：**平移图层局部坐标**。
  图层随地图平移，固定经纬度的 overlay 像素不变；平移后同一屏幕像素用
  `overlayPixelToPoint` 与 `pixelToPoint` 反算的经纬度可相差数百公里。
- `pointToPixel` / `pixelToPoint`：**地图容器视口坐标（屏幕像素）**。
  与标记 DOM 中心逐像素一致（误差 0px），`moving` 中每帧更新。

契约：
1. `toPixel` 用 `map.pointToPixel`，`fromPixel` 用 `map.pixelToPoint` —— 成对使用同一套
   容器视口坐标系；不得用 `overlayPixelToPoint`/`pointToOverlayPixel` 混算，也不得用
   中心点经纬度线性外推（perLon/perLat）。
2. `onMove` 同绑 `moving` 与 `moveend` 跟手更新角标；另提供 `onMoveEnd`（`moveend`）
   让 ClusterView 在平移结束后补齐新进入视口的懒加载标记。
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


def test_baidu_to_pixel_uses_container_point_pair(photo_dir, tmp_path):
    """toPixel/fromPixel 必须成对用容器视口像素（pointToPixel / pixelToPoint）。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0,
                          baidu_ak="测试AK")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        page = _baidu_page(base)

        # 平移图层坐标系不能混进容器屏幕像素换算（否则平移后簇中心偏出数百像素~公里）
        assert "map.pointToOverlayPixel(" not in page
        assert "map.overlayPixelToPoint(" not in page
        # 不做线性外推（离屏幕中心越远误差越大）
        assert "perLon" not in page and "perLat" not in page

        # 精确的一对正逆换算
        assert "map.pointToPixel(new BMap.Point(lon, lat))" in page
        assert "map.pixelToPoint({ x: x, y: y })" in page

        # 平移/程序跳转结束后补建懒加载标记
        assert "onMoveEnd: function (cb)" in page
        assert 'map.addEventListener("moveend", cb)' in page
        assert 'map.removeEventListener("moveend", cb)' in page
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
