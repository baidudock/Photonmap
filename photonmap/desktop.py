"""原生桌面窗口模式：用系统 WebView2 承载现有本地页面，不再开浏览器。

为什么单独成一个模块而不是直接改 launcher：
- launcher 是「Tk 小面板 + 系统浏览器」的老形态，命令行和测试都还在用；
- 桌面模式要走 pywebview 自己的事件循环（Windows 上必须在主线程），
  两个 mainloop 不能同时跑。所以由本模块接管主流程，失败时再退回老形态。

打包用的是系统自带的 WebView2 Runtime（Win10/11 基本都有），
不往包里塞 Chromium；没有 pywebview / WebView2 时自动退回浏览器，
不让程序直接打不开。
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sys
import webbrowser
from pathlib import Path

from . import launcher
from .api.common import ENGINES

log = logging.getLogger("photonmap.desktop")

# 百度地图域名在桌面 WebView2 里直连的代理绕过规则。
# 背景（2026-12-28 实测）：本机开着 Veee 系统代理（localhost:15236）时，
# 直连百度瓦片平均 0.10s、全部瓦片 0.21s 加载完；走 Veee 代理时瓦片 TLS 握手
# 卡 12~20 秒超时，一批瓦片要 20s 才拉完。而 WebView2 默认跟随系统代理。
# 只给百度系域名配绕过，Google 地图等仍走系统代理，不动全局代理设置。
_BAIDU_PROXY_BYPASS = (
    "<local>",
    "localhost",
    "127.0.0.1",
    "127.0.0.0/8",
    "baidu.com",
    "*.baidu.com",
    "bdimg.com",
    "*.bdimg.com",
    "bdstatic.com",
    "*.bdstatic.com",
)


def webview_proxy_bypass_args(
    proxy_enabled: bool, proxy_server: str, proxy_override: str = ""
) -> str:
    """纯函数：根据 Windows 系统代理配置生成 WebView2 附加启动参数。

    未开启系统代理（或没填代理地址）时返回空串，保持默认直连行为。
    注意 Chromium 的 ``--proxy-bypass-list`` 单独给时不一定生效（官方说明要求
    与 ``--proxy-server`` 一起用），所以把系统代理地址显式带上，并把 Windows
    ``ProxyOverride`` 里的规则一并保留（分号转逗号），再补上本机与百度域名。
    """
    server = "".join((proxy_server or "").split())
    if not proxy_enabled or not server:
        return ""

    rules: list[str] = list(_BAIDU_PROXY_BYPASS)
    for raw in (proxy_override or "").replace(";", ",").split(","):
        item = "".join(raw.split())
        if item and item not in rules:
            rules.append(item)
    return (
        f"--proxy-server={server} "
        f"--proxy-bypass-list={','.join(rules)}"
    )


def _system_proxy_config() -> tuple[bool, str, str]:
    """读 Windows IE/系统代理设置；非 Windows 或读失败时返回未启用。"""
    if sys.platform != "win32":
        return False, "", ""
    try:
        import winreg

        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        )
        try:
            enabled = bool(winreg.QueryValueEx(key, "ProxyEnable")[0])
            server = str(winreg.QueryValueEx(key, "ProxyServer")[0] or "")
        except OSError:
            enabled, server = False, ""
        try:
            override = str(winreg.QueryValueEx(key, "ProxyOverride")[0] or "")
        except OSError:
            override = ""
        winreg.CloseKey(key)
        return enabled, server, override
    except Exception:
        log.debug("读取系统代理配置失败", exc_info=True)
        return False, "", ""


@contextlib.contextmanager
def _webview_proxy_env():
    """在 WebView2 创建期间设置代理绕过参数，结束后恢复原环境变量。

    pywebview 会显式设 AdditionalBrowserArguments，会覆盖 Chromium 的普通
    --proxy-* 参数吗？实测（2026-12-28 WebView2 146）环境变量
    WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS 仍会被 WebView2 加载器一并采纳，
    且只影响本进程的 WebView2 子进程，不影响系统全局设置。
    """
    extra = webview_proxy_bypass_args(*_system_proxy_config())
    env_name = "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"
    old = os.environ.get(env_name)
    if extra:
        os.environ[env_name] = (old.strip() + " " + extra).strip() if old else extra
    try:
        yield
    finally:
        if old is None:
            os.environ.pop(env_name, None)
        else:
            os.environ[env_name] = old


def available() -> bool:
    """能不能用原生窗口。只探导入，不在这里起 GUI。"""
    try:
        import webview  # noqa: F401
    except Exception as exc:  # ImportError / DLL 加载失败 / CLR 初始化失败
        log.info("pywebview 不可用，退回浏览器模式：%s", exc)
        return False
    return True


def _storage_dir() -> str:
    """WebView2 用户数据目录。

    private_mode=False 是为了留住 localStorage —— 地图 key、底图选择这些设置
    存在页面里，关掉窗口再打开不该重填。
    """
    return str(launcher._log_dir() / "webview")


def build_menu(view, on_action, change_dir, open_browser, quit_app):
    """左上角原生菜单栏：低频入口从侧栏迁到这里，侧栏只留核心照片流。

    按用途分成「文件 / 照片 / 视图 / 工具 / 设置」五个顶级菜单；
    每项通过 on_action(action) 调页面里的 window.photonmapMenu(action)。
    浏览器回退模式没有原生菜单，页面侧栏会保持完整入口（见 shell.html 的
    native-menu-mode）。
    """
    def act(title, action):
        return view.menu.MenuAction(title, lambda: on_action(action))

    def sep():
        return view.menu.MenuSeparator()

    engine_items = [
        act(info["label"], "engine:" + key)
        for key, info in ENGINES.items()
    ]
    return [
        view.menu.Menu("文件", [
            view.menu.MenuAction("更换照片目录…", change_dir),
            act("管理照片文件夹…", "folders"),
            act("排除子文件夹…", "excludes"),
            sep(),
            act("定位数据备份…", "backup"),
            sep(),
            act("收起设置面板", "settings-close"),
            view.menu.MenuAction("在浏览器中打开", open_browser),
            view.menu.MenuAction("退出", quit_app),
        ]),
        view.menu.Menu("照片", [
            act("待确认定位", "pending"),
            act("按时间分组批量定位", "groups"),
            act("播放轨迹", "tour"),
        ]),
        view.menu.Menu("视图", [
            view.menu.Menu("地图引擎", engine_items),
            sep(),
            act("靠边收起侧栏", "dock"),
            act("统计", "stats"),
            act("找地点", "search"),
        ]),
        view.menu.Menu("工具", [
            act("回收站", "trash"),
            act("地点回收站", "geo-trash"),
        ]),
        view.menu.Menu("设置", [
            act("地图密钥…", "keys"),
            act("定位写入 EXIF…", "write-exif"),
            sep(),
            act("导出文件位置…", "export-settings"),
        ]),
    ]


def run(root_path, *, view=None, server_factory=None, exclude_dirs=None) -> int:
    """起本地服务并打开一个原生窗口；窗口关掉就停服务。"""
    if view is None:
        import webview as view
    if server_factory is None:
        server_factory = launcher.LauncherServer

    def _make_server(target):
        # 自定义 server_factory（测试用）可能不接受 exclude_dirs；
        # 有排除项且对方支持时才传，保持既有调用方零影响。
        srv = None
        if exclude_dirs:
            try:
                srv = server_factory(target, exclude_dirs=exclude_dirs)
            except TypeError:
                srv = None
        if srv is None:
            srv = server_factory(target)
        try:
            # 内层 LiveServer 标记桌面模式（导出位置接口回报用）；测试桩没有 server 属性就标在自身
            getattr(srv, "server", srv).desktop_mode = True
        except Exception:
            pass
        return srv

    server = _make_server(root_path)
    current = {"server": server}
    server.start()

    def stop_server() -> None:
        active = current["server"]
        current["server"] = None
        if active is not None:
            try:
                active.stop()
            except Exception:
                launcher._log_exception()

    def open_browser() -> None:
        active = current["server"]
        if active is not None:
            webbrowser.open(active.url)

    def change_dir() -> None:
        """菜单里的「换照片目录」：先起新服务成功，再切窗口地址。"""
        choice = launcher._ask_directory()
        if not choice:
            return
        path = Path(choice)
        if not path.is_dir():
            launcher._error_box(f"照片目录不存在：{path}")
            return
        try:
            new_server = _make_server(path)
            new_server.start()
        except Exception as exc:
            launcher._log_exception()
            launcher._error_box(f"换目录失败：{exc}")
            return
        old = current["server"]
        current["server"] = new_server
        window.load_url(new_server.url)
        new_server.start_scan()
        try:
            launcher._save_folders(new_server.server.library.roots)
        except Exception:
            launcher._log_exception()
        if old is not None:
            try:
                old.stop()
            except Exception:
                launcher._log_exception()

    def quit_app() -> None:
        window.destroy()

    def on_action(action: str) -> None:
        """原生菜单项 → 页面桥接函数（shell.js 的 window.photonmapMenu）。"""
        try:
            window.evaluate_js(
                "window.photonmapMenu && window.photonmapMenu(%s)"
                % json.dumps(action)
            )
        except Exception:
            launcher._log_exception()

    def on_loaded() -> None:
        """进原生菜单模式：侧栏隐藏已迁移的入口，浏览器模式不受影响。"""
        try:
            window.evaluate_js(
                "document.body && document.body.classList.add('native-menu-mode')"
            )
        except Exception:
            launcher._log_exception()

    # pywebview 的菜单要 Menu / MenuAction 对象，不能塞裸元组
    window = view.create_window(
        "PhotonMap 照片地图",
        url=server.url,
        width=1280,
        height=820,
        min_size=(900, 600),
        menu=build_menu(view, on_action, change_dir, open_browser, quit_app),
    )
    window.events.loaded += on_loaded

    def on_ready() -> None:
        """页面已经能看了，再让照片一批批加载。"""
        try:
            active = current["server"]
            if active is not None:
                active.start_scan()
        except Exception:
            launcher._log_exception()

    def on_closed() -> None:
        stop_server()

    window.events.closed += on_closed
    # pywebview 默认 ALLOW_DOWNLOADS=False 会把 <a download> 静默取消。
    # 开启后 WebView2 下载会弹原生「另存为」对话框（SaveFileDialog），
    # 对应设置里的「每次询问」，也保证任何回退下载不会再静默丢失。
    try:
        view.settings["ALLOW_DOWNLOADS"] = True
    except Exception:
        pass
    try:
        # start 会阻塞到窗口关闭；func 在 GUI 起来之后回调。
        with _webview_proxy_env():
            view.start(
                func=on_ready,
                private_mode=False,
                storage_path=_storage_dir(),
            )
    finally:
        # 万一窗口没发 closed 事件（GUI 崩了），服务也不能留在后台。
        stop_server()
    return 0


def main(argv: list[str] | None = None, dialog=None) -> int:
    """双击入口：选目录 → 原生窗口；没有 WebView2 就退回浏览器。"""
    argv = list(sys.argv if argv is None else argv)
    launcher._setup_logging()
    launcher._enable_dpi_awareness()

    # 逃生开关：桌面窗口有问题时照样能用老办法
    browser_args = [item for item in argv[1:] if item in ("--browser", "--browser-mode")]
    args = [item for item in argv if item not in browser_args]
    if browser_args or not available():
        return launcher.main(args, dialog)

    folders: list[Path] = []
    if len(args) > 1 and args[1].strip():
        folders = [Path(args[1].strip().strip('"'))]
    else:
        folders = launcher._load_saved_folders()
        if not folders:
            choice = (dialog or launcher._ask_directory)()
            if not choice:
                return 0
            folders = [Path(choice)]

    valid = [item for item in folders if item.is_dir()]
    if not valid:
        launcher._error_box(f"照片目录不存在：{folders[0]}")
        return 1
    try:
        return run(valid, exclude_dirs=launcher._load_saved_excludes())
    except Exception as exc:
        launcher._log_exception()
        launcher._write_log([f"桌面窗口启动失败，退回浏览器模式：{exc!r}\n"])
        return launcher.main(args, dialog)


if __name__ == "__main__":  # pragma: no cover - 手动调试用
    raise SystemExit(main())
