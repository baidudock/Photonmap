"""test_server 拆分后共用的测试辅助函数。"""

import base64
import contextlib
import io
import json
import re
import threading
import urllib.error
import urllib.request
from pathlib import Path

from conftest import write_mov
from PIL import Image

from photonmap.server import PhotoLibrary, build_server

TILES = [
    {
        "name": "测试底图",
        "url": "https://tile.example/{z}/{x}/{y}.png",
        "attribution": "test",
        "maxZoom": 18,
    }
]


def _library(photo_dir: Path, tmp_path: Path) -> PhotoLibrary:
    return PhotoLibrary(photo_dir, tmp_path / "files")


def _post_json(base: str, path: str, payload: dict):
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        base + path, data=body, method="POST",
        headers={"Content-Type": "application/json"},
    )
    return urllib.request.urlopen(request)


def _get_json(base: str, path: str) -> dict:
    with urllib.request.urlopen(base + path) as res:
        return json.loads(res.read().decode("utf-8"))


def _raw_get(base: str, path: str, headers: dict | None = None):
    """发一个 GET，返回 (status, headers, body)，不因 4xx/5xx 抛异常。"""
    request = urllib.request.Request(base + path, headers=headers or {})
    try:
        with urllib.request.urlopen(request) as res:
            return res.status, dict(res.headers), res.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def _open_token(base: str, key: str, session: str) -> str:
    """模拟用户打开确认浮层：服务端这时才发放一次性令牌。"""
    with _post_json(base, "/api/locate/open", {"key": key, "session": session}) as res:
        return json.loads(res.read().decode("utf-8"))["token"]


def _shell_source(base: str) -> str:
    """取壳页面的全部源码：HTML + shell.js。

    2026-12-04 起壳页面的脚本搬到了独立的 shell.js，HTML 里只剩结构。
    断言逻辑（引擎切换、凭据别名）时两边拼起来看，哪边都覆盖得到。
    """
    with urllib.request.urlopen(base + "/") as res:
        html = res.read().decode("utf-8")
    with urllib.request.urlopen(base + "/files/shell.js") as res:
        js = res.read().decode("utf-8")
    return html + "\n" + js


def _shell_engines(base: str) -> dict:
    """从壳页面里解析出引擎列表。

    配置放在 <script type="application/json" id="pm-config"> 里
    （2026-12-04 起，壳页面的脚本搬到了独立的 shell.js，
    常量不再内联在 HTML 里）。
    """
    with urllib.request.urlopen(base + "/") as res:
        shell = res.read().decode("utf-8")
    match = re.search(
        r'<script type="application/json" id="pm-config">(.*?)</script>', shell, re.S
    )
    assert match, "壳页面里找不到 pm-config 配置块"
    config = json.loads(match.group(1))
    return {e["id"]: e for e in config["engines"]}


def _group_tokens(base: str, group_id: str, session: str) -> dict:
    """按簇签发一次性令牌：每张待确认照片一个。"""
    with _post_json(base, "/api/locate/open", {"group": group_id, "session": session}) as res:
        return json.loads(res.read().decode("utf-8"))["tokens"]


@contextlib.contextmanager
def _running(photo_dir, tmp_path, **kwargs):
    """起一个真实监听的服务，退出时收干净。"""
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0, **kwargs)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def _jpeg_b64(size=(8, 8), color=(10, 200, 90)) -> str:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format="JPEG")
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def _import(base, server, **overrides):
    payload = {
        "session": server.session,
        "root": str(server.library.roots[0]),
        "sub": "",
        "name": "new.jpg",
        "data": _jpeg_b64(),
    }
    payload.update(overrides)
    with _post_json(base, "/api/photos/import", payload) as res:
        return json.loads(res.read().decode("utf-8"))


def _open_tokens(base, keys, session) -> dict:
    with _post_json(base, "/api/locate/open", {"members": keys, "session": session}) as res:
        return json.loads(res.read().decode("utf-8"))["tokens"]


def _trash_items(base, keys, tokens):
    return [{"key": key, "token": tokens[key]} for key in keys if tokens.get(key)]


def _post_trash(base, server, keys):
    tokens = _open_tokens(base, keys, server.session)
    with _post_json(base, "/api/photos/trash", {
        "session": server.session, "items": _trash_items(base, keys, tokens),
    }) as res:
        data = json.loads(res.read().decode("utf-8"))
    # 删除改成后台搬运了：接口立刻返回，文件可能还在搬。
    # 测试要断言「文件已经不在原处」，先等后台队列排空。
    server.wait_jobs()
    return data


def _post_thumb(base, session, key, data):
    return _post_json(base, "/api/thumb", {"session": session, "key": key, "data": data})


def _video_root(tmp_path: Path) -> Path:
    root = tmp_path / "media"
    write_mov(root / "clip.mov", 31.0, 121.0)
    return root
