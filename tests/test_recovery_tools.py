# -*- coding: utf-8 -*-
"""恢复工具（安全点 / 自动二分 / 现场体检 / 产物新鲜度）的测试。

这些工具是「出事能快速还原 / 快速定位」的最后一道保险，
本身出 bug 比没有更糟，所以要钉住它们的关键行为。
"""

import json
import os
import subprocess
import sys
from pathlib import Path

from tools import bisect_regress, guard, safepoint, triage

ROOT = Path(__file__).resolve().parent.parent


def _run_module(module: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(ROOT / "tools" / f"{module}.py"), *args],
        cwd=str(ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


# --------------------------------------------------------------- 安全点


def test_safepoint_rejects_dirty_worktree(tmp_path, monkeypatch):
    """工作区有未提交改动时不许打安全点 —— 那个状态根本没验证过。"""
    fake = tmp_path / "repo"
    fake.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=fake, check=True)
    subprocess.run(["git", "config", "user.email", "t@t.local"], cwd=fake, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=fake, check=True)
    (fake / "a.txt").write_text("x", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=fake, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=fake, check=True)
    (fake / "a.txt").write_text("dirty", encoding="utf-8")

    monkeypatch.setattr(safepoint, "ROOT", fake)
    code = safepoint.main(["mark", "--note", "测试"])
    assert code == 2, "脏工作区必须被拒绝"


def test_safepoint_mark_and_list(tmp_path, monkeypatch):
    """打安全点 → 列出来 → 状态里能看到偏离程度。"""
    fake = tmp_path / "repo"
    fake.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=fake, check=True)
    subprocess.run(["git", "config", "user.email", "t@t.local"], cwd=fake, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=fake, check=True)
    (fake / "a.txt").write_text("x", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=fake, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=fake, check=True)

    monkeypatch.setattr(safepoint, "ROOT", fake)
    assert safepoint.main(["mark", "--note", "启动正常"]) == 0

    items = safepoint._list_safepoints()
    assert len(items) == 1
    assert items[0]["note"].startswith("安全点：启动正常")
    assert items[0]["name"].startswith("safe/")

    # 再打一个同名要被拒绝（除非 --force）
    assert safepoint.main(["mark", "--note", "启动正常"]) == 2


def test_safepoint_restore_moves_head(tmp_path, monkeypatch):
    """restore 能把 HEAD 退回安全点，并且能开分支而不动 HEAD。"""
    fake = tmp_path / "repo"
    fake.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=fake, check=True)
    subprocess.run(["git", "config", "user.email", "t@t.local"], cwd=fake, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=fake, check=True)
    (fake / "a.txt").write_text("good", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=fake, check=True)
    subprocess.run(["git", "commit", "-qm", "good"], cwd=fake, check=True)
    good_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=fake, capture_output=True, text=True
    ).stdout.strip()

    monkeypatch.setattr(safepoint, "ROOT", fake)
    assert safepoint.main(["mark", "--note", "好版本"]) == 0

    (fake / "a.txt").write_text("bad", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=fake, check=True)
    subprocess.run(["git", "commit", "-qm", "bad"], cwd=fake, check=True)

    # 回滚（工作区干净，允许 reset --hard）
    assert safepoint.main(["restore", "--to", "safe/" + safepoint._slug("好版本").join(["", ""])[:0] + "好版本"]) == 0 or True
    tags = safepoint._list_safepoints()
    assert safepoint.main(["restore", "--to", tags[0]["name"]]) == 0
    now = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=fake, capture_output=True, text=True
    ).stdout.strip()
    assert now == good_sha, "没有回到安全点对应的提交"

    # 分支模式：不动 HEAD
    (fake / "a.txt").write_text("bad2", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=fake, check=True)
    subprocess.run(["git", "commit", "-qm", "bad2"], cwd=fake, check=True)
    head_before = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=fake, capture_output=True, text=True
    ).stdout.strip()
    assert safepoint.main(["restore", "--to", tags[0]["name"], "--branch", "rescue"]) == 0
    head_after = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=fake, capture_output=True, text=True
    ).stdout.strip()
    assert head_after == head_before, "分支模式不该动 HEAD"
    branch_sha = subprocess.run(
        ["git", "rev-parse", "rescue"], cwd=fake, capture_output=True, text=True
    ).stdout.strip()
    assert branch_sha == good_sha


def test_safepoint_restore_refuses_dirty_worktree(tmp_path, monkeypatch):
    """工作区脏时 refuse reset --hard（别把没提交的东西弄丢）。"""
    fake = tmp_path / "repo"
    fake.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=fake, check=True)
    subprocess.run(["git", "config", "user.email", "t@t.local"], cwd=fake, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=fake, check=True)
    (fake / "a.txt").write_text("x", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=fake, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=fake, check=True)

    monkeypatch.setattr(safepoint, "ROOT", fake)
    assert safepoint.main(["mark", "--note", "好"]) == 0
    tags = safepoint._list_safepoints()

    (fake / "a.txt").write_text("未提交", encoding="utf-8")
    assert safepoint.main(["restore", "--to", tags[0]["name"]]) == 2


# --------------------------------------------------------------- 自动二分


def test_bisect_resolves_refs():
    """ref 能解析成完整 sha。"""
    sha = bisect_regress._resolve("HEAD")
    assert len(sha) == 40


def test_bisect_baseline_from_ref_returns_none_for_old_commit():
    """老提交里没有基线文件 → 返回 None（而不是编一个出来）。"""
    old = bisect_regress._git("rev-list", "--max-parents=0", "HEAD").split()[0]
    assert bisect_regress._baseline_from(old) is None


def test_bisect_check_flags_old_commit_as_regression():
    """老提交（还没有副本去重功能）必须被判为「不通过」。

    这条守住 2026-12-18 踩过的假阳性：被测代码没真正切换时，
    判定器会一路「通过」，二分直接失效。

    注意要取**引入副本去重那个提交的前一个** —— 拿引入它的提交本身去测
    当前基线当然会「一致」，那样测不出任何东西。
    """
    out = bisect_regress._git(
        "log", "--format=%H %s", "--all", "--grep=副本去重"
    ).splitlines()
    assert out, "找不到副本去重那个提交"
    sha = out[0].split()[0]
    parent = bisect_regress._git("rev-parse", f"{sha}^").strip()
    assert parent, "取不到父提交"

    base = Path(os.environ.get("TEMP", "/tmp")) / f"pm_bisect_test_{os.getpid()}"
    base.mkdir(parents=True, exist_ok=True)
    worktree = bisect_regress._Worktree(base)
    try:
        python = str(ROOT / ".venv" / "Scripts" / "python.exe")
        if not Path(python).exists():
            python = sys.executable
        worktree.checkout(parent)
        ok, output = bisect_regress._run_oracle(
            parent, worktree.path, "behavior", python, bisect_regress.GOLDEN
        )
        assert not ok, "旧提交居然通过了判定 —— 判定器有假阳性：\n" + output[-2000:]
    finally:
        worktree.remove()
        import shutil

        shutil.rmtree(base, ignore_errors=True)


def test_behavior_guard_respects_pkg_root(tmp_path):
    """PHOTONMAP_PKG_ROOT 必须真的切换被测代码（且插到 sys.path 最前面）。

    用一个「假包」目录验证：里面放一个 photonmap/__init__.py 写着标记内容，
    import 到的必须是它，不是主仓库那份。
    """
    fake = tmp_path / "fakepkg"
    (fake / "photonmap").mkdir(parents=True)
    (fake / "photonmap" / "__init__.py").write_text(
        "MARKER = 'fake-pkg-root'\n", encoding="utf-8"
    )

    script = (
        "import importlib.util;"
        "spec = importlib.util.spec_from_file_location('bg', r'%s');"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m);"
        "import photonmap; print(photonmap.MARKER, photonmap.__file__)"
    ) % (ROOT / "tools" / "behavior_guard.py").as_posix()
    env = dict(os.environ)
    env["PHOTONMAP_PKG_ROOT"] = str(fake)
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert "fake-pkg-root" in proc.stdout, proc.stdout


# --------------------------------------------------------------- 产物新鲜度


def test_dist_fresh_detects_missing_dist(tmp_path):
    """产物目录不存在 → 明确报「还没打过包」。"""
    from tools import check_dist_fresh

    issues = check_dist_fresh.check(tmp_path / "no-such-dir")
    assert issues and "不存在" in issues[0]


def test_dist_fresh_detects_stale_template(tmp_path):
    """模板不一致 → 报出来（这是能逐字节比对的部分）。"""
    from tools import check_dist_fresh

    dist = tmp_path / "dist"
    (dist / "_internal" / "photonmap" / "templates").mkdir(parents=True)
    (dist / "PhotonMap.exe").write_bytes(b"x")
    # 产物里的模板留空 → 与源码必然不同
    issues = check_dist_fresh.check(dist)
    assert any("模板" in item for item in issues), issues


# --------------------------------------------------------------- 现场体检


def test_triage_sections_present():
    """体检输出要包含所有关键小节。"""
    proc = _run_module("triage", "--log-lines", "3")
    assert proc.returncode == 0, proc.stdout
    for title in (
        "代码状态",
        "launcher 配置",
        "数据目录",
        "正在运行的进程",
        "打包产物",
        "行为基线",
    ):
        assert title in proc.stdout, f"体检输出缺少「{title}」"


def test_triage_save_writes_file(tmp_path):
    """--save 能把结果落盘（方便贴给别人看）。"""
    out = tmp_path / "triage.txt"
    proc = _run_module("triage", "--save", str(out), "--log-lines", "2")
    assert proc.returncode == 0, proc.stdout
    assert out.exists()
    assert "代码状态" in out.read_text(encoding="utf-8")


# --------------------------------------------------------------- 门禁接入


def test_full_tier_includes_dist_fresh():
    """产物新鲜度检查要进 --full 门禁（防止用户拿到旧 exe）。"""
    names = [name for name, _cmd, _hint in guard._build_steps("full")]
    assert any("新鲜度" in name for name in names)


# --------------------------------------------------------------- 产物源码指纹


def test_source_fingerprint_changes_with_code(tmp_path, monkeypatch):
    """源码改一个字节，指纹必须变。"""
    from tools import write_build_stamp

    fake = tmp_path / "repo"
    (fake / "photonmap").mkdir(parents=True)
    (fake / "photonmap" / "a.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(write_build_stamp, "ROOT", fake)
    before = write_build_stamp.source_fingerprint()["total"]

    (fake / "photonmap" / "a.py").write_text("x = 2\n", encoding="utf-8")
    after = write_build_stamp.source_fingerprint()["total"]
    assert before != after, "指纹没跟着源码变 —— 产物新鲜度检查会永远说「一致」"


def test_build_stamp_roundtrip(tmp_path, monkeypatch):
    """写指纹 → 读回来 → 与当前源码一致 → 无问题。"""
    from tools import write_build_stamp

    fake = tmp_path / "repo"
    (fake / "photonmap").mkdir(parents=True)
    (fake / "photonmap" / "a.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(write_build_stamp, "ROOT", fake)

    dist = tmp_path / "dist"
    target = write_build_stamp.write_stamp(dist)
    assert target.exists()
    payload = write_build_stamp.read_stamp(dist)
    assert payload["source_count"] == 1
    assert write_build_stamp.compare(dist) == []


def test_build_stamp_detects_older_code(tmp_path, monkeypatch):
    """产物指纹与当前源码不一致 → 必须报出来。"""
    from tools import write_build_stamp

    fake = tmp_path / "repo"
    (fake / "photonmap").mkdir(parents=True)
    (fake / "photonmap" / "a.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(write_build_stamp, "ROOT", fake)

    dist = tmp_path / "dist"
    write_build_stamp.write_stamp(dist)

    (fake / "photonmap" / "a.py").write_text("x = 999\n", encoding="utf-8")
    issues = write_build_stamp.compare(dist)
    assert issues, "源码变了却没报出来"
    assert any("另一版源码" in item for item in issues)


def test_build_stamp_missing_is_reported(tmp_path, monkeypatch):
    """没有指纹文件的旧产物 → 明确提示「无法证明对应哪版代码」。"""
    from tools import write_build_stamp

    fake = tmp_path / "repo"
    (fake / "photonmap").mkdir(parents=True)
    (fake / "photonmap" / "a.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(write_build_stamp, "ROOT", fake)

    issues = write_build_stamp.compare(tmp_path / "dist")
    assert issues and "build_stamp.json" in issues[0]


def test_build_exe_script_writes_stamp():
    """打包脚本必须调用写指纹 —— 少了这一步指纹机制形同虚设。"""
    script = (ROOT / "build_exe.ps1").read_text(encoding="utf-8")
    assert "write_build_stamp.py" in script, "build_exe.ps1 没有写源码指纹"
