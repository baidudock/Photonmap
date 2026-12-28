# -*- coding: utf-8 -*-
"""HTTP 层的模块布局。

2026-12-04 把 LiveHandler（45 个方法 / 1366 行）按资源域拆到了
:mod:`photonmap.api` 下的五个 mixin 类。这里钉住拆分后的结构，
免得以后又长回一个巨类。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
LIVE = ROOT / "photonmap" / "live.py"
API_DIR = ROOT / "photonmap" / "api"

# 资源域 -> (模块文件, 类名, 该域负责的接口路径)
DOMAINS = {
    "photos": (
        "photos.py",
        "PhotosApi",
        ("/api/photos", "/api/folders", "/api/groups", "/api/thumb", "/api/credentials"),
    ),
    "locate": (
        "locate.py",
        "LocateApi",
        ("/api/locate", "/api/locate/open", "/api/locate/batch", "/api/locate/clear"),
    ),
    "geofiles": (
        "geofiles.py",
        "GeofilesApi",
        ("/api/geofiles", "/api/geofiles/content"),
    ),
    "trash": (
        "trash.py",
        "TrashApi",
        ("/api/trash",),
    ),
    "geocode": (
        "geocode.py",
        "GeocodeApi",
        ("/api/geocode", "/api/geocode/reverse"),
    ),
}


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def test_api_package_exists():
    assert API_DIR.is_dir(), "photonmap/api 目录不见了"
    for name in DOMAINS:
        assert (API_DIR / f"{name}.py").is_file(), f"缺 {name}.py"


@pytest.mark.parametrize("domain", sorted(DOMAINS))
def test_each_domain_has_its_class(domain):
    """每个资源域一个类，类名与文件名对得上。"""
    filename, cls_name, _ = DOMAINS[domain]
    tree = _parse(API_DIR / filename)
    classes = [n for n in tree.body if isinstance(n, ast.ClassDef)]
    assert [c.name for c in classes] == [cls_name], f"{filename} 里应有 {cls_name}"


@pytest.mark.parametrize("domain", sorted(DOMAINS))
def test_live_handler_inherits_every_domain(domain):
    """LiveHandler 必须继承所有资源域，否则路由会 AttributeError。"""
    from photonmap.live import LiveHandler

    _, cls_name, _ = DOMAINS[domain]
    assert cls_name in [c.__name__ for c in LiveHandler.__mro__]


def test_live_handler_stays_small():
    """LiveHandler 只留路由与响应发送，不该再长成巨类。

    上限 25 个方法：拆之前是 45 个，现在 19 个。
    """
    tree = _parse(LIVE)
    handler = next(
        n for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "LiveHandler"
    )
    methods = [m for m in handler.body if isinstance(m, ast.FunctionDef)]
    assert len(methods) <= 25, f"LiveHandler 有 {len(methods)} 个方法，又长回去了"


def test_routes_still_live_in_live_handler():
    """路由分发（do_GET / do_POST）留在 live.py —— 它是所有资源的汇合点。"""
    tree = _parse(LIVE)
    handler = next(
        n for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "LiveHandler"
    )
    names = {m.name for m in handler.body if isinstance(m, ast.FunctionDef)}
    assert {"do_GET", "do_POST"} <= names


@pytest.mark.parametrize("domain", sorted(DOMAINS))
def test_domain_methods_are_not_in_live_handler(domain):
    """各域的方法不该同时存在于两处（重复定义会盖掉 mixin 的版本）。"""
    _, _, paths = DOMAINS[domain]
    tree = _parse(LIVE)
    handler = next(
        n for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "LiveHandler"
    )
    names = {m.name for m in handler.body if isinstance(m, ast.FunctionDef)}
    # 各域的处理方法都带 _handle_ / _payload 前缀
    domain_methods = {n for n in names if n.startswith("_handle_") or n.endswith("_payload")}
    assert domain_methods == set(), f"live.py 里还留着域方法：{domain_methods}"


def test_common_module_has_shared_constants():
    """共用常量住在 api/common.py —— 留在 live.py 会让 api 反向依赖 live，成环。"""
    tree = _parse(API_DIR / "common.py")
    assigned = set()
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    assigned.add(t.id)
    for name in ("ENGINES", "MIME_TYPES", "GOOGLE_TILES", "AMAP_TILES"):
        assert name in assigned, f"common.py 里少了 {name}"


def test_server_compat_layer_still_reexports():
    """photonmap.server 是兼容层，外部照旧从那儿导入。"""
    import photonmap.server as server

    for name in ("ENGINES", "MIME_TYPES", "AMAP_TILES", "GOOGLE_TILES",
                 "encode_full_image", "LiveHandler", "build_server", "serve"):
        assert hasattr(server, name), f"photonmap.server 不再导出 {name}"
