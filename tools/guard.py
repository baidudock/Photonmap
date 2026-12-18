# -*- coding: utf-8 -*-
"""回归门禁：一条命令把「既有功能没被改坏」查完。

用户的底线原则（2026-12-18 明确要求）：
**软件更新、添加新功能时，没有新要求的既有功能不能受任何影响。**

单跑某几个测试不够 —— 2026-12-17 / 12-18 的事故都是「新测试全绿、既有功能坏掉」。
所以这里把几层守卫串成一条命令，任何一层不过就退出码 1：

1. 行为基线（tools/behavior_guard.py）—— 固定夹具跑两遍「打开 → 加载 → 接口」，
   与金标准逐字段比对（含第二次打开命中索引缓存）。几秒就能抓出行为回归。
2. pytest 全量（Windows 上跑）
3. JS 单测（node --test）
4. 模板真实渲染 + 源码与打包副本一致性（tools/check_templates.py）
5. （--full 才跑）真实浏览器端到端（tools/run_e2e.mjs）与密钥扫描

用法：
    python tools/guard.py            # 标准门禁：提交前 / 交付前跑这个
    python tools/guard.py --fast     # 只跑行为基线 + JS + 模板（几秒钟，改代码过程中的内循环）
    python tools/guard.py --full     # 加端到端与密钥扫描（发版 / 大改前）

改代码前先跑一遍 `--fast` 留存基线状态；改完再跑，行为基线报差异就先处理差异，
别急着解释「这是预期内的」—— 用户没提要求，既有行为就是冻结的。
"""

from __future__ import annotations

import argparse
import glob
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_PYTEST_DIR: Path | None = None


def _reconfigure_stdio() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


def _node() -> str:
    found = shutil.which("node")
    if not found:
        raise RuntimeError("找不到 node，可先跳过 JS 单测，但交付前必须补跑")
    return found


def _step_behavior() -> list[str]:
    return [sys.executable, str(ROOT / "tools" / "behavior_guard.py")]


def _step_pytest() -> list[str]:
    # 临时目录放仓库外并显式给 --basetemp / --junit-xml：
    # 默认的 pytest-of-<user> 清理会被环境里的批量删除保护拦下，
    # 测试全过也会以退出码 1 结束（2026-12-18 本机实测，见项目记忆）。
    global _PYTEST_DIR
    if _PYTEST_DIR is None:
        _PYTEST_DIR = Path(tempfile.mkdtemp(prefix="pm_pytest_"))
    run_dir = _PYTEST_DIR
    return [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "--basetemp",
        str(run_dir / "base"),
        "--junit-xml",
        str(run_dir / "junit.xml"),
    ]


def _step_js() -> list[str]:
    files = sorted(glob.glob(str(ROOT / "tests" / "js" / "*.test.mjs")))
    if not files:
        raise RuntimeError("tests/js/ 下没有找到 *.test.mjs")
    return [_node(), "--test", *files]


def _step_dist_fresh() -> list[str]:
    return [sys.executable, str(ROOT / "tools" / "check_dist_fresh.py")]


def _step_templates() -> list[str]:
    return [sys.executable, str(ROOT / "tools" / "check_templates.py")]


def _step_e2e() -> list[str]:
    return [_node(), str(ROOT / "tools" / "run_e2e.mjs"), "--python", sys.executable]


def _step_secrets() -> list[str]:
    return [sys.executable, str(ROOT / "tools" / "scan_secrets.py")]


def _build_steps(tier: str) -> list[tuple[str, list[str], str]]:
    """返回 [(显示名, 命令, 失败时看哪里), ...]，按从快到慢排。"""
    steps = [
        ("行为基线（既有功能冻结）", _step_behavior(), "tools/behavior_guard.py"),
        ("JS 单测", _step_js(), "tests/js/"),
        ("模板渲染与打包副本一致性", _step_templates(), "tools/check_templates.py"),
    ]
    if tier in ("standard", "full"):
        steps.append(("pytest 全量", _step_pytest(), "tests/"))
    if tier == "full":
        steps.append(("打包产物新鲜度", _step_dist_fresh(), "tools/check_dist_fresh.py"))
        steps.append(("端到端（真实浏览器）", _step_e2e(), "tools/e2e_*.mjs"))
        steps.append(("密钥扫描", _step_secrets(), "tools/scan_secrets.py"))
    return steps


def _run_step(argv: list[str]) -> tuple[int, str]:
    env = dict(os.environ)
    # 子进程统一走 UTF-8，Windows 控制台 / CI runner 不会因编码炸掉
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    proc = subprocess.run(
        argv,
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.returncode, proc.stdout or ""


def _summary_line(output: str) -> str:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    # node --test 的末尾是 TAP 汇总（# pass N / # fail N / # duration_ms）
    pass_lines = [line for line in lines if line.startswith(("# pass ", "# fail "))]
    if pass_lines:
        return " / ".join(pass_lines[:2])
    return lines[-1] if lines else "(无输出)"


def main(argv: list[str] | None = None) -> int:
    _reconfigure_stdio()
    parser = argparse.ArgumentParser(description="PhotonMap 回归门禁")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--fast", action="store_true", help="只跑行为基线 + JS 单测 + 模板校验")
    group.add_argument("--full", action="store_true", help="标准门禁 + 端到端 + 密钥扫描")
    args = parser.parse_args(argv)
    tier = "fast" if args.fast else "full" if args.full else "standard"

    print(f"回归门禁（{tier}）—— 工作目录：{ROOT}")
    print("原则：没有用户新要求的既有功能不能受任何影响；行为基线有差异先当回归修。\n")

    results: list[tuple[str, bool, float, str, str, str]] = []
    steps = _build_steps(tier)
    for name, cmd, hint in steps:
        print(f"▶ {name} ...", flush=True)
        started = time.monotonic()
        try:
            code, output = _run_step(cmd)
        except OSError as exc:
            code, output = 1, f"{type(exc).__name__}: {exc}"
        elapsed = time.monotonic() - started
        ok = code == 0
        results.append((name, ok, elapsed, output, hint, " ".join(cmd)))
        if ok:
            print(f"  通过（{elapsed:.1f}s）{_summary_line(output)}")
        else:
            print(f"  失败（{elapsed:.1f}s，退出码 {code}）")
            tail = [line for line in output.splitlines() if line.strip()][-40:]
            for line in tail:
                print("    " + line)
            print(f"  失败步骤：{name}；排查入口：{hint}")
            break

    print("\n===== 回归门禁结果 =====")
    passed = 0
    for name, ok, elapsed, _out, hint, _cmd in results:
        mark = "OK  " if ok else "FAIL"
        print(f"  [{mark}] {name}（{elapsed:.1f}s）")
        if ok:
            passed += 1
    executed = len(results)
    if passed == executed and executed == len(steps):
        print(f"全部通过：{passed}/{executed} 项。")
        return 0
    print(f"未通过：{passed}/{executed} 项（后续步骤未执行）。")
    print("红线：没有用户明确要求时，不要为了过门禁去改行为基线或放宽断言。")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
