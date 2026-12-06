# -*- coding: utf-8 -*-
"""check_templates.py 的「源码模板 vs 打包副本」一致性检查单测。

全部离线：用 tmp_path 造假的源码/副本目录，不碰真实 dist/，不联网。
这一层只验证「比对逻辑」与「CLI 退出码」，模板内容对不对由
test_templates.py 的真实渲染与 test_shell_html.py 的 DOM 断言负责。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import check_templates as ct  # noqa: E402


BASE = {
    "shell.html": b"<html>ok</html>",
    "shell.js": b"const a = 1;",
    "vendor/leaflet.js": b"/* leaflet */",
}


def _write(root: Path, files: dict[str, bytes]) -> Path:
    """按相对路径造一棵目录树，返回根目录。"""
    root.mkdir(parents=True, exist_ok=True)
    for rel, data in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return root


def _pair(tmp_path: Path, src: dict[str, bytes], dst: dict[str, bytes]):
    return (
        _write(tmp_path / "src", src),
        _write(tmp_path / "dist", dst),
    )


def _main_env(monkeypatch, tmp_path: Path, src: Path, dist: Path | None):
    """把 main() 依赖的模块全局量换成 tmp_path 下的可控目录。"""
    monkeypatch.setattr(ct, "render_all", lambda: [])
    monkeypatch.setattr(ct, "TEMPLATE_SOURCE", src)
    monkeypatch.setattr(ct, "DEFAULT_DIST_TEMPLATES", dist)


# ------------------------------------------------------------------ 比对逻辑


def test_identical_trees_pass(tmp_path):
    src, dst = _pair(tmp_path, BASE, dict(BASE))
    assert ct.check_dist_templates(dst, src) == []


def test_missing_file_in_copy_is_reported(tmp_path):
    dst = dict(BASE)
    dst.pop("shell.js")
    src, d = _pair(tmp_path, BASE, dst)
    issues = ct.check_dist_templates(d, src)
    assert len(issues) == 1
    assert "shell.js" in issues[0] and "缺少" in issues[0]


def test_extra_file_in_copy_is_reported(tmp_path):
    dst = dict(BASE)
    dst["old_widget.js"] = "/* stale artifact */".encode("utf-8")
    src, d = _pair(tmp_path, BASE, dst)
    issues = ct.check_dist_templates(d, src)
    assert len(issues) == 1
    assert "old_widget.js" in issues[0] and "多出" in issues[0]


def test_content_mismatch_is_reported(tmp_path):
    dst = dict(BASE)
    dst["shell.html"] = b"<html>OLD</html>"
    src, d = _pair(tmp_path, BASE, dst)
    issues = ct.check_dist_templates(d, src)
    assert len(issues) == 1
    assert "shell.html" in issues[0]
    assert "内容不一致" in issues[0]
    # 报错里带两边字节数，方便判断是谁旧了
    assert "B" in issues[0]


def test_markdown_and_cache_are_ignored(tmp_path):
    """spec 明确把 .md 排除在包外，缓存文件也不该算不一致。"""
    src = dict(BASE)
    src["CLAUDE.md"] = "# notes for AI".encode("utf-8")
    src["__pycache__/junk.pyc"] = b"\x00\x01"
    dst = dict(BASE)
    s, d = _pair(tmp_path, src, dst)
    assert ct.check_dist_templates(d, s) == []


def test_missing_source_dir_is_reported(tmp_path):
    d = _write(tmp_path / "dist", dict(BASE))
    issues = ct.check_dist_templates(d, tmp_path / "no-such-src")
    assert len(issues) == 1 and "源码模板目录不存在" in issues[0]


def test_missing_dist_dir_is_reported(tmp_path):
    s = _write(tmp_path / "src", dict(BASE))
    issues = ct.check_dist_templates(tmp_path / "no-such-dist", s)
    assert len(issues) == 1 and "打包副本模板目录不存在" in issues[0]


def test_short_label_is_relative_to_repo():
    assert "photonmap/templates" in ct._short_label(ct.TEMPLATE_SOURCE)


# ------------------------------------------------------------------ CLI 行为


def test_main_skips_when_no_dist(tmp_path, monkeypatch, capsys):
    """CI 上没构建过 dist：必须跳过且退出码 0，不能让 CI 变红。"""
    src = _write(tmp_path / "src", dict(BASE))
    _main_env(monkeypatch, tmp_path, src, tmp_path / "no-dist")
    assert ct.main([]) == 0
    out = capsys.readouterr()
    assert "全部模板渲染正常" in out.out
    assert "跳过" in out.out
    assert "CI" in out.out


def test_main_reports_mismatch(tmp_path, monkeypatch, capsys):
    src = _write(tmp_path / "src", dict(BASE))
    dst_files = dict(BASE)
    dst_files["shell.html"] = b"<html>OLD</html>"
    dist = _write(tmp_path / "dist", dst_files)
    _main_env(monkeypatch, tmp_path, src, dist)

    assert ct.main([]) == 1
    err = capsys.readouterr().err
    assert "模板校验失败" in err
    assert "内容不一致" in err
    assert "build_exe.ps1" in err, "报错里要给出怎么修"


def test_main_passes_when_copy_matches(tmp_path, monkeypatch, capsys):
    src = _write(tmp_path / "src", dict(BASE))
    dist = _write(tmp_path / "dist", dict(BASE))
    _main_env(monkeypatch, tmp_path, src, dist)
    assert ct.main([]) == 0
    assert "1 个副本与源码一致" in capsys.readouterr().out


def test_main_no_dist_check_flag(tmp_path, monkeypatch, capsys):
    """即便副本是坏的，显式跳过时也不该检查它。"""
    src = _write(tmp_path / "src", dict(BASE))
    dist = _write(tmp_path / "dist", {"shell.html": b"OLD"})
    _main_env(monkeypatch, tmp_path, src, dist)
    assert ct.main(["--no-dist-check"]) == 0
    assert "--no-dist-check" in capsys.readouterr().out


def test_main_explicit_dist_dir_is_checked(tmp_path, monkeypatch, capsys):
    """--dist-dir 可指向别的安装副本，并且真的会比对。"""
    src = _write(tmp_path / "src", dict(BASE))
    dist = _write(tmp_path / "other-install", {"shell.html": b"OLD"})
    _main_env(monkeypatch, tmp_path, src, tmp_path / "no-dist")
    assert ct.main(["--dist-dir", str(dist)]) == 1
    assert "内容不一致" in capsys.readouterr().err


def test_main_explicit_missing_dir_is_an_error(tmp_path, monkeypatch, capsys):
    """显式指定的目录不存在必须报错，不能静默跳过造成「查过了」的错觉。"""
    src = _write(tmp_path / "src", dict(BASE))
    _main_env(monkeypatch, tmp_path, src, tmp_path / "no-dist")
    assert ct.main(["--dist-dir", str(tmp_path / "gone")]) == 1
    assert "指定的副本目录不存在" in capsys.readouterr().err


def test_main_render_failure_still_fails(tmp_path, monkeypatch, capsys):
    """新增的一致性检查不能盖掉原本的模板渲染校验。"""
    src = _write(tmp_path / "src", dict(BASE))
    dist = _write(tmp_path / "dist", dict(BASE))
    _main_env(monkeypatch, tmp_path, src, dist)
    monkeypatch.setattr(ct, "render_all", lambda: ["shell.html: 块不配对"])
    assert ct.main([]) == 1
    assert "块不配对" in capsys.readouterr().err
