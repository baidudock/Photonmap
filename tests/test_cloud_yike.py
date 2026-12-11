"""一刻相册客户端与 EXIF 体检的测试。

全程 mock，不联网：接口形态照着 AList 的 baidu_photo 驱动写
（https://github.com/AlistGo/alist/tree/main/drivers/baidu_photo），
响应样例按它解析出来的字段结构构造。
"""

from __future__ import annotations

import json
import urllib.error
from pathlib import Path

import pytest

from conftest import write_gps_photo, write_timed_photo
from photonmap.cloud import yike


class FakeResponse:
    """能当上下文管理器用的假响应。

    read() 要像真文件一样：读完了返回 b""，否则 shutil.copyfileobj 会死循环。
    """

    def __init__(self, body: bytes = b"", headers: dict | None = None):
        self._body = body
        self._pos = 0
        self.headers = headers or {}

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            chunk = self._body[self._pos:]
            self._pos = len(self._body)
            return chunk
        chunk = self._body[self._pos:self._pos + size]
        self._pos += len(chunk)
        return chunk

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *exc) -> bool:
        return False


def json_response(payload: dict) -> FakeResponse:
    return FakeResponse(json.dumps(payload).encode("utf-8"))


def redirect(location: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        "https://photo.baidu.com/youai/album/v1/download",
        302,
        "Found",
        {"Location": location},
        None,
    )


class FakeOpener:
    """按 URL 片段返回预设响应。"""

    def __init__(self, routes: dict):
        self.routes = routes
        self.requests: list[str] = []

    def open(self, request, timeout=None):
        url = request.full_url
        self.requests.append(url)
        # 长的片段先匹配："/list?cursor=" 是 "/list?cursor=c1" 的前缀，
        # 短的不放前面就会把翻页的第二个请求也吃掉
        for needle, factory in sorted(self.routes.items(), key=lambda kv: -len(kv[0])):
            if needle in url:
                result = factory(request) if callable(factory) else factory
                if isinstance(result, Exception):
                    raise result
                return result
        raise AssertionError(f"没有为 {url} 准备响应")


def make_client(routes: dict, **kwargs) -> tuple:
    opener = FakeOpener(routes)
    client = yike.YikeClient("BDUSS=x; STOKEN=y", opener=opener, **kwargs)
    return client, opener


# ---------- 列表 ----------

def test_list_albums_paginates():
    def list_albums(request):
        # 翻页：cursor 为空是第一页，cursor=c1 是第二页
        if "cursor=c1" in request.full_url:
            return json_response({
                "errno": 0,
                "has_more": 0,
                "cursor": "",
                "total_count": 2,
                "list": [{"album_id": "a2", "tid": 22, "title": "家人"}],
            })
        return json_response({
            "errno": 0,
            "has_more": 1,
            "cursor": "c1",
            "total_count": 2,
            "list": [{"album_id": "a1", "tid": 11, "title": "旅行"}],
        })

    client, opener = make_client({"/album/v1/list": list_albums})

    albums = client.list_albums()

    assert [a.title for a in albums] == ["旅行", "家人"]
    assert albums[0].album_id == "a1"
    assert albums[0].tid == 11
    assert len(opener.requests) == 2
    assert "cursor=c1" in opener.requests[1]


def test_list_album_files_parses_fields():
    payload = {
        "errno": 0,
        "has_more": 0,
        "cursor": "",
        "list": [
            {
                "fsid": 63001,
                "path": "/2024/img_0001.jpg",
                "size": 2048,
                "ctime": 1700000000,
                "mtime": 1700000001,
                "md5": "abc",
                "album_id": "a1",
                "tid": 11,
                "uk": 99,
                "shoot_time": 1699999999,
            }
        ],
    }
    client, _ = make_client({"/album/v1/listfile": json_response(payload)})

    files = client.list_album_files("a1")

    assert len(files) == 1
    item = files[0]
    assert item.fsid == 63001
    assert item.size == 2048
    assert item.shoot_time == 1699999999
    assert item.name == "img_0001.jpg"
    assert item.relative_path == "2024/img_0001.jpg"


def test_errno_becomes_error():
    client, _ = make_client({
        "/album/v1/list": json_response({"errno": 50820, "errmsg": "没有共享相册"}),
    })
    with pytest.raises(yike.YikeError) as excinfo:
        client.list_albums()
    assert "50820" in str(excinfo.value)


def test_errno_minus6_is_auth_error():
    """errno=-6 = 请重新登录；要给用户能照着做的提示，别只甩个数字。"""
    client, _ = make_client({
        "/album/v1/list": json_response({"errno": -6, "errmsg": ""}),
    })
    with pytest.raises(yike.YikeAuthError) as excinfo:
        client.list_albums()
    text = str(excinfo.value)
    assert "-6" in text
    assert "Cookie" in text
    assert "photo.baidu.com" in text


def test_errno_string_minus6_is_auth_error():
    """接口偶尔把 errno 当字符串返回，也得认出来。"""
    client, _ = make_client({
        "/album/v1/list": json_response({"errno": "-6"}),
    })
    with pytest.raises(yike.YikeAuthError):
        client.list_albums()


def test_errno_string_zero_is_not_error():
    client, _ = make_client({
        "/album/v1/list": json_response(
            {"errno": "0", "has_more": 0, "cursor": "", "list": []}
        ),
    })
    assert client.list_albums() == []


def test_401_is_auth_error():
    client, _ = make_client({
        "/album/v1/list": urllib.error.HTTPError(
            "https://photo.baidu.com", 401, "Unauthorized", {}, None
        ),
    })
    with pytest.raises(yike.YikeAuthError):
        client.list_albums()


def test_empty_cookie_rejected():
    with pytest.raises(yike.YikeAuthError):
        yike.YikeClient("")


def test_relative_path_sanitizes_illegal_chars():
    item = yike.YikeFile(fsid=1, path="/a:b/普通照片?.jpg")
    assert ":" not in item.relative_path
    assert "?" not in item.relative_path
    assert item.relative_path.startswith("a_b/")


# ---------- 下载 ----------

def test_album_file_download_url_follows_302():
    client, _ = make_client({
        "/album/v1/download": redirect("https://d.pcs.baidu.com/file/xyz.jpg"),
    })
    item = yike.YikeFile(fsid=7, path="/x.jpg", album_id="a1", tid=11, uk=99)
    assert client.album_file_download_url(item) == "https://d.pcs.baidu.com/file/xyz.jpg"


def test_file_download_url_uses_file_v2_route():
    """实测：file/v2/download 对相册文件同样有效，且直链免 Cookie 可下载。"""
    client, opener = make_client({
        "/file/v2/download": json_response({
            "errno": 0,
            "dlink": "https://d.pcs.baidu.com/file/xyz.jpg?sign=abc",
        }),
    })

    dlink = client.file_download_url(7)

    assert dlink.startswith("https://d.pcs.baidu.com/file/xyz.jpg")
    assert "/file/v2/download?fsid=7" in opener.requests[0]


def test_download_to_writes_file(tmp_path):
    payload = b"\xff\xd8\xff\xe0 fake jpeg bytes"
    client, _ = make_client({"https://cdn.example/": FakeResponse(payload)})
    target = tmp_path / "a" / "b.jpg"

    client.download_to("https://cdn.example/b.jpg", target)

    assert target.read_bytes() == payload
    assert not target.with_name("b.jpg.part").exists()


# ---------- 网络抖动重试 ----------

def test_get_json_retries_on_network_error(monkeypatch):
    """实测遇到过 TLS 握手超时；这种瞬时错误要重试而不是直接失败。"""
    monkeypatch.setattr(yike, "NET_BACKOFF", (0,))
    calls = {"n": 0}

    def flaky(request):
        calls["n"] += 1
        if calls["n"] == 1:
            raise urllib.error.URLError("handshake timed out")
        return json_response({"errno": 0, "has_more": 0, "cursor": "", "list": []})

    client, _ = make_client({"/album/v1/list": flaky})

    client.list_albums()

    assert calls["n"] == 2


def test_get_json_gives_up_after_retries(monkeypatch):
    """一直连不上：重试到头就报错，不能无限重试。"""
    monkeypatch.setattr(yike, "NET_BACKOFF", (0,))
    calls = {"n": 0}

    def always(request):
        calls["n"] += 1
        raise urllib.error.URLError("handshake timed out")

    client, _ = make_client({"/album/v1/list": always})

    with pytest.raises(yike.YikeError):
        client.list_albums()

    assert calls["n"] == yike.NET_RETRY


def test_download_retries_on_network_error(monkeypatch, tmp_path):
    monkeypatch.setattr(yike, "NET_BACKOFF", (0,))
    calls = {"n": 0}

    def flaky(request):
        calls["n"] += 1
        if calls["n"] == 1:
            raise urllib.error.URLError("read timed out")
        return FakeResponse(b"ok")

    client, _ = make_client({"https://cdn.example/": flaky})
    target = tmp_path / "a.jpg"

    client.download_to("https://cdn.example/a.jpg", target)

    assert calls["n"] == 2
    assert target.read_bytes() == b"ok"


# ---------- 同步 ----------

def _album_files_route(items):
    return json_response({"errno": 0, "has_more": 0, "cursor": "", "list": items})


def test_sync_album_downloads_then_skips(tmp_path):
    item = {"fsid": 1, "path": "/p/one.jpg", "size": 5, "mtime": 7, "md5": "m"}
    state = {"requests": 0}

    def listfile(request):
        state["requests"] += 1
        return _album_files_route([item])

    def download(request):
        state["requests"] += 1
        return FakeResponse(b"12345")

    client, _ = make_client({
        "/album/v1/listfile": listfile,
        "/file/v2/download": json_response({
            "errno": 0, "dlink": "https://cdn.example/one.jpg",
        }),
        "https://cdn.example/": download,
    })
    album = yike.YikeAlbum(album_id="a1", tid=1, title="旅行")

    first = yike.sync_album(client, album, tmp_path)
    assert first.downloaded == 1
    assert first.skipped == 0
    assert (tmp_path / "p" / "one.jpg").read_bytes() == b"12345"

    second = yike.sync_album(client, album, tmp_path)
    assert second.downloaded == 0
    assert second.skipped == 1


def test_download_to_retries_with_cookie_on_403(tmp_path):
    """CDN 直链 403 时带 Cookie 再试一次（直链可能还在 photo.baidu.com 上）。"""
    seen: list[bool] = []

    def download(request):
        has_cookie = "Cookie" in request.headers
        seen.append(has_cookie)
        if not has_cookie:
            raise urllib.error.HTTPError("u", 403, "forbidden", {}, None)
        return FakeResponse(b"ok")

    client, _ = make_client({"https://cdn.example/": download})
    target = tmp_path / "a.jpg"

    client.download_to("https://cdn.example/a.jpg", target)

    assert seen == [False, True]   # 先不带，再带
    assert target.read_bytes() == b"ok"


def test_download_to_raises_download_error_when_403_persists(tmp_path):
    """带 Cookie 也 403：这是直链过期，不是登录态问题，交给上层重取直链。"""
    def download(request):
        raise urllib.error.HTTPError("u", 403, "forbidden", {}, None)

    client, _ = make_client({"https://cdn.example/": download})
    target = tmp_path / "a.jpg"

    with pytest.raises(yike.YikeDownloadError) as excinfo:
        client.download_to("https://cdn.example/a.jpg", target)

    assert excinfo.value.code == 403
    assert not target.exists()


def test_download_file_refreshes_link_on_403(tmp_path):
    """实测：直链会过期，403 之后重新取一次直链就能下下来。"""
    calls = {"link": 0}

    def dlink(request):
        calls["link"] += 1
        if calls["link"] == 1:
            return json_response({"errno": 0, "dlink": "https://cdn.example/expired.jpg"})
        return json_response({"errno": 0, "dlink": "https://cdn.example/fresh.jpg"})

    def download(request):
        if "expired.jpg" in request.full_url:
            raise urllib.error.HTTPError("u", 403, "forbidden", {}, None)
        return FakeResponse(b"ok")

    client, _ = make_client({
        "/file/v2/download": dlink,
        "https://cdn.example/": download,
    })
    item = yike.YikeFile(fsid=7, path="/x.jpg")
    target = tmp_path / "x.jpg"

    client.download_file(item, target)

    assert calls["link"] == 2          # 换了一次直链
    assert target.read_bytes() == b"ok"


def test_download_file_gives_up_after_retries(tmp_path):
    """一直 403：重试到头就抛错，不能无限刷直链。"""
    calls = {"link": 0}

    def dlink(request):
        calls["link"] += 1
        return json_response({"errno": 0, "dlink": "https://cdn.example/x.jpg"})

    def download(request):
        raise urllib.error.HTTPError("u", 403, "forbidden", {}, None)

    client, _ = make_client({
        "/file/v2/download": dlink,
        "https://cdn.example/": download,
    })
    item = yike.YikeFile(fsid=7, path="/x.jpg")

    with pytest.raises(yike.YikeDownloadError):
        client.download_file(item, tmp_path / "x.jpg")

    assert calls["link"] == 2          # 默认重试两次


def test_download_rejects_truncated_file(monkeypatch, tmp_path):
    """CDN 中途断流会静默下出半个文件：按云端给的 size 对一下，不对就重试。"""
    monkeypatch.setattr(yike, "NET_BACKOFF", (0,))
    payload = b"12345"

    def download(request):
        # 只给一半就收尾，模拟断流
        return FakeResponse(payload[:2])

    client, _ = make_client({"https://cdn.example/": download})
    target = tmp_path / "a.jpg"

    with pytest.raises(yike.YikeDownloadError):
        client.download_to("https://cdn.example/a.jpg", target, expected_size=len(payload))

    assert not target.exists()        # 不完整的文件不能落地
    assert not target.with_name("a.jpg.part").exists()


def test_download_file_retries_when_size_mismatch(monkeypatch, tmp_path):
    """下到一半的文件要重下，不能就这么留在库里。"""
    monkeypatch.setattr(yike, "NET_BACKOFF", (0,))
    calls = {"dl": 0, "link": 0}

    def dlink(request):
        calls["link"] += 1
        return json_response({"errno": 0, "dlink": "https://cdn.example/x.jpg"})

    def download(request):
        calls["dl"] += 1
        if calls["dl"] == 1:
            return FakeResponse(b"12")      # 第一次只给一半
        return FakeResponse(b"12345")        # 第二次给全

    client, _ = make_client({
        "/file/v2/download": dlink,
        "https://cdn.example/": download,
    })
    item = yike.YikeFile(fsid=7, path="/x.jpg", size=5)
    target = tmp_path / "x.jpg"

    client.download_file(item, target)

    assert calls["dl"] == 2
    assert target.read_bytes() == b"12345"


def test_sync_album_records_failure_but_keeps_going(tmp_path):
    items = [
        {"fsid": 1, "path": "/p/one.jpg", "size": 5, "mtime": 7},
        {"fsid": 2, "path": "/p/two.jpg", "size": 5, "mtime": 8},
    ]

    def dlink(request):
        # 直链里带上 fsid，才能分辨是哪个文件
        fsid = "one" if "fsid=1" in request.full_url else "two"
        return json_response({"errno": 0, "dlink": f"https://cdn.example/{fsid}.jpg"})

    def download(request):
        if "one.jpg" in request.full_url:
            raise urllib.error.HTTPError("u", 500, "boom", {}, None)
        return FakeResponse(b"22222")

    client, _ = make_client({
        "/album/v1/listfile": _album_files_route(items),
        "/file/v2/download": dlink,
        "https://cdn.example/": download,
    })
    album = yike.YikeAlbum(album_id="a1", tid=1, title="旅行")

    report = yike.sync_album(client, album, tmp_path)

    assert report.downloaded == 1
    assert report.failed == 1
    assert (tmp_path / "p" / "two.jpg").exists()


def test_resolve_album_by_id_then_title():
    albums = [
        yike.YikeAlbum(album_id="a1", tid=1, title="旅行"),
        yike.YikeAlbum(album_id="a2", tid=2, title="家人"),
    ]

    class Stub:
        def list_albums(self):
            return albums

    assert yike.resolve_album(Stub(), "a2").title == "家人"
    assert yike.resolve_album(Stub(), "旅行").album_id == "a1"
    with pytest.raises(yike.YikeError):
        yike.resolve_album(Stub(), "不存在")


# ---------- EXIF 体检 ----------

def test_verify_exif_counts_gps(tmp_path):
    write_gps_photo(tmp_path / "有定位.jpg", 30.1, 120.2)
    write_gps_photo(tmp_path / "也有定位.jpg", 31.0, 121.0)
    write_timed_photo(tmp_path / "没定位.jpg")

    report = yike.verify_exif(tmp_path)

    assert report.total == 3
    assert report.with_gps == 2
    assert report.with_time >= 1
    assert len(report.samples) == 2


def test_verify_exif_skips_manifest_and_hidden(tmp_path):
    write_gps_photo(tmp_path / "a.jpg", 30.1, 120.2)
    (tmp_path / ".photonmap-yike.json").write_text("{}", encoding="utf-8")

    report = yike.verify_exif(tmp_path)

    assert report.total == 1
