import json
import time
from pathlib import Path

from photonmap import geofiles
from photonmap.geofiles import GeoFileRegistry, display_path, safe_rel


def _geo(tmp_path, name="a.geojson"):
    path = tmp_path / name
    path.write_text('{"type":"FeatureCollection","features":[]}', encoding="utf-8")
    return path


def test_add_persists_across_instances(tmp_path):
    path = _geo(tmp_path)
    registry = GeoFileRegistry(tmp_path / "work")
    assert registry.add([str(path)], "旅行") == 1
    assert registry.add([str(path)], "旅行") == 0
    again = GeoFileRegistry(tmp_path / "work")
    entries = again.list()
    assert len(entries) == 1
    assert entries[0]["path"] == str(path.resolve())
    assert entries[0]["folder"] == "旅行"
    assert entries[0]["rel"] == "a.geojson"
    assert entries[0]["source"] == "disk"


def test_remove_only_touches_registry_not_file(tmp_path):
    path = _geo(tmp_path)
    registry = GeoFileRegistry(tmp_path / "work")
    registry.add([str(path)])
    assert registry.remove(str(path)) is True
    assert path.exists()
    assert registry.list() == []
    assert GeoFileRegistry(tmp_path / "work").list() == []


def test_move_changes_folder_only(tmp_path):
    path = _geo(tmp_path)
    registry = GeoFileRegistry(tmp_path / "work")
    registry.add([str(path)], "甲")
    assert registry.move(str(path), "乙") is True
    entry = registry.list()[0]
    assert entry["folder"] == "乙"
    # 归类只动分组标签：rel 记的是导入时的样子，不跟着改
    assert entry["rel"] == "a.geojson"
    # 侧栏显示路径：分组在外层，原始目录名与文件名原样保留
    assert entry["display"] == "乙/a.geojson"
    assert path.read_text(encoding="utf-8").startswith("{")


def test_add_folder_collects_geo_files(tmp_path):
    folder = tmp_path / "trip"
    folder.mkdir()
    _geo(folder, "a.geojson")
    _geo(folder, "b.kml")
    (folder / "notes.txt").write_text("x", encoding="utf-8")
    registry = GeoFileRegistry(tmp_path / "work")
    assert registry.add([str(folder)]) == 2
    assert all(item["folder"] == "trip" for item in registry.list())
    assert registry.folders() == ["trip"]


def test_add_folder_recurses_and_keeps_relative_path(tmp_path):
    folder = tmp_path / "trip"
    (folder / "2024").mkdir(parents=True)
    _geo(folder, "a.geojson")
    _geo(folder / "2024", "b.kml")
    registry = GeoFileRegistry(tmp_path / "work")
    assert registry.add([str(folder)]) == 2
    rels = sorted(item["rel"] for item in registry.list())
    # 顶层目录名留在 rel 里，侧栏才看得到最外层的文件夹
    assert rels == ["trip/2024/b.kml", "trip/a.geojson"]
    # 分组与顶层目录名相同，不重复一遍
    assert sorted(item["display"] for item in registry.list()) == rels


def test_rejects_non_geo_and_relative_paths(tmp_path, monkeypatch):
    registry = GeoFileRegistry(tmp_path / "work")
    txt = tmp_path / "notes.txt"
    txt.write_text("x", encoding="utf-8")
    assert registry.add([str(txt)]) == 0
    assert registry.add(["relative.geojson"]) == 0


def test_content_path_only_allows_registered(tmp_path):
    registered = _geo(tmp_path, "a.geojson")
    other = _geo(tmp_path, "b.geojson")
    registry = GeoFileRegistry(tmp_path / "work")
    registry.add([str(registered)])
    assert registry.content_path(str(registered)) == registered.resolve()
    assert registry.content_path(str(other)) is None


def test_missing_file_kept_in_list_for_user_to_remove(tmp_path):
    path = _geo(tmp_path)
    config = tmp_path / "work" / "geofiles.json"
    config.parent.mkdir()
    config.write_text(json.dumps({"entries": [{"path": str(path), "folder": "x"}]}), encoding="utf-8")
    path.unlink()
    registry = GeoFileRegistry(tmp_path / "work")
    assert registry.list()[0]["path"] == str(path)
    assert registry.content_path(str(path)) is None


# ---------------- 导入副本 ----------------


def test_store_saves_copy_and_keeps_relative_path(tmp_path):
    registry = GeoFileRegistry(tmp_path / "work")
    key = registry.store("旅行/2024/西湖.geojson", b'{"type":"FeatureCollection"}', "旅行")
    assert key is not None
    copy = Path(key)
    assert copy.exists()
    assert copy.read_bytes() == b'{"type":"FeatureCollection"}'
    entry = registry.list()[0]
    assert entry["rel"] == "旅行/2024/西湖.geojson"
    assert entry["folder"] == "旅行"
    assert entry["source"] == "import"


def test_stored_copy_survives_restart(tmp_path):
    registry = GeoFileRegistry(tmp_path / "work")
    key = registry.store("a.kml", b"<kml/>", "")
    again = GeoFileRegistry(tmp_path / "work")
    entries = again.list()
    assert len(entries) == 1
    assert entries[0]["path"] == key
    assert entries[0]["source"] == "import"
    assert Path(key).exists()


def test_remove_deletes_imported_copy_but_never_the_origin(tmp_path):
    origin = _geo(tmp_path, "origin.geojson")
    registry = GeoFileRegistry(tmp_path / "work")
    key = registry.store("origin.geojson", origin.read_bytes(), "")
    assert registry.remove(key) is True
    assert not Path(key).exists()
    assert origin.exists()
    assert registry.list() == []


def test_remove_keeps_disk_file(tmp_path):
    path = _geo(tmp_path)
    registry = GeoFileRegistry(tmp_path / "work")
    registry.add([str(path)])
    assert registry.remove(str(path)) is True
    assert path.exists()


def test_store_rejects_unsupported_suffix(tmp_path):
    registry = GeoFileRegistry(tmp_path / "work")
    assert registry.store("notes.txt", b"x", "") is None
    assert registry.list() == []


def test_same_content_keeps_two_separate_entries(tmp_path):
    """同一份内容出现在两个路径下也是两条：合并会让其中一个名字消失。"""
    registry = GeoFileRegistry(tmp_path / "work")
    a = registry.store("甲/a.kml", b"<kml/>", "甲")
    b = registry.store("乙/b.kml", b"<kml/>", "乙")
    assert a != b
    assert Path(a).name == "a.kml"
    assert Path(b).name == "b.kml"
    assert len(registry.list()) == 2
    copies = tmp_path / "work" / "geofiles"
    assert sorted(p.name for p in copies.rglob("*.kml")) == ["a.kml", "b.kml"]


def test_store_same_rel_refreshes_the_same_entry(tmp_path):
    """同一个相对路径再导入一次是刷新：不新增条目，副本原地覆盖。"""
    registry = GeoFileRegistry(tmp_path / "work")
    first = registry.store("旅行/西湖.kml", b"<kml/>", "旅行")
    second = registry.store("旅行/西湖.kml", b"<kml><new/></kml>", "旅行")
    assert first == second
    assert len(registry.list()) == 1
    assert Path(second).read_bytes() == b"<kml><new/></kml>"


def test_store_copy_keeps_original_name_and_folder(tmp_path):
    """副本落盘就照导入时的目录层级和文件名，不换哈希名。"""
    registry = GeoFileRegistry(tmp_path / "work")
    key = registry.store("成长之旅/2024/景宁.kml", b"<kml/>", "成长之旅")
    copy = Path(key)
    assert copy.name == "景宁.kml"
    assert copy.parent.name == "2024"
    assert copy.parent.parent.name == "成长之旅"
    assert copy.read_bytes() == b"<kml/>"


def test_store_replaces_legacy_hash_copy(tmp_path):
    """早期按内容哈希命名的副本：同 rel 再导入后条目接管新副本，旧文件清掉。"""
    work = tmp_path / "work"
    copies = work / "geofiles"
    copies.mkdir(parents=True)
    legacy = copies / "c4a5d4b7f4a2a5bc.kml"
    legacy.write_bytes(b"<kml/>")
    config = work / "geofiles.json"
    config.write_text(json.dumps({"entries": [{
        "path": str(legacy), "folder": "旅行", "rel": "旅行/西湖.kml", "source": "import",
    }]}), encoding="utf-8")

    registry = GeoFileRegistry(work)
    key = registry.store("旅行/西湖.kml", b"<kml/>", "旅行")
    entries = registry.list()
    assert len(entries) == 1
    assert entries[0]["path"] == key
    assert Path(key).name == "西湖.kml"
    assert not legacy.exists()


def test_move_of_imported_copy_keeps_relative_path(tmp_path):
    """归类只改分组标签：文件名和导入时的层级一个字都不动。"""
    registry = GeoFileRegistry(tmp_path / "work")
    key = registry.store("旅行/2024/西湖.kml", b"<kml/>", "旅行")
    assert registry.move(key, "归档") is True
    entry = registry.list()[0]
    assert entry["folder"] == "归档"
    assert entry["rel"] == "旅行/2024/西湖.kml"
    # 分组换人了，原始目录名还留在里面
    assert entry["display"] == "归档/旅行/2024/西湖.kml"
    assert Path(key).exists()


def test_display_path_keeps_original_names():
    assert display_path("旅行/2024/西湖.kml", "旅行") == "旅行/2024/西湖.kml"
    assert display_path("旅行/2024/西湖.kml", "归档") == "归档/旅行/2024/西湖.kml"
    assert display_path("西湖.kml", "") == "西湖.kml"
    assert display_path("西湖.kml", "归档") == "归档/西湖.kml"
    assert display_path("", "归档") == "归档"


def test_safe_rel_keeps_names_and_blocks_traversal():
    assert safe_rel("旅行/2024/西湖.kml") == "旅行/2024/西湖.kml"
    assert safe_rel("../逃逸.kml") == "逃逸.kml"
    assert safe_rel("a/../../b.kml") == "a/b.kml"
    assert safe_rel("CON.kml") == "_CON.kml"
    assert safe_rel("bad:name.kml") == "bad_name.kml"


def test_remove_folder_deletes_entries_and_copies_only(tmp_path):
    """删文件夹：导入副本连副本一起删，磁盘上的原文件一概不动。"""
    origin = _geo(tmp_path, "西湖.geojson")
    registry = GeoFileRegistry(tmp_path / "work")
    key = registry.store("旅行/2024/西湖.geojson", origin.read_bytes(), "旅行")
    registry.add([str(origin)], "旅行")
    assert registry.remove_folder("旅行") == 2
    assert registry.list() == []
    assert not Path(key).exists()
    assert origin.exists()


def test_remove_folder_only_touches_that_folder(tmp_path):
    registry = GeoFileRegistry(tmp_path / "work")
    a = registry.store("旅行/西湖.kml", b"<kml/>", "旅行")
    b = registry.store("旅行/2024/西湖.kml", b"<kml/>", "旅行")
    c = registry.store("旅行家/西湖.kml", b"<kml/>", "旅行家")
    assert registry.remove_folder("旅行") == 2
    remaining = registry.list()
    assert len(remaining) == 1
    assert remaining[0]["path"] == c
    assert Path(c).exists()
    assert not Path(a).exists()
    assert not Path(b).exists()


def test_remove_folder_nested_path(tmp_path):
    registry = GeoFileRegistry(tmp_path / "work")
    a = registry.store("旅行/2024/上/西湖.kml", b"<kml/>", "旅行")
    b = registry.store("旅行/2024/下/西湖.kml", b"<kml/>", "旅行")
    assert registry.remove_folder("旅行/2024/上") == 1
    assert [item["rel"] for item in registry.list()] == ["旅行/2024/下/西湖.kml"]
    assert Path(b).exists()
    assert not Path(a).exists()


# -- 撤销 ------------------------------------------------------------------

def test_undo_restores_imported_copy_byte_for_byte(tmp_path):
    """删掉的副本要能原样捞回来：内容、路径、文件名一个都不能差。"""
    registry = GeoFileRegistry(tmp_path / "work")
    payload = "<kml>西湖</kml>".encode("utf-8")
    key = registry.store("旅行/2024/西湖.kml", payload, "旅行")
    original = Path(key).read_bytes()
    assert registry.remove(key) is True
    assert not Path(key).exists()

    batches = registry.trash_batches()
    assert len(batches) == 1
    token = batches[0]["token"]
    assert batches[0]["count"] == 1

    assert registry.undo(token) == 1
    entries = registry.list()
    assert len(entries) == 1
    assert entries[0]["path"] == key
    assert entries[0]["rel"] == "旅行/2024/西湖.kml"
    assert entries[0]["folder"] == "旅行"
    assert Path(key).read_bytes() == original
    # 撤销完了回收站里不该还留着这份
    assert registry.trash_batches() == []


def test_undo_restores_whole_folder(tmp_path):
    """整夹删掉也要能整夹捞回来，层级与文件名保持原样。"""
    registry = GeoFileRegistry(tmp_path / "work")
    a = registry.store("旅行/西湖.kml", b"<kml/>a</kml>", "旅行")
    b = registry.store("旅行/2024/灵隐寺.kml", b"<kml/>b</kml>", "旅行")
    assert registry.remove_folder("旅行") == 2
    assert registry.list() == []

    token = registry.trash_batches()[0]["token"]
    assert registry.undo(token) == 2
    rels = sorted(item["rel"] for item in registry.list())
    assert rels == ["旅行/2024/灵隐寺.kml", "旅行/西湖.kml"]
    assert Path(a).read_bytes() == b"<kml/>a</kml>"
    assert Path(b).read_bytes() == b"<kml/>b</kml>"


def test_undo_never_touches_disk_original(tmp_path):
    """磁盘上登记的原文件从头到尾没被碰过，撤销只是把条目放回去。"""
    origin = _geo(tmp_path, "origin.geojson")
    registry = GeoFileRegistry(tmp_path / "work")
    registry.add([str(origin)], "旅行")
    assert registry.remove(str(origin)) is True
    assert origin.exists()

    token = registry.trash_batches()[0]["token"]
    assert registry.undo(token) == 1
    assert origin.exists()
    assert origin.read_text(encoding="utf-8").startswith("{")
    entries = registry.list()
    assert len(entries) == 1
    assert entries[0]["path"] == str(origin.resolve())


def test_undo_survives_restart(tmp_path):
    """删完关掉服务再打开，撤销入口还在，撤销照样有效。"""
    work = tmp_path / "work"
    registry = GeoFileRegistry(work)
    key = registry.store("旅行/西湖.kml", b"<kml/>", "旅行")
    registry.remove(key)

    again = GeoFileRegistry(work)
    batches = again.trash_batches()
    assert len(batches) == 1
    assert again.undo(batches[0]["token"]) == 1
    assert Path(key).read_bytes() == b"<kml/>"


def test_undo_unknown_token_does_nothing(tmp_path):
    registry = GeoFileRegistry(tmp_path / "work")
    registry.store("旅行/西湖.kml", b"<kml/>", "旅行")
    assert registry.undo("根本没有这个批次") == 0
    assert len(registry.list()) == 1


def test_undo_twice_only_restores_once(tmp_path):
    """同一个批次撤销两次，第二次没东西可恢复（不能凭空多出条目）。"""
    registry = GeoFileRegistry(tmp_path / "work")
    key = registry.store("旅行/西湖.kml", b"<kml/>", "旅行")
    registry.remove(key)
    token = registry.trash_batches()[0]["token"]
    assert registry.undo(token) == 1
    assert registry.undo(token) == 0
    assert len(registry.list()) == 1
    assert registry.list()[0]["path"] == key


def test_trash_keeps_copies_out_of_the_map_directory(tmp_path):
    """回收站里的副本不能留在 geofiles/ 下，否则重开服务会被当成还在用。"""
    registry = GeoFileRegistry(tmp_path / "work")
    key = registry.store("旅行/西湖.kml", b"<kml/>", "旅行")
    registry.remove(key)
    copies = tmp_path / "work" / "geofiles"
    assert list(copies.rglob("*.kml")) == []
    trash = tmp_path / "work" / "geofiles-trash"
    assert len(list(trash.rglob("*.kml"))) == 1


def test_expired_trash_is_cleaned_up(tmp_path):
    """超过保留期的批次：副本与记录一起没，免得越攒越多。"""
    work = tmp_path / "work"
    registry = GeoFileRegistry(work)
    registry.store("旅行/西湖.kml", b"<kml/>", "旅行")
    registry.remove(registry.list()[0]["path"])

    # 把批次的时间戳改到过期
    trash_file = work / "geofiles-trash.json"
    data = json.loads(trash_file.read_text(encoding="utf-8"))
    data["batches"][0]["at"] = 0
    trash_file.write_text(json.dumps(data), encoding="utf-8")

    again = GeoFileRegistry(work)
    assert again.trash_batches() == []
    assert list((work / "geofiles-trash").rglob("*.kml")) == []


# -- 回收站保留期与展示 ---------------------------------------------------


def test_trash_keeps_entries_for_a_month():
    """保留 30 天：原来只有 7 天，用户反馈「第二天就没了，找不回来」。"""
    assert geofiles.TRASH_TTL_DAYS == 30


def test_trash_batch_reports_days_left(tmp_path):
    """回收站要告诉用户还剩几天过期。"""
    registry = GeoFileRegistry(tmp_path / "work")
    registry.store("旅行/西湖.kml", b"<kml/>", "旅行")
    registry.remove(registry.list()[0]["path"])

    batches = registry.trash_batches()
    assert len(batches) == 1
    # 刚删的必须是整 30 天（向上取整）；用 floor 会显示 29，
    # 与「保留一个月」的说法对不上。
    assert batches[0]["days_left"] == 30


def test_days_left_rounds_up_and_stops_at_zero(tmp_path):
    """剩余天数的边界：差一点满一天算「1 天」，过期算「0 天」。"""
    registry = GeoFileRegistry(tmp_path / "work")
    registry.store("旅行/西湖.kml", b"<kml/>", "旅行")
    registry.remove(registry.list()[0]["path"])

    trash_file = tmp_path / "work" / "geofiles-trash.json"
    data = json.loads(trash_file.read_text(encoding="utf-8"))

    # 已过保留期 1 小时 → 0 天（不出现负数）
    data["batches"][0]["at"] = time.time() - (30 * 86400 + 3600)
    trash_file.write_text(json.dumps(data), encoding="utf-8")
    items = GeoFileRegistry(tmp_path / "work").trash_items()
    assert items == [] or all(i["days_left"] == 0 for i in items)

    # 还剩不足一天 → 1 天
    data["batches"][0]["at"] = time.time() - (30 * 86400 - 3600)
    trash_file.write_text(json.dumps(data), encoding="utf-8")
    items = GeoFileRegistry(tmp_path / "work").trash_items()
    assert len(items) == 1
    assert items[0]["days_left"] == 1


def test_trash_items_lists_each_file(tmp_path):
    """回收站区按文件逐条列出来，用户想找的是「我删的那个文件」。"""
    registry = GeoFileRegistry(tmp_path / "work")
    registry.store("旅行/西湖.kml", b"<kml/>", "旅行")
    registry.store("旅行/灵隐寺.kml", b"<kml/>", "旅行")
    for entry in registry.list():
        registry.remove(entry["path"])

    items = registry.trash_items()
    assert len(items) == 2
    names = {item["name"] for item in items}
    assert names == {"旅行/西湖.kml", "旅行/灵隐寺.kml"}
    assert all(item["token"] for item in items)
    assert all(item["days_left"] >= 0 for item in items)


def test_purge_trash_item_removes_one_file(tmp_path):
    """单条彻底删除：只扔掉其中一条，同批次里的其它文件还在。"""
    registry = GeoFileRegistry(tmp_path / "work")
    registry.store("旅行/西湖.kml", b"<kml-a/>", "旅行")
    registry.store("旅行/灵隐寺.kml", b"<kml-b/>", "旅行")
    assert registry.remove_folder("旅行") == 2

    items = registry.trash_items()
    assert len(items) == 2
    token = items[0]["token"]
    assert len({item["token"] for item in items}) == 1, "两个文件同属一个批次"

    assert registry.purge_trash_item(token, "旅行/西湖.kml") == 1

    left = registry.trash_items()
    assert len(left) == 1
    assert left[0]["rel"] == "旅行/灵隐寺.kml"
    trash_root = tmp_path / "work" / "geofiles-trash"
    assert not list(trash_root.rglob("西湖.kml")), "被删的那份副本应当真的没了"
    assert list(trash_root.rglob("灵隐寺.kml")), "另一份副本不能跟着没"
    # label 里带「等 N 项」，删掉一条就得重算
    batches = registry.trash_batches()
    assert len(batches) == 1
    assert batches[0]["count"] == 1
    assert "等 2 项" not in batches[0]["label"]


def test_purge_trash_item_drops_empty_batch(tmp_path):
    """删掉最后一条时整个批次消失（记录与目录一起清）。"""
    registry = GeoFileRegistry(tmp_path / "work")
    registry.store("旅行/西湖.kml", b"<kml/>", "旅行")
    registry.remove(registry.list()[0]["path"])
    item = registry.trash_items()[0]

    assert registry.purge_trash_item(item["token"], item["rel"]) == 1
    assert registry.trash_items() == []
    assert registry.trash_batches() == []
    leftover = tmp_path / "work" / "geofiles-trash"
    assert not leftover.exists() or not list(leftover.iterdir())


def test_purge_trash_item_ignores_unknown_rel(tmp_path):
    """rel 对不上时什么都不删，别误伤同批次的其它文件。"""
    registry = GeoFileRegistry(tmp_path / "work")
    registry.store("旅行/西湖.kml", b"<kml/>", "旅行")
    registry.remove(registry.list()[0]["path"])
    item = registry.trash_items()[0]

    assert registry.purge_trash_item(item["token"], "不存在.kml") == 0
    assert len(registry.trash_items()) == 1


def test_trash_items_are_newest_first(tmp_path):
    """最近删的排最上面。"""
    registry = GeoFileRegistry(tmp_path / "work")
    registry.store("a.kml", b"<kml/>", "")
    registry.remove(registry.list()[0]["path"])
    registry.store("b.kml", b"<kml/>", "")
    registry.remove(registry.list()[0]["path"])

    items = registry.trash_items()
    assert len(items) == 2
    assert items[0]["at"] >= items[1]["at"]


def test_purge_trash_deletes_copy_for_good(tmp_path):
    """彻底删除：副本与记录一起没，不是恢复。"""
    work = tmp_path / "work"
    registry = GeoFileRegistry(work)
    key = registry.store("旅行/西湖.kml", b"<kml/>", "旅行")
    registry.remove(key)

    token = registry.trash_batches()[0]["token"]
    assert registry.purge_trash(token) == 1
    assert registry.trash_batches() == []
    assert registry.trash_items() == []
    assert list((work / "geofiles-trash").rglob("*.kml")) == []


def test_purge_all_trash_clears_everything(tmp_path):
    """清空回收站：所有批次一起没。"""
    work = tmp_path / "work"
    registry = GeoFileRegistry(work)
    registry.store("a.kml", b"<kml/>", "")
    registry.remove(registry.list()[0]["path"])
    registry.store("b.kml", b"<kml/>", "")
    registry.remove(registry.list()[0]["path"])

    assert registry.purge_all_trash() == 2
    assert registry.trash_batches() == []
    assert not (work / "geofiles-trash").exists()

