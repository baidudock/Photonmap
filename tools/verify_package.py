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
import subprocess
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
#   webview / pythonnet / clr_loader —— 原生桌面窗口（系统 WebView2 的桥）
# imageio_ffmpeg 不再必检：ffmpeg 改成首次用视频时按需下载，不进安装包。
REQUIRED_MODULES = (
    "piexif", "PIL", "pillow_heif", "jinja2", "webview", "pythonnet", "clr_loader"
)

# 必须是二进制文件（不在 PYZ 里），单独查。
# Python.Runtime.dll 是 pythonnet 的运行时，缺了桌面窗口起不来。
REQUIRED_BINARIES = ("Python.Runtime.dll",)
# ffmpeg 可选：本地调试时可以设 PHOTONMAP_BUNDLE_FFMPEG=1 打进去
OPTIONAL_BINARIES = ("ffmpeg*.exe",)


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


def find_binaries(dist_dir: Path) -> tuple[list[str], list[str], list[str]]:
    """查关键二进制有没有落到 _internal 里。

    返回 (必检已找到, 必检缺失, 可选已找到)。ffmpeg 属于可选。
    """
    internal = dist_dir / "PhotonMap" / "_internal"
    found: list[str] = []
    missing: list[str] = []
    optional: list[str] = []
    for pattern in REQUIRED_BINARIES:
        hits = list(internal.rglob(pattern)) if internal.exists() else []
        if hits:
            found.append(f"{pattern} → {hits[0].name}")
        else:
            missing.append(pattern)
    for pattern in OPTIONAL_BINARIES:
        hits = list(internal.rglob(pattern)) if internal.exists() else []
        if hits:
            optional.append(f"{pattern} → {hits[0].name}")
    return found, missing, optional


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

    found_bin, missing_bin, optional_bin = find_binaries(dist_dir)
    if missing_bin:
        problems.append("exe 里缺少二进制：" + ", ".join(missing_bin))
    else:
        for item in found_bin:
            print(f"二进制已进包：{item}")
    for item in optional_bin:
        print(f"可选二进制已进包：{item}")

    problems.extend(_post_checks(dist_dir, app_dir, exe))

    if problems:
        for p in problems:
            print("✗ " + p, file=sys.stderr)
        return 1

    print("打包产物校验通过")
    return 0


def _post_checks(dist_dir: Path, app_dir: Path, exe: Path) -> list[str]:
    """产物健康检查：光看文件在不在不够，得真能跑起来。"""
    problems: list[str] = []

    # base_library.zip 缺了，exe 会报「Failed to import encodings module」
    # 直接起不来。这个文件偶尔会在打包中断/并发时漏掉，
    # 光看 exe 在不在根本发现不了。
    base_library = app_dir / "_internal" / "base_library.zip"
    if not base_library.exists():
        problems.append(
            f"缺少 {base_library} —— exe 会起不来"
            "（报 Failed to import encodings module）；"
            "清空 dist\\PhotonMap 与 build\\photonmap 后重跑 .\\build_exe.ps1"
        )
    else:
        print(f"基础库已进包：base_library.zip（{base_library.stat().st_size} B）")

    # 最直接的健康检查：真跑一下。包坏了、缺文件、版本不对都在这里露出来。
    #
    # 只在 exe 看着像真程序时才跑：单测里造的是「结构合法但不是真 exe」的
    # 档案（为了读 PyInstaller 归档），那种文件一跑就报
    # 「该版本的 %1 与你运行的 Windows 版本不兼容」—— 那是测试造的假象，
    # 不是产物有问题。
    if _looks_like_windows_exe(exe):
        try:
            proc = subprocess.run(
                [str(exe), "--version"],
                capture_output=True, text=True, timeout=60,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            problems.append(f"跑不了 {exe.name} --version：{exc}")
        else:
            out = (proc.stdout or "").strip()
            if proc.returncode != 0 or not out:
                problems.append(
                    f"{exe.name} --version 跑不起来（exit={proc.returncode}）："
                    f"{(proc.stderr or '').strip()[:200]}"
                )
            else:
                print(f"exe 可运行：{out}")
    else:
        print("跳过运行 exe 检查（文件头不是 PE，单测用的假档案）")

    return problems


def _looks_like_windows_exe(path: Path) -> bool:
    """看文件头是不是 PE（MZ）。

    真 exe 开头是 MZ；PyInstaller 归档也是，但单测造的那种
    「结构合法」的假档案头不对。判断不了就不跑 —— 跑不了不等于包坏了。
    """
    try:
        with path.open("rb") as fh:
            return fh.read(2) == b"MZ"
    except OSError:
        return False


if __name__ == "__main__":
    raise SystemExit(main())
