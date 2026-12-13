# -*- coding: utf-8 -*-
"""把已构建好的 PhotonMap 版本一键同步到 GitHub 与 Gitee。

源码/tag 只推 GitHub（origin）；Gitee 的源码/tag 由
.github/workflows/sync-gitee.yml 在每次 push 后（及每日定时）自动镜像。
本脚本负责：GitHub Release + 两端资产上传 + Gitee Release（资产 workflow 不管）。
建 Gitee Release 前会等 workflow 把 tag 同步到 Gitee（只读轮询，有超时）。

职责边界：本脚本只负责「同步」，不改版本号、不构建产物。
发版前请先完成：改四处版本号 → 提交 → 打 v<版本> tag → 用 build_exe.ps1 与
packaging/build_installer.ps1 产出 dist 下两个包 → 写 tmp/release_notes_v<版本>.md
（可选，缺了会依据 git log 生成一份简版说明）。

用法（Windows）：

    set GITEE_TOKEN=<你的 Gitee 私人令牌>
    .venv\\Scripts\\python.exe tools\\release_sync.py --version 0.2.1 --dry-run
    .venv\\Scripts\\python.exe tools\\release_sync.py --version 0.2.1

只发某一端时用 --skip-github / --skip-gitee；--skip-git 跳过推源码/tag
（补跑已发布版本、HEAD 已越过 tag 时用，此时不要求 tag == HEAD）。

安全约定：
  * 令牌按「进程环境变量 → Windows 凭据管理器 → 用户级注册表环境变量 →
    tmp/.gitee_token」的顺序自动发现，任何一处都不需要用户重复授权；
  * 令牌不写进仓库、不进命令行参数、不进日志；所有对外输出都经 redact() 脱敏；
  * 用标准库 urllib 在进程内发请求，不调 curl —— 令牌不会出现在系统进程列表里。
  * 因此脚本里不能出现任何真实令牌；示例一律用占位符。

幂等约定：重跑安全。已存在的 Release 不重建；GitHub 资产 sha256 一致则跳过上传
（不一致才 --clobber 覆盖）；Gitee 同名且大小一致的附件直接跳过（--force 可强制覆盖）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from subprocess import SubprocessError

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
TMP = ROOT / "tmp"
GITEE_API = "https://gitee.com/api/v5"
TOKEN_ENV = "GITEE_TOKEN"
DEFAULT_GITHUB_REPO = "baidudock/Photonmap"
DEFAULT_GITEE_REPO = "gastation/Photonmap"

ASSET_TEMPLATES = (
    "PhotonMap-{version}-win32-x64-portable.zip",
    "PhotonMap_Setup_{version}.exe",
)

# 版本号散落在四个文件里，**一共六处字符串**。
# 发版时最容易漏改一个 —— 而且漏改的位置往往最要命：
# `version_info.txt` 里的 `filevers` / `prodvers` 才是写进 exe 文件属性的，
# 漏了就会发布一个属性页显示旧版本的 exe（功能却是新的）。
#
# 2026-12-10 就差点栽在这：改了 FileVersion 与 ProductVersion，
# 漏了 filevers 与 prodvers。是 release_sync 的校验把它拦下来的 ——
# 但那时校验只查 filevers，prodvers 与 ProductVersion 仍是漏的
# （已实测确认：单独改坏这两处，校验不报错）。
#
# 所以下面这份清单是**穷举**的，六处一个都不能少。
VERSION_SOURCES = (
    ("pyproject.toml", r'^\s*version\s*=\s*"([^"]+)"', "版本号"),
    ("photonmap/__init__.py", r'^__version__\s*=\s*"([^"]+)"', "版本号"),
    ("packaging/photonmap.iss", r'^\s*#define\s+MyAppVersion\s+"([^"]+)"', "MyAppVersion"),
    (
        "packaging/version_info.txt",
        r"StringStruct\('FileVersion',\s*'([^']+)'",
        "FileVersion",
    ),
    (
        "packaging/version_info.txt",
        r"StringStruct\('ProductVersion',\s*'([^']+)'",
        "ProductVersion",
    ),
)

# version_info.txt 里 FixedFileInfo 的两个四元组。它们不是普通的
# 「版本号字符串」，而是 (主, 次, 修订, 0) 的数字形式 ——
# 这两个才是真正写进 exe 文件属性的部分。
#
# **正则只有一个捕获组**，包住整个括号里的内容：替换时整体换掉，
# 不会漏改其中某个数字。（早先用四个捕获组分别匹配数字，
# 结果替换出来是 ((0, 2, 12, 0), 2, 11, 0) 这种鬼东西。）
VERSION_TUPLES = (
    (
        "packaging/version_info.txt",
        "filevers",
        r"filevers=\((\d+,\s*\d+,\s*\d+,\s*\d+)\)",
    ),
    (
        "packaging/version_info.txt",
        "prodvers",
        r"prodvers=\((\d+,\s*\d+,\s*\d+,\s*\d+)\)",
    ),
)


class ReleaseSyncError(Exception):
    """可预期的失败：打印人话，退出码 1。"""


@dataclass
class Config:
    dry_run: bool
    token: str
    repo_github: str
    repo_gitee: str
    force: bool
    allow_dirty: bool
    skip_git: bool
    skip_github: bool
    skip_gitee: bool
    skip_verify: bool
    fix_gitee_prerelease: bool
    notes: str | None
    version: str | None
    # 放最后并给默认值：新增字段时不破坏外部按关键字构造 Config 的调用方
    skip_origin_check: bool = False


def redact(text: str, token: str) -> str:
    """日志与错误信息里绝不出现令牌明文。"""
    if token and token in text:
        return text.replace(token, "***")
    return text


# --------------------------------------------------------------------------
# 令牌发现：按优先级找，找不到再让用户输入
# --------------------------------------------------------------------------
# 为什么不能只读 os.environ：
#   从「双击的 exe」或从别的工作台启动的进程，继承的是启动那一刻的环境块快照。
#   用户随后在自己终端里 setx / $env:  设的变量，那个进程永远看不到 ——
#   于是每次发版都要重新授权一次。这里改成多源发现，令牌放在系统里，
#   任何进程启动时都能读到。

TOKEN_SOURCE_ENV = "环境变量 GITEE_TOKEN"
TOKEN_SOURCE_CRED = "Windows 凭据管理器"
TOKEN_SOURCE_REGISTRY = "用户级注册表 HKCU\\Environment"
TOKEN_SOURCE_FILE = "tmp/.gitee_token"

# 凭据管理器里的条目名。
#
# 刻意**不用** host=gitee.com：那个 host 下已经有一条用户自己的 gitee 账号
# 密码（git credential approve 存进去的），共用会互相覆盖，而且令牌会被
# 当成密码参与 HTTPS 认证。用一个专属的 host 名，两边彻底隔离。
#
# 存储由 Windows 用 DPAPI 加密（当前用户 + 当前机器才解得开）。
CRED_HOST = "gitee-token.photonmap.local"
CRED_USER = "photonmap-release-sync"


def _token_from_credential_manager() -> str:
    """从 Windows 凭据管理器读 gitee 令牌。

    走 `git credential fill`，但**必须显式只走 manager helper**：
    用户全局 gitconfig 里配了 `credential.helper store`，它优先于 manager，
    会把凭据明文写进 ~/.git-credentials —— 那不是加密存储，令牌会裸躺在磁盘上。
    这里用 `-c credential.helper=` 清空默认链，只挂 manager，读的是 DPAPI 加密的条目。

    读不到就返回空串，不抛异常 —— 这只是一个候选来源。
    """
    if os.name != "nt":
        return ""
    try:
        proc = subprocess.run(
            ["git", "-c", "credential.helper=", "-c", "credential.helper=manager",
             "credential", "fill"],
            input=f"protocol=https\nhost={CRED_HOST}\nusername={CRED_USER}\n\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except (OSError, SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    for line in proc.stdout.splitlines():
        if line.startswith("password="):
            return line.split("=", 1)[1].strip()
    return ""


def _token_from_registry() -> str:
    """从用户级注册表环境变量里读。

    setx GITEE_TOKEN=xxx 写的就是 HKCU\\Environment\\GITEE_TOKEN。
    这是 Windows 上「设置一次、到处可用」的正规做法，而且不会进任何进程列表。
    用 winreg 而不是 reg.exe —— 后者会把令牌明文留在进程命令行里。
    """
    if os.name != "nt":
        return ""
    try:
        import winreg
    except ImportError:
        return ""
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ
        ) as key:
            value, _ = winreg.QueryValueEx(key, TOKEN_ENV)
            return str(value).strip()
    except (OSError, FileNotFoundError):
        return ""


def _token_from_file() -> str:
    """读 tmp/.gitee_token（被 .gitignore 忽略）。"""
    path = TMP / ".gitee_token"
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def discover_token() -> tuple[str, str]:
    """找 Gitee 令牌。返回 (令牌, 来源说明)；找不到返回 ("", "")。

    优先级从「最标准」到「最临时」：
      1. 进程环境变量 —— 本次调用显式给的，最优先；
      2. Windows 凭据管理器 —— DPAPI 加密存储，跨进程、跨会话可用；
      3. 用户级注册表环境变量 —— setx 的落点，设置一次到处可用；
      4. tmp/.gitee_token —— 手工放的兜底文件，被 gitignore。
    """
    candidates = (
        (os.environ.get(TOKEN_ENV, "").strip(), TOKEN_SOURCE_ENV),
        (_token_from_credential_manager(), TOKEN_SOURCE_CRED),
        (_token_from_registry(), TOKEN_SOURCE_REGISTRY),
        (_token_from_file(), TOKEN_SOURCE_FILE),
    )
    for value, source in candidates:
        if value:
            return value, source
    return "", ""


def store_token_in_credential_manager(token: str) -> bool:
    """把令牌写进 Windows 凭据管理器。成功返回 True。

    刻意**不用** `git credential approve`：用户全局 gitconfig 里有
    `credential.helper store`，它优先于 manager，会把令牌**明文**写进
    ~/.git-credentials —— 那样令牌就裸躺在磁盘上，等于没加密。

    这里直接用 cmdkey —— 它写的是 Windows 凭据管理器，由 Windows 用
    DPAPI 加密（当前用户 + 当前机器才解得开）。令牌只在进程内流转，
    不落明文文件、不进环境变量、不进仓库。
    """
    if os.name != "nt" or not token:
        return False
    target = f"git:https://{CRED_HOST}"
    try:
        proc = subprocess.run(
            ["cmdkey", "/generic:" + target, "/user:" + CRED_USER, "/pass:" + token],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
    except (OSError, SubprocessError):
        return False
    return proc.returncode == 0


# --------------------------------------------------------------------------
# 本地只读检查
# --------------------------------------------------------------------------

def _git(*args: str) -> str:
    """跑一条本地 git 只读命令；失败返回空串。"""
    proc = subprocess.run(
        ["git", "-C", str(ROOT), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
    )
    return proc.stdout.strip() if proc.returncode == 0 else ""


def read_project_version() -> str:
    """版本号以 pyproject.toml 的 [project] 段为准。"""
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    section = text.split("[project]", 1)[-1].split("\n[", 1)[0]
    match = re.search(r'^\s*version\s*=\s*"([^"]+)"', section, re.M)
    if not match:
        raise ReleaseSyncError("pyproject.toml 的 [project] 段里没解析到 version")
    return match.group(1)


def check_version_consistency(version: str) -> None:
    """六处版本号必须全对：四处文件里的六个字符串。

    **为什么是六处而不是四处**：`version_info.txt` 里有四个版本号 ——
    `FileVersion` 与 `ProductVersion`（给人看的字符串），以及
    `FixedFileInfo` 的 `filevers` 与 `prodvers`（写进 exe 文件属性的
    数字四元组）。后两个漏改的话，资源管理器里看到的版本号是旧的，
    但程序其实已经是新的 —— 这种「功能对、显示错」最难被用户接受。

    报错时会列出**期望值**：改版本的人不必自己推该填什么。
    """
    problems: list[str] = []
    for rel, pattern, label in VERSION_SOURCES:
        path = ROOT / rel
        if not path.is_file():
            problems.append(f"缺文件 {rel}")
            continue
        match = re.search(pattern, path.read_text(encoding="utf-8"), re.M)
        if not match:
            problems.append(f"{rel} 的 {label} 没找到（这一处也得改成 {version}）")
        elif match.group(1) != version:
            problems.append(f"{rel} 的 {label} 是 {match.group(1)}，应改成 {version}")

    # 四元组：版本号 0.2.11 → (0, 2, 11, 0)
    parts = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", version)
    for rel, label, pattern in VERSION_TUPLES:
        path = ROOT / rel
        if not path.is_file():
            continue  # 缺文件上面已经报过了
        match = re.search(pattern, path.read_text(encoding="utf-8"), re.M)
        if not match:
            problems.append(f"{rel} 的 {label} 没找到（应改成 {version} 对应的四元组）")
            continue
        # 捕获组 1 是括号里的四个数字，如 "0, 2, 11, 0"
        got = tuple(int(x) for x in re.findall(r"\d+", match.group(1)))
        if parts:
            want = (int(parts[1]), int(parts[2]), int(parts[3]), 0)
            if got != want:
                problems.append(
                    f"{rel} 的 {label}={got} 与 {version} 不一致，应改成 {want}"
                )

    if problems:
        raise ReleaseSyncError(
            f"版本号没对齐（要改 {len(VERSION_SOURCES)} 个字符串 + "
            f"{len(VERSION_TUPLES)} 个四元组）：\n  - " + "\n  - ".join(problems)
        )


def asset_paths(version: str) -> list[Path]:
    return [DIST / template.format(version=version) for template in ASSET_TEMPLATES]


def set_version(new_version: str, dry_run: bool = False) -> list[str]:
    """把七处版本号一起改成 new_version，返回改动说明。

    **为什么要有这个**：版本号散在四个文件的七处，人工改必然有漏的
    —— 2026-12-10 发 v0.2.11 就差点漏了 `filevers` 与 `prodvers`
    （那两处才是写进 exe 文件属性的）。既然「哪里该改」是确定的，
    就让程序来改。

    每一处都用**正则定位**而不是字符串替换：字符串替换会误伤
    注释里的版本号、CHANGELOG 里的历史记录等等。

    四元组（filevers / prodvers）按新版本号重新计算：
    0.2.12 → (0, 2, 12, 0)。

    改完会跑一遍 check_version_consistency 自检 —— 改完仍然对不上
    就是这个函数自己的 bug，要当场发现。
    """
    parts = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", new_version)
    if not parts:
        raise ReleaseSyncError(
            f"版本号 {new_version!r} 不对：要用三段数字的格式（如 0.2.12）"
        )
    # 捕获组包住的是括号**里面**的四个数字，所以这里不带括号
    quad_inner = f"{int(parts[1])}, {int(parts[2])}, {int(parts[3])}, 0"

    # (相对路径, 标签, 定位用的正则)
    # 替换时不是拼字符串，而是**用正则的捕获组**：
    # match.group(0) 是整段匹配，group(1) 是版本号本身，
    # 用 group(0)[:start(1)] + 新值 + group(0)[end(1):] 拼回去 ——
    # 这样保留原有的引号、括号、空格等一切格式细节，
    # 也不会把正则里的转义符（\s、\( …）写进文件。
    # 每个编辑项带一个「值类型」：字符串版换版本号本身，
    # 四元组版换括号里的四个数字（括号本身保留）。
    #
    # 用 whole[:rel_start] + 新值 + whole[rel_end:] 拼回去，
    # 而不是拼字符串 —— 这样保留原有的引号、括号、空格等格式细节，
    # 也不会把正则里的转义符（\s、\( …）写进文件。
    edits: list[tuple[str, str, str, str]] = []
    for rel, pattern, label in VERSION_SOURCES:
        edits.append((rel, label, pattern, "string"))
    for rel, label, pattern in VERSION_TUPLES:
        edits.append((rel, label, pattern, "tuple"))

    # 按文件分组，一个文件只读一次、写一次
    by_file: dict[str, list[tuple[str, str, str, str]]] = {}
    for rel, label, pattern, kind in edits:
        by_file.setdefault(rel, []).append((label, pattern, kind, ""))

    changes: list[str] = []
    for rel, items in by_file.items():
        path = ROOT / rel
        if not path.is_file():
            raise ReleaseSyncError(f"缺文件 {rel}")
        original = path.read_text(encoding="utf-8")
        updated = original
        for label, pattern, kind, _ in items:
            match = re.search(pattern, updated, re.M)
            if not match:
                raise ReleaseSyncError(
                    f"{rel} 的 {label} 没找到 —— 改不了。"
                    f"是不是这个文件被改过格式了？"
                )
            whole = match.group(0)
            new_value = new_version if kind == "string" else quad_inner
            # span(1) 是**相对整个文件**的偏移，而 whole 只是片段 ——
            # 要用相对 whole 的偏移，不能直接拿 span(1) 的绝对值去切 whole。
            rel_start = match.start(1) - match.start(0)
            rel_end = match.end(1) - match.start(0)
            replaced = whole[:rel_start] + new_value + whole[rel_end:]
            updated = updated.replace(whole, replaced, 1)
            changes.append(f"{rel} 的 {label}: {whole} → {replaced}")
        if updated != original and not dry_run:
            path.write_text(updated, encoding="utf-8")

    if not dry_run:
        # 自检：改完必须七处全对，否则是这个函数自己的 bug
        check_version_consistency(new_version)
    return changes


# --------------------------------------------------------------------------
# 产物来源校验：发布的包必须来自「tag 指向的那个提交」
# --------------------------------------------------------------------------
# 为什么要有这道关：PyInstaller 是从**工作区**复制模板的。同一仓库被
# 另一个会话同时改时，它可能正拿着一份没提交的中间版本 ——
# 2026-12-09 就这么把一份带 bug 的 shell.js 打进了 v0.2.10 的候选产物
# （对方为了验证自己的测试，故意在代码里注入了 bug）。
# 打完包对方提交并撤销了 bug，工作区又变干净 —— 事后完全看不出来，
# 冒烟测试报「模板不一致」却列不出差异项。
#
# 关键：**比对基准是 tag，不是工作区**。
# 工作区正是「出问题」的那个版本；tag 才是这个发布物声称对应的代码。
# 基准错了，这道校验就等于没做。
#
# 校验对象是**解压出来的绿色版 zip** 里的模板 —— zip 是真正发出去的
# 那个文件，比 dist/PhotonMap/ 目录更贴近发布物本身。

_ASSET_ZIP_SUFFIX = ".zip"


def _extract_templates_from_zip(zip_path: Path, dest: Path) -> Path | None:
    """把绿色版 zip 里的 templates 目录解出来，返回它的路径。

    zip 里的顶层目录名固定是 PhotonMap，模板在
    `PhotonMap/_internal/photonmap/templates/`。找不到就返回 None
    （结构变了不该让发版直接崩掉，但会在校验环节明确报出来）。
    """
    import zipfile

    try:
        with zipfile.ZipFile(zip_path) as archive:
            names = [
                n for n in archive.namelist()
                if "/photonmap/templates/" in n and not n.endswith("/")
            ]
            if not names:
                return None
            for name in names:
                archive.extract(name, dest)
    except (OSError, zipfile.BadZipFile):
        return None
    # 解出来的结构是 <dest>/PhotonMap/_internal/photonmap/templates
    candidates = [
        path for path in dest.rglob("templates")
        if path.is_dir() and path.parent.name == "photonmap"
    ]
    return candidates[0] if candidates else None


def check_asset_origin(
    version: str, tag: str, repo_root: Path | None = None,
) -> list[str]:
    """校验绿色版里的模板与 tag 指向的提交一致，返回问题列表。

    空列表 = 通过。检查不出来（zip 缺失、结构变了）也当作问题报出来 ——
    **静默跳过等于没检查**。

    `repo_root` 指定在哪个 git 仓库里查（默认本仓库）；测试用它指向
    tmp_path 下的临时仓库。
    """
    problems: list[str] = []
    zip_path = DIST / f"PhotonMap-{version}-win32-x64-portable.zip"
    if not zip_path.is_file():
        return [f"找不到绿色版 {zip_path.name}，无法校验产物来源"]

    staging = TMP / f".origin_check_{version}"
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)
    try:
        templates = _extract_templates_from_zip(zip_path, staging)
        if templates is None:
            return [
                f"{zip_path.name} 里找不到 photonmap/templates/，"
                "无法校验产物来源（zip 结构可能变了）"
            ]
        # 复用 check_templates 的实现，别把比对逻辑抄两遍
        sys.path.insert(0, str(ROOT / "tools"))
        try:
            from check_templates import check_dist_against_head
        finally:
            sys.path.pop(0)
        issues = check_dist_against_head(templates, tag, repo_root=repo_root)
        for issue in issues:
            problems.append(f"{zip_path.name}: {issue}")
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return problems


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def generate_notes(version: str, tag: str) -> str:
    """没有手写说明时，用两个 tag 之间的提交标题生成一份简版。"""
    tags = [
        line for line in _git("tag", "--sort=-version:refname").splitlines()
        if line.startswith("v") and line != tag
    ]
    previous = tags[0] if tags else ""
    commit_range = f"{previous}..HEAD" if previous else "HEAD"
    commits = [
        line for line in _git("log", commit_range, "--pretty=format:%s").splitlines()
        if line.strip()
    ]
    lines = [f"## PhotonMap {tag}", ""]
    lines.append(f"自 {previous} 以来共 {len(commits)} 个提交。" if previous
                 else f"共 {len(commits)} 个提交。")
    lines.append("")
    lines.extend(f"- {title}" for title in commits[:30])
    lines.extend(["", "### 下载", ""])
    lines.extend(f"- `{template.format(version=version)}`" for template in ASSET_TEMPLATES)
    return "\n".join(lines) + "\n"


def resolve_notes(version: str, explicit: str | None, tag: str) -> tuple[str, Path | None]:
    if explicit:
        path = Path(explicit)
        if not path.is_absolute():
            path = ROOT / path
        if not path.is_file():
            raise ReleaseSyncError(f"找不到 Release 说明文件：{path}")
        return path.read_text(encoding="utf-8"), path
    default = TMP / f"release_notes_v{version}.md"
    if default.is_file():
        return default.read_text(encoding="utf-8"), default
    return generate_notes(version, tag), None


def pending_commits() -> list[str]:
    """本地领先 origin/main、还没推上去的提交（纯本地只读，dry-run 也能用）。

    用户约定「攒着推送、等发版时一起推」；发版本来就会 `git push origin main`，
    所以这里把待推送的量显式报出来，便于发版前确认这些提交要不要一起走。
    origin/main 不存在或落后/领先关系异常时 _git 返回空串，自然当成 0 个。
    """
    return [
        line for line in
        _git("log", "--oneline", "--no-decorate", "origin/main..HEAD").splitlines()
        if line.strip()
    ]


def preflight(cfg: Config, version: str, tag: str, assets: list[Path]) -> None:
    dirty = _git("status", "--porcelain")
    if dirty and not cfg.allow_dirty:
        raise ReleaseSyncError(
            "工作树有未提交改动，先提交或加 --allow-dirty：\n" + dirty[:400]
        )

    head = _git("rev-parse", "HEAD")
    tag_sha = _git("rev-list", "-n", "1", tag)
    if not tag_sha:
        raise ReleaseSyncError(f"本地没有 tag {tag}，先打 tag 再同步")
    # tag 必须指向 HEAD 是为了保证「推上去的源码」与发布版本一致。--skip-git
    # 时不推源码，只是补跑/复验已发布版本，HEAD 完全可以已经越过 tag。
    if not cfg.skip_git and tag_sha != head:
        raise ReleaseSyncError(
            f"tag {tag} 指向 {tag_sha[:8]}，但 HEAD 是 {head[:8]}；两者必须一致"
        )

    missing = [path.name for path in assets if not path.is_file()]
    if missing:
        raise ReleaseSyncError(
            "dist 下缺产物（先跑 build_exe.ps1 与 packaging/build_installer.ps1）：\n  - "
            + "\n  - ".join(missing)
        )

    # 产物来源校验：绿色版里的模板必须与 tag 指向的提交一致。
    #
    # 放在最前面查，因为它要防的是「发出去的包不是这个 tag 的代码」。
    # 基准是 tag 而不是工作区 —— 工作区正是可能混进未提交改动的地方。
    #
    # --skip-git 时 tag 可能已经落后于 HEAD（补跑已发布版本），这时
    # 校验依然成立：产物本来就该对应 tag，不是 HEAD。
    if not cfg.skip_origin_check:
        origin_problems = check_asset_origin(version, tag)
        if origin_problems:
            raise ReleaseSyncError(
                "产物来源校验失败：绿色版里的代码与 tag "
                f"{tag} 不一致，不要发这个包：\n  - "
                + "\n  - ".join(origin_problems)
                + "\n\n最可能的原因：打包时混进了**未提交的工作区改动**。"
                "同一个仓库被另一个会话同时改时很容易发生"
                "（对方还没提交，你就把那份中间状态打进了包）。"
                "\n处理：确认工作区改动该由谁提交/撤销，然后重新打包。"
            )

    if cfg.dry_run:
        # dry-run 完全离线：本地前置条件照查，但不需要 gh / 令牌 / remote 就位。
        return

    if not cfg.skip_git:
        for remote in ("origin", "gitee"):
            if not _git("remote", "get-url", remote):
                hint = (
                    "缺 git remote gitee，先加："
                    "git remote add gitee git@gitee.com:gastation/Photonmap.git"
                    if remote == "gitee" else f"缺 git remote {remote}"
                )
                raise ReleaseSyncError(hint)

    if not cfg.skip_github and shutil.which("gh") is None:
        raise ReleaseSyncError("找不到 gh（GitHub CLI），装好并登录后重试，或 --skip-github")

    if not cfg.skip_gitee and not cfg.token:
        raise ReleaseSyncError(
            f"找不到 Gitee 私人令牌。已尝试：{TOKEN_SOURCE_ENV}、"
            f"{TOKEN_SOURCE_CRED}、{TOKEN_SOURCE_REGISTRY}、{TOKEN_SOURCE_FILE}。"
            f"用 tools\\setup_gitee_token.ps1 存一次即可（或加 --skip-gitee）"
        )


# --------------------------------------------------------------------------
# 统一的动作执行器：dry-run 时写操作只打印计划，只读查询照常执行
# --------------------------------------------------------------------------

class Runner:
    def __init__(self, dry_run: bool, token: str):
        self.dry_run = dry_run
        self.token = token
        self.planned: list[str] = []

    def say(self, message: str) -> None:
        print(redact(message, self.token), flush=True)

    def plan(self, message: str) -> None:
        self.planned.append(message)
        self.say(f"  [计划] {message}")

    def skip(self, message: str) -> None:
        self.say(f"  [跳过] {message}")

    def ok(self, message: str) -> None:
        self.say(f"  [完成] {message}")

    def run(
        self,
        cmd: list[str],
        label: str,
        *,
        readonly: bool = False,
        check: bool = True,
    ) -> subprocess.CompletedProcess:
        display = " ".join(cmd)
        if self.dry_run:
            if readonly:
                self.say(f"  [计划] {label}（只读查询，dry-run 下不执行）")
                # returncode 非 0：让调用方走「查不到」的分支，把两种计划都列出来。
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
            self.plan(f"{label} → {display}")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        self.say(f"  → {label}")
        proc = subprocess.run(
            cmd, cwd=str(ROOT), capture_output=True, text=True,
            encoding="utf-8", errors="replace",
        )
        if check and proc.returncode != 0:
            detail = redact((proc.stderr or proc.stdout or "").strip()[:400], self.token)
            raise ReleaseSyncError(f"{label} 失败（退出码 {proc.returncode}）：{detail}")
        return proc


# --------------------------------------------------------------------------
# Gitee OpenAPI（标准库 urllib，令牌只在内存）
# --------------------------------------------------------------------------

class Gitee:
    def __init__(self, token: str, owner_repo: str, runner: Runner):
        self.token = token
        self.owner_repo = owner_repo
        self.runner = runner

    def _path(self, suffix: str) -> str:
        return f"/repos/{self.owner_repo}{suffix}"

    def _request(
        self,
        method: str,
        path: str,
        *,
        form: dict[str, str] | None = None,
        body: bytes | None = None,
        content_type: str | None = None,
    ):
        query = urllib.parse.urlencode({"access_token": self.token})
        url = f"{GITEE_API}{path}?{query}"
        data: bytes | None = None
        headers = {"User-Agent": "photonmap-release-sync"}
        if form is not None:
            data = urllib.parse.urlencode(form).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif body is not None:
            data = body
            headers["Content-Type"] = content_type or "application/octet-stream"

        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        # 防御性兜底：dry-run 下任何请求都不出网（调用方通常已提前返回）。
        if self.runner.dry_run:
            label = f"Gitee {method} {redact(path, self.token)}"
            if body is not None:
                label += f"（multipart {len(body)} 字节）"
            self.runner.plan(label)
            return None

        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                payload = response.read()
        except urllib.error.HTTPError as err:
            detail = err.read().decode("utf-8", "replace")[:300]
            raise ReleaseSyncError(
                f"Gitee {method} {path} 返回 {err.code}：{redact(detail, self.token)}"
            )
        except urllib.error.URLError as err:
            raise ReleaseSyncError(
                f"Gitee {method} {path} 网络失败：{redact(str(err), self.token)}"
            )
        if not payload:
            return None
        try:
            return json.loads(payload.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as err:
            raise ReleaseSyncError(f"Gitee {method} {path} 返回的不是 JSON：{err}")

    def releases(self) -> list[dict]:
        result = self._request("GET", self._path("/releases"))
        return result if isinstance(result, list) else []

    def release_by_tag(self, tag: str) -> dict | None:
        """按 tag 精确查一个 Release。

        不能用 releases() 再过滤：那个接口**只返回第一页**，版本一多，
        老 Release 就查不到 —— 清理历史误传附件时正好会踩到。
        """
        result = self._request("GET", self._path(f"/releases/tags/{urllib.parse.quote(tag, safe='')}"))
        return result if isinstance(result, dict) else None

    def create_release(self, tag: str, title: str, body: str, commit: str):
        return self._request(
            "POST", self._path("/releases"),
            form={
                "tag_name": tag,
                "name": title,
                "body": body,
                "target_commitish": commit,
                # 明确写 false：Gitee 网页创建时默认勾成预发布，会和 GitHub 不一致。
                "prerelease": "false",
            },
        )

    def set_prerelease(
        self,
        release_id: int,
        *,
        tag: str,
        name: str,
        body: str,
        commit: str,
        prerelease: bool = False,
    ):
        """翻转 Release 的预发布标记（默认改为正式发布）。

        Gitee 的 PATCH 是整体更新：tag_name / name / target_commitish / body
        都是必填，只发 prerelease 会返回 400。所以由调用方用现有字段回填，
        只翻转 prerelease 这一个字段，不改动 Release 的说明与指向。
        """
        return self._request(
            "PATCH",
            self._path(f"/releases/{release_id}"),
            form={
                "tag_name": tag,
                "name": name,
                "body": body,
                "target_commitish": commit,
                "prerelease": "true" if prerelease else "false",
            },
        )

    def attachments(self, release_id: int) -> list[dict]:
        result = self._request("GET", self._path(f"/releases/{release_id}/attach_files"))
        return result if isinstance(result, list) else []

    def update_target(
        self,
        release_id: int,
        tag: str,
        name: str,
        body: str,
        commit: str,
    ) -> dict:
        """把 Release 的目标提交改到指定 commit。

        tag 被移动过（比如发版后又补了一个修复、重新打了包）时，
        Gitee 上 Release 的 ``target_commitish`` 还指着旧提交 ——
        资产是新的、指向却是旧的，看着像发错了版本。
        Gitee 的 PATCH 是整体更新，字段都得带上。
        """
        return self._request(
            "PATCH",
            self._path(f"/releases/{release_id}"),
            form={
                "tag_name": tag,
                "name": name,
                "body": body,
                "target_commitish": commit,
                "prerelease": "false",
            },
        )

    def delete_attachment(self, release_id: int, attachment_id: int) -> None:
        self._request(
            "DELETE",
            self._path(f"/releases/{release_id}/attach_files/{attachment_id}"),
        )

    def upload_asset(self, release_id: int, asset: Path):
        boundary = "----PhotonMapSync" + uuid.uuid4().hex
        head = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{asset.name}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode("utf-8")
        tail = f"\r\n--{boundary}--\r\n".encode("utf-8")
        payload = head + asset.read_bytes() + tail
        return self._request(
            "POST", self._path(f"/releases/{release_id}/attach_files"),
            body=payload,
            content_type=f"multipart/form-data; boundary={boundary}",
        )


# --------------------------------------------------------------------------
# 三步同步
# --------------------------------------------------------------------------

def sync_git(runner: Runner, version: str) -> None:
    """源码与 tag 只推 GitHub（origin）。

    Gitee 的源码/tag 由 .github/workflows/sync-gitee.yml 在每次 push 后
    （及每日定时）自动强推镜像，脚本不再手动推 gitee —— 两边都推会重复，
    且 workflow 用 --force，可能与这里的推送互相覆盖。资产仍由 sync_gitee
    上传（workflow 只同步代码，不管 Release 与附件）。
    """
    tag = f"v{version}"
    runner.run(["git", "push", "origin", "main"], "推 main 到 origin(GitHub)")
    runner.run(["git", "push", "origin", tag], f"推 tag {tag} 到 origin(GitHub)")


def wait_for_gitee_tag(
    runner: Runner, version: str, timeout: int = 900, interval: int = 20,
) -> None:
    """等 GitHub 的自动同步 workflow 把 tag 镜像到 Gitee。

    脚本不再手动推 gitee 源码/tag，改由 .github/workflows/sync-gitee.yml 在
    push 后异步强推。但 Gitee 的 Release 是按 tag / target_commitish 建的 ——
    tag 还没到 Gitee 就建 Release，轻则指向旧提交，重则接口报错。所以建
    Gitee Release 前先轮询等到 tag 出现。

    用只读的 git ls-remote 查询，不改任何远端状态。dry-run 下只列计划，
    不执行外部命令（见 test_main_dry_run_has_no_side_effects）。
    """
    tag = f"v{version}"
    ref = f"refs/tags/{tag}"
    if runner.dry_run:
        runner.plan(f"等待 GitHub workflow 把 tag {tag} 同步到 Gitee（只读轮询）")
        return
    runner.say(f"  → 等待 Gitee 自动同步 tag {tag}（最多 {timeout}s）")
    deadline = time.monotonic() + timeout
    while True:
        proc = runner.run(
            ["git", "ls-remote", "--tags", "gitee", ref],
            f"查 Gitee 是否已有 tag {tag}",
            readonly=True,
        )
        if ref in (proc.stdout or ""):
            runner.ok(f"Gitee 已同步 tag {tag}")
            return
        if time.monotonic() >= deadline:
            raise ReleaseSyncError(
                f"等待 {timeout}s 后 Gitee 仍没有 tag {tag}；"
                "请检查 GitHub Actions 的 Sync to Gitee 是否成功，"
                "或确认仓库已启用该 workflow（必要时 --skip-gitee 先发 GitHub）"
            )
        time.sleep(interval)


def sync_github(
    runner: Runner, cfg: Config, version: str,
    assets: list[Path], notes: str, notes_path: Path | None,
) -> None:
    tag = f"v{version}"
    if runner.dry_run:
        runner.plan(
            f"GitHub: 查 Release {tag}；已存在且 sha256 一致则跳过，"
            "不一致才 gh release upload --clobber，不存在则 gh release create（含说明文件）"
        )
        runner.plan("核对 GitHub 资产 digest 与本地 sha256")
        return
    view = runner.run(
        ["gh", "release", "view", tag, "--json", "tagName,assets"],
        f"查 GitHub Release {tag}", readonly=True, check=False,
    )
    exists = view.returncode == 0
    asset_args = [str(path) for path in assets]
    local_hashes = {path.name: sha256_file(path) for path in assets}

    def remote_digests() -> dict[str, str]:
        detail = runner.run(
            ["gh", "release", "view", tag, "--json", "assets"],
            "读 GitHub 资产 digest", readonly=True,
        )
        try:
            return {
                item["name"]: item.get("digest", "").removeprefix("sha256:")
                for item in json.loads(detail.stdout).get("assets", [])
            }
        except (ValueError, KeyError, AttributeError) as err:
            raise ReleaseSyncError(f"解析 GitHub 资产列表失败：{err}")

    if exists:
        digests = remote_digests()
        # 已存在且两个资产字节都一致就别重传 110MB；--clobber 只在确实需要时用。
        if all(digests.get(name) == digest for name, digest in local_hashes.items()):
            runner.skip(f"GitHub Release {tag} 的资产已存在且 sha256 一致")
        else:
            runner.run(
                ["gh", "release", "upload", tag, *asset_args, "--clobber"],
                f"覆盖上传 {len(assets)} 个资产到 GitHub Release {tag}",
            )
            digests = remote_digests()
    else:
        path = notes_path
        if path is None:
            path = TMP / f"release_notes_v{version}.auto.md"
            TMP.mkdir(parents=True, exist_ok=True)
            path.write_text(notes, encoding="utf-8")
        runner.run(
            ["gh", "release", "create", tag, *asset_args,
             "--title", f"PhotonMap {tag}", "--notes-file", str(path)],
            f"创建 GitHub Release {tag}",
        )
        digests = remote_digests()

    for path in assets:
        remote = digests.get(path.name, "")
        local = local_hashes[path.name]
        if not remote or remote != local:
            raise ReleaseSyncError(
                f"GitHub 上的 {path.name} 与本地 sha256 不一致"
                f"（远端 {remote or '缺 digest'} / 本地 {local}）"
            )
        runner.ok(f"GitHub {path.name} sha256 一致")


def sync_gitee(
    runner: Runner, cfg: Config, version: str,
    assets: list[Path], notes: str, commit: str,
) -> None:
    tag = f"v{version}"
    if runner.dry_run:
        runner.plan(f"Gitee: 查 Release {tag}；已存在则跳过，否则创建")
        if cfg.fix_gitee_prerelease:
            runner.plan(
                f"Gitee: 若 Release {tag} 被标为预发布，则 PATCH 改为正式发布"
            )
        for path in assets:
            runner.plan(
                f"核对 Gitee 附件 {path.name}；同名同大小则跳过，"
                "缺失或不一致则删除旧附件后重传（--force 强制覆盖）"
            )
        return
    api = Gitee(cfg.token, cfg.repo_gitee, runner)

    releases = api.releases()
    current = next((item for item in releases if item.get("tag_name") == tag), None)
    if current is None:
        runner.plan(f"创建 Gitee Release {tag}（{cfg.repo_gitee}）")
        created = api.create_release(tag, f"PhotonMap {tag}", notes, commit)
        release_id = created.get("id") if isinstance(created, dict) else None
        if not release_id:
            raise ReleaseSyncError("Gitee Release 创建后没拿到 id")
        runner.ok(f"已创建 Gitee Release {tag}（id {release_id}）")
    else:
        release_id = current["id"]
        runner.skip(f"Gitee Release {tag} 已存在（id {release_id}）")
        # tag 被移动过时（补了修复重新发版），Gitee 的 target_commitish
        # 还指着旧提交 —— 资产是新的、指向却是旧的，看着像发错了版本。
        current_target = (current.get("target_commitish") or "").strip()
        target_stale = bool(
            current_target and commit and not current_target.startswith(commit)
        )
        # 说明也要跟着最新的一份走：补了修复重新发版时，
        # 说明里可能多写了几条「修了什么」。
        # 远端说明为空时不当作「旧了」—— 那更可能是接口没返回这个字段，
        # 不该为此多发一次 PATCH。
        existing_body = (current.get("body") or "").strip()
        body_stale = bool(existing_body) and existing_body != notes
        if target_stale:
            if runner.dry_run:
                runner.plan(
                    f"更新 Gitee Release {tag} 的目标提交："
                    f"{current_target[:12]} → {commit[:12]}"
                )
                if body_stale:
                    runner.plan(f"更新 Gitee Release {tag} 的说明")
            else:
                api.update_target(
                    release_id,
                    tag=tag,
                    name=current.get("name") or f"PhotonMap {tag}",
                    body=notes,
                    commit=commit,
                )
                runner.ok(
                    f"Gitee Release {tag} 的目标提交已更新："
                    f"{current_target[:12]} → {commit[:12]}"
                )
                if body_stale:
                    runner.ok(f"Gitee Release {tag} 的说明已更新")
        elif body_stale:
            # 指向没变、只是说明旧了：也 PATCH 一次（Gitee 的 PATCH 是整体更新）
            if runner.dry_run:
                runner.plan(f"更新 Gitee Release {tag} 的说明")
            else:
                api.update_target(
                    release_id,
                    tag=tag,
                    name=current.get("name") or f"PhotonMap {tag}",
                    body=notes,
                    commit=current_target or commit,
                )
                runner.ok(f"Gitee Release {tag} 的说明已更新")
        if current.get("prerelease"):
            if cfg.fix_gitee_prerelease:
                api.set_prerelease(
                    release_id,
                    tag=tag,
                    name=current.get("name") or f"PhotonMap {tag}",
                    body=current.get("body") or notes,
                    commit=current.get("target_commitish") or commit,
                    prerelease=False,
                )
                runner.ok(f"Gitee Release {tag} 已从预发布改为正式发布")
            else:
                runner.say(
                    "  [提醒] 该 Release 在 Gitee 被标记为预发布，GitHub 侧是正式发布；"
                    "加 --fix-gitee-prerelease 可自动修正"
                )

    by_name = {item.get("name"): item for item in api.attachments(release_id)}
    for path in assets:
        size = path.stat().st_size
        existing = by_name.get(path.name)
        if existing is not None and existing.get("size") == size and not cfg.force:
            runner.skip(f"Gitee 附件 {path.name} 已存在且大小一致")
            continue
        if existing is not None:
            if runner.dry_run:
                runner.plan(f"删除 Gitee 旧附件 {path.name} 以便覆盖")
            else:
                api.delete_attachment(release_id, existing["id"])
        if runner.dry_run:
            runner.plan(f"上传 {path.name} 到 Gitee Release {tag}")
            continue
        result = api.upload_asset(release_id, path)
        if not isinstance(result, dict) or result.get("size") != size:
            raise ReleaseSyncError(f"上传 {path.name} 后 Gitee 回报的大小不对：{result}")
        runner.ok(f"已上传 {path.name}（{size} B）")


def verify_gitee(runner: Runner, cfg: Config, version: str, assets: list[Path]) -> None:
    """从 Gitee 下载链接把资产拉回来算 sha256，确认远端字节与本地一致。"""
    tag = f"v{version}"
    for path in assets:
        url = (
            f"https://gitee.com/{cfg.repo_gitee}/releases/download/"
            f"{urllib.parse.quote(tag)}/{urllib.parse.quote(path.name)}"
        )
        if runner.dry_run:
            runner.plan(f"下载校验 {path.name} 的 sha256")
            continue
        digest = hashlib.sha256()
        request = urllib.request.Request(
            url, headers={"User-Agent": "photonmap-release-sync"}
        )
        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                for chunk in iter(lambda: response.read(1 << 20), b""):
                    digest.update(chunk)
        except urllib.error.URLError as err:
            raise ReleaseSyncError(f"下载校验 {path.name} 失败：{redact(str(err), cfg.token)}")
        remote = digest.hexdigest()
        local = sha256_file(path)
        if remote != local:
            raise ReleaseSyncError(
                f"Gitee 上的 {path.name} 与本地 sha256 不一致"
                f"（远端 {remote} / 本地 {local}）"
            )
        runner.ok(f"Gitee {path.name} sha256 一致")


# --------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="把已构建好的 PhotonMap 版本同步到 GitHub 与 Gitee（源码只推 GitHub，Gitee 由 workflow 镜像）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "前提：四处版本号已改、tag 已打并指向 HEAD、dist 下两个包已构建、\n"
            f"环境变量 {TOKEN_ENV} 已设置。\n"
            "示例：\n"
            "  python tools/release_sync.py --version 0.2.1 --dry-run\n"
            "  python tools/release_sync.py --version 0.2.1\n"
            "  python tools/release_sync.py --version 0.2.1 --skip-github --force\n"
        ),
    )
    parser.add_argument("--version", help="版本号；默认读 pyproject.toml 的 [project] version")
    parser.add_argument(
        "--check-version", action="store_true",
        help="只检查版本号的七处是否一致（不发版、不联网）。"
             "改了版本号之后先跑这个，别等发版时才发现漏改了一处。",
    )
    parser.add_argument(
        "--set-version",
        help="把版本号的七处一起改成这个版本号（如 0.2.12），"
             "改完自动自检。配合 --dry-run 可以先看会改什么。",
    )
    parser.add_argument("--notes", help="Release 说明文件；默认 tmp/release_notes_v<版本>.md")
    parser.add_argument("--dry-run", action="store_true", help="只打印计划，不做任何写操作")
    parser.add_argument("--force", action="store_true", help="强制覆盖 Gitee 上同名附件")
    parser.add_argument("--allow-dirty", action="store_true", help="允许工作树有未提交改动")
    parser.add_argument("--skip-git", action="store_true", help="跳过推源码/tag 到 GitHub（补跑已发布版本时用）")
    parser.add_argument("--skip-github", action="store_true", help="跳过 GitHub Release")
    parser.add_argument("--skip-gitee", action="store_true", help="跳过 Gitee Release")
    parser.add_argument("--skip-verify", action="store_true", help="跳过下载回传 sha256 校验")
    parser.add_argument(
        "--skip-origin-check", action="store_true",
        help="跳过「产物来源校验」：检查绿色版里的代码与 tag 指向的提交是否一致。"
             "默认会查 —— 打包时混进了未提交的改动，只能靠这道关拦住。"
             "仅在确实知道产物来源没问题时用。",
    )
    parser.add_argument(
        "--fix-gitee-prerelease", action="store_true",
        help="若 Gitee Release 被标为预发布，则改为正式发布（与 GitHub 对齐）",
    )
    parser.add_argument("--repo-github", default=DEFAULT_GITHUB_REPO, help="GitHub 仓库 owner/repo")
    parser.add_argument("--repo-gitee", default=DEFAULT_GITEE_REPO, help="Gitee 仓库 owner/repo")
    parser.add_argument(
        "--show-token-source", action="store_true",
        help="只打印令牌来源（不打印令牌本身），用于排查令牌从哪来",
    )
    parser.add_argument(
        "--store-token", action="store_true",
        help="把环境变量 PM_TOKEN_TO_STORE 里的令牌写进 Windows 凭据管理器",
    )
    parser.add_argument(
        "--delete-gitee-asset", metavar="NAME",
        help="删除 Gitee 上某个 Release 的指定附件（按精确文件名匹配）。"
             "必须同时给 --version；默认只预览，加 --confirm-delete 才真删",
    )
    parser.add_argument(
        "--confirm-delete", action="store_true",
        help="与 --delete-gitee-asset 配合：确认执行删除（不加则只预览）",
    )
    return parser


def delete_gitee_asset(
    version: str, name: str, repo_gitee: str, token: str, confirm: bool
) -> int:
    """删 Gitee 某个 Release 里的一个附件。

    为什么要单独做一个入口：手工误传的文件（比如测试用的 .kml）不在
    ASSET_TEMPLATES 里，正常发版流程永远不会碰它，只能靠专门清理。

    安全约束：
      - 按 tag + **精确文件名**匹配，不做模糊匹配、不批量删；
      - 绝不删 ASSET_TEMPLATES 里的正式资产（防误操作把发布包删了）；
      - 默认只预览（列出 release id / 附件 id / 大小），必须显式
        --confirm-delete 才发 DELETE 请求。
    """
    tag = f"v{version}"
    official = {t.format(version=version) for t in ASSET_TEMPLATES}
    if name in official:
        print(f"拒绝删除：{name} 是正式发布资产，本入口只用于清理误传附件。", file=sys.stderr)
        return 1
    if not token:
        print("未找到 Gitee 令牌（用 --show-token-source 排查来源）。", file=sys.stderr)
        return 1

    # 这里不能用 dry_run Runner：预览也要真去 Gitee 读 Release 和附件列表，
    # 否则查不到东西。dry_run 会拦掉所有请求（包括 GET），那是发版流程的语义，
    # 不是「只读预览」的语义。是否发 DELETE 完全由 confirm 控制。
    runner = Runner(dry_run=False, token=token)
    api = Gitee(token, repo_gitee, runner)

    # 按 tag 直接查，不能用 releases() 再过滤 —— 那个接口只给第一页，
    # 老版本（正是要清理的目标）会查不到。
    current = api.release_by_tag(tag)
    if not current or not current.get("id"):
        print(f"Gitee 上没有 Release {tag}，无可删除的附件。", file=sys.stderr)
        return 1
    release_id = current["id"]

    matches = [a for a in api.attachments(release_id) if a.get("name") == name]
    if not matches:
        print(f"Release {tag}（id {release_id}）下没有名为 {name} 的附件，无需删除。")
        return 0
    if len(matches) > 1:
        print(f"发现 {len(matches)} 个同名附件，为避免误删请人工处理：", file=sys.stderr)
        for a in matches:
            print(f"  id={a['id']} size={a.get('size')}", file=sys.stderr)
        return 1

    target = matches[0]
    print(f"待删除附件：Release {tag}（id {release_id}）")
    print(f"  name = {target['name']}")
    print(f"  id   = {target['id']}")
    print(f"  size = {target.get('size')} B")

    if not confirm:
        print("仅预览，未做任何改动。确认无误后加 --confirm-delete 执行删除。")
        return 0

    api.delete_attachment(release_id, target["id"])
    print(f"已删除附件 {name}（id {target['id']}）。")

    # 复查：删完还在就说明 API 没生效，别假装成功
    left = [a for a in api.attachments(release_id) if a.get("name") == name]
    if left:
        print("删除后仍能查到同名附件，删除可能未生效，请人工核查。", file=sys.stderr)
        return 1
    print("复查通过：该附件已不在列表中。")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.store_token:
        token = os.environ.get("PM_TOKEN_TO_STORE", "").strip()
        if not token:
            print("环境变量 PM_TOKEN_TO_STORE 为空，没有可存的令牌。", file=sys.stderr)
            return 1
        if store_token_in_credential_manager(token):
            print("令牌已存入 Windows 凭据管理器。")
            return 0
        print("写入凭据管理器失败。", file=sys.stderr)
        return 1

    if args.show_token_source:
        token, source = discover_token()
        if token:
            print(f"已找到令牌，来源：{source}（长度 {len(token)}，不显示内容）")
            return 0
        print("未找到令牌。已尝试：")
        for label in (TOKEN_SOURCE_ENV, TOKEN_SOURCE_CRED,
                      TOKEN_SOURCE_REGISTRY, TOKEN_SOURCE_FILE):
            print(f"  - {label}")
        print("用 tools/setup_gitee_token.ps1 存一次，之后所有进程都能自动取到。")
        return 1

    # 版本号自检：只读、离线、什么也不做。
    # 改版本号之后先跑这个 —— 别等发版时才发现漏改了一处。
    if args.check_version:
        version = args.version or read_project_version()
        try:
            check_version_consistency(version)
        except ReleaseSyncError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"版本号 {version} 的 {len(VERSION_SOURCES) + len(VERSION_TUPLES)} 处全部一致：")
        for rel, _pattern, label in VERSION_SOURCES:
            print(f"  ✓ {rel} 的 {label}")
        for rel, label, _pattern in VERSION_TUPLES:
            print(f"  ✓ {rel} 的 {label}")
        return 0

    # 改版本号：七处一起改，改完自检。
    # 人工改必然有漏的 —— 这就是它存在的理由。
    if args.set_version:
        try:
            changes = set_version(args.set_version, dry_run=args.dry_run)
        except ReleaseSyncError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if not changes:
            print(f"版本号已经是 {args.set_version}，没有要改的。")
            return 0
        prefix = "将要改（--dry-run，没动文件）：" if args.dry_run else "已改："
        print(f"{prefix}")
        for line in changes:
            print(f"  {line}")
        if not args.dry_run:
            print()
            print(f"版本号已统一成 {args.set_version}，七处自检通过。")
            print("接下来：git add 这四个文件并提交，再打 tag 发版。")
        return 0

    # 清理误传附件是独立动作：不影响正常发版流程，也不跑 preflight。
    # 默认只预览，--confirm-delete 才发 DELETE。
    if args.delete_gitee_asset:
        if not args.version:
            print("删附件必须显式给 --version，避免删错 Release。", file=sys.stderr)
            return 1
        token, _ = discover_token()
        return delete_gitee_asset(
            version=args.version,
            name=args.delete_gitee_asset,
            repo_gitee=args.repo_gitee,
            token=token,
            confirm=args.confirm_delete,
        )

    # dry-run 必须完全离线：不碰凭据管理器、不发任何网络请求。
    # 令牌在 dry-run 里没用（只打印计划），所以这里只读环境变量 ——
    # 读文件与注册表是纯本地操作，但 git credential 会起子进程，
    # 而 dry-run 的约定是「不执行任何外部命令」。
    if args.dry_run:
        token = os.environ.get(TOKEN_ENV, "").strip()
        token_source = TOKEN_SOURCE_ENV if token else ""
    else:
        token, token_source = discover_token()
    if token:
        print(f"令牌来源：{token_source}", flush=True)
    cfg = Config(
        dry_run=args.dry_run,
        token=token,
        repo_github=args.repo_github,
        repo_gitee=args.repo_gitee,
        force=args.force,
        allow_dirty=args.allow_dirty,
        skip_git=args.skip_git,
        skip_github=args.skip_github,
        skip_gitee=args.skip_gitee,
        skip_verify=args.skip_verify,
        skip_origin_check=args.skip_origin_check,
        fix_gitee_prerelease=args.fix_gitee_prerelease,
        notes=args.notes,
        version=args.version,
    )
    runner = Runner(cfg.dry_run, token)

    try:
        version = cfg.version or read_project_version()
        tag = f"v{version}"
        runner.say(
            f"PhotonMap 发版同步 · {tag}"
            + ("（dry-run，只打印计划）" if cfg.dry_run else "")
        )
        check_version_consistency(version)
        assets = asset_paths(version)
        notes, notes_path = resolve_notes(version, cfg.notes, tag)
        preflight(cfg, version, tag, assets)
        if notes_path is None:
            note_origin = "git log 自动生成"
        elif notes_path.is_relative_to(ROOT):
            note_origin = notes_path.relative_to(ROOT).as_posix()
        else:
            note_origin = str(notes_path)
        runner.say(
            f"  版本号四处一致 · 资产 {len(assets)} 个 · 说明来自 {note_origin}"
        )

        commit = _git("rev-parse", "HEAD")
        if not cfg.skip_git:
            # 攒着没推的提交会随本次 main 一起推上去；先报清楚，便于确认
            pending = pending_commits()
            if pending:
                runner.say(
                    f"  待推送：本地有 {len(pending)} 个提交尚未推到 origin，"
                    "本次发版会随 main 一起推送："
                )
                for line in pending[:8]:
                    runner.say(f"    {line}")
                if len(pending) > 8:
                    runner.say(f"    … 另有 {len(pending) - 8} 个")
            sync_git(runner, version)
        if not cfg.skip_github:
            sync_github(runner, cfg, version, assets, notes, notes_path)
        if not cfg.skip_gitee:
            # tag/源码靠 GitHub workflow 异步镜像到 Gitee，建 Release 前先等它到位
            wait_for_gitee_tag(runner, version)
            sync_gitee(runner, cfg, version, assets, notes, commit)
            if not cfg.skip_verify:
                verify_gitee(runner, cfg, version, assets)

        runner.say("")
        if cfg.dry_run:
            runner.say(f"dry-run 结束：共列出 {len(runner.planned)} 个写操作，未做任何改动。")
        elif cfg.skip_verify or cfg.skip_github or cfg.skip_gitee:
            runner.say("同步完成（有步骤按参数跳过，未做完整的两端 sha256 校验）。")
        else:
            runner.say("同步完成，两端资产 sha256 已校验一致。")
        return 0
    except ReleaseSyncError as err:
        print(f"错误：{redact(str(err), token)}", file=sys.stderr)
        return 1
    except OSError as err:
        print(f"错误：{redact(str(err), token)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
