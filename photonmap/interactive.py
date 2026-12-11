# -*- mode: python ; coding: utf-8 -*-
"""交互式菜单：给不熟悉命令行的用户一个「双击就能用」的入口。

PhotonMapCli.exe 是带控制台的**命令行**程序：没有子命令时 argparse 直接报错
退出（退出码 2），控制台窗口跟着进程一起被系统关掉，双击就是「一闪而过」，
什么都来不及看。

打包入口（``packaging/cli_entry.py``）检测到「没给任何参数」就转到这里的菜单；
菜单跑完还会停一下等用户看完输出，再把窗口收掉。

菜单只负责收集参数，真正的活儿还是交给 ``photonmap.cli`` 的各子命令，
所以命令行和界面两边的行为完全一致。
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from . import __version__

# 一刻相册 Cookie 的默认落点：跟文档里教用户放的位置一致。
# 为什么必须兜底这一条：环境变量是进程启动时从父进程继承的，而双击 exe 启动的
# 进程继承的是「资源管理器」的环境块——用 setx 写的用户级变量在已经开着的
# 资源管理器里不会生效，双击时根本读不到 YIKE_COOKIE_FILE。
DEFAULT_COOKIE_FILE = Path.home() / ".photonmap" / "yike-cookie.txt"

MENU = """
============================================================
 PhotonMap —— 把照片变成地图
============================================================
 1) 从一刻相册拉相片（云相册 → 本地）
 2) 扫描目录：看看哪些照片带 GPS
 3) 导出地图文件（KML / GeoJSON / 网页）
 4) 启动本地服务，在浏览器里实时看照片
 5) 手工补录位置（给没有 GPS 的照片钉坐标）
 0) 退出
"""


# ---------------------------------------------------------------- 小工具


def _set_console_title(title: str) -> None:
    """给控制台窗口换个标题，双击时能认出这是谁。"""
    try:
        ctypes.windll.kernel32.SetConsoleTitleW(title)
    except Exception:  # pragma: no cover - 非 Windows 或没控制台
        pass


def _ask(prompt: str, default: str = "") -> str:
    """问一句，回车用默认值。"""
    suffix = f" [{default}]" if default else ""
    raw = input(f"{prompt}{suffix}: ").strip().lstrip("\ufeff")
    return raw or default


def _ask_yes(prompt: str, default: bool = True) -> bool:
    raw = input(f"{prompt} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
    if not raw:
        return default
    return raw in ("y", "yes", "是", "好")


def _ask_dir(prompt: str, default: str = "") -> str:
    """问目录。从资源管理器复制路径会带引号，这里去掉。"""
    raw = _ask(prompt, default).strip().strip('"')
    return raw


def _pick_dir(initial: str, title: str) -> str:
    """弹图形化文件夹选择器；没有桌面环境时返回空串，交给调用方回退。

    跟 GUI 启动器用的是同一个自绘选择器（左边直接列盘符，不用先点「此电脑」）。
    CLI 是控制台程序，但 Windows 上照样能弹 Tk 窗口；打包时两个 exe 都带了
    tkinter 运行时钩子。无 DISPLAY、tcl 缺失、远程会话等情况下不能让它把菜单带崩。
    """
    try:
        from .folder_picker import pick_directory

        return pick_directory(initial=initial, title=title)
    except Exception as exc:  # pragma: no cover - 取决于运行环境
        # 别静默降级：用户会以为「点了没反应」。说清楚为什么又回到输路径。
        print(f"（图形选择窗口打不开，改用手输路径：{type(exc).__name__}: {exc}）")
        return ""


def _ask_source_dir(prompt: str, default: str = "") -> str:
    """选一个「已经存在的照片目录」：优先图形窗口，取消则回退到粘贴路径。

    只用于输入目录。输出目录（导出到哪、下载到哪）可能还不存在，
    自绘选择器只认已存在的文件夹，所以那边保留手输 + 默认值。
    """
    picked = _pick_dir(default, prompt)
    if picked:
        print(f"已选择：{picked}")
        return picked.strip().strip('"')
    return _ask_dir(f"{prompt}（回车用默认值，或粘贴完整路径）", default)


def _ask_int(prompt: str, default: int = 0) -> int:
    raw = _ask(prompt, str(default) if default else "")
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        print(f"「{raw}」不是数字，用 {default}")
        return default


def _run(argv: list[str]) -> int:
    """把参数交给真正的命令行。测试时替换掉它就行，不用联网。"""
    from .cli import main

    return main(argv)


# ---------------------------------------------------------------- 各菜单项


def _resolve_cookie() -> tuple[str | None, str | None]:
    """找一刻相册的 Cookie。

    返回 (Cookie 内容, Cookie 文件路径)，两个都拿不到就返回 (None, None)。

    文件优先：路径能直接交给 ``--cookie-file``，明文就不用进 argv
    （命令行里的明文 Cookie 会被任务管理器、``wmic process`` 看见）。
    """
    candidates: list[str] = []
    env_file = os.environ.get("YIKE_COOKIE_FILE")
    if env_file:
        candidates.append(env_file)
    if DEFAULT_COOKIE_FILE.is_file():
        candidates.append(str(DEFAULT_COOKIE_FILE))
    for path in candidates:
        try:
            text = Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if text:
            return text, path

    env_cookie = os.environ.get("YIKE_COOKIE")
    if env_cookie and env_cookie.strip():
        return env_cookie.strip(), None

    print("没找到一刻相册的 Cookie。")
    print("  取法：浏览器登录 https://photo.baidu.com → F12 → Network → 刷新页面")
    print("       → 点任意一个请求 → Request Headers → 复制整串 Cookie（要含 BDUSS）")
    print("       → 存成文本文件")
    answer = _ask("Cookie 文件路径（回车跳过这个功能）", "")
    answer = answer.strip().strip('"')
    if not answer:
        return None, None
    try:
        text = Path(answer).read_text(encoding="utf-8").strip()
    except OSError as exc:
        print(f"读不了 Cookie 文件：{exc}")
        return None, None
    if not text:
        print("这个文件是空的")
        return None, None
    return text, answer


def _action_yike() -> None:
    """从一刻相册拉相片。"""
    cookie, cookie_file = _resolve_cookie()
    if not cookie and not cookie_file:
        return

    from .cloud import yike

    client = yike.YikeClient(cookie or "", bdstoken="")
    print("正在读取相册列表…")
    try:
        albums = client.list_albums()
    except yike.YikeAuthError as exc:
        # 最常见的故障：Cookie 过期。以前会一路抛到主菜单，只显示「出错了：errno=-6」，
        # 用户根本不知道要重新登录。这里把该做的事说清楚，并指出该改哪个文件。
        print(f"一刻相册登录失效：{exc}")
        if cookie_file:
            print(f"  当前 Cookie 文件：{cookie_file}")
            print("  用新 Cookie 覆盖这个文件，再重新选 1 即可。")
        else:
            print("  当前 Cookie 来自环境变量或手输，更新后重新选 1。")
        return
    if not albums:
        print("一个相册都没有（Cookie 可能已经失效）")
        return
    print(f"共 {len(albums)} 个相册：")
    for index, album in enumerate(albums, 1):
        count = album.file_count or 0
        print(f"  {index}) {album.title}（{count} 个文件）")

    raw = _ask("拉哪个相册（序号或标题）", "1")
    album = None
    if raw.isdigit() and 1 <= int(raw) <= len(albums):
        album = albums[int(raw) - 1]
    else:
        for item in albums:
            if item.title == raw or item.album_id == raw:
                album = item
                break
    if album is None:
        print("没找到这个相册")
        return

    default_dir = str(Path.home() / "Pictures" / "PhotonMap" / album.title)
    output = _ask_dir("下载到哪个目录", default_dir)
    if not output:
        print("没有输出目录，取消了")
        return

    limit = _ask_int("最多拉几个文件（回车 = 全部）", 0)
    force = _ask_yes("重新下载已存在的文件？", default=False)

    argv = ["yike", "--album", album.album_id, "-o", output]
    if limit:
        argv += ["--limit", str(limit)]
    if force:
        argv.append("--force")

    temp_cookie = None
    if cookie_file:
        argv += ["--cookie-file", cookie_file]
    elif cookie:
        # 明文 Cookie 不进 argv：写成临时文件，用完就删。
        handle, temp_path = tempfile.mkstemp(prefix="photonmap-cookie-", suffix=".txt")
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(cookie)
        temp_cookie = temp_path
        argv += ["--cookie-file", temp_path]

    try:
        print()
        _run(argv)
    finally:
        if temp_cookie:
            try:
                os.unlink(temp_cookie)
            except OSError:
                pass

    print()
    if _ask_yes("要现在打开地图看看这些照片吗？", default=True):
        if _open_gui(output):
            print("已打开 PhotonMap 图形界面，浏览器会自动出来。")
        else:
            print(f"没找到 PhotonMap.exe。手动运行：")
            print(f"  photonmap serve \"{output}\"")


def _action_scan() -> None:
    """扫描本地目录。"""
    source = _ask_source_dir("照片目录", str(Path.home() / "Pictures"))
    if not source:
        return
    _run(["scan", source])


def _action_export() -> None:
    """导出地图文件。"""
    source = _ask_source_dir("照片目录", str(Path.home() / "Pictures"))
    if not source:
        return
    # 输出目录可能还不存在，自绘选择器只认已存在的文件夹，所以这边仍是手输
    output = _ask_dir("导出到哪个目录", str(Path(source) / "_photonmap_export"))
    if not output:
        return
    print("  可选格式：kml geojson earth_web leaflet google baidu amap（空格分隔）")
    raw = _ask("导出哪些格式", "kml")
    formats = [item for item in raw.replace(",", " ").split() if item]
    argv = ["export", source, "-o", output]
    for item in formats:
        argv += ["-f", item]
    if "earth_web" in formats:
        print("  earth_web 供 Google Earth 网页版导入：图片得是公网能访问的地址，网页版读不到本机文件")
        base = _ask("图片的公开地址前缀（留空＝把缩略图编进 KML，照片不出本机）")
        if base:
            argv += ["--image-base-url", base]
        else:
            argv += ["--image-mode", "base64"]
    _run(argv)


def _action_serve() -> None:
    """启动本地服务（阻塞，Ctrl+C 结束）。"""
    source = _ask_source_dir("照片目录", str(Path.home() / "Pictures"))
    if not source:
        return
    port = _ask_int("端口", 8765)
    print("启动中，浏览器会自动打开；按 Ctrl+C 结束。")
    try:
        _run(["serve", source, "--port", str(port)])
    except KeyboardInterrupt:
        print("已停止")


def _action_locate() -> None:
    """手工补录位置。"""
    source = _ask_source_dir("照片目录", str(Path.home() / "Pictures"))
    if not source:
        return
    print("  1) 按最佳候选自动补位")
    print("  2) 钉在指定坐标（给文件名或全部）")
    print("  3) 清除人工定位")
    print("  4) 把旁车坐标写进 EXIF")
    choice = _ask("选哪个操作", "1")

    argv = ["locate", source]
    if choice == "1":
        argv.append("--apply-candidates")
    elif choice == "2":
        value = _ask("坐标（纬度,经度），例如 30.1,120.2", "")
        if not value:
            print("没给坐标，取消了")
            return
        argv += ["--set", value]
        files = _ask("处理哪些文件（文件名逗号分隔，回车 = 全部）", "")
        if files:
            argv += ["--files", files]
        else:
            argv.append("--all")
    elif choice == "3":
        argv += ["--clear", "--all"]
    elif choice == "4":
        argv.append("--embed-sidecars")
    else:
        print("没这个选项")
        return
    _run(argv)


def _open_gui(directory: str) -> bool:
    """启动同目录下的 PhotonMap.exe（图形界面）。"""
    exe = Path(sys.executable).with_name("PhotonMap.exe")
    if not exe.is_file():
        return False
    try:
        subprocess.Popen([str(exe), str(directory)])
    except OSError:
        return False
    return True


# ---------------------------------------------------------------- 主菜单


def run_interactive() -> int:
    """跑交互式主菜单，返回进程退出码。"""
    # 菜单自己 print 中文（MENU 里的选项、提示语），
    # 在 cp1252 控制台上一样会 UnicodeEncodeError。
    # cli.main() 里已经有一份，这里再调一次 —— 交互式菜单不走 main()。
    from .cli import _ensure_utf8_stdio

    _ensure_utf8_stdio()
    _set_console_title("PhotonMap")
    print(f"PhotonMap {__version__}")
    while True:
        print(MENU)
        try:
            choice = _ask("请选择", "1")
        except (EOFError, KeyboardInterrupt):
            print()
            return 0

        try:
            if choice == "1":
                _action_yike()
            elif choice == "2":
                _action_scan()
            elif choice == "3":
                _action_export()
            elif choice == "4":
                _action_serve()
            elif choice == "5":
                _action_locate()
            elif choice == "0":
                print("再见。")
                return 0
            else:
                print("没这个选项。")
        except (EOFError, KeyboardInterrupt):
            print("\n已中断。")
            return 0
        except Exception as exc:  # 别让一个菜单项把整个程序带崩
            print(f"出错了：{exc}", file=sys.stderr)
        print()
