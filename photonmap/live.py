"""本地 HTTP 服务：页面、照片接口、定位写入与媒体流。

从 ``server`` 拆出来的传输层；照片库实现在 ``library`` 里。
"""

from __future__ import annotations

import base64
import binascii
import gzip
import hashlib
import io
import ipaddress
import json
import logging
import math
import os
import re
import shutil
import sys
import threading
import time
import webbrowser
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse, urlsplit
from uuid import uuid4

from PIL import Image
from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import coords
from .api.backup import BackupApi
from .api.exports import ExportsApi
from .api.common import (
    AMAP_TILES,
    ENGINES,
    GOOGLE_TILES,
    FULL_MAX_SIZE,
    MAX_GEO_FILE_BYTES,
    MAX_GEO_UPLOAD_BYTES,
    MAX_GEO_UPLOAD_FILES,
    MIME_TYPES,
    encode_full_image,
)
from .api.geocode import GeocodeApi
from .api.geofiles import GeofilesApi
from .api.locate import LocateApi
from .api.photos import PhotosApi
from .api.trash import TrashApi
from .exporters.html_base import COORD_LABELS, STATIC_ASSETS, TEMPLATE_DIR
from .ffmpeg_tools import transcode_h264
from .fsutil import copy_with_retry, replace_with_retry
from .geocode import FolderPlaceResolver, Geocoder
from .imaging import extract_livp_video_to, open_oriented
from .importer import import_photo, resolve_subfolder
from .library import ASSET_PREFIX, PhotoLibrary, asset_key
from .locate import remove_sidecar, restore_backup, write_exif_gps
from .trash import TrashStore
from .video_meta import probe_video

log = logging.getLogger("photonmap.server")


def _server_dep(name: str):
    """取入口模块 ``photonmap.server`` 里的同名协作者（测试会 monkeypatch 它）。"""
    from ._deps import server_dep

    return server_dep(name)


FULL_CACHE_SIZE = 32
# 大图缓存再按总字节数封顶：一张 2000px 的 JPEG 可能有大几百 KB，
# 只数条目不数体积的话，32 张就能吃掉几十 MB
FULL_CACHE_BYTES = 64 * 1024 * 1024
# 照片列表的 JSON 缓存上限：库里几千张照片时一份就有好几 MB，
# 两种坐标基准各留一份，32MB 足够又不至于把内存吃满
PHOTOS_CACHE_BYTES = 32 * 1024 * 1024
# 小于这个体积就不值得压缩了（gzip 头本身也有开销）
GZIP_MIN_SIZE = 1024





# 可选的地图引擎。coord_system 是这个引擎的**默认**坐标基准
# （也就是首层底图的基准）；各层底图自己的基准在 tiles 里逐层声明。
# 百度是 BD-09；Google 与高德在国内是 GCJ-02；Leaflet 默认 WGS-84。
# 本机地址（防 DNS rebinding：攻击者域名解析到 127.0.0.1）
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _is_ip_literal(hostname: str) -> bool:
    """是不是 IP 字面量（这决定「局域网访问」允不允许）。"""
    try:
        ipaddress.ip_address(hostname.strip("[]"))
        return True
    except ValueError:
        return False




def default_workdir(root) -> Path:
    """派生资源（缩略图、标记图）的默认存放目录，按源目录区分。

    root 可以是单个目录，也可以是目录列表（多个照片文件夹共用一个工作目录）。
    """
    roots = root if isinstance(root, (list, tuple)) else [root]
    resolved_parts = []
    for item in roots:
        try:
            resolved_parts.append(str(Path(item).resolve()))
        except OSError:
            resolved_parts.append(str(item))
    resolved = "\n".join(sorted(resolved_parts))
    tag = hashlib.sha1(resolved.encode("utf-8")).hexdigest()[:10]
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "photonmap" / tag


_VIDEO_MIME = {
    ".mov": "video/quicktime",
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
}


def _video_mime(path: Path) -> str | None:
    return _VIDEO_MIME.get(path.suffix.lower())


# 转码/解压缓存的总大小上限；超了按修改时间删旧的（刚生成的 keep 不动）
TRANSCODE_CACHE_BYTES = 2 * 1024**3



def _prune_cache(directory: Path, max_bytes: int, keep: Path | None = None) -> None:
    """缓存目录超过上限时，从最旧的开始删，避免无限增长。"""
    try:
        files = [p for p in directory.iterdir() if p.is_file()]
    except OSError:
        return
    sizes = {}
    for path in files:
        try:
            sizes[path] = path.stat().st_size
        except OSError:
            sizes[path] = 0
    total = sum(size for path, size in sizes.items() if path != keep)
    if total <= max_bytes:
        return
    for path in sorted(files, key=lambda p: p.stat().st_mtime if p.exists() else 0):
        if total <= max_bytes:
            break
        if path == keep:
            continue
        try:
            path.unlink()
            total -= sizes.get(path, 0)
        except OSError:
            pass


class _FullCache:
    """大图的内存缓存，转码一次就够看很久了。"""

    def __init__(self, maxsize: int = FULL_CACHE_SIZE, max_bytes: int = FULL_CACHE_BYTES):
        self.maxsize = maxsize
        self.max_bytes = max_bytes
        self._items: OrderedDict[str, bytes] = OrderedDict()
        self._size = 0
        self._lock = threading.Lock()

    def get(self, key: str) -> bytes | None:
        with self._lock:
            data = self._items.get(key)
            if data is not None:
                self._items.move_to_end(key)
            return data

    def put(self, key: str, data: bytes) -> None:
        with self._lock:
            old = self._items.pop(key, None)
            if old is not None:
                self._size -= len(old)
            self._items[key] = data
            self._size += len(data)
            while self._items and (
                len(self._items) > self.maxsize or self._size > self.max_bytes
            ):
                _, dropped = self._items.popitem(last=False)
                self._size -= len(dropped)


class _PhotosCache:
    """照片列表的序列化结果缓存。

    前端每 2 秒轮询一次 /api/photos，几千张照片的 JSON 有好几 MB。
    库没变（版本号没动）的时候，重新拼一遍再 dumps 一遍纯属白烧 CPU，
    而且每次都造一份同样大小的临时字符串，内存峰值也跟着涨。
    """

    def __init__(self, max_bytes: int = PHOTOS_CACHE_BYTES):
        self.max_bytes = max_bytes
        self._items: dict[str, tuple[int, bytes]] = {}
        self._size = 0
        self._lock = threading.Lock()

    def clear(self) -> None:
        """换库时清掉旧库的响应：新库的 _rows_token 也从 0 起，不清会命中旧数据。"""
        with self._lock:
            self._items.clear()
            self._size = 0

    def get(self, system: str, token: int) -> bytes | None:
        with self._lock:
            item = self._items.get(system)
            if item is not None and item[0] == token:
                return item[1]
        return None

    def put(self, system: str, token: int, data: bytes) -> None:
        with self._lock:
            old = self._items.pop(system, None)
            if old is not None:
                self._size -= len(old[1])
            self._items[system] = (token, data)
            self._size += len(data)
            while self._size > self.max_bytes and len(self._items) > 1:
                # 基准只有两三种，攒不下多少；超了就先扔最早写进去的那份
                oldest = next(iter(self._items))
                dropped = self._items.pop(oldest)
                self._size -= len(dropped[1])




def make_env() -> Environment:
    return Environment(
        loader=FileSystemLoader(str(TEMPLATE_DIR)),
        autoescape=select_autoescape(["html", "xml"]),
    )


def render_shell(
    engines: list[dict],
    tiles: list[dict],
    poll_ms: int,
    session: str,
    keys: dict,
    ai_available: bool = False,
) -> bytes:
    """壳页面：引擎切换、侧边栏、定位确认浮层。"""
    template = make_env().get_template("shell.html")
    html = template.render(
        engines=engines,
        tiles=tiles,
        amap_tiles=AMAP_TILES,
        poll_ms=poll_ms,
        session=session,
        keys=keys,
        ai_available=ai_available,
        asset_prefix=ASSET_PREFIX,
    )
    return html.encode("utf-8")


def default_tile_system(page_tiles: list[dict] | None, fallback: str) -> str:
    """初始底图的坐标基准：取第一片瓦片自己声明的，没有就用引擎的默认值。"""
    for tile in page_tiles or []:
        value = tile.get("coord_system")
        if value in coords.SYSTEMS:
            return value
    return fallback


def render_engine_page(
    engine: str,
    library: PhotoLibrary,
    options: dict,
    tiles: list[dict],
    poll_ms: int,
    offline: bool = False,
) -> bytes:
    """渲染某个地图引擎的页面（live 模式）。

    offline=True 时一律用调用方传入的 tiles，不用引擎自带的外网瓦片。
    给端到端测试用：CI runner 连不上高德瓦片 CDN（is.autonavi.com），
    瓦片请求会一直挂着，iframe 的 load 事件迟迟不来。测试本身不关心
    底图长什么样，只要它别等外网。引擎 id 与坐标基准保持不变 ——
    有用例断言 engine=amap 以及 GCJ-02 偏移后的坐标。
    """
    spec = ENGINES[engine]
    # 引擎自带底图时用它，--tile 配的底图只留给 Leaflet
    # 自带底图的引擎（百度、高德官方）不吃用户的 --tile：
    # 坐标基准只看引擎自己声明的，否则会被 --tile 的基准带偏。
    if offline:
        page_tiles = tiles
    elif spec.get("own_basemap"):
        page_tiles = spec.get("tiles") or []
    else:
        page_tiles = spec.get("tiles") or tiles
    system = default_tile_system(page_tiles, spec["coord_system"])
    version, token, data = library.rows_snapshot(system)
    template = make_env().get_template(spec["template"])
    engine_options = dict(options)
    engine_options["live"] = True
    html = template.render(
        photos=data["photos"],
        pending=data["pending"],
        version=version,
        token=token,
        options=engine_options,
        coord_label=COORD_LABELS.get(system, system),
        coord_system=system,
        asset_prefix=ASSET_PREFIX,
        tiles=page_tiles,
        poll_ms=poll_ms,
    )
    return html.encode("utf-8")


def install_static_files(assets_dir: Path) -> None:
    """把前端资源复制到工作目录，供 HTTP 服务直接提供。"""
    assets_dir = Path(assets_dir)
    assets_dir.mkdir(parents=True, exist_ok=True)
    for name in STATIC_ASSETS:
        source = TEMPLATE_DIR / name
        if source.exists():
            copy_with_retry(source, assets_dir / name)
    vendor = TEMPLATE_DIR / "vendor"
    if vendor.is_dir():
        shutil.copytree(vendor, assets_dir / "vendor", dirs_exist_ok=True)


class LiveHandler(
    PhotosApi,
    LocateApi,
    GeofilesApi,
    TrashApi,
    GeocodeApi,
    BackupApi,
    ExportsApi,
    BaseHTTPRequestHandler,
):
    """处理页面、照片列表与静态资源。

    路由分发（do_GET / do_POST）与响应发送（_send_*）留在这里；
    各资源域的具体处理拆到 :mod:`photonmap.api` 下的模块，
    以 mixin 的方式继承 —— 它们靠 ``self.server`` 拿共享状态。
    """

    server_version = "photonmap"
    # HTTP/1.1：连接可以复用（keep-alive），省一次握手，也让「响应发完就断」
    # 那类时序问题消失。
    #
    # **前提是每个响应都要带正确的 Content-Length** —— HTTP/1.1 的客户端
    # 会按 Content-Length 读数据；长度不对要么读多了（串到下一条响应），
    # 要么一直等下去（挂起）。已核对过所有响应路径：
    # - `_send_bytes`：gzip 先压缩再用压缩后的长度 ✓
    # - `_stream_file`：Content-Length 与 Range 一致 ✓
    # - `send_error()`：标准库自带 Content-Length ✓
    # - 204：按规范不带 body，也不带 Content-Length ✓
    protocol_version = "HTTP/1.1"

    def _request_allowed(self) -> bool:
        """挡掉 DNS rebinding 和跨站提交。

        服务默认只监听本机，但恶意网页可以把自己的域名解析到 127.0.0.1：
        浏览器发来的请求 Host 是攻击者的域名、目标却是本服务。规则：
        - 浏览器标成 `Sec-Fetch-Site: cross-site` 的一律拒（不管有没有 Origin）；
        - Host 可以是本机地址；用 `--host 0.0.0.0` 暴露到局域网时，还允许
          **IP 字面量**（局域网里用 IP 访问），但域名一律拒——rebinding 用的
          正是域名；
        - 带 Origin 的请求要同源，同样只认本机地址 / IP 字面量。
        """
        if (self.headers.get("Sec-Fetch-Site") or "").strip().lower() == "cross-site":
            return False

        port = getattr(self.server, "listen_port", None)
        exposed = bool(getattr(self.server, "exposed", False))

        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin:
            parts = urlsplit(origin)
            if parts.scheme != "http":
                return False
            if port is not None and parts.port not in (None, port):
                return False
            origin_host = (parts.hostname or "").strip().lower()
            if origin_host not in LOOPBACK_HOSTS:
                if not (exposed and _is_ip_literal(origin_host)):
                    return False

        host = (self.headers.get("Host") or "").strip().lower().rstrip(".")
        if not host:
            # 客户端的请求版本决定它带不带 Host，跟服务端用哪个协议版本无关。
            # HTTP/1.0 的客户端可以不带（这时没法校验来源，放行）；
            # 本服务自己的页面都是 HTTP/1.1，一定带。
            return True
        if host.startswith("["):
            hostname = host[1:].split("]", 1)[0]
        elif host.count(":") == 1:
            hostname = host.rsplit(":", 1)[0]
        else:
            hostname = host
        if hostname in LOOPBACK_HOSTS:
            return True
        if exposed and _is_ip_literal(hostname):
            return True
        bind_host = (getattr(self.server, "bind_host", "") or "").strip().lower()
        return bool(bind_host) and hostname == bind_host

    def _touch(self) -> None:
        self.server.last_activity = time.monotonic()
        self.server.bye_at = None

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 的约定
        self._touch()
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        if not self._request_allowed():
            self._discard_request_body()
            self.send_error(403, "Forbidden")
            return
        try:
            if path in ("/", "/index.html"):
                self._send_bytes(
                    self.server.shell, "text/html; charset=utf-8", frame_ancestors="none"
                )
            elif path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
            elif path.startswith("/map/"):
                self._send_engine_page(path[len("/map/"):])
            elif path == "/api/photos":
                self._send_bytes(self._photos_body(parsed), MIME_TYPES[".json"])
            elif path == "/api/folders":
                self._send_json(self._folders_payload())
            elif path == "/api/geocode":
                self._send_json(self._geocode_payload(parsed))
            elif path == "/api/geocode/reverse":
                self._send_json(self._geocode_reverse_payload(parsed))
            elif path == "/api/geofiles":
                self._send_json(self._geofiles_payload())
            elif path == "/api/geofiles/content":
                self._send_geofile_content(parsed)
            elif path == "/api/groups":
                self._send_json(self._groups_payload(parsed))
            elif path == "/api/trash":
                self._send_json(self._trash_payload())
            elif path == "/api/ai":
                # AI 在后台探测（import anthropic 要几秒），ready=False 时前端会重试。
                self._send_json({
                    "ok": True,
                    "available": _ai_available(),
                    "ready": bool(_AI_AVAILABLE_CACHE["ready"]),
                })
            elif path == "/api/loading":
                # 后台加载进度：启动时照片目录大，扫描在后台跑，
                # 页面靠这个显示「已加载 N/M 张，可以先看」。
                self._send_json(self._loading_payload())
            elif path == "/api/location-backup":
                # 定位数据（旁车文件）备份：用户主动点时才会走到这里
                self._backup_export()
            elif path == "/api/export/prefs":
                self._send_json(self._export_settings_payload())
            elif path.startswith("/files/full/"):
                self._send_full(path[len("/files/full/"):])
            elif path.startswith("/files/"):
                self._send_file(path[len("/files/"):])
            elif path.startswith("/api/livp/"):
                self._send_livp(path[len("/api/livp/"):])
            elif path.startswith("/api/transcode/"):
                self._send_transcode(path[len("/api/transcode/"):])
            elif path.startswith("/api/media/"):
                self._send_media(path[len("/api/media/"):])
            elif path.startswith("/api/original/"):
                self._send_original(path[len("/api/original/"):])
            else:
                # 未知路由：先把请求体丢掉再回 404（见 _discard_request_body）
                self._discard_request_body()
                self.send_error(404, "Not Found")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # 客户端在响应发完之前就把连接关了 —— HTTP/1.1 下这是常态
            # （浏览器关页面、空闲超时、用户切走）。不是错误，别刷栈。
            self.close_connection = True
        except Exception as exc:  # pragma: no cover - 兜底
            log.exception("处理 %s 失败", path)
            # HTTP 状态行只能放 latin-1 字符，提示语一律用英文
            self.send_error(500, "Internal Server Error")

    def _discard_request_body(self) -> None:
        """把还没读走的请求体丢掉。

        **为什么需要**：HTTP/1.0 响应发完就关连接。如果服务端没读请求体
        就先回响应，客户端那边可能还在写 body —— 写到一个已关闭的连接上，
        Windows 直接给 RST，客户端收到 ``ConnectionAbortedError
        [WinError 10053]``（「你的主机中的软件中止了一个已建立的连接」）。

        这个错与路由逻辑毫无关系，纯粹是时序问题：body 小的时候客户端
        一次就写完了，看不出来；body 大一点就有相当概率踩中。
        2026-12-09 在 CI（Windows runner）上就因此红过 —— 本地跑 20 次
        全过（body 只有 2 字节），CI 上偶发。

        所以在**任何不消费请求体**的分支（404 兜底、403、415 等）上，
        都要先把 body 读掉再回响应。

        **HTTP/1.1 下更重要**：连接会留着给下一个请求用。请求体没读干净，
        下一个请求就会从 body 的中间开始解析 —— 答非所问，还很难查。
        所以读不掉时宁可**明确关闭连接**（``Connection: close``），
        也不能把一个半脏的连接留给下一个请求。
        """
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0:
            return
        # 上限只是防止畸形请求把内存吃光；正常请求远小于它
        limit = 8 * 1024 * 1024
        remaining = min(length, limit)
        try:
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    break
                remaining -= len(chunk)
        except (OSError, ValueError):
            # 连接已经断了，读不到就放弃 —— 反正在回错误响应
            return
        if length > limit:
            # body 比上限还大，读不完 —— 连接已经脏了，明确关掉。
            # 下一条请求会自己开新连接，不受影响。
            self.close_connection = True

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 的约定
        self._touch()
        path = unquote(urlparse(self.path).path)
        if not self._request_allowed():
            self._discard_request_body()
            self.send_error(403, "Forbidden")
            return
        try:
            if path == "/api/locate":
                self._handle_locate()
            elif path == "/api/locate/open":
                self._handle_locate_open()
            elif path == "/api/locate/batch":
                self._handle_locate_batch()
            elif path == "/api/locate/clear":
                self._handle_locate_clear()
            elif path == "/api/thumb":
                self._handle_thumb()
            elif path == "/api/photos/delta":
                self._photos_delta()
            elif path == "/api/photos/import":
                self._handle_import()
            elif path == "/api/photos/trash":
                self._handle_photos_trash()
            elif path == "/api/trash/restore":
                self._handle_trash_action("restore")
            elif path == "/api/trash/purge":
                self._handle_trash_action("purge")
            elif path == "/api/trash/purge-all":
                self._handle_trash_purge_all()
            elif path == "/api/ai/locate":
                self._handle_ai_locate()
            elif path == "/api/ai/locate-batch":
                self._handle_ai_locate_batch()
            elif path == "/api/location-backup/restore":
                self._backup_restore()
            elif path == "/api/credentials":
                self._handle_credentials()
            elif path == "/api/export/settings":
                self._handle_export_settings()
            elif path == "/api/export/save":
                self._handle_export_save()
            elif path == "/api/export/reveal":
                self._handle_export_reveal()
            elif path == "/api/bye":
                self._handle_bye()
            elif path == "/api/folders":
                self._handle_folders()
            elif path == "/api/browse":
                self._handle_browse()
            elif path == "/api/geofiles":
                self._handle_geofiles()
            elif path == "/api/geofiles/upload":
                self._handle_geofiles_upload()
            else:
                # 未知路由：先把请求体丢掉再回 404（见 _discard_request_body）
                self._discard_request_body()
                self.send_error(404, "Not Found")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # 客户端在响应发完之前就把连接关了 —— HTTP/1.1 下这是常态，不是错误
            self.close_connection = True
        except Exception as exc:  # pragma: no cover - 兜底
            log.exception("处理 %s 失败", path)
            self.send_error(500, "Internal Server Error")

    def _send_engine_page(self, engine: str) -> None:
        if engine not in ENGINES:
            self.send_error(404, "Not Found")
            return
        spec = ENGINES[engine]
        # 密钥可以从 URL 传进来（页面上临时填的），优先于服务启动时配置的
        options = dict(self.server.engine_options)
        query = parse_qs(urlparse(self.path).query)
        for name in _option_names(spec):
            supplied = query.get(name, [None])[0]
            if supplied:
                options[name] = supplied
        page = render_engine_page(
            engine,
            self.server.library,
            options,
            self.server.tiles,
            self.server.poll_ms,
            offline=getattr(self.server, "offline_tiles", False),
        )
        self._send_bytes(page, "text/html; charset=utf-8", frame_ancestors="self")

    def log_request(self, code="-", size="-") -> None:
        """只记路径，不记 query —— query 里可能带着密钥（页面上手填的那种）
        和用户搜的地址。按固定字符串去脱敏靠不住（参数名可以百分号编码），
        所以干脆不记 query。"""
        path = urlsplit(self.path).path
        self.log_message('"%s" %s %s', path, code, size)

    def log_message(self, fmt: str, *args) -> None:
        log.debug("%s - %s", self.address_string(), _redact_secrets(fmt % args))

    def _send_bytes(
        self,
        data: bytes,
        content_type: str,
        frame_ancestors: str | None = None,
        status: int = 200,
    ) -> None:
        # 照片列表动辄 2MB，gzip 之后只剩几百 KB，页面加载快得多。
        # JPEG/PNG 本身已经压过，再压一遍只是白烧 CPU（一页几千张图时非常明显）。
        wants_gzip = (
            len(data) >= GZIP_MIN_SIZE
            and content_type.startswith(("text/", "application/json", "application/javascript", "image/svg"))
            and "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
        )
        if wants_gzip:
            data = gzip.compress(data, compresslevel=6)
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if wants_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if frame_ancestors == "none":
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        else:
            self.send_header("X-Frame-Options", "SAMEORIGIN")
            if frame_ancestors:
                self.send_header(
                    "Content-Security-Policy", f"frame-ancestors '{frame_ancestors}'"
                )
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, payload: dict, status: int = 200) -> None:
        self._send_bytes(
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            MIME_TYPES[".json"],
            status=status,
        )

    def _send_error_json(self, status: int, error: str) -> None:
        """带中文说明的错误响应。

        不能用 send_error()：它把 message 塞进状态行，而状态行是按 ISO-8859-1
        严格编码的，中文会直接抛 UnicodeEncodeError。
        """
        self._send_json({"ok": False, "error": error}, status=status)

    def _read_json(self, max_bytes: int | None = None) -> dict | None:
        """读请求体里的 JSON；解析失败时已经回过 400。

        max_bytes 是请求体上限，超了不读直接 413——导入照片时 base64 能有几十 MB，
        先读完再判断就白白把它整份塞进内存了。默认 None 表示不限（其余端点行为不变）。
        """
        # 只接受 application/json：跨站的「简单请求」发不了这个类型，
        # 挡掉一类不经过预检的 CSRF
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            # HTTP/1.1 下连接会留着给下一个请求用 —— 请求体必须读掉，
            # 否则下一个请求会从 body 的中间开始解析，答非所问。
            self._discard_request_body()
            self.send_error(415, "Unsupported Media Type")
            return None
        length = int(self.headers.get("Content-Length") or 0)
        if max_bytes is not None and length > max_bytes:
            # 超大 body 没必要全读，但要读掉（或明确关连接），否则连接被污染
            self._discard_request_body()
            self.send_error(413, "Payload Too Large")
            return None
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            # 读过了，连接是干净的；这里不用再丢
            self.send_error(400, "Bad Request")
            return None
        return payload if isinstance(payload, dict) else None

    def _send_file(self, relative: str) -> None:
        root = self.server.assets_dir.resolve()
        target = (root / relative).resolve()
        # 目录穿越防护：解析后的路径必须仍在资源目录内
        if not target.is_relative_to(root) or not target.is_file():
            self.send_error(404, "Not Found")
            return
        content_type = MIME_TYPES.get(target.suffix.lower(), "application/octet-stream")
        self._send_bytes(target.read_bytes(), content_type)

    def _send_full(self, name: str) -> None:
        source = self.server.library.source_of(name)
        if source is None or not source.is_file():
            self.send_error(404, "Not Found")
            return
        cached = self.server.full_cache.get(name)
        if cached is None:
            cached = encode_full_image(source)
            self.server.full_cache.put(name, cached)
        self._send_bytes(cached, MIME_TYPES[".jpg"])

    def _send_media(self, name: str) -> None:
        """给 <video> 用的原始视频流：支持 Range、按块写出，绝不整读进内存。"""
        source = self.server.library.source_of(name)
        if source is None or not source.is_file():
            self.send_error(404, "Not Found")
            return
        mime = _video_mime(source)
        if mime is None:
            self.send_error(404, "Not Found")
            return
        self._stream_file(source, mime)

    def _send_transcode(self, name: str) -> None:
        """播放用：H.264 直接流式原文件；其它编码按需转码成 H.264 后缓存播放。"""
        source = self.server.library.source_of(name)
        if source is None or not source.is_file():
            self.send_error(404, "Not Found")
            return
        mime = _video_mime(source)
        if mime is None:
            self.send_error(404, "Not Found")
            return
        # 编码、尺寸、音频类型一次扫描拿全，不用为每个判断重扫一遍 MP4
        info = probe_video(source)
        dims = info.dimensions
        too_large = dims is not None and max(dims) > 1920
        if info.codec in ("avc1", "mp4v") and not too_large and not info.pcm_audio:
            self._stream_file(source, mime)
            return
        library = self.server.library
        cached = library.assets_dir / "transcoded" / f"{name}.mp4"
        if not cached.exists():
            with self.server.transcode_lock(name):
                if not cached.exists():
                    cached.parent.mkdir(parents=True, exist_ok=True)
                    if not _server_dep("transcode_h264")(source, cached):
                        self.send_error(503, "Transcode Failed")
                        return
        _prune_cache(cached.parent, TRANSCODE_CACHE_BYTES, keep=cached)
        self._stream_file(cached, "video/mp4")

    def _send_livp(self, name: str) -> None:
        """播放 livp 内嵌视频：先解压缓存，再按编码直接流式或转码。"""
        source = self.server.library.source_of(name)
        if source is None or source.suffix.lower() != ".livp":
            self.send_error(404, "Not Found")
            return
        library = self.server.library
        cached = library.assets_dir / "livp" / f"{name}.mov"
        if not cached.exists():
            cached.parent.mkdir(parents=True, exist_ok=True)
            # 流式落盘，不把整段视频读进内存
            part = cached.with_name(f"{cached.stem}.part{cached.suffix}")
            if not extract_livp_video_to(source, part):
                self.send_error(404, "No Video")
                return
            replace_with_retry(part, cached)
        info = probe_video(cached)
        if info.codec in ("avc1", "mp4v") and not info.pcm_audio:
            self._stream_file(cached, "video/quicktime")
            return
        transcoded = library.assets_dir / "transcoded" / f"livp-{name}.mp4"
        if not transcoded.exists():
            with self.server.transcode_lock("livp-" + name):
                if not transcoded.exists():
                    transcoded.parent.mkdir(parents=True, exist_ok=True)
                    if not _server_dep("transcode_h264")(cached, transcoded):
                        self.send_error(503, "Transcode Failed")
                        return
        _prune_cache(transcoded.parent, TRANSCODE_CACHE_BYTES, keep=transcoded)
        self._stream_file(transcoded, "video/mp4")

    def _stream_file(self, source: Path, mime: str) -> None:
        """按 Range 流式发送一个文件。"""
        size = source.stat().st_size
        start, end = 0, size - 1
        partial = False
        range_header = self.headers.get("Range")
        if range_header:
            parsed = self._parse_range(range_header, size)
            if parsed is None:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            start, end = parsed
            partial = True

        length = end - start + 1
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("X-Content-Type-Options", "nosniff")
        # 文件名可能是中文，而 send_header 只认 latin-1；用 RFC 5987 编码
        self.send_header(
            "Content-Disposition", f"inline; filename*=UTF-8''{quote(source.name)}"
        )
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()

        with source.open("rb") as fp:
            fp.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fp.read(min(65536, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    @staticmethod
    def _parse_range(header: str, size: int) -> tuple[int, int] | None:
        """解析 `bytes=a-b` / `bytes=a-` / `bytes=-n`；不支持多段与非法值。"""
        if not header.startswith("bytes="):
            return None
        spec = header[len("bytes="):].strip()
        if "," in spec:
            return None
        if "-" not in spec:
            return None
        start_text, end_text = spec.split("-", 1)
        try:
            if start_text:
                start = int(start_text)
                end = int(end_text) if end_text else size - 1
            else:
                if not end_text:
                    return None
                suffix = int(end_text)
                if suffix <= 0:
                    return None
                start = max(0, size - suffix)
                end = size - 1
        except ValueError:
            return None
        if start < 0 or start >= size or start > end:
            return None
        return start, min(end, size - 1)

    def _send_original(self, name: str) -> None:
        source = self.server.library.source_of(name)
        if source is None or not source.is_file():
            self.send_error(404, "Not Found")
            return
        data = source.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header(
            "Content-Disposition", f'attachment; filename="{source.name}"'
        )
        self.end_headers()
        self.wfile.write(data)


class TokenStore:
    """定位确认的一次性令牌。

    只有真正打开过确认浮层的页面才拿得到令牌，写入坐标时必须带上它，
    这样任何「浮层没打开却提交了坐标」的路径都会被拒掉。
    """

    def __init__(self, ttl: float = 300.0):
        self.ttl = ttl
        self._tokens: dict[str, tuple[str, float]] = {}
        self._lock = threading.Lock()

    def issue(self, key: str) -> str:
        token = uuid4().hex
        now = time.time()
        with self._lock:
            for old in [t for t, (_, exp) in self._tokens.items() if exp < now]:
                del self._tokens[old]
            self._tokens[token] = (key, now + self.ttl)
        return token

    def consume(self, token: str, key: str) -> bool:
        """校验并作废令牌；不存在、过期或绑定的不是这张照片都算失败。"""
        with self._lock:
            entry = self._tokens.pop(token, None)
        if entry is None:
            return False
        bound_key, expires = entry
        return bound_key == key and expires >= time.time()

    def check(self, token: str, key: str) -> bool:
        """只校验，不作废。

        批量写入时先整体验一遍：任何一张不合法就整批拒掉，
        不能写了一半才失败。
        """
        with self._lock:
            entry = self._tokens.get(token)
        if entry is None:
            return False
        bound_key, expires = entry
        return bound_key == key and expires >= time.time()


class LiveServer(ThreadingHTTPServer):
    daemon_threads = True
    # 默认 backlog 只有 5：页面上千张图同时请求时，新连接会被直接拒掉
    # （浏览器报 ERR_CONNECTION_REFUSED）
    request_queue_size = 128

    def handle_error(self, request, client_address) -> None:
        """把「客户端把连接关了」当正常情况，别刷一屏栈。

        HTTP/1.1 之后连接会留着复用（keep-alive），于是浏览器在关掉页面
        或空闲超时后直接断开连接，服务端读下一条请求时就会收到
        ConnectionResetError / BrokenPipeError —— **这是完全正常的**，
        不是错误。

        标准库的默认实现会打一整屏 traceback。e2e 的输出里能刷出几十行
        这种东西，真正的错误反而被埋掉了。这里只对「连接被关」这类
        静默处理，其他异常照旧报错 —— 不能为了安静把真错误一起吞掉。

        注意覆写点在**服务端**而不是请求处理器：`handle_error` 是
        `socketserver.BaseServer` 的方法，标准库在
        `BaseRequestHandler.__init__` 里捕获异常后调用
        `self.server.handle_error(...)`。
        """
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError)):
            log.debug("客户端断开连接：%s", client_address)
            return
        super().handle_error(request, client_address)

    def __init__(self, address, handler, library, assets_dir, shell, full_cache):
        super().__init__(address, handler)
        # 最近一次请求时间 + 页面关闭信号（启动器靠这两个判断网页还在不在）
        self.last_activity = time.monotonic()
        self.bye_at: float | None = None
        self.library = library
        # 用户排除的子文件夹（设置里选的，持久化在 launcher.json）。
        # switch_roots 换目录时要继续带着它，不能一换就恢复全扫。
        self.exclude_dirs = list(getattr(library, "exclude_dirs", []))
        self.assets_dir = Path(assets_dir)
        self.shell = shell
        self.full_cache = full_cache
        # 照片列表的序列化缓存（按版本号失效）
        self.photos_cache = _PhotosCache()
        self.tiles: list[dict] = []
        self.engine_options: dict = {}
        self.poll_ms = 2000
        self.session = ""
        self.tokens = TokenStore()
        self.geocoder = Geocoder()
        # 回收站属于工作目录、不属于某一组照片目录，所以 switch_roots 不动它
        # （assets_dir 就是 <workdir>/files，与 PhotoLibrary._index_file 同一套推法）
        self.trash = TrashStore(Path(assets_dir).parent)
        # 转码缓存：同一个视频的并发请求只让一个真正转码，其余等它
        self._transcode_locks: dict[str, threading.Lock] = {}
        self._transcode_guard = threading.Lock()
        # 后台任务：搬大文件这类慢活放这儿，接口立刻返回（2026-12-09）
        self._jobs: list[tuple[str, callable]] = []
        self._jobs_guard = threading.Lock()
        self._jobs_thread: threading.Thread | None = None
        # 正在跑的任务的进度：label → (done, total)
        # 前端靠它显示「正在搬运 N 张…」，用户不用对着一个不动的界面猜。
        self._job_progress: dict[str, tuple[int, int]] = {}
        # 扫描是不是「延后」的：build_server 见到大目录时会把扫描推到后面，
        # 调用方先开浏览器、再调 start_deferred_scan()。
        self.deferred_scan = False

    def start_deferred_scan(self, progress=None) -> None:
        """启动被推迟的目录扫描（照片一批批出现）。

        由调用方在**浏览器已经打开**之后调 —— 顺序很重要：
        先让用户看到页面（哪怕是空的），再慢慢加载照片，
        而不是让用户对着一个打不开的窗口干等。
        """
        if not self.deferred_scan:
            return
        self.deferred_scan = False
        self.library.start_background_refresh(progress=progress)

    def submit_job(self, label: str, func, total: int = 0) -> None:
        """把一件慢活排到后台做，接口不等它。

        删除照片时用：复制几十 MB 的照片进回收站要几百毫秒，
        以前在请求里同步做，页面上的「已删除」要等这一阵。

        total 是这次任务的总量（如要搬几张照片），配合 report_job_progress
        就能让前端显示进度。
        """
        with self._jobs_guard:
            self._jobs.append((label, func))
            if total:
                self._job_progress[label] = (0, total)
            # 队列里已经有活、且有线程在跑 → 它会接着取，不用再起一个。
            # 「取任务」和「线程退场」都在同一把锁里完成，
            # 所以这里不会看到「线程快退了但还没置空」的中间态。
            if self._jobs_thread is not None and self._jobs_thread.is_alive():
                return
            self._jobs_thread = threading.Thread(
                target=self._drain_jobs, name="photonmap-jobs", daemon=True
            )
            self._jobs_thread.start()

    def report_job_progress(self, label: str, done: int, total: int = 0) -> None:
        """报一次后台任务的进度（done 已完成，total 总数）。

        任务结束时**不用**手动清：``job_progress()`` 只返回仍在跑的任务，
        跑完的会自动从结果里消失。
        """
        with self._jobs_guard:
            self._job_progress[label] = (done, total)

    def job_progress(self) -> dict[str, tuple[int, int]]:
        """当前所有后台任务的进度（label → (done, total)）。

        已经跑完的不再出现 —— 任务结束时会把它从表里摘掉。
        """
        with self._jobs_guard:
            return dict(self._job_progress)

    def _drain_jobs(self) -> None:
        """后台任务的执行循环：取一个做一件，直到队列空了才停。

        串行执行：搬运照片要占磁盘 IO，并发反而互相拖慢。
        """
        while True:
            with self._jobs_guard:
                if not self._jobs:
                    # 置空与「没有活要干」在同一把锁里：submit_job 看到
                    # _jobs_thread is None 就一定会起新线程，任务不会卡住。
                    self._jobs_thread = None
                    self._job_progress.clear()
                    return
                label, func = self._jobs.pop(0)
            try:
                func()
            except Exception as exc:  # noqa: BLE001 —— 后台任务不能把线程带崩
                log.warning("后台任务 %s 出错：%s", label, exc)
            finally:
                with self._jobs_guard:
                    self._job_progress.pop(label, None)

    def transcode_lock(self, name: str) -> threading.Lock:
        with self._transcode_guard:
            lock = self._transcode_locks.get(name)
            if lock is None:
                lock = threading.Lock()
                self._transcode_locks[name] = lock
            return lock

    def wait_jobs(self, timeout: float = 30.0) -> bool:
        """等后台任务队列排空。**只给测试用**。

        删除照片改成后台搬运后，接口立刻返回，文件可能还在搬。
        测试要断言「文件已经不在原处」，就得先等一下。
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._jobs_guard:
                idle = not self._jobs and (
                    self._jobs_thread is None or not self._jobs_thread.is_alive()
                )
            if idle:
                return True
            time.sleep(0.02)
        return False

    def switch_roots(
        self, roots: list[Path], exclude_dirs: list[Path] | None = None
    ) -> None:
        """换一组照片目录：重建库，端口和页面都不用变。

        **扫描必须放到后台**：几千张照片的目录冷扫描要一两分钟
        （解码 EXIF、生成缩略图、算图像指纹），原来在请求线程里同步做，
        结果整个服务被占住 —— 页面上 /api/photos 与 /api/loading 全部超时，
        表现就是「设置完文件夹后一直转圈、一张照片都不显示」。

        现在立刻换库（页面马上能响应），扫描在后台跑，
        前端靠 /api/loading 的进度条看着照片一批批出现。
        """
        library = self.library
        new_library = PhotoLibrary(
            roots,
            library.assets_dir,
            coord_system=library.coord_system,
            recursive=library.recursive,
            default_location=library.default_location,
            location_table=library.location_table,
            write_exif=library.write_exif,
            backup_dir=library.backup_dir,
            place_resolver=getattr(self, "_folder_place_resolver", None),
            exclude_dirs=self.exclude_dirs if exclude_dirs is None else list(exclude_dirs),
        )
        if exclude_dirs is not None:
            self.exclude_dirs = list(exclude_dirs)
        watcher = getattr(self, "watcher", None)
        if watcher is not None:
            watcher.stop()
            watcher.join(timeout=5)
        self.library = new_library
        self.photos_cache.clear()
        if watcher is not None:
            replacement = Watcher(new_library, watcher.interval)
            replacement.start()
            self.watcher = replacement
        # 后台扫描：与启动时同一套（start_background_refresh 会分批提交，
        # 照片能陆续出现在页面上，不必等全部扫完）
        new_library.start_background_refresh()



class Watcher(threading.Thread):
    """后台定时扫描目录，照片有变动就更新库。"""

    def __init__(self, library: PhotoLibrary, interval: float):
        super().__init__(daemon=True)
        self.library = library
        self.interval = max(0.5, interval)
        self._stop = threading.Event()

    def run(self) -> None:
        while not self._stop.wait(self.interval):
            # 首次加载完成之前（延后扫描还没开始 / 后台扫描进行中）别抢跑：
            # 轮询间隔 1~2 秒，启动那十几秒里会跑一整轮同步刷新，
            # 跟后台扫描重复读几千张、还刷一轮缩略图失败日志（2026-12-18）
            if self.library is None or not getattr(self.library, "rows_ready", True):
                continue
            started = time.monotonic()
            try:
                if self.library.refresh():
                    data = self.library.rows()
                    log.info(
                        "照片目录有变化，已定位 %d 张，待确认 %d 张",
                        len(data["photos"]),
                        len(data["pending"]),
                    )
            except Exception:  # pragma: no cover - 轮询不能因单次失败而退出
                log.exception("扫描目录失败")
            finally:
                self._pause(time.monotonic() - started)

    def _pause(self, spent: float) -> None:
        """一次扫描比轮询间隔还久时先歇一下。

        上万个目录扫一次要好几秒，而轮询间隔只有 2 秒——
        不歇的话就变成不间断扫盘，白白占满一个 CPU 核。
        """
        if spent >= self.interval:
            self._stop.wait(min(spent, self.interval * 3))

    def stop(self) -> None:
        self._stop.set()


def _library_center(library) -> tuple[float, float] | None:
    """已定位照片的平均位置；给目录名地名查询当 near 偏好。

    同名地名全国有十几个（「断桥」「西湖」），near 让解析结果
    优先落在用户照片集中的区域。没有已定位照片就返回 None。
    """
    records = getattr(library, "_located_records", None) or []
    points = [
        (record.lat, record.lon)
        for record in records
        if isinstance(record.lat, float)
        and isinstance(record.lon, float)
        and math.isfinite(record.lat)
        and math.isfinite(record.lon)
    ]
    if not points:
        return None
    return (
        sum(point[0] for point in points) / len(points),
        sum(point[1] for point in points) / len(points),
    )


def build_server(
    root: Path,
    tiles: list[dict],
    workdir: Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
    coord_system: str = "wgs84",
    recursive: bool = True,
    default_location: tuple[float, float] | None = None,
    location_table: dict[str, tuple[float, float]] | None = None,
    poll_ms: int = 2000,
    api_key: str | None = None,
    baidu_ak: str | None = None,
    amap_key: str | None = None,
    amap_js_key: str | None = None,
    amap_js_code: str | None = None,
    write_exif: bool = False,
    progress=None,
    background_scan: bool = False,
    offline_tiles: bool = False,
    exclude_dirs: list[Path] | None = None,
) -> LiveServer:
    """搭好服务（不启动监听），供测试与 serve() 使用。

    background_scan=True 时**不等扫描完就建服务**：目录再大，服务也能立刻起来，
    浏览器马上能打开，照片在后台一批一批出现（页面上的活动条显示进度）。
    以前要等全部缩略图生成完才建服务 —— 几千张的目录用户只能对着
    一个打不开的窗口干等。
    """
    roots = [Path(item) for item in (root if isinstance(root, (list, tuple)) else [root])]
    if not roots:
        raise FileNotFoundError("至少要有一个照片目录")
    missing = [item for item in roots if not item.exists()]
    for item in missing:
        log.warning("照片目录不存在，跳过：%s", item)
    roots = [item for item in roots if item.exists()]
    if not roots:
        raise FileNotFoundError(f"目录不存在: {missing[0] if missing else root}")

    base = Path(workdir) if workdir else default_workdir(roots)
    assets_dir = base / "files"
    install_static_files(assets_dir)

    # 目录名地名解析（证据索引的 place_resolver）：给「云南行程」这类目录名
    # 抽出地名再查坐标。geocoder 与页面手动添加地名共用同一实例（缓存共享）；
    # near 取已定位照片的中心，同名地名就近排前。
    # CLI 与测试不传 resolver —— 它们离线跑，不该去撞外网。
    folder_geocoder = Geocoder(amap_key=amap_key)
    folder_resolver = FolderPlaceResolver(
        geocoder=folder_geocoder,
        near_provider=lambda: _library_center(server.library),
    )

    library = PhotoLibrary(
        roots,
        assets_dir,
        coord_system=coord_system,
        recursive=recursive,
        default_location=default_location,
        location_table=location_table,
        write_exif=write_exif,
        backup_dir=base / "backups",
        place_resolver=folder_resolver,
        exclude_dirs=exclude_dirs,
    )
    if not background_scan:
        library.refresh(progress=progress)

    engine_options = {
        "api_key": api_key or "",
        "ak": baidu_ak or "",
        "amap_js_key": amap_js_key or "",
        "amap_js_code": amap_js_code or "",
        # 版本号：前端要能告诉用户「你现在跑的是哪一版」。
        # 2026-12-29 用户报「导入文件夹还是看不到具体文件」，
        # 排查下来是他在用旧页面 —— 有版本号就能一眼确认，不用再猜。
        "app_version": _app_version(),
    }
    engines = _engine_list(engine_options)
    session = uuid4().hex
    shell = render_shell(
        engines, tiles, poll_ms, session, _shell_keys(engine_options),
        ai_available=_ai_available(),
    )

    server = LiveServer(
        (host, port),
        LiveHandler,
        library,
        assets_dir,
        shell,
        _FullCache(),
    )
    # 防 DNS rebinding：Host 必须是本机地址（含实际端口）
    server.bind_host = host
    server.listen_port = server.server_address[1]
    server.exposed = host not in LOOPBACK_HOSTS
    if server.exposed:
        log.warning("服务监听在 %s（非本机地址），局域网内其它设备可访问并改写定位", host)
        print(f"警告：服务监听在 {host}，不是本机地址，局域网内其它设备可以访问并改写定位", flush=True)

    server.tiles = tiles
    server.offline_tiles = offline_tiles
    server.engine_options = engine_options
    server.poll_ms = poll_ms
    server.session = session
    server.workdir = base
    from .geofiles import GeoFileRegistry

    server.geofiles = GeoFileRegistry(base)
    server.geocoder = folder_geocoder
    # switch_roots 重建库时把 resolver 也带上（token 缓存跨库复用）
    server._folder_place_resolver = folder_resolver
    if background_scan:
        # **不在这里启动扫描**：调用方拿到服务后先开浏览器，
        # 再调 library.start_background_refresh()。
        # 放在函数末尾也不行 —— 线程一启动就跟主线程抢 GIL，
        # build_server 自己还要好几秒才返回，「服务提前建好」的意义就没了。
        server.deferred_scan = True
    # AI 可用性在后台算：import anthropic 实测要 6.5 秒，不能挡着启动
    threading.Thread(
        target=_ai_available_async, name="photonmap-ai-probe", daemon=True
    ).start()
    return server


def _ai_available() -> bool:
    """AI 识别能不能用（装了库且有凭据）。

    **别在启动路径上同步 import**：``import anthropic`` 实测要 6.5 秒
    （它拖进来三千多个模块），而这个结果只影响页面上「AI 识别地名」按钮
    显不显示 —— 完全可以放到后台去算。

    所以这里走 ``ai.available()`` 的惰性路径：真正的判断交给
    ``photonmap.ai`` 内部的模块级缓存，第一次调用时才 import。
    """
    try:
        from . import ai

        # ai.available() 内部会 import anthropic —— 放到后台线程里算，
        # 不让启动等它（见 _ai_available_async）
        return _AI_AVAILABLE_CACHE["value"]
    except Exception:  # pragma: no cover - 兜底
        return False


# AI 可用性的缓存：启动时不知道，后台线程算完填进来。
# 默认 False（按钮先不显示），ready 翻转后前端才停止重试。
_AI_AVAILABLE_CACHE: dict = {"value": False, "ready": False}


def _ai_available_async() -> None:
    """在后台线程里算 AI 可用性（import anthropic 要好几秒）。"""
    try:
        from . import ai

        ok = ai.available()[0]
    except Exception:  # pragma: no cover - 兜底
        ok = False
    _AI_AVAILABLE_CACHE["value"] = ok
    _AI_AVAILABLE_CACHE["ready"] = True


# 凭据在 iframe 的 URL 里带着（页面上手填密钥的做法），请求日志里别原样记下来
_CREDENTIAL_PARAMS = ("ak", "api_key", "amap_js_key", "amap_js_code")


def _redact_secrets(text: str) -> str:
    """把请求行里的密钥参数换成 ***（别把密钥写进日志）。"""
    for name in _CREDENTIAL_PARAMS:
        pattern = r'([?&]' + re.escape(name) + r'=)[^&\s"]*'
        text = re.sub(pattern, lambda m: m.group(1) + '***', text)
    return text


def _option_names(spec: dict) -> list[str]:
    """引擎声明的凭据名。一个引擎可能要不止一样（高德官方要 key + 安全密钥）。"""
    option = spec.get("option")
    if not option:
        return []
    return [option] if isinstance(option, str) else list(option)


def _app_version() -> str:
    """当前运行的版本号。

    放在 try 里：打包成 exe 后 `photonmap.__init__` 一定能读到，
    但万一读取失败也不该让整个服务起不来 —— 返回空串即可。
    """
    try:
        from . import __version__

        return str(__version__)
    except Exception:  # pragma: no cover - 兜底，不该触发
        return ""


def _shell_keys(engine_options: dict) -> dict:
    """render_shell 用的初始密钥（与 CONFIG.keys 的键名约定一致）。"""
    return {
        "google": engine_options.get("api_key") or "",
        "baidu": engine_options.get("ak") or "",
        "amap_js_key": engine_options.get("amap_js_key") or "",
        "amap_js_code": engine_options.get("amap_js_code") or "",
    }


def _engine_list(engine_options: dict) -> list[dict]:
    """列出可用的地图引擎，缺密钥的标记为不可用。"""
    result = []
    for engine_id, spec in ENGINES.items():
        names = _option_names(spec)
        required = spec.get("required") or names
        missing = [name for name in required if not engine_options.get(name)]
        if names and not missing:
            reason = ""
        elif not names:
            reason = ""
        elif len(missing) == 1 and missing[0] == "amap_js_code":
            reason = "缺少安全密钥"
        else:
            reason = "缺少密钥"
        result.append(
            {
                "id": engine_id,
                "label": spec["label"],
                "available": not missing if names else True,
                "reason": reason,
                "option": names,
                "required": list(required),
            }
        )
    return result


def serve(
    root: Path,
    tiles: list[dict],
    workdir: Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
    coord_system: str = "wgs84",
    recursive: bool = True,
    default_location: tuple[float, float] | None = None,
    location_table: dict[str, tuple[float, float]] | None = None,
    poll_ms: int = 2000,
    api_key: str | None = None,
    baidu_ak: str | None = None,
    amap_key: str | None = None,
    amap_js_key: str | None = None,
    amap_js_code: str | None = None,
    write_exif: bool = False,
    open_browser: bool = True,
    background_scan: bool = True,
) -> None:
    """启动服务并一直运行。

    background_scan=True 时**不等扫描完就建服务**：目录再大，服务也能立刻起来，
    照片在后台一批批出现（页面上显示「已加载 N/M 张」）。
    浏览器打开之后才启动扫描 —— 顺序反了会跟主线程抢 GIL。
    """
    server = build_server(
        root,
        tiles,
        workdir=workdir,
        host=host,
        port=port,
        coord_system=coord_system,
        recursive=recursive,
        default_location=default_location,
        location_table=location_table,
        poll_ms=poll_ms,
        api_key=api_key,
        baidu_ak=baidu_ak,
        amap_key=amap_key,
        amap_js_key=amap_js_key,
        amap_js_code=amap_js_code,
        write_exif=write_exif,
        background_scan=background_scan,
    )

    watcher = Watcher(server.library, poll_ms / 1000.0)
    watcher.start()
    server.watcher = watcher

    host, port = server.server_address[:2]
    url = f"http://{host}:{port}/"
    print(f"照片地图服务已启动：{url}")
    print(f"  照片目录：{Path(root).resolve()}")
    print(f"  工作目录：{server.workdir}")
    print(f"  底图：{'、'.join(t['name'] for t in tiles) or '无'}")
    print(f"  地图引擎：{'、'.join(e['label'] for e in _engine_list(server.engine_options))}")
    if write_exif:
        print("  确认位置后会同时改写原文件的 EXIF（原文件备份在工作目录的 backups/）")
    print("按 Ctrl+C 停止")

    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()

    if background_scan:
        # **浏览器打开之后**才启动扫描（build_server 里就把线程拉起来的话，
        # 它会跟主线程抢 GIL，build_server 自己仍要等好几秒才返回）。
        # 延后 0.5 秒，与开浏览器的定时器对齐 —— 页面打开时能看到进度条。
        threading.Timer(0.5, lambda: server.start_deferred_scan()).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在停止…")
    finally:
        watcher.stop()
        server.shutdown()
        server.server_close()
