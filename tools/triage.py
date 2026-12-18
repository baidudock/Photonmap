# -*- coding: utf-8 -*-
"""现场体检：出问题时一条命令拿到全部现场信息。

**为什么要有这个工具**：2026-12-18 那次排查，光是「搞清楚现场」就花了很久 ——
照片目录是哪个？工作目录（缩略图/索引/指纹）建在哪？里面有什么？
launcher 配置指向哪？有没有残留的旧进程占着端口？
服务日志里报了什么？当前代码是哪个提交？已经改了哪些文件？

这些信息分散在好几个地方，手工一个个查既慢又容易漏。
这里一条命令全部打印出来，输出可以直接粘给别人看。

用法：
    python tools/triage.py                 # 全量体检
    python tools/triage.py --dirs          # 只看目录与状态
    python tools/triage.py --save out.txt  # 同时存一份到文件
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _reconfigure_stdio() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


def _run(cmd: list[str], cwd: Path | None = None) -> str:
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd or ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return f"(执行失败：{exc})"


def _localappdata() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base)
    return Path.home() / "AppData" / "Local"


def _git_info() -> str:
    head = _run(["git", "rev-parse", "--short", "HEAD"])
    subject = _run(["git", "log", "-1", "--format=%s"])
    branch = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"])
    status = _run(["git", "status", "--short"])
    ahead = _run(["git", "rev-list", "--count", "origin/main..HEAD"])
    behind = _run(["git", "rev-list", "--count", "HEAD..origin/main"])
    lines = [
        f"当前提交：{head} {subject}",
        f"当前分支：{branch}",
        f"与 origin/main：领先 {ahead} 个提交 / 落后 {behind} 个提交",
    ]
    if status:
        lines.append("工作区有未提交改动：")
        lines.append(status)
    else:
        lines.append("工作区干净")
    tags = _run(["git", "tag", "--list", "safe/*", "--sort=-creatordate"])
    lines.append("安全点：" + (tags.splitlines()[0] if tags else "（无）"))
    return "\n".join(lines)


def _launcher_info() -> str:
    path = _localappdata() / "photonmap" / "launcher.json"
    if not path.exists():
        return f"launcher 配置不存在：{path}"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return f"launcher 配置读不出来：{path}（{exc}）"
    folders = data.get("folders") if isinstance(data, dict) else None
    lines = [f"launcher 配置：{path}"]
    if isinstance(folders, list):
        for item in folders:
            p = Path(str(item))
            exists = "存在" if p.is_dir() else "**不存在**"
            count = 0
            if p.is_dir():
                count = sum(1 for _ in p.rglob("*") if _.is_file())
            lines.append(f"  照片目录：{p}（{exists}，含 {count} 个文件）")
        if not folders:
            lines.append("  （没有记录照片目录）")
    return "\n".join(lines)


def _workdirs_info() -> str:
    base = _localappdata() / "photonmap"
    if not base.exists():
        return f"数据目录不存在：{base}"
    lines = [f"数据目录：{base}"]
    dirs = [d for d in base.iterdir() if d.is_dir()]
    for d in sorted(dirs, key=lambda x: x.stat().st_mtime, reverse=True)[:12]:
        files = list(d.iterdir())
        index = d / "index.json"
        fps = d / "fingerprints.json"
        thumbs = d / "files" / "thumbs"
        thumb_count = len(list(thumbs.iterdir())) if thumbs.exists() else 0
        lines.append(
            f"  {d.name}（{len(files)} 项，最近改动 {datetime.fromtimestamp(d.stat().st_mtime):%m-%d %H:%M}）"
            f" 索引={'有' if index.exists() else '无'}"
            f" 指纹={'有' if fps.exists() else '无'}"
            f" 缩略图={thumb_count}"
        )
    return "\n".join(lines)


def _logs_info(tail: int = 40) -> str:
    base = _localappdata() / "photonmap"
    lines = []
    for name in ("launcher.log", "server.log"):
        path = base / name
        if not path.exists():
            continue
        try:
            content = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        lines.append(f"--- {path}（最后 {tail} 行）---")
        lines.extend(content[-tail:])
        lines.append("")
    return "\n".join(lines) if lines else "（没有日志文件）"


def _processes_info() -> str:
    """还在跑的 PhotonMap / Python 进程 —— 端口被旧进程占着是常见坑。"""
    if os.name == "nt":
        out = _run(
            [
                "powershell", "-NoProfile", "-Command",
                "Get-CimInstance Win32_Process | Where-Object { $_.Name -match "
                "'PhotonMap|python' -and $_.CommandLine -match 'photonmap|PhotonMap' } | "
                "Select-Object ProcessId, Name, CommandLine | Format-List",
            ]
        )
    else:
        out = _run(["ps", "-eo", "pid,args"])
    return out or "（没有匹配的进程）"


def _ports_info() -> str:
    if os.name != "nt":
        return "（仅 Windows 上检查端口）"
    out = _run(
        [
            "powershell", "-NoProfile", "-Command",
            "Get-NetTCPConnection -State Listen | Where-Object { $_.LocalPort -ge 8000 -and "
            "$_.LocalPort -le 9999 } | Select-Object LocalAddress, LocalPort, OwningProcess | "
            "Format-Table -AutoSize",
        ]
    )
    return out or "（8000-9999 范围内没有监听端口）"


def _build_info() -> str:
    dist = ROOT / "dist"
    if not dist.exists():
        return "dist/ 不存在（没打过包）"
    lines = [f"dist/：{dist}"]
    for item in sorted(dist.iterdir()):
        if item.is_file():
            size = item.stat().st_size / 1024 / 1024
            mtime = datetime.fromtimestamp(item.stat().st_mtime)
            lines.append(f"  {item.name}（{size:.1f} MB，{mtime:%m-%d %H:%M}）")
        elif item.is_dir():
            lines.append(f"  {item.name}/（目录）")
    return "\n".join(lines)


def _guard_info() -> str:
    out = _run([sys.executable, str(ROOT / "tools" / "behavior_guard.py")])
    return out or "(没有输出)"


def main(argv: list[str] | None = None) -> int:
    _reconfigure_stdio()
    parser = argparse.ArgumentParser(description="PhotonMap 现场体检")
    parser.add_argument("--save", default="", help="把体检结果写到这个文件")
    parser.add_argument("--log-lines", type=int, default=40, help="日志各取最后多少行")
    args = parser.parse_args(argv)

    sections = [
        ("代码状态", _git_info()),
        ("launcher 配置（双击 exe 读的就是它）", _launcher_info()),
        ("数据目录（缩略图 / 索引 / 指纹）", _workdirs_info()),
        ("正在运行的进程", _processes_info()),
        ("监听中的端口（8000-9999）", _ports_info()),
        ("打包产物", _build_info()),
        ("日志", _logs_info(args.log_lines)),
        ("行为基线（既有功能是否被改坏）", _guard_info()),
    ]

    out: list[str] = []
    out.append("=" * 72)
    out.append(f"PhotonMap 现场体检　{datetime.now():%Y-%m-%d %H:%M:%S}")
    out.append(f"仓库：{ROOT}")
    out.append("=" * 72)
    for title, body in sections:
        out.append("")
        out.append(f"### {title}")
        out.append("-" * 72)
        out.append(body)

    text = "\n".join(out)
    print(text)
    if args.save:
        Path(args.save).write_text(text + "\n", encoding="utf-8")
        print(f"\n已保存：{args.save}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
