"""给没有 GPS 的照片推断可能的拍摄位置。

同一个目录里的照片通常出自同一次出行，按拍摄时间排开就是一条轨迹。
拿目标照片的拍摄时间去找最近的已定位照片，就能得到一个合理的猜测，
并且能说清楚这个猜测来自哪张照片、差多久。

完全离线，只用 EXIF（或文件名）里的时间，不联网、不识别画面内容。
"""

from __future__ import annotations

import bisect
import math
from dataclasses import dataclass
from datetime import datetime

from .models import PhotoRecord
from .sources import TimeTrust

# 相邻参考照片之间的最大时间间隔，超过就不给候选了
MAX_GAP_SECONDS = 24 * 3600

# 判定「很可能 / 可能 / 存疑」的时间差门槛
VERY_LIKELY = 30 * 60
LIKELY = 3 * 3600

# 插值候选的适用条件
INTERPOLATE_MAX_SPAN = 2 * 3600
INTERPOLATE_MAX_DISTANCE_KM = 50.0

EARTH_RADIUS_KM = 6371.0

# 候选的依据类型 → 给用户看的中文说明
#
# "median" 是**簇级**推断专用的依据（组内多张已定位照片的中位数，
# 见 groups.py），单张照片的候选里不会出现。
CANDIDATE_KIND_LABELS = {
    "neighbor": "时间邻近",
    "interpolated": "时间插值",
    "duplicate": "同一张图",
    "sequence": "连拍序号",
    "folder": "同目录",
    "place_name": "目录地名",
    "ai_name": "AI 识别地名",
    "anchor": "人工标定",
    "median": "组内中位数",
}

# 候选依据类型的**可靠度排序**（数字越小越可靠）。
#
# 排序不能只看置信度：时间插值与「同一张图」都是「很可能」，
# 但后者可能是巧合（两张不同的照片碰巧长得像），
# 前者是时间轴上的几何插值，更可靠。
CANDIDATE_KIND_RANKS = {
    "interpolated": 0,   # 时间插值：两点之间按时间线性推
    "neighbor": 1,       # 时间邻近：直接用最近那张的位置
    "duplicate": 2,      # 图像副本：同一张图，但可能是巧合
    "anchor": 3,         # 人工标定：用户自己点的，最可信但样本少
    "sequence": 4,       # 连拍序号
    "ai_name": 5,        # AI 识别地名：模型看了画面，比盲猜目录名有据
    "folder": 6,         # 同目录
    "place_name": 7,     # 目录地名：外网解析目录名里的词，可能指错地方
}

# 近点合并的半径（公里）。相距在这个范围内的候选其实是同一个地方，
# 列出来两条只会让用户多点一次。
#
# 定这个值参照两条链路各自的误差：
# * AI 猜的地名经地理编码落到的是**城市/景点中心**，本身就有几公里偏差；
# * 目录名地名同理（外网把「西湖」解析成景区中心）。
#
# 1 公里太紧——同一景点的两次编码能差好几公里，合并不掉；
# 25 公里太松——相邻的两个市会被并成一条，丢掉信息。
# 取 3 公里：既能并掉「同一个西湖」的两条，又不会把邻市并起来。
CANDIDATE_MERGE_KM = 3.0

# 候选依据类型 → 合并组。**只有同一组的候选才允许被合并**。
#
# 为什么分组：位置相近 ≠ 语义相同。
# 「时间插值」（两点之间按时间推）和「时间邻近」（直接用最近那张的位置）
# 可能落在同一个点，但它们回答的是不同的问题——用户看到
# 「跟 IMG_0001 同一张」和「跟 IMG_0001 相隔 5 分钟」是有意义的区别，
# 合并掉就丢了依据。
#
# 而「AI 识别地名」和「目录名地名」都是**外网把一个词解析成坐标**，
# 同一个词（西湖）经两条链路会落到几乎同一个点——这才是真重复，
# 也是唯一需要合并的一组。
#
# 其余每种依据各成一组（同组不同 kind 的也就这两种），
# 组内同 kind 本来就不合并，所以实际效果是「只有地名那两条会并」。
CANDIDATE_MERGE_GROUPS = {
    "place_name": "place",
    "ai_name": "place",
    "neighbor": "time_neighbor",
    "interpolated": "time_interpolated",
    "duplicate": "image",
    "sequence": "sequence",
    "folder": "folder",
    "anchor": "anchor",
}

# 这些 kind **允许**同 kind 合并。
#
# 默认同 kind 不合并：一条链路的多个采样（如时间轴上的邻居A、邻居B）
# 可能代表不同位置，并掉会丢信息。
#
# 但地名这一组不一样：AI 一次给出「西湖」「断桥」两个名字，
# 若两个名字解析到同一个点，就是同一个地方——列成两条毫无意义。
# 目录名地名同理（一个目录名抽出多个 token，指向同一处）。
CANDIDATE_SAME_KIND_MERGE = {
    "ai_name": True,
    "place_name": True,
}


def sort_candidates(candidates: list[Candidate]) -> list[Candidate]:
    """给候选排序：先看置信度，再看依据可靠度，最后看时间差。"""
    candidates.sort(
        key=lambda c: (
            c.confidence != "很可能",
            CANDIDATE_KIND_RANKS.get(c.kind, 9),
            c.delta_seconds,
        )
    )
    return candidates


@dataclass(frozen=True)
class Candidate:
    """一个候选拍摄位置。"""

    lat: float
    lon: float
    source_name: str
    delta_seconds: float
    confidence: str
    kind: str = "neighbor"

    def to_dict(self) -> dict:
        return {
            "lat": round(self.lat, 7),
            "lon": round(self.lon, 7),
            "source_name": self.source_name,
            "delta_seconds": round(self.delta_seconds),
            "confidence": self.confidence,
            "kind": self.kind,
            "kind_label": CANDIDATE_KIND_LABELS.get(self.kind, self.kind),
        }


def _stamp(value: datetime) -> float:
    """时间戳。

    排序与算时间差都用它，而不是直接比较 datetime——
    不同相机的 EXIF 时间可能一个带时区一个不带，
    那种情况下 `a < b` 会抛 TypeError，
    异常一路冒到 PhotoLibrary.refresh()，整个库就停止更新了。
    """
    try:
        return value.timestamp()
    except (OverflowError, OSError, ValueError):
        return 0.0


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """两点间的球面距离（公里）。"""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))


def merge_near_candidates(
    candidates: list[Candidate], max_km: float = CANDIDATE_MERGE_KM
) -> list[Candidate]:
    """把**同一组**里相距很近的候选并成一条。

    为什么需要：「AI 识别地名」和「目录名地名」是两条独立链路，
    但它们都是「外网把一个词解析成坐标」——同一个词（西湖）经两条链路
    会落到几乎同一个点，列出来是两条，用户得自己分辨哪条对。

    合并规则：
    * **只合并同一组**（`CANDIDATE_MERGE_GROUPS`）。位置相近不等于
      语义相同——「同一张图」和「时间邻近」可能落在同一个点，
      但它们回答的是不同的问题，合并掉就丢了依据。
    * 保留组内**可靠度更高**的那条（`CANDIDATE_KIND_RANKS`），
      另一条的信息并进它的 ``source_name``，让用户知道有多个依据指向这里。
    * 同组同 kind（同一链路的多个采样）不合并——它们本来就能代表不同位置。
    """
    if len(candidates) < 2:
        return list(candidates)

    # 先排序，让「可靠度更高」的那条排在前面
    ordered = sort_candidates(list(candidates))
    kept: list[Candidate] = []
    for candidate in ordered:
        group = CANDIDATE_MERGE_GROUPS.get(candidate.kind)
        merged_into = None
        for index, existing in enumerate(kept):
            existing_group = CANDIDATE_MERGE_GROUPS.get(existing.kind)
            if group is None or existing_group != group:
                continue
            # 同一链路的多个采样一般不合并（邻居A 与邻居B 可能是两个地方），
            # 但「地名」这一组例外：AI 猜的「西湖」和「断桥」若落到同一点，
            # 就是同一个地方，该并成一条。
            if existing.kind == candidate.kind and not CANDIDATE_SAME_KIND_MERGE.get(candidate.kind):
                continue
            if haversine_km(existing.lat, existing.lon, candidate.lat, candidate.lon) <= max_km:
                merged_into = index
                break
        if merged_into is None:
            kept.append(candidate)
            continue
        existing = kept[merged_into]
        kept[merged_into] = Candidate(
            lat=existing.lat,
            lon=existing.lon,
            source_name=f"{existing.source_name}（另有依据：{candidate.source_name}）",
            delta_seconds=existing.delta_seconds,
            confidence=existing.confidence,
            kind=existing.kind,
        )
    return kept


def _confidence(delta_seconds: float) -> str:
    if delta_seconds <= VERY_LIKELY:
        return "很可能"
    if delta_seconds <= LIKELY:
        return "可能"
    return "存疑"


def confidence_of(delta_seconds: float) -> str:
    """按时间差给出置信度档位（很可能 / 可能 / 存疑）。"""
    return _confidence(delta_seconds)


def _same_day(a: datetime, b: datetime) -> bool:
    return a.date() == b.date()


def _interpolate(
    before: PhotoRecord, after: PhotoRecord, target_time: datetime
) -> tuple[float, float] | None:
    """目标照片夹在两张已定位照片之间时，按时间线性插值出位置。"""
    span = (after.taken_at - before.taken_at).total_seconds()
    if span <= 0 or span > INTERPOLATE_MAX_SPAN:
        return None
    distance = haversine_km(before.lat, before.lon, after.lat, after.lon)
    if distance > INTERPOLATE_MAX_DISTANCE_KM:
        return None
    ratio = (target_time - before.taken_at).total_seconds() / span
    ratio = min(1.0, max(0.0, ratio))
    return (
        before.lat + (after.lat - before.lat) * ratio,
        before.lon + (after.lon - before.lon) * ratio,
    )


def interpolate_position(
    before: PhotoRecord, after: PhotoRecord, target_time: datetime
) -> tuple[float, float] | None:
    """按时间在两张已定位照片之间插值出位置。

    跨度超过两小时、或两点相距超过 50 公里时不给结果——那时候
    「插值」出来的点多半是在编造。
    """
    return _interpolate(before, after, target_time)


def time_is_trustworthy(record: PhotoRecord) -> bool:
    """这张照片的拍摄时间能不能拿来推断位置。

    没有判别过来源（`source_info` 为 None）时**一律当作可信**——
    那多半是调用方自己造的记录，判别信息缺失不该让推断全瘫。
    """
    info = record.source_info
    if info is None:
        return True
    return info.time_trust.usable


def prepare_timeline(photos: list[PhotoRecord]) -> tuple[list[float], list[PhotoRecord]]:
    """把已定位照片按拍摄时间排好序，供多次候选推断复用。

    给几千张待确认照片逐张推断时，每张都重排一遍已定位照片会退化成
    O(待确认 × 已定位 log 已定位)——4000 张的目录能卡上几分钟。

    **时间不可信的照片不进时间线**：截图、转发件、下载件的时间只是流转
    时刻，拿它当锚点会把旁边的照片一起带偏。它们改走别的证据
    （序号、图像副本、目录名）。
    """
    entries = [
        (_stamp(p.taken_at), p)
        for p in photos
        if p.taken_at is not None and time_is_trustworthy(p)
    ]
    entries.sort(key=lambda item: item[0])
    return [stamp for stamp, _ in entries], [photo for _, photo in entries]


def suggest(
    photos: list[PhotoRecord],
    target: PhotoRecord,
    limit: int = 3,
) -> list[Candidate]:
    """给没有 GPS 的照片找出候选位置，按可信度从高到低排列。

    photos 是已定位的照片；target 是待确认的那张。
    目标照片没有拍摄时间就没法推断，返回空列表。
    一次要给多张照片推断时，先用 prepare_timeline() 排好序再调 suggest_sorted()。
    """
    return suggest_sorted(prepare_timeline(photos), target, limit)


def suggest_sorted(
    timeline: tuple[list[float], list[PhotoRecord]],
    target: PhotoRecord,
    limit: int = 3,
) -> list[Candidate]:
    """suggest() 的排序版：timeline 由 prepare_timeline() 产出。"""
    stamps, timed = timeline
    if target.taken_at is None or not stamps:
        return []
    target_time = target.taken_at
    target_stamp = _stamp(target_time)

    # 只要时间差最小的 limit 张：置信度随差值单调下降，再远的不可能排进前几名。
    # 全窗口扫一遍的话，几千张照片的目录里每张待确认照片都要构造上百个候选对象。
    position = bisect.bisect_right(stamps, target_stamp)
    left = position - 1
    right = position
    nearest: list[tuple[float, int]] = []
    while len(nearest) < limit and (left >= 0 or right < len(stamps)):
        left_delta = target_stamp - stamps[left] if left >= 0 else math.inf
        right_delta = stamps[right] - target_stamp if right < len(stamps) else math.inf
        if left_delta <= right_delta:
            if left_delta > MAX_GAP_SECONDS:
                break
            nearest.append((left_delta, left))
            left -= 1
        else:
            if right_delta > MAX_GAP_SECONDS:
                break
            nearest.append((right_delta, right))
            right += 1

    if not nearest:
        return []

    candidates: list[Candidate] = [
        Candidate(
            lat=timed[index].lat,
            lon=timed[index].lon,
            source_name=timed[index].name,
            delta_seconds=delta,
            confidence=_confidence(delta),
            kind="neighbor",
        )
        for delta, index in nearest
    ]
    candidates.sort(key=lambda c: c.delta_seconds)

    # 目标照片夹在两张已定位照片之间时，给一个时间插值点
    before = timed[position - 1] if position > 0 else None
    after = timed[position] if position < len(timed) else None
    if before is not None and after is not None and before is not after:
        try:
            point = _interpolate(before, after, target_time)
        except (TypeError, ValueError):
            # 两张照片的时间一个带时区一个不带，跨度算不出来——
            # 跳过这个插值候选，其余候选照给
            point = None
        if point is not None:
            candidates.append(
                Candidate(
                    lat=point[0],
                    lon=point[1],
                    source_name=f"{before.name} 与 {after.name} 之间",
                    delta_seconds=0.0,
                    confidence="很可能",
                    kind="interpolated",
                )
            )

    return sort_candidates(candidates)[:limit]
