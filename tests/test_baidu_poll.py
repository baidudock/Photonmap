"""百度地图页轮询减负：首屏 token 与内嵌照片一致，轮询走 if_token 轻量短路。"""

from __future__ import annotations

import json
import re
import threading
import urllib.request
from PIL import Image

from photonmap.live import build_server, render_engine_page


def _render_baidu_html(library) -> str:
    return render_engine_page(
        "baidu",
        library,
        {"ak": "test-ak"},
        [],
        2000,
    ).decode("utf-8")


def test_baidu_html_embeds_atomic_version_and_token(photo_dir, tmp_path):
    server = build_server(photo_dir, [], workdir=tmp_path / "work", port=0)
    try:
        lib = server.library
        html = _render_baidu_html(lib)
        v, t = lib.rows_stamp()
        assert f"let version = {v};" in html
        assert f"let knownToken = {t};" in html
        # 轮询不再首屏立即全量拉一遍，也不再用 GET /api/photos 当固定轮询
        assert "setTimeout(poll, POLL_MS);" in html
        assert "fetch('/api/photos/delta'" in html
        assert "/api/photos?system=' + COORD_SYSTEM + '&known_version" not in html
    finally:
        server.server_close()


def test_baidu_poll_if_token_short_circuit_and_row_change(photo_dir, tmp_path):
    server = build_server(photo_dir, [], workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        html = urllib.request.urlopen(base + "/map/baidu?ak=test-ak", timeout=20).read().decode("utf-8")
        m = re.search(r"let knownToken = (\d+);", html)
        assert m, "百度 live 页面应内嵌整数 knownToken"
        token = int(m.group(1))

        def delta_if_token(tok):
            req = urllib.request.Request(
                base + "/api/photos/delta",
                data=json.dumps({"if_token": tok, "system": "bd09"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=20) as res:
                body = res.read()
                return body, json.loads(body)

        body1, d1 = delta_if_token(token)
        assert d1["unchanged"] is True and d1["token_mismatch"] is False
        assert len(body1) < 1024, f"未变化轮询响应应极小，实际 {len(body1)} 字节"
        assert "photos" not in d1

        # 模拟只换标记/缩略图这类「version 不变、行内容 token 变化」的更新：
        # 短路必须能感知，让前端去拉新数据，而不是漏掉更新。
        row = server.library.rows("bd09")["photos"][0]
        key = row["key"]
        thumbs = server.library.assets_dir / "thumbs"
        markers = server.library.assets_dir / "markers"
        thumbs.mkdir(parents=True, exist_ok=True)
        markers.mkdir(parents=True, exist_ok=True)
        thumb, marker = thumbs / f"{key}.jpg", markers / f"{key}.jpg"
        Image.new("RGB", (16, 16), (1, 2, 3)).save(thumb)
        Image.new("RGB", (16, 16), (1, 2, 3)).save(marker)
        assert server.library.set_video_thumb(key, thumb, marker) is True

        _, d2 = delta_if_token(token)
        assert d2["unchanged"] is False and d2["token_mismatch"] is True
        assert isinstance(d2["token"], int) and d2["token"] != token
    finally:
        server.shutdown()
        server.server_close()
