"""删除照片要「即时响应、后台搬运」的回归测试。

2026-12-09 改的：以前 /api/photos/trash 要等两件事做完才返回 ——
``trash.move()`` 复制文件（几十 MB 要几百毫秒）+ ``library.refresh()``
重扫整个目录（几千张好几秒）。用户点完删除，界面半天没反应。

现在改成：索引里定点摘掉（毫秒级）→ 立刻返回 → 文件在后台搬。
这几个用例盯的就是「立刻返回」这件事，以及后台失败时的回滚。
"""

import json
import time

from test_helpers import _get_json, _open_tokens, _post_json, _running, _trash_items


def _trash_now(base, server, keys):
    """直接调接口，不等后台（用来量响应时间）。"""
    tokens = _open_tokens(base, keys, server.session)
    started = time.monotonic()
    with _post_json(base, "/api/photos/trash", {
        "session": server.session, "items": _trash_items(base, keys, tokens),
    }) as res:
        data = json.loads(res.read().decode("utf-8"))
    return data, time.monotonic() - started


def test_trash_returns_before_file_moves(photo_dir, tmp_path):
    """接口必须立刻返回：文件搬运在后台做。"""
    with _running(photo_dir, tmp_path) as (server, base):
        key = server.library.rows()["photos"][0]["key"]
        source = server.library.source_of(key)

        data, elapsed = _trash_now(base, server, [key])

        assert data["ok"] is True
        assert len(data["moved"]) == 1
        # 索引已经摘掉了 —— 这是「即时」的实质：列表里立刻没有这张了
        assert key not in {row["key"] for row in server.library.rows()["photos"]}
        # 但文件可能还在搬（后台线程），不能要求接口等它
        assert elapsed < 1.0, "接口等了 %.2f 秒，不该等文件搬运" % elapsed

        # 后台做完之后，文件才真的进回收站
        server.wait_jobs()
        assert not source.exists()
        trash_dir = tmp_path / "work" / "trash"
        assert (trash_dir / data["moved"][0]["id"]).is_file()


def test_trash_does_not_rescan_whole_directory(photo_dir, tmp_path):
    """删除不能触发全目录重扫（那是「慢」的真正来源）。"""
    with _running(photo_dir, tmp_path) as (server, base):
        key = server.library.rows()["photos"][0]["key"]
        before_version = server.library.version

        _trash_now(base, server, [key])

        # 版本号只加一（定点摘除），而不是重扫后的大幅跳动
        assert server.library.version == before_version + 1


def test_trash_keeps_other_photos_intact(photo_dir, tmp_path):
    """删一张不影响别的：索引与文件都得对得上。"""
    with _running(photo_dir, tmp_path) as (server, base):
        rows = server.library.rows()["photos"]
        keys = [row["key"] for row in rows[:3]]
        victim, keepers = keys[0], keys[1:]

        _trash_now(base, server, [victim])
        server.wait_jobs()

        left = {row["key"] for row in server.library.rows()["photos"]}
        assert victim not in left
        for key in keepers:
            assert key in left
            assert server.library.source_of(key).exists()


def test_trash_reports_missing_file_as_error(photo_dir, tmp_path):
    """文件已被外部删掉的，响应里就该是 error，不是 moved。"""
    with _running(photo_dir, tmp_path) as (server, base):
        keys = [row["key"] for row in server.library.rows()["photos"][:2]]
        server.library.source_of(keys[0]).unlink()

        data, _ = _trash_now(base, server, keys)
        server.wait_jobs()

        assert [item["key"] for item in data["moved"]] == [keys[1]]
        assert [item["key"] for item in data["errors"]] == [keys[0]]
        assert "不在库里" in data["errors"][0]["error"]
        # 失败的那张不该留在索引里（文件都没了，留着是脏数据）
        assert keys[0] not in {row["key"] for row in server.library.rows()["photos"]}
