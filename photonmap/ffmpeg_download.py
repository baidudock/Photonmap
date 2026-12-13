"""按需下载 ffmpeg（安装包默认不带，省 100 MB）。

只认一个钉死的发布版本：GitHub 上 BtbN/FFmpeg-Builds 的
``autobuild-2025-12-31-14-28``，取它的 win64-gpl-shared 构建 —— GPL 是因为
项目转码要用 libx264/x265，shared 是因为它比 static 小得多（约 70 MB vs 156 MB）。

下载前先从**同一个发布**取 ``checksums.sha256``，校验通过才解压；
校验和不是写死在代码里的常量，避免发布方重打包后我们拿着过期摘要拒绝安装。
缓存落在 %LOCALAPPDATA%\\photonmap\\ffmpeg，下次直接用。

自动下载只在打包后的 exe 里开启（`sys.frozen`），源码/测试环境不联网；
需要手动装可以跑 ``python -m photonmap.ffmpeg_download --install``。
设置 ``PHOTONMAP_FFMPEG_NO_DOWNLOAD=1`` 可以彻底关掉自动下载。
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import sys
import urllib.request
import zipfile
from io import BytesIO
from pathlib import Path

log = logging.getLogger(__name__)

RELEASE = "autobuild-2025-12-31-14-28"
ASSET = "ffmpeg-n7.1.3-22-g40b336e650-win64-gpl-shared-7.1.zip"
_BASE = (
    "https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/"
    f"{RELEASE}/"
)
CHECKSUMS_URL = _BASE + "checksums.sha256"
DOWNLOAD_URL = _BASE + ASSET
_TIMEOUT = 180


def cache_dir() -> Path:
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "photonmap" / "ffmpeg"


def cached_ffmpeg() -> str | None:
    exe = cache_dir() / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    return str(exe) if exe.is_file() else None


def _expected_sha256(opener) -> str:
    with opener.open(CHECKSUMS_URL, timeout=_TIMEOUT) as response:
        text = response.read().decode("utf-8", "replace")
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[-1].endswith(ASSET):
            digest = parts[0].lower()
            if len(digest) == 64 and all(ch in "0123456789abcdef" for ch in digest):
                return digest
    raise ValueError(f"校验和文件里找不到 {ASSET}")


def _safe_members(archive: zipfile.ZipFile):
    """只取 exe/dll，且路径不能跳出缓存目录（zip slip）。"""
    for info in archive.infolist():
        if info.is_dir():
            continue
        name = Path(info.filename.replace("\\", "/")).name
        if not name or name in (".", ".."):
            continue
        low = name.lower()
        if not (low.endswith(".exe") or low.endswith(".dll")):
            continue
        yield info, name


def _extract(payload: bytes, target: Path) -> str | None:
    target.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(BytesIO(payload)) as archive:
        members = list(_safe_members(archive))
        exe_name = next(
            (name for _info, name in members if name.lower() == "ffmpeg.exe"), None
        )
        if not exe_name:
            raise ValueError("压缩包里没有 ffmpeg.exe")
        for info, name in members:
            with archive.open(info) as src, (target / name).open("wb") as dst:
                shutil.copyfileobj(src, dst)
    exe = target / exe_name
    if os.name != "nt":
        exe.chmod(0o755)
    return str(exe)


def ensure_installed(*, force: bool = False, allow_auto: bool | None = None, opener=None) -> str | None:
    """需要时下载并缓存 ffmpeg；失败返回 None（照片功能不受影响）。"""
    if not force:
        cached = cached_ffmpeg()
        if cached:
            return cached
    if allow_auto is None:
        allow_auto = bool(getattr(sys, "frozen", False)) and (
            os.environ.get("PHOTONMAP_FFMPEG_NO_DOWNLOAD") != "1"
        )
    if not allow_auto:
        log.info(
            "本机没有 ffmpeg，视频功能暂不可用。打包版会自动下载；"
            "源码运行可执行 python -m photonmap.ffmpeg_download --install"
        )
        return None

    opener = opener or urllib.request.build_opener()
    target = cache_dir()
    try:
        expected = _expected_sha256(opener)
        log.warning("正在下载 ffmpeg 便携版（约 70 MB）到 %s，只下载这一次", target)
        with opener.open(DOWNLOAD_URL, timeout=_TIMEOUT) as response:
            payload = response.read()
        actual = hashlib.sha256(payload).hexdigest()
        if actual != expected:
            raise ValueError(f"ffmpeg 校验和不一致：期望 {expected}，实际 {actual}")
        exe = _extract(payload, target)
        log.info("ffmpeg 已安装：%s", exe)
        return exe
    except Exception as exc:
        log.warning("ffmpeg 自动下载失败：%s", exc)
        return None


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--install" not in args:
        print("用法：python -m photonmap.ffmpeg_download --install [--force]")
        return 2
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    exe = ensure_installed(
        force="--force" in args,
        allow_auto=True,
    )
    if not exe:
        print("ffmpeg 安装失败，请检查网络或手动下载后放到 PATH。", file=sys.stderr)
        return 1
    print(f"ffmpeg 已就绪：{exe}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
