"""tools/cleanup.py 的测试。

**这个脚本会删东西**，所以安全行为必须钉住：
- 默认只报告不删；
- 送不进回收站就不删（**绝不静默真删**）；
- 当前版本的发布资产不能删（那是 release_sync.py 上传用的输入）；
- 索引读不出来时不判定孤儿（宁可留着）；
- 照片目录还在的工作目录不动。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import cleanup  # noqa: E402


def _make_workdir(base: Path, name: str, *, roots: list[str], entries: dict) -> Path:
    """造一个工作目录：index.json + files/thumbs + files/markers。"""
    workdir = base / name
    (workdir / "files" / "thumbs").mkdir(parents=True, exist_ok=True)
    (workdir / "files" / "markers").mkdir(parents=True, exist_ok=True)
    (workdir / "index.json").write_bytes(
        json.dumps({"version": 3, "roots": roots, "entries": entries}).encode("utf-8")
    )
    return workdir


# ------------------------------------------------------------------ 孤儿判定


def test_orphan_derived_files_are_detected(tmp_path):
    """索引里不再引用的缩略图/标记图算孤儿。"""
    workdir = _make_workdir(
        tmp_path, "abc", roots=[str(tmp_path)], entries={"p1": {"name": "aaa_pic"}},
    )
    (workdir / "files" / "thumbs" / "aaa_pic.jpg").write_bytes(b"x")
    (workdir / "files" / "thumbs" / "bbb_old.jpg").write_bytes(b"x")
    (workdir / "files" / "markers" / "bbb_old.jpg").write_bytes(b"x")

    report = cleanup.Report()
    cleanup.scan_workdir(workdir, report, stale_days=30)

    orphans = {item.path.name for item in report.findings}
    assert "bbb_old.jpg" in orphans, "没认出孤儿：" + str(orphans)
    assert "aaa_pic.jpg" not in orphans, "把还在用的资源当孤儿了：" + str(orphans)


def test_part_files_are_detected(tmp_path):
    """ffmpeg 中途失败留下的半成品要能认出来。"""
    workdir = _make_workdir(tmp_path, "abc", roots=[str(tmp_path)], entries={})
    part = workdir / "files" / "thumbs" / "abc_clip.jpg.part.jpg"
    part.write_bytes(b"x")

    report = cleanup.Report()
    cleanup.scan_workdir(workdir, report, stale_days=30)
    assert part in {item.path for item in report.findings}


def test_backup_files_are_detected(tmp_path):
    workdir = _make_workdir(tmp_path, "abc", roots=[str(tmp_path)], entries={})
    backup = workdir / "geofiles.json.backup"
    backup.write_bytes(b"x")

    report = cleanup.Report()
    cleanup.scan_workdir(workdir, report, stale_days=30)
    assert backup in {item.path for item in report.findings}


# ------------------------------------------------------------------ 安全：不误删


def test_missing_index_means_nothing_is_cleaned(tmp_path):
    """索引读不出来时不判定孤儿 —— 宁可留着，也不能误删在用的缩略图。"""
    workdir = tmp_path / "abc"
    (workdir / "files" / "thumbs").mkdir(parents=True)
    thumb = workdir / "files" / "thumbs" / "aaa_pic.jpg"
    thumb.write_bytes(b"x")

    report = cleanup.Report()
    cleanup.scan_workdir(workdir, report, stale_days=30)

    assert not report.findings, "索引都没有却判了孤儿：" + str(report.findings)
    assert str(thumb) in report.skipped


def test_live_workdir_is_not_treated_as_dead(tmp_path):
    """照片目录还在的工作目录，整目录不能被当成死的。"""
    photos = tmp_path / "photos"
    photos.mkdir()
    workdir = _make_workdir(tmp_path, "abc", roots=[str(photos)], entries={})

    report = cleanup.Report()
    cleanup.scan_workdir(workdir, report, stale_days=30)

    dead = [item for item in report.findings if item.kind == "dir"]
    assert not dead, "把还在用的工作目录当成死的：" + str(dead)


def test_dead_workdir_needs_to_be_old_enough(tmp_path):
    """照片目录没了的工作目录，得闲置够了天数才清。"""
    missing = tmp_path / "gone"
    workdir = _make_workdir(tmp_path, "abc", roots=[str(missing)], entries={})

    # 闲置 0 天 → 不清
    report = cleanup.Report()
    cleanup.scan_workdir(workdir, report, stale_days=30)
    assert not [item for item in report.findings if item.kind == "dir"]

    # 闲置 40 天 → 清
    import os
    import time
    old = time.time() - 40 * 86400
    os.utime(workdir, (old, old))
    report2 = cleanup.Report()
    cleanup.scan_workdir(workdir, report2, stale_days=30)
    assert [item for item in report2.findings if item.kind == "dir"]


# ------------------------------------------------------------------ 发布资产


def test_current_version_assets_are_not_cleaned(tmp_path):
    """**当前版本的发布资产不能删** —— release_sync.py 要拿它上传。"""
    dist = tmp_path / "dist"
    dist.mkdir()
    current = tmp_path / "pyproject.toml"
    current.write_text('[project]\nversion = "0.2.11"\n', encoding="utf-8")
    (dist / "PhotonMap-0.2.11-win32-x64-portable.zip").write_bytes(b"x")
    (dist / "PhotonMap_Setup_0.2.11.exe").write_bytes(b"x")

    report = cleanup.Report()
    cleanup.scan_workspace(tmp_path, report)

    cleaned = {item.path.name for item in report.findings}
    assert "PhotonMap-0.2.11-win32-x64-portable.zip" not in cleaned, \
        "把当前版本的绿色版删了：" + str(cleaned)
    assert "PhotonMap_Setup_0.2.11.exe" not in cleaned, \
        "把当前版本的安装包删了：" + str(cleaned)


def test_older_version_assets_are_cleaned(tmp_path):
    """比当前版本旧的包可以清。"""
    dist = tmp_path / "dist"
    dist.mkdir()
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nversion = "0.2.11"\n', encoding="utf-8"
    )
    (dist / "PhotonMap-0.2.9-win32-x64-portable.zip").write_bytes(b"x")
    (dist / "PhotonMap_Setup_0.2.9.exe").write_bytes(b"x")

    report = cleanup.Report()
    cleanup.scan_workspace(tmp_path, report)

    cleaned = {item.path.name for item in report.findings}
    assert "PhotonMap-0.2.9-win32-x64-portable.zip" in cleaned
    assert "PhotonMap_Setup_0.2.9.exe" in cleaned


def test_assets_are_kept_when_version_is_unknown(tmp_path):
    """读不到版本号时宁可不删。"""
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "PhotonMap-something.zip").write_bytes(b"x")

    report = cleanup.Report()
    cleanup.scan_workspace(tmp_path, report)

    cleaned = {item.path.name for item in report.findings}
    assert "PhotonMap-something.zip" not in cleaned


def test_version_parsing():
    """从 pyproject.toml 抠出来的版本号，得和包里的 __version__ 一致。

    **别在这里写死版本号**：2026-12-11 升 0.2.12 时，这里硬编码的 (0, 2, 11)
    让全量 pytest 直接红了一条，跟功能一点关系都没有。
    """
    from photonmap import __version__

    expected = tuple(int(part) for part in __version__.split("."))
    assert cleanup.current_version(ROOT) == expected
    assert cleanup._asset_version("PhotonMap-0.2.10-win32-x64-portable.zip") == (0, 2, 10)
    assert cleanup._asset_version("PhotonMap_Setup_0.2.11.exe") == (0, 2, 11)
    assert cleanup._asset_version("no-version-here") == ()


# ------------------------------------------------------------------ 默认只报告


def test_default_run_does_not_delete(tmp_path, capsys):
    """不加 --apply 就不能删东西。"""
    workdir = _make_workdir(tmp_path, "abc", roots=[str(tmp_path)], entries={})
    orphan = workdir / "files" / "thumbs" / "old.jpg"
    orphan.write_bytes(b"x")

    exit_code = cleanup.main([
        "--workdir-root", str(tmp_path),
        "--workspace", str(tmp_path),
    ])

    assert exit_code == 0
    assert orphan.exists(), "默认把文件删了！"
    assert "预览" in capsys.readouterr().out


def test_apply_deletes_orphan(tmp_path, capsys):
    """加了 --apply 就该真清掉孤儿。"""
    workdir = _make_workdir(tmp_path, "abc", roots=[str(tmp_path)], entries={})
    orphan = workdir / "files" / "thumbs" / "old.jpg"
    orphan.write_bytes(b"x")

    cleanup.main([
        "--apply",
        "--workdir-root", str(tmp_path),
        "--workspace", str(tmp_path),
    ])

    assert not orphan.exists(), "孤儿没被清掉"
