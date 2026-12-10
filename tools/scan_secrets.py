# -*- coding: utf-8 -*-
"""扫仓库里有没有硬编码的密钥。

为什么自己写而不用 gitleaks：gitleaks-action 不接受输入参数，它内部固定的
扫描命令与当前 gitleaks 版本不兼容（报 "failed to scan Git repository"）；
而引第三方二进制又要多一条下载链路。本项目的密钥形态很明确——地图 key、
访问令牌、Cookie——自己扫反而更准，误报更少。

扫的范围：
1. 工作树里的所有文本文件
2. Git 历史里的每一版内容

用法：
    python tools/scan_secrets.py
退出码非 0 表示发现了疑似密钥。
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 目录与文件：跳过
SKIP_DIRS = {
    ".git", ".venv", "venv", "build", "dist", "tmp", "out", "out_photos",
    "node_modules", "__pycache__", ".pytest_cache", ".workbuddy", ".claude",
    ".remember", ".superpowers", ".playwright-mcp", ".serena",
}
SKIP_SUFFIX = {
    ".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp", ".bmp", ".tiff",
    ".zip", ".gz", ".exe", ".dll", ".pyd", ".pyc", ".whl", ".pdf",
    ".woff", ".woff2", ".ttf", ".mp4", ".mov", ".livp", ".heic",
}

# 扫描器自己：规则定义里就写着「C:\Users\...」这些模式，
# 自己扫自己会把自己当成命中。
SKIP_FILES = {"tools/scan_secrets.py"}

# 疑似密钥的规则：(正则, 说明)
# 只收「看起来像真密钥」的：足够长的随机串、带明确前缀的令牌。
# 短串、明显的占位符（TESTKEY / xxxxx / your-key-here）一律不算。
RULES: list[tuple[re.Pattern[str], str]] = [
    # Anthropic / OpenAI 风格的令牌
    (re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{40,}"), "Anthropic API key"),
    (re.compile(r"\bsk-[A-Za-z0-9]{32,}"), "OpenAI 风格 API key"),
    # GitHub 个人访问令牌
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"), "GitHub token"),
    # AWS access key id
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "AWS access key id"),
    # Google API key（AIza 开头，35 位）
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"), "Google API key"),
    # 高德 / 百度地图 key（32 位十六进制或 base64 风格）
    (re.compile(r"\b[0-9a-f]{32}\b"), "疑似 32 位十六进制密钥"),
    # Gitee / GitLab 私人令牌
    (re.compile(r"\bglpat-[A-Za-z0-9_\-]{20,}"), "GitLab token"),
    (re.compile(r"\bgitee_[A-Za-z0-9]{32,}"), "Gitee token"),
    # Slack / Stripe 这类带明确前缀的
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}"), "Slack token"),
    (re.compile(r"\b[pk|rk]_live_[A-Za-z0-9]{20,}"), "Stripe key"),
    # 硬编码的本机绝对路径。
    #
    # 仓库是公开的，本机路径会把生成机器的用户名与目录结构暴露出去。
    # 这类不是密钥，但同样属于不该进仓库的东西 —— 而且往往在很久以前
    # 提交进来，只扫工作树会漏掉。
    #
    # 盘符后可能是一个反斜杠（Windows 路径）也可能是两个（Python 原始字符串里
    # 写成 "C:\\Users\\…"）—— 两种都得认。
    #
    # **用户名里带省略号或占位词的算泛指，不算泄漏**：文档里写
    # 「C:\\Users\\…\\Temp」是说明写法，不是把谁的目录抖出来。
    (re.compile(r"[A-Za-z]:[\\/]{1,2}Users[\\/]{1,2}(?![…\.\.\.])([^\s\"'\\/]+)"),
     "Windows 用户目录路径"),
    (re.compile(r"/home/(?![…\.\.\.])([^/\s\"']+)"), "Linux 用户目录路径"),
    (re.compile(r"/Users/(?![…\.\.\.])([^/\s\"']+)"), "macOS 用户目录路径"),
]

# 明显的占位符：命中这些就放过
PLACEHOLDER = re.compile(
    r"(TEST|test|dummy|fake|example|sample|placeholder|your[_-]?|xxxx|"
    r"changeme|redacted|\.\.\.|<[^>]*>|\{\{[^}]*\}\})",
    re.IGNORECASE,
)


def _is_placeholder(text: str) -> bool:
    """整行或命中片段里出现占位符词，就算不是真密钥。"""
    return bool(PLACEHOLDER.search(text))


def scan_text(text: str) -> list[tuple[str, str]]:
    """在一段文本里找疑似密钥，返回 (说明, 严重级别) 列表。

    级别分两档：

    - ``secret`` —— 疑似真密钥，必须处理
    - ``path``   —— 硬编码的本机路径：不是密钥，但公开仓库里同样不该有

    分档是因为处理方式不同：密钥要立刻清掉，路径多半是工具脚本里的
    默认输出目录，改成参数化就行。
    """
    hits: list[tuple[str, str]] = []
    for pattern, label in RULES:
        severity = "path" if "路径" in label else "secret"
        for match in pattern.finditer(text):
            # 取所在行：占位符常出现在同一行（如注释里的示例）
            line_start = text.rfind("\n", 0, match.start()) + 1
            line_end = text.find("\n", match.end())
            if line_end < 0:
                line_end = len(text)
            line = text[line_start:line_end]
            if _is_placeholder(line):
                continue
            hits.append((
                f"{label}: {match.group(0)[:12]}…（行 {text[:match.start()].count(chr(10)) + 1}）",
                severity,
            ))
    return hits


def scan_worktree() -> list[tuple[str, str]]:
    """扫工作树里的文本文件。"""
    problems: list[tuple[str, str]] = []
    for path in sorted(ROOT.rglob("*")):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if path.suffix.lower() in SKIP_SUFFIX:
            continue
        rel = path.relative_to(ROOT).as_posix()
        if rel in SKIP_FILES:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for hit, severity in scan_text(text):
            problems.append((severity, f"{rel} — {hit}"))
    return problems


def scan_history() -> list[tuple[str, str]]:
    """扫 Git 历史里的每一版内容。

    密钥常常是很久以前提交进来的，只扫当前工作树会漏掉。
    用 `git log -p` 把所有补丁拿出来扫。

    **提交信息也要扫**：2026-12-04 就是在提交信息里发现一处本机路径
    （写 commit message 时顺手提了一句 ``C:\\Users\\…\\Temp``）——
    ``git log -p` 只给 diff，看不到 message。
    """
    problems: list[tuple[str, str]] = []
    try:
        result = subprocess.run(
            ["git", "-C", str(ROOT), "log", "-p", "--all", "--no-color"],
            capture_output=True,
            # 提交对象里存的是 UTF-8，不能用系统编码解 ——
            # Windows CI 的 cp936 解不了「…」（U+2026）这类字符，
            # 会直接抛 UnicodeDecodeError。
            encoding="utf-8",
            errors="replace",
            timeout=300,
        )
    except (OSError, subprocess.SubprocessError) as err:
        return [("path", f"读不了 Git 历史：{err}")]

    if result.returncode != 0:
        return [("path", f"git log 失败：{result.stderr[:200]}")]

    current_file = ""
    for line in result.stdout.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:].strip()
            continue
        if not line.startswith("+") or current_file in SKIP_DIRS:
            continue
        if any(part in SKIP_DIRS for part in Path(current_file).parts):
            continue
        if current_file in SKIP_FILES:
            continue
        for hit, severity in scan_text(line[1:]):
            problems.append((severity, f"历史提交 {current_file} — {hit}"))

    problems.extend(scan_commit_messages())
    return problems


def scan_commit_messages() -> list[tuple[str, str]]:
    """扫所有提交信息。

    提交信息是 ``git log -p`` 扫不到的地方 —— 而且往往最容易顺手写进
    真实路径（一句话说清背景时会带上本机目录）。
    """
    problems: list[tuple[str, str]] = []
    try:
        result = subprocess.run(
            ["git", "-C", str(ROOT), "log", "--all", "--no-color", "--format=%H%x00%B%x00"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
        )
    except (OSError, subprocess.SubprocessError) as err:
        return [("path", f"读不了提交信息：{err}")]

    if result.returncode != 0:
        return [("path", f"git log 失败：{result.stderr[:200]}")]

    for entry in result.stdout.split("\0"):
        if not entry.strip():
            continue
        sha, _, message = entry.partition("\n")
        sha = sha.strip()
        for hit, severity in scan_text(message):
            problems.append((severity, f"提交信息 {sha[:8]} — {hit}"))
    return problems


def scan_uncommitted() -> list[tuple[str, str]]:
    """扫**未提交的改动**里新增的行。

    **为什么单独扫这一遍**：scan_worktree 扫的是文件**当前的全部内容**，
    scan_history 扫的是已经提交的历史。夹在中间的是「刚改完还没提交」
    的那部分 —— 恰恰是最容易犯错的时机（注释里顺手写了
    ``C:\\Users\\<用户名>\\...``，还没提交，人自己都忘了）。

    2026-12-10 就栽在这：我在 `acl_info_batch` 的 docstring 里写了
    本机路径，改完就提交了 —— 是 `test_history_scan_finds_no_local_paths`
    在事后才发现的。要是当时有「未提交改动」这道关，当场就能看到。

    扫的是**新增行**（diff 里的 '+'），不是整个文件 ——
    这样报出来的问题精确指向「这次改动引入的」，
    不会把文件里早就存在的旧问题混进来淹没重点。

    未跟踪的新文件（git status 里的 ??）也扫 —— 那些是全新写的，
    一行都是新的。
    """
    problems: list[tuple[str, str]] = []

    def scan_lines(rel: str, lines: list[str]) -> None:
        if rel in SKIP_FILES:
            return
        if any(part in SKIP_DIRS for part in Path(rel).parts):
            return
        for line in lines:
            for hit, severity in scan_text(line):
                problems.append((severity, f"未提交的改动 {rel} — {hit}"))

    # 1) 已跟踪文件的改动（暂存区 + 工作区，相对 HEAD）
    try:
        result = subprocess.run(
            ["git", "-C", str(ROOT), "diff", "HEAD", "--no-color", "-U0"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as err:
        return [("path", f"读不了 Git 改动：{err}")]

    current_file = ""
    added: list[str] = []
    for line in result.stdout.splitlines():
        if line.startswith("+++ b/"):
            if current_file:
                scan_lines(current_file, added)
            current_file = line[6:].strip()
            added = []
            continue
        if line.startswith("+") and not line.startswith("+++"):
            added.append(line[1:])
    if current_file:
        scan_lines(current_file, added)

    # 2) 未跟踪的新文件：整个文件都是新增的
    try:
        result = subprocess.run(
            ["git", "-C", str(ROOT), "ls-files", "--others", "--exclude-standard"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return problems
    for rel in result.stdout.splitlines():
        rel = rel.strip()
        if not rel:
            continue
        if rel in SKIP_FILES:
            continue
        if any(part in SKIP_DIRS for part in Path(rel).parts):
            continue
        path = ROOT / rel
        if not path.is_file() or path.suffix.lower() in SKIP_SUFFIX:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for hit, severity in scan_text(text):
            problems.append((severity, f"未跟踪的新文件 {rel} — {hit}"))

    return problems


def main() -> int:
    print("扫工作树…")
    worktree = scan_worktree()
    print("扫未提交的改动…")
    uncommitted = scan_uncommitted()
    print("扫 Git 历史…")
    history = scan_history()

    problems = worktree + uncommitted + history
    secrets = [text for severity, text in problems if severity == "secret"]
    paths = [text for severity, text in problems if severity == "path"]

    if secrets:
        print("发现疑似密钥：", file=sys.stderr)
        for item in secrets:
            print(f"  - {item}", file=sys.stderr)
        print(f"\n共 {len(secrets)} 处。确认是占位符的话，把关键词加进 "
              f"tools/scan_secrets.py 的 PLACEHOLDER。", file=sys.stderr)

    if paths:
        print("\n发现硬编码的本机路径（公开仓库里不该有）：", file=sys.stderr)
        for item in paths:
            print(f"  - {item}", file=sys.stderr)
        print(f"\n共 {len(paths)} 处。工具脚本里的默认输出目录改成参数化"
              f"（如 --out），硬编码的盘符路径就别留在仓库里。", file=sys.stderr)

    if secrets:
        return 1
    if paths:
        # **本机路径也要返回非零**。
        #
        # 以前这里返回 0（注释写「路径不阻塞 CI」），于是 CI 的 security job
        # 明明报了问题却是绿的 —— 而 tests/test_scan_secrets.py 的
        # test_history_scan_finds_no_local_paths 又要求路径必须为空。
        # **两处规则自相矛盾**：CI 看不出来，本地 pytest 却红。
        # 2026-12-10 的 CI 里就有过这种情况：三个 Python job 全红，
        # security job 反而绿着 —— 排查方向被带偏了一次。
        #
        # 本机路径不是密钥，但公开仓库里同样不该有：它暴露构建机器的
        # 用户名与目录结构。所以它跟密钥一样该让 CI 失败。
        print(
            "\n路径泄漏与密钥同级 —— 公开仓库里同样不该有。"
            "确实无法避免时，把路径泛化写成 ``%LOCALAPPDATA%`` / ``…`` "
            "这样的占位写法。",
            file=sys.stderr,
        )
        return 1
    print("未发现硬编码的密钥")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
