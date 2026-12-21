"""定位相关：签发令牌、确认候选、批量定位、AI 猜地名、关闭服务。

从 :mod:`photonmap.live` 的 LiveHandler 拆出来（2026-12-04）。
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .. import coords
from ..locate import remove_sidecar, restore_backup, write_exif_gps
from .common import _server_dep, encode_full_image

log = logging.getLogger("photonmap.server")


# 批量 AI 识别一次最多处理多少张。
#
# 每张都要把照片发给外部模型、再走地理编码，既花钱也花时间
# （实测单张几秒）。不设上限的话，误点「整簇」碰上几百张照片
# 就会发出几百次请求 —— 用户只想要几个候选，账单却是几百张。
# 30 张大约几分钟，是可感知但可接受的量级；超了就提示分批。
MAX_AI_BATCH = 30


def recognize_one(library, geocoder, key: str) -> tuple[list[str], list[dict]]:
    """识别一张照片，返回 (模型给的地名, 已解析成坐标的地点)。

    这是单张与批量共用的核心：两条路走同一套「压缩 → 模型猜地名 →
    地理编码反查」链路，口径不会分叉。

    **不写库** —— 批量要一次性提交所有结果（见 set_ai_suggestions_batch），
    逐张写会触发 N 次全量重索引，几千张的目录会卡几分钟。
    异常由调用方决定怎么处理：单张转成 HTTP 错误，批量记成这一张失败、
    其它照常继续。
    """
    from .. import ai

    source = library.source_of(key)
    if source is None:
        raise FileNotFoundError(key)

    image = encode_full_image(source)

    context = ""
    row = next(
        (r for r in library.rows()["photos"] if r["key"] == key), None
    )
    if row and row.get("taken_at"):
        context = f"拍摄时间 {row['taken_at']}，文件名 {row['name']}"

    suggestions = ai.suggest_places(image, context=context)

    places: list[dict] = []
    for name in suggestions:
        try:
            found = geocoder.search(name, limit=1)
        except Exception as exc:  # noqa: BLE001 —— 地理编码挂了不影响地名结果
            log.warning("地名解析失败 %s: %s", name, exc)
            found = []
        if not found:
            continue
        places.append(
            {
                "name": name,
                "lat": found[0]["lat"],
                "lon": found[0]["lon"],
                "label": found[0].get("label") or name,
            }
        )
    return suggestions, places


class LocateApi:
    """定位相关：签发令牌、确认候选、批量定位、AI 猜地名、关闭服务。"""


    def _handle_locate_open(self) -> None:
        """用户打开了确认浮层 → 签发一次性令牌。

        带 group 时按簇签发：簇里每张待确认照片各一个，
        批量写入时每张照片都要有自己的令牌，不能一个令牌覆盖多张。
        """
        payload = self._read_json()
        if payload is None:
            return
        if payload.get("session") != self.server.session:
            self.send_error(409, "Stale Session")
            return

        group_id = payload.get("group")
        members = payload.get("members")
        if members or group_id:
            tokens: dict[str, str] = {}
            if group_id:
                for group in self.server.library.groups():
                    if group["id"] != group_id:
                        continue
                    for key in group["pending_members"]:
                        tokens[key] = self.server.tokens.issue(key)
                    break
                else:
                    self.send_error(404, "Not Found")
                    return
            else:
                for key in members:
                    if not isinstance(key, str):
                        continue
                    if self.server.library.source_of(key) is None:
                        continue
                    tokens[key] = self.server.tokens.issue(key)
            print(
                f"[{time.strftime('%H:%M:%S')}] 签发批量定位令牌：{len(tokens)} 张",
                flush=True,
            )
            self._send_json({"ok": True, "tokens": tokens})
            return

        key = payload.get("key")
        if not key:
            self.send_error(400, "Bad Request")
            return
        if self.server.library.source_of(key) is None:
            self.send_error(404, "Not Found")
            return
        token = self.server.tokens.issue(key)
        print(f"[{time.strftime('%H:%M:%S')}] 签发定位令牌：{key}", flush=True)
        self._send_json({"ok": True, "token": token})

    def _handle_locate(self) -> None:
        """写入用户确认过的位置。"""
        payload = self._read_json()
        if payload is None:
            return

        key = payload.get("key")
        lat = payload.get("lat")
        lon = payload.get("lon")
        if not key or lat is None or lon is None:
            self.send_error(400, "Bad Request")
            return
        # 会话标识：上一次运行留下的旧页面拿着旧标识来提交，直接拒掉
        if payload.get("session") != self.server.session:
            self.send_error(409, "Stale Session")
            return
        # 一次性令牌：浮层没打开过的页面拿不到，提交一律拒掉
        token = payload.get("token") or ""
        if not self.server.tokens.consume(token, key):
            self.send_error(409, "No Token")
            return
        try:
            lat = float(lat)
            lon = float(lon)
        except (TypeError, ValueError):
            self.send_error(400, "Bad Request")
            return
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            self.send_error(400, "Bad Request")
            return

        library = self.server.library
        source = library.source_of(key)
        if source is None:
            self.send_error(404, "Not Found")
            return

        # 页面上的地图可能是百度（BD-09），写盘前统一换算回 WGS-84
        system = payload.get("system") or "wgs84"
        if system not in coords.SYSTEMS:
            system = "wgs84"
        lat, lon = coords.convert(lat, lon, "wgs84", source=system)

        _server_dep("write_sidecar")(source, lat, lon)
        use_exif = bool(payload.get("write_exif", library.write_exif))
        if use_exif:
            write_exif_gps(source, lat, lon, backup_dir=library.backup_dir)
        if not library.apply_sidecars([source]):
            library.refresh()
        log.info("已记录位置：%s -> %.6f, %.6f", source.name, lat, lon)
        print(f"[{time.strftime('%H:%M:%S')}] 已记录位置：{source.name} -> {lat:.6f}, {lon:.6f}", flush=True)
        self._send_json({"ok": True, "key": key, "lat": lat, "lon": lon})

    def _handle_locate_batch(self) -> None:
        """批量写入位置。

        三种模式：
        - ``assign``：每张照片用它自己请求里带的坐标（按各自候选填）；
        - ``same``：整簇钉在同一个点；
        - ``shift``：整簇平移，保留组内相对位置。

        默认写旁车文件；请求带 write_exif=true（页面上勾选了「定位后直接
        写入 EXIF」）时，每张也改写原图 EXIF，会先备份。批量大时较慢。
        """
        payload = self._read_json()
        if payload is None:
            return
        if payload.get("session") != self.server.session:
            self.send_error(409, "Stale Session")
            return

        mode = payload.get("mode") or "assign"
        if mode not in ("assign", "same", "shift"):
            self.send_error(400, "Bad Request")
            return
        items = payload.get("items")
        if not isinstance(items, list) or not items:
            self.send_error(400, "Bad Request")
            return

        system = payload.get("system") or "wgs84"
        if system not in coords.SYSTEMS:
            system = "wgs84"

        # 先把每一项的令牌都验一遍：任何一张不合法就整批拒掉，
        # 不能写了一半才失败。check() 只看不销，用完再 consume()。
        seen_keys: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                self.send_error(400, "Bad Request")
                return
            key = item.get("key")
            token = item.get("token") or ""
            if not key or not self.server.tokens.check(token, key):
                self.send_error(409, "No Token")
                return
            if key in seen_keys:
                # 同一张照片出现两次：一个令牌不能写两遍
                self.send_error(400, "Bad Request")
                return
            seen_keys.add(key)

        def to_wgs(value, fallback=None) -> tuple[float, float]:
            lat, lon = float(value), float(fallback)
            return coords.convert(lat, lon, coords.WGS84, source=system)

        target = payload.get("target") or {}
        target_point = None
        shift_delta = None
        if mode in ("same", "shift"):
            try:
                target_point = to_wgs(target.get("lat"), target.get("lon"))
            except (TypeError, ValueError):
                self.send_error(400, "Bad Request")
                return
        if mode == "shift":
            anchor_key = payload.get("anchor_key")
            anchor = self.server.library.position_of(anchor_key) if anchor_key else None
            if anchor is None:
                self.send_error(400, "Bad Request")
                return
            shift_delta = (target_point[0] - anchor[0], target_point[1] - anchor[1])

        library = self.server.library
        use_exif = bool(payload.get("write_exif", library.write_exif))
        # 令牌在写盘**之前**统一作废：写失败的项也不能在 5 分钟内
        # 被拿来重复提交（一次性令牌得真的是一次性的）。
        for item in items:
            self.server.tokens.consume(item.get("token") or "", item.get("key"))

        written: list[dict] = []
        written_paths: list[Path] = []
        errors: list[dict] = []
        for item in items:
            key = item.get("key")
            try:
                if mode == "assign":
                    lat, lon = to_wgs(item.get("lat"), item.get("lon"))
                elif mode == "same":
                    lat, lon = target_point
                else:
                    current = library.position_of(key)
                    if current is None:
                        # 待确认的照片本身没有位置，用请求里带的候选位置
                        # 当作平移起点（前端会把候选位置一起发过来）
                        try:
                            current = to_wgs(item.get("lat"), item.get("lon"))
                        except (TypeError, ValueError):
                            errors.append({"key": key, "error": "这张照片还没有位置，无法平移"})
                            continue
                    lat = current[0] + shift_delta[0]
                    lon = current[1] + shift_delta[1]
                if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                    # 越界的坐标写进旁车，读的时候会被判为无效——
                    # 位置静默不生效，旁车还留在目录里，不如当场拒掉
                    errors.append({"key": key, "error": "坐标超出范围"})
                    continue
                source = library.source_of(key)
                if source is None:
                    errors.append({"key": key, "error": "找不到这张照片"})
                    continue
                _server_dep("write_sidecar")(source, lat, lon)
                if use_exif:
                    write_exif_gps(source, lat, lon, backup_dir=library.backup_dir)
                written_paths.append(source)
                written.append({"key": key, "lat": round(lat, 7), "lon": round(lon, 7)})
            except (TypeError, ValueError) as exc:
                errors.append({"key": key, "error": str(exc)})
            except OSError as exc:
                # 一张写盘失败（文件被同步软件占住等）不该把整批打断：
                # 已成功的要如实报出来，失败的进 errors。
                errors.append({"key": key, "error": f"写盘失败：{exc}"})

        if written_paths and not library.apply_sidecars(written_paths):
            library.refresh()
        print(
            f"[{time.strftime('%H:%M:%S')}] 批量写入位置：{len(written)} 张（{mode}）",
            flush=True,
        )
        self._send_json({"ok": True, "written": written, "errors": errors})

    def _handle_locate_clear(self) -> None:
        """清除人工标定的位置。

        删掉旁车文件，照片就退回相机 GPS（没有 GPS 的退回待确认）。
        若服务是以 --write-exif 启动的，EXIF 里也可能被改写过坐标，
        这时要从备份把原文件还原回来，否则人工坐标还赖在 EXIF 里。
        """
        payload = self._read_json()
        if payload is None:
            return
        if payload.get("session") != self.server.session:
            self.send_error(409, "Stale Session")
            return
        key = payload.get("key")
        token = payload.get("token") or ""
        if not key or not self.server.tokens.consume(token, key):
            self.send_error(409, "No Token")
            return

        library = self.server.library
        source = library.source_of(key)
        if source is None:
            self.send_error(404, "Not Found")
            return

        restored = False
        use_exif = bool(payload.get("write_exif", library.write_exif))
        if use_exif:
            restored = restore_backup(source, library.backup_dir)
        removed = remove_sidecar(source)
        if not library.apply_sidecars([source]):
            library.refresh()
        print(f"[{time.strftime('%H:%M:%S')}] 已清除位置：{source.name}", flush=True)
        self._send_json(
            {
                "ok": True,
                "key": key,
                "sidecar_removed": removed,
                "exif_restored": restored,
            }
        )

    def _handle_ai_locate(self) -> None:
        """用视觉模型给一张照片猜地名。

        模型只出地名，坐标由地理编码反查——
        模型给的坐标一定是编的，不能直接写进旁车文件。

        地名解析成坐标后写进库的「AI 建议」，于是这张照片会多出
        ``kind="ai_name"`` 的候选，和其它证据的候选一起排序、近点合并。
        前端拿到的是**坐标**，落点不用再搜一次。
        """
        payload = self._read_json()
        if payload is None:
            return
        if payload.get("session") != self.server.session:
            self.send_error(409, "Stale Session")
            return
        key = payload.get("key")
        if not key:
            self.send_error(400, "Bad Request")
            return
        source = self.server.library.source_of(key)
        if source is None:
            self.send_error(404, "Not Found")
            return

        from .. import ai

        ok, reason = ai.available()
        if not ok:
            self.send_error(501, reason.encode("latin-1", "replace")[:200])
            return

        try:
            suggestions, places = recognize_one(self.server.library, self.server.geocoder, key)
        except Exception as exc:
            log.warning("AI 识别失败: %s", exc)
            self.send_error(502, f"AI request failed: {exc}".encode("latin-1", "replace")[:200])
            return

        # 写进库：下一次建行时这些地名会作为候选出现
        if places:
            self.server.library.set_ai_suggestions(
                key, [(p["lat"], p["lon"], p["name"]) for p in places]
            )

        print(
            f"[{time.strftime('%H:%M:%S')}] AI 识别：{source.name} → {suggestions}",
            flush=True,
        )
        self._send_json(
            {
                "ok": True,
                "key": key,
                "suggestions": suggestions,
                "places": places,
            }
        )

    def _handle_ai_locate_batch(self) -> None:
        """批量 AI 识别：一次给多张照片猜地名。

        与单张端点（/api/ai/locate）是**并存**的两条路，单张的行为完全不变。
        这里只为「一次处理一批」而存在，主要差别：
        - 串行处理，不打并发 —— 外部模型有速率限制，并发只会一起失败；
        - 一张失败不拖垮整批，失败原因逐个记下来返回；
        - 全部识别完**一次性**写库，只重建一次索引（逐张写会卡几分钟）。

        没有做成一个后台任务：识别要花几分钟，但用户需要看到「哪张成功、
        哪张失败」，同步返回一份逐张结果最直接；前端在等待期间显示进度提示。
        """
        from .. import ai

        payload = self._read_json()
        if payload is None:
            return
        if payload.get("session") != self.server.session:
            self.send_error(409, "Stale Session")
            return

        raw_keys = payload.get("keys")
        if not isinstance(raw_keys, list) or not raw_keys:
            self.send_error(400, "Bad Request")
            return
        # 去重且只留字符串，防止同一个 key 被识别多次（白花钱）
        keys: list[str] = []
        for item in raw_keys:
            if isinstance(item, str) and item and item not in keys:
                keys.append(item)
        if not keys:
            self.send_error(400, "Bad Request")
            return
        if len(keys) > MAX_AI_BATCH:
            self._send_error_json(
                400, f"一次最多识别 {MAX_AI_BATCH} 张，请分批操作"
            )
            return

        ok, reason = ai.available()
        if not ok:
            self.send_error(501, reason.encode("latin-1", "replace")[:200])
            return

        library = self.server.library
        # 只认当前库里的照片，且不认已定位的（已定位的不需要猜地名）
        pending_keys = {row["key"] for row in library.rows()["pending"]}
        recognized: dict[str, list[tuple[float, float, str]]] = {}
        results: list[dict] = []
        succeeded = 0
        failed = 0

        for key in keys:
            if key not in pending_keys:
                results.append({"key": key, "ok": False, "error": "照片不存在或已定位"})
                failed += 1
                continue
            source = library.source_of(key)
            name = source.name if source is not None else key
            try:
                suggestions, places = recognize_one(library, self.server.geocoder, key)
            except Exception as exc:  # noqa: BLE001 —— 一张失败不能拖垮整批
                log.warning("批量 AI 识别失败 %s: %s", key, exc)
                results.append({"key": key, "name": name, "ok": False, "error": str(exc)[:120]})
                failed += 1
                continue
            if places:
                recognized[key] = [(p["lat"], p["lon"], p["name"]) for p in places]
                succeeded += 1
            else:
                failed += 1
            results.append({
                "key": key,
                "name": name,
                "ok": bool(places),
                "suggestions": suggestions,
                "places": places,
                "error": "" if places else "没认出地点线索，或地名解析不到坐标",
            })
            print(
                f"[{time.strftime('%H:%M:%S')}] 批量 AI：{name} → {suggestions}",
                flush=True,
            )

        # 一次性写库：N 张只重建一次索引
        changed = library.set_ai_suggestions_batch(recognized)
        self._send_json({
            "ok": True,
            "total": len(keys),
            "succeeded": succeeded,
            "failed": failed,
            "changed": changed,
            "results": results,
        })

    def _handle_bye(self) -> None:
        """页面关了（sendBeacon）：给启动器一个关停信号。

        先等几秒看看有没有新请求（刷新页面会重新连上），
        没等到就由启动器把服务停掉。

        要带页面里的 session 当 CSRF 令牌：否则别的站点随手 POST 一下
        就能把本地服务关掉（一种廉价的拒绝服务）。
        """
        session = parse_qs(urlparse(self.path).query).get("session", [""])[0]
        if session != self.server.session:
            # 请求体读掉：HTTP/1.1 下连接会留给下一个请求用，
            # 不读干净的话下一个请求会从 body 中间开始解析。
            # sendBeacon 现在发的是空 body，但别指望它一直如此。
            self._discard_request_body()
            self.send_error(403, "Forbidden")
            return
        self.server.bye_at = time.monotonic()
        self._discard_request_body()
        self.send_response(204)
        self.end_headers()

