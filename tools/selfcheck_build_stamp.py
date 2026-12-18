# -*- coding: utf-8 -*-
"""产物源码指纹机制的自检（CI 与本地共用）。

**为什么要有这个**：指纹机制是「用户拿到的 exe 是不是最新代码」的唯一精确判据。
机制本身要是坏了（比如比较函数写反了），那这个检查会永远说「一致」——
比没有检查更危险。所以要有一个独立的自检：造一个「源码变了」的情形，
确认 compare 一定报出来。

**为什么做成脚本文件而不是 CI 里内联**：CI 的 `test` job 跑在 Windows + PowerShell，
`python - <<'PY'` 是 bash 的 heredoc，PowerShell 会直接报
`ParserError: Missing file specification after redirection operator`。
（2026-12-18 踩过：v0.2.18 第一次推送时 CI 三个 Python 版本全红在这上面。）

用法：
    python tools/selfcheck_build_stamp.py
退出码 0 表示指纹机制正常。
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import write_build_stamp as bs  # noqa: E402


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

    dist = Path(tempfile.mkdtemp(prefix="pm_stamp_selfcheck_"))
    bs.write_stamp(dist)

    # 1) 刚写出来的指纹，与当前源码必须一致（不该报「另一版源码」）
    stale = [i for i in bs.compare(dist) if "另一版源码" in i]
    if stale:
        print("指纹自检失败：刚写的指纹就被判为「另一版源码」", file=sys.stderr)
        for item in stale:
            print("  - " + item, file=sys.stderr)
        return 1

    # 2) 改一个字节，必须被检出
    target = ROOT / "photonmap" / "__init__.py"
    original = target.read_bytes()
    try:
        target.write_bytes(original + b"\n")
        issues = [i for i in bs.compare(dist) if "另一版源码" in i]
        if not issues:
            print(
                "指纹自检失败：源码改了却没被发现 —— 产物新鲜度检查会永远说「一致」",
                file=sys.stderr,
            )
            return 1
    finally:
        target.write_bytes(original)

    print("指纹机制自检通过：源码改动能被检出")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
