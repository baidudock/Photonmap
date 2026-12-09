# -*- coding: utf-8 -*-
"""HTTP 路由分发契约。

live.py 的 do_GET / do_POST 是所有资源域的汇合点：一长串 if/elif 把 URL
分给各域的处理器。业务测试（test_api.py 等）验的是「每个端点返回什么」，
但没有一条测试钉住「每条路由是否还在、是否分给了正确的处理器」。

这正是重构路由表时最容易出错的地方：漏一个 elif、把路径写错、或把 GET
路由挪到 POST —— 业务测试只覆盖部分端点，漏掉的那些要等用户用到才发现。

这里从源码提取路由字面量，和一份显式清单比对。少一条、多一条、写错字，
测试立刻红。配合真实服务的 404/串台校验，构成路由层的回归安全网。
"""

from __future__ import annotations

import inspect
import re
from pathlib import Path

import pytest

from photonmap.live import LiveHandler

ROOT = Path(__file__).resolve().parent.parent

# 路由表的显式快照。改路由时**必须**同步改这里 —— 这正是测试的意义：
# 让「我动了路由表」这件事在代码评审里显式可见。
EXPECTED_GET = {
    "/", "/index.html", "/favicon.ico", "/map/",
    "/api/photos", "/api/folders", "/api/geocode", "/api/geocode/reverse",
    "/api/geofiles", "/api/geofiles/content", "/api/groups", "/api/trash",
    "/files/full/", "/files/", "/api/livp/", "/api/transcode/",
    "/api/media/", "/api/original/",
    # 后台加载进度（2026-12-09）：启动时照片一批批出现，页面靠它报进度
    "/api/loading",
    # AI 可用性：import anthropic 要好几秒，服务端在后台算，页面查这个
    "/api/ai",
}

EXPECTED_POST = {
    "/api/locate", "/api/locate/open", "/api/locate/batch", "/api/locate/clear",
    "/api/thumb", "/api/photos/delta", "/api/photos/import", "/api/photos/trash",
    "/api/trash/restore", "/api/trash/purge", "/api/trash/purge-all",
    "/api/ai/locate", "/api/bye", "/api/folders", "/api/browse",
    "/api/geofiles", "/api/geofiles/upload",
}


def _extract_routes(method_name: str) -> set[str]:
    """从 do_GET / do_POST 源码里抽出 path == / path.startswith 的字面量。

    `path in ("/", "/index.html")` 这种元组写法也认 —— 用正则扫所有引号
    字符串再按路由形状筛，比只匹配 `path ==` 稳。
    """
    source = inspect.getsource(getattr(LiveHandler, method_name))
    exact = set(re.findall(r'path\s*==\s*"([^"]+)"', source))
    prefixes = set(re.findall(r'path\.startswith\("([^"]+)"\)', source))
    # 元组写法: path in ("/", "/index.html")
    for group in re.findall(r'path\s+in\s+\(([^)]*)\)', source):
        exact.update(re.findall(r'"([^"]+)"', group))
    return exact | prefixes


def test_get_route_table_matches_snapshot():
    """do_GET 的路由字面量集合必须与快照一致。"""
    assert _extract_routes("do_GET") == EXPECTED_GET


def test_post_route_table_matches_snapshot():
    """do_POST 的路由字面量集合必须与快照一致。"""
    assert _extract_routes("do_POST") == EXPECTED_POST


def test_get_and_post_routes_do_not_overlap():
    """同一路径不该在 GET 和 POST 里都挂 —— 挂错会掩盖串台 bug。"""
    overlap = _extract_routes("do_GET") & _extract_routes("do_POST")
    # /api/folders 是例外：GET 读列表、POST 改配置，两条都有意义
    assert overlap == {"/api/folders", "/api/geofiles"}, (
        f"意外的 GET/POST 路由重叠：{overlap - {'/api/folders', '/api/geofiles'}}"
    )


def test_every_route_has_a_handler_call():
    """每条路由分支都要调到一个处理器，不能是空的占位分支。

    抓的是这种错：加了个 `elif path == "/api/foo":` 却忘了写处理逻辑，
    请求进去什么都不做，连 404 都没有。
    """
    for method_name in ("do_GET", "do_POST"):
        source = inspect.getsource(getattr(LiveHandler, method_name))
        # 每个 path 判断后面几行内得有 self.<method>(...) 或 send_/send_error
        lines = source.splitlines()
        for i, line in enumerate(lines):
            if "path ==" not in line and "path.startswith" not in line and "path in" not in line:
                continue
            window = "\n".join(lines[i + 1:i + 5])
            assert (
                "self." in window or "send_error" in window
            ), f"{method_name} 第 {i + 1} 行的路由分支没有调用处理器：\n{line.strip()}"


def _http_status(
    base: str,
    path: str,
    *,
    method: str = "GET",
    data: bytes | None = None,
    timeout: float = 10.0,
    attempts: int = 3,
) -> int:
    """发一个请求拿状态码；偶发的连接中断重试几次。

    Windows CI runner 偶尔报 ``ConnectionAbortedError [WinError 10053]``
    （「本机软件中止了已建立的连接」），与被测的路由分发逻辑无关；
    原来写死的 ``timeout=3`` 也偏短 —— 服务刚起来时可能还在加载。
    2026-12-09 的 Python 3.14 job 就因这个红了，重跑即绿。

    **只重试连接层错误**：``HTTPError`` 是服务端真的回了响应（404 等），
    直接返回它的 code，不能重试掉。次数用尽仍失败就抛出 ——
    真要是服务端挂了，重试也会一直失败，不会被掩盖。
    """
    import time
    import urllib.error
    import urllib.request

    last_error: OSError | None = None
    for attempt in range(attempts):
        request = urllib.request.Request(
            base + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json"} if data else {},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as res:
                return res.status
        except urllib.error.HTTPError as exc:
            return exc.code
        except OSError as exc:
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(0.3 * (attempt + 1))
    assert last_error is not None
    raise last_error


def test_unknown_routes_return_404(photo_dir, tmp_path):
    """路由表外的路径必须落回 404，不能误命中别的处理器。"""
    from test_helpers import _running

    with _running(photo_dir, tmp_path) as (server, base):
        for path in ("/api/no-such-route", "/map/no-such-engine", "/totally/unknown"):
            status = _http_status(base, path)
            assert status == 404, f"{path} 应返回 404，实际 {status}"


def test_get_routes_are_not_reachable_via_post(photo_dir, tmp_path):
    """GET 专属路由用 POST 打要落回 404（反之亦然），防分发串台。"""
    from test_helpers import _running

    with _running(photo_dir, tmp_path) as (server, base):
        # /api/photos 是 GET 路由；用 POST 打不该被当成有效接口
        status = _http_status(base, "/api/photos", method="POST", data=b"{}")
        assert status == 404, f"POST /api/photos 应返回 404，实际 {status}"


def test_http_status_retries_transient_connection_errors(monkeypatch):
    """偶发连接中断要能重试过去 —— 3.14 CI 上见过 WinError 10053。"""
    import urllib.error
    import urllib.request

    calls = {"n": 0}

    def fake_urlopen(request, timeout=None):
        calls["n"] += 1
        if calls["n"] < 3:
            raise ConnectionAbortedError(10053, "连接被中止")
        raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert _http_status("http://127.0.0.1:1", "/x", attempts=3) == 404
    assert calls["n"] == 3


def test_http_status_gives_up_after_retries(monkeypatch):
    """持续故障不能被重试掩盖 —— 三次都断就得抛出来。"""
    import urllib.request

    def fake_urlopen(request, timeout=None):
        raise ConnectionAbortedError(10053, "连接被中止")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(ConnectionAbortedError):
        _http_status("http://127.0.0.1:1", "/x", attempts=3)
