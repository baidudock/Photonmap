"""照片库：扫描目录、解析 EXIF、生成派生资源、维护坐标与分组推断。

从 ``server`` 拆出来的数据层；HTTP 服务在 ``live`` 里。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from copy import copy
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from . import coords
from .exif_reader import filename_timestamp, read_exif, read_photo, resolve_taken_at
from .evidence import (
    EvidenceIndex,
    Fingerprint,
    compute_fingerprints,
    group_duplicate_images,
)
from .sources import SourceInfo, SourceKind, TimeTrust, classify
from .exporters.html_base import photo_row
from .ffmpeg_tools import extract_frame
from .fsutil import write_text_atomic
from .geo import Candidate, merge_near_candidates, prepare_timeline, suggest_sorted
from .groups import infer
from .locate import read_sidecar, sidecar_path
from .models import PhotoRecord, finite_or_none
from .scanner import MEDIA_EXTENSIONS, VIDEO_EXTENSIONS
from .thumbnail import make_thumbnail, safe_stem
from .video_meta import read_video_location

log = logging.getLogger("photonmap.server")


def _server_dep(name: str):
    """取入口模块 ``photonmap.server`` 里的同名协作者。

    实现统一在 :mod:`photonmap._deps`，这里保留这个名字给本模块内部用。
    """
    from ._deps import server_dep

    return server_dep(name)


# 页面里引用静态资源时用的前缀（页面在 /map/xxx 下，相对路径会解析错）
ASSET_PREFIX = "/files"


_ASSET_KEY_CACHE: dict[str, str] = {}


def _row_digest(row: dict) -> str:
    """一行数据的内容摘要，用来看「这一行变了没有」。

    只算前端真正在用的字段：坐标、时间、缩略图路径这些。
    服务端自己塞的字段（比如路径）变了不代表页面要重画。

    用 json 排序后取 sha256 —— 比逐字段比较省事，行多了也不怕。
    """
    payload = {
        "lat": row.get("lat"),
        "lon": row.get("lon"),
        "wgs_lat": row.get("wgs_lat"),
        "wgs_lon": row.get("wgs_lon"),
        "taken_at": row.get("taken_at"),
        "thumb": row.get("thumb"),
        "marker": row.get("marker"),
        "full": row.get("full"),
        "kind": row.get("kind"),
        "status": row.get("status"),
        "candidate": row.get("candidate"),
        "candidates": row.get("candidates"),
        "title": row.get("title"),
        "name": row.get("name"),
        "folder": row.get("folder"),
        "size": row.get("size"),
        "livp": row.get("livp"),
        "livp_media": row.get("livp_media"),
        "media": row.get("media"),
        "original": row.get("original"),
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def asset_key(path: Path) -> str:
    """按文件绝对路径生成稳定的资源名。

    照片会随目录内容增删，序号命名会让已有资源的文件名漂移，
    所以这里用路径哈希做前缀，保证同一张照片永远对应同一个文件。

    结果按路径缓存：resolve() 在云盘目录上是一次真实的文件系统调用，
    一次重建要调好几百次，不缓存的话光是取 key 就要一秒多。
    """
    cache_key = str(path)
    cached = _ASSET_KEY_CACHE.get(cache_key)
    if cached is not None:
        return cached
    try:
        resolved = str(path.resolve())
    except OSError:
        resolved = str(path)
    digest = hashlib.sha1(resolved.encode("utf-8")).hexdigest()[:10]
    key = f"{digest}_{safe_stem(path)}"
    _ASSET_KEY_CACHE[cache_key] = key
    return key


@dataclass
class _IndexResult:
    """_reindex 算好的行数据。

    分成「算」与「换」两段是为了不占着锁做重活：
    算证据索引、算候选位置要好几秒，锁被占着时
    所有 HTTP 请求（rows_snapshot 也要这把锁）全部排队，
    页面就一片空白（2026-12-18 实测 /api/photos 21.9 秒）。
    """

    rows: list[dict]
    pending: list[dict]
    sources: dict[str, Path]
    located: list[PhotoRecord]
    pending_records: list[PhotoRecord]
    # 重建出来的条目（同步全量重建时用；增量路径不填）
    entries: dict[str, dict] | None = None


def _file_stamp(path: Path, stat=None) -> tuple | None:
    """文件的变化标记。

    旁车文件的改动也要算进来——用户确认位置后只写旁车文件，
    原图本身没动，不把它算进去的话缓存不会失效。

    `stat` 是调用方已经拿到的 stat 结果（扫描目录时顺手取的），
    传了就直接用，省掉一次磁盘往返。
    """
    try:
        if stat is None:
            stat = path.stat()
    except OSError:
        return None
    try:
        sidecar_stamp = sidecar_path(path).stat().st_mtime
    except OSError:
        sidecar_stamp = 0.0
    return (stat.st_mtime, stat.st_size, sidecar_stamp)


def _sort_key(record: PhotoRecord) -> tuple:
    """按拍摄时间排序；没有时间的排最后。

    EXIF 里的时间有的是带时区的、有的是不带，直接比较会抛异常，
    所以统一换成时间戳再比。
    """
    taken = record.taken_at
    if taken is None:
        return (1, 0.0, str(record.path))
    try:
        stamp = taken.timestamp()
    except (OverflowError, OSError, ValueError):
        stamp = 0.0
    return (0, stamp, str(record.path))


_INDEX_VERSION = 3


def _bisect_records(records: list[PhotoRecord], target: PhotoRecord) -> int:
    """在按拍摄时间排好的记录列表里，找出 ``target`` 该插的位置。

    列表已按 ``_sort_key`` 排好（没有时间的排在最后），
    这里按同一套规则二分。
    """
    key = _sort_key(target)
    lo, hi = 0, len(records)
    while lo < hi:
        mid = (lo + hi) // 2
        if _sort_key(records[mid]) < key:
            lo = mid + 1
        else:
            hi = mid
    return lo



def _record_to_json(record: PhotoRecord) -> dict:
    return {
        "path": str(record.path),
        "lat": record.lat,
        "lon": record.lon,
        "altitude": finite_or_none(record.altitude),
        "taken_at": record.taken_at.isoformat() if record.taken_at else None,
        "source": record.source,
        "kind": record.kind,
        "livp": record.livp,
        "thumbnail": str(record.thumbnail) if record.thumbnail else None,
        "marker": str(record.marker) if record.marker else None,
        "source_info": record.source_info.to_dict() if record.source_info else None,
    }


def _entry_to_json(entry: dict) -> dict:
    return {
        "name": entry["name"],
        "stamp": list(entry["stamp"]),
        "pending": bool(entry["pending"]),
        "record": _record_to_json(entry["record"]),
    }


def _source_info_from_json(raw) -> SourceInfo | None:
    """还原来源判别结果；旧索引没有这个字段时返回 None。"""
    if not isinstance(raw, dict):
        return None
    try:
        kind = SourceKind(raw.get("kind") or "unknown")
        trust = TimeTrust(raw.get("time_trust") or "none")
    except ValueError:
        return None
    sequence = raw.get("sequence")
    return SourceInfo(
        kind=kind,
        time_trust=trust,
        reason=str(raw.get("reason") or ""),
        device=str(raw.get("device") or ""),
        sequence=int(sequence) if isinstance(sequence, int) else None,
    )


def _entry_from_json(raw) -> dict | None:
    """还原一条索引缓存；格式不对就丢掉（宁可重扫，也不能用坏数据）。"""
    if not isinstance(raw, dict):
        return None
    record_raw = raw.get("record")
    stamp = raw.get("stamp")
    if not isinstance(record_raw, dict) or not isinstance(stamp, list) or len(stamp) != 3:
        return None
    try:
        taken_at = record_raw.get("taken_at")
        record = PhotoRecord(
            path=Path(record_raw["path"]),
            lat=float(record_raw["lat"]),
            lon=float(record_raw["lon"]),
            altitude=record_raw.get("altitude"),
            taken_at=datetime.fromisoformat(taken_at) if taken_at else None,
            thumbnail=Path(record_raw["thumbnail"]) if record_raw.get("thumbnail") else None,
            marker=Path(record_raw["marker"]) if record_raw.get("marker") else None,
            source=record_raw.get("source", "exif"),
            kind=record_raw.get("kind", "photo"),
            livp=bool(record_raw.get("livp")),
            source_info=_source_info_from_json(record_raw.get("source_info")),
        )
    except (KeyError, TypeError, ValueError):
        return None
    return {
        "name": raw.get("name") or asset_key(record.path),
        "record": record,
        "stamp": tuple(stamp),
        "pending": bool(raw.get("pending")),
    }


class PhotoLibrary:
    """跟踪一个目录里的照片，并维护它们的派生资源。

    照片分两类：**已定位**（EXIF 或旁车文件里有坐标）与
    **待确认**（两者都没有）。待确认的会按同目录其它照片的拍摄时间
    推断出候选位置，交给用户在地图上确认。

    只在文件真正变化（增删改）时才重新解析 EXIF、重新生成缩略图，
    其余情况直接复用，因此轮询的开销很小。
    """

    def __init__(
        self,
        root: Path | list[Path],
        assets_dir: Path,
        coord_system: str = "wgs84",
        recursive: bool = True,
        default_location: tuple[float, float] | None = None,
        location_table: dict[str, tuple[float, float]] | None = None,
        write_exif: bool = False,
        backup_dir: Path | None = None,
        place_resolver: Callable[[str], tuple[float, float] | None] | None = None,
        dedupe_copies: bool = True,
        exclude_dirs: list[Path] | None = None,
    ):
        roots = [Path(item) for item in (root if isinstance(root, (list, tuple)) else [root])]
        if not roots:
            raise FileNotFoundError("至少要有一个照片目录")
        self.roots = roots
        # 多个根目录同名时（比如两个 photos 文件夹）只靠 basename 会撞车：
        # 侧栏按文件夹合并时会把不相干照片并到一起，批处理就改错文件了
        names = [item.name for item in roots]
        self._root_labels = {
            item: (f"{item.name}#{index + 1}" if names.count(item.name) > 1 else item.name)
            for index, item in enumerate(roots)
        }
        # self.root 保留给只关心单个目录的老代码（导出器、CLI）
        self.root = roots[0]
        self.assets_dir = Path(assets_dir)
        # 工作目录（assets_dir 的上一级）：缩略图、标记图、导出产物都在这儿。
        # 它有可能被用户放在照片目录里面——那时里面的图片会被当成照片扫进来
        # （实测 5 张真照片能扫出 49 张）。扫描时整个跳过。
        self.work_dir = self.assets_dir.parent
        self.coord_system = coord_system
        self.recursive = recursive
        self.default_location = default_location
        self.location_table = location_table or {}
        self.write_exif = write_exif
        self.backup_dir = backup_dir
        # 目录名地名解析：`fn(token) -> (lat, lon) | None`。
        # 服务层注入（live.py 用 geocode.FolderPlaceResolver，带缓存与熔断）；
        # CLI 与测试不传——它们离线跑，不该去撞外网。
        self.place_resolver = place_resolver
        # 副本去重：同一张图的多个副本（IMG_0001.jpg 与 IMG_0001.jpeg）
        # 在侧栏折叠成一条，避免用户看着一堆重复。
        # **只影响网页显示，导出不受影响**（CLI 走 collect_photos，
        # 与这个库没有关系）——折叠的是显示，不是丢数据。
        self.dedupe_copies = dedupe_copies
        # 用户在设置里排除的子文件夹（默认空，老路径完全不变）。
        # 扫描时整个跳过它们及其子目录，见 _excluded_dirs()。
        self.exclude_dirs = [Path(item) for item in (exclude_dirs or [])]

        self._lock = threading.Lock()
        self._entries: dict[str, dict] = {}
        self._stamps: dict[str, tuple[float, int]] = {}
        # 图像指纹缓存：路径 → (文件修改时间, 指纹)。
        # _reindex 每批照片都会重算证据索引，全量算指纹太贵，缓存在这里。
        self._fingerprint_cache: dict[str, tuple] = {}
        # 已经落盘的指纹（_save_fingerprints 只写新增的）
        self._fingerprints_saved: set[str] = set()
        self._rows: list[dict] = []
        self._pending: list[dict] = []
        self._sources: dict[str, Path] = {}
        # 行数据建好了没有：_load_index 只恢复 entries/stamps，行要等第一次
        # 重建才填上。**不能只看 stamps 相等就短路** —— 那样第二次启动
        # 直接返回，_rows 一直是空的，页面一张照片都没有（2026-12-18 踩到）。
        self._rows_ready = False
        # 原始记录（坐标一律 WGS-84），簇分组与位置读写都要用
        self._located_records: list[PhotoRecord] = []
        self._pending_records: list[PhotoRecord] = []
        self._records_by_key: dict[str, PhotoRecord] = {}
        self._version = 0
        self._index_loaded = False
        # 行内容代号：行里任何东西变了就加一（换缩略图也算）。
        # 版本号管的是「库结构变了没有」，这个管的是「数据还能不能复用」。
        self._rows_token = 0
        # 分组推断结果按版本缓存：库变了（version+1）才重算
        self._groups_cache: dict[str, tuple[int, list[dict]]] = {}
        # AI 猜的地名：key → [(lat, lon, 地名)]，WGS-84。
        # AI 识别后写进来，下一次建行时变成 kind="ai_name" 的候选，
        # 与其它证据的候选一起排序、近点合并。
        self._ai_suggestions: dict[str, list[tuple[float, float, str]]] = {}
        # 非库基准的换算结果同样按代号缓存：坐标换算一次不便宜，
        # 而页面上的引擎每 2 秒就轮询一次
        self._shifted_cache: dict[str, tuple[int, list[dict], list[dict]]] = {}
        # 后台加载状态：启动时照片目录可能很大，扫描放到后台线程，
        # 照片一批一批出现，页面上的活动条显示「已加载 N/M」。
        # started 是「开始处理」的时刻（time.monotonic 基准）——
        # 用来算剩余时间。前几张慢一些（要建线程池），线性外推偏保守，
        # 宁可估久一点也别给用户一个跳来跳去的数。
        self._loading: dict = {
            "active": False, "done": 0, "total": 0, "started": None,
            "finished": False,
        }
        self._loading_thread: threading.Thread | None = None

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    def _index_file(self) -> Path:
        return self.assets_dir.parent / "index.json"

    def _excluded_dirs(self) -> list[Path]:
        """扫描时要跳过的目录。

        * **派生资源目录**（``assets_dir``，即 ``<工作目录>/files``）：
          缩略图、标记图、vendor 图标都在里面，永远要排除。
        * **工作目录**（``assets_dir`` 的上一级）：导出产物、索引文件也在里面。
          只有当它**不等于照片根目录**时才排除——否则会把照片本身排掉
          （`assets_dir` 直接是照片目录下的 ``files`` 时，工作目录正好是照片根）。
        * **备份目录**：写 EXIF 前的原文件备份，也不能当照片。
        * **用户排除的子文件夹**（设置里选的）：只影响扫描，不动磁盘文件。
        """
        excluded = [self.assets_dir]
        work_dir = self.work_dir
        roots = {self._same_path(root) for root in self.roots}
        if self._same_path(work_dir) not in roots:
            excluded.append(work_dir)
        if self.backup_dir is not None:
            excluded.append(Path(self.backup_dir))
        excluded.extend(self.exclude_dirs)
        return excluded

    def _is_excluded_path(self, key: str) -> bool:
        """这个路径是否落在用户排除的子文件夹里（老路径默认空，恒 False）。"""
        if not self.exclude_dirs:
            return False
        target = self._same_path(key)
        for exclude in self.exclude_dirs:
            base = self._same_path(exclude).rstrip("\\/")
            if target == base or target.startswith(base + os.sep):
                return True
        return False

    @staticmethod
    def _same_path(path) -> str:
        """路径归一化（绝对化 + 忽略大小写），用来比较两个目录是不是同一个。"""
        try:
            return os.path.normcase(os.path.abspath(str(path)))
        except (OSError, ValueError):
            return str(path)

    def _load_index(self) -> None:
        """载入上次扫描的结果，第二次打开同一目录就不用再读 EXIF。"""
        if self._index_loaded:
            return
        self._index_loaded = True
        # 指纹先读：它独立于索引文件，索引坏了也还能复用（省下 22 秒）
        self._load_fingerprints()
        try:
            data = json.loads(self._index_file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict) or data.get("version") != _INDEX_VERSION:
            return
        stored = data.get("roots")
        if isinstance(stored, list):
            if [str(item) for item in self.roots] != stored:
                return
        elif len(self.roots) != 1 or data.get("root") != str(self.root):
            # 老格式只记了一个 root
            return
        raw_entries = data.get("entries")
        if not isinstance(raw_entries, dict):
            return
        restored: dict[str, dict] = {}
        restored_stamps: dict[str, tuple[float, int]] = {}
        for key, raw in raw_entries.items():
            # 排除的子文件夹：旧索引里可能还留着之前扫过的条目，
            # 恢复时直接滤掉，否则扫描只 update 不删除会让它们一直留在列表里。
            if self._is_excluded_path(key):
                continue
            entry = _entry_from_json(raw)
            if entry is None:
                continue
            record = entry["record"]
            # 缩略图或标记图被删了就得重新生成，否则页面上是破图
            if not (record.thumbnail and record.thumbnail.exists()):
                continue
            if not (record.marker and record.marker.exists()):
                continue
            restored[key] = entry
            stamp = entry.get("stamp")
            if stamp:
                restored_stamps[key] = stamp
        self._entries = restored
        # **stamps 也要恢复**（2026-12-18 修）：
        # 恢复的 entry 里带着 stamp，但不填 self._stamps 的话
        # 1) 「目录没变化」那个判断（stamps == self._stamps）永远为假
        #    → 每次启动都要全量重建一遍，用户等好几分钟；
        # 2) 指纹缓存的失效判断也用 stamp → 指纹全算一遍（33 秒）。
        #
        # **优先用索引里单独存的 stamps**：它包含解码失败的文件
        # （坏图、没同步完的视频 —— 这些进不了 entries），只从 entries
        # 反推的话 stamped 数永远比扫描数少，每次刷新都被当成「有变化」。
        stored_stamps = data.get("stamps")
        if isinstance(stored_stamps, dict) and stored_stamps:
            parsed: dict[str, tuple] = {}
            for key, raw in stored_stamps.items():
                if self._is_excluded_path(key):
                    continue
                if isinstance(raw, list) and len(raw) >= 2:
                    parsed[key] = tuple(raw)
            if parsed:
                self._stamps = parsed
                return
        self._stamps = restored_stamps

    def _save_index(self) -> None:
        payload = {
            "version": _INDEX_VERSION,
            "root": str(self.root),
            "roots": [str(item) for item in self.roots],
            "entries": {key: _entry_to_json(entry) for key, entry in self._entries.items()},
            # 扫描到的全部文件的 stamp（含解码失败、进不了 entries 的），
            # 用来判断「目录没变化」——省掉重扫。
            "stamps": {key: list(stamp) for key, stamp in self._stamps.items()},
        }
        try:
            write_text_atomic(self._index_file(), json.dumps(payload, ensure_ascii=False))
        except OSError as exc:  # 缓存写不进去不影响正常使用
            log.warning("索引缓存写入失败: %s", exc)
        self._save_fingerprints()

    # -- 指纹缓存（单独一个文件）--------------------------------------------

    def _fingerprint_file(self) -> Path:
        return self.assets_dir.parent / "fingerprints.json"

    def _save_fingerprints(self) -> None:
        """把图像指纹存盘。

        **为什么要存**：几千张的目录算一遍指纹要 22 秒，只在进程内缓存的话
        每次启动都要重算一遍 —— 用户等的是「以前很快能启动」。
        指纹按「路径 + (mtime, size)」做键，文件没动就直接复用。

        **只写新增的**：每批都全量写 20 MB 太浪费，
        所以记着哪些已经落盘，只把新的追加进去。
        """
        new_items = {}
        for key, (stamp, fingerprint) in self._fingerprint_cache.items():
            if key in self._fingerprints_saved or stamp is None:
                continue
            new_items[key] = [[stamp[0], stamp[1]], fingerprint.to_json()]
        if not new_items:
            return
        try:
            path = self._fingerprint_file()
            path.parent.mkdir(parents=True, exist_ok=True)
            # 合并进已有文件（别人可能已经写进去一些）
            existing: dict = {}
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("version") == 1:
                    items = data.get("items")
                    if isinstance(items, dict):
                        existing = items
            except (OSError, ValueError):
                pass
            existing.update(new_items)
            payload = {"version": 1, "items": existing}
            write_text_atomic(path, json.dumps(payload, ensure_ascii=False))
            self._fingerprints_saved.update(new_items)
        except OSError as exc:
            log.warning("指纹缓存写入失败: %s", exc)

    def _load_fingerprints(self) -> None:
        """读回指纹缓存。格式不对就当没有（重算一遍而已）。"""
        try:
            data = json.loads(self._fingerprint_file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict) or data.get("version") != 1:
            return
        items = data.get("items")
        if not isinstance(items, dict):
            return
        for key, raw in items.items():
            if not isinstance(raw, list) or len(raw) != 2:
                continue
            stamp, fingerprint_raw = raw
            if not isinstance(stamp, list) or len(stamp) != 2:
                continue
            fingerprint = Fingerprint.from_json(fingerprint_raw)
            if fingerprint is None:
                continue
            self._fingerprint_cache[key] = ((stamp[0], stamp[1]), fingerprint)
            self._fingerprints_saved.add(key)

    @property
    def rows_ready(self) -> bool:
        """第一次重建完成过、行数据已经可用。Watcher 等在它之前别来抢活。"""
        return self._rows_ready

    def _stamps_unchanged(self, stamps: dict[str, tuple]) -> bool:
        """扫描到的文件与上次登记的是否完全一致（没多、没少、没改过）。

        stamps 里包括解码失败的文件（它们进不了 entries，但也在索引里
        单独存了一份 stamps），所以正常情况下两边应当完全相等。
        """
        return bool(self._stamps) and stamps == self._stamps

    def refresh(self, progress=None) -> bool:
        """重新扫描目录；内容有变化时返回 True。

        progress(done, total) 每处理完一张照片回调一次，供启动器显示进度。
        """
        # 启动时的后台扫描还在跑 —— 别跟着重复扫一遍。
        # Watcher 每 2 秒轮询一次，启动那十几秒里它会连续撞上后台扫描：
        # 旧代码让它跑完整 _rebuild（几千张重读一遍，和后台线程抢磁盘），
        # 启动被拖慢一倍（2026-12-18 日志里两轮缩略图失败刷屏抓到的）。
        if self._loading_thread is not None and self._loading_thread.is_alive():
            return False
        self._load_index()
        files: list[Path] = []
        seen: set[str] = set()
        for base in self.roots:
            try:
                found = _server_dep("scan_directory")(
                    base,
                    recursive=self.recursive,
                    extensions=MEDIA_EXTENSIONS,
                    exclude_dirs=self._excluded_dirs(),
                )
            except FileNotFoundError:
                log.warning("照片目录不存在，跳过：%s", base)
                continue
            for path in found:
                key = str(path)
                if key in seen:
                    continue
                seen.add(key)
                files.append(path)
        files.sort()
        stamps: dict[str, tuple] = {}
        for path in files:
            stamp = _file_stamp(path)
            if stamp is not None:
                stamps[str(path)] = stamp

        with self._lock:
            if self._rows_ready and self._stamps_unchanged(stamps):
                return False
        # **重建在锁外做**：_rebuild 里要读 EXIF、生成缩略图、算证据索引，
        # 几千张要好几分钟。锁被占着时所有 HTTP 请求（rows_snapshot 也要
        # 这把锁）全部排队 —— 页面就一片空白（2026-12-18 实测 21.9 秒）。
        result = self._rebuild(files, stamps, progress)
        with self._lock:
            if result.entries is not None:
                self._entries = result.entries
            self._apply_index(result)
            self._stamps = stamps
            self._version += 1
        self._save_index()
        return True

    # ---------------------------------------------------------------- 加载状态

    def loading_state(self) -> dict:
        """当前加载状态。

        ``{"active": 是否在加载, "done": 已加载, "total": 总数, "elapsed": 已用秒数}``

        启动时照片目录可能很大，几千张要生成缩略图 —— 以前要**全部生成完**
        服务才能起来，浏览器根本打不开，用户只能对着一个空窗口等。
        现在改成后台加载：服务先起来，照片一批一批出现，
        页面上的活动条显示「已加载 N/M 张，可以先看」。

        **给 elapsed 而不给 started**：started 是 ``time.monotonic()`` 基准，
        跟浏览器时钟不同源，前端没法直接相减算剩余时间。
        在服务端算成「已经过了多少秒」再传出去，前端拿到的就是可直接用的值。
        （用 monotonic 算差值：墙钟会被系统时间调整打断。）
        """
        with self._lock:
            started = self._loading["started"]
            elapsed = None
            if started is not None:
                elapsed = max(0.0, time.monotonic() - started)
            return {
                "active": self._loading["active"],
                "done": self._loading["done"],
                "total": self._loading["total"],
                "elapsed": elapsed,
                "finished": self._loading["finished"],
                "started": started is not None,
            }

    def start_background_refresh(self, progress=None) -> None:
        """在后台线程里扫描目录，**边扫边让照片可见**。

        与 ``refresh()`` 的区别：不等到全部处理完才提交索引 ——
        每处理完一批（默认 40 张）就更新一次行数据、版本号加一，
        前端下一轮轮询（2 秒内）就能看到新出现的照片。
        """
        if self._loading_thread is not None and self._loading_thread.is_alive():
            return
        thread = threading.Thread(
            target=self._background_refresh_worker,
            args=(progress,),
            name="photonmap-scan",
            daemon=True,
        )
        self._loading_thread = thread
        thread.start()

    def _background_refresh_worker(self, progress=None) -> None:
        """后台扫描的执行体：分批处理，每批提交一次。"""
        try:
            self._load_index()
            files: list[Path] = []
            seen: set[str] = set()
            scanned_stats: dict[str, object] = {}
            for base in self.roots:
                try:
                    # with_stat=True：目录遍历本来就会 stat 每个条目，
                    # 顺手留下就不用再 stat 一遍（几千张的目录能省几秒磁盘往返）
                    found, stats = _server_dep("scan_directory")(
                        base,
                        recursive=self.recursive,
                        extensions=MEDIA_EXTENSIONS,
                        exclude_dirs=self._excluded_dirs(),
                        with_stat=True,
                    )
                except FileNotFoundError:
                    log.warning("照片目录不存在，跳过：%s", base)
                    continue
                for path in found:
                    key = str(path)
                    if key in seen:
                        continue
                    seen.add(key)
                    files.append(path)
                    scanned_stats[key] = stats.get(key)
            files.sort()
            stamps: dict[str, tuple] = {}
            for path in files:
                stamp = _file_stamp(path, stat=scanned_stats.get(str(path)))
                if stamp is not None:
                    stamps[str(path)] = stamp

            with self._lock:
                # 「目录没变化」且有行数据 —— 不用重扫，直接报「已就绪」。
                # 光看 stamps 相等不够：第二次启动时 entries/stamps 是从
                # 索引恢复的，行数据还没建，直接 return 会让页面一直空白。
                if self._rows_ready and self._stamps_unchanged(stamps):
                    self._loading.update({"active": False, "done": len(files),
                                          "total": len(files), "finished": True})
                    return
                self._loading.update({
                    "active": True, "done": 0, "total": len(files),
                    "started": time.monotonic(), "finished": False,
                })

            self._rebuild_incremental(files, stamps, progress)
        except Exception as exc:  # noqa: BLE001 —— 扫描失败不能把服务带崩
            log.warning("后台扫描失败：%s", exc)
            with self._lock:
                self._loading["active"] = False
                self._loading["finished"] = True

    def _rebuild_incremental(
        self,
        files: list[Path],
        stamps: dict[str, tuple[float, int]],
        progress=None,
        batch: int = 40,
    ) -> None:
        """分批重建：每批处理完就提交一次索引，让照片陆续可见。

        线程池照旧吃满多核（解码与编码在 Pillow 的 C 层），
        区别只是**不再等全部做完才提交**。

        **读 EXIF 也在线程池里做**（2026-12-18 修）：
        原来「读 EXIF」是在主线程里串行跑完 4676 张才进分批处理，
        那 50 秒里进度条不动、列表一直是空的 —— 用户看到的就是
        「设置完文件夹后一片空白，什么都不显示」。
        两段都放线程池：第一批照片几十毫秒就出现在页面上。
        """
        self._ensure_asset_dirs()
        total = len(files)
        entries: dict[str, dict] = {}
        located: list[PhotoRecord] = []
        pending: list[tuple[PhotoRecord, str]] = []
        done = 0

        # 先把需要重新解析/生成缩略图的挑出来。
        # **读 EXIF 也放进线程池**：它在 Pillow 的 C 层，放主线程里
        # 串行跑几千张要一分钟，那段时间进度条不动、页面空白。
        workers = min(8, os.cpu_count() or 4)
        names = {key: entry["name"] for key, entry in self._entries.items()}

        # 命中缓存的直接进结果，不用重读
        todo_paths: list[tuple[str, str, tuple]] = []
        # 缓存快照：这函数可能跑在锁外，边遍历边读 self._entries 会与并发写撞上。
        # **不能在这里拿锁**（锁不可重入，锁内再拿会死锁）；dict.copy 本身是原子的。
        cached_entries = dict(self._entries)
        for path in files:
            key = str(path)
            stamp = stamps[key]
            cached = cached_entries.get(key)
            if cached and cached["stamp"] == stamp:
                entries[key] = cached
                if cached["pending"]:
                    pending.append((cached["record"], cached["name"]))
                else:
                    located.append(cached["record"])
                done += 1
                continue
            todo_paths.append((key, str(path), stamp))

        # **缓存命中的照片先提交一次**（2026-12-18）：
        # 目录里有几千张、其中大半上次就扫过时，这一批是「马上能显示」的，
        # 不该等新照片全部处理完才出现在页面上。
        committed_all = False
        cache_hits = bool(located or pending)
        if cache_hits:
            self._commit_partial(entries, located, pending, names)
            with self._lock:
                self._loading["done"] = done
            committed_all = not todo_paths

        if todo_paths:
            # 已有照片在页面上时，剩下的新照片不必按 40 张一批慢慢挤：
            # 每提交一次都要把全库的证据索引/副本分组重算一遍（每次几秒），
            # 批数越少越快。全冷启动（没有缓存命中）仍保留小批，照片陆续出现。
            if cache_hits:
                batch = max(batch, 500)
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for start in range(0, len(todo_paths), batch):
                    chunk = todo_paths[start:start + batch]
                    # 第一步：读 EXIF（I/O + 解码，放线程池里并行）
                    read_results = list(
                        pool.map(lambda item: self._read_record(Path(item[1])), chunk)
                    )
                    # 第二步：生成缩略图与标记图（也是 Pillow 的 C 层）
                    # 只对真正读到记录的那些做，保持与 chunk 一一对应
                    prepare_jobs = []
                    for (key, path_text, stamp), (record, waiting) in zip(chunk, read_results):
                        source = record if record is not None else waiting
                        if source is None:
                            prepare_jobs.append(None)
                        else:
                            prepare_jobs.append((asset_key(Path(path_text)), source))
                    prepared_list = list(
                        pool.map(
                            lambda job: None
                            if job is None
                            else self._safe_prepare(job[1], job[0]),
                            prepare_jobs,
                        )
                    )
                    for (key, path_text, stamp), (record, waiting), prepared in zip(
                        chunk, read_results, prepared_list
                    ):
                        source = record if record is not None else waiting
                        done += 1
                        if source is None or prepared is None:
                            # 解码失败 / 还没同步完：不显示，免得地图上出现破图
                            if progress is not None:
                                progress(done, total)
                            continue
                        name = asset_key(Path(path_text))
                        entries[key] = {
                            "name": name,
                            "record": prepared,
                            "stamp": stamp,
                            "pending": record is None,
                        }
                        names[key] = name
                        if record is None:
                            pending.append((prepared, name))
                        else:
                            located.append(prepared)
                        if progress is not None:
                            progress(done, total)
                    # 这一批处理完了：提交一次索引，让照片先出现在页面上
                    self._commit_partial(entries, located, pending, names)
                    with self._lock:
                        self._loading["done"] = done
                    # 指纹落盘：中途退出也不丢，下次启动直接复用
                    self._save_fingerprints()
                    if start + batch >= len(todo_paths):
                        committed_all = True

        if committed_all:
            # 最后一次 _commit_partial 已经是全集，不用再整表重算一遍
            # （_reindex 一次要几秒，纯属浪费 —— 2026-12-18 省掉）
            with self._lock:
                self._entries.update(entries)
                self._stamps = stamps
                self._version += 1
                self._loading.update({"active": False, "done": total, "total": total,
                                      "finished": True})
            self._save_index()
            return

        # 没有提交过（空目录）：算完整结果
        result = self._reindex(located, pending, names)
        with self._lock:
            self._apply_index(result)
            self._entries.update(entries)
            self._stamps = stamps
            self._version += 1
            self._loading.update({"active": False, "done": total, "total": total,
                                  "finished": True})
        self._save_index()

    def _commit_partial(
        self,
        entries: dict[str, dict],
        located: list[PhotoRecord],
        pending: list[tuple[PhotoRecord, str]],
        names: dict[str, str],
    ) -> None:
        """提交一批已处理好的照片（让它们先出现在页面上）。

        **行数据在锁外算、锁内换**：_reindex 里的证据索引与候选计算要
        好几秒，锁被占着的话 /api/photos 只能排队，页面一片空白
        （2026-12-18 实测 21.9 秒）。
        """
        result = self._reindex(located, pending, names)
        with self._lock:
            merged = dict(self._entries)
            merged.update(entries)
            self._entries = merged
            self._apply_index(result)
            self._version += 1

    def apply_sidecars(self, paths) -> int:
        """写完（或删掉）旁车文件后，只更新这几张照片，不重新遍历目录。

        确认一次位置如果重扫几千张照片的目录要好几秒，页面上就像卡住了。
        返回实际更新的张数；一张都没更新时调用方可以退回整目录 refresh。
        """
        targets = [Path(path) for path in paths]
        self._ensure_asset_dirs()
        # 第一段（锁内）：读记录、生成缩略图
        with self._lock:
            keys = {str(path) for path in targets}
            located = [r for r in self._located_records if str(r.path) not in keys]
            pending = [
                (r, asset_key(r.path))
                for r in self._pending_records
                if str(r.path) not in keys
            ]
            changed = 0
            for path in targets:
                key = str(path)
                entry = self._entries.get(key)
                if entry is None:
                    continue
                record, waiting = self._read_record(path)
                source = record if record is not None else waiting
                if source is None:
                    continue
                prepared = self._prepare(source, entry["name"])
                if prepared is None:
                    continue
                entry["record"] = prepared
                entry["pending"] = record is None
                stamp = _file_stamp(path)
                if stamp is not None:
                    # 同步更新 stamp，免得下一次轮询又当成长了变化
                    entry["stamp"] = stamp
                    self._stamps[key] = stamp
                if record is not None:
                    located.append(prepared)
                else:
                    pending.append((prepared, entry["name"]))
                changed += 1
            if not changed:
                return 0
            reindex_data = (
                located, pending, {k: e["name"] for k, e in self._entries.items()}
            )
        # 第二段（锁外）：整表重算要几秒，锁内做会把 HTTP 请求全堵住
        result = self._reindex(*reindex_data)
        with self._lock:
            self._apply_index(result)
            self._version += 1
        self._save_index()
        return changed

    def set_ai_suggestions(
        self, key: str, places: list[tuple[float, float, str]]
    ) -> bool:
        """记下 AI 猜的地名（已解析成 WGS-84 坐标），并重建候选。

        `places` 是 [(lat, lon, 地名)]。记进来之后，这张照片的候选里
        会多出 kind="ai_name" 的条目，和其它证据的候选一起排序、
        近点合并——AI 猜的「西湖」和目录名里的「西湖」不会列成两条。

        返回有没有真的改动：内容一样就不动版本号，前端不用重绘。
        """
        normalized = [
            (round(float(lat), 7), round(float(lon), 7), str(name))
            for lat, lon, name in places
        ]
        with self._lock:
            existing = self._ai_suggestions.get(key)
            if existing == normalized:
                return False
            if normalized:
                self._ai_suggestions[key] = normalized
            else:
                self._ai_suggestions.pop(key, None)
            located = list(self._located_records)
            pending = [
                (record, asset_key(record.path)) for record in self._pending_records
            ]
            names = {k: e["name"] for k, e in self._entries.items()}
        # 重活在锁外算（算证据索引要几秒），算完再回锁里换上
        result = self._reindex(located, pending, names)
        with self._lock:
            self._apply_index(result)
            self._version += 1
        return True

    def set_ai_suggestions_batch(
        self, suggestions: dict[str, list[tuple[float, float, str]]]
    ) -> int:
        """一次写入多张照片的 AI 建议，**只重索引一次**。

        逐张调用 set_ai_suggestions() 的话，每张都要 _reindex() 一次 ——
        几千张的目录里一次重建要好几秒，批量识别 30 张就是几分钟纯等待。
        这里把所有结果收齐后一次性换上，只重建一次。

        返回真正改动的张数（内容一样的跳过，不涨版本号）。
        """
        if not suggestions:
            return 0
        normalized: dict[str, list[tuple[float, float, str]]] = {}
        for key, places in suggestions.items():
            normalized[key] = [
                (round(float(lat), 7), round(float(lon), 7), str(name))
                for lat, lon, name in places
            ]

        with self._lock:
            changed = {
                key: places
                for key, places in normalized.items()
                if self._ai_suggestions.get(key) != places
            }
            if not changed:
                return 0
            for key, places in changed.items():
                if places:
                    self._ai_suggestions[key] = places
                else:
                    self._ai_suggestions.pop(key, None)
            located = list(self._located_records)
            pending = [
                (record, asset_key(record.path)) for record in self._pending_records
            ]
            names = {k: e["name"] for k, e in self._entries.items()}
        # 重活在锁外算（算证据索引要几秒），算完再回锁里换上
        result = self._reindex(located, pending, names)
        with self._lock:
            self._apply_index(result)
            self._version += 1
        return len(changed)

    def remove_keys(self, keys) -> list[PhotoRecord]:
        """把指定的照片**从索引里定点摘掉**，不重扫整个目录。

        删除照片时用：``refresh()`` 会遍历整个照片目录，几千张要好几秒，
        页面上就是「按了删除没反应」。这里只动被删的那几张 —— 行、
        记录、来源表一起摘掉，版本号与数据代号各加一，下一轮轮询就能把
        变化带给前端。

        **只摘「行」层，缩略图缓存（_entries / _stamps）保留**：删除是
        「先从界面消失、后台再搬文件」，搬完之前文件还在磁盘上。要是这会儿
        把 stamp 一起删了，下一次 ``refresh()`` 会发现文件还在、缓存没了 ——
        触发全量重扫，还把缩略图全部重新生成一遍（几千张要很久），
        白白把删除省下来的时间又赔进去。文件真被搬走后调 ``forget_keys``
        清理缓存。

        返回被摘掉的记录：搬运失败时要**精确放回去**，不能靠整目录重扫
        （那正是这个方法要躲开的慢操作）。
        """
        wanted = {str(key) for key in keys if key}
        if not wanted:
            return []
        with self._lock:
            removed_rows = [row for row in self._rows if row.get("key") in wanted]
            removed_pending = [row for row in self._pending if row.get("key") in wanted]
            if not removed_rows and not removed_pending:
                return []

            self._rows = [row for row in self._rows if row.get("key") not in wanted]
            self._pending = [row for row in self._pending if row.get("key") not in wanted]

            removed_records: list[PhotoRecord] = []
            kept_located: list[PhotoRecord] = []
            for record in self._located_records:
                if asset_key(record.path) in wanted:
                    removed_records.append(record)
                else:
                    kept_located.append(record)
            self._located_records = kept_located
            kept_pending: list[PhotoRecord] = []
            for record in self._pending_records:
                if asset_key(record.path) in wanted:
                    removed_records.append(record)
                else:
                    kept_pending.append(record)
            self._pending_records = kept_pending

            self._records_by_key = {
                key: record for key, record in self._records_by_key.items()
                if key not in wanted
            }
            self._sources = {
                key: path for key, path in self._sources.items() if key not in wanted
            }
            # 行内容换了，缓存里那份不能再用
            self._rows_token += 1
            # 库结构变了（少了几张），分组要重算
            self._version += 1
            self._save_index()
            return removed_records

    def add_one(self, path: Path) -> bool:
        """把**一个**文件加进索引，不重扫整个目录。

        从回收站还原照片时用：``refresh()`` 会遍历整个照片目录，几千张要
        好几秒，点一下「还原」等半天。还原其实只多了一张照片 ——
        扫这一个文件就够了。

        缩略图与标记图已经在缓存里（删的时候没清），所以这里不用重新解码。

        走的是**增量插入**：只给新增的这一张算行，按拍摄时间插到有序列表的
        合适位置。整表重排（``_reindex``）会给每张已定位照片重算一遍
        ``photo_row``，而 ``photo_row`` 里有 ``path.resolve()`` 这个磁盘调用 ——
        400 张就要 40 毫秒，几千张就是几百毫秒到几秒。
        """
        path = Path(path)
        if not path.is_file():
            return False
        self._ensure_asset_dirs()
        name = asset_key(path)
        # 待确认分支才需要整表重算；已定位走增量插入
        reindex_data = None
        # 第一段（锁内）：读记录、生成缩略图，登记到索引
        with self._lock:
            if name in self._records_by_key:
                return False
            record, waiting = self._read_record(path)
            source = record if record is not None else waiting
            if source is None:
                return False
            prepared = self._prepare(source, name)
            if prepared is None:
                return False
            stamp = _file_stamp(path)
            if stamp is not None:
                self._stamps[str(path)] = stamp
            entry = {
                "stamp": stamp,
                "record": prepared,
                "name": name,
                "pending": record is None,
            }
            self._entries[str(path)] = entry
            self._records_by_key[name] = prepared
            self._sources[name] = path

            if record is not None:
                # 已定位：算一行，按时间插进有序的 _rows
                self._located_records.append(prepared)
                self._located_records.sort(key=_sort_key)
                row = photo_row(
                    prepared,
                    self.assets_dir,
                    coord_system=self.coord_system,
                    original="",
                    prefix=ASSET_PREFIX,
                )
                row["key"] = name
                row["folder"] = self._folder_label(prepared)
                row["full"] = f"{ASSET_PREFIX}/full/{name}"
                row["original"] = f"api/original/{name}"
                row["media"] = f"/api/transcode/{name}"
                row["livp_media"] = f"/api/livp/{name}" if prepared.livp else ""
                try:
                    row["size"] = prepared.path.stat().st_size
                except OSError:
                    row["size"] = 0
                # _rows 与 _located_records 一一对应且同序（_reindex 里一起建），
                # 所以在记录列表上二分出位置，再把行插到同一个位置。
                position = _bisect_records(self._located_records, prepared)
                self._rows.insert(position, row)
                self._rows_token += 1
                self._version += 1
            else:
                # 待确认：候选位置依赖已定位照片的时间轴，
                # 加回一张待确认照片会改变其它待确认照片的候选 ——
                # 这种情况下宁可整表重算（待确认的照片通常不多）。
                self._pending_records.append(prepared)
                reindex_data = (
                    list(self._located_records),
                    [(r, asset_key(r.path)) for r in self._pending_records],
                    {k: e["name"] for k, e in self._entries.items()},
                )

        # 第二段（锁外）：整表重算要好几秒（证据索引 + 候选位置），
        # 锁被占着时所有 HTTP 请求都排队，页面一片空白。
        if reindex_data is not None:
            result = self._reindex(*reindex_data)
            with self._lock:
                self._apply_index(result)
                self._rows_token += 1
                self._version += 1
        self._save_index()
        return True

    def forget_keys(self, keys) -> int:
        """照片文件已经真的搬走了：把它的缩略图缓存与 stamp 也清掉。

        ``remove_keys`` 之后调这个。下一次 ``refresh()`` 就不会再看到它们，
        也不会重新生成缩略图。
        """
        wanted = {str(key) for key in keys if key}
        if not wanted:
            return 0
        with self._lock:
            removed = 0
            for path_key in list(self._entries):
                entry = self._entries[path_key]
                if entry.get("name") in wanted:
                    self._entries.pop(path_key, None)
                    self._stamps.pop(path_key, None)
                    removed += 1
            if removed:
                self._save_index()
            return removed

    def restore_records(self, records) -> int:
        """把 ``remove_keys`` 摘掉的记录**精确放回去**。

        搬运失败时用：照片文件还在磁盘上（只是没能复制进回收站），
        索引里也得有它，否则界面会以为这张照片被删了，实际文件还在。
        走定点恢复，不用整目录重扫。
        """
        if not records:
            return 0
        with self._lock:
            missing = list(records)
            if not missing:
                return 0
            for record in missing:
                key = asset_key(record.path)
                if record.source == "none":
                    self._pending_records.append(record)
                else:
                    self._located_records.append(record)
                self._records_by_key[key] = record
                self._sources[key] = record.path
                entry = self._entries.get(str(record.path))
                if entry is not None:
                    self._stamps[str(record.path)] = entry["stamp"]
            # 行要重建：行里带 thumb/marker/folder 等派生字段，
            # 光把记录放回去不够，页面拿的是行。
            reindex_data = (
                list(self._located_records),
                [(record, asset_key(record.path)) for record in self._pending_records],
                {k: e["name"] for k, e in self._entries.items()},
            )
            self._version += 1
        # 重活在锁外算（算证据索引要几秒），算完再回锁里换上
        result = self._reindex(*reindex_data)
        with self._lock:
            self._apply_index(result)
        self._save_index()
        return len(missing)

    def _read_record(self, path: Path) -> tuple[PhotoRecord | None, PhotoRecord | None]:
        """读一张照片，返回 (已定位的记录, 待确认的记录)，两者至多一个非空。

        优先级：旁车文件（人工标定过的位置）> EXIF GPS > --locations/--location 兜底。
        旁车排在最前，是因为人工标定的位置必须能盖过相机 GPS——
        否则「随时改一下位置」对已经有 GPS 的照片根本不生效。
        """
        fallback = self.location_table.get(path.name) or self.default_location

        # 人工确认过的位置优先
        sidecar = read_sidecar(path)
        if sidecar is not None:
            if path.suffix.lower() in VIDEO_EXTENSIONS:
                # 视频没有 EXIF，重建时必须沿用容器里的时间并保留 kind，
                # 否则「改位置」会把视频悄悄变成照片记录
                location = read_video_location(path)
                return (
                    PhotoRecord(
                        path=path,
                        lat=sidecar[0],
                        lon=sidecar[1],
                        altitude=location.altitude if location else None,
                        taken_at=resolve_taken_at(
                            path, location.taken_at if location else None
                        ),
                        source="sidecar",
                        kind="video",
                    ),
                    None,
                )
            exif = read_exif(path)
            return (
                PhotoRecord(
                    path=path,
                    lat=sidecar[0],
                    lon=sidecar[1],
                    altitude=exif.altitude,
                    taken_at=resolve_taken_at(path, exif.taken_at),
                    source="sidecar",
                    source_info=classify(
                        path.name,
                        make=exif.make,
                        model=exif.model,
                        software=exif.software,
                        has_exif_time=exif.taken_at is not None,
                        has_filename_time=filename_timestamp(path) is not None,
                    ),
                ),
                None,
            )

        record = read_photo(path, fallback=fallback)
        if record is not None:
            exif = read_exif(path)
            return replace(record, source="exif" if exif.has_gps else "fallback"), None

        # 视频没有 GPS：进待确认队列，**但不用 fallback 兜底**
        # （fallback 是给照片的兜底坐标，不该套到视频上）。
        #
        # 为什么 2026-12-20 改了：以前这里直接 `return None, None` 把视频丢掉，
        # 结果**目录里 32% 的视频在界面上完全不存在** —— 不在地图上、
        # 不在侧栏计数里、不在待确认区，用户根本不知道它们存在。
        # 实测：570 个视频里 386 个有坐标（显示在地图上），
        # 另外 184 个（合计 13 GB）一个都看不见。
        #
        # 进待确认区后：用户能看到、能人工补录位置（视频同样能标位置），
        # 前端也能按需截帧（`kind === 'video'` 的分支本来就齐）。
        if path.suffix.lower() in VIDEO_EXTENSIONS:
            # 即便有 fallback 也进待确认区：fallback 是给照片的兜底坐标，
            # 套到视频上会凭空给一个「已定位」的假坐标（原代码视频一律跳过，
            # 从没用过 fallback）——保持这个约定，只把视频变成可见待确认。
            location = read_video_location(path)
            return None, PhotoRecord(
                path=path,
                lat=0.0,
                lon=0.0,
                altitude=location.altitude if location else None,
                taken_at=resolve_taken_at(
                    path, location.taken_at if location else None
                ),
                kind="video",
                source="none",
                source_info=classify(
                    path.name,
                    has_exif_time=location.taken_at is not None if location else False,
                    has_filename_time=filename_timestamp(path) is not None,
                ),
            )

        if fallback is None:
            # 既没有坐标也没法推断 → 进入待确认队列
            exif = read_exif(path)
            return None, PhotoRecord(
                path=path,
                lat=0.0,
                lon=0.0,
                altitude=exif.altitude,
                taken_at=resolve_taken_at(path, exif.taken_at),
                source="none",
                source_info=classify(
                    path.name,
                    make=exif.make,
                    model=exif.model,
                    software=exif.software,
                    has_exif_time=exif.taken_at is not None,
                    has_filename_time=filename_timestamp(path) is not None,
                ),
            )
        return None, None

    def _rebuild(
        self,
        files: list[Path],
        stamps: dict[str, tuple[float, int]],
        progress=None,
    ) -> None:
        self._ensure_asset_dirs()
        entries: dict[str, dict] = {}
        located: list[PhotoRecord] = []
        pending: list[tuple[PhotoRecord, str]] = []

        total = len(files)
        done = 0
        # 先把需要重新解析/生成缩略图的挑出来；解码与编码在 Pillow 的 C 层，
        # 放线程池里能真吃满多核。上百张照片的目录首次扫描会快好几倍。
        todo: list[tuple[str, str, PhotoRecord, tuple, bool]] = []
        # 缓存快照：_rebuild 可能跑在锁外，边遍历边读 self._entries 会与并发写撞上。
        # **不能在这里拿锁**（锁不可重入，锁内再拿会死锁）；dict.copy 本身是原子的。
        cached_entries = dict(self._entries)
        for path in files:
            key = str(path)
            stamp = stamps[key]
            cached = cached_entries.get(key)
            if cached and cached["stamp"] == stamp:
                entries[key] = cached
                if cached["pending"]:
                    pending.append((cached["record"], cached["name"]))
                else:
                    located.append(cached["record"])
                done += 1
                if progress is not None:
                    progress(done, total)
                continue

            record, waiting = self._read_record(path)
            source = record if record is not None else waiting
            if source is None:
                done += 1
                if progress is not None:
                    progress(done, total)
                continue
            todo.append((key, asset_key(path), source, stamp, record is None))

        if todo:
            workers = min(8, os.cpu_count() or 4)
            with ThreadPoolExecutor(max_workers=workers) as pool:
                prepared_list = list(
                    pool.map(lambda item: self._prepare(item[2], item[1]), todo)
                )
            for (key, name, _source, stamp, is_pending), prepared in zip(todo, prepared_list):
                done += 1
                if progress is not None:
                    progress(done, total)
                if prepared is None:
                    # 图片还没同步完（解码失败），先不显示，免得地图上出现破图
                    continue
                entries[key] = {
                    "name": name,
                    "record": prepared,
                    "stamp": stamp,
                    "pending": is_pending,
                }
                if is_pending:
                    pending.append((prepared, name))
                else:
                    located.append(prepared)

        # 不在这里写 self._entries —— 调用方在锁内换（_rebuild 现在可能跑在锁外）
        result = self._reindex(
            located, pending, {k: e["name"] for k, e in entries.items()}
        )
        result.entries = entries
        return result

    def _ensure_asset_dirs(self) -> None:
        """缩略图/标记图目录在每轮重建入口建一次。

        以前放在 _prepare 里，每张照片调两次 mkdir(exist_ok=True)：
        500 张就是 1000 次目录存在性检查，cProfile 里累计 0.75 秒。
        """
        (self.assets_dir / "thumbs").mkdir(parents=True, exist_ok=True)
        (self.assets_dir / "markers").mkdir(parents=True, exist_ok=True)

    def _safe_prepare(
        self,
        record: PhotoRecord,
        name: str,
    ) -> PhotoRecord | None:
        """_prepare 的容错版：单张失败不该让整批崩掉。

        pool.map 会把异常原样抛回来，一个坏文件就能让整轮扫描失败。
        """
        try:
            return self._prepare(record, name)
        except Exception as exc:  # noqa: BLE001 —— 单张失败不影响其它
            log.warning("处理 %s 失败：%s", name, exc)
            return None

    def _prepare(
        self,
        record: PhotoRecord,
        name: str,
    ) -> PhotoRecord | None:
        """生成缩略图与标记图；已存在则复用。解码不出来就返回 None。

        待确认的视频（`source == "none"`）不抽首帧（2026-12-20）：
        用户要看到它、能给它标位置，但此刻还不需要封面 —— 前端对没有缩略图的
        视频会画播放三角占位（`photo_map.js` 的 `video-placeholder`），够用。
        后台给几百个视频抽帧代价很大（184 个实测 55 秒，打包版还会下载 70 MB
        ffmpeg）。用户标完位置后它变成已定位视频（source 不再是 none），
        那时照常抽帧。判据用 record 自身状态，不给调用方加参数——
        这样 monkeypatch `_prepare` 的既有测试签名不受影响。
        """
        thumbs = self.assets_dir / "thumbs"
        markers = self.assets_dir / "markers"

        thumb = thumbs / f"{name}.jpg"
        marker = markers / f"{name}.jpg"
        if record.kind == "video":
            if record.source == "none":
                # 待确认视频：不抽帧，没有缩略图也照常返回（前端有占位图）
                return record
            # 视频没有 Pillow 能解的帧：先用 ffmpeg 抽首帧；抽不出来就保留占位，
            # 记录本身照常返回（不能像照片解码失败那样丢掉）
            if not thumb.exists():
                extract_frame(record.path, thumb)
            if thumb.exists():
                if not marker.exists():
                    _server_dep("make_square_thumbnail")(thumb, marker)
                return replace(record, thumbnail=thumb, marker=marker)
            return record
        if not thumb.exists():
            make_thumbnail(record.path, thumb)
        if not marker.exists() and thumb.exists():
            # 标记图从缩略图裁，避免再解码一次原图（首次扫描能快近一倍）
            _server_dep("make_square_thumbnail")(thumb, marker)
        if not (thumb.exists() and marker.exists()):
            return None
        return replace(record, thumbnail=thumb, marker=marker)

    def _build_evidence(
        self,
        located: list[PhotoRecord],
        pending: list[tuple[PhotoRecord, str]] | None = None,
    ) -> EvidenceIndex | None:
        """建证据索引（序号/图像副本/目录/人工确认）。

        感知哈希用**已经生成好的缩略图**算，不去解码原图——
        原图动辄几 MB，几千张解码一遍要几十秒；缩略图只有 320px，
        算哈希又快又够用（dHash 对缩放不敏感）。

        待确认照片的哈希也要算：副本匹配是「拿这张去比对已定位的那张」，
        两边都得有哈希才知道它们是不是同一张图。

        **指纹按「路径 + 修改时间」缓存在库里**：_reindex 每批照片都会
        调到这里（分批提交让照片陆续出现），而 compute_fingerprints
        是全量的 —— 4488 张算一遍 33 秒，每批都重算的话根本跑不完。
        缓存住以后只有新出现的照片要算，已算过的直接复用。

        **判断用文件自身的 mtime+size，不看 self._stamps**：
        扫描期间 self._stamps 还是空的（要等全部扫完才填），
        拿它做键的话缓存永远不命中，等于没缓存。
        """
        records = list(located)
        if pending:
            records.extend(
                record for record, _ in pending
                # 无 GPS 视频没有缩略图（待确认视频不抽首帧，见 _prepare），
                # compute_fingerprints 会退化成 open_oriented(原视频) 去解码
                # 13 GB 的视频文件 —— 实测让启动卡在 4488/4676 几分钟。
                # 视频本来也算不出有意义的图像指纹，前端用的是播放三角占位，
                # 不需要副本检测，直接排除。
                if not (record.kind == "video" and not record.thumbnail)
            )

        # 指纹缓存的键：路径 + (mtime, size)。文件没动就直接复用。
        # 自己取 stat，不依赖 self._stamps（扫描期间它是空的）。
        fingerprints: dict = {}
        fresh: list[PhotoRecord] = []
        for record in records:
            key = str(record.path)
            cached = self._fingerprint_cache.get(key)
            if cached is not None:
                try:
                    stat = record.path.stat()
                except OSError:
                    stat = None
                if stat is not None and cached[0] == (stat.st_mtime, stat.st_size):
                    fingerprints[key] = cached[1]
                    continue
            fresh.append(record)

        if fresh:
            computed = compute_fingerprints(fresh)
            for record in fresh:
                fingerprint = computed.get(str(record.path))
                if fingerprint is None:
                    continue
                try:
                    stat = record.path.stat()
                    stamp = (stat.st_mtime, stat.st_size)
                except OSError:
                    stamp = None
                self._fingerprint_cache[str(record.path)] = (stamp, fingerprint)
                fingerprints[str(record.path)] = fingerprint

        if not fingerprints:
            # 没有缩略图就退化成只用序号/目录/人工确认三类证据
            return EvidenceIndex(located, place_resolver=self.place_resolver)
        return EvidenceIndex(
            located, fingerprints=fingerprints, place_resolver=self.place_resolver
        )

    def _candidates_for(
        self,
        record: PhotoRecord,
        timeline: tuple[list[float], list[PhotoRecord]],
        evidence: EvidenceIndex | None,
        ai_places: list[tuple[float, float, str]] | None = None,
        *,
        skip_place_name: bool = False,
    ) -> list:
        """给一张待确认照片算候选位置。

        时间可信时用时间推断（原来的路径）；时间不可信时以证据推断为主，
        时间推断只作补充。

        `ai_places` 是 AI 猜的地名（已解析成 WGS-84 坐标），
        作为独立依据类型的候选参与排序。

        `skip_place_name`：跳过目录名地名的外网 geocode（待确认视频用）。
        浅拷贝 evidence 只为关掉 resolver，by_folder 等索引共享只读引用，
        不影响其它记录。
        """
        candidates: list = []
        if evidence is None:
            candidates = suggest_sorted(timeline, record)
        else:
            if skip_place_name:
                evidence = copy(evidence)
                evidence.place_resolver = None
            info = record.source_info
            time_usable = info is None or info.time_trust.usable
            if time_usable:
                candidates = evidence.suggest(record, timeline=timeline)
            else:
                # 时间不可信：只用非时间证据
                candidates = evidence.suggest(record, timeline=None)

        for lat, lon, name in ai_places or []:
            candidates.append(
                Candidate(
                    lat=lat,
                    lon=lon,
                    source_name=f"AI 识别「{name}」",
                    delta_seconds=0.0,
                    confidence="可能",
                    kind="ai_name",
                )
            )
        if not candidates:
            return []
        # 合并近点：AI 猜的地名与目录名地名可能指向同一个地方，
        # 列成两条只会让用户多点一次。
        return merge_near_candidates(candidates)

    def _reindex(
        self,
        located: list[PhotoRecord],
        pending: list[tuple[PhotoRecord, str]],
        names: dict[str, str] | None = None,
    ) -> None:
        """整理出前端要的行数据，并给待确认的照片算出候选位置。

        names 是「路径 → 资源名」的现成映射（entries 里就有）：
        不用再对每张照片跑一次 resolve() 去算哈希。

        **调用方必须已经持有 self._lock**（_commit_partial / apply_sidecars
        都在锁内调它）。但这里的重活——算证据索引、算候选位置——
        要好几秒，锁被占着的话所有 HTTP 请求（rows_snapshot 也要这把锁）
        全部排队，页面就一片空白（2026-12-18 实测 /api/photos 21.9 秒）。

        所以分成两段：**重活在锁外算，行数据在锁内一次性换上**。
        """
        names = names or {}
        located.sort(key=_sort_key)
        rows: list[dict] = []
        sources: dict[str, Path] = {}
        for record in located:
            key = str(record.path)
            name = names.get(key) or asset_key(record.path)
            sources[name] = record.path
            row = photo_row(
                record,
                self.assets_dir,
                coord_system=self.coord_system,
                original="",
                prefix=ASSET_PREFIX,
            )
            row["key"] = name
            # 照片所在文件夹：导入对话框拿它当默认目标目录，
            # 让新照片落进这一簇本来就在的那个相册
            row["folder"] = self._folder_label(record)
            # 大图由服务端按需转码，不落盘
            row["full"] = f"{ASSET_PREFIX}/full/{name}"
            row["original"] = f"api/original/{name}"
            # 视频播放用绝对路径：引擎页面在 /map/<engine> 下，相对路径会解析错
            row["media"] = f"/api/transcode/{name}"
            row["livp_media"] = f"/api/livp/{name}" if record.livp else ""
            try:
                row["size"] = record.path.stat().st_size
            except OSError:
                row["size"] = 0
            rows.append(row)

        # 已定位照片按时间排一次序，给所有待确认照片复用，
        # 否则每张都要重排一遍，几千张的目录会卡上几分钟
        timeline = prepare_timeline(located)
        # 不依赖时间的证据索引：序号、图像副本、目录、人工确认回流。
        # 时间不可信的照片（截图/转发件）靠这些证据定位。
        evidence = self._build_evidence(located, pending)
        pending_rows: list[dict] = []
        for record, name in sorted(pending, key=lambda item: _sort_key(item[0])):
            sources[name] = record.path
            candidates = self._candidates_for(
                record, timeline, evidence, self._ai_suggestions.get(name),
                # 待确认视频跳过目录名地名解析（外网 geocode）：184 个视频逐张
                # 撞 nominatim（6 秒超时）实测把启动卡在 4488/4676 好几分钟。
                # 只禁用 place_name 这一类候选，folder/sequence/duplicate 等
                # 本地证据照常算（夹具 VID_3001 的「同目录」候选必须保留）。
                skip_place_name=record.kind == "video",
            )
            row = photo_row(
                record,
                self.assets_dir,
                coord_system=self.coord_system,
                original="",
                prefix=ASSET_PREFIX,
            )
            row["key"] = name
            row["status"] = "pending"
            row["folder"] = self._folder_label(record)
            row["full"] = f"{ASSET_PREFIX}/full/{name}"
            row["original"] = f"api/original/{name}"
            # 视频播放用绝对路径：引擎页面在 /map/<engine> 下，相对路径会解析错
            row["media"] = f"/api/transcode/{name}"
            row["livp_media"] = f"/api/livp/{name}" if record.livp else ""
            try:
                row["size"] = record.path.stat().st_size
            except OSError:
                row["size"] = 0
            # 候选给的是 WGS-84，跟同一行的 lat/lon 一样要换算到库基准，
            # 否则照片坐标和候选坐标会落在两个基准上。
            row["candidates"] = [
                _shift_candidate(c.to_dict(), self.coord_system) for c in candidates
            ]
            row["candidate"] = row["candidates"][0] if row["candidates"] else None
            pending_rows.append(row)

        self._mark_duplicate_copies(rows, pending_rows, evidence, located, pending)
        # 行数据算好了，返回给调用方在**锁内**换上：
        # 上面那些重活（证据索引、候选计算）不该占着锁。
        return _IndexResult(
            rows=rows,
            pending=pending_rows,
            sources=sources,
            located=list(located),
            pending_records=[record for record, _ in pending],
        )

    def _apply_index(self, result) -> None:
        """把算好的行数据换上（**必须在锁内调用**）。"""
        self._rows = result.rows
        self._pending = result.pending
        self._sources = result.sources
        self._located_records = result.located
        self._pending_records = result.pending_records
        self._records_by_key = {
            asset_key(record.path): record
            for record in list(result.located) + list(result.pending_records)
        }
        # 行内容换了，缓存里那份就不能再用了
        self._rows_token += 1
        self._rows_ready = True

    def _mark_duplicate_copies(
        self,
        rows: list[dict],
        pending_rows: list[dict],
        evidence: EvidenceIndex | None,
        located: list[PhotoRecord],
        pending: list[tuple[PhotoRecord, str]],
    ) -> None:
        """给同一张图的多个副本打标记。

        标记是**非破坏性**的：所有行都还在，只是副本多带两个字段——
        `dup_of`（代表行的 key）与 `dup_count`（副本数量）。
        前端据此把副本折叠起来显示，展开后仍能看到全部。

        只在**同一类里**找副本（已定位的归已定位的，待确认的归待确认的）：
        一张有 GPS 的照片与它没 GPS 的副本**不是重复**——那个副本
        正是需要靠前者来定位的，折叠掉等于把线索藏起来了。

        记录从参数传入而不是读实例属性：_reindex 现在可能跑在锁外，
        实例上的还是上一轮的记录（2026-12-18）。
        """
        if not self.dedupe_copies or evidence is None:
            return

        # 前端行里没有原始路径，只有资源名（key）；
        # 指纹是按路径存的，所以先建「key → 路径」的映射。
        key_to_path = {
            asset_key(record.path): str(record.path)
            for record in list(located) + [r for r, _ in pending]
        }

        for group_rows in (rows, pending_rows):
            by_path: dict[str, dict] = {}
            for row in group_rows:
                path = key_to_path.get(row.get("key"))
                if path:
                    by_path[path] = row
            if len(by_path) < 2:
                continue

            groups = group_duplicate_images(
                {
                    path: evidence.fingerprints[path]
                    for path in by_path
                    if path in evidence.fingerprints
                }
            )
            for representative_path, member_paths in groups.items():
                representative = by_path.get(representative_path)
                if representative is None:
                    continue
                count = len(member_paths)
                representative["dup_count"] = count
                for member_path in member_paths:
                    member = by_path.get(member_path)
                    if member is None:
                        continue
                    member["dup_of"] = representative.get("key")
                    member["dup_count"] = count

    def rows(self, coord_system: str | None = None) -> dict:
        """返回前端要的照片数据。

        坐标基准不同要重新换算（百度是 BD-09，其余是 WGS-84）。
        """
        return self.rows_snapshot(coord_system)[2]

    def rows_stamp(self) -> tuple[int, int]:
        """只取版本号与数据代号，不拷贝任何行。

        给「内容没变就短路」的轮询用：几千张照片时，连 ``rows_snapshot``
        里那两份列表拷贝都要几毫秒，每两秒做一次纯属浪费。
        两个值在同一把锁里取，保证看到的是同一时刻的状态。
        """
        with self._lock:
            return self._version, self._rows_token

    def rows_snapshot(self, coord_system: str | None = None) -> tuple[int, int, dict]:
        """取照片数据，同时给出版本号与数据代号。

        - 版本号（version）：库结构变了就加一，决定分组要不要重算；
        - 数据代号（token）：行内容有任何变化就加一（包括只换了缩略图
          这种不动结构的小事），决定缓存能不能复用。

        两者都在同一把锁里取，前端拿版本号判断「要不要重画」，
        拿数据代号判断「序列化结果还能不能复用」。
        """
        system = coord_system or self.coord_system
        with self._lock:
            version = self._version
            token = self._rows_token
            if system == self.coord_system:
                return (
                    version,
                    token,
                    {"photos": list(self._rows), "pending": list(self._pending)},
                )
            # 非库基准：换算一次就缓存起来。
            # 页面上几个引擎各轮询一次，一轮就是几千行拷贝+换算，
            # 每 2 秒重算一遍纯属浪费。
            cached = self._shifted_cache.get(system)
            if cached is not None and cached[0] == token:
                return version, token, {"photos": list(cached[1]), "pending": list(cached[2])}
            photos = [_shift_row(row, system, self.coord_system) for row in self._rows]
            pending = [
                _shift_pending(row, system, self.coord_system) for row in self._pending
            ]
            self._shifted_cache[system] = (token, photos, pending)
            return version, token, {"photos": list(photos), "pending": list(pending)}

    def rows_delta(
        self,
        coord_system: str | None = None,
        known: dict[str, str] | None = None,
    ) -> tuple[int, int, dict]:
        """算相对客户端已有内容的增量。

        几千张照片的完整 JSON 有好几 MB，前端每两秒轮询一次，
        就算内容没变也要来回传一遍。这里让客户端带上它已经收到的
        （key → 内容摘要），服务端只回「变了」的和「没了的」。

        参数
        ----
        known
            客户端手上已有的 ``{key: 摘要}``。``None`` 表示客户端什么都不知道，
            这时按全量返回（首次加载就是这种情况）。

        返回
        ----
        ``(version, token, payload)``，payload 里：

        - ``changed``：内容变了的行（新增的也在里面）
        - ``removed``：客户端有、现在没了的 key
        - ``photos`` / ``pending``：仅在 ``known`` 为 ``None``（全量）时才有
        """
        system = coord_system or self.coord_system
        version, token, data = self.rows_snapshot(system)

        if known is None:
            # 客户端什么都不知道：给全量，顺带把每行的摘要给出去，
            # 客户端存下来就能用增量了
            digests: dict[str, str] = {}
            for rows in (data["photos"], data["pending"]):
                for row in rows:
                    key = str(row.get("key") or "")
                    if key:
                        digests[key] = _row_digest(row)
            return version, token, {
                "photos": data["photos"],
                "pending": data["pending"],
                "changed": [],
                "removed": [],
                "digests": digests,
            }

        current: dict[str, str] = {}
        changed: list[dict] = []
        for kind, rows in (("photo", data["photos"]), ("pending", data["pending"])):
            for row in rows:
                key = str(row.get("key") or "")
                if not key:
                    continue
                digest = _row_digest(row)
                current[key] = digest
                if known.get(key) != digest:
                    # 把摘要一并带上：客户端照着存，下次直接当 known 传回来。
                    # 客户端不必自己实现摘要算法 —— 两边算法不一致就会一直判定「有变化」。
                    changed.append(dict(row, digest=digest))

        removed = [key for key in known if key not in current]
        return version, token, {
            "changed": changed,
            "removed": removed,
            "digests": current,
        }

    def source_of(self, name: str) -> Path | None:
        with self._lock:
            return self._sources.get(name)
    def position_of(self, name: str) -> tuple[float, float] | None:
        """某张照片当前的位置（WGS-84）；没有位置时返回 None。

        待确认的照片在记录里的坐标是占位的 (0, 0)，不能当成真的位置，
        否则「整簇平移」会把它们写到赤道附近去。
        """
        with self._lock:
            record = self._records_by_key.get(name)
        if record is None or record.source == "none":
            return None
        return record.lat, record.lon

    def groups(self, coord_system: str | None = None) -> list[dict]:
        """按拍摄时间把照片聚成簇，并给出簇级别的位置推断。

        这是「规模化确定位置」的基础：一次出行里的照片本来就成簇，
        簇内前后夹着的已定位照片可以插值出一个更准的点。
        """
        system = coord_system or self.coord_system
        with self._lock:
            cached = self._groups_cache.get(system)
            if cached is not None and cached[0] == self._version:
                return list(cached[1])
            version = self._version
            located = list(self._located_records)
            pending = list(self._pending_records)

        # 视频不参与照片的定位推断：容器时间与 EXIF 本地时间的时区口径不同，
        # 混进时间轴会让照片的候选位置算偏
        located = [record for record in located if record.kind != "video"]

        result = []
        for group in _server_dep("build_groups")(located, pending):
            guess = infer(group, located_all=located)
            item = {
                "id": group.id,
                "start": group.start.strftime("%Y-%m-%d %H:%M:%S") if group.start else "",
                "end": group.end.strftime("%Y-%m-%d %H:%M:%S") if group.end else "",
                "count": group.count,
                "photo_count": group.photo_count,
                "video_count": group.video_count,
                "pending_count": group.pending_count,
                "members": [asset_key(photo.path) for photo in group.photos],
                "located_members": [asset_key(photo.path) for photo in group.located],
                "pending_members": [asset_key(photo.path) for photo in group.pending],
                "thumb": self._thumb_url(group.photos[0]) if group.photos else "",
                # 照片所在文件夹：待确认照片大多没有坐标，文件夹是最可靠的
                # 「同一地点（相册）」信号，侧栏按它合并分组
                "folder": self._folder_label(group.photos[0]) if group.photos else "",
                "guess": None,
            }
            if guess is not None:
                lat, lon = coords.convert(
                    guess.lat, guess.lon, system, source=coords.WGS84
                )
                data = guess.to_dict()
                data["lat"] = round(lat, 7)
                data["lon"] = round(lon, 7)
                item["guess"] = data
            result.append(item)

        with self._lock:
            # 推断要好几秒，库没变就直接复用（版本号变了才重算）
            if version == self._version:
                self._groups_cache[system] = (version, result)
        return list(result)

    def _folder_label(self, record: PhotoRecord) -> str:
        """照片所在文件夹（相对照片根目录），根目录本身返回空串。

        多个照片目录时前缀根目录名，免得两个目录下的同名子文件夹混在一起。
        """
        for root in self.roots:
            try:
                relative = record.path.parent.relative_to(root)
            except ValueError:
                continue
            text = "" if str(relative) == "." else str(relative)
            if len(self.roots) == 1:
                return text
            label = self._root_labels.get(root, root.name)
            return f"{label}/{text}" if text else label
        return record.path.parent.name

    def _thumb_url(self, record: PhotoRecord) -> str:
        """缩略图在页面上的 URL。"""
        return self._asset_url(record.thumbnail) if record.thumbnail else ""

    def _asset_url(self, path: Path | None) -> str:
        """把派生资源路径转成页面里的 URL（/files/...）。"""
        if not path:
            return ""
        try:
            relative = Path(path).relative_to(self.assets_dir.parent).as_posix()
        except ValueError:
            return Path(path).as_posix()
        _, _, rest = relative.partition("/")
        return f"{ASSET_PREFIX}/{rest}" if rest else ""

    def record_for(self, key: str) -> PhotoRecord | None:
        with self._lock:
            return self._records_by_key.get(key)

    def set_video_thumb(self, key: str, thumb: Path, marker: Path) -> bool:
        """前端截帧上传后更新内存里的缩略图；不动 version（避免触发分组重算）。"""
        with self._lock:
            record = self._records_by_key.get(key)
            if record is None:
                return False
            updated = replace(record, thumbnail=thumb, marker=marker)
            self._records_by_key[key] = updated
            self._located_records = [
                updated if item.path == updated.path else item
                for item in self._located_records
            ]
            for row in self._rows:
                if row.get("key") == key:
                    row["thumb"] = self._asset_url(thumb)
                    row["marker"] = self._asset_url(marker)
            # 索引缓存里的记录也要同步，否则下次 _rebuild 复用旧 entry，
            # 缩略图又会从行里消失（文件还在，只是记录不知道）
            entry = self._entries.get(str(updated.path))
            if entry is not None:
                entry["record"] = updated
            # 行内容变了：版本号不动（不触发分组重算），但缓存要失效
            self._rows_token += 1
            return True


def _shift_candidate(candidate: dict, target: str, source: str = coords.WGS84) -> dict:
    """把一个候选位置的坐标换算到目标基准。"""
    moved = dict(candidate)
    lat, lon = coords.convert(candidate["lat"], candidate["lon"], target, source=source)
    moved["lat"] = round(lat, 7)
    moved["lon"] = round(lon, 7)
    return moved


def _shift_row(row: dict, system: str, source: str = coords.WGS84) -> dict:
    """把一行照片的坐标换算到另一个基准。

    行里的坐标已经是库基准（self.coord_system）了，所以要带上 source，
    否则会把已经偏移过的值当成 WGS-84 再偏一次。
    """
    moved = dict(row)
    lat, lon = coords.convert(row["lat"], row["lon"], system, source=source)
    moved["lat"] = round(lat, 7)
    moved["lon"] = round(lon, 7)
    return moved


def _shift_pending(row: dict, system: str, source: str = coords.WGS84) -> dict:
    """把待确认照片的候选坐标换算到另一个基准。"""
    moved = dict(row)
    candidates = []
    for candidate in row.get("candidates") or []:
        item = dict(candidate)
        lat, lon = coords.convert(item["lat"], item["lon"], system, source=source)
        item["lat"] = round(lat, 7)
        item["lon"] = round(lon, 7)
        candidates.append(item)
    moved["candidates"] = candidates
    moved["candidate"] = candidates[0] if candidates else None
    return moved
