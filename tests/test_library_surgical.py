"""定点增删索引的单元测试。

2026-12-09 为了「删除照片即时响应」加的：以前删除走 library.refresh()，
整棵目录重扫（几千张要好几秒）；现在改成只动被删的那几张。

这三个方法就是这套机制的底座：
  remove_keys    —— 把几张照片从索引里摘掉（行、记录、来源表）
  forget_keys   —— 文件真被搬走后清掉缩略图缓存与 stamp
  add_one       —— 还原一张照片时定点加回（不重扫目录）
"""

from pathlib import Path

from PIL import Image

from photonmap.live import build_server
from photonmap.locate import write_sidecar
from photonmap.server import asset_key
from tools.serve_for_ui import TILES


def _make_photos(root: Path, count: int, located: bool = True) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        path = root / f"p{i:03d}.jpg"
        Image.new("RGB", (32, 32), (i % 255, 100, 200)).save(path)
        if located:
            write_sidecar(path, 30.0 + i * 0.001, 120.0 + i * 0.001)


def _library(tmp_path, count=20):
    photos = tmp_path / "photos"
    _make_photos(photos, count)
    server = build_server(photos, TILES, workdir=tmp_path / "work", port=0)
    return server, server.library


def test_remove_keys_takes_photos_out_of_index(tmp_path):
    server, lib = _library(tmp_path)
    rows = lib.rows()["photos"]
    assert len(rows) == 20
    victim = rows[0]["key"]

    removed = lib.remove_keys([victim])

    assert len(removed) == 1
    assert victim not in {row["key"] for row in lib.rows()["photos"]}
    assert len(lib.rows()["photos"]) == 19


def test_remove_keys_bumps_version_and_token(tmp_path):
    """版本号加一（分组要重算），数据代号加一（缓存要失效）。"""
    server, lib = _library(tmp_path)
    before_version = lib.version
    before_token = lib.rows_snapshot()[1]

    lib.remove_keys([lib.rows()["photos"][0]["key"]])

    assert lib.version == before_version + 1
    assert lib.rows_snapshot()[1] != before_token


def test_remove_keys_keeps_others_untouched(tmp_path):
    server, lib = _library(tmp_path)
    rows = lib.rows()["photos"]
    victim = rows[0]["key"]
    keepers = [row["key"] for row in rows[1:]]

    lib.remove_keys([victim])

    left = {row["key"] for row in lib.rows()["photos"]}
    assert victim not in left
    assert set(keepers) <= left
    for key in keepers:
        assert lib.source_of(key) is not None


def test_remove_keys_unknown_key_is_noop(tmp_path):
    server, lib = _library(tmp_path)
    before = lib.version
    assert lib.remove_keys(["__not_a_real_key__"]) == []
    assert lib.version == before


def test_remove_keys_then_refresh_does_not_rescan(tmp_path):
    """摘掉之后 refresh() 不该触发全量重扫。

    这条是「删除不再卡」的关键：文件还在磁盘上（后台还没搬完），
    如果把 stamp 一起删了，refresh() 会发现缓存没了 —— 触发重扫，
    还把缩略图全部重新生成一遍（几千张要很久），删除省下的时间全赔回去。
    """
    server, lib = _library(tmp_path)
    key = lib.rows()["photos"][0]["key"]
    lib.remove_keys([key])

    changed = lib.refresh()

    assert changed is False, "摘掉索引不该让 refresh() 认为是目录变了"


def test_forget_keys_clears_thumbnail_cache(tmp_path):
    """文件真被搬走后清缓存：下次 refresh() 看到文件不在，条目也不在。"""
    server, lib = _library(tmp_path)
    key = lib.rows()["photos"][0]["key"]
    source = lib.source_of(key)

    lib.remove_keys([key])
    source.unlink()
    lib.forget_keys([key])

    assert lib.refresh() is False
    assert key not in {row["key"] for row in lib.rows()["photos"]}


def test_add_one_puts_photo_back(tmp_path):
    """还原一张：定点加回，不用重扫目录。"""
    server, lib = _library(tmp_path)
    key = lib.rows()["photos"][0]["key"]
    source = lib.source_of(key)
    original = source.read_bytes()

    lib.remove_keys([key])
    source.unlink()
    lib.forget_keys([key])
    # 模拟还原：文件回到原处
    source.write_bytes(original)

    assert lib.add_one(source) is True
    assert key in {row["key"] for row in lib.rows()["photos"]}
    assert len(lib.rows()["photos"]) == 20


def test_add_one_keeps_time_order(tmp_path):
    """加回的照片要插在正确的位置（按拍摄时间排）。"""
    server, lib = _library(tmp_path, count=10)
    rows = lib.rows()["photos"]
    last = rows[-1]
    key = last["key"]
    source = lib.source_of(key)
    original = source.read_bytes()

    lib.remove_keys([key])
    source.unlink()
    lib.forget_keys([key])
    source.write_bytes(original)

    lib.add_one(source)

    taken = [row["taken_at"] for row in lib.rows()["photos"]]
    assert taken == sorted(taken), "行列表的时间顺序乱了"
    assert taken[-1] == last["taken_at"], "加回的照片没排在最后"


def test_add_one_unknown_file_is_noop(tmp_path):
    server, lib = _library(tmp_path)
    before = lib.version
    assert lib.add_one(tmp_path / "photos" / "__nope__.jpg") is False
    assert lib.version == before


def test_add_one_duplicate_is_noop(tmp_path):
    """已经在库里的照片不必再加一遍。"""
    server, lib = _library(tmp_path)
    key = lib.rows()["photos"][0]["key"]
    source = lib.source_of(key)
    assert lib.add_one(source) is False


def test_add_one_after_remove_keeps_thumbnail(tmp_path):
    """还原不该重新生成缩略图（缓存里还有）。"""
    server, lib = _library(tmp_path)
    key = lib.rows()["photos"][0]["key"]
    source = lib.source_of(key)
    original = source.read_bytes()
    thumbs = lib.assets_dir / "thumbs"
    before = {p.name for p in thumbs.glob("*.jpg")}

    lib.remove_keys([key])
    source.unlink()
    lib.forget_keys([key])
    source.write_bytes(original)
    lib.add_one(source)

    after = {p.name for p in thumbs.glob("*.jpg")}
    assert after == before, "还原时把缩略图重新生成了一遍"
