"""ffmpeg 封装：抽首帧缩略图与按需转码成 H.264。

拿不到 ffmpeg 时全部降级：`get_ffmpeg()` 返回 None，抽帧/转码直接返回 False，
调用方保持原行为（照片功能不受影响）。

找 ffmpeg 的顺序：imageio-ffmpeg 包里自带的二进制 → 它自己的探测 → PATH 里的系统 ffmpeg
→ 用户缓存里按需下载的便携版。

安装包**不再带 imageio-ffmpeg 的 100 MB 二进制**：那是 exe 变大的主因。
打包版第一次遇到视频时按需下载官方构建并缓存（见 ffmpeg_download.py）；
源码/测试环境默认不联网，本机没有 ffmpeg 时视频功能降级，照片功能不受影响。
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import threading
from pathlib import Path

from . import ffmpeg_download
from .fsutil import replace_with_retry

log = logging.getLogger(__name__)

_TIMEOUT = 300

# Windows 上每次拉起 ffmpeg 都会闪一个控制台窗口；抽帧/转码量大时就是一片弹窗。
# CREATE_NO_WINDOW 让子进程不建控制台（非 Windows 上为 0，无影响）。
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# False 表示还没探测过；None 表示探测过但不可用
_ffmpeg_path: str | None | bool = False

# 探测 ffmpeg 的过程不是原子的：两个线程同时首次进来会各探一遍
# （每遍都要 import imageio_ffmpeg、翻目录、查 PATH）。用锁圈住，
# 后来的线程直接用已探好的结果。
_ffmpeg_lock = threading.Lock()


def _find_bundled_ffmpeg(pkg_dir: Path) -> str | None:
    """在 imageio-ffmpeg 包目录的 binaries/ 下找 ffmpeg。

    打包出来的 exe 里二进制就在 `_internal/imageio_ffmpeg/binaries/`，
    自己找比走 imageio-ffmpeg 的 importlib.resources 稳（冻结环境下
    资源解析不一定能拿到磁盘上的文件）。
    """
    binaries = Path(pkg_dir) / "binaries"
    if not binaries.is_dir():
        return None
    for pattern in ("ffmpeg*.exe", "ffmpeg*"):
        for exe in sorted(binaries.glob(pattern)):
            if exe.is_file():
                return str(exe)
    return None


def get_ffmpeg() -> str | None:
    """返回 ffmpeg 可执行文件路径；不可用返回 None。结果进程内缓存。"""
    global _ffmpeg_path
    with _ffmpeg_lock:
        if _ffmpeg_path is not False:
            return _ffmpeg_path  # type: ignore[return-value]
        candidate = None
        try:
            import imageio_ffmpeg

            candidate = _find_bundled_ffmpeg(Path(imageio_ffmpeg.__file__).parent)
        except Exception:  # 依赖缺失或平台不支持都算不可用
            candidate = None
        if not (candidate and Path(candidate).exists()):
            try:
                import imageio_ffmpeg

                candidate = imageio_ffmpeg.get_ffmpeg_exe()
            except Exception:
                candidate = None
        if not (candidate and Path(candidate).exists()):
            # 都没有：退而找 PATH 里的系统 ffmpeg，用户自己装了就用得上
            found = shutil.which("ffmpeg")
            candidate = found if found and Path(found).exists() else None
        _ffmpeg_path = candidate or None
        return _ffmpeg_path


def _cleanup(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _run(args: list[str], part: Path) -> bool:
    ffmpeg = get_ffmpeg()
    if not ffmpeg:
        # 打包版第一次处理视频时才会走到这里下载；源码/测试里默认不联网。
        installed = ffmpeg_download.ensure_installed()
        if not installed:
            return False
        with _ffmpeg_lock:
            _ffmpeg_path = installed
        ffmpeg = installed
    part.parent.mkdir(parents=True, exist_ok=True)
    try:
        result = subprocess.run(
            [ffmpeg, *args],
            capture_output=True,
            timeout=_TIMEOUT,
            creationflags=_CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("ffmpeg 执行失败：%s", exc)
        _cleanup(part)
        return False
    if result.returncode != 0:
        tail = (result.stderr or b"")[-300:].decode("utf-8", "ignore")
        log.warning("ffmpeg 退出码 %s：%s", result.returncode, tail)
        _cleanup(part)
        return False
    return True


def _part_name(dst: Path) -> Path:
    """临时文件保留正确扩展名：ffmpeg 靠后缀判断容器/编码格式。"""
    return dst.with_name(f"{dst.stem}.part{dst.suffix}")


def extract_frame(src: Path, dst: Path) -> bool:
    """抽第 0.1 秒的画面存成 JPEG；失败返回 False。"""
    part = _part_name(dst)
    ok = _run(
        [
            "-y", "-ss", "0.1", "-i", str(src), "-frames:v", "1",
            "-vf", "scale=min(640\\,iw):-2", "-q:v", "3", str(part),
        ],
        part,
    )
    if not ok or not part.exists():
        _cleanup(part)
        return False
    try:
        replace_with_retry(part, dst)
    except OSError as exc:
        log.warning("缩略图落盘失败：%s", exc)
        _cleanup(part)
        return False
    return True


def transcode_h264(src: Path, dst: Path) -> bool:
    """转成浏览器普遍能播的 H.264 MP4；失败返回 False。"""
    part = _part_name(dst)
    ok = _run(
        [
            "-y", "-i", str(src),
            # 缩到 1920x1920 以内：4K 高码率视频浏览器解不动，降分辨率才播得起来
            "-vf",
            "scale=w=min(iw\\,1920):h=min(ih\\,1920):force_original_aspect_ratio=decrease",
            "-c:v", "libx264", "-preset", "veryfast",
            "-crf", "23", "-pix_fmt", "yuv420p", "-c:a", "aac",
            "-movflags", "+faststart", str(part),
        ],
        part,
    )
    if not ok or not part.exists():
        _cleanup(part)
        return False
    try:
        replace_with_retry(part, dst)
    except OSError as exc:
        log.warning("转码落盘失败：%s", exc)
        _cleanup(part)
        return False
    return True
