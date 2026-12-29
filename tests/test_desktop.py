"""桌面窗口的单元测试：用假 webview 驱动，CI 上没有 GUI 也能跑。"""

from __future__ import annotations

from pathlib import Path

import photonmap.desktop as desktop
import photonmap.launcher as launcher


class _Event(list):
    """模拟 pywebview 的事件：+= 是「订阅一个回调」，不是列表 extend。"""

    def __iadd__(self, handler):
        self.append(handler)
        return self


class _Events:
    def __init__(self):
        self.closed = _Event()
        self.loaded = _Event()


class _Window:
    def __init__(self, url):
        self.url = url
        self.events = _Events()
        self.loaded = []
        self.evaluated = []
        self.destroyed = False

    def load_url(self, url):
        self.loaded.append(url)

    def evaluate_js(self, script):
        self.evaluated.append(script)

    def destroy(self):
        self.destroyed = True


class _Menu:
    def __init__(self, title, items):
        self.title = title
        self.items = items


class _MenuAction:
    def __init__(self, title, function):
        self.title = title
        self.function = function


class _MenuSeparator:
    pass


class _View:
    """只实现 desktop.run 用到的那几个 pywebview 接口。"""

    def __init__(self):
        from types import SimpleNamespace

        self.menu = SimpleNamespace(
            Menu=_Menu, MenuAction=_MenuAction, MenuSeparator=_MenuSeparator
        )
        self.window = None
        self.started = {}
        self.kwargs = {}

    def create_window(self, title, url, **kwargs):
        self.window = _Window(url)
        self.kwargs = kwargs
        return self.window

    def start(self, func=None, **kwargs):
        self.started = {"func": func, **kwargs}
        func()

    def close(self):
        for handler in self.window.events.closed:
            handler()


class _Server:
    def __init__(self, root, url=None):
        self.root = root
        self.url = url or f"http://127.0.0.1/{Path(root).name}/"
        self.starts = 0
        self.scans = 0
        self.stops = 0
        self.server = type("S", (), {"library": type("L", (), {"roots": [Path(root)]})()})()

    def start(self):
        self.starts += 1

    def start_scan(self):
        self.scans += 1

    def stop(self):
        self.stops += 1


def test_run_starts_scan_and_stops_server(photo_dir):
    view = _View()
    servers = []

    def factory(root):
        server = _Server(root)
        servers.append(server)
        return server

    assert desktop.run(photo_dir, view=view, server_factory=factory) == 0
    view.close()
    assert view.window.url == servers[0].url
    assert view.started["private_mode"] is False
    assert view.started["storage_path"].endswith("webview")
    assert servers[0].starts == 1
    assert servers[0].scans == 1
    assert servers[0].stops == 1  # closed 事件 + finally，不能重复停


def test_run_enables_native_save_dialog_downloads(photo_dir):
    """pywebview 默认取消下载，桌面 run 必须开启 ALLOW_DOWNLOADS 供「每次询问」弹另存为。"""

    class _DownloadView(_View):
        def __init__(self):
            super().__init__()
            self.settings = {"ALLOW_DOWNLOADS": False}

    view = _DownloadView()

    def factory(root):
        return _Server(root)

    assert desktop.run(photo_dir, view=view, server_factory=factory) == 0
    assert view.settings["ALLOW_DOWNLOADS"] is True


def test_menu_change_dir_swaps_server(photo_dir, tmp_path, monkeypatch):
    view = _View()
    servers = []

    def factory(root):
        server = _Server(root, url=f"http://127.0.0.1/{len(servers)}/")
        servers.append(server)
        return server

    picked = tmp_path / "别的照片"
    picked.mkdir()
    monkeypatch.setattr(launcher, "_ask_directory", lambda: str(picked))
    desktop.run(photo_dir, view=view, server_factory=factory)

    menu = view.kwargs["menu"][0]
    actions = {item.title: item.function for item in menu.items if hasattr(item, "function")}
    actions["更换照片目录…"]()
    view.close()

    assert len(servers) == 2
    assert view.window.loaded == [servers[1].url]
    assert servers[1].starts == 1 and servers[1].scans == 1
    assert servers[0].stops >= 1
    # 关窗后停的是当前服务，不是已经替掉的旧服务
    assert servers[1].stops == 1


def test_native_menu_groups_and_bridges_to_page(photo_dir):
    """原生菜单按用途分组，原有「文件」项不丢，低频项通过桥接调页面。"""
    view = _View()
    desktop.run(photo_dir, view=view, server_factory=lambda root: _Server(root))

    menus = {m.title: m for m in view.kwargs["menu"]}
    assert set(menus) == {"文件", "照片", "视图", "工具", "设置"}
    file_titles = {item.title for item in menus["文件"].items if hasattr(item, "function")}
    assert {"更换照片目录…", "在浏览器中打开", "退出"} <= file_titles

    def action_of(menu, title):
        return next(item.function for item in menu.items
                    if hasattr(item, "function") and item.title == title)

    action_of(menus["文件"], "排除子文件夹…")()
    assert 'window.photonmapMenu("excludes")' in view.window.evaluated[-1]

    engines = next(item for item in menus["视图"].items if isinstance(item, _Menu))
    assert engines.title == "地图引擎"
    action_of(engines, "原始坐标")()
    assert 'window.photonmapMenu("engine:leaflet")' in view.window.evaluated[-1]

    action_of(menus["工具"], "回收站")()
    assert 'window.photonmapMenu("trash")' in view.window.evaluated[-1]

    # 页面加载完进入原生菜单模式；浏览器模式没有这段注入
    for handler in view.window.events.loaded:
        handler()
    assert "native-menu-mode" in view.window.evaluated[-1]


def test_browser_flag_routes_to_old_launcher(monkeypatch):
    seen = []
    monkeypatch.setattr(launcher, "main", lambda argv, dialog: seen.append(argv) or 0)
    assert desktop.main(["PhotonMap.exe", "D:/photos", "--browser"]) == 0
    assert seen == [["PhotonMap.exe", "D:/photos"]]


def test_main_falls_back_when_webview_missing(monkeypatch):
    seen = []
    monkeypatch.setattr(desktop, "available", lambda: False)
    monkeypatch.setattr(launcher, "main", lambda argv, dialog: seen.append(argv) or 7)
    assert desktop.main(["PhotonMap.exe"]) == 7
    assert seen == [["PhotonMap.exe"]]


def test_webview_proxy_bypass_args_pure():
    # 未开启系统代理或地址为空：不注入任何参数，保持默认直连
    assert desktop.webview_proxy_bypass_args(False, "localhost:15236") == ""
    assert desktop.webview_proxy_bypass_args(True, "  ") == ""

    args = desktop.webview_proxy_bypass_args(
        True, " localhost:15236 ", "<local>;localhost;127.*;10.*"
    )
    assert "--proxy-server=localhost:15236" in args
    bypass_part = next(p for p in args.split() if p.startswith("--proxy-bypass-list="))
    bypass_value = bypass_part.split("=", 1)[1]
    # 本机直连必须显式存在（Chromium 不认 Windows 的 127.* 通配写法）
    assert "localhost" in bypass_value.split(",")
    assert "127.0.0.1" in bypass_value.split(",")
    # 原有排除规则保留（分号已转逗号），不破坏用户原有直连名单
    assert "<local>" in bypass_value.split(",")
    assert "10.*" in bypass_value.split(",")
    # 百度地图相关域名直连，值内部无空格（避免命令行被拆断）
    assert " " not in bypass_value
    for domain in ("baidu.com", "*.baidu.com", "bdimg.com", "*.bdimg.com"):
        assert domain in bypass_value.split(",")
    # 不把非百度域名（例如 Google）塞进绕过列表
    assert "google.com" not in bypass_value


def test_webview_proxy_env_sets_and_restores(monkeypatch):
    monkeypatch.setattr(
        desktop, "_system_proxy_config", lambda: (True, "localhost:15236", "<local>")
    )
    monkeypatch.delenv("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", raising=False)
    with desktop._webview_proxy_env():
        val = desktop.os.environ.get("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "")
        assert "--proxy-server=localhost:15236" in val
        assert "*.bdimg.com" in val
    assert "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS" not in desktop.os.environ

    # 异常退出也恢复；已有用户自定义参数时合并而不是覆盖
    monkeypatch.setenv("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "--foo=1")
    try:
        with desktop._webview_proxy_env():
            assert desktop.os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"].startswith("--foo=1 ")
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    assert desktop.os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] == "--foo=1"


def test_desktop_run_applies_proxy_bypass_during_webview_start(photo_dir, monkeypatch):
    monkeypatch.setattr(
        desktop, "_system_proxy_config", lambda: (True, "localhost:15236", "<local>")
    )
    monkeypatch.delenv("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", raising=False)
    seen = []
    view = _View()

    def start(**kwargs):
        seen.append(desktop.os.environ.get("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", ""))
        if kwargs.get("func"):
            kwargs["func"]()

    view.start = start
    assert desktop.run(photo_dir, view=view, server_factory=lambda root: _Server(root)) == 0
    assert len(seen) == 1 and "*.baidu.com" in seen[0]
    # start 返回后进程环境变量已恢复，不污染后续其它窗口
    assert "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS" not in desktop.os.environ
