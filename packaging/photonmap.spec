# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 配置：无控制台的 PhotonMap（onedir：dist\\PhotonMap\\）。

用法（仓库根目录）：.venv/Scripts/python.exe -m PyInstaller packaging/photonmap.spec
"""

from pathlib import Path

import os

from PyInstaller.utils.hooks import collect_all

ROOT = Path(SPECPATH).parent

a = Analysis(
    [
        str(ROOT / "packaging" / "entry.py"),
        str(ROOT / "packaging" / "cli_entry.py"),
    ],
    pathex=[str(ROOT)],
    datas=[(str(ROOT / "photonmap" / "templates"), "photonmap/templates")],
    hiddenimports=["piexif", "pillow_heif"],
    # 只靠「不 collect_all」不够：PyInstaller 的 imageio_ffmpeg hook 会自己
    # 把 101 MB 二进制塞进来。必须显式排除，见下面 _bundle_ffmpeg。
    excludes=["anthropic", "pytest", "_pytest"] + (
        [] if os.environ.get("PHOTONMAP_BUNDLE_FFMPEG") == "1" else ["imageio_ffmpeg"]
    ),
)

# ffmpeg 默认**不**打进包：imageio-ffmpeg 的二进制 101 MB，占旧包的 60%，
# 项目只用到 libx264/aac。打包版首次处理视频时按需下载并缓存（ffmpeg_download.py）。
# 本地调试需要带 ffmpeg 时：pip install imageio-ffmpeg 并设 PHOTONMAP_BUNDLE_FFMPEG=1。
_bundle_ffmpeg = os.environ.get("PHOTONMAP_BUNDLE_FFMPEG") == "1"
_ffmpeg_datas, _ffmpeg_binaries, _ffmpeg_hidden = [], [], []
if _bundle_ffmpeg:
    _ffmpeg_datas, _ffmpeg_binaries, _ffmpeg_hidden = collect_all("imageio_ffmpeg")


def _as_toc(entries, typecode):
    """collect_* 给的是 (src, dest_dir)，PyInstaller 要的是 (dest, src, typecode)。"""
    out = []
    for src, dest in entries:
        if src.lower().endswith(".py") or "dist-info" in src.lower():
            continue  # .py 已经是模块，dist-info 只是安装元数据
        if os.path.isdir(src):
            out.append((dest, src, typecode))
        else:
            out.append((os.path.join(dest, os.path.basename(src)), src, typecode))
    return out


a.datas += _as_toc(_ffmpeg_datas, "DATA")
a.binaries += _as_toc(_ffmpeg_binaries, "BINARY")
a.hiddenimports += _ffmpeg_hidden

# 桌面窗口：pywebview 用 pythonnet 调起系统 WebView2。
# 三者必须一起 collect_all，少一个运行时就会出现 CLR 装配错误
# （2026-12-13 的 PoC 实测：加上这三个参数后 exe 能正常弹原生窗口）。
for _module in ("webview", "pythonnet", "clr_loader"):
    _d, _b, _h = collect_all(_module)
    a.datas += _as_toc(_d, "DATA")
    a.binaries += _as_toc(_b, "BINARY")
    a.hiddenimports += _h

# libx265 **不能删**：pillow_heif 的 _pillow_heif.pyd 在导入时就要加载它，
# 缺了它连 HEIC/LIVP 解码都起不来（灯箱大图直接 500）。
# PIL._avif 是 AVIF 支持，扫描器根本不收 .avif，可以安全剔除。
_DROP_BINARIES = ("_avif",)
a.binaries = [
    entry for entry in a.binaries
    if not any(part in entry[0].lower() for part in _DROP_BINARIES)
]

# 文档不参与运行，别打进包里
a.datas = [entry for entry in a.datas if not entry[0].lower().endswith(".md")]

pyz = PYZ(a.pure)

# 两个入口共用一份 PYZ：
#   PhotonMap.exe     —— 无控制台的图形界面（双击用）
#   PhotonMapCli.exe  —— 有控制台的命令行（scan / export / serve / locate / yike）
# GUI 那个的 launcher 只把第一个参数当目录，跑不了子命令；命令行走后者。
#
# 注意：运行时钩子（pyi_rth__*，比如 pyi_rth__tkinter 负责设 TCL_LIBRARY）
# 也混在 a.scripts 里，不能只按脚本名挑——漏掉它们 tkinter 就会报
# "Can't find a usable init.tcl"。所以每个 exe 都要带上钩子。
def _runtime_hooks():
    return [s for s in a.scripts if str(s[0]).startswith("pyi_rth")]


def _scripts_for(name):
    return [s for s in a.scripts if os.path.basename(str(s[1])).lower() == name]


exe = EXE(
    pyz,
    _runtime_hooks() + _scripts_for("entry.py"),
    name="PhotonMap",
    icon=str(ROOT / "packaging" / "app.ico"),
    version=str(ROOT / "packaging" / "version_info.txt"),
    console=False,
    upx=False,
    exclude_binaries=True,
)
exe_cli = EXE(
    pyz,
    _runtime_hooks() + _scripts_for("cli_entry.py"),
    name="PhotonMapCli",
    icon=str(ROOT / "packaging" / "app.ico"),
    version=str(ROOT / "packaging" / "version_info.txt"),
    console=True,
    upx=False,
    exclude_binaries=True,
)
coll = COLLECT(
    exe,
    exe_cli,
    a.binaries,
    a.datas,
    name="PhotonMap",
    upx=False,
)
