"""导出文件位置设置与导出文件落盘 / 定位（/api/export/*）。"""

from __future__ import annotations

from pathlib import Path

from ..export_settings import (
    MAX_CONTENT_BYTES,
    load_export_prefs,
    reveal_export_file,
    save_export_prefs,
    write_export_file,
)


class ExportsApi:
    """桌面导出位置与保存接口；全部写操作校验 session。"""

    def _record_export_dir(self, path: Path) -> None:
        """记下服务端确实写过的目录。

        「打开所在文件夹」只允许打开**服务端自己落过盘**的位置：
        全局导出目录，或用户为本次导出临时选定的那个目录。
        这样既不必放宽成「客户端传任意目录」，也不会因为文件不在全局目录里
        就打不开（右键导出让用户现选文件夹的情形）。
        """
        try:
            dirs = getattr(self.server, "export_dirs", None)
            if dirs is None:
                dirs = set()
                setattr(self.server, "export_dirs", dirs)
            dirs.add(str(Path(path).resolve()))
        except (OSError, ValueError):
            pass

    def _export_settings_payload(self) -> dict:
        return {
            "ok": True,
            **load_export_prefs(),
            "desktop": bool(getattr(self.server, "desktop_mode", False)),
        }

    def _handle_export_settings(self) -> None:
        payload = self._read_json(max_bytes=64 * 1024)
        if payload is None:
            return
        if payload.get("session") != self.server.session:
            self.send_error(409, "Stale Session")
            return
        has_dir = "export_dir" in payload
        has_ask = "ask_each_time" in payload
        if not has_dir and not has_ask:
            self._send_error_json(400, "没有要保存的导出设置")
            return
        if has_dir and not isinstance(payload["export_dir"], str):
            self._send_error_json(400, "导出目录格式不对")
            return
        if has_ask and not isinstance(payload["ask_each_time"], bool):
            self._send_error_json(400, "每次询问开关必须是布尔值")
            return
        try:
            save_export_prefs(
                export_dir=payload["export_dir"] if has_dir else None,
                ask_each_time=payload["ask_each_time"] if has_ask else None,
            )
        except (OSError, ValueError) as exc:
            self._send_error_json(400, f"导出位置保存失败：{exc}")
            return
        self._send_json(self._export_settings_payload())

    def _handle_export_save(self) -> None:
        payload = self._read_json(max_bytes=MAX_CONTENT_BYTES + 2 * 1024 * 1024)
        if payload is None:
            return
        if payload.get("session") != self.server.session:
            self.send_error(409, "Stale Session")
            return
        filename = payload.get("filename")
        content = payload.get("content")
        if not isinstance(filename, str) or not isinstance(content, str):
            self._send_error_json(400, "缺少文件名或导出内容")
            return
        # target_dir：本次导出临时指定的目录（右键导出时用户现选的文件夹）。
        # 不传就落到全局导出目录 —— 老行为不变。
        target_dir = None
        raw_dir = payload.get("target_dir")
        if raw_dir is not None:
            if not isinstance(raw_dir, str) or not raw_dir.strip():
                self._send_error_json(400, "导出目录格式不对")
                return
            candidate = Path(raw_dir.strip()).expanduser()
            if not candidate.is_dir():
                self._send_error_json(400, f"导出目录不存在：{raw_dir}")
                return
            target_dir = candidate
        try:
            saved = write_export_file(filename, content, target_dir=target_dir)
        except (OSError, ValueError) as exc:
            self._send_error_json(400, f"导出保存失败：{exc}")
            return
        self._record_export_dir(saved.parent)
        self._send_json({"ok": True, "path": str(saved), "dir": str(saved.parent)})

    def _handle_export_reveal(self) -> None:
        payload = self._read_json(max_bytes=64 * 1024)
        if payload is None:
            return
        if payload.get("session") != self.server.session:
            self.send_error(409, "Stale Session")
            return
        extra = []
        dirs = getattr(self.server, "export_dirs", None) or set()
        extra.extend(Path(item) for item in dirs)
        try:
            target = reveal_export_file(payload.get("path"), extra_roots=extra)
        except (OSError, ValueError, RuntimeError) as exc:
            self._send_error_json(400, f"打开所在文件夹失败：{exc}")
            return
        self._send_json({"ok": True, "path": str(target)})
