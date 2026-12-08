"""地理文件管理：记住用户导入过的 KML / GeoJSON 等文件及其分组。

配置写在当前工作目录的 ``geofiles.json``，服务重启后自动重新加载——用户
不主动移除就一直在地图上显示。

两类来源：

- **导入副本**：浏览器出于隐私不给出文件的绝对路径，导入的内容必须送到
  服务端落成副本（``<workdir>/geofiles/``）才谈得上持久化、删除与归类。
  移除这类条目时只删副本，用户磁盘上的原文件一概不动。
- **磁盘登记**：用户指定磁盘上的已有文件，服务端只记路径，不复制、不修改、
  不删除原文件。

**副本保留导入时的样子**：目录层级和文件名原样落盘
（``geofiles/<文件夹>/<原文件名>``）。用户认的是自己给文件起的名字，
换成哈希名就找不着了；同一份内容也不合并——两个同名文件必须是两个条目，
合并会让其中一个的名字凭空消失。同一个相对路径再导入一次算**刷新**，
覆盖副本而不是多出一条。

**rel 记的是导入时磁盘上的样子**，导入之后不再改写。归类（``move``）只动
``folder`` 这个标签，它是分组不是重命名；侧栏目录树里显示的路径由
``display_path(rel, folder)`` 算出——分组在最外层，导入时的目录层级与
文件名原样保留。

路径安全：只接受绝对路径；读取内容时只认注册过的路径，避免被当成任意
文件读取的入口。
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

from .fsutil import replace_with_retry

log = logging.getLogger(__name__)

CONFIG_NAME = "geofiles.json"
# 撤销用的回收站：删除的副本先进这里，用户反悔时原样搬回去
TRASH_CONFIG_NAME = "geofiles-trash.json"
TRASH_DIR_NAME = "geofiles-trash"
# 回收站保留 30 天。
# 原来只有 7 天，用户反馈「删了的东西第二天就没了，找不回来」。
# 一个月是「足够想起来去捞一次」的长度。
TRASH_TTL_DAYS = 30
# 与 geo_import.js 的导入格式保持一致
ALLOWED_SUFFIXES = {".kml", ".kmz", ".gpx", ".geojson", ".json"}
COPY_DIR_NAME = "geofiles"
# Windows 保留设备名：CON、PRN 之类的名字建不出文件
RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL"} | {
    f"{prefix}{index}" for prefix in ("COM", "LPT") for index in range(1, 10)
}
# 文件名里不能有的字符（Windows 规则，跨平台也安全）
INVALID_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')


def is_geo_file(path: Path) -> bool:
    return path.suffix.lower() in ALLOWED_SUFFIXES


def norm_rel(rel: str) -> str:
    """把相对路径统一成 ``a/b/c`` 形式（正斜杠、无首尾斜杠）。"""
    text = str(rel or "").replace("\\", "/")
    parts = [segment for segment in text.split("/") if segment.strip()]
    return "/".join(parts)


def display_path(rel: str, folder: str) -> str:
    """条目在侧栏目录树里的路径。

    **导入时的文件夹名和文件名一个字都不改**：

    - ``rel`` 记的是导入时磁盘上的样子，导入之后不再改写；
    - ``folder`` 是后来加的归类标签，是分组，不是重命名。

    分组名与 ``rel`` 的顶层目录名相同时不重复一遍（否则侧栏会出现
    ``旅行/旅行/西湖.kml``）；不同时把分组放在最外层，原始目录名照旧留在
    里面 —— 归类动的是分组，不是用户给文件起的名字。

    例：``rel="旅行/2024/西湖.kml"``、``folder="旅行"`` → ``旅行/2024/西湖.kml``；
    归到 ``folder="归档"`` 后 → ``归档/旅行/2024/西湖.kml``。
    """
    rel = norm_rel(rel)
    group = norm_rel(folder)
    if not rel:
        return group
    if not group:
        return rel
    first = rel.split("/", 1)[0]
    if first == group:
        return rel
    return f"{group}/{rel}"


def safe_rel(rel: str) -> str:
    """把相对路径收拾成能安全落盘的样子。

    路径来自浏览器或磁盘，可能带 ``..``、绝对路径或 Windows 非法字符；
    这里只保留干净的相对段，落盘时不会逃出副本目录。
    """
    text = str(rel or "").replace("\\", "/")
    parts: list[str] = []
    for segment in text.split("/"):
        segment = segment.strip()
        if not segment or segment in (".", ".."):
            continue
        segment = INVALID_CHARS.sub("_", segment).rstrip(". ")
        if not segment:
            continue
        if segment.split(".")[0].upper() in RESERVED_NAMES:
            segment = "_" + segment
        parts.append(segment)
    return "/".join(parts)


def _days_left(deleted_at: float, now: float) -> int:
    """回收站里还剩几天过期（向上取整，最少 0）。

    用 ceil 而不是 floor：刚删的那一下就显示「30 天后过期」。
    floor 会让用户看到「29 天」，与「保留一个月」的说法对不上。
    """
    remaining = float(deleted_at or 0) + TRASH_TTL_DAYS * 86400 - now
    if remaining <= 0:
        return 0
    return max(0, math.ceil(remaining / 86400))


class GeoFileRegistry:
    """持久化的地理文件列表。线程安全由服务端单点调用保证（轮询不写它）。"""

    def __init__(self, workdir: Path):
        self.path = Path(workdir) / CONFIG_NAME
        self.entries: list[dict[str, str]] = []
        self._load()
        # 回收站里过期的东西顺手清掉（用户上次删的、早就没打算撤销的）
        try:
            self._expire_trash()
        except Exception as exc:  # noqa: BLE001 - 清理失败不该挡住启动
            log.warning("清理过期回收站失败：%s", exc)

    # -- 对外 -------------------------------------------------------------

    def list(self) -> list[dict[str, str]]:
        """返回条目的副本，免得调用方改到内部状态。

        每条带上 ``display``（侧栏目录树里的路径）：分组在最外层，
        导入时的目录层级与文件名原样保留。
        """
        out: list[dict[str, str]] = []
        for item in self.entries:
            copy = dict(item)
            copy["display"] = display_path(item.get("rel", ""), item.get("folder", ""))
            out.append(copy)
        return out

    def add(self, paths: list[str], folder: str = "") -> int:
        """登记磁盘上的文件或整个文件夹；返回新增条数。

        文件夹按自身名字作为分组；显式给了 folder 时用它覆盖。
        只记路径，不复制、不修改、不删除原文件。
        """
        added = 0
        for raw in paths or []:
            if not isinstance(raw, str) or not raw.strip():
                continue
            try:
                candidate = Path(raw.strip()).expanduser()
                if not candidate.is_absolute():
                    continue
                candidate = candidate.resolve()
            except (OSError, ValueError):
                continue
            if candidate.is_dir():
                target_folder = folder or candidate.name
                # rel 带上顶层目录名，侧栏才知道这批文件来自哪个文件夹
                added += self._add_dir(candidate, target_folder, candidate.name + "/")
                continue
            path = self._validate(raw)
            if path is None:
                continue
            added += self._register(path, folder, path.name, "disk")
        if added:
            self._save()
        return added

    def store(self, rel: str, data: bytes, folder: str = "") -> str | None:
        """把导入的文件内容存成副本并登记，返回副本路径。

        浏览器不给出文件的绝对路径，所以导入的内容必须落到服务端才算数。
        副本按导入时的相对路径落盘（``<workdir>/geofiles/<原文件夹>/<原文件名>``）：
        用户找文件靠的是自己起的名字与目录，换成哈希名就找不着了。

        同一个相对路径再导入一次就是**刷新**：覆盖副本、条目仍是那一条，
        不会多出第二条。同一份内容出现在两个不同路径下也是两条条目 ——
        合并会让其中一个的名字凭空消失。
        """
        if not data:
            return None
        rel_path = safe_rel(rel)
        if not rel_path:
            return None
        suffix = Path(rel_path).suffix.lower()
        if suffix not in ALLOWED_SUFFIXES:
            return None
        copies = self.path.parent / COPY_DIR_NAME
        target = copies / rel_path
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=".geo-", suffix=".part")
            tmp = Path(tmp_name)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                replace_with_retry(tmp, target)
            except Exception:
                tmp.unlink(missing_ok=True)
                raise
        except OSError as exc:
            log.warning("保存导入的地理文件失败：%s", exc)
            return None
        key = str(target)
        entry = {"path": key, "folder": folder or "", "rel": rel_path, "source": "import"}
        # 条目的身份是「导入时的相对路径」：同一个 rel 再来一次是刷新那条，
        # 不是新增一条（否则侧栏会出现两个一模一样的文件名）。
        existing = next(
            (item for item in self.entries
             if item.get("source") == "import" and item.get("rel") == rel_path),
            None,
        )
        if existing is not None:
            old_path = existing.get("path", "")
            existing.update(entry)
            if old_path and old_path != key:
                # 旧副本（可能是早期按哈希命名的）没人引用了就清掉
                self._release_copy(old_path)
        else:
            self.entries.append(entry)
        self._save()
        return key

    def remove(self, path: str) -> bool:
        """从列表移除。

        导入副本会连副本一起移走（那是我们自己造的），用户磁盘上的原文件
        一概不动。副本不是直接删掉，而是先进回收站 —— 用户反悔时能原样
        撤销回来。
        """
        try:
            key = str(Path(path).resolve())
        except (OSError, TypeError, ValueError):
            return False
        gone = [item for item in self.entries if item["path"] == key]
        if not gone:
            return False
        self.entries = [item for item in self.entries if item["path"] != key]
        self._save()
        self._stash(gone)
        return True

    def remove_folder(self, prefix: str) -> int:
        """删掉一整个文件夹（侧栏目录树里的那个节点），返回删掉的条数。

        按**显示路径**匹配：``归档/旅行`` 这个节点下的文件全走。导入副本
        连副本一起移走，磁盘上的原文件一概不动 —— 副本先进回收站，可以撤销。
        """
        target = norm_rel(prefix)
        if not target:
            return 0
        doomed = []
        for item in self.entries:
            display = display_path(item.get("rel", ""), item.get("folder", ""))
            if display == target or display.startswith(target + "/"):
                doomed.append(item)
        if not doomed:
            return 0
        self.entries = [item for item in self.entries if item not in doomed]
        self._save()
        self._stash(doomed)
        return len(doomed)

    def move(self, path: str, folder: str) -> bool:
        """跨分组移动：只改归类，不动磁盘上的文件。

        动的是条目的 ``folder`` 标签，``rel``（导入时的目录层级与文件名）
        原样保留 —— 用户给文件起的名字不因为归类而变。
        """
        try:
            key = str(Path(path).resolve())
        except (OSError, TypeError, ValueError):
            return False
        for item in self.entries:
            if item["path"] != key:
                continue
            item["folder"] = folder
            self._save()
            return True
        return False

    def content_path(self, path: str) -> Path | None:
        """只放行注册过的文件，供内容读取端点使用。"""
        try:
            key = str(Path(path).resolve())
        except (OSError, TypeError, ValueError):
            return None
        for item in self.entries:
            if item["path"] != key:
                continue
            target = Path(key)
            if not target.is_file() or not is_geo_file(target):
                return None
            return target
        return None

    def folders(self) -> list[str]:
        """现有的分组名（按首次出现顺序），给侧栏的下拉用。"""
        seen: list[str] = []
        for item in self.entries:
            folder = item.get("folder", "")
            if folder and folder not in seen:
                seen.append(folder)
        return seen

    def undo(self, token: str) -> int:
        """撤销上一次删除：把条目与副本原样搬回来，返回恢复的条数。

        副本在回收站里躺了多久都能搬回来 —— 文件是**移动**过去的，不是
        复制过去后删掉的，内容完好。磁盘上登记的原文件（``source="disk"``）
        本来就没被碰过，这里只是把条目放回列表。
        """
        key = str(token or "").strip()
        if not key:
            return 0
        batch = self._find_trash_batch(key)
        if batch is None:
            return 0
        restored = 0
        for record in batch.get("items", []):
            item = {
                "path": record.get("path", ""),
                "folder": record.get("folder", ""),
                "rel": record.get("rel", ""),
                "source": record.get("source", ""),
            }
            if not item["path"]:
                continue
            # 副本已经搬回原位，条目里的 path 不用改
            if item["source"] == "import":
                back = self._restore_copy(record, key)
                if back is None:
                    # 副本丢了（被手工删过）：条目仍然恢复，但地图上画不出来
                    log.warning("撤销 %s：副本已不在原处，条目按原路径恢复", key)
                else:
                    item["path"] = back
            self.entries.append(item)
            restored += 1
        if restored:
            self._save()
        self._drop_trash_batch(key)
        return restored

    def trash_batches(self) -> list[dict]:
        """回收站里的删除批次（供页面的回收站区展示与恢复）。"""
        now = time.time()
        batches = []
        for batch in self._load_trash():
            at = float(batch.get("at") or 0)
            batches.append({
                "token": batch.get("token", ""),
                "label": batch.get("label", ""),
                "count": len(batch.get("items", [])),
                "at": at,
                # 剩余保留天数：让页面能显示「还有 N 天过期」
                # 向上取整 —— 刚删的应显示「30 天后过期」，别一上来就 29。
                "days_left": _days_left(at, now),
            })
        # 新的在前：回收站区从上往下看，最近删的排最上面
        batches.sort(key=lambda b: b["at"], reverse=True)
        return batches

    def trash_items(self) -> list[dict]:
        """回收站里的单条明细（每个文件一行）。

        批次是「一次删除」的粒度，用户想找的是「我删的那个文件」。
        """
        items: list[dict] = []
        for batch in self._load_trash():
            token = str(batch.get("token") or "")
            at = float(batch.get("at") or 0)
            for record in batch.get("items", []):
                if not isinstance(record, dict):
                    continue
                rel = str(record.get("rel") or "")
                folder = str(record.get("folder") or "")
                items.append({
                    "token": token,
                    "name": display_path(rel, folder) or Path(rel).name or "未命名",
                    "rel": rel,
                    "folder": folder,
                    "source": str(record.get("source") or ""),
                    "at": at,
                    "days_left": _days_left(at, time.time()),
                })
        items.sort(key=lambda i: i["at"], reverse=True)
        return items

    def purge_trash(self, token: str) -> int:
        """彻底删除回收站里的一个批次：副本与记录一起没，不恢复。

        返回删掉的条目数。
        """
        key = str(token or "").strip()
        if not key:
            return 0
        batch = self._find_trash_batch(key)
        if batch is None:
            return 0
        count = len(batch.get("items", []))
        self._drop_trash_batch(key)
        return count

    def purge_trash_item(self, token: str, rel: str) -> int:
        """彻底删除回收站里的**一个文件**（副本与记录一起没，不恢复）。

        一次删除可能带了好几个文件（删整个文件夹），用户往往只想扔掉其中一个，
        不想为了它把整批都清掉。返回删掉的条数（0 或 1）。
        """
        key = str(token or "").strip()
        target = norm_rel(rel or "")
        if not key or not target:
            return 0
        batch = self._find_trash_batch(key)
        if batch is None:
            return 0
        items = [r for r in batch.get("items", []) if isinstance(r, dict)]
        doomed = [r for r in items if norm_rel(str(r.get("rel") or "")) == target]
        if not doomed:
            return 0

        keep = [r for r in items if r not in doomed]
        for record in doomed:
            self._delete_trash_copy(key, record)

        if not keep:
            # 最后一个也删了：整个批次（含目录与记录）一起收掉
            self._drop_trash_batch(key)
            return len(doomed)

        batch["items"] = keep
        # label 里带「等 N 项」，删掉一条就得重算，否则显示会与实际不符
        first = keep[0]
        label = display_path(str(first.get("rel") or ""), str(first.get("folder") or ""))
        if len(keep) > 1:
            label = f"{label} 等 {len(keep)} 项"
        batch["label"] = label
        batches = self._load_trash()
        for index, existing in enumerate(batches):
            if str(existing.get("token") or "") == key:
                batches[index] = batch
                break
        self._save_trash(batches)
        return len(doomed)

    def _delete_trash_copy(self, token: str, record: dict) -> None:
        """删掉回收站里的一份副本（只有导入副本才有 ``trash`` 路径）。

        磁盘登记的原文件（``source="disk"``）压根不在回收站里，这里不碰。
        """
        rel = str(record.get("trash") or "")
        if not rel:
            return
        path = self.path.parent / TRASH_DIR_NAME / token / rel
        try:
            if path.is_file():
                path.unlink(missing_ok=True)
            parent = path.parent
            # 批次目录空了就一并清掉，别留一堆空壳
            batch_dir = self.path.parent / TRASH_DIR_NAME / token
            if parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
            if batch_dir.is_dir() and not any(batch_dir.iterdir()):
                batch_dir.rmdir()
        except OSError as exc:
            log.warning("清理回收站副本 %s 失败：%s", path, exc)

    def purge_all_trash(self) -> int:
        """清空回收站：所有批次一起没。返回删掉的条目总数。"""
        batches = self._load_trash()
        total = sum(len(b.get("items", [])) for b in batches)
        if not batches:
            return 0
        self._save_trash([])
        root = self.path.parent / TRASH_DIR_NAME
        try:
            if root.is_dir():
                shutil.rmtree(root, ignore_errors=True)
        except OSError as exc:
            log.warning("清空回收站目录 %s 失败：%s", root, exc)
        return total

    # -- 内部 -------------------------------------------------------------

    def _stash(self, items: list[dict]) -> None:
        """把删掉的条目与副本送进回收站。

        副本是**移动**过去的（``shutil.move``），不是复制后删除：撤销时能
        原样搬回来。磁盘上登记的原文件压根不碰。
        """
        if not items:
            return
        token = time.strftime("%Y%m%d-%H%M%S") + "-" + os.urandom(3).hex()
        batch_dir = self.path.parent / TRASH_DIR_NAME / token
        records: list[dict] = []
        for item in items:
            record = {
                "path": item.get("path", ""),
                "folder": item.get("folder", ""),
                "rel": item.get("rel", ""),
                "source": item.get("source", ""),
                "trash": "",
            }
            if item.get("source") == "import":
                moved = self._move_to_trash(item.get("path", ""), batch_dir)
                if moved:
                    record["trash"] = moved
            records.append(record)
        label = ""
        if records:
            first = records[0]
            label = display_path(first.get("rel", ""), first.get("folder", ""))
            if len(records) > 1:
                label = f"{label} 等 {len(records)} 项"
        batches = self._load_trash()
        batches.append({
            "token": token,
            "label": label,
            "at": time.time(),
            "items": records,
        })
        self._save_trash(batches)
        self._expire_trash()

    def _move_to_trash(self, path: str, batch_dir: Path) -> str:
        """把副本移进回收站，返回它在回收站里的相对路径。"""
        if not path:
            return ""
        source = Path(path)
        if not self._is_copy(str(source)):
            return ""
        try:
            rel = source.resolve().relative_to(
                (self.path.parent / COPY_DIR_NAME).resolve()
            )
        except (OSError, ValueError):
            return ""
        target = batch_dir / rel
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(target))
        except (OSError, shutil.Error) as exc:
            log.warning("把副本 %s 移进回收站失败：%s", source, exc)
            return ""
        self._prune_empty_dirs(source.parent)
        return str(rel).replace("\\", "/")

    def _restore_copy(self, record: dict, token: str) -> str | None:
        """把回收站里的副本搬回原来的位置，返回还原后的路径。"""
        rel = str(record.get("trash") or "")
        if not rel:
            return None
        source = self.path.parent / TRASH_DIR_NAME / token / rel
        if not source.is_file():
            return None
        target = self.path.parent / COPY_DIR_NAME / rel
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(target))
        except (OSError, shutil.Error) as exc:
            log.warning("把副本 %s 从回收站搬回失败：%s", source, exc)
            return None
        return str(target)

    def _trash_path(self) -> Path:
        return self.path.parent / TRASH_CONFIG_NAME

    def _load_trash(self) -> list[dict]:
        try:
            data = json.loads(self._trash_path().read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, ValueError):
            return []
        batches = data.get("batches") if isinstance(data, dict) else None
        if not isinstance(batches, list):
            return []
        return [b for b in batches if isinstance(b, dict)]

    def _save_trash(self, batches: list[dict]) -> None:
        path = self._trash_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps({"batches": batches}, ensure_ascii=False, indent=2)
            fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".geotrash-", suffix=".tmp")
            tmp = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(payload)
                replace_with_retry(tmp, path)
            except Exception:
                tmp.unlink(missing_ok=True)
                raise
        except OSError as exc:
            log.warning("写回收站配置失败：%s", exc)

    def _find_trash_batch(self, token: str) -> dict | None:
        for batch in self._load_trash():
            if batch.get("token") == token:
                return batch
        return None

    def _drop_trash_batch(self, token: str) -> None:
        """删掉一个批次记录，并清掉它在磁盘上的副本。"""
        batches = self._load_trash()
        remaining = [b for b in batches if b.get("token") != token]
        if len(remaining) != len(batches):
            self._save_trash(remaining)
        folder = self.path.parent / TRASH_DIR_NAME / token
        try:
            if folder.is_dir():
                shutil.rmtree(folder, ignore_errors=True)
        except OSError as exc:
            log.warning("清理回收站目录 %s 失败：%s", folder, exc)

    def _expire_trash(self) -> None:
        """清掉超过保留期的批次（副本和记录一起没）。"""
        deadline = time.time() - TRASH_TTL_DAYS * 86400
        batches = self._load_trash()
        stale = [b for b in batches if float(b.get("at") or 0) < deadline]
        if not stale:
            return
        keep = [b for b in batches if float(b.get("at") or 0) >= deadline]
        self._save_trash(keep)
        for batch in stale:
            folder = self.path.parent / TRASH_DIR_NAME / str(batch.get("token") or "")
            try:
                if folder.is_dir():
                    shutil.rmtree(folder, ignore_errors=True)
            except OSError as exc:
                log.warning("清理过期回收站目录 %s 失败：%s", folder, exc)

    def _register(self, path: Path, folder: str, rel: str, source: str) -> int:
        """登记一条；已存在就更新分组，返回真正新增的条数。"""
        key = str(path)
        existing = next((item for item in self.entries if item["path"] == key), None)
        if existing is not None:
            existing["folder"] = folder
            existing["rel"] = rel
            existing["source"] = source
            return 0
        self.entries.append({"path": key, "folder": folder, "rel": rel, "source": source})
        return 1

    def _add_dir(self, root: Path, folder: str, prefix: str = "") -> int:
        """递归登记目录下的地理文件；rel 记相对路径，侧栏据此显示目录树。

        顶层目录名留在 rel 里（``旅行/2024/西湖.kml``），不然整夹登记时
        侧栏看不到最外层的文件夹。
        """
        added = 0
        try:
            with os.scandir(root) as scan:
                items = []
                for entry in scan:
                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)
                    except OSError:
                        continue
                    items.append((Path(entry.path), is_dir))
        except OSError as exc:
            log.warning("扫描地理文件夹 %s 失败：%s", root, exc)
            return 0
        for path, is_dir in sorted(items, key=lambda pair: str(pair[0]).lower()):
            rel = f"{prefix}{path.name}"
            if is_dir:
                added += self._add_dir(path, folder, rel + "/")
                continue
            if not is_geo_file(path):
                continue
            added += self._register(path, folder, rel, "disk")
        return added

    def _release_copy(self, path: str) -> None:
        """删掉不再被引用的导入副本，顺带清掉空目录。

        只动副本目录里的东西；磁盘上登记的原文件一概不动。多条条目共用
        同一份副本时（早期按内容去重的配置）保留它。
        """
        if not path:
            return
        target = Path(path)
        if not self._is_copy(str(target)):
            return
        if any(item.get("path") == str(target) for item in self.entries):
            return
        try:
            target.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("删除导入副本 %s 失败：%s", target, exc)
            return
        self._prune_empty_dirs(target.parent)

    def _prune_empty_dirs(self, start: Path) -> None:
        """从 start 往上删空目录，直到副本根目录为止。"""
        copies = self.path.parent / COPY_DIR_NAME
        try:
            copies = copies.resolve()
        except (OSError, ValueError):
            return
        current = start
        while True:
            try:
                resolved = current.resolve()
            except (OSError, ValueError):
                return
            if resolved == copies or not resolved.is_relative_to(copies):
                return
            try:
                next(resolved.iterdir())
                return
            except StopIteration:
                pass
            except OSError:
                return
            try:
                resolved.rmdir()
            except OSError:
                return
            current = resolved.parent

    @staticmethod
    def _validate(raw: str) -> Path | None:
        if not isinstance(raw, str) or not raw.strip():
            return None
        try:
            path = Path(raw.strip()).expanduser()
            if not path.is_absolute():
                return None
            path = path.resolve()
        except (OSError, ValueError):
            return None
        if not path.is_file() or not is_geo_file(path):
            return None
        return path

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            log.warning("读取 %s 失败，按空列表处理：%s", self.path, exc)
            return
        items = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict):
                continue
            raw = item.get("path")
            if not isinstance(raw, str) or not raw:
                continue
            rel = str(item.get("rel") or "") or Path(raw).name
            folder = str(item.get("folder") or "")
            source = str(item.get("source") or "")
            if not source:
                # 老配置没有 source 字段：副本都在工作目录的 geofiles/ 下，
                # 在里面的算导入副本，其余是磁盘上登记的原文件
                source = "import" if self._is_copy(raw) else "disk"
            path = self._validate(raw)
            if path is None:
                # 原文件被移走/删了：条目留在列表里，但地图上画不出来，
                # 侧栏会标成「文件不在」，让用户自己决定移除
                self.entries.append({"path": raw, "folder": folder,
                                     "rel": rel, "source": source})
                continue
            self.entries.append({"path": str(path), "folder": folder,
                                 "rel": rel, "source": source})

    def _is_copy(self, path: str) -> bool:
        """路径是否落在本注册表管理的副本目录里。"""
        try:
            target = Path(path).resolve()
            copies = (self.path.parent / COPY_DIR_NAME).resolve()
        except (OSError, ValueError):
            return False
        try:
            return target.is_relative_to(copies)
        except (OSError, ValueError):
            return False

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"entries": self.entries}, ensure_ascii=False, indent=2)
        fd, tmp_name = tempfile.mkstemp(dir=self.path.parent, prefix=".geofiles-", suffix=".tmp")
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            replace_with_retry(tmp, self.path)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
