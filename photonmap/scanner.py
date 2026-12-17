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


def scan_directory(
    root: str | Path,
    recursive: bool = True,
    extensions: set[str] | None = None,
    exclude_dirs=None,
) -> list[Path]:
    """返回目录下所有图片路径，按路径排序。

    `exclude_dirs` 是要跳过的目录（连同它们的子目录）。

    **为什么需要它**：工作目录（缩略图、标记图、vendor 图标、导出产物）
    如果被放在照片目录里面，它里面的图片会被当成照片扫进来。
    实测 5 张真实照片 + 工作目录内 44 个派生图片 → 扫出 49 张，
    用户得逐张删掉那些假照片。
    """
    root = Path(root)
    if not root.exists():
        raise FileNotFoundError(f"目录不存在: {root}")
    if root.is_file():
        return [root] if root.suffix.lower() in (extensions or IMAGE_EXTENSIONS) else []

    exts = {e.lower() for e in (extensions or IMAGE_EXTENSIONS)}
    excluded = _normalized(exclude_dirs)
    found: list[Path] = []

    def collect(directory: str) -> None:
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        if recursive:
                            pending_dirs.append(entry.path)
                        continue
                    if os.path.splitext(entry.name)[1].lower() in exts:
                        found.append(Path(entry.path))
        except OSError:
            # 权限不足 / 同步软件临时锁住目录：跳过，别让整次扫描失败
            return

    # 用 os.scandir 而不是 Path.glob("**/*")：上万个目录时快 3 倍以上，
    # 而且顺手拿到了文件类型，不用再对每个条目 stat 一遍。
    pending_dirs = [str(root)]
    while pending_dirs:
        directory = pending_dirs.pop()
        try:
            key = os.path.normcase(os.path.abspath(directory))
        except (OSError, ValueError):
            key = ""
        if key and key in excluded:
            # 整个目录跳过（含子目录）
            continue
        collect(directory)
    return sorted(found)
