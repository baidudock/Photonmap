# -*- coding: utf-8 -*-
"""产物来源校验：发布的包必须来自 tag 指向的那个提交。

**为什么要有这道关**：2026-12-09 真的出过事 —— 另一个会话为了验证自己
新写的测试，在 `shell.js` 里**故意注入了一个 bug**（注释写着「BUG 模拟」）。
这边在它提交之前打了包，把那份**带 bug 的未提交版本**装进了产物；
随后对方提交并撤销了 bug，工作区又变干净 —— 事后完全看不出来。

**比对基准必须是 tag，不是工作区**：工作区正是「出问题」的那个版本，
拿它当基准等于没查。tag 才是这个发布物声称对应的代码。

这些测试全离线：在 tmp_path 里造一个真的 git 仓库（git init + commit），
不碰真实仓库、不联网、不依赖 git 用户名（用 -c user.name 临时指定）。
"""

from __future__ import annotations

import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import check_templates as ct  # noqa: E402
import release_sync as rs  # noqa: E402


TEMPLATE_REL = "photonmap/templates"
TEMPLATES = {
    "shell.js": b"const a = 1;\n",
    "shell.html": b"<html>ok</html>\n",
    "vendor/leaflet.css": b"/* leaflet */\n",
}


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=t@example.com",
         "-c", "commit.gpgsign=false", *args],
        cwd=repo, capture_output=True, text=True, encoding="utf-8",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {args} 失败：{proc.stderr}")
    return proc.stdout


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """一个只含 photonmap/templates/ 的真 git 仓库，已提交一次。"""
    root = tmp_path / "repo"
    (root / TEMPLATE_REL).mkdir(parents=True)
    for rel, data in TEMPLATES.items():
        path = root / TEMPLATE_REL / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "init")
    return root


def _copy_out(repo: Path, dest: Path, *, dirty: bool = False) -> Path:
    """把 repo 里的 templates 复制成一份「打包副本」。

    dirty=True 时改一个文件 —— 模拟「产物里混进了未提交的改动」。
    """
    out = dest / "templates"
    out.mkdir(parents=True, exist_ok=True)
    for rel, data in TEMPLATES.items():
        path = out / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    if dirty:
        (out / "shell.js").write_bytes("const a = 1; /* BUG 模拟 */\n".encode("utf-8"))
    return out


# ------------------------------------------------------------------ HEAD 比对


def test_copy_matching_head_passes(repo, tmp_path):
    copy = _copy_out(repo, tmp_path / "dist")
    assert ct.check_dist_against_head(copy, "HEAD", repo_root=repo) == []


def test_uncommitted_change_in_copy_is_reported(repo, tmp_path):
    """这正是 2026-12-09 那次事故的形态：产物比 HEAD 多了一处未提交的改动。"""
    copy = _copy_out(repo, tmp_path / "dist", dirty=True)
    issues = ct.check_dist_against_head(copy, "HEAD", repo_root=repo)
    assert len(issues) == 1
    assert "shell.js" in issues[0]
    assert "HEAD" in issues[0]


def test_copy_missing_file_is_reported(repo, tmp_path):
    copy = _copy_out(repo, tmp_path / "dist")
    (copy / "shell.js").unlink()
    issues = ct.check_dist_against_head(copy, "HEAD", repo_root=repo)
    assert any("shell.js" in i and "缺少" in i for i in issues)


def test_copy_extra_file_is_reported(repo, tmp_path):
    copy = _copy_out(repo, tmp_path / "dist")
    (copy / "stale.js").write_bytes("/* 旧产物残留 */".encode("utf-8"))
    issues = ct.check_dist_against_head(copy, "HEAD", repo_root=repo)
    assert any("stale.js" in i and "多出" in i for i in issues)


def test_other_ref_is_compared_not_head(repo, tmp_path):
    """--head-ref 可以比别的 ref；比错的 ref 就要报出来。

    v1 指向第一次提交（shell.js 是 `const a = 1;`），HEAD 是第二次提交
    （`const a = 2;`）。副本里放的是 **v1 的内容**，所以比 v1 通过、
    比 HEAD 就必须报差异 —— 证明查的确实是指定的 ref，不是无脑用 HEAD。
    """
    _git(repo, "tag", "v1")
    # 提交第二次改动后，HEAD 变了，v1 还是老内容
    (repo / TEMPLATE_REL / "shell.js").write_bytes(b"const a = 2;\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "second")

    copy = _copy_out(repo, tmp_path / "dist")
    # 副本放 v1 的内容（第一次提交时的样子）
    (copy / "shell.js").write_bytes(b"const a = 1;\n")

    assert ct.check_dist_against_head(copy, "v1", repo_root=repo) == []
    issues = ct.check_dist_against_head(copy, "HEAD", repo_root=repo)
    assert any("shell.js" in i for i in issues)


def test_missing_dist_dir_is_reported(tmp_path):
    issues = ct.check_dist_against_head(tmp_path / "nope", "HEAD")
    assert len(issues) == 1
    assert "不存在" in issues[0]


def test_unknown_ref_does_not_crash(repo, tmp_path):
    """ref 不存在时要报错，不能抛异常把调用方打挂。"""
    copy = _copy_out(repo, tmp_path / "dist")
    issues = ct.check_dist_against_head(copy, "no-such-ref", repo_root=repo)
    assert issues and "读不到" in issues[0]


# ------------------------------------------------------------------ 行尾处理


def test_crlf_in_text_is_treated_as_equal(repo, tmp_path):
    """文本文件的行尾差异不算内容差异。

    .gitattributes 把文本固定成 eol=lf，但 PyInstaller 从工作区复制过来
    的可能是 CRLF —— 不归一化的话每个文本文件都会误报。
    """
    copy = _copy_out(repo, tmp_path / "dist")
    (copy / "shell.js").write_bytes(b"const a = 1;\r\n")
    assert ct.check_dist_against_head(copy, "HEAD", repo_root=repo) == []


def test_binary_difference_is_reported(repo, tmp_path):
    """二进制文件不能忽略任何字节差异。"""
    copy = _copy_out(repo, tmp_path / "dist")
    (copy / "vendor" / "leaflet.css").write_bytes(b"/* leaflet */X")
    issues = ct.check_dist_against_head(copy, "HEAD", repo_root=repo)
    assert issues


# ------------------------------------------------------------------ 发版脚本侧


def _make_zip(repo: Path, zip_path: Path, *, dirty: bool = False) -> Path:
    """造一个「绿色版 zip」，结构与真实产物一致。"""
    base = "PhotonMap/_internal/" + TEMPLATE_REL
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel, data in TEMPLATES.items():
            if dirty and rel == "shell.js":
                data = "const a = 1; /* BUG 模拟 */\n".encode("utf-8")
            zf.writestr(f"{base}/{rel}", data)
    return zip_path


def test_check_asset_origin_passes_for_matching_zip(repo, tmp_path, monkeypatch):
    zip_path = _make_zip(repo, tmp_path / "PhotonMap-0.2.10-win32-x64-portable.zip")
    monkeypatch.setattr(rs, "DIST", tmp_path)
    monkeypatch.setattr(rs, "TMP", tmp_path / "tmp")
    (tmp_path / "tmp").mkdir(exist_ok=True)
    # check_asset_origin 用的是 check_templates 的 git 读取，走的是模块级 ROOT
    assert rs.check_asset_origin("0.2.10", "HEAD", repo_root=repo) == []


def test_check_asset_origin_reports_dirty_zip(repo, tmp_path, monkeypatch):
    zip_path = _make_zip(
        repo, tmp_path / "PhotonMap-0.2.10-win32-x64-portable.zip", dirty=True
    )
    monkeypatch.setattr(rs, "DIST", tmp_path)
    monkeypatch.setattr(rs, "TMP", tmp_path / "tmp")
    (tmp_path / "tmp").mkdir(exist_ok=True)
    issues = rs.check_asset_origin("0.2.10", "HEAD", repo_root=repo)
    assert len(issues) == 1
    assert "shell.js" in issues[0]


def test_check_asset_origin_reports_missing_zip(tmp_path, monkeypatch):
    monkeypatch.setattr(rs, "DIST", tmp_path)
    monkeypatch.setattr(rs, "TMP", tmp_path / "tmp")
    (tmp_path / "tmp").mkdir(exist_ok=True)
    issues = rs.check_asset_origin("0.2.10", "HEAD", repo_root=repo)
    assert issues and "找不到绿色版" in issues[0]
