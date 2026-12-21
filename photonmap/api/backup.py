"""定位数据（旁车文件）的备份与恢复。

人工补录的坐标只写在 ``<照片名>.photonmap.json`` 旁车文件里，
散落在照片目录中。换机、换目录、重装之后这些劳动成果最容易丢。

这里是**纯加法**的两条端点：

- ``GET  /api/location-backup``        导出成一份 JSON（前端生成文件下载）
- ``POST /api/location-backup/restore`` 导入并按相对路径写回旁车文件

不碰任何默认读写路径：只有用户主动点「导出 / 恢复」才会走到这里，
日常的扫描、定位、导出地图完全不变。

安全边界：恢复时**绝不接受客户端给的文件路径**。条目只给出相对路径，
服务端拿它去当前已扫描照片里匹配，命中唯一一张才用库里那份绝对路径
生成旁车文件。路径穿越、写到照片目录之外都不可能。
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path

from ..locate import read_sidecar, read_sidecar_full, write_sidecar

log = logging.getLogger("photonmap.server")

BACKUP_FORMAT = "photonmap-location-backup"
BACKUP_VERSION = 1
MAX_BACKUP_ENTRIES = 20000
# 恢复结果里最多回多少条逐条说明，避免大目录时响应又膨胀成一大包
MAX_REPORT_ITEMS = 200
_ALLOWED_SOURCES = {"manual", "sidecar", "ai", "exif", "imported"}


def _relative_label(path: Path, roots: list[Path]) -> str | None:
    """照片相对其所属根目录的路径（统一用 / 分隔）。

    相对路径比文件名稳（同名文件可能在不同子目录），又比绝对路径可迁移
    （换机、换盘符后绝对路径必然失效）。找不到所属根目录时返回 None。
    """
    for root in roots:
        try:
            return path.relative_to(root).as_posix()
        except ValueError:
            continue
    return None


def _safe_rel(value) -> str | None:
    """校验备份条目里的相对路径；不像样的一律拒掉，不做「猜」的修补。"""
    if not isinstance(value, str) or not value or len(value) > 1024:
        return None
    if "\\" in value or value.startswith("/") or ":" in value.split("/")[0]:
        return None
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    return "/".join(parts)


def _coord(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number


class BackupApi:
    """定位数据备份 / 恢复。以 mixin 方式挂到 LiveHandler。"""

    def _backup_sources(self):
        """当前已扫描照片的 {绝对路径} 与根目录列表，在锁内一次取完。"""
        library = self.server.library
        with library._lock:
            return list(library._sources.values()), list(library.roots)

    def _backup_export(self) -> None:
        """GET：把所有旁车文件打包成一份 JSON。"""
        sources, roots = self._backup_sources()
        entries: list[dict] = []
        for path in sources:
            data = read_sidecar_full(path)
            if data is None:
                continue
            rel = _relative_label(path, roots)
            if rel is None:
                continue
            entries.append(
                {
                    "rel": rel,
                    "name": path.name,
                    "lat": data["lat"],
                    "lon": data["lon"],
                    "source": data["source"],
                    "updated_at": data["updated_at"],
                }
            )
        entries.sort(key=lambda item: item["rel"])
        self._send_json(
            {
                "format": BACKUP_FORMAT,
                "version": BACKUP_VERSION,
                "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "count": len(entries),
                "entries": entries,
            }
        )

    def _backup_restore(self) -> None:
        """POST：按备份里的相对路径，把坐标写回当前已扫描照片的旁车文件。"""
        payload = self._read_json(max_bytes=8 * 1024**2)
        if payload is None:
            return
        if payload.get("session") != self.server.session:
            self.send_error(409, "Stale Session")
            return
        if payload.get("format") != BACKUP_FORMAT:
            self._send_error_json(400, "不是 PhotonMap 定位备份文件")
            return
        if payload.get("version") not in (None, BACKUP_VERSION):
            self._send_error_json(400, "备份文件版本不受支持")
            return
        entries = payload.get("entries")
        if not isinstance(entries, list):
            self._send_error_json(400, "备份里没有定位条目")
            return
        if len(entries) > MAX_BACKUP_ENTRIES:
            self._send_error_json(413, "备份条目过多")
            return
        overwrite = bool(payload.get("overwrite"))

        sources, roots = self._backup_sources()
        # 相对路径 → 绝对路径（库里已有的，不接受备份里的路径）
        by_rel: dict[str, list[Path]] = {}
        for path in sources:
            rel = _relative_label(path, roots)
            if rel is not None:
                by_rel.setdefault(rel, []).append(path)

        report = {"restored": 0, "skipped": 0, "missing": 0, "ambiguous": 0, "invalid": 0}
        details: list[str] = []
        touched: list[Path] = []

        def note(kind: str, rel: str, reason: str = "") -> None:
            report[kind] += 1
            if len(details) < MAX_REPORT_ITEMS:
                details.append(f"{kind}: {rel}" + (f" · {reason}" if reason else ""))

        for item in entries:
            if not isinstance(item, dict):
                note("invalid", "<非对象条目>")
                continue
            rel = _safe_rel(item.get("rel"))
            lat = _coord(item.get("lat"))
            lon = _coord(item.get("lon"))
            if rel is None or lat is None or lon is None or not (
                -90 <= lat <= 90 and -180 <= lon <= 180
            ):
                note("invalid", str(item.get("rel") or "<无路径>"), "坐标或路径不合法")
                continue

            candidates = by_rel.get(rel, [])
            if not candidates:
                # 备份可能来自更上层的目录：允许相对路径后缀匹配。
                suffix = "/" + rel
                candidates = [
                    path
                    for name, paths in by_rel.items()
                    if ("/" + name).endswith(suffix)
                    for path in paths
                ]
            if not candidates:
                note("missing", rel, "当前目录里找不到这张照片")
                continue
            if len(candidates) > 1:
                note("ambiguous", rel, f"匹配到 {len(candidates)} 张，不猜")
                continue

            path = candidates[0]
            if read_sidecar(path) is not None and not overwrite:
                note("skipped", rel, "已有标定（未勾选覆盖）")
                continue
            source = item.get("source")
            if source not in _ALLOWED_SOURCES:
                source = "manual"
            try:
                write_sidecar(path, lat, lon, source=source)
            except OSError as exc:
                log.warning("恢复旁车失败 %s: %s", rel, exc)
                note("invalid", rel, "写入失败")
                continue
            touched.append(path)
            report["restored"] += 1

        # 只更新这几张，不重新遍历目录（apply_sidecars 的既有路径）
        if touched:
            try:
                self.server.library.apply_sidecars(touched)
            except Exception as exc:  # noqa: BLE001 —— 写盘已成功，索引刷新失败不该让响应报错
                log.warning("恢复后刷新索引失败: %s", exc)

        self._send_json(
            {
                "ok": True,
                "restored": report["restored"],
                "skipped": report["skipped"],
                "missing": report["missing"],
                "ambiguous": report["ambiguous"],
                "invalid": report["invalid"],
                "details": details,
                "truncated": len(entries) > MAX_REPORT_ITEMS,
                "sidecar_suffix": ".photonmap.json",
            }
        )
