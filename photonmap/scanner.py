"""扫描目录，找出所有可能带 EXIF 的图片文件。"""

from __future__ import annotations

import os
from pathlib import Path

IMAGE_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".heic",
    ".heif",
    ".png",
    ".tif",
    ".tiff",
    ".webp",
    ".dng",
    ".livp",  # vivo 的 Live Photo 容器，内嵌静态图
}

# 视频：只有 serve 模式会把它们纳入扫描（导出器仍只认图片）
VIDEO_EXTENSIONS = {".mov", ".mp4", ".m4v"}

MEDIA_EXTENSIONS = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS

# Apple Double 文件：macOS 在非 HFS 卷（U 盘、exFAT、网络盘）上给每个文件
# 都配一个 ``._原名`` 的资源分叉副本，**扩展名与原文件一样**。
#
# 它们不是照片（内容是 4 字节 magic + 填充），解不开。但扫描时会真的去解码：
# 实测 200 张真照片 + 200 个幽灵文件 → 扫描慢 41%（2.38s → 3.36s），
# 外加刷 200 条「缩略图生成失败」日志。相机卡上幽灵文件是成倍的。
APPLEDOUBLE_PREFIX = "._"

# macOS 解压压缩包时产生的目录，里面全是 ``._`` 文件。
MACOSX_DIR = "__MACOSX"

# 已知的系统/软件缓存目录：里面的图片都是缩略图或应用产物，不是用户拍的照片。
#
# **只跳这几个known名字，不跳所有隐藏目录** —— 用户完全可能自己建一个
# ``.我的相册`` 存照片，把隐藏目录一律跳过会让人找不到自己的照片。
# 代价是漏掉没列进来的缓存目录（那也只是多扫一些，不是丢照片）。
SYSTEM_CACHE_DIRS = {
    ".thumbnails",       # GNOME / 各类图片浏览器的缩略图缓存
    ".Trash",            # Linux 回收站
    ".Trash-1000",       # Linux 回收站（带 uid）
    ".Spotlight-V100",   # macOS 索引
    ".fseventsd",        # macOS 文件事件日志
    ".goutputstream-*",  # GIO 临时文件
    ".directory",        # 目录占位文件（不是目录，但同名目录也常见）
    ".@__thumb",         # 缩略图数据库
}

# 派生资源子目录的名字。
#
# PhotonMap 生成的派生资源一律放在 ``<某目录>/files/`` 下面，结构固定：
# ``files/thumbs/``（缩略图）、``files/markers/``（标记图）、
# 导出时还有 ``files/full/``（大图）与 ``files/vendor/``（图标）。
DERIVED_MARKERS = ("thumbs", "markers")

# 导出产物根目录里会有的文件（用来确认「这确实是导出产物」）。
DERIVED_SIBLINGS = (".html", ".kml", ".kmz", ".geojson")


def _normalized(paths) -> set[str]:
    """把路径集合归一化成可比较的绝对路径字符串。

    比较时用绝对路径，否则「D:\\照片」与「D:\\照片\\.」会当成两个不同的目录，
    排除就失效了。
    """
    result: set[str] = set()
    for item in paths or ():
        if item is None:
            continue
        try:
            result.add(os.path.normcase(os.path.abspath(str(item))))
        except (OSError, ValueError):
            continue
    return result


def _is_derived_dir(directory: str) -> bool:
    """这个目录是不是 PhotonMap 的派生资源目录。

    判据（两条都要满足）：
    1. 含 ``thumbs`` 与 ``markers`` 两个子目录；
    2. 它的**上一级**目录里有导出产物文件（``.html`` / ``.kml`` / ``.kmz`` /
       ``.geojson``）。

    第 2 条是为了**不误伤用户自己的相册**：有人建了 ``thumbs`` 和 ``markers``
    两个文件夹装照片，光看第 1 条会把它们全丢掉。加上「同级有导出产物」
    才认——用户不会平白无故在相册里放一个 KML 文件。

    命中时整个目录（含子目录）都跳过——``files/`` 下面除了
    ``thumbs/``、``markers/`` 还有 ``full/``（大图）与 ``vendor/``（图标），
    都是派生资源。
    """
    try:
        with os.scandir(directory) as entries:
            names = {entry.name for entry in entries if entry.is_dir(follow_symlinks=False)}
    except OSError:
        return False
    if not all(marker in names for marker in DERIVED_MARKERS):
        return False
    # 上一级要有导出产物文件
    parent = os.path.dirname(directory.rstrip("\\/"))
    if not parent:
        return False
    try:
        with os.scandir(parent) as entries:
            for entry in entries:
                if entry.is_file(follow_symlinks=False):
                    suffix = os.path.splitext(entry.name)[1].lower()
                    if suffix in DERIVED_SIBLINGS:
                        return True
    except OSError:
        return False
    return False


def scan_directory(
    root: str | Path,
    recursive: bool = True,
    extensions: set[str] | None = None,
    exclude_dirs=None,
    skip_derived: bool = False,
    with_stat: bool = False,
) -> list[Path]:
    """返回目录下所有图片路径，按路径排序。

    `exclude_dirs` 是要跳过的目录（连同它们的子目录）。

    `skip_derived` 默认为 **False**：不要靠目录结构猜「这是不是派生资源」。

    **为什么默认关**（2026-12-17 真实事故）：`thumbs` + `markers` 是极常见的
    目录名，用户自己的照片目录里就可能有；它上一级出现一个 `.html`/`.kml`
    也算不上稀奇。两条都命中时，用户设好的整个照片目录会被判成导出产物
    → **一张照片、一个视频都读不到**。用户显式指定的目录，无论结构如何
    都必须扫；要排除派生资源，请用 `exclude_dirs` 明确告知。

    `with_stat=True` 时额外返回「路径 → stat 结果」的字典：目录遍历本来
    就会拿到每个条目的 stat，顺手留下就不用再 stat 一遍（几千张的目录
    能省几秒磁盘往返）。返回值变成 `(路径列表, stat 字典)`。
    """
    root = Path(root)
    if not root.exists():
        raise FileNotFoundError(f"目录不存在: {root}")
    if root.is_file():
        if root.suffix.lower() in (extensions or IMAGE_EXTENSIONS):
            return ([root], {str(root): root.stat()}) if with_stat else [root]
        return ([], {}) if with_stat else []

    exts = {e.lower() for e in (extensions or IMAGE_EXTENSIONS)}
    excluded = _normalized(exclude_dirs)
    found: list[Path] = []
    stats: dict[str, os.stat_result] = {}

    def collect(directory: str) -> None:
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    name = entry.name
                    if name.startswith(APPLEDOUBLE_PREFIX):
                        # Apple Double 资源分叉：不是照片，跳过（省掉一次解码失败）
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if not recursive:
                            continue
                        if (
                            name == MACOSX_DIR
                            or name in SYSTEM_CACHE_DIRS
                            or name.startswith(".goutputstream-")
                        ):
                            continue
                        pending_dirs.append(entry.path)
                        continue
                    if os.path.splitext(name)[1].lower() in exts:
                        path = Path(entry.path)
                        found.append(path)
                        if with_stat:
                            try:
                                stats[entry.path] = entry.stat()
                            except OSError:
                                pass
        except OSError:
            # 权限不足 / 同步软件临时锁住目录：跳过，别让整次扫描失败
            return

    # 用 os.scandir 而不是 Path.glob("**/*")：上万个目录时快 3 倍以上，
    # 而且顺手拿到了文件类型，不用再对每个条目 stat 一遍。
    pending_dirs = [str(root)]
    root_key = os.path.normcase(os.path.abspath(str(root)))
    while pending_dirs:
        directory = pending_dirs.pop()
        try:
            key = os.path.normcase(os.path.abspath(directory))
        except (OSError, ValueError):
            key = ""
        if key and key in excluded:
            # 整个目录跳过（含子目录）
            continue
        # **用户显式指定的根目录永远要扫**，哪怕它长得像派生资源目录。
        # 只对子目录做自动识别：用户选的目录里可能恰好有 thumbs/markers
        # 子目录（手机相册、Lightroom 导出都常见），父目录里又有个 index.html
        # ——那条判据命中就把整个照片目录清空了（2026-12-17 真实 bug）。
        if skip_derived and key != root_key and _is_derived_dir(directory):
            continue
        collect(directory)
    found.sort()
    return (found, stats) if with_stat else found
