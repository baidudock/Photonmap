#!/usr/bin/env python
"""校验打包产物里关键依赖真的进去了。

为什么要有这个脚本：
    packaging\\photonmap.spec 里写了 hiddenimports=["piexif", "pillow_heif"]，
    但 PyInstaller 遇到「装了但没被静态分析到」的模块还好说，遇到
    **根本没装**的模块，只在 warn-photonmap.txt 里留一行 "not found"，
    **打包照样成功**。于是打出来的程序少一个功能，却没有任何报错提示。

    piexif 就是这么丢的：它只在 dev extras 里，打包环境不装它，
    打出来的 exe 里「把定位写回照片」这个功能直接失效（locate.py 里
    import piexif 只在日志里留一句 warning 就返回 False）。

    所以「打包成功」不能当作「包是好的」，得显式断言。

用法：
    python tools/verify_package.py [--dist dist]

退出码 0 表示通过，1 表示有问题。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def _ensure_utf8_stdio() -> None:
    """强制 stdout/stderr 用 UTF-8，别让 CI 的 cp1252 把中文输出打死。

    GitHub Actions 的 Windows runner 默认 locale 是 cp1252，
    `print("模块齐备：…")` 会直接抛 UnicodeEncodeError —— 脚本逻辑明明是对的，
    却因为一行提示信息整个挂掉。本地（中文 Windows / UTF-8）永远复现不出来，
    所以不能靠"换个环境就好了"，得在脚本里自己兜住。

    reconfigure 从 Python 3.7 起可用；万一拿不到（被重定向成不支持的对象），
    就退回 errors="replace"，至少不会抛异常。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


_ensure_utf8_stdio()

# 必须在包里的模块。缺一个都是功能缺失，不是"锦上添花"：
#   piexif      —— 把定位写回照片（locate.py）
#   PIL         —— 所有图片处理的基础
#   pillow_heif —— HEIC / LIVP 解码，缺了灯箱大图直接 500
#   jinja2      —— 模板渲染
#   imageio_ffmpeg —— HEVC 动图转码的 Python 侧接口
REQUIRED_MODULES = ("piexif", "PIL", "pillow_heif", "jinja2", "imageio_ffmpeg")

# 必须是二进制文件（不在 PYZ 里），单独查
REQUIRED_BINARIES = ("ffmpeg",)


def read_pyz_modules(exe: Path) -> set[str]:
    """打开 exe 里的 PYZ 归档，返回里面所有模块名。

    读不出来就抛异常 —— 由调用方转成一句人话，
    不能让 PyInstaller 的 traceback 直接糊到 CI 日志里。
    """
    from PyInstaller.archive.readers import CArchiveReader

    reader = CArchiveReader(str(exe))
    return set(reader.open_embedded_archive("PYZ.pyz").toc)


def find_missing_modules(names: set[str], required=REQUIRED_MODULES) -> list[str]:
    """给一份模块名，返回其中缺了哪些必检项。"""
    return [m for m in required if m not in names]


def find_binaries(dist_dir: Path) -> tuple[list[str], list[str]]:
    """查 ffmpeg 之类的二进制有没有落到 _internal 里。返回 (已找到, 缺失)。"""
    internal = dist_dir / "PhotonMap" / "_internal"
    found: list[str] = []
    missing: list[str] = []
    for stem in REQUIRED_BINARIES:
        hits = list(internal.rglob(f"{stem}*.exe")) if internal.exists() else []
        if hits:
            found.append(f"{stem} → {hits[0].name}")
        else:
            missing.append(stem)
    return found, missing


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="校验打包产物里的关键依赖")
    parser.add_argument("--dist", default="dist", help="dist 目录（默认 dist）")
    args = parser.parse_args(argv)

    dist_dir = Path(args.dist)
    app_dir = dist_dir / "PhotonMap"
    exe = app_dir / "PhotonMapCli.exe"

    if not exe.exists():
        print(f"没找到 {exe} —— 先跑 .\\build_exe.ps1", file=sys.stderr)
        return 1

    problems: list[str] = []

    try:
        names = read_pyz_modules(exe)
    except ImportError:
        print("未安装 PyInstaller，无法校验包内模块", file=sys.stderr)
        return 1
    except Exception as exc:
        # 不是合法的 PyInstaller 归档 —— 多半是打包中断了，
        # 或者 exe 被别的东西替换了。总之这个包不能用。
        print(f"读不出 {exe} 里的模块归档：{exc}", file=sys.stderr)
        return 1

    missing = find_missing_modules(names)
    if missing:
        problems.append("exe 里缺少模块：" + ", ".join(missing))
    else:
        print("模块齐备：" + ", ".join(REQUIRED_MODULES))

    found_bin, missing_bin = find_binaries(dist_dir)
    if missing_bin:
        problems.append("exe 里缺少二进制：" + ", ".join(missing_bin))
    else:
        for item in found_bin:
            print(f"二进制已进包：{item}")

    if problems:
        for p in problems:
            print("✗ " + p, file=sys.stderr)
        return 1

    print("打包产物校验通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
