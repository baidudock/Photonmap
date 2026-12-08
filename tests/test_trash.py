import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from photonmap.locate import sidecar_path, write_sidecar
from photonmap.trash import TrashStore, trash_name

PAYLOAD = b"\xff\xd8data"


def _photo(base: Path, name: str = "a.jpg") -> Path:
    path = base / "photos" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(PAYLOAD)
    return path


def test_trash_name_is_stable_and_keeps_extension(tmp_path):
    src = _photo(tmp_path)
    assert trash_name(src) == trash_name(src)
    assert trash_name(src).endswith("_a.jpg")


def test_trash_name_differs_by_path(tmp_path):
    """两个子目录里同名的 IMG_0001.jpg 到处都是，按原名命名会互相覆盖。"""
    paths = []
    for index, folder in enumerate(("one", "two")):
        path = tmp_path / folder / "IMG_0001.jpg"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        paths.append(path)
    assert trash_name(paths[0]) != trash_name(paths[1])


def test_move_takes_photo_and_sidecar(tmp_path):
    src = _photo(tmp_path)
    write_sidecar(src, 30.0, 120.0)
    store = TrashStore(tmp_path / "work")
    item = store.move(src, "assetkey_a")

    assert not src.exists()
    assert not sidecar_path(src).exists()
    assert (store.directory / item["id"]).read_bytes() == PAYLOAD
    assert (store.directory / (item["id"] + ".photonmap.json")).is_file()
    assert item["name"] == "a.jpg"
    assert item["origin"] == str(src)
    assert item["asset"] == "assetkey_a"
    assert item["size"] == len(PAYLOAD)
    assert item["deleted_at"]
    assert store.list() == [item]


def test_move_without_sidecar(tmp_path):
    src = _photo(tmp_path)
    item = TrashStore(tmp_path / "work").move(src, "k")
    assert not (TrashStore(tmp_path / "work").directory / (item["id"] + ".photonmap.json")).exists()


def test_move_missing_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        TrashStore(tmp_path / "work").move(tmp_path / "nope.jpg", "k")


def test_move_preserves_mtime(tmp_path):
    """还原回来之后，资源管理器里的「修改日期」不该是被删的那天。"""
    src = _photo(tmp_path)
    old = time.time() - 86400 * 30
    os.utime(src, (old, old))
    store = TrashStore(tmp_path / "work")
    item = store.move(src, "k")
    assert (store.directory / item["id"]).stat().st_mtime == pytest.approx(old, abs=2)


def test_move_keeps_copy_when_unlink_fails(tmp_path, monkeypatch):
    """删原文件失败（OneDrive 占着）时，回收站里必须已经有完整副本。

    宁可两处各一份，也绝不能一份都没有。
    """
    src = _photo(tmp_path)
    store = TrashStore(tmp_path / "work")

    def _boom(self, *args, **kwargs):
        raise PermissionError("locked by sync client")

    monkeypatch.setattr(Path, "unlink", _boom)
    item = store.move(src, "k")

    assert src.exists()
    assert (store.directory / item["id"]).read_bytes() == src.read_bytes()
    assert store.list() == [item]


def test_move_same_name_from_different_dirs(tmp_path):
    first = tmp_path / "one" / "IMG.jpg"
    second = tmp_path / "two" / "IMG.jpg"
    for path in (first, second):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(PAYLOAD)
    store = TrashStore(tmp_path / "work")
    item_a = store.move(first, "ka")
    item_b = store.move(second, "kb")
    assert item_a["id"] != item_b["id"]
    assert len(store.list()) == 2
    assert (store.directory / item_a["id"]).is_file()
    assert (store.directory / item_b["id"]).is_file()


def test_restore_puts_it_back(tmp_path):
    src = _photo(tmp_path)
    write_sidecar(src, 30.0, 120.0)
    store = TrashStore(tmp_path / "work")
    item = store.move(src, "k")

    got = Path(store.restore(item["id"]))
    assert got == src
    assert src.read_bytes() == PAYLOAD
    assert sidecar_path(src).is_file()          # 旁车文件也一起回来
    assert json.loads(sidecar_path(src).read_text(encoding="utf-8"))["lat"] == 30.0
    assert store.list() == []
    assert not (store.directory / item["id"]).exists()


def test_restore_preserves_mtime(tmp_path):
    src = _photo(tmp_path)
    old = time.time() - 86400 * 30
    os.utime(src, (old, old))
    store = TrashStore(tmp_path / "work")
    item = store.move(src, "k")
    store.restore(item["id"])
    assert src.stat().st_mtime == pytest.approx(old, abs=2)


def test_restore_avoids_name_clash(tmp_path):
    """原路径被别的文件占了 → 加后缀，绝不覆盖。"""
    src = _photo(tmp_path)
    store = TrashStore(tmp_path / "work")
    item = store.move(src, "k")
    src.write_bytes(b"NEW")

    got = Path(store.restore(item["id"]))
    assert got.name == "a (1).jpg"
    assert got.read_bytes() == PAYLOAD
    assert src.read_bytes() == b"NEW"


def test_restore_missing_origin_dir(tmp_path):
    """用户手工删掉了整个相册 → 报错，文件仍安全地留在回收站里。"""
    src = _photo(tmp_path)
    store = TrashStore(tmp_path / "work")
    item = store.move(src, "k")
    src.parent.rmdir()

    with pytest.raises(FileNotFoundError):
        store.restore(item["id"])
    assert (store.directory / item["id"]).is_file()
    assert store.list() == [item]


@pytest.mark.parametrize("bad", ["nope", "../../etc/passwd", "", "..", "a.jpg"])
def test_restore_rejects_unknown_id(tmp_path, bad):
    store = TrashStore(tmp_path / "work")
    with pytest.raises(KeyError):
        store.restore(bad)


@pytest.mark.parametrize("bad", ["nope", "../../etc/passwd", "", ".."])
def test_purge_rejects_unknown_id(tmp_path, bad):
    store = TrashStore(tmp_path / "work")
    with pytest.raises(KeyError):
        store.purge(bad)


def test_purge_deletes_file_and_entry(tmp_path):
    src = _photo(tmp_path)
    write_sidecar(src, 30.0, 120.0)
    store = TrashStore(tmp_path / "work")
    item = store.move(src, "k")

    assert store.purge(item["id"]) is True
    assert not (store.directory / item["id"]).exists()
    assert not (store.directory / (item["id"] + ".photonmap.json")).exists()
    assert store.list() == []


def test_index_survives_reload(tmp_path):
    src = _photo(tmp_path)
    store = TrashStore(tmp_path / "work")
    item = store.move(src, "k")

    again = TrashStore(tmp_path / "work")
    assert again.list() == [item]
    raw = json.loads((tmp_path / "work" / "trash" / "index.json").read_text(encoding="utf-8"))
    assert raw["version"] == 1
    assert raw["items"][0]["id"] == item["id"]


def _age_index(workdir: Path, item_id: str, days: float) -> None:
    """把索引里某条记录的删除时间改到 N 天前（用来测过期）。"""
    index = workdir / "trash" / "index.json"
    raw = json.loads(index.read_text(encoding="utf-8"))
    stamp = datetime.now(timezone.utc) - timedelta(days=days)
    for entry in raw["items"]:
        if entry["id"] == item_id:
            entry["deleted_at"] = stamp.isoformat(timespec="seconds")
    index.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")


def test_expired_photos_are_deleted_on_load(tmp_path):
    """超过 30 天的照片自动彻底删除：原图与索引条目一起没。"""
    src = _photo(tmp_path)
    store = TrashStore(tmp_path / "work")
    item = store.move(src, "k")
    _age_index(tmp_path / "work", item["id"], 31)

    again = TrashStore(tmp_path / "work")
    assert again.list() == []
    assert not (tmp_path / "work" / "trash" / item["id"]).exists()


def test_fresh_photos_survive_expiry_sweep(tmp_path):
    """29 天的还在 —— 别把还没到期的删掉。"""
    src = _photo(tmp_path)
    store = TrashStore(tmp_path / "work")
    item = store.move(src, "k")
    _age_index(tmp_path / "work", item["id"], 29)

    again = TrashStore(tmp_path / "work")
    assert [entry["id"] for entry in again.list()] == [item["id"]]
    assert (tmp_path / "work" / "trash" / item["id"]).is_file()


def test_broken_timestamp_is_not_deleted(tmp_path):
    """时间戳读不懂就不删：宁可占地方，也不能因为数据坏了真删照片。"""
    src = _photo(tmp_path)
    store = TrashStore(tmp_path / "work")
    item = store.move(src, "k")
    index = tmp_path / "work" / "trash" / "index.json"
    raw = json.loads(index.read_text(encoding="utf-8"))
    raw["items"][0]["deleted_at"] = "昨天"
    index.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    again = TrashStore(tmp_path / "work")
    assert [entry["id"] for entry in again.list()] == [item["id"]]
    assert (tmp_path / "work" / "trash" / item["id"]).is_file()


def test_corrupt_index_is_ignored(tmp_path):
    """坏索引宁可当空的，也不能让整个回收站面板 500。"""
    src = _photo(tmp_path)
    store = TrashStore(tmp_path / "work")
    store.move(src, "k")
    (tmp_path / "work" / "trash" / "index.json").write_text("{not json", encoding="utf-8")
    assert TrashStore(tmp_path / "work").list() == []


def test_list_returns_a_copy(tmp_path):
    src = _photo(tmp_path)
    store = TrashStore(tmp_path / "work")
    store.move(src, "k")
    store.list().clear()
    assert len(store.list()) == 1


def test_concurrent_moves_do_not_lose_entries(tmp_path):
    paths = []
    for index in range(8):
        path = tmp_path / "photos" / f"p{index}.jpg"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(PAYLOAD)
        paths.append(path)
    store = TrashStore(tmp_path / "work")
    threads = [
        threading.Thread(target=store.move, args=(path, f"k{index}"))
        for index, path in enumerate(paths)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(store.list()) == 8
    assert len(list(store.directory.glob("*.jpg"))) == 8


def test_purge_all_removes_everything(tmp_path):
    store = TrashStore(tmp_path / "work")
    for name in ("a.jpg", "b.jpg", "c.jpg"):
        store.move(_photo(tmp_path, name), "asset-" + name)
    assert len(store.list()) == 3

    deleted, failed = store.purge_all()
    assert deleted == 3
    assert failed == []
    assert store.list() == []
    # 索引文件本身留着（空索引），别的都得删干净
    leftovers = [p.name for p in store.directory.iterdir() if p.name != "index.json"]
    assert leftovers == []
