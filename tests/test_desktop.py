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
