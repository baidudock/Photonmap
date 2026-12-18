# -*- coding: utf-8 -*-
"""检查打包产物是不是比源码旧（用户双击的 exe 到底装的是哪版代码）。

**为什么要有这个工具**：2026-12-18 用户说「在封装的软件中没法打开，浏览器中可以」——
排查后才发现：他双击的 `dist/PhotonMap/PhotonMap.exe` 是**上一次打包的旧版本**，
今天的修复根本没进去（源码改了但没重跑 `build_exe.ps1`）。
这种「源码是新的、产物是旧的」的状态没有任何自动检查能拦住，
于是同一个问题被反复复现了好几轮，白白浪费大量时间。

这里做两件事：
1. **产物 vs 源码的新旧**：产物里的 exe 必须比所有源码文件都新。
   不新 → 明确告诉用户「重跑 `build_exe.ps1`」。
2. **产物 vs 当前提交**：产物的时间戳必须晚于最近一次改动源码的提交时间，
   否则说明「改了代码但没重新打包」。

**注意**：PyInstaller 把 Python 代码打进 exe 内部的 PYZ，无法逐字节比对源码，
所以这里用**时间戳 + 模板逐字节比对**（模板能直接比对，是硬证据）两条腿走路。
模板一致但时间戳落后 → 几乎可以肯定是「改了 Python 代码没重新打包」。

用法：
    python tools/check_dist_fresh.py            # 检查 dist/PhotonMap/
    python tools/check_dist_fresh.py --dist-dir <别的目录>
    python tools/check_dist_fresh.py --quiet    # 只在有问题时输出
"""

from __future__ import annotations

import argparse
import hashlib
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tools import write_build_stamp as build_stamp  # noqa: E402

DEFAULT_DIST = ROOT / "dist" / "PhotonMap"
# 这些是打包产物里的入口 exe
EXE_NAMES = ("PhotonMap.exe", "PhotonMapCli.exe")


def _reconfigure_stdio() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def _git(*args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _newest_source_mtime() -> tuple[float, Path]:
    """最新的源码文件修改时间。"""
    newest = 0.0
    newest_path = ROOT
    for pattern in ("photonmap/**/*.py", "photonmap/templates/**/*"):
        for path in ROOT.glob(pattern):
            if not path.is_file():
                continue
            mtime = path.stat().st_mtime
            if mtime > newest:
                newest = mtime
                newest_path = path
    return newest, newest_path


def _last_commit_time() -> tuple[float, str]:
    """最近一次**动到打包内容**的提交时间。

    只看 `photonmap/` 下的文件：改动 `tools/`、`tests/`、文档不影响 exe，
    拿它们判断「产物过时」会天天误报（实测 2026-12-18）。
    """
    out = _git("log", "-1", "--format=%ct", "--", "photonmap")
    try:
        return float(out), _git("log", "-1", "--format=%h %s", "--", "photonmap")
    except ValueError:
        return 0.0, ""


def _template_diff(dist_dir: Path) -> list[str]:
    """源码模板与产物模板的差异（逐字节；能直接比对，是硬证据）。"""
    src = ROOT / "photonmap" / "templates"
    dst = dist_dir / "_internal" / "photonmap" / "templates"
    if not dst.exists():
        return [f"产物里没有模板目录：{dst}"]
    issues: list[str] = []
    for path in sorted(src.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(src)
        # spec 明确把 .md 排除在包外（见 packaging/photonmap.spec）
        if path.suffix.lower() == ".md":
            continue
        target = dst / rel
        if not target.exists():
            issues.append(f"产物缺少模板：{rel}")
        elif _digest(path) != _digest(target):
            issues.append(f"模板内容不同：{rel}")
    return issues


def check(dist_dir: Path) -> list[str]:
    """返回问题列表；空列表表示产物是新的。

    **优先用源码指纹**（打包时写进产物的 sha256）—— 精确、不会误报。
    没有指纹的旧产物（2026-12-18 之前打的）才退回时间戳判断，
    并明确提示「重跑打包才有精确判据」。
    """
    issues: list[str] = []
    if not dist_dir.exists():
        return [f"产物目录不存在：{dist_dir}（还没打过包）"]

    exes = [dist_dir / name for name in EXE_NAMES if (dist_dir / name).exists()]
    if not exes:
        return [f"{dist_dir} 里没有找到 {EXE_NAMES[0]} / {EXE_NAMES[1]}"]

    # 1) 源码指纹（精确判据）
    stamp_issues = build_stamp.compare(dist_dir)
    if stamp_issues:
        issues.extend(stamp_issues)
    has_stamp = build_stamp.read_stamp(dist_dir) is not None

    # 2) 时间戳（兜底判据，指纹缺失时用）
    # **有指纹时不要用时间戳判「源码比产物新」** —— 指纹已经精确回答了
    # 「是不是同一版源码」，时间戳只会在「文件被改过又改回去」时误报
    # （CI 的指纹自检就会临时改一下 __init__.py 再改回去）。
    newest_exe = max(exes, key=lambda p: p.stat().st_mtime)
    exe_mtime = newest_exe.stat().st_mtime
    src_mtime, src_path = _newest_source_mtime()
    if not has_stamp and src_mtime > exe_mtime + 1:
        issues.append(
            f"源码比产物新：最新的源码是 {src_path.relative_to(ROOT)}，"
            f"产物 exe 早于它 —— 用户双击的 exe 里没有这些改动"
        )

    commit_time, commit_label = _last_commit_time()
    if not has_stamp and commit_time and commit_time > exe_mtime + 1:
        issues.append(
            f"最近一次改动打包内容的提交（{commit_label}）晚于产物 —— "
            "改完代码没有重跑打包"
        )

    # 3) 模板逐字节（硬证据，能直接比对）
    issues.extend(_template_diff(dist_dir))

    if not has_stamp and not issues:
        issues.append(
            "产物没有源码指纹（2026-12-18 之前打的包），无法精确证明它对应哪版代码"
        )
    return issues


def main(argv: list[str] | None = None) -> int:
    _reconfigure_stdio()
    parser = argparse.ArgumentParser(description="检查打包产物是否比源码旧")
    parser.add_argument("--dist-dir", default=str(DEFAULT_DIST), help="产物目录")
    parser.add_argument("--quiet", action="store_true", help="只在有问题时输出")
    args = parser.parse_args(argv)

    dist_dir = Path(args.dist_dir)
    issues = check(dist_dir)

    if not issues:
        if not args.quiet:
            exes = [dist_dir / name for name in EXE_NAMES if (dist_dir / name).exists()]
            newest = max(exes, key=lambda p: p.stat().st_mtime)
            print(
                f"产物是最新的：{newest.name}（{newest.stat().st_mtime:.0f}）"
                "晚于所有源码改动，模板也逐字节一致"
            )
        return 0

    print("打包产物已经过时 —— 用户双击的 exe 里没有最新改动：", file=sys.stderr)
    for item in issues:
        print(f"  - {item}", file=sys.stderr)
    print(
        "\n修复：重跑打包（会先自检源码与产物一致性，不一致直接报错退出）\n"
        "    .\\build_exe.ps1",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
