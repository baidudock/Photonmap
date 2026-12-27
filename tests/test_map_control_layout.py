"""百度地图原生控件的位置与左上角工具列不能重叠。

回归点：百度 v3.0 的 NavigationControl（导航/平移/缩放条）硬编码锚在左上角
（class 里带 anchorTL），正好压在左上角的工具列
（.pm-map-tools：KML、导出、导入、热力、照片、视频）上面 ——
导出和导入按钮点不到。

v3.0 的 NavigationControl 不认 anchor 参数（实测 anchor / position / 直接
改 nav.anchor 都不生效），只能用 CSS 把控件挪到右下角。
"""
import urllib.request
from pathlib import Path

from test_helpers import TILES

from photonmap.server import build_server

import threading

TEMPLATE_CSS = (Path(__file__).resolve().parents[1] / "photonmap"
                 / "templates" / "photo_map.css")


def _baidu_page(base: str) -> str:
    with urllib.request.urlopen(base + "/map/baidu") as res:
        return res.read().decode("utf-8")


def test_baidu_native_controls_moved_away_from_tool_column(photo_dir, tmp_path):
    """百度的原生控件要挪出左上角，不能压在导出/导入按钮上面。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0,
                          baidu_ak="测试AK")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        page = _baidu_page(base)

        # 挪动控件的 CSS 必须在（v3.0 不认 anchor，只能用 CSS）
        assert ".BMap_stdMpCtrl.anchorTL" in page, "缺少挪动百度控件的样式"
        assert "right: 10px !important" in page, "控件应当挪到右边"
        assert "bottom: 30px !important" in page, "控件应当挪到下边"
        # 不能再是默认的左上定位
        assert "left: auto !important" in page, "必须解除默认的 left 定位"
        assert "top: auto !important" in page, "必须解除默认的 top 定位"
    finally:
        server.shutdown()
        server.server_close()


def test_baidu_scale_and_maptype_have_explicit_anchor(photo_dir, tmp_path):
    """比例尺与底图切换这两个控件认 anchor，要明确指定位置。

    不指定的话它们也会堆到左上角，跟工具列抢地方。
    """
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0,
                          baidu_ak="测试AK")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        page = _baidu_page(base)

        assert "BMap.ScaleControl({ anchor: BMap.ANCHOR_BOTTOM_LEFT })" in page
        assert "anchor: BMap.ANCHOR_TOP_RIGHT" in page
    finally:
        server.shutdown()
        server.server_close()


def test_tool_column_stays_top_left(photo_dir, tmp_path):
    """工具列本身的位置不能变 —— 它是导出/导入的入口。

    只挪百度的原生控件，不许顺手动工具列。
    """
    text = TEMPLATE_CSS.read_text(encoding="utf-8")
    assert ".pm-map-tools { position: absolute; top: 84px; left: 10px;" in text
