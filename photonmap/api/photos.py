"""照片列表、文件夹浏览、缩略图、导入与照片删除。

从 :mod:`photonmap.live` 的 LiveHandler 拆出来（2026-12-04）。
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import time
from pathlib import Path
from urllib.parse import parse_qs

from .. import coords
from ..credentials import CREDENTIAL_KEYS, save_credentials
from ..fsutil import replace_with_retry
from ..importer import import_photo, resolve_subfolder
from ..library import asset_key
from ..locate import write_exif_gps
from ..trash import trash_name
from .common import _server_dep

log = logging.getLogger("photonmap.server")


def _settings_path() -> Path:
    """与 launcher._config_path() 同一路径。

    这里不 import launcher：它顶层依赖 tkinter，服务端（含 CI 的无界面环境）
    不该为了写一个 JSON 配置而拉进 GUI 依赖。
    """
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "photonmap" / "launcher.json"


def _save_folder_settings(roots, excludes) -> None:
    """保存照片目录与排除的子文件夹（保留 launcher.json 其它字段）。"""
    try:
        path = _settings_path()
        try:
            old = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            old = {}
        payload = dict(old) if isinstance(old, dict) else {}
        payload["folders"] = [str(Path(item)) for item in roots]
        payload["exclude_dirs"] = [str(Path(item)) for item in excludes]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


class PhotosApi:
    """照片列表、文件夹浏览、缩略图、导入与照片删除。"""


    def _photos_body(self, parsed) -> bytes:
        """照片列表的 JSON 字节；数据没变就复用上一次序列化好的那份。

        坐标基准随查询参数变化（百度是 BD-09）。
        """
        system = parse_qs(parsed.query).get("system", [None])[0]
        if system and system not in coords.SYSTEMS:
            system = None
        version, token, data = self.server.library.rows_snapshot(system)
        key = system or self.server.library.coord_system
        cached = self.server.photos_cache.get(key, token)
        if cached is not None:
            return cached
        body = json.dumps(
            {
                "version": version,
                "session": self.server.session,
                # 实际使用的坐标基准，前端据此判断响应是不是过期的
                "system": key,
                "photos": data["photos"],
                "pending": data["pending"],
            },
            ensure_ascii=False,
        ).encode("utf-8")
        self.server.photos_cache.put(key, token, body)
        return body

    def _photos_delta(self) -> None:
        """增量拉取：只回「变了的」和「没了的」。

        前端每两秒轮询一次，几千张照片的全量 JSON 有好几 MB，
        内容没变也要来回传一遍 —— 一轮就是几 MB 的来回。

        客户端把自己已有的 ``{key: 摘要}`` 传上来，服务端只回差异：
        - ``changed``：新增的、内容变了的行
        - ``removed``：客户端有、现在没了的 key

        请求体里没有 ``known`` 时按全量返回（首次加载走这条）。
        """
        payload = self._read_json(max_bytes=8 * 1024**2)
        if payload is None:
            return

        system = payload.get("system")
        if system and system not in coords.SYSTEMS:
            system = None

        known_raw = payload.get("known")
        known: dict[str, str] | None = None
        if isinstance(known_raw, dict):
            known = {str(k): str(v) for k, v in known_raw.items()}

        # 可选短路（2026-12-21）：客户端带上上次的数据代号，内容没变就只回
        # 一个极小的响应，连 {key: 摘要} 都不用来回传。
        # 只在「没带 known、带了合法 if_token」时生效 —— 老协议一字未动。
        # _rows_token 在行内容任何变化时加一，所以 token 相同必然意味着
        # 所有行摘要相同，不需要再逐行算一遍。
        if_token = payload.get("if_token")
        if known is None and isinstance(if_token, int) and not isinstance(if_token, bool):
            version, token = self.server.library.rows_stamp()
            system_out = system or self.server.library.coord_system
            self._send_json(
                {
                    "unchanged": if_token == token,
                    "token_mismatch": if_token != token,
                    "version": version,
                    "token": token,
                    "session": self.server.session,
                    "system": system_out,
                }
            )
            return

        version, token, delta = self.server.library.rows_delta(system, known)
        body = {
            "version": version,
            "token": token,
            "session": self.server.session,
            "system": system or self.server.library.coord_system,
            "changed": delta["changed"],
            "removed": delta["removed"],
            # 每行的内容摘要：客户端存下来，下次当 known 传回来。
            # 摘要算法只在服务端一处，客户端不必重复实现（两边不一致会一直判「有变化」）。
            "digests": delta["digests"],
        }
        # 全量时把完整列表也带上（客户端第一次没有 known）
        if "photos" in delta:
            body["photos"] = delta["photos"]
            body["pending"] = delta["pending"]
        self._send_json(body)

    def _groups_payload(self, parsed) -> dict:
        """时间簇列表；推断出的坐标按请求的基准返回。"""
        system = parse_qs(parsed.query).get("system", [None])[0]
        if system and system not in coords.SYSTEMS:
            system = None
        return {
            "version": self.server.library.version,
            "groups": self.server.library.groups(system),
        }

    def _folders_payload(self) -> dict:
        """当前正在看的照片目录列表，以及用户排除的子文件夹。

        `excludes` 是纯加法字段：老前端忽略它，行为完全不变。
        """
        payload = {
            "ok": True,
            "roots": [str(item) for item in self.server.library.roots],
        }
        # 没有排除项时保持与既有接口逐字段一致（行为基线零差异）；
        # 有排除项时才输出这个加法字段，前端用 data.excludes || [] 兼容。
        if self.server.exclude_dirs:
            payload["excludes"] = [str(item) for item in self.server.exclude_dirs]
        return payload

    def _loading_payload(self) -> dict:
        """后台加载进度。

        ``{"active": 还在加载吗, "done": 已加载, "total": 总数, "elapsed": 已用秒数}``

        启动时照片目录可能很大（几千张要生成缩略图）。以前要**全部生成完**
        服务才能起来，浏览器打不开，用户只能干等。现在后台加载，
        页面靠这个显示「已加载 N/M 张，可以先看地图」。

        elapsed 是「已经过了多少秒」—— 前端拿它算剩余时间。
        刻意不给 started（服务端 time.monotonic 基准，与浏览器时钟不同源，
        前端没法直接相减）。
        """
        state = self.server.library.loading_state()
        return {
            "ok": True,
            "active": bool(state.get("active")),
            "done": int(state.get("done") or 0),
            "total": int(state.get("total") or 0),
            "elapsed": state.get("elapsed"),
            "finished": bool(state.get("finished")),
            "started": bool(state.get("started")),
        }

    def _browse_payload(self, payload: dict) -> dict:
        """列目录；带 files=true 时一并列地理文件，给「添加地理文件」用。"""
        raw = str(payload.get("path") or "").strip()
        with_files = payload.get("files") is True
        if not raw:
            if os.name == "nt":
                drives = []
                for letter in "CDEFGHIJKLMNOPQRSTUVWXYZAB":
                    candidate = Path(f"{letter}:\\")
                    if candidate.exists():
                        drives.append({"name": f"{letter}:", "path": str(candidate)})
                return {"ok": True, "path": "", "parent": None, "dirs": drives}
            raw = str(Path.home())
        target = Path(raw)
        if os.name == "nt":
            text = str(target).replace("/", "\\")
            # UNC（\server\share）和设备路径（\.\ / \?\）会触发网络/底层访问，
            # 目录浏览用不到，直接拒掉，免得被拿来探测内网共享
            if text.startswith("\\\\") or text.startswith("\\.\\"):
                return {"ok": False, "error": "不支持网络路径"}
        if not target.is_dir():
            return {"ok": False, "error": "目录不存在"}
        dirs = []
        files = []
        try:
            with os.scandir(target) as entries:
                # 边扫边收，够 500 个就停：不要先把整目录（可能几十万项）排序再截断
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            dirs.append({"name": entry.name, "path": entry.path})
                        elif with_files and entry.is_file(follow_symlinks=False):
                            from ..geofiles import is_geo_file

                            if is_geo_file(Path(entry.path)):
                                files.append({"name": entry.name, "path": entry.path})
                    except OSError:
                        continue
                    if len(dirs) >= 500 or len(files) >= 500:
                        break
        except OSError as exc:
            return {"ok": False, "error": f"无法读取：{exc}"}
        dirs.sort(key=lambda item: item["name"].lower())
        files.sort(key=lambda item: item["name"].lower())
        if target.parent != target:
            parent: str | None = str(target.parent)
        elif os.name == "nt":
            # 盘符根（C:\）的上一层是「磁盘列表」，**不是**「没有上一层」。
            # 以前这里给 None，前端就把「↑」禁用了，用户卡在 C 盘根上，
            # 永远回不到磁盘列表那层 —— 于是 D 盘根本不出现（反馈：只能选 C 盘）。
            parent = ""
        else:
            # POSIX 的 / 上一层给 home（空路径在非 Windows 上就是 home）
            parent = str(Path.home())
        result = {"ok": True, "path": str(target), "parent": parent, "dirs": dirs}
        if with_files:
            result["files"] = files
        return result

    def _handle_browse(self) -> None:
        """列目录。要带 session：目录列表不该被任意页面拿到。"""
        payload = self._read_json()
        if payload is None:
            return
        if payload.get("session") != self.server.session:
            self.send_error(409, "Stale Session")
            return
        self._send_json(self._browse_payload(payload))

    def _handle_folders(self) -> None:
        """换一组照片目录（设置里的文件夹管理）。"""
        payload = self._read_json()
        if payload is None:
            return
        if payload.get("session") != self.server.session:
            self.send_error(409, "Stale Session")
            return
        items = payload.get("folders")
        if not isinstance(items, list) or not items:
            self.send_error(400, "Bad Request")
            return
        roots = []
        for item in items:
            if not isinstance(item, str) or not item.strip():
                self.send_error(400, "Bad Request")
                return
            path = Path(item.strip())
            if not path.is_dir():
                self.send_error(400, "Bad Request")
                return
            if path not in roots:
                roots.append(path)
        if not roots:
            self.send_error(400, "Bad Request")
            return

        # 排除的子文件夹：可选、默认空（老前端不传，行为完全不变）。
        # 安全约束：必须是某个 root 的**严格子目录**且真实存在 ——
        # 不接受 root 自身（那等于没选这个文件夹），也不接受任意外部路径。
        raw_excludes = payload.get("excludes", [])
        if raw_excludes is None:
            raw_excludes = []
        if not isinstance(raw_excludes, list):
            self.send_error(400, "Bad Request")
            return
        excludes: list[Path] = []
        for item in raw_excludes:
            if not isinstance(item, str) or not item.strip():
                self.send_error(400, "Bad Request")
                return
            exclude = Path(item.strip())
            if not exclude.is_dir() or not any(
                exclude != root and exclude.is_relative_to(root) for root in roots
            ):
                self.send_error(400, "Bad Request")
                return
            if exclude not in excludes:
                excludes.append(exclude)

        self.server.switch_roots(roots, excludes)
        _save_folder_settings(roots, excludes)
        print(
            f"[{time.strftime('%H:%M:%S')}] 更换照片目录：{'、'.join(str(r) for r in roots)}"
            + (f"；排除子文件夹：{'、'.join(str(e) for e in excludes)}" if excludes else ""),
            flush=True,
        )
        self._send_json({
            "ok": True,
            "roots": [str(item) for item in roots],
            "excludes": [str(item) for item in excludes],
        })

    def _handle_credentials(self) -> None:
        """保存地图引擎密钥到 launcher.json，并更新当前服务的默认密钥。

        以前「保存并应用」只写 localStorage：清缓存或换 WebView2 profile 就丢。
        这里把密钥写进服务端配置文件（重启/覆盖升级后仍在），同时更新内存中的
        engine_options 与 shell（重新加载页面也不必重启服务就带上新密钥）。
        """
        payload = self._read_json(max_bytes=64 * 1024)
        if payload is None:
            return
        if payload.get("session") != self.server.session:
            self.send_error(409, "Stale Session")
            return
        raw = payload.get("credentials")
        if not isinstance(raw, dict):
            self._send_error_json(400, "缺少 credentials 对象")
            return
        updates = {}
        for name in CREDENTIAL_KEYS:
            if name not in raw:
                continue
            value = raw[name]
            if not isinstance(value, str) or len(value) > 512:
                self._send_error_json(400, f"凭据 {name} 格式不对")
                return
            updates[name] = value
        if not updates:
            self._send_error_json(400, "没有要保存的凭据")
            return
        try:
            saved = save_credentials(updates)
        except (OSError, ValueError):
            log.exception("保存地图凭据失败")
            self._send_error_json(500, "写入本机配置文件失败")
            return

        engine_options = dict(self.server.engine_options)
        for name in updates:
            engine_options[name] = saved.get(name, "")
        self.server.engine_options = engine_options
        from ..live import _ai_available, _engine_list, _shell_keys, render_shell

        self.server.shell = render_shell(
            _engine_list(engine_options),
            self.server.tiles,
            self.server.poll_ms,
            self.server.session,
            _shell_keys(engine_options),
            ai_available=_ai_available(),
        )
        # 响应里只回已保存的键名，不回密钥原文
        self._send_json({"ok": True, "keys": sorted(saved.keys())})

    def _handle_thumb(self) -> None:
        """前端截取视频首帧后上传，缓存成缩略图与标记图。

        只接受视频 key：这是给「Pillow 解不了视频帧」兜底的通路，
        照片走服务端正常的缩略图生成，不该经由这里。
        """
        payload = self._read_json(max_bytes=4 * 1024 * 1024)
        if payload is None:
            return
        if payload.get("session") != self.server.session:
            self.send_error(409, "Stale Session")
            return
        key = payload.get("key")
        if not isinstance(key, str) or not key:
            self.send_error(400, "Bad Request")
            return
        # 纵深防御：key 本应来自服务端生成的 asset_key（record_for 也会拦不存在
        # 的 key），但这里再确认它是单段文件名，杜绝把路径拼进 thumbs 目录
        if key in {".", ".."} or Path(key).name != key:
            self.send_error(400, "Bad Request")
            return

        library = self.server.library
        record = library.record_for(key)
        if record is None or record.kind != "video":
            self.send_error(400, "Not a video")
            return

        try:
            data = base64.b64decode(str(payload.get("data") or ""), validate=False)
        except (binascii.Error, ValueError):
            self.send_error(400, "Bad Request")
            return
        if not data.startswith(b"\xff\xd8\xff"):
            self.send_error(400, "Not a JPEG")
            return
        if len(data) > 2 * 1024 * 1024:
            self.send_error(413, "Payload Too Large")
            return

        thumbs = library.assets_dir / "thumbs"
        markers = library.assets_dir / "markers"
        thumbs.mkdir(parents=True, exist_ok=True)
        markers.mkdir(parents=True, exist_ok=True)
        thumb_path = thumbs / f"{key}.jpg"
        marker_path = markers / f"{key}.jpg"
        part = thumbs / f"{key}.part"
        part.write_bytes(data)
        replace_with_retry(part, thumb_path)
        _server_dep("make_square_thumbnail")(thumb_path, marker_path)
        library.set_video_thumb(key, thumb_path, marker_path)
        self._send_json(
            {
                "ok": True,
                "thumb": library._asset_url(thumb_path),
                "marker": library._asset_url(marker_path),
            }
        )

    def _handle_import(self) -> None:
        """把用户上传的图片落进照片目录，并按需写上坐标。

        坐标走的是与 /api/locate 完全相同的一套（旁车文件 + 可选 EXIF 改写与备份），
        所以导入的照片和用户手工定位过的照片在库里没有任何区别。

        不要一次性令牌：令牌是为「绑定某张照片、证明浮层打开过」而设的，
        导入时照片还不存在。防护级别与 /api/folders（能换掉整个照片目录）、
        /api/browse（能列任意目录）一致——靠 session，而 session 不是 cookie，
        跨站页面拿不到它。
        """
        # Content-Length 预检：base64 让体积涨 37%，再留出 JSON 其它字段的余量。
        # 超限直接 413，不读 body——几十 MB 白读一遍再拒掉太浪费。
        payload = self._read_json(max_bytes=int(_server_dep("MAX_IMPORT_BYTES") * 1.4) + 4096)
        if payload is None:
            return
        if payload.get("session") != self.server.session:
            self.send_error(409, "Stale Session")
            return

        library = self.server.library
        root = self._resolve_import_root(payload.get("root"))
        if root is None:
            self._send_error_json(403, "目标文件夹不在正在看的照片目录里")
            return
        try:
            folder = resolve_subfolder(root, str(payload.get("sub") or ""))
        except ValueError as exc:
            self._send_error_json(403, str(exc))
            return

        try:
            position = self._import_position(payload)
        except ValueError as exc:
            self._send_error_json(400, str(exc))
            return

        try:
            data = base64.b64decode(str(payload.get("data") or ""), validate=False)
        except (binascii.Error, ValueError):
            self._send_error_json(400, "文件内容不是合法的 base64")
            return

        # 坐标先校验再落盘：省得文件写进去了才发现坐标是坏的
        try:
            target = import_photo(data, str(payload.get("name") or ""), folder)
        except ValueError as exc:
            self._send_error_json(400, str(exc))
            return
        except OSError as exc:
            log.exception("导入失败：%s", exc)
            self._send_error_json(500, f"写入失败：{exc}")
            return

        if position is not None:
            lat, lon = position
            _server_dep("write_sidecar")(target, lat, lon, source="import")
            if library.write_exif:
                write_exif_gps(target, lat, lon, backup_dir=library.backup_dir)
        else:
            lat = lon = None

        # 新文件不在 _entries 里，apply_sidecars() 对它返回 0，只能整目录 refresh；
        # index.json 缓存让未变化的照片直接复用记录，只有新文件走 EXIF + 缩略图。
        library.refresh()
        key = asset_key(target)
        print(f"[{time.strftime('%H:%M:%S')}] 已导入：{target}", flush=True)
        self._send_json(
            {
                "ok": True,
                "key": key,
                "name": target.name,
                "path": str(target),
                "lat": round(lat, 7) if lat is not None else None,
                "lon": round(lon, 7) if lon is not None else None,
            }
        )

    def _resolve_import_root(self, raw) -> Path | None:
        """把请求里的 root 映射到 library.roots 里的某一个；映射不上返回 None。

        绝不直接使用请求给的路径——那等于让页面指定往哪写文件。
        先按字符串精确比对（前端就是从 GET /api/folders 拿的这个串），
        再退回 resolve() 比对，容忍大小写 / 分隔符 / 8.3 短名的差异。
        """
        text = str(raw or "").strip()
        if not text:
            return None
        roots = self.server.library.roots
        for item in roots:
            if str(item) == text:
                return item
        try:
            wanted = Path(text).resolve()
        except OSError:
            return None
        for item in roots:
            try:
                if item.resolve() == wanted:
                    return item
            except OSError:
                continue
        return None

    @staticmethod
    def _import_position(payload: dict) -> tuple[float, float] | None:
        """从请求里取出坐标并折回 WGS-84。

        lat/lon 都缺 → None（只落文件，照片进「待确认」）；
        给了但不合法 → 抛 ValueError，由调用方转成 400。
        """
        raw_lat = payload.get("lat")
        raw_lon = payload.get("lon")
        if raw_lat is None and raw_lon is None:
            return None
        try:
            lat = float(raw_lat)
            lon = float(raw_lon)
        except (TypeError, ValueError):
            raise ValueError("坐标格式不对") from None
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError("坐标超出范围")
        system = payload.get("system") or coords.WGS84
        if system not in coords.SYSTEMS:
            system = coords.WGS84
        return coords.convert(lat, lon, coords.WGS84, source=system)

    def _handle_photos_trash(self) -> None:
        """把照片移到回收站（可撤销，不是真删）。

        令牌语义与 /api/locate/batch 完全一致：先把所有令牌验一遍，
        任何一张不合法就整批 409、一张都不动——不能删了一半才失败。

        **立即返回，搬运在后台做**（2026-12-09）。以前这里要等两件事做完：
        ``trash.move()`` 复制文件（几十 MB 照片要几百毫秒）+ ``library.refresh()``
        重扫整个目录（几千张好几秒）。用户看到的就是「按了删除，界面半天没反应」。
        现在改成：

        1. 令牌全部验过；
        2. 索引里**定点摘掉**这几张（``library.remove_keys``，毫秒级），
           版本号加一 —— 前端下一轮轮询（2 秒内）立刻看到照片消失；
        3. 立刻回响应；
        4. 后台线程再把文件搬进回收站。搬失败了就把索引里的条目**放回去**
           并报错，免得界面上的「已删除」与磁盘上的实际状态对不上。
        """
        payload = self._read_json()
        if payload is None:
            return
        if payload.get("session") != self.server.session:
            self.send_error(409, "Stale Session")
            return
        raw_items = payload.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            self.send_error(400, "Bad Request")
            return
        wanted: list[tuple[str, str]] = []
        for item in raw_items:
            if not isinstance(item, dict):
                self.send_error(400, "Bad Request")
                return
            key = item.get("key")
            if not isinstance(key, str) or not key:
                self.send_error(400, "Bad Request")
                return
            wanted.append((key, str(item.get("token") or "")))

        for key, token in wanted:
            if not self.server.tokens.check(token, key):
                self.send_error(409, "No Token")
                return

        library = self.server.library
        trash = self.server.trash

        # 令牌作废 + 摘掉索引：这两步都是内存操作，毫秒级
        accepted: list[str] = []
        for key, token in wanted:
            # check 已经全过了，这里 consume 只为作废；重复的 key 会在这一步被挡下
            if not self.server.tokens.consume(token, key):
                continue
            accepted.append(key)

        # 先看哪些照片真的在库里
        sources: dict[str, Path] = {}
        errors: list[dict] = []
        for key in accepted:
            source = library.source_of(key)
            if source is None:
                errors.append({"key": key, "error": "照片已不在库里"})
                continue
            # 文件已经被资源管理器删掉了：现在就报出来，别等到后台搬运失败
            # 才撤回 —— 那样用户会先看到「已删除」，过一会儿又冒出来。
            if not source.is_file():
                errors.append({"key": key, "error": "照片已不在库里"})
                continue
            sources[key] = source

        if not sources:
            self._send_json({"ok": True, "moved": [], "errors": errors})
            return

        # 索引里先摘掉：界面立刻不再显示这些照片。
        # 连同「文件已经不在了」的那几张一起摘 —— 它们在索引里本来就是脏数据，
        # 留着会让列表里出现打不开的照片。
        stale_keys = [item["key"] for item in errors]
        removed_records = library.remove_keys(list(sources.keys()) + stale_keys)

        # 时间戳提前算好：f-string 里直接写 time.strftime('%H:%M:%S') 容易和
        # 相邻的隐式拼接搅在一起（少个逗号，报的却是 f-string 的错，很难查）。
        stamp = time.strftime("%H:%M:%S")

        # 文件搬运放后台：复制几十 MB 的照片要几百毫秒，接口不等它，界面先给反馈。
        def _move_in_background() -> None:
            failed: list[str] = []
            done: list[str] = []
            total = len(sources)
            moved = 0
            for key, source in sources.items():
                try:
                    trash.move(source, key)
                    done.append(key)
                except OSError as exc:
                    log.warning("移到回收站失败：%s（%s）", source.name, exc)
                    failed.append(key)
                moved += 1
                # 报进度：前端显示「正在搬运 N/M…」，用户不用对着不动的东西猜
                self.server.report_job_progress("移到回收站", moved, total)
            # 文件真被搬走了：清掉缩略图缓存与 stamp。
            # 不清的话下一次 refresh() 会发现目录变了就全量重扫，
            # 还把这几张的缩略图重新生成一遍 —— 删除省下的时间全赔回去。
            if done:
                library.forget_keys(done)
            # 搬运失败的把索引精确放回去：界面上的「已删除」必须与磁盘一致
            if failed:
                wanted_set = set(failed)
                back = [
                    record for record in removed_records
                    if asset_key(record.path) in wanted_set
                ]
                library.restore_records(back)
                print(
                    "[%s] 移到回收站失败 %d 张，已撤回" % (stamp, len(failed)),
                    flush=True,
                )

        self.server.submit_job("移到回收站", _move_in_background, total=len(sources))

        print(
            "[%s] 已移到回收站：%d 张（后台搬运中）" % (stamp, len(sources)),
            flush=True,
        )
        # id 是路径哈希算出来的（trash_name），不依赖搬运是否完成 ——
        # 所以响应里照样能给出 id，API 契约不变。
        moved = [
            {"key": key, "id": trash_name(source), "name": source.name}
            for key, source in sources.items()
        ]
        self._send_json({"ok": True, "moved": moved, "errors": errors})

