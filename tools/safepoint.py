# -*- coding: utf-8 -*-
"""安全点：给「确认是好用的版本」打标记，出事一键还原。

**为什么要有这个工具**：2026-12-18 那次排查的痛点不是不会修，是**不知道退到哪**——
改到一半坏掉了，想回到「上次确认能用的状态」却没有干净的落点；
用户手上的 exe 也是坏的（要重跑完整打包才能验证）。
工具把这件事变成三步以内的操作：

    # 1) 确认某个提交是好的 → 打安全点（轻量标签 + 说明）
    python tools/safepoint.py mark --note "启动 8 秒、照片齐全、地图正常"

    # 2) 出事了 → 看有哪些安全点、回到其中一个
    python tools/safepoint.py list
    python tools/safepoint.py restore --to safe/2026-12-18-启动正常

    # 3) 想知道是哪个提交改坏的 → 自动二分（配合 safe/* 标签自动定位好点）
    python tools/bisect_regress.py --bad HEAD

**打标签时的硬约束**（避免安全点本身变成垃圾）：
- 标签名带日期与备注，`safe/YYYY-MM-DD-<短说明>`；
- 必须基于**干净的** HEAD（工作区有未提交改动就拒绝 —— 那个状态根本没验证过，
  打成安全点等于给自己埋雷）；
- 每个安全点都写一条**说明**（--note），事后才知道那个点是什么状态；
- 同一个名字重复打会拒绝（除非 --force），避免覆盖已有的好版本。

**回滚有两种**，按情况选：
- `restore --to <tag>`：只把标签所指提交写成新的 HEAD（`git reset --hard`），
  适合「代码要回到旧版继续改」；会丢弃未提交改动，所以先检查工作区。
- `restore --to <tag> --branch <名字>`：不改 HEAD，**开一条分支**指向那个提交，
  适合「旧版要留着，新版继续改」——这是更安全的默认。
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PREFIX = "safe/"
# 标签名里允许的字符（中文也可以，git 标签支持 UTF-8）
_NAME_OK = re.compile(r"^[\w\u4e00-\u9fff][\w\u4e00-\u9fff\-./]*$")


def _reconfigure_stdio() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


def _git(*args: str) -> tuple[int, str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.returncode, proc.stdout


def _git_ok(*args: str) -> bool:
    return _git(*args)[0] == 0


def _slug(text: str) -> str:
    """把说明压成标签名可用的短串。"""
    cleaned = re.sub(r"[^\w\u4e00-\u9fff]+", "-", text.strip()).strip("-")
    return cleaned[:40] or "checkpoint"


def _list_safepoints() -> list[dict]:
    code, out = _git("for-each-ref", "--sort=-creatordate", "--format=%(refname:short)\t%(objectname)\t%(creatordate:iso)\t%(contents:subject)", f"refs/tags/{PREFIX}*")
    if code != 0:
        return []
    items = []
    for line in out.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        name, sha, created = parts[0], parts[1], parts[2]
        note = parts[3] if len(parts) > 3 else ""
        # **annotated 标签的 objectname 是标签对象，不是提交** ——
        # 直接拿它算 rev-list 会算错「偏离多少个提交」。要解引用到提交。
        commit = _git("rev-parse", "--verify", f"refs/tags/{name}^{{commit}}")[1].strip()
        items.append({
            "name": name,
            "sha": commit or sha,
            "tag_object": sha,
            "created": created,
            "note": note,
        })
    return items


def _cmd_mark(args) -> int:
    code, status = _git("status", "--short")
    if status.strip():
        print("拒绝打安全点：工作区有未提交改动。", file=sys.stderr)
        print("那个状态根本没验证过，打成安全点等于给自己埋雷。", file=sys.stderr)
        print("\n当前改动：\n" + status.strip())
        print("\n先处理掉（提交 / 丢弃），再打安全点。", file=sys.stderr)
        return 2

    code, head = _git("rev-parse", "HEAD")
    head = head.strip()
    code, subject = _git("log", "-1", "--format=%s", head)
    subject = subject.strip()

    note = args.note.strip() or subject
    name = args.name.strip() if args.name else f"{PREFIX}{datetime.now():%Y-%m-%d}-{_slug(note)}"
    if not name.startswith(PREFIX):
        name = PREFIX + name
    if not _NAME_OK.match(name[len(PREFIX):] or "x"):
        print(f"标签名不合法：{name}（只允许中英文、数字、下划线、连字符、点）", file=sys.stderr)
        return 2

    exists, _ = _git("rev-parse", "--verify", f"refs/tags/{name}")
    if exists == 0 and not args.force:
        print(f"安全点已存在：{name}\n要覆盖请加 --force", file=sys.stderr)
        return 2

    message = f"安全点：{note}\n\n提交：{head[:8]} {subject}"
    code, out = _git("tag", "-a", name, head, "-m", message)
    if code != 0:
        print(f"打标签失败：\n{out}", file=sys.stderr)
        return 1

    print(f"已打安全点：{name}")
    print(f"  指向提交：{head[:8]} {subject}")
    print(f"  说明：{note}")
    print(f"\n回到这个点：python tools/safepoint.py restore --to {name}")
    return 0


def _cmd_list(args) -> int:
    items = _list_safepoints()
    if not items:
        print("还没有安全点。")
        print("确认某个版本好用后打一个：python tools/safepoint.py mark --note \"……\"")
        return 0
    print(f"安全点（共 {len(items)} 个）：\n")
    for item in items:
        print(f"  {item['name']}")
        print(f"    提交：{item['sha'][:8]}  时间：{item['created']}")
        if item["note"]:
            print(f"    说明：{item['note']}")
        print()
    print("回到某个点：python tools/safepoint.py restore --to <名字>")
    print("找元凶：    python tools/bisect_regress.py --bad HEAD")
    return 0


def _cmd_restore(args) -> int:
    tag = args.to.strip()
    if not tag.startswith(PREFIX):
        tag = PREFIX + tag
    code, out = _git("rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}")
    if code != 0:
        print(f"找不到安全点：{tag}\n用 python tools/safepoint.py list 看有哪些", file=sys.stderr)
        return 1
    target = out.strip()
    code, subject = _git("log", "-1", "--format=%s", target)
    subject = subject.strip()

    if args.branch:
        branch = args.branch.strip()
        exists, _ = _git("rev-parse", "--verify", f"refs/heads/{branch}")
        if exists == 0 and not args.force:
            print(f"分支已存在：{branch}（要覆盖加 --force）", file=sys.stderr)
            return 2
        code, out = _git("branch", "-f", branch, target)
        if code != 0:
            print(f"建分支失败：\n{out}", file=sys.stderr)
            return 1
        print(f"已开分支 {branch} → {target[:8]} {subject}")
        print("当前工作区没动，可以随时切回去：git switch main")
        return 0

    # reset --hard 模式：先确认工作区状态
    code, status = _git("status", "--short")
    if status.strip() and not args.force:
        print("拒绝回滚：工作区有未提交改动，reset --hard 会把它们丢掉。", file=sys.stderr)
        print("\n当前改动：\n" + status.strip())
        print("\n先提交或 stash（并行会话下 stash 是禁区，见 AGENTS.md），或用 --force。", file=sys.stderr)
        return 2

    code, out = _git("reset", "--hard", target)
    if code != 0:
        print(f"回滚失败：\n{out}", file=sys.stderr)
        return 1
    print(f"已回到安全点：{tag}")
    print(f"  当前提交：{target[:8]} {subject}")
    print("\n要回到原来的位置，先记下刚才的提交号；也可以用：")
    print("  git reflog   # 看所有移动记录，任何一步都能翻回去")
    return 0


def _cmd_status(args) -> int:
    """对比 HEAD 与最近的安全点，一眼看出「偏离了多少」。"""
    items = _list_safepoints()
    code, head = _git("rev-parse", "HEAD")
    head = head.strip()
    code, subject = _git("log", "-1", "--format=%s", head)
    print(f"当前 HEAD：{head[:8]} {subject.strip()}")
    if not items:
        print("没有安全点可比对。")
        return 0
    latest = items[0]
    code, count = _git("rev-list", "--count", f"{latest['sha']}..{head}")
    code2, back = _git("rev-list", "--count", f"{head}..{latest['sha']}")
    print(f"最近安全点：{latest['name']}（{latest['sha'][:8]}）")
    if count.strip() == "0" and back.strip() == "0":
        print("当前就在这个安全点上。")
    elif count.strip() != "0":
        print(f"当前比安全点**新** {count.strip()} 个提交（这些提交尚未验证）。")
    else:
        print(f"当前比安全点**旧** {back.strip()} 个提交（已回退过）。")
    print("\n下一步：")
    print("  确认这批提交没问题 → python tools/safepoint.py mark --note \"……\"")
    print("  怀疑其中某个提交改坏了 → python tools/bisect_regress.py --bad HEAD")
    return 0


def main(argv: list[str] | None = None) -> int:
    _reconfigure_stdio()
    parser = argparse.ArgumentParser(description="安全点：标记可用的版本，出事一键还原")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_mark = sub.add_parser("mark", help="给当前 HEAD 打安全点")
    p_mark.add_argument("--note", default="", help="这个版本是什么状态（会写进标签说明）")
    p_mark.add_argument("--name", default="", help="标签名（默认 safe/<日期>-<说明>）")
    p_mark.add_argument("--force", action="store_true", help="覆盖同名标签")
    p_mark.set_defaults(func=_cmd_mark)

    p_list = sub.add_parser("list", help="列出所有安全点")
    p_list.set_defaults(func=_cmd_list)

    p_restore = sub.add_parser("restore", help="回到某个安全点")
    p_restore.add_argument("--to", required=True, help="安全点名")
    p_restore.add_argument("--branch", default="", help="不移动 HEAD，改为开一条分支指向它")
    p_restore.add_argument("--force", action="store_true", help="丢弃工作区改动")
    p_restore.set_defaults(func=_cmd_restore)

    p_status = sub.add_parser("status", help="看当前离最近的安全点有多远")
    p_status.set_defaults(func=_cmd_status)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
