"""从网络相册（当前只有一刻相册）拉取原图到本地目录。

背景：这个项目吃的是「本地目录里的文件」。云相册的照片要先落到本地，
才能被 scan / serve / export 当成普通照片处理。

一刻相册（百度网盘出品）没有面向第三方的正式开放平台，这里用的是它
网页版自己的接口：靠浏览器登录态（Cookie）鉴权，取 bdstoken 后翻页
列文件、再换成直链下载。接口形态参照 AList 的 baidu_photo 驱动：
https://github.com/AlistGo/alist/tree/main/drivers/baidu_photo

只读：本模块不会删除、移动或上传任何云端内容。
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import re
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

API_BASE = "https://photo.baidu.com/youai"
USER_API = f"{API_BASE}/user/v1"
ALBUM_API = f"{API_BASE}/album/v1"
FILE_API_V1 = f"{API_BASE}/file/v1"
FILE_API_V2 = f"{API_BASE}/file/v2"

# 一刻相册的接口要像浏览器，UA 不对会被拒
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
REFERER = "https://photo.baidu.com/"

# 到百度的链路会偶发 TLS 握手超时（实测过一次 60 秒握手超时），
# 这种瞬时错误重试几次比直接失败好用。
NET_RETRY = 3
NET_BACKOFF = (1.0, 3.0)

# 文件名里不能出现的字符（Windows 尤甚）
_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


class YikeError(RuntimeError):
    """一刻相册接口报错。"""


class YikeAuthError(YikeError):
    """Cookie 失效或没登录。"""


# 接口返回的业务码里，这些是「登录态没了」而不是普通失败：
# 百度网盘错误码表把 -6 写作「请重新登录」，-4「登录信息有误」，-11「验证 cookie 无效」；
# 开放平台也明确 errno=-6 = 接口鉴权失败。AList 挂一刻相册时同样以 -6 报 Cookie 失效。
# 单独认出来是为了给用户一句能照着做的提示，而不是甩一个「errno=-6」。
AUTH_ERRNOS = frozenset({-6, -4, -5, -11, 3, 36004, 36005})


class YikeDownloadError(YikeError):
    """下载直链被拒（多半是直链过期，不是登录态问题）。

    跟 ``YikeAuthError`` 分开是有意的：直链过期重新取一次直链就能救，
    登录态失效重取多少次直链都没用。
    """

    def __init__(self, message: str, code: int = 0):
        super().__init__(message)
        self.code = code


@dataclass
class YikeAlbum:
    """一个相册。"""

    album_id: str
    tid: int
    title: str
    create_time: int = 0
    mtime: int = 0
    file_count: int = 0

    @classmethod
    def from_json(cls, raw: dict) -> "YikeAlbum":
        return cls(
            album_id=str(raw.get("album_id", "")),
            tid=int(raw.get("tid") or 0),
            title=str(raw.get("title") or raw.get("album_name") or ""),
            create_time=int(raw.get("create_time") or 0),
            mtime=int(raw.get("mtime") or 0),
            file_count=int(raw.get("total_count") or 0),
        )


@dataclass
class YikeFile:
    """相册里的一个文件。"""

    fsid: int
    path: str
    size: int = 0
    ctime: int = 0
    mtime: int = 0
    md5: str = ""
    album_id: str = ""
    tid: int = 0
    uk: int = 0
    # 拍摄时间：部分格式（PNG/WebP）在传输中会丢掉 EXIF 时间，
    # 云端这个字段能补上。拿不到就是 None。
    shoot_time: int = 0

    @classmethod
    def from_json(cls, raw: dict) -> "YikeFile":
        return cls(
            fsid=int(raw.get("fsid") or 0),
            path=str(raw.get("path") or ""),
            size=int(raw.get("size") or 0),
            ctime=int(raw.get("ctime") or 0),
            mtime=int(raw.get("mtime") or 0),
            md5=str(raw.get("md5") or ""),
            album_id=str(raw.get("album_id") or ""),
            tid=int(raw.get("tid") or 0),
            uk=int(raw.get("uk") or 0),
            shoot_time=int(raw.get("shoot_time") or 0),
        )

    @property
    def name(self) -> str:
        """文件名（不含目录）。"""
        return self.path.rsplit("/", 1)[-1]

    @property
    def relative_path(self) -> str:
        """相对路径：去掉开头的斜杠，逐段清洗。"""
        parts = [p for p in self.path.split("/") if p]
        return "/".join(_sanitize(part) for part in parts) or _sanitize(self.name)


def _sanitize(name: str) -> str:
    """把一段路径清洗成合法的文件名。"""
    cleaned = _ILLEGAL.sub("_", name).strip(" .")
    return cleaned[:120] or "unnamed"


def _normalize_headers(headers) -> dict:
    """把 urllib 的头名规范成标准大小写（urllib 会把 User-Agent 写成 User-agent）。"""
    out = {}
    for key, value in headers.items():
        name = "-".join(part.capitalize() for part in key.split("-"))
        if name in ("Content-Length", "Content-Type"):
            continue
        out[name] = value
    return out


class _HttpResponse:
    """http.client 响应的薄包装，对齐 urllib response 的用法。"""

    def __init__(self, raw: http.client.HTTPResponse):
        self._raw = raw
        self.headers = raw.headers

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            return self._raw.read()
        return self._raw.read(size)

    def close(self) -> None:
        try:
            self._raw.close()
        except Exception:  # noqa: BLE001
            pass

    def __enter__(self) -> "_HttpResponse":
        return self

    def __exit__(self, *exc) -> bool:
        self.close()
        return False


class _KeepAliveOpener:
    """按 host 复用 TLS 连接的 opener（标准库 http.client）。

    urllib 每次请求都新建连接，到百度这种慢链路上光 TLS 握手就要好几秒：
    实测翻 10 页相册列表，urllib 用了 73 秒，复用连接只用了 7.8 秒。
    拉几万张图时这个差别是决定性的。

    接口跟 urllib 的 OpenerDirector 一样是 ``open(request, timeout=None)``，
    所以测试里可以照样注入假的 opener。
    """

    MAX_REDIRECTS = 5

    def __init__(
        self,
        timeout: int = 60,
        follow_redirects: bool = False,
        conn_factory=None,
    ):
        self.timeout = timeout
        self.follow_redirects = follow_redirects
        self._conn_factory = conn_factory or http.client.HTTPSConnection
        self._conns: dict[tuple[str, int], http.client.HTTPSConnection] = {}

    def _drop(self, host: str, port: int) -> None:
        conn = self._conns.pop((host, port), None)
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def open(self, request, timeout=None):
        split = urllib.parse.urlsplit(request.full_url)
        host = split.hostname or ""
        port = split.port or 443
        path = split.path or "/"
        if split.query:
            path = f"{path}?{split.query}"
        headers = _normalize_headers(request.headers)
        headers["Host"] = split.netloc
        headers.setdefault("Connection", "keep-alive")
        headers.setdefault("Accept-Encoding", "identity")
        method = request.get_method()

        for _ in range(self.MAX_REDIRECTS + 1):
            key = (host, port)
            conn = self._conns.get(key)
            if conn is None:
                conn = self._conn_factory(
                    host, port, timeout=timeout or self.timeout
                )
                self._conns[key] = conn
            try:
                conn.request(method, path, headers=headers, body=request.data)
                resp = conn.getresponse()
            except Exception as exc:  # noqa: BLE001
                # 连接断了之类：丢掉这条连接，交给上层重试
                self._drop(host, port)
                raise urllib.error.URLError(f"{host} 连不上：{exc}") from exc

            status = resp.status
            if status in (301, 302, 303, 307, 308):
                location = resp.headers.get("Location")
                resp.read()
                resp.close()
                if self.follow_redirects and location:
                    split = urllib.parse.urlsplit(
                        urllib.parse.urljoin(request.full_url, location)
                    )
                    host = split.hostname or host
                    port = split.port or 443
                    path = split.path or "/"
                    if split.query:
                        path = f"{path}?{split.query}"
                    headers["Host"] = split.netloc
                    continue
                return _HttpResponse(resp)
            if status >= 400:
                resp.read()
                resp.close()
                raise urllib.error.HTTPError(
                    request.full_url, status, "HTTP Error", resp.headers, None
                )
            return _HttpResponse(resp)

        raise urllib.error.HTTPError(
            request.full_url, status, "重定向太多次", resp.headers, None
        )

    def close(self) -> None:
        for key in list(self._conns):
            self._drop(*key)


class YikeClient:
    """一刻相册的只读客户端。

    ``cookie`` 是浏览器登录 photo.baidu.com 后的整串 Cookie。
    ``bdstoken`` 可以不传：会自己用 Cookie 去百度网盘换一个。
    """

    def __init__(
        self,
        cookie: str,
        bdstoken: str = "",
        timeout: int = 60,
        opener: urllib.request.OpenerDirector | None = None,
    ):
        if not cookie or not cookie.strip():
            raise YikeAuthError("没给 Cookie：先在浏览器登录 photo.baidu.com 再取")
        self.cookie = cookie.strip()
        self.bdstoken = bdstoken.strip()
        self.timeout = timeout
        if opener is not None:
            # 测试注入的假 opener，直接用
            self._opener = opener
            self._download_opener = opener
        else:
            # 接口不跟随跳转（要的就是 Location 里的直链），下载要跟随
            self._opener = _KeepAliveOpener(timeout=timeout, follow_redirects=False)
            self._download_opener = _KeepAliveOpener(timeout=timeout, follow_redirects=True)

    # ---------- 底层 ----------

    def _headers(self, referer: str = REFERER) -> dict:
        headers = {
            "User-Agent": USER_AGENT,
            "Referer": referer,
            "Accept": "application/json, text/plain, */*",
        }
        if self.cookie:
            headers["Cookie"] = self.cookie
        return headers

    def _read_all(self, request: urllib.request.Request) -> bytes:
        """发请求并读出全部内容，网络抖动自动重试。

        只对 URLError（连不上、握手超时、读中断）重试；
        HTTPError 是真的 HTTP 状态码，直接往上抛。
        """
        last: urllib.error.URLError | None = None
        for attempt in range(1, NET_RETRY + 1):
            try:
                with self._opener.open(request, timeout=self.timeout) as response:
                    return response.read()
            except urllib.error.HTTPError:
                raise
            except urllib.error.URLError as exc:
                last = exc
                if attempt >= NET_RETRY:
                    break
                delay = NET_BACKOFF[min(attempt - 1, len(NET_BACKOFF) - 1)]
                log.warning(
                    "请求失败（%s），%.0f 秒后重试：%s", exc.reason, delay, request.full_url
                )
                time.sleep(delay)
        raise last if last is not None else urllib.error.URLError("请求失败")

    def _get_json(self, url: str, params: dict | None = None) -> dict:
        """发一个 GET，返回解析后的 JSON。"""
        if params:
            query = urllib.parse.urlencode(params, safe="[]")
            url = f"{url}?{query}"
        request = urllib.request.Request(url, headers=self._headers())
        try:
            body = self._read_all(request).decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise YikeAuthError(
                    f"接口返回 {exc.code}：Cookie 可能已失效，重新登录后再取一次"
                ) from exc
            raise YikeError(f"请求失败 {exc.code}：{url}") from exc
        except urllib.error.URLError as exc:
            raise YikeError(f"连不上 photo.baidu.com：{exc.reason}") from exc

        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise YikeError(f"接口返回的不是 JSON：{body[:200]}") from exc

        errno = payload.get("errno")
        if errno not in (None, 0, "0"):
            errmsg = str(payload.get("errmsg") or "").strip()
            detail = f"errno={errno}" + (f" {errmsg}" if errmsg else "")
            try:
                errno_num = int(errno)
            except (TypeError, ValueError):
                errno_num = None
            if errno_num in AUTH_ERRNOS:
                raise YikeAuthError(
                    f"{detail}：登录状态失效（Cookie 过期、复制不完整或已退出登录）。"
                    "请重新在浏览器登录 https://photo.baidu.com，"
                    "F12 → Network → 刷新 → 复制请求头里整串 Cookie（要含 BDUSS）后重试"
                )
            raise YikeError(detail)
        return payload

    def _get_location(self, url: str, params: dict) -> str:
        """HEAD 一个会 302 的接口，取 Location 里的直链。"""
        query = urllib.parse.urlencode(params)
        request = urllib.request.Request(
            f"{url}?{query}", headers=self._headers(), method="HEAD"
        )
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                location = response.headers.get("Location", "")
                if not location:
                    raise YikeError("下载接口没给 Location")
                return location
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308):
                location = exc.headers.get("Location", "")
                if location:
                    return location
            if exc.code in (401, 403):
                raise YikeAuthError(f"接口返回 {exc.code}：Cookie 可能已失效") from exc
            raise YikeError(f"取直链失败 {exc.code}") from exc

    # ---------- bdstoken ----------

    def fetch_bdstoken(self) -> str:
        """用 Cookie 去百度网盘换一个 bdstoken。"""
        url = (
            "https://pan.baidu.com/api/gettemplatevariable"
            "?fields=%5B%22bdstoken%22%2C%22token%22%2C%22uk%22%5D"
        )
        request = urllib.request.Request(url, headers=self._headers())
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                payload = json.loads(response.read().decode("utf-8", "replace"))
        except (urllib.error.URLError, json.JSONDecodeError) as exc:
            raise YikeError(f"取 bdstoken 失败：{exc}") from exc
        token = str(payload.get("result", {}).get("bdstoken") or "")
        if not token:
            raise YikeAuthError("没取到 bdstoken：Cookie 可能没登录或已失效")
        self.bdstoken = token
        return token

    # ---------- 列表 ----------

    def _paged(self, url: str, params: dict, limit: int = 1000) -> list[dict]:
        """翻页拉完一个列表接口。"""
        items: list[dict] = []
        cursor = ""
        while True:
            query = dict(params)
            query["cursor"] = cursor
            payload = self._get_json(url, query)
            items.extend(payload.get("list") or [])
            if len(items) >= limit:
                return items[:limit]
            if int(payload.get("has_more") or 0) != 1:
                return items
            cursor = str(payload.get("cursor") or "")
            if not cursor:  # 没有游标却说有下一页，别死循环
                return items

    def list_albums(self, limit: int = 0) -> list[YikeAlbum]:
        """列出所有相册。"""
        raw = self._paged(
            f"{ALBUM_API}/list",
            {"need_amount": "1", "limit": "100"},
            limit=limit or 100000,
        )
        return [YikeAlbum.from_json(item) for item in raw]

    def list_album_files(self, album_id: str, passwd: str = "", limit: int = 0) -> list[YikeFile]:
        """列出某个相册里的文件。"""
        raw = self._paged(
            f"{ALBUM_API}/listfile",
            {
                "album_id": album_id,
                "need_amount": "1",
                "limit": "1000",
                "passwd": passwd,
            },
            limit=limit or 1000000,
        )
        return [YikeFile.from_json(item) for item in raw]

    def list_all_files(self, limit: int = 0) -> list[YikeFile]:
        """列出「我的照片」根目录下的所有文件（不含相册里的关联）。"""
        raw = self._paged(
            f"{FILE_API_V1}/list",
            {"need_thumbnail": "1", "need_filter_hidden": "0"},
            limit=limit or 1000000,
        )
        return [YikeFile.from_json(item) for item in raw]

    def album_detail(self, album_id: str) -> YikeAlbum:
        """相册详情。"""
        payload = self._get_json(f"{ALBUM_API}/detail", {"album_id": album_id})
        return YikeAlbum.from_json(payload)

    # ---------- 下载 ----------

    def file_download_url(self, fsid: int) -> str:
        """取一个文件的下载直链。

        这个路由对相册里的文件同样有效（实测），返回的 dlink 自带签名
        （bkt/sign/expires，约 8 小时有效），不用带 Cookie 就能直连
        CDN 把原图下下来。
        """
        payload = self._get_json(f"{FILE_API_V2}/download", {"fsid": fsid})
        dlink = str(payload.get("dlink") or "")
        if not dlink:
            raise YikeError(f"文件 {fsid} 没有下载直链")
        return dlink

    def album_file_download_url(self, item: YikeFile) -> str:
        """相册里文件的下载直链（接口直接 302 到 CDN）。

        实测这个接口对 HEAD 请求回 400，不太可靠；主流程用
        ``file_download_url``，这里留着备用。
        """
        return self._get_location(
            f"{ALBUM_API}/download",
            {
                "fsid": item.fsid,
                "album_id": item.album_id,
                "tid": item.tid,
                "uk": item.uk,
            },
        )

    def _download(
        self, url: str, destination: Path, with_cookie: bool, expected_size: int = 0
    ) -> Path:
        headers = {"User-Agent": USER_AGENT, "Referer": REFERER}
        if with_cookie:
            headers["Cookie"] = self.cookie
        request = urllib.request.Request(url, headers=headers)
        destination.parent.mkdir(parents=True, exist_ok=True)
        temp = destination.with_name(destination.name + ".part")
        for attempt in range(1, NET_RETRY + 1):
            try:
                with self._download_opener.open(request, timeout=self.timeout) as response:
                    with temp.open("wb") as handle:
                        shutil.copyfileobj(response, handle)
                # CDN 中途断流时 copyfileobj 会静默收尾，下出一个缺尾巴的文件。
                # 云端给了 size，对一下再落地，不对就重试。
                got = temp.stat().st_size
                if expected_size and got != expected_size:
                    temp.unlink(missing_ok=True)
                    raise urllib.error.URLError(f"下载不完整：{got}/{expected_size} 字节")
                temp.replace(destination)
                return destination
            except urllib.error.HTTPError:
                temp.unlink(missing_ok=True)
                raise
            except urllib.error.URLError as exc:
                temp.unlink(missing_ok=True)
                if attempt >= NET_RETRY:
                    raise
                delay = NET_BACKOFF[min(attempt - 1, len(NET_BACKOFF) - 1)]
                log.warning(
                    "下载中断（%s），%.0f 秒后重试：%s", exc.reason, delay, url
                )
                time.sleep(delay)
        raise urllib.error.URLError("下载失败")

    def download_to(
        self,
        url: str,
        destination: Path,
        with_cookie: bool = False,
        expected_size: int = 0,
    ) -> Path:
        """下载一个直链到本地文件（先写 .part 再改名）。

        CDN 直链一般不用带 Cookie；但直链有时仍指向 photo.baidu.com，
        403 就带着 Cookie 再试一次。

        ``expected_size`` 是云端给的文件大小，给了就校验完整性。
        """
        try:
            return self._download(url, destination, with_cookie, expected_size)
        except urllib.error.HTTPError as exc:
            if exc.code == 403 and not with_cookie:
                log.info("直链 403，带 Cookie 重试：%s", url)
                try:
                    return self._download(url, destination, True, expected_size)
                except urllib.error.HTTPError as retry_exc:
                    exc = retry_exc
                except urllib.error.URLError as retry_exc:
                    raise YikeDownloadError(
                        f"下载中断：{retry_exc.reason}"
                    ) from retry_exc
            if exc.code == 401:
                raise YikeAuthError(f"下载被拒 401（Cookie 无效）：{url}") from exc
            if exc.code == 403:
                raise YikeDownloadError(
                    f"下载被拒 403（直链可能过期）：{url}", code=403
                ) from exc
            raise YikeDownloadError(f"下载失败 {exc.code}：{url}", code=exc.code) from exc
        except urllib.error.URLError as exc:
            # 网络断了或者文件没下全：换个直链再来一次
            raise YikeDownloadError(f"下载中断：{exc.reason}") from exc

    def download_file(self, item: YikeFile, destination: Path, retries: int = 2) -> Path:
        """按 fsid 下载一个文件：取直链 → 直连 CDN 下载。

        直链是带签名的临时链接，放久了会 403（实测过一次）。这时重新
        取一次直链再下就好——所以重试是「换直链」，不是「换请求头」。
        """
        last: YikeDownloadError | None = None
        for attempt in range(1, max(1, retries) + 1):
            dlink = self.file_download_url(item.fsid)
            try:
                return self.download_to(dlink, destination, expected_size=item.size)
            except YikeDownloadError as exc:
                last = exc
                if attempt >= retries:
                    break
                log.info("直链被拒（%s），重新取直链重试：%s", exc.code, item.name)
        raise last if last is not None else YikeDownloadError("下载失败")


@dataclass
class SyncReport:
    """一次同步的结果。"""

    album_title: str
    total: int = 0
    downloaded: int = 0
    skipped: int = 0
    failed: int = 0
    bytes_downloaded: int = 0
    files: list[Path] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def summary(self) -> str:
        return (
            f"相册「{self.album_title}」：共 {self.total} 个文件，"
            f"新下载 {self.downloaded}，跳过 {self.skipped}，失败 {self.failed}，"
            f"下载 {self.bytes_downloaded / 1024 / 1024:.1f} MB"
        )


_MANIFEST_NAME = ".photonmap-yike.json"


def _manifest_path(directory: Path) -> Path:
    return directory / _MANIFEST_NAME


def _load_manifest(directory: Path) -> dict:
    path = _manifest_path(directory)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _save_manifest(directory: Path, data: dict) -> None:
    path = _manifest_path(directory)
    try:
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:
        log.warning("清单写入失败：%s", exc)


def resolve_album(client: YikeClient, wanted: str) -> YikeAlbum:
    """按 id 或标题找相册。id 优先。"""
    albums = client.list_albums()
    for album in albums:
        if album.album_id == wanted:
            return album
    for album in albums:
        if album.title == wanted:
            return album
    titles = "、".join(a.title for a in albums[:20])
    raise YikeError(f"找不到相册「{wanted}」。现有相册：{titles}")


def sync_album(
    client: YikeClient,
    album: YikeAlbum,
    output_dir: Path,
    limit: int = 0,
    skip_existing: bool = True,
    progress=None,
) -> SyncReport:
    """把一个相册拉到本地目录。

    断点续跑：清单里记着每个 fsid 的 (size, mtime)，云端没变就跳过。
    """
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    manifest = _load_manifest(output_dir)
    entries = manifest.get("files") or {}

    items = client.list_album_files(album.album_id, limit=limit)
    report = SyncReport(album_title=album.title, total=len(items))

    for index, item in enumerate(items, start=1):
        target = output_dir / item.relative_path
        old = entries.get(str(item.fsid)) or {}
        unchanged = (
            skip_existing
            and old.get("size") == item.size
            and old.get("mtime") == item.mtime
            and target.exists()
        )
        if unchanged:
            report.skipped += 1
            report.files.append(target)
            if progress:
                progress(index, report.total, target, "skip")
            continue

        try:
            # 走 file/v2/download 取直链：相册的 302 路由实测对 HEAD 回 400，
            # 而这个路由对相册文件照样有效，且直链免 Cookie 可直连 CDN。
            client.download_file(item, target)
        except YikeError as exc:
            report.failed += 1
            report.errors.append(f"{item.name}: {exc}")
            log.warning("下载 %s 失败：%s", item.name, exc)
            if progress:
                progress(index, report.total, target, "fail")
            continue

        report.downloaded += 1
        report.bytes_downloaded += item.size or target.stat().st_size
        report.files.append(target)
        entries[str(item.fsid)] = {
            "path": item.relative_path,
            "size": item.size,
            "mtime": item.mtime,
            "md5": item.md5,
            "shoot_time": item.shoot_time,
            "remote_path": item.path,
        }
        if progress:
            progress(index, report.total, target, "download")

    manifest["files"] = entries
    manifest["album_id"] = album.album_id
    manifest["album_title"] = album.title
    _save_manifest(output_dir, manifest)
    return report


@dataclass
class ExifReport:
    """下载完之后的 EXIF 体检结果。"""

    total: int = 0
    with_gps: int = 0
    with_time: int = 0
    unreadable: int = 0
    samples: list[tuple[str, float, float]] = field(default_factory=list)

    def summary(self) -> str:
        if not self.total:
            return "没有文件可检查"
        ratio = self.with_gps / self.total * 100
        return (
            f"共 {self.total} 个文件：{self.with_gps} 个带 GPS（{ratio:.1f}%），"
            f"{self.with_time} 个带拍摄时间，{self.unreadable} 个读不出来"
        )


def verify_exif(directory: Path, limit: int = 0) -> ExifReport:
    """用项目自己的 EXIF 读取器检查下载下来的照片还带不带 GPS。

    用的是 ``exif_reader.read_exif``，跟 scan / serve 看到的是同一套逻辑，
    所以结论就是「photonmap 眼里这些照片有没有位置」。
    """
    from ..exif_reader import read_exif

    directory = Path(directory)
    report = ExifReport()
    paths = sorted(
        p for p in directory.rglob("*")
        if p.is_file() and p.suffix.lower() != ".json" and not p.name.startswith(".")
    )
    if limit:
        paths = paths[:limit]

    for path in paths:
        report.total += 1
        try:
            data = read_exif(path)
        except Exception as exc:  # 读不了不算「没 GPS」，单独计数
            report.unreadable += 1
            log.debug("读不了 %s：%s", path, exc)
            continue
        if data.has_gps:
            report.with_gps += 1
            if len(report.samples) < 5:
                report.samples.append((path.name, data.lat, data.lon))
        if data.taken_at is not None:
            report.with_time += 1
    return report
