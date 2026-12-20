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

import math
import os
import re
import struct
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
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
# 结构信号的网格边长（32×32 = 1024 个格子）
STRUCT_GRID = 32
# 对比度归一化结构距离的阈值（越小越严格）。
#
# 实测（2026-12-16，真实链路：320px JPEG q80 缩略图 → 128px 输入）：
#
# | 场景 | ns 距离 |
# |---|---|
# | 同一张图缩放 / 重压 / 整体提亮 | ≤ 0.018 |
# | 不同的两张图（哪怕同色系） | ≥ 0.12 |
#
# margin 有 6 倍以上，是全套信号里唯一能稳定区分「同一张」与
# 「同色系的不同两张」的判据。
STRUCT_MAX_DISTANCE = 0.05
# 平均色每通道允许的最大差（0-255）。
# 常规图用 24（同一张图整体提亮 25% 仍在内，实测提亮后差 19）；
# 纯色图必须严格相等，见 FLAT_COLOR_MAX_DISTANCE。
COLOR_MEAN_MAX_DIFF = 24
# 纯色图（平坦度低于 FLAT_STD）的平均色要求：每通道必须**完全一致**。
#
# 实测（2026-12-16）：纯色与近纯色（平坦度 < 2）在缩放 / 重压 / 放大后
# 平均色**漂移恒为 0**（48 个变体全为 0）；平坦度到 2.4 以上才开始漂 1。
# 所以阈值可以取 0：既能容下真实链路的零漂移，
# 又能把相邻纯色（RGB(30,90,160) vs RGB(31,91,161)，只差 1 个色阶）分开。
FLAT_COLOR_MAX_DIFF = 0
# 平坦度分档：灰度标准差（0-255）。
#   < 2   纯色/近纯色 —— 没有结构可依，只能精确比颜色
#   < 15  低对比度（白底文档截图、雾景、过曝）—— 结构信号很弱，阈值放宽
#   ≥ 15 常规照片 —— 结构信号强，用严格阈值
FLAT_STD = 2.0
WEAK_STD = 15.0
# 低对比度档的结构距离阈值（白底文档实测：正样本 ≤ 0.027，负样本 ≥ 0.068）
WEAK_STRUCT_MAX_DISTANCE = 0.045
# 高频纹理的相邻格子相关系数阈值。
#
# 实测：点阵/条纹/格纹 0.04～0.60，自然照片/界面截图 0.82～0.97。
# 走样图的缩放版结构必然走样（点阵缩放一半后结构距离 0→0.65），
# 所以它们不能靠结构信号判「是不是同一张」，只能降级成「可能」。
TEXTURE_CORRELATION_MAX = 0.7
# 喂给指纹计算的最长边。实测 64 / 128 / 320 三档判别力几乎一致，
# 128 是性价比最高的一档。
FINGERPRINT_SIZE = 128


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


def mean_color(image) -> tuple[int, int, int]:
    """全图平均色（每通道 0-255 的整数）。

    颜色签名把每个通道量化成 4 档（0-3），**暗色会被压成同一个值**：
    深灰 30 与深灰 62 的颜色签名完全相同（实测差 0）。
    纯色图没有别的信号可依，只能靠这个精确到 0-255 的平均色区分。
    """
    small = image.convert("RGB").resize((16, 16), Image.BICUBIC)
    pixels = _rgb_pixels(small)
    if not pixels:
        return (0, 0, 0)
    count = len(pixels)
    return tuple(
        sum(pixel[index] for pixel in pixels) // count for index in range(3)
    )


def color_mean_distance(a: tuple[int, int, int], b: tuple[int, int, int]) -> int:
    """两张图平均色的每通道最大差。"""
    return max(abs(a[index] - b[index]) for index in range(3))


def flatness(image) -> float:
    """图像的平坦度：灰度标准差（0-255，越小越平）。

    用 **64×64** 网格而不是 32×32：32×32 会把「规则纹理」
    （点阵、条纹、网格）平均掉——实测一张绿底红点阵的图，
    32×32 下标准差只有 0.63（看着像纯色），64×64 下是 5.14（明显有纹理）。

    纯色图的标准差是 0（连 JPEG 压缩噪声都抹平了），
    白底文档截图大约 9，常规照片 30 以上。
    """
    gray = image.convert("L").resize((64, 64), Image.BICUBIC)
    raw = gray.tobytes()
    mean = sum(raw) / len(raw)
    variance = sum((value - mean) ** 2 for value in raw) / len(raw)
    return math.sqrt(variance)


def structure_signature(image) -> tuple[float, ...]:
    """对比度归一化的结构签名：每格灰度减均值、除以标准差。

    这是**判断「是不是同一张图」最可靠的信号**。原因是它只保留
    **空间结构**，把整体亮度与对比度的变化完全消掉：

    | 场景 | 结构距离 |
    |---|---|
    | 同一张图缩放 / 重压 / 整体提亮 | ≤ 0.018 |
    | 不同的两张图（哪怕色调相同） | ≥ 0.12 |

    相比之下，颜色签名会把**同色系的不同照片**判成同一张
    （实测差 10.45，低于阈值 12），dHash 又对裁剪太敏感。
    """
    gray = image.convert("L").resize((STRUCT_GRID, STRUCT_GRID), Image.BICUBIC)
    raw = [float(value) for value in gray.tobytes()]
    mean = sum(raw) / len(raw)
    deviation = math.sqrt(sum((value - mean) ** 2 for value in raw) / len(raw))
    if deviation < 1e-6:
        # 纯色图：没有任何结构可言，全填 0
        return tuple(0.0 for _ in raw)
    return tuple((value - mean) / deviation for value in raw)


def structure_distance(
    a: tuple[float, ...], b: tuple[float, ...]
) -> float:
    """两个结构签名的平均绝对差。"""
    if not a or not b or len(a) != len(b):
        return 999.0
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


def texture_ratio(image) -> float:
    """相邻格子的结构相关性（0-1）：判断图是不是**高频规则纹理**。

    **规则纹理**（点阵、条纹、格纹、棋盘）有个共同特征：
    缩放之后采样相位对不上，结构必然走样——
    实测「绿底红点阵」缩放一半后，结构距离从 0 涨到 0.65～1.02，
    任何尺度组合都救不回来（粗尺度只是偶然对齐）。

    检测办法：看结构签名的**相邻格子是否强相关**。
    自然照片的相邻格子高度相关（0.82～0.97），
    高频纹理则是正负交替（0.04～0.60）。

    实测：

    | 类别 | 相关系数 |
    |---|---|
    | 点阵 / 条纹 / 格纹 | 0.04～0.60 |
    | 自然照片 / 界面截图 | 0.82～0.97 |

    走样图**不能靠结构信号判「是不是同一张」**——
    它们只能降级成「可能」，绝不能误判成「同一张」。
    """
    return _texture_correlation(structure_signature(image))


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

# 目录名里常见的「修饰词」：地名后面粘着的旅行词。
# 不剥掉的话 geocode 拿到的是「西湖之旅」这种整词——外网基本查不到。
# 剥离是迭代的，剥完剩余不足 2 字就保留原词（「郊游」不能剥成「郊」）。
_FOLDER_SUFFIXES = (
    "随手拍", "的照片", "环岛游", "之旅", "游记", "行程", "风光",
    "度假", "美食", "购物", "合集", "精选", "相册", "照片", "随拍",
    "游", "行",
)
# 一看就不是地名的目录名开头（「毕业旅行」「手机相册」「周末郊游」）。
# 整词丢弃，不要剥——单字后缀「游/行」会把它们削成
# 「毕业旅」「家庭出」「周末郊」这种怪词，geocode 反而会乱指地方。
# 「宁可漏判，不可误判」：这类目录本来就不该产生地名候选。
_NON_PLACE_STARTS = (
    "毕业", "家庭", "周末", "公司", "宝宝", "手机", "微信",
    "日常", "生活", "工作", "随手", "自拍", "聚会", "聚餐", "团建",
    "回家", "旅行", "旅游", "行李", "照片", "图片", "相机", "备份",
)
# 「N日游」形式的数字后缀：三日游、十日游……
_TRIP_DAYS_SUFFIX = re.compile(r"[一二三四五六七八九十百\d]+日游$")
# 常见的前缀修饰词：「我的西藏行」里的「我的」
_FOLDER_PREFIXES = ("我的", "我们的")


def _strip_folder_decorations(token: str) -> str:
    """剥掉目录名 token 尾部的修饰词，剩下的才是地名。

    「西湖之旅」→「西湖」；「三亚度假」→「三亚」；
    「毕业旅行」「手机相册」不是地名 → 整词丢弃（空串）。

    「郊游」剥完只剩 1 字，保留原词——剥过头比不剥更糟。
    """
    if any(token.startswith(word) for word in _NON_PLACE_STARTS):
        return ""
    while True:
        stripped = _TRIP_DAYS_SUFFIX.sub("", token)
        for suffix in sorted(_FOLDER_SUFFIXES, key=len, reverse=True):
            if stripped.endswith(suffix) and len(stripped) - len(suffix) >= 2:
                stripped = stripped[: -len(suffix)]
                break
        for prefix in _FOLDER_PREFIXES:
            if stripped.startswith(prefix) and len(stripped) - len(prefix) >= 2:
                stripped = stripped[len(prefix):]
                break
        if stripped == token or not stripped:
            return token
        token = stripped


@dataclass(frozen=True)
class Fingerprint:
    """一张图的「指纹」：结构签名 + 颜色签名 + 平均色 + 平坦度。

    **主判据是对比度归一化的结构签名**（`structure`）。
    实测（2026-12-16，真实链路：320px q80 缩略图 → 128px 输入）：

    | 场景 | 结构距离 | 颜色签名差 | 平均色差 |
    |---|---|---|---|
    | 同一张图缩放 / 重压 / 整体提亮 | ≤ 0.018 | 0～2.6 | 0～19 |
    | 不同的两张图（哪怕同色系） | ≥ 0.12 | 6～15 | 1～81 |

    **为什么不用颜色签名当主判据**：它把每通道量化成 4 档，
    暗色会被压成同一个值——深灰 30 与深灰 62 的签名差是 0；
    同色系的不同照片，签名差也只有 10.45（低于阈值 12），
    会被误判成同一张。

    **颜色签名降级为辅助**：它能区分「同一色调但构图不同」的两张图。

    **平坦度（flatness）决定用哪套阈值**：
    纯色图（< 2）没有任何结构可依，只能精确比平均色；
    低对比度图（< 15，如白底文档截图）结构信号很弱，阈值要放宽。

    **纹理相关度（texture）处理高频规则纹理**：
    点阵、条纹这类图的缩放版结构必然走样（点阵缩放一半后
    结构距离从 0 涨到 0.65），所以不能靠结构信号判「是不是同一张」——
    它们的匹配只能给「可能」，绝不能给「很可能」。

    dHash 保留为辅助信号：它对整体提亮完全不敏感，
    但对裁剪太敏感（实测裁剪 80% 后距离从 0 涨到 20）。
    """

    dhash: int
    color: tuple[int, ...]
    luma: float
    structure: tuple[float, ...] = ()
    mean_color: tuple[int, int, int] = (0, 0, 0)
    flatness: float = 0.0
    texture: float = 1.0

    # -- 序列化 -----------------------------------------------------------

    def to_json(self) -> dict:
        """转成能存进 JSON 的形式（**紧凑**）。

        指纹要**持久化**：几千张的目录算一遍要 22 秒，
        只在进程内缓存的话每次启动都要重算一遍（2026-12-18）。

        结构签名有 1024 个浮点数，直接转 JSON 要 92 MB —— 太大。
        这里量化成 int16 存成十六进制字符串：结构签名是标准化过的
        （范围约 -3～3），乘 10000 取整后判据精度绰绰有余
        （判据阈值是 0.018 与 0.12），体积降到 1/4。
        """
        import struct

        packed = struct.pack(
            "<%dh" % len(self.structure),
            *[max(-32768, min(32767, int(v * 10000))) for v in self.structure],
        )
        return {
            "dhash": self.dhash,
            "color": list(self.color),
            "luma": round(self.luma, 3),
            "structure": packed.hex(),
            "mean_color": list(self.mean_color),
            "flatness": round(self.flatness, 4),
            "texture": round(self.texture, 4),
        }

    @classmethod
    def from_json(cls, raw) -> "Fingerprint | None":
        """从 JSON 还原；格式不对就返回 None（宁可重算，别用坏数据）。"""
        if not isinstance(raw, dict):
            return None
        try:
            import struct

            hexed = raw.get("structure") or ""
            structure: tuple[float, ...] = ()
            if hexed:
                count = len(hexed) // 4
                raw_bytes = bytes.fromhex(hexed)
                structure = tuple(
                    v / 10000.0 for v in struct.unpack("<%dh" % count, raw_bytes)
                )
            return cls(
                dhash=int(raw["dhash"]),
                color=tuple(int(v) for v in raw["color"]),
                luma=float(raw["luma"]),
                structure=structure,
                mean_color=tuple(int(v) for v in raw.get("mean_color") or (0, 0, 0)),
                flatness=float(raw.get("flatness") or 0.0),
                texture=float(raw.get("texture", 1.0)),
            )
        except (KeyError, TypeError, ValueError):
            return None

    # -- 分档 -------------------------------------------------------------

    @property
    def tier(self) -> str:
        """这张图属于哪一档：`flat` / `weak` / `normal`。"""
        if self.flatness < FLAT_STD:
            return "flat"
        if self.flatness < WEAK_STD:
            return "weak"
        return "normal"

    @property
    def is_texture(self) -> bool:
        """是不是高频规则纹理（点阵、条纹、格纹）。

        走样图的结构在缩放后必然对不上，不能靠结构判同一张。
        """
        return self.texture < TEXTURE_CORRELATION_MAX

    def _struct_limit(self, other: "Fingerprint") -> float:
        """结构距离的阈值：低对比度档放宽。"""
        tier = min(
            (self.tier, other.tier),
            key=lambda t: ("flat", "weak", "normal").index(t),
        )
        if tier == "flat":
            # 纯色图没有结构可言
            return 0.0
        if tier == "weak":
            return WEAK_STRUCT_MAX_DISTANCE
        return STRUCT_MAX_DISTANCE

    # -- 判据 -------------------------------------------------------------

    def is_same_as(self, other: "Fingerprint", *, max_hash: int | None = None) -> bool:
        """两张指纹是否像同一张图。

        分档判定（阈值都来自真实链路实测）：

        * **纯色图**（平坦度 < 2）：没有结构可依，
          只看平均色是否完全一致。
          颜色签名在这档完全失效——深灰 30 与深灰 62 的签名差是 0。
        * **低对比度图**（平坦度 < 15，如白底文档截图）：
          结构距离要小（≤ 0.045），实测正样本 ≤ 0.027、负样本 ≥ 0.068。
        * **常规照片**：结构距离要小（≤ 0.05），
          实测正样本 ≤ 0.018、负样本 ≥ 0.12，margin 有 6 倍以上。

        取舍原则：**宁可漏判，不可误判**。
        漏判只是不给候选，误判是给错位置——会污染导出的定位数据。

        **走样图（点阵、条纹等高频规则纹理）一律不判同一张**：
        它们的缩放版结构必然走样（实测点阵缩放一半后结构距离
        从 0 涨到 0.83），而且 dHash、颜色签名在这类图上完全失效
        （实测两张不同的点阵图 dHash 距离 0、颜色签名差 0）。
        低通滤波也救不回来——走样发生在缩放重采样时，
        滤波只会让结构距离更大（实测 0.83 → 0.93）。
        """
        if self.tier == "flat" or other.tier == "flat":
            # 纯色档：只信精确平均色
            return (
                color_mean_distance(self.mean_color, other.mean_color)
                <= FLAT_COLOR_MAX_DIFF
            )

        if self.is_texture or other.is_texture:
            # 高频规则纹理：所有判据都不可靠，直接拒绝
            return False

        limit = self._struct_limit(other)
        if limit <= 0:
            return False
        if structure_distance(self.structure, other.structure) > limit:
            return False

        # 结构一致后，用平均色与颜色签名做交叉验证：
        # 同一张图整体提亮 25% 仍在容差内（实测差 19）。
        if color_mean_distance(self.mean_color, other.mean_color) > COLOR_MEAN_MAX_DIFF:
            return False
        return color_distance(self.color, other.color) <= COLOR_MAX_DISTANCE

    def confidence_of_match(self, other: "Fingerprint") -> str:
        """两张指纹匹配时给多高置信度。

        * 结构一致但 dHash 差得远 → 只给「可能」：
          两张**纹理分布相同**的图（比如同一张壁纸的不同配色）结构
          会一致，但它们不是同一张照片。
        * 走样图（点阵、条纹等高频规则纹理）→ 最高只给「可能」：
          它们的缩放版结构必然走样，判据天然不可靠。
        """
        if not self.is_same_as(other):
            return "存疑"
        if self.is_texture or other.is_texture:
            return "可能"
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
        token = _strip_folder_decorations(raw.strip(" .'-"))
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
        # 同目录照片的 spread 与 target 无关，算一次就够（2026-12-20）：
        # 原来每个 pending 都做 O(n²) 全配对，184 个 pending 视频 × 根目录
        # 上千张已定位照片 = CPU 卡死几分钟。结果完全一致，只是不重复算。
        self._folder_spread_cache: dict[str, float] = {}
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
        """文件夹键：用父目录的完整路径，避免同名文件夹混在一起。

        **结果按父目录缓存**：Windows 上 `resolve()` 走
        GetFinalPathNameByHandle，云盘/机械盘上每次近 0.3ms ——
        4488 张 × 每批提交重算一次，光这里就 20 秒（2026-12-18 profile）。
        同一个目录只需要解析一次。
        """
        parent_text = str(path.parent)
        cached = _FOLDER_KEY_CACHE.get(parent_text)
        if cached is not None:
            return cached
        try:
            key = str(path.parent.resolve())
        except OSError:
            key = parent_text
        if len(_FOLDER_KEY_CACHE) >= 4096:
            _FOLDER_KEY_CACHE.clear()
        _FOLDER_KEY_CACHE[parent_text] = key
        return key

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
            # 同目录的照片彼此应该很近；散得太开说明这个文件夹混了多次出行。
            # spread 用来跟 FOLDER_MAX_SPREAD_KM 比，是个粗判据——用经纬度
            # 边界框的对角线代替 O(n²) 全配对（2026-12-20）：184 个视频分散在
            # 多个目录，每个目录又有上千张照片，全配对 O(n²)×184 个待确认项
            # 实测把启动卡死几分钟。边界框 O(n)，结果同量级，判据不受影响。
            if folder not in self._folder_spread_cache:
                if len(siblings) > 1:
                    lats = [p.lat for p in siblings]
                    lons = [p.lon for p in siblings]
                    self._folder_spread_cache[folder] = haversine_km(
                        min(lats), min(lons), max(lats), max(lons)
                    )
                else:
                    self._folder_spread_cache[folder] = 0.0
            spread = self._folder_spread_cache[folder]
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

        # 目录名本身是地名线索。kind 用 place_name 与「同目录」区分开：
        # 两者来源完全不同——同目录是真实照片的坐标平均，地名只是
        # 外网把目录名里的词解析出的坐标（同名地名还可能指错地方）。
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
                            kind="place_name",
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
    records: list[PhotoRecord], size: int = FINGERPRINT_SIZE
) -> dict[str, Fingerprint]:
    """给一批记录算指纹；用已有的缩略图算，不去解码原图。

    返回「路径 → Fingerprint」。失败的照片直接跳过，不影响其余。

    `size` 是喂给指纹计算的**最长边**（默认 128）。
    实测过 64 / 128 / 320 三档：128 的判别力与 320 几乎一致，
    而解码耗时只差 0.5ms/张（JPEG 走 draft 域缩放，同一档位），
    所以取 128——比 64 的 margin 更稳，又不比 320 慢多少。

    实测（500 张缩略图）：旧实现 2.38ms/张，
    现在 6.75ms/张——多出来的 4.4ms 花在更稳的判据上，
    相对整个扫描流程（500 张冷扫描约 11 秒）可以接受。

    **有缓存**：4488 张的目录算一遍要 33 秒，而每次「设置文件夹」都会
    重算一遍（换目录 → 重建库 → 重新建证据索引）。缓存键是
    「源文件路径 + mtime + 尺寸 + 计算尺寸」，文件没动就直接复用。
    """
    result: dict[str, Fingerprint] = {}
    for record in records:
        source = record.thumbnail or record.path
        cache_key = _fingerprint_cache_key(source, size)
        cached = _FINGERPRINT_CACHE.get(cache_key)
        if cached is not None:
            result[str(record.path)] = cached
            continue
        try:
            from .imaging import open_oriented

            with open_oriented(source, max_size=size) as img:
                fingerprint = _fingerprint_of(img)
        except Exception:  # noqa: BLE001 —— 单张失败不影响整批
            continue
        result[str(record.path)] = fingerprint
        if len(_FINGERPRINT_CACHE) >= _FINGERPRINT_CACHE_LIMIT:
            # 内存不能一直涨：清掉一半（dict 保序，清前面那些最老的）
            for key in list(_FINGERPRINT_CACHE)[: _FINGERPRINT_CACHE_LIMIT // 2]:
                _FINGERPRINT_CACHE.pop(key, None)
        _FINGERPRINT_CACHE[cache_key] = fingerprint
    return result


def _fingerprint_cache_key(source: Path, size: int) -> tuple:
    """指纹缓存的键：源文件 + 它的修改时间/大小 + 计算尺寸。

    文件被改过（mtime 变了）缓存自然失效。
    取不到 stat 时用 None 占位 —— 那样永远算「没命中」，
    只是慢一点，不会算错。
    """
    try:
        stat = source.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        stamp = None
    return (str(source), stamp, size)


# 指纹缓存：进程内共享，换目录重建库时同一批缩略图不用重算。
# 上限 20000 条 —— 4488 张的目录换几次目录也就万把条，
# 再多就该清一轮，否则内存一直涨。
_FINGERPRINT_CACHE: dict[tuple, Fingerprint] = {}
_FINGERPRINT_CACHE_LIMIT = 20000


def _fingerprint_of(image) -> Fingerprint:
    """从一张图算出全部指纹信号。

    刻意写成「一次解码、多个信号」：信号之间共用同一份灰度网格，
    免得每算一个信号就重新 resize 一遍。
    """
    gray = image.convert("L")
    gray64 = gray.resize((64, 64), Image.BICUBIC)
    gray32 = gray.resize((32, 32), Image.BICUBIC)
    gray16 = gray.resize((16, 16), Image.BICUBIC)
    gray8 = gray.resize((8, 8), Image.BICUBIC)
    gray9 = gray.resize((9, 8), Image.BICUBIC)
    rgb16 = image.convert("RGB").resize((16, 16), Image.BICUBIC)

    # 颜色签名（8×8 RGB 4bit/通道）
    color = []
    for red, green, blue in _rgb_pixels(image.convert("RGB").resize((8, 8), Image.BICUBIC)):
        color.append((red >> 6) * 16 + (green >> 6) * 4 + (blue >> 6))
    color_tuple = tuple(color)

    # 平均色（16×16 RGB 精确到 0-255）
    pixels = _rgb_pixels(rgb16)
    count = len(pixels) or 1
    mean_color = tuple(
        sum(pixel[index] for pixel in pixels) // count for index in range(3)
    )

    # dHash（9×8 灰度，比较水平相邻像素）
    raw9 = gray9.tobytes()
    bits = 0
    index = 0
    for row in range(HASH_HEIGHT):
        base = row * HASH_WIDTH
        for col in range(HASH_WIDTH - 1):
            if raw9[base + col] > raw9[base + col + 1]:
                bits |= 1 << index
            index += 1

    # 平均亮度（64×64 灰度）
    raw64 = gray64.tobytes()
    luma = sum(raw64) / len(raw64)

    # 平坦度（64×64 灰度标准差）
    mean64 = luma
    deviation64 = math.sqrt(
        sum((value - mean64) ** 2 for value in raw64) / len(raw64)
    )

    # 结构签名（32×32 灰度，减均值除标准差）
    raw32 = [float(value) for value in gray32.tobytes()]
    mean32 = sum(raw32) / len(raw32)
    std32 = math.sqrt(sum((v - mean32) ** 2 for v in raw32) / len(raw32))
    if std32 < 1e-6:
        structure = tuple(0.0 for _ in raw32)
    else:
        structure = tuple((v - mean32) / std32 for v in raw32)

    # 纹理相关度（结构签名的相邻格子相关性）
    texture = _texture_correlation(structure)

    return Fingerprint(
        dhash=bits,
        color=color_tuple,
        luma=luma,
        structure=structure,
        mean_color=mean_color,
        flatness=deviation64,
        texture=texture,
    )


def _texture_correlation(structure: tuple[float, ...]) -> float:
    """结构签名的相邻格子相关系数（0-1）。

    自然照片 0.82～0.97，高频规则纹理 0.04～0.60。
    """
    if not structure:
        return 0.0
    grid = int(len(structure) ** 0.5)
    if grid < 2:
        return 0.0
    pairs: list[tuple[float, float]] = []
    for y in range(grid):
        row = structure[y * grid:(y + 1) * grid]
        for x in range(grid - 1):
            pairs.append((row[x], row[x + 1]))
    if len(pairs) < 2:
        return 0.0
    mean_left = sum(a for a, _ in pairs) / len(pairs)
    mean_right = sum(b for _, b in pairs) / len(pairs)
    numerator = sum((a - mean_left) * (b - mean_right) for a, b in pairs)
    denominator = math.sqrt(
        sum((a - mean_left) ** 2 for a, _ in pairs)
        * sum((b - mean_right) ** 2 for _, b in pairs)
    )
    if denominator < 1e-9:
        return 0.0
    return abs(numerator / denominator)


# ---------------------------------------------------------------------------
# 副本去重
# ---------------------------------------------------------------------------

# 副本候选生成：粗布局向量 + 多偏移网格分桶（2026-12-18）
#
# 三条路都不走：
#  * 颜色签名前 4 格当桶键 —— 那 4 格常是「大片天空」，4488 张里 925 张
#    落进同一个桶，两两比较 42 万次 × 1024 维结构距离 = 38 秒/次
#    （每批提交都要算一遍，启动被拖到两分钟）；
#  * 单表量化结构签名当桶键 —— 量化边界会把同一张图的两份拆进相邻桶，
#    实测漏掉 10 组副本；
#  * 暴力两两比 —— O(n²)。
#
# 现在的做法：把 32×32 结构签名压成 4×4 的**粗布局向量**（每格是 8×8
# 格的平均，缩放/重压噪声被平均掉），取其中 4 个相隔的格子
# （0、5、10、15）建 16 张「错位网格」表：每维偏移取 0 或半步长的 2⁴
# 种组合。一维量化有个性质 —— 两值之差小于半步长时，两种偏移里
# 必然有一种把它们分进同一格。所以同图对（实测粗布局单格差最大 0.106，
# 半步长 0.1875）必然至少共享一张表的桶。候选对再用粗向量距离
# 预筛一遍才进 `is_same_as`。
_LAYOUT_SIDE = 4
_LAYOUT_DIMS = (0, 5, 10, 15)
_LAYOUT_STEP = 0.375
_LAYOUT_PREFILTER = 0.05


# 文件夹键缓存：父目录路径 → 解析后的完整路径（见 EvidenceIndex._folder_key）
_FOLDER_KEY_CACHE: dict[str, str] = {}


def _layout_vector(fingerprint: Fingerprint) -> tuple[float, ...] | None:
    """4×4 粗布局向量（16 个浮点）；结构签名长度不对时返回 None。

    按结构签名本身缓存：同一批照片每批提交都要重新分组一遍
    （4488 张 × 7 次），每次都从 1024 格算平均太浪费。
    """
    structure = fingerprint.structure
    if len(structure) != 1024:
        return None
    return _layout_from_structure(structure)


@lru_cache(maxsize=8192)
def _layout_from_structure(structure: tuple[float, ...]) -> tuple[float, ...]:
    values: list[float] = []
    for block_y in range(_LAYOUT_SIDE):
        for block_x in range(_LAYOUT_SIDE):
            total = 0.0
            start = block_x * 8
            for row in range(block_y * 8, block_y * 8 + 8):
                base = row * 32 + start
                total += sum(structure[base:base + 8])
            values.append(total / 64.0)
    return tuple(values)


def _candidate_pairs(
    layouts: dict[str, tuple[float, ...]],
) -> set[tuple[str, str]]:
    """所有可能「像同一张」的路径对（错位网格分桶，宁多勿漏）。"""
    half = _LAYOUT_STEP / 2
    pairs: set[tuple[str, str]] = set()
    for bits in range(16):
        offsets = [(bits >> index & 1) * half for index in range(4)]
        buckets: dict[tuple[int, ...], list[str]] = {}
        for path, layout in layouts.items():
            key = tuple(
                int((layout[dim] + offset) // _LAYOUT_STEP)
                for dim, offset in zip(_LAYOUT_DIMS, offsets)
            )
            buckets.setdefault(key, []).append(path)
        for members in buckets.values():
            if len(members) < 2:
                continue
            for index, left in enumerate(members):
                for right in members[index + 1:]:
                    pairs.add((left, right) if left < right else (right, left))
    return pairs


def group_duplicate_images(
    fingerprints: dict[str, Fingerprint],
) -> dict[str, list[str]]:
    """把「同一张图」的多份副本分组。

    返回「代表路径 → 组内其它路径的列表」。只给出**确实重复**的组，
    单独一张图不出现在结果里。

    **为什么需要**：同一张照片常有多个副本（`IMG_0001.jpg` 与
    `IMG_0001.jpeg`、转存后的压缩版、原图与微信保存版……）。
    它们内容相同但路径不同，`asset_key()` 按路径哈希 → 侧栏上是好几条
    独立记录，用户得自己分辨哪条是原图。

    **判据复用 `Fingerprint.is_same_as()`**（结构签名 + 颜色签名交叉验证），
    所以：
    * 纯色图只比精确平均色；
    * 高频规则纹理一律不判重复（走样图的结构天然对不上，
      硬判会误伤两张不同但相似的纹理图）；
    * **宁可漏判不可误判** —— 漏判只是少折叠一张，
      误判是把两张不同的照片藏起来，用户会以为照片丢了。

    分组用**并查集**：A 像 B、B 像 C 时，三张归一组
    （A 与 C 可能不像，但都像 B）。
    """
    paths = list(fingerprints.keys())
    if len(paths) < 2:
        return {}

    parent = {path: path for path in paths}

    def find(path: str) -> str:
        """找根节点，并做路径压缩。

        路径压缩要小心元组赋值的求值顺序：
        ``parent[path], path = root, parent[path]`` 是**从右往左**求值的，
        先把 `path` 换成旧父，再写 `parent[path] = root` ——
        改的是**旧父**的 parent，原 path 的 parent 没动，压缩失效。
        所以这里显式留一个变量。
        """
        root = path
        while parent[root] != root:
            root = parent[root]
        # 路径压缩：把沿途的节点直接挂到根上
        while path != root:
            next_path = parent[path]
            parent[path] = root
            path = next_path
        return root

    def union(left: str, right: str) -> None:
        a, b = find(left), find(right)
        if a != b:
            parent[b] = a

    # 候选生成用粗布局向量的错位网格分桶（见 _candidate_pairs 注释）：
    # 4488 张从 38 秒降到 1 秒以内。没有结构签名的老指纹（极少见）
    # 退回「跟所有照片比」，保证不漏。
    layouts: dict[str, tuple[float, ...]] = {}
    unknown: list[str] = []
    for path in paths:
        layout = _layout_vector(fingerprints[path])
        if layout is None:
            unknown.append(path)
        else:
            layouts[path] = layout

    candidates = _candidate_pairs(layouts)
    for path in unknown:
        for other in paths:
            if path != other:
                candidates.add((path, other) if path < other else (other, path))

    for left, right in candidates:
        if left in layouts and right in layouts:
            first, second = layouts[left], layouts[right]
            if sum(abs(a - b) for a, b in zip(first, second)) / len(first) > _LAYOUT_PREFILTER:
                continue
        if find(left) == find(right):
            continue
        if fingerprints[left].is_same_as(fingerprints[right]):
            union(left, right)

    groups: dict[str, list[str]] = defaultdict(list)
    for path in paths:
        root = find(path)
        if root != path:
            groups[root].append(path)

    # **代表从整组里选**：并查集的根只是「第一个被扫到的」，
    # 不一定符合直觉（`.jpeg` 字典序比 `.jpg` 小，会当上代表）。
    # 规则：优先选扩展名更常见的那个（`.jpg` 远比 `.jpeg` 常见，
    # 用户心智里「.jpg 那份才是原图」），扩展名相同则比路径。
    #
    # 注意代表必须是**组里的一张**，不能是组外的路径 ——
    # 否则调用方按代表找行会找不到。
    result: dict[str, list[str]] = {}
    for root, members in groups.items():
        if not members:
            continue
        group = [root] + members
        representative = min(group, key=_representative_rank)
        result[representative] = sorted(p for p in group if p != representative)
    return result


# 常见照片扩展名 → 优先级（数字小的优先当代表）。
# 没列到的按 100 算，同级再比路径。
_REPRESENTATIVE_EXT_PRIORITY = {
    ".jpg": 0,
    ".jpeg": 1,
    ".heic": 2,
    ".png": 3,
    ".webp": 4,
}


def _representative_rank(path: str) -> tuple[int, str]:
    """代表选择的排序键：扩展名优先级 + 路径。"""
    suffix = os.path.splitext(path)[1].lower()
    return (_REPRESENTATIVE_EXT_PRIORITY.get(suffix, 100), path)
