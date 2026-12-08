"""导入的地理文件（KML / KMZ / GPX / GeoJSON）的登记与内容。

从 :mod:`photonmap.live` 的 LiveHandler 拆出来（2026-12-04）。
"""

from __future__ import annotations

import base64
import binascii
import logging
from urllib.parse import parse_qs

from .common import MAX_GEO_FILE_BYTES, MAX_GEO_UPLOAD_BYTES, MAX_GEO_UPLOAD_FILES, MIME_TYPES

log = logging.getLogger("photonmap.server")


class GeofilesApi:
    """导入的地理文件（KML / KMZ / GPX / GeoJSON）的登记与内容。"""


    # -- 地理文件管理 -----------------------------------------------------

    def _geofiles_payload(self) -> dict:
        """已注册的地理文件列表（含分组），供页面启动时恢复地图。"""
        registry = self.server.geofiles
        return {
            "ok": True,
            "entries": registry.list(),
            "folders": registry.folders(),
            "trash": registry.trash_batches(),
            "trash_items": registry.trash_items(),
        }

    def _handle_geofiles(self) -> None:
        """增删、跨文件夹归类地理文件。只动配置，不碰原文件。"""
        payload = self._read_json()
        if payload is None:
            return
        if payload.get("session") != self.server.session:
            self.send_error(409, "Stale Session")
            return
        registry = self.server.geofiles
        action = str(payload.get("action") or "").strip().lower()
        if action == "add":
            paths = payload.get("paths")
            if not isinstance(paths, list):
                self.send_error(400, "Bad Request")
                return
            folder = str(payload.get("folder") or "")
            added = registry.add(paths, folder)
            self._send_json({"ok": True, "added": added, "entries": registry.list()})
            return
        if action == "remove":
            path = payload.get("path")
            if not isinstance(path, str):
                self.send_error(400, "Bad Request")
                return
            ok = registry.remove(path)
            self._send_json({"ok": ok, "entries": registry.list(),
                             "trash": registry.trash_batches(),
                             "trash_items": registry.trash_items()})
            return
        if action == "remove-folder":
            # 删整个文件夹：按侧栏目录树里的显示路径匹配，导入副本连副本
            # 一起移走，磁盘上的原文件一概不动 —— 副本先进回收站，可撤销
            folder = payload.get("folder")
            if not isinstance(folder, str):
                self.send_error(400, "Bad Request")
                return
            removed = registry.remove_folder(folder)
            self._send_json({"ok": True, "removed": removed,
                             "entries": registry.list(),
                             "trash": registry.trash_batches(),
                             "trash_items": registry.trash_items()})
            return
        if action == "undo":
            # 撤销上一次删除：条目与副本原样搬回来
            token = payload.get("token")
            if not isinstance(token, str):
                self.send_error(400, "Bad Request")
                return
            restored = registry.undo(token)
            self._send_json({"ok": restored > 0, "restored": restored,
                             "entries": registry.list(),
                             "trash": registry.trash_batches(),
                             "trash_items": registry.trash_items()})
            return
        if action == "restore":
            # 从回收站恢复某个批次：条目与副本原样搬回来
            token = payload.get("token")
            if not isinstance(token, str):
                self.send_error(400, "Bad Request")
                return
            restored = registry.undo(token)
            self._send_json({"ok": restored > 0, "restored": restored,
                             "entries": registry.list(),
                             "trash": registry.trash_batches(),
                             "trash_items": registry.trash_items()})
            return
        if action == "purge":
            # 彻底删除回收站里的某个批次（副本与记录一起没）
            token = payload.get("token")
            if not isinstance(token, str):
                self.send_error(400, "Bad Request")
                return
            registry.purge_trash(token)
            self._send_json({"ok": True,
                             "entries": registry.list(),
                             "trash": registry.trash_batches(),
                             "trash_items": registry.trash_items()})
            return
        if action == "purge-item":
            # 彻底删除回收站里的一个文件（不必为了扔掉一条而清空整批）
            token = payload.get("token")
            rel = payload.get("rel")
            if not isinstance(token, str) or not isinstance(rel, str):
                self.send_error(400, "Bad Request")
                return
            removed = registry.purge_trash_item(token, rel)
            self._send_json({"ok": True, "removed": removed,
                             "entries": registry.list(),
                             "trash": registry.trash_batches(),
                             "trash_items": registry.trash_items()})
            return
        if action == "purge-all":
            # 清空回收站
            removed = registry.purge_all_trash()
            self._send_json({"ok": True, "removed": removed,
                             "entries": registry.list(),
                             "trash": registry.trash_batches(),
                             "trash_items": registry.trash_items()})
            return
        if action == "move":
            path = payload.get("path")
            folder = payload.get("folder")
            if not isinstance(path, str) or not isinstance(folder, str):
                self.send_error(400, "Bad Request")
                return
            self._send_json({"ok": registry.move(path, folder), "entries": registry.list()})
            return
        self.send_error(400, "Bad Request")

    def _handle_geofiles_upload(self) -> None:
        """接收浏览器导入的地理文件内容，存成副本并登记。

        浏览器出于隐私不给出文件的绝对路径，导入的内容只能走这条路才谈得上
        持久化：内容送到服务端落成副本，条目进注册表，重启后自动恢复。
        """
        payload = self._read_json(max_bytes=MAX_GEO_UPLOAD_BYTES)
        if payload is None:
            return
        if payload.get("session") != self.server.session:
            self.send_error(409, "Stale Session")
            return
        files = payload.get("files")
        if not isinstance(files, list):
            self.send_error(400, "Bad Request")
            return
        registry = self.server.geofiles
        added = 0
        skipped: list[str] = []
        for item in files[:MAX_GEO_UPLOAD_FILES]:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            rel = str(item.get("rel") or name).strip()
            folder = str(item.get("folder") or "")
            raw = item.get("data")
            if not isinstance(raw, str) or not raw:
                skipped.append(name or "文件")
                continue
            try:
                data = base64.b64decode(raw, validate=True)
            except (binascii.Error, ValueError):
                skipped.append(name or "文件")
                continue
            if len(data) > MAX_GEO_FILE_BYTES:
                skipped.append(name or "文件")
                continue
            if registry.store(rel, data, folder):
                added += 1
            else:
                skipped.append(name or "文件")
        self._send_json({
            "ok": True,
            "added": added,
            "skipped": skipped,
            "entries": registry.list(),
            "folders": registry.folders(),
        })

    def _send_geofile_content(self, parsed) -> None:
        """读注册过的地理文件内容，供页面恢复地图时导入。"""
        raw = parse_qs(parsed.query).get("path", [""])[0]
        target = self.server.geofiles.content_path(raw)
        if target is None:
            self.send_error(404, "Not Found")
            return
        try:
            data = target.read_bytes()
        except OSError:
            self.send_error(404, "Not Found")
            return
        suffix = target.suffix.lower()
        mime = MIME_TYPES.get(suffix, "application/octet-stream")
        self._send_bytes(data, mime)

