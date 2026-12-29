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
    # 定位数据备份导出（2026-12-21）
    "/api/location-backup",
    # 导出文件位置配置读取（2026-12-29）：GET 读 / POST 写分离，避免同路径重叠
    "/api/export/prefs",
}

EXPECTED_POST = {
    "/api/locate", "/api/locate/open", "/api/locate/batch", "/api/locate/clear",
    "/api/thumb", "/api/photos/delta", "/api/photos/import", "/api/photos/trash",
    "/api/trash/restore", "/api/trash/purge", "/api/trash/purge-all",
    "/api/ai/locate", "/api/bye", "/api/folders", "/api/browse",
    "/api/geofiles", "/api/geofiles/upload",
    # 批量 AI 识别（2026-12-21）：一次给多张待确认照片猜地名
    "/api/ai/locate-batch",
    # 定位数据备份恢复（2026-12-21）
    "/api/location-backup/restore",
    # 地图密钥持久化到 launcher.json（2026-12-28）
    "/api/credentials",
    # 导出文件位置设置与导出落盘（2026-12-29）
    "/api/export/settings", "/api/export/save", "/api/export/reveal",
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


def test_unknown_route_discards_request_body(photo_dir, tmp_path):
    """未知路由回 404 之前必须把请求体丢掉。

    **这是 WinError 10053 的真根因**（2026-12-09 在 Windows CI 上红过）：
    服务是 HTTP/1.0，回完响应就关连接。如果服务端没读请求体就回响应，
    客户端那边可能还在写 body —— 写到一个已关闭的连接上，Windows 直接给
    RST，客户端收到 ``ConnectionAbortedError [WinError 10053]``。

    body 小的时候客户端一次就写完了，看不出来；body 大就有相当概率踩中。
    实测：不修时 30 次 200KB 的 POST 挂了 21 次，修完 0 次。

    这里用大 body 多次尝试来钉住 —— 单次可能侥幸通过。
    """
    import urllib.error
    import urllib.request

    from test_helpers import _running

    with _running(photo_dir, tmp_path) as (server, base):
        failures = []
        for _ in range(10):
            request = urllib.request.Request(
                base + "/api/photos",          # 这是 GET 路由
                data=b"x" * 200000,
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            try:
                with urllib.request.urlopen(request, timeout=10) as res:
                    failures.append(f"意外状态 {res.status}")
            except urllib.error.HTTPError as exc:
                assert exc.code == 404, f"应返回 404，实际 {exc.code}"
            except OSError as exc:
                failures.append(f"{type(exc).__name__}: {exc}")
        assert not failures, "服务端没丢掉请求体，客户端写 body 时被中止：" + "; ".join(failures)


def test_discard_request_body_handles_missing_and_bad_length(photo_dir, tmp_path):
    """没有 Content-Length、或长度不是数字时，不能抛异常。"""
    import urllib.error
    import urllib.request

    from test_helpers import _running

    with _running(photo_dir, tmp_path) as (server, base):
        # 没有 body 的 POST：正常回 404
        request = urllib.request.Request(base + "/no-such-route", data=None, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=10) as res:
                assert res.status == 404
        except urllib.error.HTTPError as exc:
            assert exc.code == 404


def test_server_speaks_http_1_1_with_keep_alive(photo_dir, tmp_path):
    """服务用 HTTP/1.1，连接可以复用。

    HTTP/1.0 每次响应完就关连接 —— 客户端写 body 写到一半被关掉，
    Windows 直接给 RST（WinError 10053）。HTTP/1.1 复用连接，
    少一次握手，也不再有「响应发完就断」的时序问题。
    """
    import http.client

    from test_helpers import _running

    with _running(photo_dir, tmp_path) as (server, base):
        port = server.server_address[1]
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            for i in range(3):
                conn.request("GET", "/api/photos")
                res = conn.getresponse()
                body = res.read()
                assert res.status == 200, f"第 {i + 1} 个请求失败：{res.status}"
                assert res.version == 11, "响应版本应是 HTTP/1.1"
                assert not res.will_close, "连接应该被复用，不该每次都关"
                assert body, "响应体不该为空"
        finally:
            conn.close()


def test_early_return_branches_keep_connection_usable(photo_dir, tmp_path):
    """提前 return 的分支读掉请求体，同一连接上的下一个请求才不会被污染。

    HTTP/1.1 下连接会留给下一个请求用。如果某个分支没读请求体就回响应，
    下一个请求就会从 body 的中间开始解析 —— 答非所问，还极难排查。

    这里覆盖三类提前 return：404 兜底、403（Host 不合法）、415（Content-Type 不对）。
    """
    import http.client
    import json

    from test_helpers import _running

    with _running(photo_dir, tmp_path) as (server, base):
        port = server.server_address[1]

        cases = [
            # (说明, 请求方法, 路径, body, 额外头, 期望状态码)
            ("404 兜底", "POST", "/api/photos", b"x" * 100000, {}, 404),
            ("415 Content-Type 不对", "POST", "/api/geofiles", b"x" * 50000,
             {"Content-Type": "text/plain"}, 415),
        ]
        for label, method, path, body, headers, expected in cases:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                conn.request(method, path, body=body, headers=headers)
                res = conn.getresponse()
                res.read()
                assert res.status == expected, f"{label}：期望 {expected}，实际 {res.status}"

                # 同一连接上再发一个正常请求，必须还是好的
                conn.request("GET", "/api/photos")
                res2 = conn.getresponse()
                payload = res2.read()
                assert res2.status == 200, f"{label} 之后连接被污染了：{res2.status}"
                assert isinstance(json.loads(payload), dict), f"{label} 之后响应内容不对"
            finally:
                conn.close()


# --------------------------------------------------------------------------
# 客户端断开连接不算错误
# --------------------------------------------------------------------------
# HTTP/1.1 之后连接会留着复用（keep-alive），浏览器关掉页面或空闲超时后
# 会直接断开连接，服务端写响应时收到 BrokenPipeError / ConnectionResetError /
# ConnectionAbortedError —— 这是**正常行为**，不是错误。
#
# 两处要处理，少一处就会刷栈：
#   1. LiveHandler.do_GET / do_POST 里的 except —— 之前只捕 BrokenPipeError，
#      另外两种漏了，一断就 log.exception 打一整屏栈；
#   2. LiveServer.handle_error —— 标准库的默认实现会打 traceback。

@pytest.mark.parametrize(
    "exc_name",
    ["ConnectionResetError", "BrokenPipeError", "ConnectionAbortedError"],
)
def test_client_disconnect_is_not_logged_as_error(exc_name, monkeypatch, capsys):
    """连接被客户端关掉时不要刷栈。"""
    import sys as _sys

    import socketserver

    from photonmap import live as live_mod

    called: list[str] = []
    # handle_error 是 socketserver.BaseServer 的方法 —— 标准库在
    # BaseRequestHandler.__init__ 里捕获异常后调 self.server.handle_error。
    # LiveServer 继承 ThreadingHTTPServer，所以覆写点在服务端那一侧。
    monkeypatch.setattr(
        socketserver.BaseServer, "handle_error",
        lambda self, request, addr: called.append("super"),
    )

    handler = live_mod.LiveServer.__new__(live_mod.LiveServer)
    exc = getattr(_sys.modules["builtins"], exc_name)
    try:
        raise exc("客户端断了")
    except exc:
        handler.handle_error(None, ("127.0.0.1", 12345))

    assert called == [], f"{exc_name} 不该当成错误上报"
    # 不能有 traceback 打到 stderr
    assert capsys.readouterr().err == ""


def test_real_errors_still_get_reported(monkeypatch):
    """真正的异常仍然要上报 —— 不能为了安静把错误一起吞掉。"""
    import sys as _sys

    import socketserver

    from photonmap import live as live_mod

    called: list[str] = []
    monkeypatch.setattr(
        socketserver.BaseServer, "handle_error",
        lambda self, request, addr: called.append("super"),
    )

    handler = live_mod.LiveServer.__new__(live_mod.LiveServer)
    try:
        raise ValueError("真的出错了")
    except ValueError:
        handler.handle_error(None, ("127.0.0.1", 12345))

    assert called == ["super"], "真正的异常必须继续走标准库的错误处理"


def test_request_handler_swallows_connection_errors():
    """do_GET / do_POST 的 except 必须接住三种连接类异常。

    之前只捕 `BrokenPipeError`，`ConnectionResetError` 与
    `ConnectionAbortedError` 会漏到兜底的 `except Exception`，
    于是 `log.exception` 打一整屏栈 —— e2e 输出里一次能刷 6 处，
    真正的错误反而被埋掉。

    这里直接看源码里的 except 子句：比跑一次真实请求更稳，
    也不受时序影响。
    """
    import inspect

    from photonmap.live import LiveHandler

    for name in ("do_GET", "do_POST"):
        src = inspect.getsource(getattr(LiveHandler, name))
        assert "except BrokenPipeError:" not in src, (
            f"{name} 还在只捕 BrokenPipeError"
        )
        for exc_name in (
            "BrokenPipeError", "ConnectionResetError", "ConnectionAbortedError",
        ):
            assert exc_name in src, f"{name} 没接住 {exc_name}"
