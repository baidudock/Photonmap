"""回收站：把照片移出照片目录，但留着，可以还原。

photonmap 一贯的原则是「原图一个字节不动」，删除是第一次破例——
所以不做真删：原图与旁车文件被移动到 <workdir>/trash/，
索引里记着它原来在哪，随时可以还原回去。

写盘顺序是不能改的：**先确保回收站里有完整副本，再动原文件**。
中途断电最多是「原文件还在 + 回收站里多一个 .part」，绝不会一份都没有。
删原文件失败只降级成 warning（OneDrive 常常短暂占住文件），
宁可两处各一份，也不能零份。
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .fsutil import copy_with_retry, discard, replace_with_retry, write_text_atomic
from .importer import unique_path
from .locate import SIDECAR_SUFFIX, sidecar_path

log = logging.getLogger(__name__)

TRASH_DIR_NAME = "trash"
INDEX_NAME = "index.json"
_INDEX_VERSION = 1
# 回收站保留期：超过这个天数的照片自动彻底删除。
# 与地点回收站（geofiles.TRASH_TTL_DAYS）取同一个数，用户不用记两套规则。
# 以前是永久保留 —— 删得多了磁盘会一直涨，而且没人会去清。
TRASH_TTL_DAYS = 30

_REQUIRED_FIELDS = ("id", "name", "origin", "asset", "size", "deleted_at")


def trash_name(path: Path) -> str:
    """照片在回收站里的文件名：`<路径哈希前 10 位>_<原名>`。

    与 locate.backup_name() 同一套规则（按路径哈希，因为不同子目录里的
    IMG_0001.jpg 到处都是，按原名命名会互相覆盖），但不加 .bak 后缀——
    保留原扩展名，用户在回收站里可以直接双击打开看。
    """
    path = Path(path)
    try:
        resolved = str(path.resolve())
    except OSError:
        resolved = str(path)
    digest = hashlib.sha1(resolved.encode("utf-8")).hexdigest()[:10]
    return f"{digest}_{path.name}"


class TrashStore:
    """回收站的文件移动与索引。线程安全（服务端是多线程的）。"""

    def __init__(self, workdir: Path):
        self._dir = Path(workdir) / TRASH_DIR_NAME
        self._index_file = self._dir / INDEX_NAME
        # 可重入：purge_all() 持锁后再调 purge()，普通 Lock 会自锁死
        self._lock = threading.RLock()
        self._items: list[dict] | None = None

    @property
    def directory(self) -> Path:
        return self._dir

    # ------------------------------------------------------------------ 索引

    def _load_locked(self) -> list[dict]:
        """读索引；坏掉或版本不对就当空的（宁可不显示，也不能用坏数据）。"""
        if self._items is not None:
            return self._items
        items: list[dict] = []
        try:
            raw = json.loads(self._index_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = None
        if isinstance(raw, dict) and raw.get("version") == _INDEX_VERSION:
            stored = raw.get("items")
            if isinstance(stored, list):
                for entry in stored:
                    if not isinstance(entry, dict):
                        continue
                    if not isinstance(entry.get("id"), str) or not entry["id"]:
                        continue
                    if any(field not in entry for field in _REQUIRED_FIELDS):
                        continue
                    items.append(entry)
        self._items = items
        self._prune_parts()
        self._expire_locked()
        return self._items

    def _expire_locked(self) -> None:
        """清掉超过保留期的照片（原图与旁车文件一起没，不可恢复）。

        只在索引第一次载入时跑一次 —— 每个被回收站页面、还原、清理触发的
        载入都会走到这里，所以不需要额外的定时任务。

        时间戳坏掉的条目**不删**：读不懂就留着，宁可占点地方，
        也不能因为一条数据坏了就把用户的照片真删掉。
        """
        items = self._items or []
        deadline = datetime.now(timezone.utc) - timedelta(days=TRASH_TTL_DAYS)
        stale: list[str] = []
        for entry in items:
            raw = entry.get("deleted_at") or ""
            try:
                stamp = datetime.fromisoformat(str(raw))
            except (TypeError, ValueError):
                continue
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            if stamp < deadline:
                item_id = entry.get("id")
                if isinstance(item_id, str) and item_id:
                    stale.append(item_id)
        if not stale:
            return
        removed = 0
        for item_id in stale:
            try:
                if self.purge(item_id):
                    removed += 1
            except KeyError:
                # 索引在并发下变了，跳过就好
                continue
        if removed:
            log.info(
                "回收站自动清理了 %d 张超过 %d 天的照片", removed, TRASH_TTL_DAYS
            )

    def _prune_parts(self) -> None:
        """清掉上次中断留下的半成品。"""
        if not self._dir.is_dir():
            return
        for part in self._dir.glob("*.part"):
            discard(part)

    def _save_locked(self) -> None:
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            write_text_atomic(
                self._index_file,
                json.dumps(
                    {"version": _INDEX_VERSION, "items": self._items or []},
                    ensure_ascii=False,
                    indent=2,
                ),
            )
        except OSError as exc:
            # 索引写不进去不影响文件已经安全地躺在回收站里，只是列表暂时看不到
            log.warning("回收站索引写入失败：%s", exc)

    def _sorted(self, items: list[dict]) -> list[dict]:
        return sorted(items, key=lambda entry: entry.get("deleted_at", ""), reverse=True)

    def _find_locked(self, items: list[dict], item_id: str) -> dict:
        """按 id 查索引条目。

        id 只可能来自索引本身（不接受调用方拼路径），这里仍然再校验一次
        拼出来的路径没有逃出回收站目录——双保险防穿越。
        """
        if not isinstance(item_id, str) or not item_id:
            raise KeyError(item_id)
        entry = next((item for item in items if item.get("id") == item_id), None)
        if entry is None:
            raise KeyError(item_id)
        try:
            resolved = (self._dir / item_id).resolve()
            inside = resolved.is_relative_to(self._dir.resolve())
        except OSError:
            inside = False
        if not inside:
            raise KeyError(item_id)
        return entry

    # ------------------------------------------------------------------ 操作

    def list(self) -> list[dict]:
        """按删除时间倒序列出回收站里的照片（返回副本，外部改不动缓存）。"""
        with self._lock:
            return [dict(entry) for entry in self._sorted(self._load_locked())]

    def move(self, path: Path, asset: str) -> dict:
        """把照片（连同旁车文件）移进回收站，返回索引条目。"""
        path = Path(path)
        with self._lock:
            if not path.is_file():
                raise FileNotFoundError(f"照片不存在：{path}")
            items = self._load_locked()
            self._dir.mkdir(parents=True, exist_ok=True)

            item_id = trash_name(path)
            final = self._dir / item_id
            temp = self._dir / (item_id + ".part")
            try:
                copy_with_retry(path, temp, preserve_mtime=True)
                replace_with_retry(temp, final)
            except OSError:
                discard(temp)
                raise

            source_sidecar = sidecar_path(path)
            has_sidecar = source_sidecar.is_file()
            if has_sidecar:
                self._copy_sidecar_in(source_sidecar, item_id)

            # 副本已就位，现在才动原文件。删不掉只记 warning：
            # 最坏情况是原处和回收站各一份，索引里有记录，不会丢数据。
            for target in [path] + ([source_sidecar] if has_sidecar else []):
                try:
                    target.unlink()
                except OSError as exc:
                    log.warning("删除 %s 失败（回收站里已有副本）：%s", target.name, exc)

            try:
                size = final.stat().st_size
            except OSError:
                size = 0
            entry = {
                "id": item_id,
                "name": path.name,
                "origin": str(path),
                "asset": str(asset or ""),
                "size": size,
                "deleted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            # 同一路径删两次（还原后再删）会得到同一个 id：留最新的那条
            self._items = [item for item in items if item.get("id") != item_id]
            self._items.insert(0, entry)
            self._save_locked()
            return dict(entry)

    def _copy_sidecar_in(self, source_sidecar: Path, item_id: str) -> None:
        """把旁车文件也搬进回收站；失败只记 warning。

        旁车丢了最多是还原之后要重新定位一次，不该让整个删除失败。
        """
        target = self._dir / (item_id + SIDECAR_SUFFIX)
        temp = self._dir / (item_id + SIDECAR_SUFFIX + ".part")
        try:
            copy_with_retry(source_sidecar, temp, preserve_mtime=True)
            replace_with_retry(temp, target)
        except OSError as exc:
            log.warning("回收旁车文件 %s 失败：%s", source_sidecar.name, exc)
            discard(temp)

    def restore(self, item_id: str) -> Path:
        """把照片还原回原来的位置，返回还原后的路径。

        原目录已经被用户手工删掉时抛 FileNotFoundError——不替用户凭空
        造出一个目录树，那种情况应该让他知道。
        """
        with self._lock:
            items = self._load_locked()
            entry = self._find_locked(items, item_id)
            source = self._dir / item_id
            if not source.is_file():
                raise FileNotFoundError(f"回收站里没有这个文件：{item_id}")

            origin = Path(entry["origin"])
            if not origin.parent.is_dir():
                raise FileNotFoundError(f"原目录已不存在：{origin.parent}")

            target = unique_path(origin.parent, origin.name)
            temp = target.with_name(target.stem + ".part" + target.suffix)
            try:
                copy_with_retry(source, temp, preserve_mtime=True)
                replace_with_retry(temp, target)
            except OSError:
                discard(temp)
                raise

            trash_sidecar = self._dir / (item_id + SIDECAR_SUFFIX)
            if trash_sidecar.is_file():
                self._copy_sidecar_out(trash_sidecar, target)

            # 还原成功了，才清理回收站里的副本
            for leftover in (source, trash_sidecar):
                try:
                    leftover.unlink(missing_ok=True)
                except OSError as exc:
                    log.warning("清理回收站里的 %s 失败：%s", leftover.name, exc)

            self._items = [item for item in items if item.get("id") != item_id]
            self._save_locked()
            return target

    def _copy_sidecar_out(self, trash_sidecar: Path, target: Path) -> None:
        destination = sidecar_path(target)
        temp = destination.with_name(destination.name + ".part")
        try:
            copy_with_retry(trash_sidecar, temp, preserve_mtime=True)
            replace_with_retry(temp, destination)
        except OSError as exc:
            log.warning("还原旁车文件到 %s 失败：%s", destination.name, exc)
            discard(temp)

    def purge_all(self, progress=None) -> tuple[int, list[str]]:
        """清空回收站：彻底删除里面所有照片（不可恢复）。

        返回 (删除成功数, 失败的文件名)。单个文件删不掉不影响其它，
        失败的那些留在索引里，用户还能单独重试。

        progress(done, total) 每删一张回调一次，供后台任务报进度。

        **别在每个文件上重新读一遍索引**：原来 purge() 每次都
        ``_load_locked()`` 读一遍 JSON，几百张就是几百次磁盘读。
        这里把索引读一次，逐条更新。
        """
        deleted = 0
        failed: list[str] = []
        with self._lock:
            items = list(self._load_locked())
            total = len(items)
            for index, entry in enumerate(items):
                item_id = entry.get("id")
                if not item_id:
                    continue
                if self._purge_locked(item_id, entry):
                    deleted += 1
                else:
                    failed.append(entry.get("name") or item_id)
                if progress is not None:
                    progress(index + 1, total)
        return deleted, failed

    def purge(self, item_id: str) -> bool:
        """彻底删除回收站里的照片（不可恢复）。"""
        with self._lock:
            items = self._load_locked()
            entry = self._find_locked(items, item_id)
            return self._purge_locked(item_id, entry)

    def _purge_locked(self, item_id: str, entry: dict) -> bool:
        """彻底删除一条（**调用方必须已持锁**）。"""
        source = self._dir / item_id
        try:
            source.unlink(missing_ok=True)
        except OSError as exc:
            # 删不掉就别把它从索引里摘掉，否则文件变成一个谁也看不见的孤儿
            log.warning("彻底删除 %s 失败：%s", item_id, exc)
            return False
        try:
            (self._dir / (item_id + SIDECAR_SUFFIX)).unlink(missing_ok=True)
        except OSError as exc:
            log.warning("删除旁车文件失败（可忽略）：%s", exc)
        self._items = [item for item in self._items if item.get("id") != item_id]
        self._save_locked()
        return True
