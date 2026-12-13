# -*- coding: utf-8 -*-
"""release_sync.py 的离线单测。

全部替身掉 git / gh / HTTP：不联网、不碰 dist、不需要令牌。
CI 上 dist/ 被 .gitignore 排除，所以测试不能依赖任何真实构建产物。
"""
from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = ROOT / "tools" / "release_sync.py"

spec = importlib.util.spec_from_file_location("release_sync", SPEC)
rs = importlib.util.module_from_spec(spec)
sys.modules["release_sync"] = rs
spec.loader.exec_module(rs)

FAKE_TOKEN = "DUMMY_TOKEN_VALUE"


def make_cfg(**overrides):
    data = dict(
        dry_run=False, token=FAKE_TOKEN,
        repo_github="owner/repo", repo_gitee="owner/repo",
        force=False, allow_dirty=False,
        skip_git=False, skip_github=False, skip_gitee=False, skip_verify=False,
        fix_gitee_prerelease=False,
        notes=None, version="9.9.9",
    )
    data.update(overrides)
    return rs.Config(**data)


def make_assets(tmp_path, version="9.9.9"):
    assets = []
    for template in rs.ASSET_TEMPLATES:
        path = tmp_path / template.format(version=version)
        path.write_bytes(b"asset-payload")
        assets.append(path)
    return assets


# --------------------------------------------------------------------------
# 本地只读检查
# --------------------------------------------------------------------------

def test_read_project_version_matches_package():
    """版本号真源与包内 __version__ 必须一致。"""
    version = rs.read_project_version()
    text = (ROOT / "photonmap" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'^__version__\s*=\s*"([^"]+)"', text, re.M)
    assert match is not None
    assert version == match.group(1)


def test_version_consistency_passes_on_real_files():
    rs.check_version_consistency(rs.read_project_version())


def test_version_consistency_detects_mismatch(tmp_path, monkeypatch):
    """六处里漏改一处要能拦下来。"""
    monkeypatch.setattr(rs, "ROOT", tmp_path)
    _write_all_version_files(tmp_path, "9.9.9")
    # 只把 __init__.py 漏改了
    (tmp_path / "photonmap" / "__init__.py").write_text(
        '__version__ = "9.9.8"\n', encoding="utf-8"
    )
    with pytest.raises(rs.ReleaseSyncError) as err:
        rs.check_version_consistency("9.9.9")
    message = str(err.value)
    assert "photonmap/__init__.py" in message
    # 报错要指明当前值与期望值
    assert "9.9.8" in message and "9.9.9" in message


def test_version_consistency_checks_filevers_tuple(tmp_path, monkeypatch):
    monkeypatch.setattr(rs, "ROOT", tmp_path)
    _write_all_version_files(tmp_path, "9.9.9")
    path = tmp_path / "packaging" / "version_info.txt"
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "filevers=(9, 9, 9, 0)", "filevers=(1, 0, 0, 0)"
        ),
        encoding="utf-8",
    )
    with pytest.raises(rs.ReleaseSyncError) as err:
        rs.check_version_consistency("9.9.9")
    assert "filevers" in str(err.value)


def _write_all_version_files(root: Path, version: str) -> None:
    """按当前版本号写一份「全部正确」的四文件。

    数字版本（如 9.9.9）对应的四元组是 (9, 9, 9, 0)。
    """
    (root / "pyproject.toml").write_text(
        f'[project]\nversion = "{version}"\n', encoding="utf-8"
    )
    (root / "photonmap").mkdir(exist_ok=True)
    (root / "photonmap" / "__init__.py").write_text(
        f'__version__ = "{version}"\n', encoding="utf-8"
    )
    (root / "packaging").mkdir(exist_ok=True)
    (root / "packaging" / "photonmap.iss").write_text(
        f'#define MyAppVersion "{version}"\n', encoding="utf-8"
    )
    parts = version.split(".")
    quad = f"({parts[0]}, {parts[1]}, {parts[2]}, 0)"
    (root / "packaging" / "version_info.txt").write_text(
        f"filevers={quad},\n"
        f"prodvers={quad},\n"
        f"StringStruct('FileVersion', '{version}'),\n"
        f"StringStruct('ProductVersion', '{version}'),\n",
        encoding="utf-8",
    )


def test_set_version_changes_all_seven_locations(tmp_path, monkeypatch):
    """--set-version 要把七处一起改掉。

    这就是它存在的理由：人工改必然有漏的 —— 2026-12-10 发 v0.2.11
    就差点漏了 filevers 与 prodvers（那两处才是写进 exe 文件属性的）。
    """
    monkeypatch.setattr(rs, "ROOT", tmp_path)
    _write_all_version_files(tmp_path, "9.9.9")

    changes = rs.set_version("9.9.10")
    assert len(changes) == 7, f"应该改七处，实际改了 {len(changes)} 处"

    # 改完七处必须自检通过（set_version 内部会跑）
    rs.check_version_consistency("9.9.10")

    # 逐个文件核对实际内容
    assert 'version = "9.9.10"' in (tmp_path / "pyproject.toml").read_text(encoding="utf-8")
    assert '__version__ = "9.9.10"' in (
        tmp_path / "photonmap" / "__init__.py"
    ).read_text(encoding="utf-8")
    assert '#define MyAppVersion "9.9.10"' in (
        tmp_path / "packaging" / "photonmap.iss"
    ).read_text(encoding="utf-8")
    info = (tmp_path / "packaging" / "version_info.txt").read_text(encoding="utf-8")
    assert "filevers=(9, 9, 10, 0)" in info
    assert "prodvers=(9, 9, 10, 0)" in info
    assert "StringStruct('FileVersion', '9.9.10')" in info
    assert "StringStruct('ProductVersion', '9.9.10')" in info


def test_set_version_dry_run_does_not_touch_files(tmp_path, monkeypatch):
    """--dry-run 只说要改什么，一个字节都不动。"""
    monkeypatch.setattr(rs, "ROOT", tmp_path)
    _write_all_version_files(tmp_path, "9.9.9")
    before = {
        p: p.read_bytes()
        for p in tmp_path.rglob("*")
        if p.is_file()
    }

    changes = rs.set_version("9.9.10", dry_run=True)
    assert len(changes) == 7
    for path, content in before.items():
        assert path.read_bytes() == content, f"{path} 被改了，--dry-run 不该动文件"


def test_set_version_can_be_run_back(tmp_path, monkeypatch):
    """改完还能改回来 —— 往返要一致。"""
    monkeypatch.setattr(rs, "ROOT", tmp_path)
    _write_all_version_files(tmp_path, "9.9.9")
    rs.set_version("9.9.10")
    rs.set_version("9.9.9")
    rs.check_version_consistency("9.9.9")


def test_set_version_rejects_bad_version(tmp_path, monkeypatch):
    """版本号格式不对要当场拒绝，别改到一半才发现。"""
    monkeypatch.setattr(rs, "ROOT", tmp_path)
    _write_all_version_files(tmp_path, "9.9.9")
    with pytest.raises(rs.ReleaseSyncError):
        rs.set_version("不是版本号")
    # 拒绝了也不能改坏文件
    rs.check_version_consistency("9.9.9")


def test_set_version_reports_when_format_changed(tmp_path, monkeypatch):
    """文件格式变了（那一处找不到）要报错，不能默默跳过。"""
    monkeypatch.setattr(rs, "ROOT", tmp_path)
    _write_all_version_files(tmp_path, "9.9.9")
    # 把 MyAppVersion 那行改成别的写法
    path = tmp_path / "packaging" / "photonmap.iss"
    path.write_text('#define AppVersion "9.9.9"\n', encoding="utf-8")
    with pytest.raises(rs.ReleaseSyncError) as err:
        rs.set_version("9.9.10")
    assert "MyAppVersion" in str(err.value)


def test_set_version_only_replaces_the_version_not_the_whole_line(tmp_path, monkeypatch):
    """只换版本号，别把整行连引号带格式一起换掉。

    早先的实现是「用正则的前缀后缀拼字符串」，结果把正则里的
    转义符（\\s、\\( …）写进了文件；还有个版本把 span 的绝对偏移
    当成相对偏移，切出来是 ``version = "9.9.9"9.9.10`` 这种鬼东西。
    """
    monkeypatch.setattr(rs, "ROOT", tmp_path)
    _write_all_version_files(tmp_path, "9.9.9")
    rs.set_version("9.9.10")

    pyproject = (tmp_path / "pyproject.toml").read_text(encoding="utf-8")
    assert pyproject.strip().endswith('version = "9.9.10"')
    assert "\\s" not in pyproject
    assert "9.9.9" not in pyproject

    info = (tmp_path / "packaging" / "version_info.txt").read_text(encoding="utf-8")
    assert "filevers=(9, 9, 10, 0)" in info
    assert "filevers=((9" not in info
    assert "9, 9, 9," not in info



# 版本号的六处：五个字符串 + 两个四元组 —— 一个都不能漏。
# 2026-12-10 差点栽在这：改了 FileVersion 与 ProductVersion，
# 漏了 filevers 与 prodvers（那才是写进 exe 文件属性的）。
# 当时的校验只查 filevers，prodvers 与 ProductVersion **实测漏检**。
_VERSION_BREAKAGES = [
    ("pyproject.toml", "pyproject.toml", 'version = "9.9.9"', 'version = "9.9.8"'),
    (
        "photonmap/__init__.py",
        "photonmap/__init__.py",
        '__version__ = "9.9.9"',
        '__version__ = "9.9.8"',
    ),
    (
        "packaging/photonmap.iss",
        "packaging/photonmap.iss",
        '#define MyAppVersion "9.9.9"',
        '#define MyAppVersion "9.9.8"',
    ),
    (
        "version_info 的 FileVersion",
        "packaging/version_info.txt",
        "StringStruct('FileVersion', '9.9.9')",
        "StringStruct('FileVersion', '9.9.8')",
    ),
    (
        "version_info 的 ProductVersion",
        "packaging/version_info.txt",
        "StringStruct('ProductVersion', '9.9.9')",
        "StringStruct('ProductVersion', '9.9.8')",
    ),
    (
        "version_info 的 filevers",
        "packaging/version_info.txt",
        "filevers=(9, 9, 9, 0)",
        "filevers=(9, 9, 8, 0)",
    ),
    (
        "version_info 的 prodvers",
        "packaging/version_info.txt",
        "prodvers=(9, 9, 9, 0)",
        "prodvers=(9, 9, 8, 0)",
    ),
]


@pytest.mark.parametrize("label,rel,old,new", _VERSION_BREAKAGES, ids=[c[0] for c in _VERSION_BREAKAGES])
def test_version_consistency_catches_every_location(label, rel, old, new, tmp_path, monkeypatch):
    """六处里的任何一处漏改都要能拦下来。

    参数化逐处破坏 —— 以前只测了 pyproject / __init__ / iss / filevers，
    ProductVersion 与 prodvers 没人管（实测漏检）。
    """
    monkeypatch.setattr(rs, "ROOT", tmp_path)
    _write_all_version_files(tmp_path, "9.9.9")

    # 先确认全对时不报错
    rs.check_version_consistency("9.9.9")

    target = tmp_path / rel
    text = target.read_text(encoding="utf-8")
    assert old in text, f"{label}: 找不到 {old!r}"
    target.write_text(text.replace(old, new), encoding="utf-8")

    with pytest.raises(rs.ReleaseSyncError) as err:
        rs.check_version_consistency("9.9.9")
    message = str(err.value)
    # 报错要指明是哪一处，并且给出**期望值**（改的人不用自己推）
    assert label.split(" 的 ")[-1] in message or "version_info" in message
    assert "9.9.9" in message


def test_version_consistency_reports_expected_value(tmp_path, monkeypatch):
    """报错里要带上期望值，改版本的人不必自己推该填什么。"""
    monkeypatch.setattr(rs, "ROOT", tmp_path)
    _write_all_version_files(tmp_path, "9.9.9")
    path = tmp_path / "packaging" / "version_info.txt"
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "prodvers=(9, 9, 9, 0)", "prodvers=(9, 9, 8, 0)"
        ),
        encoding="utf-8",
    )
    with pytest.raises(rs.ReleaseSyncError) as err:
        rs.check_version_consistency("9.9.9")
    assert "应改成" in str(err.value)
    assert "(9, 9, 9, 0)" in str(err.value)


def test_version_sources_cover_all_six_locations():
    """清单本身要穷举 —— 少一处就等于少一道关。

    这条防的是「以后又往版本_info.txt 里加了一个版本号位置，
    但忘了把校验也加上」。加的时候这里会红，提示要同步更新。
    """
    labels = {label for _rel, _pattern, label in rs.VERSION_SOURCES}
    assert labels == {"版本号", "MyAppVersion", "FileVersion", "ProductVersion"}
    tuple_labels = {label for _rel, label, _pattern in rs.VERSION_TUPLES}
    assert tuple_labels == {"filevers", "prodvers"}
    # 五个字符串 + 两个四元组
    assert len(rs.VERSION_SOURCES) + len(rs.VERSION_TUPLES) == 7


def test_asset_paths_use_documented_names():
    paths = rs.asset_paths("9.9.9")
    assert [p.name for p in paths] == [
        "PhotonMap-9.9.9-win32-x64-portable.zip",
        "PhotonMap_Setup_9.9.9.exe",
    ]
    assert all(p.parent.name == "dist" for p in paths)


def test_generate_notes_uses_previous_tag(monkeypatch):
    calls = []

    def fake_git(*args):
        calls.append(args)
        if args[0] == "tag":
            return "v9.9.9\nv9.9.8\nv1.0.0"
        if args[0] == "log":
            return "feat: 加了时间轴\nfix: 修了筛选"
        return ""

    monkeypatch.setattr(rs, "_git", fake_git)
    notes = rs.generate_notes("9.9.9", "v9.9.9")
    assert "自 v9.9.8 以来" in notes
    assert "feat: 加了时间轴" in notes
    assert "PhotonMap-9.9.9-win32-x64-portable.zip" in notes


# --------------------------------------------------------------------------
# 安全：脱敏与令牌不落命令行
# --------------------------------------------------------------------------

def test_redact_hides_token():
    text = f"url?access_token={FAKE_TOKEN}&x=1"
    assert FAKE_TOKEN not in rs.redact(text, FAKE_TOKEN)
    assert "***" in rs.redact(text, FAKE_TOKEN)


def test_redact_is_noop_without_token():
    assert rs.redact("plain text", "") == "plain text"


def test_main_redacts_token_in_error(monkeypatch, capsys):
    monkeypatch.setenv("GITEE_TOKEN", FAKE_TOKEN)

    def boom(_version):
        raise rs.ReleaseSyncError(f"失败详情里带了 {FAKE_TOKEN}")

    monkeypatch.setattr(rs, "check_version_consistency", boom)
    assert rs.main(["--version", "9.9.9", "--dry-run"]) == 1
    captured = capsys.readouterr()
    assert FAKE_TOKEN not in captured.err
    assert "***" in captured.err


def test_check_version_flag_reports_all_locations(capsys, monkeypatch, tmp_path):
    """--check-version 是给「改完版本号先自查」用的。

    要把六处都列出来 —— 少列一处，改的人就不知道还差哪里。
    """
    monkeypatch.setattr(rs, "ROOT", tmp_path)
    _write_all_version_files(tmp_path, "9.9.9")
    assert rs.main(["--check-version", "--version", "9.9.9"]) == 0
    out = capsys.readouterr().out
    assert "7 处全部一致" in out
    for label in ("FileVersion", "ProductVersion", "filevers", "prodvers",
                  "MyAppVersion"):
        assert label in out, f"输出里没有 {label}"


def test_check_version_flag_fails_on_mismatch(capsys, monkeypatch, tmp_path):
    """漏改时要退出码非零，并指出是哪一处、该改成什么。"""
    monkeypatch.setattr(rs, "ROOT", tmp_path)
    _write_all_version_files(tmp_path, "9.9.9")
    path = tmp_path / "packaging" / "version_info.txt"
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "StringStruct('ProductVersion', '9.9.9')",
            "StringStruct('ProductVersion', '9.9.8')",
        ),
        encoding="utf-8",
    )
    assert rs.main(["--check-version", "--version", "9.9.9"]) == 1
    err = capsys.readouterr().err
    assert "ProductVersion" in err
    assert "9.9.9" in err


def test_check_version_flag_does_not_touch_network(monkeypatch, capsys, tmp_path):
    """--check-version 必须是纯离线的 —— 不发版、不碰凭据、不联网。"""
    monkeypatch.setattr(rs, "ROOT", tmp_path)
    _write_all_version_files(tmp_path, "9.9.9")

    def boom(*_args, **_kwargs):
        raise AssertionError("--check-version 不该发网络请求")

    monkeypatch.setattr(rs, "Gitee", boom)
    monkeypatch.setattr(rs, "discover_token", boom)
    assert rs.main(["--check-version", "--version", "9.9.9"]) == 0


# --------------------------------------------------------------------------
# Gitee API 封装
# --------------------------------------------------------------------------

class _Resp:
    def __init__(self, payload: bytes):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.payload


def test_gitee_request_parses_json(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["method"] = request.get_method()
        return _Resp(b'[{"id": 7, "tag_name": "v9.9.9"}]')

    monkeypatch.setattr(rs.urllib.request, "urlopen", fake_urlopen)
    api = rs.Gitee(FAKE_TOKEN, "owner/repo", rs.Runner(False, FAKE_TOKEN))
    assert api.releases() == [{"id": 7, "tag_name": "v9.9.9"}]
    assert captured["method"] == "GET"
    assert "/owner/repo/releases" in captured["url"]


def test_gitee_request_dry_run_never_hits_network(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("dry-run 下不该发任何 HTTP 请求")

    monkeypatch.setattr(rs.urllib.request, "urlopen", forbidden)
    asset = tmp_path / "probe.zip"
    asset.write_bytes(b"x")
    api = rs.Gitee(FAKE_TOKEN, "owner/repo", rs.Runner(True, FAKE_TOKEN))
    assert api.releases() == []
    assert api.create_release("v9.9.9", "title", "body", "abc123") is None
    assert api.upload_asset(7, asset) is None


def test_create_release_sets_prerelease_false(monkeypatch):
    captured = {}
    api = rs.Gitee(FAKE_TOKEN, "owner/repo", rs.Runner(False, FAKE_TOKEN))

    def fake_request(self, method, path, *, form=None, body=None, content_type=None):
        captured.update(method=method, form=form)
        return {"id": 1}

    monkeypatch.setattr(rs.Gitee, "_request", fake_request)
    api.create_release("v9.9.9", "PhotonMap v9.9.9", "说明", "abc123")
    assert captured["method"] == "POST"
    assert captured["form"]["prerelease"] == "false"
    assert captured["form"]["tag_name"] == "v9.9.9"
    assert captured["form"]["target_commitish"] == "abc123"


def test_set_prerelease_sends_patch_with_required_fields(monkeypatch):
    """Gitee PATCH 是整体更新：必须回填必填字段，只翻转 prerelease。"""
    captured = {}
    api = rs.Gitee(FAKE_TOKEN, "owner/repo", rs.Runner(False, FAKE_TOKEN))

    def fake_request(self, method, path, *, form=None, body=None, content_type=None):
        captured.update(method=method, path=path, form=form)
        return {"id": 1, "prerelease": False}

    monkeypatch.setattr(rs.Gitee, "_request", fake_request)
    api.set_prerelease(
        42, tag="v9.9.9", name="PhotonMap v9.9.9", body="说明", commit="abc123"
    )
    assert captured["method"] == "PATCH"
    assert captured["path"].endswith("/releases/42")
    assert captured["form"]["tag_name"] == "v9.9.9"
    assert captured["form"]["name"] == "PhotonMap v9.9.9"
    assert captured["form"]["body"] == "说明"
    assert captured["form"]["target_commitish"] == "abc123"
    assert captured["form"]["prerelease"] == "false"


def test_sync_gitee_fixes_prerelease_when_flag_set(tmp_path, monkeypatch, capsys):
    assets = make_assets(tmp_path)
    state = {"fixed": [], "uploads": []}

    class FakeApi:
        def releases(self):
            return [{
                "id": 7, "tag_name": "v9.9.9", "name": "PhotonMap v9.9.9",
                # 说明与传入的一致：这个用例只关心预发布标记的修正，
                # 说明不一致会额外触发一次 update_target。
                "body": "说明", "target_commitish": "abc123", "prerelease": True,
            }]

        def set_prerelease(self, release_id, *, tag, name, body, commit, prerelease):
            state["fixed"].append((release_id, prerelease, name, body, commit))

        def update_target(self, release_id, *, tag, name, body, commit):
            state["fixed"].append((release_id, False, name, body, commit))

        def attachments(self, release_id):
            return [
                {"id": i + 10, "name": p.name, "size": p.stat().st_size}
                for i, p in enumerate(assets)
            ]

        def upload_asset(self, release_id, path):
            state["uploads"].append(path.name)
            return {"id": 1, "name": path.name, "size": path.stat().st_size}

    monkeypatch.setattr(rs, "Gitee", lambda *args, **kwargs: FakeApi())
    rs.sync_gitee(
        rs.Runner(False, FAKE_TOKEN), make_cfg(fix_gitee_prerelease=True),
        "9.9.9", assets, "说明", "abc123",
    )
    assert len(state["fixed"]) == 1
    assert state["fixed"][0][0] == 7
    assert state["fixed"][0][1] is False
    # 回填的是 Release 现有说明/指向，不用调用方参数覆盖。
    assert state["fixed"][0][2] == "PhotonMap v9.9.9"
    assert state["fixed"][0][3] == "说明"
    assert state["fixed"][0][4] == "abc123"
    assert "已从预发布改为正式发布" in capsys.readouterr().out


def test_sync_gitee_only_reminds_without_flag(tmp_path, monkeypatch, capsys):
    """默认不开开关：仍只提醒，不擅自改远端状态。"""
    assets = make_assets(tmp_path)
    called = []

    class FakeApi:
        def releases(self):
            return [{"id": 7, "tag_name": "v9.9.9", "prerelease": True}]

        def set_prerelease(self, *args, **kwargs):
            called.append(True)

        def update_target(self, *args, **kwargs):
            called.append(True)

        def attachments(self, release_id):
            return [
                {"id": i + 10, "name": p.name, "size": p.stat().st_size}
                for i, p in enumerate(assets)
            ]

        def upload_asset(self, release_id, path):
            return {"id": 1, "name": path.name, "size": path.stat().st_size}

    monkeypatch.setattr(rs, "Gitee", lambda *args, **kwargs: FakeApi())
    rs.sync_gitee(rs.Runner(False, FAKE_TOKEN), make_cfg(),
                  "9.9.9", assets, "说明", "abc123")
    assert called == []
    assert "[提醒]" in capsys.readouterr().out


def test_sync_gitee_updates_target_commit_when_tag_moved(tmp_path, monkeypatch, capsys):
    """tag 被移动过（补了修复重新发版）时，要把 Release 的指向一起更新。

    不更新的后果：附件是新的、target_commitish 还指着旧提交，
    看着像发错了版本。
    """
    assets = make_assets(tmp_path)
    state = {"updated": []}

    class FakeApi:
        def releases(self):
            return [{
                "id": 7, "tag_name": "v9.9.9", "name": "PhotonMap v9.9.9",
                "body": "说明", "target_commitish": "oldcommit123",
                "prerelease": False,
            }]

        def update_target(self, release_id, *, tag, name, body, commit):
            state["updated"].append((release_id, tag, name, body, commit))

        def attachments(self, release_id):
            return [
                {"id": i + 10, "name": p.name, "size": p.stat().st_size}
                for i, p in enumerate(assets)
            ]

        def upload_asset(self, release_id, path):
            return {"id": 1, "name": path.name, "size": path.stat().st_size}

    monkeypatch.setattr(rs, "Gitee", lambda *args, **kwargs: FakeApi())
    rs.sync_gitee(
        rs.Runner(False, FAKE_TOKEN), make_cfg(),
        "9.9.9", assets, "说明", "newcommit456",
    )
    assert len(state["updated"]) == 1
    assert state["updated"][0][0] == 7
    assert state["updated"][0][1] == "v9.9.9"
    assert state["updated"][0][4] == "newcommit456"
    assert "目标提交已更新" in capsys.readouterr().out


def test_sync_gitee_keeps_target_when_commit_unchanged(tmp_path, monkeypatch):
    """指向本来就对时不要多发一次 PATCH。"""
    assets = make_assets(tmp_path)
    state = {"updated": []}

    class FakeApi:
        def releases(self):
            return [{
                "id": 7, "tag_name": "v9.9.9", "name": "PhotonMap v9.9.9",
                "body": "说明", "target_commitish": "abc123def456",
                "prerelease": False,
            }]

        def update_target(self, *args, **kwargs):
            state["updated"].append(kwargs)

        def attachments(self, release_id):
            return [
                {"id": i + 10, "name": p.name, "size": p.stat().st_size}
                for i, p in enumerate(assets)
            ]

        def upload_asset(self, release_id, path):
            return {"id": 1, "name": path.name, "size": path.stat().st_size}

    monkeypatch.setattr(rs, "Gitee", lambda *args, **kwargs: FakeApi())
    rs.sync_gitee(
        rs.Runner(False, FAKE_TOKEN), make_cfg(),
        "9.9.9", assets, "说明", "abc123def456",
    )
    assert state["updated"] == []


def test_sync_gitee_updates_body_when_notes_changed(tmp_path, monkeypatch, capsys):
    """说明变了也要更新：补了修复重新发版，说明里可能多写了几条。"""
    assets = make_assets(tmp_path)
    state = {"updated": []}

    class FakeApi:
        def releases(self):
            return [{
                "id": 7, "tag_name": "v9.9.9", "name": "PhotonMap v9.9.9",
                "body": "旧说明", "target_commitish": "abc123def456",
                "prerelease": False,
            }]

        def update_target(self, release_id, *, tag, name, body, commit):
            state["updated"].append((release_id, body, commit))

        def attachments(self, release_id):
            return [
                {"id": i + 10, "name": p.name, "size": p.stat().st_size}
                for i, p in enumerate(assets)
            ]

        def upload_asset(self, release_id, path):
            return {"id": 1, "name": path.name, "size": path.stat().st_size}

    monkeypatch.setattr(rs, "Gitee", lambda *args, **kwargs: FakeApi())
    rs.sync_gitee(
        rs.Runner(False, FAKE_TOKEN), make_cfg(),
        "9.9.9", assets, "新说明", "abc123def456",
    )
    assert len(state["updated"]) == 1
    assert state["updated"][0][1] == "新说明"
    # 指向没变，回填的还是原来的 commit
    assert state["updated"][0][2] == "abc123def456"
    assert "说明已更新" in capsys.readouterr().out


def test_upload_asset_builds_multipart(tmp_path, monkeypatch):
    captured = {}
    asset = tmp_path / "PhotonMap-9.9.9-win32-x64-portable.zip"
    asset.write_bytes(b"ZIP-BYTES")

    def fake_request(self, method, path, *, form=None, body=None, content_type=None):
        captured.update(method=method, body=body, content_type=content_type)
        return {"id": 1, "name": asset.name, "size": asset.stat().st_size}

    monkeypatch.setattr(rs.Gitee, "_request", fake_request)
    api = rs.Gitee(FAKE_TOKEN, "owner/repo", rs.Runner(False, FAKE_TOKEN))
    api.upload_asset(7, asset)
    assert captured["method"] == "POST"
    assert 'name="file"' in captured["body"].decode("utf-8")
    assert asset.name in captured["body"].decode("utf-8")
    assert b"ZIP-BYTES" in captured["body"]
    assert captured["content_type"].startswith("multipart/form-data; boundary=")


# --------------------------------------------------------------------------
# Gitee 同步的幂等
# --------------------------------------------------------------------------

def test_sync_gitee_skips_same_size_attachments(tmp_path, monkeypatch, capsys):
    assets = make_assets(tmp_path)
    fake = {"uploads": 0}

    class FakeApi:
        def releases(self):
            return [{"id": 7, "tag_name": "v9.9.9", "prerelease": False}]

        def attachments(self, release_id):
            return [
                {"id": i + 1, "name": p.name, "size": p.stat().st_size}
                for i, p in enumerate(assets)
            ]

        def upload_asset(self, release_id, path):
            fake["uploads"] += 1
            raise AssertionError("同名同大小不该重传")

    monkeypatch.setattr(rs, "Gitee", lambda *args, **kwargs: FakeApi())
    runner = rs.Runner(False, FAKE_TOKEN)
    rs.sync_gitee(runner, make_cfg(), "9.9.9", assets, "说明", "abc123")
    assert fake["uploads"] == 0
    assert "已存在且大小一致" in capsys.readouterr().out


def test_sync_gitee_creates_release_and_uploads(tmp_path, monkeypatch, capsys):
    assets = make_assets(tmp_path)
    state = {"created": None, "uploads": []}

    class FakeApi:
        def releases(self):
            return []

        def create_release(self, tag, title, body, commit):
            state["created"] = (tag, title, body, commit)
            return {"id": 99}

        def attachments(self, release_id):
            return []

        def upload_asset(self, release_id, path):
            state["uploads"].append(path.name)
            return {"id": 1, "name": path.name, "size": path.stat().st_size}

    monkeypatch.setattr(rs, "Gitee", lambda *args, **kwargs: FakeApi())
    runner = rs.Runner(False, FAKE_TOKEN)
    rs.sync_gitee(runner, make_cfg(), "9.9.9", assets, "说明", "abc123")
    assert state["created"][0] == "v9.9.9"
    assert state["uploads"] == [p.name for p in assets]
    assert "已创建 Gitee Release" in capsys.readouterr().out


def test_sync_gitee_force_replaces_existing(tmp_path, monkeypatch):
    assets = make_assets(tmp_path)
    state = {"deleted": [], "uploads": []}

    class FakeApi:
        def releases(self):
            return [{"id": 7, "tag_name": "v9.9.9", "prerelease": False}]

        def attachments(self, release_id):
            return [
                {"id": i + 10, "name": p.name, "size": p.stat().st_size}
                for i, p in enumerate(assets)
            ]

        def delete_attachment(self, release_id, attachment_id):
            state["deleted"].append(attachment_id)

        def upload_asset(self, release_id, path):
            state["uploads"].append(path.name)
            return {"id": 1, "name": path.name, "size": path.stat().st_size}

    monkeypatch.setattr(rs, "Gitee", lambda *args, **kwargs: FakeApi())
    rs.sync_gitee(rs.Runner(False, FAKE_TOKEN), make_cfg(force=True),
                  "9.9.9", assets, "说明", "abc123")
    assert state["deleted"] == [10, 11]
    assert state["uploads"] == [p.name for p in assets]


# --------------------------------------------------------------------------
# dry-run 端到端：零外部命令、零网络
# --------------------------------------------------------------------------

def test_main_dry_run_has_no_side_effects(tmp_path, monkeypatch, capsys):
    assets = make_assets(tmp_path)
    monkeypatch.setattr(rs, "check_version_consistency", lambda _v: None)
    monkeypatch.setattr(rs, "asset_paths", lambda _v: assets)
    monkeypatch.setattr(rs, "resolve_notes", lambda _v, _n, _t: ("说明", None))
    monkeypatch.setattr(rs, "preflight", lambda *_a, **_k: None)
    monkeypatch.setattr(rs, "_git", lambda *_a: "abc123")

    class FakeSubprocess:
        CompletedProcess = rs.subprocess.CompletedProcess

        @staticmethod
        def run(*_args, **_kwargs):
            raise AssertionError("dry-run 下不该执行任何外部命令")

    monkeypatch.setattr(rs, "subprocess", FakeSubprocess)
    assert rs.main(["--version", "9.9.9", "--dry-run"]) == 0
    output = capsys.readouterr().out
    assert "dry-run 结束" in output
    # 源码/tag 只推 GitHub；Gitee 源码靠 workflow，脚本只上传资产
    assert "推 main 到 origin(GitHub) → git push origin main" in output
    assert "git push gitee main" not in output
    assert "等待 GitHub workflow 把 tag v9.9.9 同步到 Gitee" in output
    assert "未做任何改动" in output


def test_main_dry_run_lists_both_assets(tmp_path, monkeypatch, capsys):
    assets = make_assets(tmp_path)
    monkeypatch.setattr(rs, "check_version_consistency", lambda _v: None)
    monkeypatch.setattr(rs, "asset_paths", lambda _v: assets)
    monkeypatch.setattr(rs, "resolve_notes", lambda _v, _n, _t: ("说明", None))
    monkeypatch.setattr(rs, "preflight", lambda *_a, **_k: None)
    monkeypatch.setattr(rs, "_git", lambda *_a: "abc123")

    class FakeSubprocess:
        CompletedProcess = rs.subprocess.CompletedProcess

        @staticmethod
        def run(*_args, **_kwargs):
            raise AssertionError("dry-run 下不该执行任何外部命令")

    monkeypatch.setattr(rs, "subprocess", FakeSubprocess)
    assert rs.main(["--version", "9.9.9", "--dry-run"]) == 0
    output = capsys.readouterr().out
    for path in assets:
        assert path.name in output


# --------------------------------------------------------------------------
# --skip-git 补跑已发布版本：不推源码时不要求 tag == HEAD
# --------------------------------------------------------------------------

def _fake_git_with_tag_behind_head(*args):
    return {
        ("rev-parse", "HEAD"): "head1234567890",
        ("rev-list", "-n", "1", "v9.9.9"): "tag0987654321",
    }.get(args, "")


def test_preflight_allows_tag_behind_head_when_skip_git(tmp_path, monkeypatch):
    """HEAD 越过 tag 后仍能补跑/复验；脚本本身是发版后才加的，场景真实存在。

    skip_origin_check=True：这里验的是 tag/HEAD 一致性，产物来源校验
    由 tests/test_origin_check.py 单独覆盖（它需要真的 zip 与 git 仓库）。
    """
    assets = make_assets(tmp_path)
    monkeypatch.setattr(rs, "_git", _fake_git_with_tag_behind_head)
    rs.preflight(
        make_cfg(skip_git=True, dry_run=True, skip_origin_check=True),
        "9.9.9", "v9.9.9", assets,
    )


def test_preflight_still_requires_tag_head_match_when_pushing(tmp_path, monkeypatch):
    assets = make_assets(tmp_path)
    monkeypatch.setattr(rs, "_git", _fake_git_with_tag_behind_head)
    with pytest.raises(rs.ReleaseSyncError, match="两者必须一致"):
        rs.preflight(
            make_cfg(skip_git=False, dry_run=True, skip_origin_check=True),
            "9.9.9", "v9.9.9", assets,
        )


def test_preflight_checks_asset_origin_by_default(tmp_path, monkeypatch):
    """产物来源校验默认开着 —— 不能因为新增字段忘了传就变成静默跳过。

    这里没造真的绿色版 zip，所以它必须**报错**（而不是默默通过）。
    """
    assets = make_assets(tmp_path)
    monkeypatch.setattr(rs, "_git", _fake_git_with_tag_behind_head)
    with pytest.raises(rs.ReleaseSyncError, match="产物来源校验失败"):
        rs.preflight(
            make_cfg(skip_git=True, dry_run=True),
            "9.9.9", "v9.9.9", assets,
        )


# --------------------------------------------------------------------------
# GitHub 侧幂等：已存在且 digest 一致时不重传 110MB
# --------------------------------------------------------------------------

def _digest_payload(assets, good=True):
    import hashlib
    import json
    return json.dumps({"assets": [
        {
            "name": path.name,
            "digest": "sha256:" + (
                hashlib.sha256(path.read_bytes()).hexdigest() if good else "0" * 64
            ),
        }
        for path in assets
    ]})


def test_sync_github_skips_upload_when_digests_match(tmp_path, capsys):
    assets = make_assets(tmp_path)
    uploads = []

    class FakeRunner(rs.Runner):
        def run(self, cmd, label, *, readonly=False, check=True):
            if cmd[:3] == ["gh", "release", "view"]:
                return rs.subprocess.CompletedProcess(
                    cmd, 0, stdout=_digest_payload(assets), stderr=""
                )
            if cmd[:3] == ["gh", "release", "upload"]:
                uploads.append(cmd)
            return rs.subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    rs.sync_github(FakeRunner(False, FAKE_TOKEN), make_cfg(),
                   "9.9.9", assets, "说明", None)
    assert uploads == []
    assert "已存在且 sha256 一致" in capsys.readouterr().out


def test_sync_github_reuploads_when_digest_differs(tmp_path):
    assets = make_assets(tmp_path)
    state = {"views": 0, "uploads": 0}

    class FakeRunner(rs.Runner):
        def run(self, cmd, label, *, readonly=False, check=True):
            if cmd[:3] == ["gh", "release", "view"]:
                state["views"] += 1
                # 第一次查 Release，第二次读到不一致，上传后第三次读到一致。
                return rs.subprocess.CompletedProcess(
                    cmd, 0, stdout=_digest_payload(assets, good=state["views"] >= 3),
                    stderr="",
                )
            if cmd[:3] == ["gh", "release", "upload"]:
                state["uploads"] += 1
            return rs.subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    rs.sync_github(FakeRunner(False, FAKE_TOKEN), make_cfg(),
                   "9.9.9", assets, "说明", None)
    assert state["uploads"] == 1
    assert state["views"] == 3


# --------------------------------------------------------------------------
# 令牌发现
# --------------------------------------------------------------------------

def test_discover_token_prefers_process_env(monkeypatch):
    """进程环境变量优先级最高：本次调用显式给的令牌优先于系统里存的。"""
    monkeypatch.setenv(rs.TOKEN_ENV, "ENV_TOKEN")
    monkeypatch.setattr(rs, "_token_from_credential_manager", lambda: "CRED_TOKEN")
    monkeypatch.setattr(rs, "_token_from_registry", lambda: "REG_TOKEN")
    monkeypatch.setattr(rs, "_token_from_file", lambda: "FILE_TOKEN")
    token, source = rs.discover_token()
    assert token == "ENV_TOKEN"
    assert source == rs.TOKEN_SOURCE_ENV


def test_discover_token_falls_back_through_sources(monkeypatch):
    """环境变量没有时依次回落到凭据管理器、注册表、文件。"""
    monkeypatch.delenv(rs.TOKEN_ENV, raising=False)
    monkeypatch.setattr(rs, "_token_from_credential_manager", lambda: "CRED_TOKEN")
    monkeypatch.setattr(rs, "_token_from_registry", lambda: "")
    monkeypatch.setattr(rs, "_token_from_file", lambda: "")
    token, source = rs.discover_token()
    assert token == "CRED_TOKEN"
    assert source == rs.TOKEN_SOURCE_CRED

    monkeypatch.setattr(rs, "_token_from_credential_manager", lambda: "")
    monkeypatch.setattr(rs, "_token_from_registry", lambda: "REG_TOKEN")
    token, source = rs.discover_token()
    assert token == "REG_TOKEN"
    assert source == rs.TOKEN_SOURCE_REGISTRY

    monkeypatch.setattr(rs, "_token_from_registry", lambda: "")
    monkeypatch.setattr(rs, "_token_from_file", lambda: "FILE_TOKEN")
    token, source = rs.discover_token()
    assert token == "FILE_TOKEN"
    assert source == rs.TOKEN_SOURCE_FILE


def test_discover_token_returns_empty_when_none(monkeypatch):
    monkeypatch.delenv(rs.TOKEN_ENV, raising=False)
    monkeypatch.setattr(rs, "_token_from_credential_manager", lambda: "")
    monkeypatch.setattr(rs, "_token_from_registry", lambda: "")
    monkeypatch.setattr(rs, "_token_from_file", lambda: "")
    assert rs.discover_token() == ("", "")


def test_credential_host_is_not_gitee_com():
    """专属条目名不能是 gitee.com —— 那个 host 下有用户自己的密码条目。"""
    assert rs.CRED_HOST != "gitee.com"
    assert "photonmap" in rs.CRED_HOST


def test_credential_manager_read_pins_manager_helper(monkeypatch):
    """读凭据必须显式只走 manager helper。

    用户全局 gitconfig 里有 `credential.helper store`，它优先于 manager，
    会命中 ~/.git-credentials 里的明文 —— 读令牌不能走那条路。
    """
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        return rs.subprocess.CompletedProcess(cmd, 0, stdout="password=OK\n", stderr="")

    monkeypatch.setattr(rs.subprocess, "run", fake_run)
    assert rs._token_from_credential_manager() == "OK"
    cmd = seen["cmd"]
    assert "credential.helper=" in cmd
    assert "credential.helper=manager" in cmd
    assert "approve" not in cmd


def test_store_token_uses_cmdkey_not_git_approve(monkeypatch):
    """写凭据必须用 cmdkey，不能用 git credential approve。

    approve 会写进 ~/.git-credentials（明文），令牌就裸躺在磁盘上。
    """
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        return rs.subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(rs.subprocess, "run", fake_run)
    monkeypatch.setattr(rs.os, "name", "nt")
    assert rs.store_token_in_credential_manager("SECRET") is True
    assert seen["cmd"][0] == "cmdkey"
    assert "/generic:git:https://" + rs.CRED_HOST in seen["cmd"]
    assert "/pass:SECRET" in seen["cmd"]


# --------------------------------------------------------------------------
# 令牌发现
# --------------------------------------------------------------------------

def test_discover_token_prefers_process_env(monkeypatch):
    """进程环境变量优先级最高：本次调用显式给的令牌优先于系统里存的。"""
    monkeypatch.setenv(rs.TOKEN_ENV, "ENV_TOKEN")
    monkeypatch.setattr(rs, "_token_from_credential_manager", lambda: "CRED_TOKEN")
    monkeypatch.setattr(rs, "_token_from_registry", lambda: "REG_TOKEN")
    monkeypatch.setattr(rs, "_token_from_file", lambda: "FILE_TOKEN")
    token, source = rs.discover_token()
    assert token == "ENV_TOKEN"
    assert source == rs.TOKEN_SOURCE_ENV


def test_discover_token_falls_back_through_sources(monkeypatch):
    """环境变量没有时依次回落到凭据管理器、注册表、文件。"""
    monkeypatch.delenv(rs.TOKEN_ENV, raising=False)
    monkeypatch.setattr(rs, "_token_from_credential_manager", lambda: "CRED_TOKEN")
    monkeypatch.setattr(rs, "_token_from_registry", lambda: "")
    monkeypatch.setattr(rs, "_token_from_file", lambda: "")
    token, source = rs.discover_token()
    assert token == "CRED_TOKEN"
    assert source == rs.TOKEN_SOURCE_CRED

    monkeypatch.setattr(rs, "_token_from_credential_manager", lambda: "")
    monkeypatch.setattr(rs, "_token_from_registry", lambda: "REG_TOKEN")
    token, source = rs.discover_token()
    assert token == "REG_TOKEN"
    assert source == rs.TOKEN_SOURCE_REGISTRY

    monkeypatch.setattr(rs, "_token_from_registry", lambda: "")
    monkeypatch.setattr(rs, "_token_from_file", lambda: "FILE_TOKEN")
    token, source = rs.discover_token()
    assert token == "FILE_TOKEN"
    assert source == rs.TOKEN_SOURCE_FILE


def test_discover_token_returns_empty_when_none(monkeypatch):
    monkeypatch.delenv(rs.TOKEN_ENV, raising=False)
    monkeypatch.setattr(rs, "_token_from_credential_manager", lambda: "")
    monkeypatch.setattr(rs, "_token_from_registry", lambda: "")
    monkeypatch.setattr(rs, "_token_from_file", lambda: "")
    assert rs.discover_token() == ("", "")


def test_credential_host_is_not_gitee_com():
    """专属条目名不能是 gitee.com —— 那个 host 下有用户自己的密码条目。"""
    assert rs.CRED_HOST != "gitee.com"
    assert "photonmap" in rs.CRED_HOST


def test_credential_manager_read_pins_manager_helper(monkeypatch):
    """读凭据必须显式只走 manager helper。

    用户全局 gitconfig 里有 `credential.helper store`，它优先于 manager，
    会命中 ~/.git-credentials 里的明文 —— 读令牌不能走那条路。
    """
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        return rs.subprocess.CompletedProcess(cmd, 0, stdout="password=OK\n", stderr="")

    monkeypatch.setattr(rs.subprocess, "run", fake_run)
    assert rs._token_from_credential_manager() == "OK"
    cmd = seen["cmd"]
    assert "credential.helper=" in cmd
    assert "credential.helper=manager" in cmd
    assert "approve" not in cmd


def test_store_token_uses_cmdkey_not_git_approve(monkeypatch):
    """写凭据必须用 cmdkey，不能用 git credential approve。

    approve 会写进 ~/.git-credentials（明文），令牌就裸躺在磁盘上。
    """
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        return rs.subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(rs.subprocess, "run", fake_run)
    monkeypatch.setattr(rs.os, "name", "nt")
    assert rs.store_token_in_credential_manager("SECRET") is True
    assert seen["cmd"][0] == "cmdkey"
    assert "/generic:git:https://" + rs.CRED_HOST in seen["cmd"]
    assert "/pass:SECRET" in seen["cmd"]


def test_dry_run_does_not_touch_credential_manager(monkeypatch):
    """dry-run 必须完全离线：不查凭据管理器（那会起 git 子进程）。

    discover_token() 会调 `git credential fill`，dry-run 的约定是
    「不执行任何外部命令」，所以 dry-run 只读环境变量。
    """
    def boom():
        raise AssertionError("dry-run 下不该查凭据管理器")

    monkeypatch.delenv(rs.TOKEN_ENV, raising=False)
    monkeypatch.setattr(rs, "_token_from_credential_manager", boom)
    monkeypatch.setattr(rs, "_token_from_registry", boom)
    monkeypatch.setattr(rs, "_token_from_file", boom)
    monkeypatch.setattr(rs, "check_version_consistency", lambda _v: None)
    monkeypatch.setattr(rs, "asset_paths", lambda _v: [])
    monkeypatch.setattr(rs, "resolve_notes", lambda _v, _n, _t: ("说明", None))
    monkeypatch.setattr(rs, "preflight", lambda *_a, **_k: None)
    monkeypatch.setattr(rs, "_git", lambda *_a: "abc123")

    class FakeSubprocess:
        CompletedProcess = rs.subprocess.CompletedProcess

        @staticmethod
        def run(*_args, **_kwargs):
            raise AssertionError("dry-run 下不该执行任何外部命令")

    monkeypatch.setattr(rs, "subprocess", FakeSubprocess)
    assert rs.main(["--version", "9.9.9", "--dry-run"]) == 0


# --------------------------------------------------------------------------
# --delete-gitee-asset：清理误传附件
# --------------------------------------------------------------------------

class FakeDeleteApi:
    """替身：给删附件用的假 Gitee API，记录所有 DELETE 调用。"""

    def __init__(self, release_id=1412482, attachments=None, gone_after_delete=True):
        self.release_id = release_id
        self._attachments = list(attachments or [])
        self._gone = gone_after_delete
        self.deleted: list[int] = []
        self.queries: list[str] = []

    def release_by_tag(self, tag):
        self.queries.append(tag)
        return {"id": self.release_id, "tag_name": tag}

    def attachments(self, _release_id):
        return list(self._attachments)

    def delete_attachment(self, _release_id, attachment_id):
        self.deleted.append(attachment_id)
        if self._gone:
            self._attachments = [
                a for a in self._attachments if a["id"] != attachment_id
            ]


def _patch_delete_api(monkeypatch, fake):
    monkeypatch.setattr(rs, "Gitee", lambda *_a, **_k: fake)


def test_删附件_默认只预览不发DELETE(monkeypatch, capsys):
    fake = FakeDeleteApi(attachments=[{"id": 3998739, "name": "误传.kml", "size": 4178}])
    _patch_delete_api(monkeypatch, fake)

    rc = rs.delete_gitee_asset("0.2.1", "误传.kml", "owner/repo", FAKE_TOKEN, confirm=False)

    assert rc == 0
    assert fake.deleted == []
    out = capsys.readouterr().out
    assert "仅预览" in out and "3998739" in out


def test_删附件_确认后发DELETE并复查(monkeypatch, capsys):
    fake = FakeDeleteApi(attachments=[{"id": 3998739, "name": "误传.kml", "size": 4178}])
    _patch_delete_api(monkeypatch, fake)

    rc = rs.delete_gitee_asset("0.2.1", "误传.kml", "owner/repo", FAKE_TOKEN, confirm=True)

    assert rc == 0
    assert fake.deleted == [3998739]
    assert "复查通过" in capsys.readouterr().out


def test_删附件_拒绝删除正式发布资产(monkeypatch, capsys):
    """护栏：不能把 Setup.exe / portable.zip 误当成清理对象删掉。"""
    fake = FakeDeleteApi()
    _patch_delete_api(monkeypatch, fake)

    official = "PhotonMap_Setup_0.2.1.exe"
    rc = rs.delete_gitee_asset("0.2.1", official, "owner/repo", FAKE_TOKEN, confirm=True)

    assert rc == 1
    assert fake.deleted == []
    assert "拒绝删除" in capsys.readouterr().err


def test_删附件_同名多个时拒绝避免误删(monkeypatch, capsys):
    fake = FakeDeleteApi(attachments=[
        {"id": 1, "name": "误传.kml", "size": 4178},
        {"id": 2, "name": "误传.kml", "size": 4178},
    ])
    _patch_delete_api(monkeypatch, fake)

    rc = rs.delete_gitee_asset("0.2.1", "误传.kml", "owner/repo", FAKE_TOKEN, confirm=True)

    assert rc == 1
    assert fake.deleted == []
    assert "同名" in capsys.readouterr().err


def test_删附件_按tag直接查不走分页列表(monkeypatch):
    """releases() 只返回第一页，老版本查不到 —— 必须用 tags 接口。"""
    assert hasattr(rs.Gitee, "release_by_tag")
    fake = FakeDeleteApi(attachments=[{"id": 7, "name": "误传.kml", "size": 1}])
    _patch_delete_api(monkeypatch, fake)

    rs.delete_gitee_asset("0.2.1", "误传.kml", "owner/repo", FAKE_TOKEN, confirm=False)

    assert fake.queries == ["v0.2.1"]


def test_删附件_删除后仍能查到则报错(monkeypatch):
    fake = FakeDeleteApi(
        attachments=[{"id": 7, "name": "误传.kml", "size": 1}],
        gone_after_delete=False,
    )
    _patch_delete_api(monkeypatch, fake)

    rc = rs.delete_gitee_asset("0.2.1", "误传.kml", "owner/repo", FAKE_TOKEN, confirm=True)

    assert rc == 1
    assert fake.deleted == [7]


def test_删附件_缺令牌直接失败(monkeypatch, capsys):
    fake = FakeDeleteApi()
    _patch_delete_api(monkeypatch, fake)

    rc = rs.delete_gitee_asset("0.2.1", "误传.kml", "owner/repo", "", confirm=True)

    assert rc == 1
    assert fake.deleted == []


# --------------------------------------------------------------------------
# --delete-gitee-asset：清理误传附件
# --------------------------------------------------------------------------

class FakeDeleteApi:
    """替身：给删附件用的假 Gitee API，记录所有 DELETE 调用。"""

    def __init__(self, release_id=1412482, attachments=None, gone_after_delete=True):
        self.release_id = release_id
        self._attachments = list(attachments or [])
        self._gone = gone_after_delete
        self.deleted: list[int] = []
        self.queries: list[str] = []

    def release_by_tag(self, tag):
        self.queries.append(tag)
        return {"id": self.release_id, "tag_name": tag}

    def attachments(self, _release_id):
        return list(self._attachments)

    def delete_attachment(self, _release_id, attachment_id):
        self.deleted.append(attachment_id)
        if self._gone:
            self._attachments = [
                a for a in self._attachments if a["id"] != attachment_id
            ]


def _patch_delete_api(monkeypatch, fake):
    monkeypatch.setattr(rs, "Gitee", lambda *_a, **_k: fake)


def test_删附件_默认只预览不发DELETE(monkeypatch, capsys):
    fake = FakeDeleteApi(attachments=[{"id": 3998739, "name": "误传.kml", "size": 4178}])
    _patch_delete_api(monkeypatch, fake)

    rc = rs.delete_gitee_asset("0.2.1", "误传.kml", "owner/repo", FAKE_TOKEN, confirm=False)

    assert rc == 0
    assert fake.deleted == []
    out = capsys.readouterr().out
    assert "仅预览" in out and "3998739" in out


def test_删附件_确认后发DELETE并复查(monkeypatch, capsys):
    fake = FakeDeleteApi(attachments=[{"id": 3998739, "name": "误传.kml", "size": 4178}])
    _patch_delete_api(monkeypatch, fake)

    rc = rs.delete_gitee_asset("0.2.1", "误传.kml", "owner/repo", FAKE_TOKEN, confirm=True)

    assert rc == 0
    assert fake.deleted == [3998739]
    assert "复查通过" in capsys.readouterr().out


def test_删附件_拒绝删除正式发布资产(monkeypatch, capsys):
    """护栏：不能把 Setup.exe / portable.zip 误当成清理对象删掉。"""
    fake = FakeDeleteApi()
    _patch_delete_api(monkeypatch, fake)

    official = "PhotonMap_Setup_0.2.1.exe"
    rc = rs.delete_gitee_asset("0.2.1", official, "owner/repo", FAKE_TOKEN, confirm=True)

    assert rc == 1
    assert fake.deleted == []
    assert "拒绝删除" in capsys.readouterr().err


def test_删附件_同名多个时拒绝避免误删(monkeypatch, capsys):
    fake = FakeDeleteApi(attachments=[
        {"id": 1, "name": "误传.kml", "size": 4178},
        {"id": 2, "name": "误传.kml", "size": 4178},
    ])
    _patch_delete_api(monkeypatch, fake)

    rc = rs.delete_gitee_asset("0.2.1", "误传.kml", "owner/repo", FAKE_TOKEN, confirm=True)

    assert rc == 1
    assert fake.deleted == []
    assert "同名" in capsys.readouterr().err


def test_删附件_按tag直接查不走分页列表(monkeypatch):
    """releases() 只返回第一页，老版本查不到 —— 必须用 tags 接口。"""
    assert hasattr(rs.Gitee, "release_by_tag")
    fake = FakeDeleteApi(attachments=[{"id": 7, "name": "误传.kml", "size": 1}])
    _patch_delete_api(monkeypatch, fake)

    rs.delete_gitee_asset("0.2.1", "误传.kml", "owner/repo", FAKE_TOKEN, confirm=False)

    assert fake.queries == ["v0.2.1"]


def test_删附件_删除后仍能查到则报错(monkeypatch):
    fake = FakeDeleteApi(
        attachments=[{"id": 7, "name": "误传.kml", "size": 1}],
        gone_after_delete=False,
    )
    _patch_delete_api(monkeypatch, fake)

    rc = rs.delete_gitee_asset("0.2.1", "误传.kml", "owner/repo", FAKE_TOKEN, confirm=True)

    assert rc == 1
    assert fake.deleted == [7]


def test_删附件_缺令牌直接失败(monkeypatch, capsys):
    fake = FakeDeleteApi()
    _patch_delete_api(monkeypatch, fake)

    rc = rs.delete_gitee_asset("0.2.1", "误传.kml", "owner/repo", "", confirm=True)

    assert rc == 1
    assert fake.deleted == []


# --------------------------------------------------------------------------
# 只推 GitHub + 等 Gitee tag 自动同步（2026-12-13 约定）
# --------------------------------------------------------------------------

def test_sync_git_only_pushes_origin(monkeypatch):
    calls = []

    class Recorder:
        def run(self, cmd, label, **_kwargs):
            calls.append(cmd)
            return rs.subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    rs.sync_git(Recorder(), "0.2.16")

    assert calls == [
        ["git", "push", "origin", "main"],
        ["git", "push", "origin", "v0.2.16"],
    ]
    assert all("gitee" not in cmd for cmd in calls)


def test_wait_for_gitee_tag_dry_run_no_subprocess(monkeypatch):
    """dry-run 只列计划，绝不执行外部命令。"""
    class NoExternal:
        CompletedProcess = rs.subprocess.CompletedProcess

        @staticmethod
        def run(*_args, **_kwargs):
            raise AssertionError("等待 Gitee tag 时 dry-run 不该起子进程")

    monkeypatch.setattr(rs, "subprocess", NoExternal)
    runner = rs.Runner(dry_run=True, token=FAKE_TOKEN)
    rs.wait_for_gitee_tag(runner, "0.2.16")
    assert any("v0.2.16" in p for p in runner.planned)


class _StubbingRunner:
    """runner.run 的可编程替身：按调用次序返回预设 stdout。"""

    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.queries = []
        self.ok_messages = []
        self.dry_run = False
        self.token = FAKE_TOKEN

    def run(self, cmd, label, **kwargs):
        self.queries.append((list(cmd), kwargs))
        out = self.outputs.pop(0) if self.outputs else ""
        return rs.subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    def say(self, message):
        pass

    def ok(self, message):
        self.ok_messages.append(message)


def test_wait_for_gitee_tag_polls_until_present(monkeypatch):
    ref = "refs/tags/v0.2.16"
    stub = _StubbingRunner([
        "",  # 第一次还没同步
        f"abc123\t{ref}\n",  # 第二次出现
    ])
    sleeps = []
    monkeypatch.setattr(rs.time, "sleep", lambda s: sleeps.append(s))
    rs.wait_for_gitee_tag(stub, "0.2.16", timeout=100, interval=7)

    assert len(stub.queries) == 2
    assert stub.queries[0][0] == ["git", "ls-remote", "--tags", "gitee", ref]
    assert stub.queries[0][1].get("readonly") is True
    assert sleeps == [7]
    assert stub.ok_messages and "v0.2.16" in stub.ok_messages[-1]


def test_wait_for_gitee_tag_times_out(monkeypatch):
    stub = _StubbingRunner(["", "", ""])
    monkeypatch.setattr(rs.time, "sleep", lambda _s: None)
    # deadline 立即到：timeout=0，第一次查不到就超时
    with pytest.raises(rs.ReleaseSyncError, match="Gitee 仍没有 tag v0.2.16"):
        rs.wait_for_gitee_tag(stub, "0.2.16", timeout=0, interval=1)


# --------------------------------------------------------------------------
# 攒着推送：发版前把未推送提交显式报出来（2026-12-13 约定）
# --------------------------------------------------------------------------

def test_pending_commits_lists_local_only(monkeypatch):
    calls = []

    def fake_git(*args):
        calls.append(args)
        return "aaa1111 提交一\n\nbbb2222 提交二\n"

    monkeypatch.setattr(rs, "_git", fake_git)
    assert rs.pending_commits() == ["aaa1111 提交一", "bbb2222 提交二"]
    assert calls == [("log", "--oneline", "--no-decorate", "origin/main..HEAD")]


def test_pending_commits_empty_when_origin_ref_missing(monkeypatch):
    """origin/main 不存在时 _git 返回空串，不能炸也不能误报。"""
    monkeypatch.setattr(rs, "_git", lambda *_a: "")
    assert rs.pending_commits() == []


def test_dry_run_reports_pending_commits(monkeypatch, capsys):
    """发版预览里必须能看到攒着没推的提交，才好决定要不要跟 release 一起推。"""
    monkeypatch.setenv(rs.TOKEN_ENV, FAKE_TOKEN)
    monkeypatch.setattr(rs, "check_version_consistency", lambda _v: None)
    monkeypatch.setattr(rs, "asset_paths", lambda _v: [])
    monkeypatch.setattr(rs, "resolve_notes", lambda _v, _n, _t: ("说明", None))
    monkeypatch.setattr(rs, "preflight", lambda *_a, **_k: None)
    monkeypatch.setattr(rs, "_git", lambda *_a: "abc123")
    monkeypatch.setattr(rs, "pending_commits", lambda: ["1111 甲", "2222 乙"])
    for name in ("sync_git", "sync_github", "wait_for_gitee_tag",
                 "sync_gitee", "verify_gitee"):
        monkeypatch.setattr(rs, name, lambda *_a, _n=name, **_k: None)

    assert rs.main(["--version", "9.9.9", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "待推送：本地有 2 个提交" in out
    assert "1111 甲" in out and "2222 乙" in out


# --------------------------------------------------------------------------
# 攒着推送：发版前把未推送提交显式报出来（2026-12-13 约定）
# --------------------------------------------------------------------------

def test_pending_commits_lists_local_only(monkeypatch):
    calls = []

    def fake_git(*args):
        calls.append(args)
        return "aaa1111 提交一\n\nbbb2222 提交二\n"

    monkeypatch.setattr(rs, "_git", fake_git)
    assert rs.pending_commits() == ["aaa1111 提交一", "bbb2222 提交二"]
    assert calls == [("log", "--oneline", "--no-decorate", "origin/main..HEAD")]


def test_pending_commits_empty_when_origin_ref_missing(monkeypatch):
    """origin/main 不存在时 _git 返回空串，不能炸也不能误报。"""
    monkeypatch.setattr(rs, "_git", lambda *_a: "")
    assert rs.pending_commits() == []


def test_dry_run_reports_pending_commits(monkeypatch, capsys):
    """发版预览里必须能看到攒着没推的提交，才好决定要不要跟 release 一起推。"""
    monkeypatch.setenv(rs.TOKEN_ENV, FAKE_TOKEN)
    monkeypatch.setattr(rs, "check_version_consistency", lambda _v: None)
    monkeypatch.setattr(rs, "asset_paths", lambda _v: [])
    monkeypatch.setattr(rs, "resolve_notes", lambda _v, _n, _t: ("说明", None))
    monkeypatch.setattr(rs, "preflight", lambda *_a, **_k: None)
    monkeypatch.setattr(rs, "_git", lambda *_a: "abc123")
    monkeypatch.setattr(rs, "pending_commits", lambda: ["1111 甲", "2222 乙"])
    for name in ("sync_git", "sync_github", "wait_for_gitee_tag",
                 "sync_gitee", "verify_gitee"):
        monkeypatch.setattr(rs, name, lambda *_a, _n=name, **_k: None)

    assert rs.main(["--version", "9.9.9", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "待推送：本地有 2 个提交" in out
    assert "1111 甲" in out and "2222 乙" in out
