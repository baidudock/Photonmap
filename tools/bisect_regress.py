# -*- coding: utf-8 -*-
"""自动二分：一条命令找出「是哪个提交把既有功能改坏了」。

**为什么要有这个工具**：2026-12-18 那次排查浪费了大量时间 ——
因为「打开软件是空白」只在真实目录 + 真实启动路径上才复现，
手工对比提交既慢又不可靠（要开 exe、等几十秒、肉眼看页面）。
这里把「判定」自动化：用 `tools/behavior_guard.py` 的金标准快照做 oracle，
`git bisect` 在提交区间里二分，每个候选提交都在独立 worktree 里跑一遍
行为基线，第一次不一致的提交就是元凶。

**用法**：

    # 已知好点（最后一次确认正常）与坏点（当前 HEAD）
    python tools/bisect_regress.py --good v0.2.17 --bad HEAD

    # 或者只给坏点，好点自动取「最近一个打了 safe/* 标记的提交」
    python tools/bisect_regress.py --bad HEAD

    # 只跑「指定的那个提交」是不是好的（确认某次改动安全）
    python tools/bisect_regress.py --check <commit>

判定用哪一套 oracle，按优先级：
1. `--oracle behavior`（默认）：行为基线快照 —— 覆盖数据、界面字段、分组、
   候选、副本标记、坐标基准、加载三态，能抓住「功能坏了」；
2. `--oracle pytest`：跑 pytest（慢，但能抓住底层回归）；
3. `--oracle both`：两者都要过。

**注意**：`git bisect` 会改动当前仓库的 HEAD（切到 detached 状态）。
本工具**不使用** `git bisect run`，而是自己在临时 worktree 里逐个检出 ——
不碰主工作区，也不用 `git stash`（并行会话下 stash 是禁区，见 AGENTS.md）。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GOLDEN = ROOT / "tests" / "golden" / "behavior_baseline.json"


def _reconfigure_stdio() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


def _git(*args: str, cwd: Path | None = None) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd or ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} 失败：\n{proc.stdout}")
    return proc.stdout


def _git_ok(*args: str, cwd: Path | None = None) -> tuple[bool, str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd or ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.returncode == 0, proc.stdout


def _python() -> str:
    """优先用项目虚拟环境（依赖齐全），否则用当前解释器。"""
    venv = ROOT / ".venv" / "Scripts" / "python.exe"
    if venv.exists():
        return str(venv)
    return sys.executable


def _resolve(ref: str) -> str:
    """把 ref（分支 / tag / 提交号）解析成完整 sha。"""
    out = _git("rev-parse", "--verify", f"{ref}^{{commit}}").strip()
    if not out:
        raise RuntimeError(f"找不到提交：{ref}")
    return out


def _subject(sha: str) -> str:
    return _git("log", "-1", "--format=%h %s", sha).strip()


def _commits_between(good: str, bad: str) -> list[str]:
    """good..bad 的提交列表（旧 → 新）。"""
    out = _git("rev-list", "--reverse", f"{good}..{bad}").strip()
    return [line.strip() for line in out.splitlines() if line.strip()]


def _ancestors(good: str, bad: str) -> list[str]:
    """good 的祖先链上、bad 之前的提交（旧 → 新）。

    用来在「不只一条直线历史」时也能覆盖主干。
    """
    out = _git("rev-list", "--reverse", "--ancestry-path", f"{good}..{bad}").strip()
    return [line.strip() for line in out.splitlines() if line.strip()]


class _Worktree:
    """临时检出：二分期间用的隔离目录，绝不碰主工作区。"""

    def __init__(self, base: Path):
        self.base = base
        self.path = base / "candidate"

    def checkout(self, sha: str) -> None:
        if self.path.exists():
            self._run("worktree", "remove", "--force", str(self.path))
        self._run("worktree", "add", "--detach", str(self.path), sha)

    def remove(self) -> None:
        if self.path.exists():
            self._run("worktree", "remove", "--force", str(self.path))
        self._run("worktree", "prune")

    def _run(self, *args: str) -> None:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} 失败：\n{proc.stdout}")


def _run_oracle(
    sha: str,
    worktree: Path,
    oracle: str,
    python: str,
    golden: Path | None = None,
) -> tuple[bool, str]:
    """在指定检出上跑判定。返回 (是否通过, 输出)。

    `golden` 为 None 时用主仓库当前基线；给了就用它（历史安全点处的基线）。
    """
    env = dict(os.environ)
    # 让被测代码接管 photonmap 包；基线从指定位置读
    env["PHOTONMAP_PKG_ROOT"] = str(worktree)
    env["PHOTONMAP_GOLDEN"] = str(golden or GOLDEN)
    env["PYTHONPATH"] = str(worktree)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"

    parts: list[list[str]] = []
    if oracle in ("behavior", "both"):
        parts.append([python, str(ROOT / "tools" / "behavior_guard.py")])
    if oracle in ("pytest", "both"):
        run_dir = Path(tempfile.mkdtemp(prefix="pm_bisect_pytest_"))
        parts.append([
            python, "-m", "pytest", "-q",
            "--basetemp", str(run_dir / "base"),
            "--junit-xml", str(run_dir / "junit.xml"),
        ])

    outputs: list[str] = []
    ok = True
    for cmd in parts:
        proc = subprocess.run(
            cmd,
            cwd=str(worktree),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        outputs.append(f"$ {' '.join(cmd[1:])}\n{proc.stdout}")
        if proc.returncode != 0:
            ok = False
    return ok, "\n".join(outputs)


def _find_good_auto() -> str:
    """自动找好点：最近一个打了 `safe/*` 标记的提交，找不到就用最新 tag。"""
    out = _git("tag", "--list", "safe/*", "--sort=-creatordate").strip()
    if out:
        first = out.splitlines()[0].strip()
        return _resolve(f"{first}^{{commit}}")
    tags = _git("tag", "--list", "v*", "--sort=-creatordate").strip().splitlines()
    if tags:
        return _resolve(f"{tags[0].strip()}^{{commit}}")
    raise RuntimeError("找不到可用的好点：请用 --good 指定")


def _baseline_from(ref: str) -> Path | None:
    """取某个提交处的行为基线（如果那个提交里有这个文件）。

    安全点（safe/* 标签）打在哪，基线就冻在那 —— 二分历史时用**当时**的
    基线判定才公平：老版本本来就没有后来的新功能，拿今天的基线去判它
    会把「功能还没做」误报成「功能被改坏」。
    """
    ok, content = _git_ok("show", f"{ref}:tests/golden/behavior_baseline.json")
    if not ok or not content.strip():
        return None
    target = Path(tempfile.mkdtemp(prefix="pm_bisect_base_")) / "behavior_baseline.json"
    target.write_text(content, encoding="utf-8")
    return target


def _bisect(
    good: str,
    bad: str,
    oracle: str,
    python: str,
    worktree: _Worktree,
    golden: Path | None = None,
) -> dict:
    """二分：返回 {first_bad, commits_tested, log}。"""
    commits = _commits_between(good, bad)
    if not commits:
        # good 与 bad 相邻或 bad 不是 good 的后代
        commits = _ancestors(good, bad)
    if not commits:
        raise RuntimeError(f"{good[:8]}..{bad[:8]} 之间没有提交可二分")

    log: list[dict] = []
    tested: list[str] = []

    def check(sha: str) -> bool:
        label = _subject(sha)
        print(f"  检验 {label}", flush=True)
        worktree.checkout(sha)
        ok, output = _run_oracle(sha, worktree.path, oracle, python, golden)
        tested.append(sha)
        log.append({"sha": sha, "ok": ok, "subject": label, "output": output})
        print(f"    → {'通过' if ok else '不通过'}", flush=True)
        return ok

    # 先确认两端：好点必须通过、坏点必须不通过 —— 否则说明前提不成立
    print("确认好点…", flush=True)
    good_ok = check(good)
    print("确认坏点…", flush=True)
    bad_ok = check(bad)

    if good_ok and bad_ok:
        raise RuntimeError(
            "好点与坏点**都**通过了判定 —— 说明问题不在这些提交里。\n"
            "可能原因：① 坏点其实没问题（问题在环境 / 数据目录 / 配置）；\n"
            "          ② 基线太宽松，用 --oracle both 或 --oracle pytest 再试；\n"
            "          ③ 好点选得太新（好点之后新增的功能还没被基线覆盖）。"
        )
    if not good_ok:
        raise RuntimeError(
            f"好点 {_subject(good)} 居然不通过判定 —— 前提不成立。\n"
            "请换一个 --good（比如最后一个确认能用的版本）。"
        )
    if bad_ok:
        raise RuntimeError(
            f"坏点 {_subject(bad)} 居然通过了判定 —— 那个提交其实没问题，\n"
            "问题可能在别处（环境、数据目录残留、配置）。用 --oracle both 再试。"
        )

    # 二分：好点 = 通过、坏点 = 不通过
    lo, hi = 0, len(commits) - 1
    # commits[0] 是 good 的下一个提交
    first_bad_index = hi
    while lo <= hi:
        mid = (lo + hi) // 2
        sha = commits[mid]
        if check(sha):
            lo = mid + 1
        else:
            first_bad_index = mid
            hi = mid - 1
        if lo > hi:
            break

    first_bad = commits[first_bad_index]
    return {"first_bad": first_bad, "commits_tested": tested, "log": log}


def _check_one(sha: str, oracle: str, python: str, worktree: _Worktree) -> bool:
    worktree.checkout(sha)
    ok, output = _run_oracle(sha, worktree.path, oracle, python)
    print(output[-4000:])
    return ok


def main(argv: list[str] | None = None) -> int:
    _reconfigure_stdio()
    parser = argparse.ArgumentParser(description="自动二分：找出改坏既有功能的提交")
    parser.add_argument("--good", help="已知正常的提交（默认取最近的 safe/* 标记或最新 tag）")
    parser.add_argument("--bad", help="已知有问题的提交（默认 HEAD）")
    parser.add_argument("--check", help="只检验这一个提交是不是好的")
    parser.add_argument(
        "--oracle",
        default="behavior",
        choices=("behavior", "pytest", "both"),
        help="判定方式：行为基线快照 / pytest / 两者都要过（默认 behavior）",
    )
    parser.add_argument("--json", default="", help="把结果写到 JSON 文件")
    parser.add_argument("--keep-worktree", action="store_true", help="保留临时检出便于手工复查")
    args = parser.parse_args(argv)

    python = _python()
    base = Path(tempfile.mkdtemp(prefix="pm_bisect_"))
    worktree = _Worktree(base)
    try:
        if args.check:
            sha = _resolve(args.check)
            print(f"检验 {_subject(sha)}（oracle={args.oracle}）")
            ok = _check_one(sha, args.oracle, python, worktree)
            print(("通过：这个提交没有破坏既有行为" if ok else "不通过：这个提交破坏了既有行为"))
            return 0 if ok else 1

        bad = _resolve(args.bad or "HEAD")
        good = _resolve(args.good) if args.good else _find_good_auto()
        print(f"好点：{_subject(good)}")
        print(f"坏点：{_subject(bad)}")
        print(f"判定：{args.oracle}")

        # 基线：优先用好点**当时**的那份（老版本本来就没有后来的新功能，
        # 拿今天的基线去判它会把「功能还没做」误报成「功能被改坏」）。
        golden = _baseline_from(good)
        if golden is not None:
            print(f"基线：好点当时的快照（{golden.name}）")
        else:
            golden = GOLDEN
            print("基线：主仓库当前快照（好点处没有基线文件）")
        print()

        result = _bisect(good, bad, args.oracle, python, worktree, golden)

        print("\n===== 二分结果 =====")
        print(f"第一个改坏的提交：{_subject(result['first_bad'])}")
        print(f"检验过的提交数：{len(result['commits_tested'])}")
        print("\n逐步记录：")
        for item in result["log"]:
            print(f"  [{'通过' if item['ok'] else '不通过'}] {item['subject']}")

        culprit = result["first_bad"]
        print("\n===== 怎么查这个提交 =====")
        print(f"  看改了什么：  git show --stat {culprit}")
        print(f"  看完整差异：  git show {culprit}")
        print(f"  复原到提交前：git revert --no-commit {culprit}")
        print(f"  回到之前的好版本：git checkout {good[:8]}")
        print(f"  在临时检出里手工复现：{worktree.path}")

        if args.json:
            Path(args.json).write_text(
                json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            print(f"\n明细已写入：{args.json}")
        return 0
    except Exception as exc:  # noqa: BLE001 - 出错要给人看得懂的提示
        print(f"二分失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        if args.keep_worktree:
            print(f"\n临时检出保留在：{worktree.path}")
        else:
            worktree.remove()
            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
