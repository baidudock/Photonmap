"""判别照片的来源，并给拍摄时间打上可信度等级。

**为什么需要这一层**：照片的拍摄时间并不总是可信。

- 相机原片（`IMG_1234.jpg` / `DSC00001.jpg` / `PXL_2024...jpg`）：
  EXIF 的 DateTimeOriginal 就是拍摄时刻，可信。
- 微信/QQ 转发件（`微信图片_20240501_120000.jpg`、`mmexport_...`）：
  时间戳是**接收时刻**，地点通常在别处——时间完全不能用。
- 截图（`Screenshot_20240501-120000.png`、`屏幕截图_...`）：
  时间戳是**截屏时刻**，跟拍摄地没有必然关系。
- 修图导出件（美图、Lightroom、Snapseed）：
  Software 字段会暴露它；时间可能是导出的时间。
- 从别处导入到手机/电脑后又被系统重写的 EXIF：
  `DateTimeOriginal` 被改成文件创建时间——最难识别的一种。

所以这一层不产出坐标，只产出两件事：
1. `SourceKind` —— 这张照片大概来自哪里；
2. `TimeTrust` —— 这张照片的时间能信到什么程度。

下游（`geo.py` 的候选推断）据此决定：**时间不可信的照片不参与时间推断**，
也不会成为别人的时间锚点；它只能靠序号、图像副本、目录名等别的证据。

完全离线、零依赖，只看文件名与 EXIF 文本字段。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum


class SourceKind(str, Enum):
    """照片的来源类型。"""

    CAMERA = "camera"          # 相机/手机原片
    SCREENSHOT = "screenshot"  # 截图
    FORWARDED = "forwarded"    # 聊天软件转发件
    EDITED = "edited"          # 修图软件导出件
    DOWNLOADED = "downloaded"  # 网络下载件
    UNKNOWN = "unknown"        # 认不出来


class TimeTrust(str, Enum):
    """拍摄时间的可信度。"""

    HIGH = "high"        # 相机自己写的拍摄时刻
    MEDIUM = "medium"    # 大概率是拍摄时刻，但没法确认
    LOW = "low"          # 是导入/转存/导出时刻，几乎必然不等于拍摄时刻
    NONE = "none"        # 根本没有时间

    @property
    def usable(self) -> bool:
        """这个时间能不能用来推断位置。"""
        return self in (TimeTrust.HIGH, TimeTrust.MEDIUM)


# ---------------------------------------------------------------------------
# 文件名模式
# ---------------------------------------------------------------------------

# 截图：Screenshot / Screenshot_ / 屏幕截图 / 截屏 / 截图 / Capture
_SCREENSHOT_PATTERNS = (
    re.compile(r"^screenshot", re.IGNORECASE),
    re.compile(r"^screen shot", re.IGNORECASE),
    re.compile(r"^屏幕截图"),
    re.compile(r"^截屏"),
    re.compile(r"^截图"),
    re.compile(r"^截屏_"),
    re.compile(r"^screen_?shot[-_ ]"),
)

# 微信：微信图片_ / wx_camera_ / mmexport_ / wx_ / wechat
_FORWARDED_PATTERNS = (
    re.compile(r"^微信图片"),
    re.compile(r"^微信视频"),
    re.compile(r"^wx_", re.IGNORECASE),
    re.compile(r"^wxfile", re.IGNORECASE),
    re.compile(r"^mmexport_", re.IGNORECASE),
    re.compile(r"^wechat_", re.IGNORECASE),
    re.compile(r"^qq_?image", re.IGNORECASE),
    re.compile(r"^qq_?picture", re.IGNORECASE),
    re.compile(r"^qq图片", re.IGNORECASE),
    re.compile(r"^qq表情", re.IGNORECASE),
    re.compile(r"^image\d+[-_]?\d*$", re.IGNORECASE),  # Android 相机默认名
    re.compile(r"^image[-_]\d+", re.IGNORECASE),
    re.compile(r"^img_\d{8}[-_]?\w*$", re.IGNORECASE),  # 某些下载工具
    re.compile(r"^snap-?\d", re.IGNORECASE),
)

# 下载件：download / 下载 / QQDownload / 360download / 迅雷
_DOWNLOAD_PATTERNS = (
    re.compile(r"^download", re.IGNORECASE),
    re.compile(r"^下载"),
    re.compile(r"^qqdownload", re.IGNORECASE),
    re.compile(r"^\d+download", re.IGNORECASE),
    re.compile(r"^360download", re.IGNORECASE),
    re.compile(r"^迅雷", re.IGNORECASE),
)

# 相机原片：厂商前缀 + 序号
_CAMERA_PATTERNS = (
    re.compile(r"^(img|dsc|dscn|pxl|p|dslr)[-_ ]?\d{3,}", re.IGNORECASE),
    re.compile(r"^(image|img)_\d{4,}", re.IGNORECASE),
    re.compile(r"^dsc\d", re.IGNORECASE),
    re.compile(r"^pxl_\d", re.IGNORECASE),
    re.compile(r"^dng_\d", re.IGNORECASE),
    re.compile(r"^samsung_\d", re.IGNORECASE),
    re.compile(r"^huawei\d", re.IGNORECASE),
    re.compile(r"^mi_\d", re.IGNORECASE),
    re.compile(r"^screenshot_\d", re.IGNORECASE),  # 会被上面的截图规则先截住
)

# 文件名里带序号：IMG_1234 / DSC00001 / PXL_20240315_123456789
_SEQUENCE = re.compile(r"(\d{3,})")

# 修图软件
_EDIT_SOFTWARE = (
    "meitu",
    "美图",
    "snapseed",
    "lightroom",
    "vsco",
    "facetune",
    "picsart",
    "醒图",
    "insta360",
    "dji",
    "剪映",
    "capcut",
    "泼墨",
)

# 转发软件（会改写 Software 字段）
_FORWARD_SOFTWARE = (
    "wechat",
    "微信",
    "qq",
    "telegram",
    "dingtalk",
    "钉钉",
    "feishu",
    "飞书",
    "weibo",
    "微博",
)


@dataclass(frozen=True)
class SourceInfo:
    """一张照片的来源判别结果与时间可信度。"""

    kind: SourceKind = SourceKind.UNKNOWN
    time_trust: TimeTrust = TimeTrust.NONE
    #: 判别依据的简述，给界面显示用
    reason: str = ""
    #: 设备标识（相机品牌+型号），同一台设备拍的照片共享可信时间
    device: str = ""
    #: 文件名里的序号（连续说明是同一次连拍）
    sequence: int | None = None

    @property
    def is_camera_original(self) -> bool:
        return self.kind is SourceKind.CAMERA

    def to_dict(self) -> dict:
        return {
            "kind": self.kind.value,
            "time_trust": self.time_trust.value,
            "reason": self.reason,
            "device": self.device,
            "sequence": self.sequence,
        }


def _match_first(stem: str, patterns) -> str | None:
    for pattern in patterns:
        if pattern.search(stem):
            return pattern.pattern
    return None


def extract_sequence(stem: str) -> int | None:
    """从文件名里取序号（IMG_1234 → 1234）。

    取的是**末段**数字串：IMG_20240315_123456789 里该取 123456789，
    取成 20240315 就把日期当序号了。
    """
    matches = _SEQUENCE.findall(stem)
    if not matches:
        return None
    # 末段优先；末段太短（<3 位）就往前找一段像序号的
    for value in reversed(matches):
        if len(value) >= 3:
            try:
                return int(value)
            except ValueError:
                continue
    return None


def classify(
    filename: str,
    *,
    make: str | None = None,
    model: str | None = None,
    software: str | None = None,
    has_exif_time: bool = False,
    has_filename_time: bool = False,
) -> SourceInfo:
    """判别一张照片的来源，并给出时间可信度。

    filename 是文件名（含扩展名）；其余是 EXIF 里的文本字段。
    has_exif_time / has_filename_time 表示时间是从哪来的。

    判别顺序（先命中先定）：
    软件字段 > 文件名模式 > 设备字段 > 未知。

    时间可信度的核心判断：
    - 相机原片且 EXIF 里写了时间 → HIGH；
    - 相机原片但只有文件名时间 → MEDIUM；
    - 转发/截图/下载/修图件 → LOW（时间只是流转时刻）；
    - 认不出来但有时间 → MEDIUM（保守起见还能用，但不算高可信）。
    """
    stem = re.sub(r"\.[A-Za-z0-9]+$", "", filename)
    device = " ".join(part for part in (make, model) if part).strip()
    software_text = (software or "").strip()
    sequence = extract_sequence(stem)

    kind = SourceKind.UNKNOWN
    reason = ""

    # 1) 软件字段最可靠：修图软件与转发软件都会明确写上自己
    lowered = software_text.lower()
    for keyword in _EDIT_SOFTWARE:
        if keyword.lower() in lowered:
            kind = SourceKind.EDITED
            reason = f"EXIF Software 写着「{software_text}」"
            break
    if kind is SourceKind.UNKNOWN:
        for keyword in _FORWARD_SOFTWARE:
            if keyword.lower() in lowered:
                kind = SourceKind.FORWARDED
                reason = f"EXIF Software 写着「{software_text}」"
                break

    # 2) 文件名模式
    if kind is SourceKind.UNKNOWN:
        hit = _match_first(stem, _SCREENSHOT_PATTERNS)
        if hit:
            kind = SourceKind.SCREENSHOT
            reason = "文件名像截图"
        else:
            hit = _match_first(stem, _FORWARDED_PATTERNS)
            if hit:
                kind = SourceKind.FORWARDED
                reason = "文件名像聊天软件转发件"
            else:
                hit = _match_first(stem, _DOWNLOAD_PATTERNS)
                if hit:
                    kind = SourceKind.DOWNLOADED
                    reason = "文件名像下载件"

    # 3) 相机原片：文件名像厂商命名，或 EXIF 里有相机型号
    if kind is SourceKind.UNKNOWN:
        hit = _match_first(stem, _CAMERA_PATTERNS)
        if hit:
            kind = SourceKind.CAMERA
            reason = "文件名像相机原片"
        elif make or model:
            kind = SourceKind.CAMERA
            reason = "EXIF 里有相机型号"

    if kind is SourceKind.UNKNOWN:
        reason = "认不出来源"

    # 4) 时间可信度
    if not has_exif_time and not has_filename_time:
        trust = TimeTrust.NONE
    elif kind in (SourceKind.FORWARDED, SourceKind.SCREENSHOT, SourceKind.DOWNLOADED):
        trust = TimeTrust.LOW
    elif kind is SourceKind.EDITED:
        # 修图件的时间可能是原片时间（很多软件保留），但也可能是导出时间
        trust = TimeTrust.MEDIUM if has_exif_time else TimeTrust.LOW
    elif kind is SourceKind.CAMERA:
        trust = TimeTrust.HIGH if has_exif_time else TimeTrust.MEDIUM
    else:
        trust = TimeTrust.MEDIUM

    return SourceInfo(
        kind=kind,
        time_trust=trust,
        reason=reason,
        device=device,
        sequence=sequence,
    )
