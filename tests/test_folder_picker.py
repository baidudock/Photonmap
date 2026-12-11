"""自绘文件夹选择器的测试。

只测纯逻辑（列盘符、列子目录、读写权限）；GUI 本身靠实机点。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from photonmap import folder_picker


@pytest.mark.skipif(os.name != "nt", reason="列盘符是 Windows 特有的")
def test_list_drives_returns_existing_letters():
    drives = folder_picker.list_drives()
    assert drives, "至少要能看到系统盘"
    for drive in drives:
        assert len(drive) == 3 and drive[1] == ":" and drive.endswith("\\")
        assert os.path.isdir(drive)


@pytest.mark.skipif(os.name != "nt", reason="列盘符是 Windows 特有的")
def test_list_drives_includes_current_drive():
    """当前工作目录所在的盘一定要在列表里（不然连自己都看不到）。"""
    here = Path.cwd().drive
    if not here:
        pytest.skip("当前目录不在盘符上")
    # 从 Git Bash 起 pytest 时 os.getcwd() 可能回小写盘符（d:\...），而
    # list_drives() 按 string.ascii_uppercase 生成的是大写。Windows 盘符大小写
    # 不敏感，比较前统一大写，别把「从哪个 shell 启动」误判成产品 bug。
    assert (here + "\\").upper() in folder_picker.list_drives()


def test_list_subdirs_only_returns_directories(tmp_path):
    (tmp_path / "sub1").mkdir()
    (tmp_path / "sub2").mkdir()
    (tmp_path / "file.txt").write_text("x", encoding="utf-8")
    assert folder_picker.list_subdirs(tmp_path) == ["sub1", "sub2"]


def test_list_subdirs_survives_missing_path(tmp_path):
    """打不开的目录返回空列表，不能把选择器搞崩。"""
    assert folder_picker.list_subdirs(tmp_path / "nope") == []


def test_list_subdirs_of_file_is_empty(tmp_path):
    target = tmp_path / "file.txt"
    target.write_text("x", encoding="utf-8")
    assert folder_picker.list_subdirs(target) == []


def test_is_writable(tmp_path):
    assert folder_picker.is_writable(tmp_path) is True


def test_last_dir_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(folder_picker, "_config_dir", lambda: tmp_path)
    assert folder_picker.load_last_dir() == ""
    folder_picker._save_last_dir(str(tmp_path))
    assert folder_picker.load_last_dir() == str(tmp_path)


def test_last_dir_ignored_when_gone(tmp_path, monkeypatch):
    monkeypatch.setattr(folder_picker, "_config_dir", lambda: tmp_path)
    folder_picker._save_last_dir(str(tmp_path / "nope"))
    assert folder_picker.load_last_dir() == ""
