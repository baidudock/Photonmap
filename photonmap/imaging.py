"""按统一的入口打开照片图像。

系统相机各写各的容器格式，同一张照片可能是 JPEG、HEIC，
vivo 的 Live Photo 更是把静态图和短视频打包成 .livp（本质是 zip）。
这里把差异收敛掉，上层只管用 Pillow 的方式打开。
"""

from __future__ import annotations

import shutil
import zipfile
from contextlib import contextmanager
from pathlib import Path

from PIL import Image, ImageOps

try:  # iPhone 的 HEIC 格式需要额外插件
    import pillow_heif

    pillow_heif.register_heif_opener()
    HEIF_AVAILABLE = True
except Exception:  # pragma: no cover - 取决于环境
    HEIF_AVAILABLE = False

# .livp 容器里静态图的扩展名
_LIVP_IMAGE_SUFFIXES = (".heic", ".heif", ".jpg", ".jpeg")
# .livp 容器里视频的扩展名
_LIVP_VIDEO_SUFFIXES = (".mov", ".mp4")


# 解码护栏（纵深防御，2026-12-19）
#
# Pillow 自己有一道保护：像素数超过 2×MAX_IMAGE_PIXELS 就抛
# DecompressionBombError。但那道保护有两个缺口：
#   1. 阈值是「约 1.79 亿像素」——一张 12000×12000 的图会整份进内存
#      （解码后 RGB 约 430 MB），本机吃得下，别人机器上不一定；
#   2. 在 0.89 亿～1.79 亿之间只发一条警告，不拦。
#
# 这里把「单张图解码后的像素上限」显式定下来：超过就当这张图有问题，
# 不去解它。阈值取 8000 万像素（约 8000×10000 的原图，RGB 解码后
# 约 240 MB）——真实手机原图一般在 1200 万～5000 万像素之间，
# 8000 万留足了余量，同时把「几百 MB 的单次解码」挡在外面。
#
# **这是加法不是改行为**：正常照片一律照旧解码；被拦的只有超大异常图，
# 而超大图以前也只会把内存吃满、最后让扫描线程崩掉。
MAX_DECODE_PIXELS = 80_000_000

# .livp 是 zip 容器：解压后的条目大小上限。
# 一个几百 KB 的 .livp 完全可能声明出一个几百 MB 的内嵌条目（zip 炸弹）。
# 正常 livp 的静态图与短视频都在几十 MB 以内，200 MB 足够宽裕。
MAX_LIVP_ENTRY_BYTES = 200 * 1024 * 1024


class ImageTooLargeError(ValueError):
    """图片的像素数超过解码上限。"""


def _check_decode_size(img) -> None:
    """解码前检查像素数，超过上限就拒掉这张图。

    必须在真正解码（load()）之前调用：header 里的尺寸是免费的，
    读完 header 就能判断，不用为一张注定要拒的图分配几百 MB 内存。
    """
    width, height = getattr(img, "size", (0, 0))
    pixels = max(1, int(width)) * max(1, int(height))
    if pixels > MAX_DECODE_PIXELS:
        raise ImageTooLargeError(
            f"图片尺寸过大（{width}×{height}，{pixels} 像素），"
            f"超过解码上限 {MAX_DECODE_PIXELS} 像素"
        )


def _check_livp_entry(archive: zipfile.ZipFile, name: str) -> int:
    """看一眼 zip 条目声明的解压后大小，超过上限就拒。

    先看 header 里的 uncompressed size，不解压就知道要占多大地方 ——
    这正是 zip 炸弹的破绽：文件头很小，声明的内容很大。
    """
    try:
        info = archive.getinfo(name)
    except KeyError:
        return 0
    size = int(info.file_size or 0)
    if size > MAX_LIVP_ENTRY_BYTES:
        raise ValueError(
            f"容器内条目过大（{size} 字节），超过上限 {MAX_LIVP_ENTRY_BYTES} 字节"
        )
    return size


def extract_livp_image(path: Path) -> bytes:
    """从 vivo 的 .livp 容器里取出内嵌的静态照片。"""
    with zipfile.ZipFile(path) as archive:
        for name in archive.namelist():
            if name.lower().endswith(_LIVP_IMAGE_SUFFIXES):
                _check_livp_entry(archive, name)
                return archive.read(name)
    raise ValueError(f"容器里没有静态照片: {path}")


def extract_livp_video(path: Path) -> bytes | None:
    """从 .livp 容器里取出内嵌的视频；没有就返回 None。"""
    with zipfile.ZipFile(path) as archive:
        for name in archive.namelist():
            if name.lower().endswith(_LIVP_VIDEO_SUFFIXES):
                _check_livp_entry(archive, name)
                return archive.read(name)
    return None


def extract_livp_video_to(path: Path, destination: Path) -> bool:
    """把 .livp 里内嵌的视频流式写到 destination；没有视频返回 False。

    不走 extract_livp_video() 那个「整个读进内存」的路子：
    一段十几 MB 的短视频在内存里进出一次就是几十 MB 的峰值，
    而这里本来就是落盘缓存，写出去更省。
    """
    with zipfile.ZipFile(path) as archive:
        for name in archive.namelist():
            if not name.lower().endswith(_LIVP_VIDEO_SUFFIXES):
                continue
            # 流式写也要先看声明的大小：不然一个几百 KB 的容器
            # 能把磁盘写满几百 MB
            _check_livp_entry(archive, name)
            destination.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(name) as src, destination.open("wb") as out:
                shutil.copyfileobj(src, out, length=1024 * 1024)
            return True
    return False


@contextmanager
def open_image(path: Path):
    """打开照片图像，产出与 `PIL.Image.open` 同样的上下文管理器。

    这里同时是解码护栏的落点：所有要读像素的路径都经过这个入口，
    所以像素上限只需在这里守一次。
    """
    path = Path(path)
    if path.suffix.lower() == ".livp":
        with zipfile.ZipFile(path) as archive:
            for name in archive.namelist():
                if name.lower().endswith(_LIVP_IMAGE_SUFFIXES):
                    # 流式读：内嵌的静态图动辄好几 MB，
                    # 整个读进内存再交给 Pillow 没必要
                    _check_livp_entry(archive, name)
                    with archive.open(name) as fp:
                        with Image.open(fp) as img:
                            _check_decode_size(img)
                            yield img
                    return
        raise ValueError(f"容器里没有静态照片: {path}")
    with Image.open(path) as img:
        _check_decode_size(img)
        yield img


def fit_box(size: tuple[int, int], max_size: int) -> tuple[int, int]:
    """按最长边不超过 max_size 算出目标尺寸（保持比例）。

    解码降采样要用这个尺寸当目标：拿 (max_size, max_size) 去 draft 的话，
    4000×3000 的图算出来的缩放比是 min(4000//2000, 3000//2000)=1，
    等于一点没降；按实际比例算出 (2000, 1500) 才能触发 DCT 域的 1/2 缩放。
    """
    width, height = size
    if width <= 0 or height <= 0:
        return (max_size, max_size)
    if width <= max_size and height <= max_size:
        return (width, height)
    scale = max_size / max(width, height)
    return (max(1, int(width * scale)), max(1, int(height * scale)))


def draft_downscale(img, target: tuple[int, int] | None) -> bool:
    """在解码之前告诉解码器「只要这么大的图」，返回是否生效。

    JPEG 走 DCT 域缩放：解码器直接按 1/2、1/4、1/8 的倍率出图，
    4000×3000 的原图只要 320px 的缩略图时，峰值解码分辨率只有 1/8，
    内存和耗时都跟着降一个量级。HEIF 则直接取容器里的内嵌缩略图。

    **必须在 load() 之前调用**：draft 只影响尚未开始的解码，
    图片一旦读进内存就晚了（这是最容易踩空的地方）。
    """
    if not target:
        return False
    width, height = target
    if width <= 0 or height <= 0:
        return False
    draft = getattr(img, "draft", None)
    if draft is None:  # PNG 之类没有 draft 的格式
        return False
    try:
        return draft(None, (width, height)) is not None
    except Exception:  # pragma: no cover - 个别格式的 draft 可能抛异常
        return False


def orient(img):
    """把 EXIF 方向转正，返回该继续用的图。

    Pillow 的 exif_transpose() 默认会返回 image.copy()，也就是又一份
    全尺寸副本；in_place=True 才不复制（没有方向标记时它连 copy 都不做）。
    注意它内部第一件事就是 image.load()，所以必须先 draft 再调它。
    """
    try:
        ImageOps.exif_transpose(img, in_place=True)
        return img
    except TypeError:  # pragma: no cover - Pillow < 9.5 没有 in_place 参数
        return ImageOps.exif_transpose(img)


@contextmanager
def open_oriented(path: Path, max_size: int | None = None, square: bool = False):
    """打开照片图像，并把 EXIF 方向转正。

    max_size 不为空时先请求低分辨率解码：原图只要几百像素宽的缩略图，
    就不必把几千像素的原图整个读进内存再缩。

    square=True 表示最后要的是中心正方形（地图标记），
    这时按正方形算降采样目标，不能按整幅图的短边算。
    """
    with open_image(path) as img:
        if max_size:
            target = (max_size, max_size) if square else fit_box(img.size, max_size)
            draft_downscale(img, target)
        yield orient(img)
