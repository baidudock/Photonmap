# -*- coding: utf-8 -*-
"""行为基线守卫自身的测试。

`tests/golden/behavior_baseline.json` 是既有用户旅程的金标准：
没有用户明确要求，任何一处差异都算回归。这里把「跑场景 + 比对基线」
放进 pytest，让每次 `pytest` 都会守这道门。
"""

import json

from tools import behavior_guard


def test_behavior_baseline_matches_current_code(capsys):
    """当前代码必须与金标准逐字段一致（含第二次打开命中索引缓存）。"""
    code = behavior_guard.main([])
    output = capsys.readouterr().out
    assert code == 0, "既有行为与基线不一致：\n" + output


def test_update_requires_explicit_reason(tmp_path):
    """没有 --reason 不给改基线 —— 否则「更新基线」会变成掩盖回归的快捷键。"""
    golden = tmp_path / "golden.json"
    code = behavior_guard.main(["--update", "--golden", str(golden)])
    assert code == 2
    assert not golden.exists()


def test_golden_file_is_tracked_with_meta():
    golden = json.loads(behavior_guard.GOLDEN.read_text(encoding="utf-8"))
    assert golden["meta"]["scenario"] == behavior_guard.SCENARIO
    assert golden["meta"]["reason"], "基线更新必须写明理由"
    snap = golden["snapshot"]
    # 两次打开看到的内容必须完全一致（第二次命中索引缓存）
    assert snap["first_open"] == snap["second_open"]


def test_diff_snapshots_reports_nested_changes():
    old = {"a": {"lat": 30.25, "rows": [1, 2]}, "b": True}
    new = {"a": {"lat": 30.26, "rows": [1, 2]}, "b": True, "c": 3}
    lines = behavior_guard.diff_snapshots(old, new)
    joined = "\n".join(lines)
    assert "a.lat" in joined
    assert "c" in joined


def test_scenario_covers_historical_regression_points(capsys):
    """夹具必须覆盖历史事故点：thumbs 目录、副本分组、二次打开。"""
    snapshot = behavior_guard.run_scenario()
    first = snapshot["first_open"]
    counts = first["counts"]
    # album-b/thumbs 是我们自己的照片目录，默认必须扫到
    assert "album-b/thumbs" in counts["folders"]
    # 2026-12-20：夹具多了 VID_3001.mov（无 GPS 视频进待确认区，用户要求 ①）
    assert counts["located"] == 4 and counts["pending"] == 3
    names = {row["name"] for row in first["photos"]["photos"]}
    assert "DSC_2002.jpg" in names, "thumbs 目录里的照片被当成派生资源跳过了"
    copy_row = next(r for r in first["photos"]["photos"] if r["name"] == "DSC_1001_copy.jpg")
    assert copy_row.get("dup_of"), "副本分组标记丢了"
    assert first["loading_before_scan"]["started"] is False
    assert first["loading"]["finished"] is True
    assert snapshot["second_open"] == first
    capsys.readouterr()
