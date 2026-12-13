"""缩略图落盘路径：原子写与目录准备的回归测试。"""

from __future__ import annotations

from pathlib import Path

from photonmap import thumbnail
from photonmap.library import PhotoLibrary


class _BadImage:
    def save(self, path, *args, **kwargs):
        Path(path).write_bytes(b"half-written")
        raise RuntimeError("编码失败")


def test_atomic_save_removes_part_on_failure(tmp_path):
    target = tmp_path / "thumb.jpg"
    try:
        thumbnail._save_atomic(_BadImage(), target, quality=80)
    except RuntimeError:
        pass
    else:
        raise AssertionError("应该把异常抛出去")
    assert not target.exists()
    assert not (tmp_path / "thumb.jpg.part").exists()


def test_asset_dirs_created_once_per_refresh(photo_dir, tmp_path, monkeypatch):
    """500 张照片不该做 1000 次 mkdir(exist_ok=True)。"""
    import pathlib

    calls = []
    real_mkdir = pathlib.Path.mkdir

    def counting(self, *args, **kwargs):
        # pathlib 的 parents=True 会递归调自己一次，只数外层那次
        if kwargs.get("parents") and self.name in ("thumbs", "markers"):
            calls.append(self.name)
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "mkdir", counting)
    library = PhotoLibrary(photo_dir, tmp_path / "files")
    assert library.refresh() is True
    assert calls == ["thumbs", "markers"]
