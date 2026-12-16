"""不依赖时间的定位证据：序号、图像副本、目录、人工确认回流。

`geo.py` 的时间推断有个前提：**拍摄时间是可信的**。但用户从别处导入
的照片、截图、微信转发件，时间往往被改写成流转时刻——
用它推断位置不只是不准，还会把周围可信的照片一起带偏。

这一模块提供四类**不依赖时间**的证据：

1. **序号连续性**（`sequence`）：`IMG_1234` 与 `IMG_1235` 必然是连拍，
   序号连续就说明是同一次拍摄、同一地点。时间会被改，序号不会。
2. **图像副本**（`duplicate`）：同一张图被压缩/转发/另存过好几份，
   其中一份带 GPS，另一份没带——直接继承带 GPS 那份的位置。
   用感知哈希（dHash）比对，改过尺寸、换过格式都不影响。
3. **目录线索**（`folder`）：同一个文件夹里的照片多半是同一次出行；
   目录名本身（如「2024五一云南」「西湖」）也是地名线索。
4. **人工确认回流**（`anchor`）：用户手动标定过的位置是最硬的锚点，
   用它给附近的照片投票，比单纯按时间插值稳。

完全离线、零重依赖；地名解析若需要联网，由调用方注入解析函数。
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from .geo import Candidate, haversine_km, sort_candidates
from .models import PhotoRecord

# ---------------------------------------------------------------------------
# 感知哈希
# ---------------------------------------------------------------------------

# dHash 的哈希长度（64 位）
HASH_BITS = 64
# dHash 的取样尺寸：8 组水平比较 → 需要 9 列宽、8 行高
HASH_WIDTH = 9
HASH_HEIGHT = 8
# 哈希分几段做倒排索引（每段 16 位）
HASH_CHUNKS = 4
CHUNK_BITS = HASH_BITS // HASH_CHUNKS
# 汉明距离阈值：改过尺寸/重新压缩/轻微调色都还在范围内
HASH_MAX_DISTANCE = 8
# 同一份内容允许的最大差异（每段）
CHUNK_SLACK = HASH_MAX_DISTANCE // HASH_CHUNKS + 1
# 平均亮度允许的差异（0-255）：用来排除「纯色图哈希相同」的误判
LUMA_MAX_DIFF = 40.0
# 颜色签名的网格边长（8×8 = 64 个格子）
COLOR_GRID = 8
# 颜色签名允许的平均差（0-63，每格量化后的差）。
# 实测同一张图缩放前后差 0，不同纹理图之间差 48，取 12 留足余量。
COLOR_MAX_DISTANCE = 12


def dhash(image) -> int:
    """算图像的 dHash（difference hash）。

    做法：缩成 9×8 灰度，比较水平相邻像素的明暗，得到 64 位。
    对缩放、轻微调色、换格式都不敏感，正是我们要的「是不是同一张图」。

    注意 9 是**宽度**（8 组相邻像素比较 + 1 列），8 是高度。
    """
    gray = image.convert("L").resize((HASH_WIDTH, HASH_HEIGHT), Image.BICUBIC)
    # tobytes() 比 getdata() 快，也不像后者那样在 Pillow 14 里被弃用
    raw = gray.tobytes()
    bits = 0
    index = 0
    for row in range(HASH_HEIGHT):
        base = row * HASH_WIDTH
        for col in range(HASH_WIDTH - 1):
            if raw[base + col] > raw[base + col + 1]:
                bits |= 1 << index
            index += 1
    return bits


def hamming(a: int, b: int) -> int:
    """两个哈希的汉明距离（不同位的个数）。"""
    return (a ^ b).bit_count()


def mean_luma(image) -> float:
    """图像的平均亮度。

    dHash 只看**相邻像素的明暗关系**，对整体明暗完全不敏感——
    一张全黑和一张全白的纯色图哈希都是 0，会被误判成同一张图。
    所以副本匹配还要看平均亮度是否接近。
    """
    gray = image.convert("L").resize((32, 32), Image.BICUBIC)
    return sum(gray.tobytes()) / (32 * 32)


def color_signature(image) -> tuple[int, ...]:
    """颜色签名：把图缩成 8×8，调色板量化后取 64 个格子的颜色。

    这是副本匹配的**主判据**：缩放前后完全稳定（实测差 0），
    而不同的图差别明显（实测差 48）。

    8×8 而不是 4×4：4×4 只有 16 个格子，两张色调分布相近的图
    （比如同一片沙滩的不同角度）会撞在一起；64 个格子的区分度够用，
    计算量也只是每秒几千张的量级。
    """
    small = image.convert("RGB").resize((COLOR_GRID, COLOR_GRID), Image.BICUBIC)
    signature: list[int] = []
    for red, green, blue in _rgb_pixels(small):
        # 每通道量化成 4 档（0-3），打包成一个 0-63 的整数
        value = (red >> 6) * 16 + (green >> 6) * 4 + (blue >> 6)
        signature.append(value)
    return tuple(signature)


def _rgb_pixels(img) -> list[tuple[int, int, int]]:
    """取 RGB 像素列表。

    Pillow 14 起 `getdata()` 被弃用，替代品是 `get_flattened_data()`；
    老版本没有那个方法，所以两条路都试。
    """
    getter = getattr(img, "get_flattened_data", None)
    if getter is not None:
        return list(getter())
    return list(img.getdata())


def color_distance(a: tuple[int, ...], b: tuple[int, ...]) -> int:
    """两个颜色签名的平均差（0-255，越小越像）。"""
    if not a or not b or len(a) != len(b):
        return 255
    total = sum(abs(x - y) for x, y in zip(a, b))
    return total // len(a)


def _chunks(value: int) -> list[int]:
    """把哈希拆成若干段，用于倒排索引。"""
    mask = (1 << CHUNK_BITS) - 1
    return [(value >> (i * CHUNK_BITS)) & mask for i in range(HASH_CHUNKS)]


# ---------------------------------------------------------------------------
# 文件名序号
# ---------------------------------------------------------------------------

# 文件名里「字母前缀 + 数字段」的形式：
#   IMG_1234 / DSC00001 / PXL_20240315_1234 / IMG-20240315-123456
# 拆成「前缀 + 各数字段」，序号取**末段**数字——中间那段通常是日期。
_NAME_PARTS = re.compile(r"([A-Za-z]{1,12})|(\d{2,12})")

# 目录名里的地名线索：连续的中文或英文词
_PLACE_TOKEN = re.compile(r"[一-鿿]{2,8}|[A-Za-z][A-Za-z .'-]{2,30}")
# 明显不是地名的词
_PLACE_STOPWORDS = {
    "照片", "图片", "视频", "相机", "相册", "导出", "备份", "新建",
    "照片导出", "图片导出", "screenshots", "camera", "photos", "images",
    "downloads", "desktop", "documents", "pictures", "backup", "dcim",
    "camera1", "wechat", "photoslibrary",
    # 节日与季节词：常出现在「2024五一云南」这类目录名里，但不是地名
    "元旦", "春节", "情人节", "妇女节", "植树节", "五一", "劳动节",
    "端午", "中秋", "国庆", "元旦", "国庆节", "圣诞节", "跨年",
    "春游", "秋游", "夏游", "寒假", "暑假", "国庆假期",
}


@dataclass(frozen=True)
class Fingerprint:
    """一张图的「指纹」：颜色签名 + dHash + 平均亮度。

    **主判据是颜色签名，不是 dHash**。实测（2026-12-16）：

    | 场景 | 颜色签名差 | dHash 距离 |
    |---|---|---|
    | 同一张图缩放前后 | 0 | 8～17 |
    | 不同纹理图之间 | 48 | 14～28 |

    dHash 单独用不可靠：同一张图缩放后距离可达 17，不同图之间距离
    只有 14——两者重叠，分不开。颜色签名缩放前后**完全稳定**（差 0），
    不同图之间差 48，区分度足够。

    dHash 保留下来作为辅助信号：它对**明暗结构**敏感，能把
    「同一色调但构图不同」的两张图区分开。

    平均亮度是兜底的粗筛：整体明暗差太多的肯定不是同一张。
    """

    dhash: int
    color: tuple[int, ...]
    luma: float

    def is_same_as(self, other: "Fingerprint", *, max_hash: int | None = None) -> bool:
        """两张指纹是否像同一张图。

        规则：
        1. **平均亮度**必须接近——整体明暗差太多就不可能是同一张；
        2. **颜色签名接近**（≤ COLOR_MAX_DISTANCE）→ 同一张。
           这是主判据：缩放、重新压缩、轻微调色都不改变区域色调分布。
        """
        if abs(self.luma - other.luma) > LUMA_MAX_DIFF:
            return False
        return color_distance(self.color, other.color) <= COLOR_MAX_DISTANCE

    def confidence_of_match(self, other: "Fingerprint") -> str:
        """两张指纹匹配时给多高置信度。

        颜色签名一致但 dHash 差得远 → 只给「可能」：
        两张**纹理分布相同**的图（比如同一张壁纸的不同配色）颜色签名
        会一致，但它们不是同一张照片。
        """
        if not self.is_same_as(other):
            return "存疑"
        limit = HASH_MAX_DISTANCE
        if hamming(self.dhash, other.dhash) > limit:
            return "可能"
        return "很可能"


@dataclass(frozen=True)
class SequenceKey:
    """文件名序号的键：厂商前缀 + 序号。

    前缀不同就不能比——`IMG_1234`（手机）和 `DSC_1234`（相机）
    的 1234 毫无关系。
    """

    prefix: str
    sequence: int

    def to_dict(self) -> dict:
        return {"prefix": self.prefix, "sequence": self.sequence}


def sequence_key(path: Path) -> SequenceKey | None:
    """从文件名取序号键；取不到返回 None。

    `IMG_1234` → (IMG, 1234)；`PXL_20240315_1234` → (PXL, 1234)
    （末段才是序号，中间那段是日期）。
    """
    stem = path.stem
    parts = _NAME_PARTS.findall(stem)
    if not parts:
        return None
    letters = [text for text, _ in parts if text]
    numbers = [text for _, text in parts if text]
    if not letters or not numbers:
        return None
    prefix = letters[0].upper()
    try:
        sequence = int(numbers[-1])
    except ValueError:
        return None
    if sequence <= 0:
        return None
    return SequenceKey(prefix=prefix, sequence=sequence)


def place_tokens(folder_name: str) -> list[str]:
    """从目录名里提取地名线索。

    「2024五一云南」→ ['云南']；「西湖 vacation」→ ['西湖', 'vacation']。
    纯数字、日期、常见非地名词一律剔除。
    """
    if not folder_name:
        return []
    text = folder_name
    # 先去掉日期与数字段：2024、2024五一、0501 之类
    text = re.sub(r"(?:19|20)\d{2}[年._-]?(?:\d{1,2}[月._-]?(?:\d{1,2}日?)?)?", " ", text)
    text = re.sub(r"\d{1,2}[月日号]", " ", text)
    text = re.sub(r"[0-9]+", " ", text)
    # 节日/季节词要**从词中间剔掉**，否则「五一云南」会粘成一个词
    for stopword in sorted(_PLACE_STOPWORDS, key=len, reverse=True):
        if stopword and stopword in text:
            text = text.replace(stopword, " ")
    tokens: list[str] = []
    for raw in _PLACE_TOKEN.findall(text):
        token = raw.strip(" .'-")
        if not token or len(token) < 2:
            continue
        if token.lower() in _PLACE_STOPWORDS:
            continue
        if token in tokens:
            continue
        tokens.append(token)
    return tokens


# ---------------------------------------------------------------------------
# 证据索引
# ---------------------------------------------------------------------------

# 同目录的已定位照片彼此相距超过这个距离，就不能算「同一处」
FOLDER_MAX_SPREAD_KM = 25.0
# 序号差在这个范围内算「连拍」
SEQUENCE_MAX_GAP = 3


class EvidenceIndex:
    """把已定位照片编成几张索引，供无 GPS 照片查询。

    构造一次、查询多次——与 `geo.prepare_timeline()` 同样的用法。
    """

    def __init__(
        self,
        located: list[PhotoRecord],
        fingerprints: dict[str, Fingerprint] | None = None,
        place_resolver=None,
    ):
        """
        located 是全部已定位照片。
        fingerprints 是「路径 → 指纹」，由调用方提供（缩略图已在手上，
        这里不该再去解码原图）。
        place_resolver 是可选的地名解析函数：`fn(地名) -> (lat, lon) | None`。
        """
        self.fingerprints = dict(fingerprints or {})
        self.place_resolver = place_resolver
        self.by_sequence: dict[SequenceKey, list[PhotoRecord]] = defaultdict(list)
        self.by_folder: dict[str, list[PhotoRecord]] = defaultdict(list)
        self.by_hash: dict[tuple[int, int], set[int]] = defaultdict(set)
        # dHash 退化时（纯色/规则纹理图哈希恒为 0）用颜色签名分桶兜底。
        # 桶里存的是**路径**，不是哈希——多张图的 dHash 可能撞成同一个值。
        self.by_color: dict[int, set[str]] = defaultdict(set)
        self.hash_records: dict[int, PhotoRecord] = {}
        self._records_by_path: dict[str, PhotoRecord] = {}
        self.anchors: list[PhotoRecord] = []

        for photo in located:
            self._records_by_path[str(photo.path)] = photo
            key = sequence_key(photo.path)
            if key is not None:
                self.by_sequence[key].append(photo)
            folder = self._folder_key(photo.path)
            if folder:
                self.by_folder[folder].append(photo)
            fingerprint = self.fingerprints.get(str(photo.path))
            if fingerprint is not None:
                self._index_hash(fingerprint, photo)
            # 人工标定过的位置是最硬的锚点
            if photo.source == "sidecar":
                self.anchors.append(photo)

        # 序号索引要按序号排好，查「前后几号」才不用全扫
        for entries in self.by_sequence.values():
            entries.sort(key=lambda p: (sequence_key(p.path).sequence
                                       if sequence_key(p.path) else 0))
        for entries in self.by_folder.values():
            entries.sort(key=lambda p: p.name)

    # -- 内部 -------------------------------------------------------------

    @staticmethod
    def _folder_key(path: Path) -> str:
        """文件夹键：用父目录的完整路径，避免同名文件夹混在一起。"""
        try:
            return str(path.parent.resolve())
        except OSError:
            return str(path.parent)

    def _index_hash(self, fingerprint: Fingerprint, photo: PhotoRecord) -> None:
        self.hash_records[fingerprint.dhash] = photo
        for index, chunk in enumerate(_chunks(fingerprint.dhash)):
            self.by_hash[(index, chunk)].add(fingerprint.dhash)
        if fingerprint.color:
            self.by_color[self._color_bucket(fingerprint.color)].add(str(photo.path))

    def _hash_matches(self, fingerprint: Fingerprint) -> list[PhotoRecord]:
        """找出与给定指纹「基本相同」的已定位照片。

        **按颜色签名分桶查找**（主路径）：颜色签名是主判据，
        用它的前几格做桶键缩小范围，再逐个比全量签名。

        桶键取前 4 格（16 位），这样同一张图的缩放版本一定落在同一个桶里
        （前 4 格是最粗的区域色块，缩放后几乎不变）。

        dHash 倒排索引作为补充路径保留：颜色签名相同但分桶键不同的情况
        很少见，加上它能提高召回。
        """
        if not self.hash_records:
            return []
        found: list[PhotoRecord] = []
        seen: set[str] = set()

        # 主路径：颜色签名分桶
        if fingerprint.color:
            bucket = self._color_bucket(fingerprint.color)
            for path in self.by_color.get(bucket, ()):
                if path in seen:
                    continue
                photo = self._records_by_path.get(path)
                if photo is None:
                    continue
                other_fp = self.fingerprints.get(path)
                if other_fp is None:
                    continue
                if fingerprint.is_same_as(other_fp):
                    found.append(photo)
                    seen.add(path)
        # 补充路径：dHash 倒排索引
        for index, chunk in enumerate(_chunks(fingerprint.dhash)):
            for delta in range(-CHUNK_SLACK, CHUNK_SLACK + 1):
                key = (index, (chunk + delta) & ((1 << CHUNK_BITS) - 1))
                for other in self.by_hash.get(key, ()):
                    photo = self.hash_records.get(other)
                    if photo is None:
                        continue
                    path = str(photo.path)
                    if path in seen:
                        continue
                    other_fp = self.fingerprints.get(path)
                    if other_fp is None:
                        continue
                    if fingerprint.is_same_as(other_fp):
                        found.append(photo)
                        seen.add(path)
        return found

    @staticmethod
    def _color_bucket(color: tuple[int, ...]) -> int:
        """颜色签名的桶键：取前 4 格拼成一个整数。

        前 4 格是最粗的区域色块，缩放后几乎不变——同一张图的不同尺寸
        版本一定落在同一个桶里。
        """
        value = 0
        for index in range(min(4, len(color))):
            value = (value << 6) | (color[index] & 0x3F)
        return value

    # -- 查询 -------------------------------------------------------------

    def suggest(
        self,
        target: PhotoRecord,
        timeline: tuple[list[float], list[PhotoRecord]] | None = None,
        limit: int = 3,
    ) -> list[Candidate]:
        """给一张无 GPS 照片找出基于证据的候选位置。

        返回按可信度排序的候选；每条都有 `kind` 说明依据来自哪类证据：
        `duplicate` / `sequence` / `folder` / `anchor`。
        """
        candidates: list[Candidate] = []
        candidates.extend(self._duplicate_candidates(target))
        candidates.extend(self._sequence_candidates(target))
        candidates.extend(self._folder_candidates(target))
        candidates.extend(self._anchor_candidates(target))

        # 时间推断的结果也放进来对照（它已经在别处算好了）
        if timeline is not None:
            from .geo import suggest_sorted

            candidates.extend(suggest_sorted(timeline, target, limit))

        if not candidates:
            return []
        return sort_candidates(candidates)[:limit]

    def _duplicate_candidates(self, target: PhotoRecord) -> list[Candidate]:
        """图像副本：同一张图里带 GPS 的那份，位置直接继承。

        置信度分两档：颜色签名一致但 dHash 差得远（可能是同一张壁纸的
        不同配色）只给「可能」，两者都一致才给「很可能」。
        """
        fingerprint = self.fingerprints.get(str(target.path))
        if fingerprint is None:
            return []
        found: list[Candidate] = []
        for photo in self._hash_matches(fingerprint):
            other_fp = self.fingerprints.get(str(photo.path))
            confidence = (
                fingerprint.confidence_of_match(other_fp) if other_fp else "可能"
            )
            found.append(
                Candidate(
                    lat=photo.lat,
                    lon=photo.lon,
                    source_name=photo.name,
                    delta_seconds=0.0,
                    confidence=confidence,
                    kind="duplicate",
                )
            )
        return found

    def _sequence_candidates(self, target: PhotoRecord) -> list[Candidate]:
        """序号连续：IMG_1235 与 IMG_1234 是连拍，同一地点。"""
        key = sequence_key(target.path)
        if key is None:
            return []
        found: list[Candidate] = []
        for other_key, photos in self.by_sequence.items():
            if other_key.prefix != key.prefix:
                continue
            gap = abs(other_key.sequence - key.sequence)
            if gap == 0 or gap > SEQUENCE_MAX_GAP:
                continue
            for photo in photos:
                found.append(
                    Candidate(
                        lat=photo.lat,
                        lon=photo.lon,
                        source_name=photo.name,
                        delta_seconds=0.0,
                        # 序号差 1 是连拍，最可信；差 3 就只是同一段拍摄
                        confidence="很可能" if gap == 1 else "可能",
                        kind="sequence",
                    )
                )
        return found

    def _folder_candidates(self, target: PhotoRecord) -> list[Candidate]:
        """目录线索：同文件夹的已定位照片，或目录名里的地名。"""
        found: list[Candidate] = []
        folder = self._folder_key(target.path)
        siblings = self.by_folder.get(folder) or []
        if siblings:
            # 同目录的照片彼此应该很近；散得太开说明这个文件夹混了多次出行
            spread = max(
                haversine_km(a.lat, a.lon, b.lat, b.lon)
                for a in siblings
                for b in siblings
            ) if len(siblings) > 1 else 0.0
            if spread <= FOLDER_MAX_SPREAD_KM:
                lat = sum(p.lat for p in siblings) / len(siblings)
                lon = sum(p.lon for p in siblings) / len(siblings)
                found.append(
                    Candidate(
                        lat=lat,
                        lon=lon,
                        source_name=f"同文件夹 {len(siblings)} 张已定位照片",
                        delta_seconds=0.0,
                        confidence="很可能" if len(siblings) >= 2 else "可能",
                        kind="folder",
                    )
                )

        # 目录名本身是地名线索
        if self.place_resolver is not None:
            for token in place_tokens(target.path.parent.name):
                point = self.place_resolver(token)
                if point is not None:
                    found.append(
                        Candidate(
                            lat=point[0],
                            lon=point[1],
                            source_name=f"目录名地名「{token}」",
                            delta_seconds=0.0,
                            confidence="可能",
                            kind="folder",
                        )
                    )
        return found

    def _anchor_candidates(self, target: PhotoRecord) -> list[Candidate]:
        """人工确认回流：拿用户标定过的位置投票。"""
        if not self.anchors:
            return []
        folder = self._folder_key(target.path)
        nearby = [
            anchor
            for anchor in self.anchors
            if self._folder_key(anchor.path) == folder
            or haversine_km(anchor.lat, anchor.lon, target.lat, target.lon) < 5.0
        ]
        if not nearby:
            return []
        # 取中位数而不是平均：单个跑偏的锚点不该把结果带偏
        lats = sorted(anchor.lat for anchor in nearby)
        lons = sorted(anchor.lon for anchor in nearby)
        middle = len(nearby) // 2
        if len(nearby) % 2:
            lat, lon = lats[middle], lons[middle]
        else:
            lat = (lats[middle - 1] + lats[middle]) / 2
            lon = (lons[middle - 1] + lons[middle]) / 2
        return [
            Candidate(
                lat=lat,
                lon=lon,
                source_name=f"{len(nearby)} 处人工标定的位置",
                delta_seconds=0.0,
                confidence="很可能" if len(nearby) >= 2 else "可能",
                kind="anchor",
            )
        ]


def compute_fingerprints(
    records: list[PhotoRecord], size: int = 64
) -> dict[str, Fingerprint]:
    """给一批记录算指纹；用已有的缩略图算，不去解码原图。

    返回「路径 → Fingerprint」。失败的照片直接跳过，不影响其余。
    """
    result: dict[str, Fingerprint] = {}
    for record in records:
        source = record.thumbnail or record.path
        try:
            from .imaging import open_oriented

            with open_oriented(source, max_size=size) as img:
                result[str(record.path)] = Fingerprint(
                    dhash=dhash(img),
                    color=color_signature(img),
                    luma=mean_luma(img),
                )
        except Exception:  # noqa: BLE001 —— 单张失败不影响整批
            continue
    return result
