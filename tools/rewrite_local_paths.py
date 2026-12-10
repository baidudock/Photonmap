#!/usr/bin/env python
"""把提交信息与文件内容里的本机路径换成泛指写法。

两种用法：
  1. 作为 git filter-branch 的 --msg-filter：内容从 **stdin** 读
     （filter-branch 传的是提交信息本身，没有文件名参数）
  2. 作为 --tree-filter：传入文件路径，就地改写该文件

为什么必须改历史：4e42a9e 把 ````…``\...`` 写进了提交信息与
注释。公开仓库里这会暴露构建机器的用户名与目录结构，
而 tests/test_scan_secrets.py 的 test_history_scan_finds_no_local_paths
会因此失败（CI 的 test job 用浅克隆时看不到历史，掩盖了这个问题）。

**为什么用 Python 而不是 sed**：反斜杠在 sed 的正则与替换里要写成
``\\\\``，多层嵌套（shell → git → sed）之后极易写错 ——
实测一次就把 ``C:\\Users`` 变成了 ``C://Users``（反斜杠被当转义符吃掉）。
Python 里直接用字符串替换，没有转义层。
"""

from __future__ import annotations

import sys
from pathlib import Path

# 具体的用户目录路径 → 泛指写法。
# 两种形态都要处理：
#   提交信息里是单反斜杠：``LOCALAPPDATA\PhotonMap\build``
#   文件内容里是双反斜杠：``LOCALAPPDATA\PhotonMap\build``
REPLACEMENTS = [
    # 最长的优先：整条路径先换掉，别被下面的短规则先截断
    #
    # 替换串里**不能出现裸的 `%`**：--msg-filter 的内容会经过
    # filter-branch 的 shell 处理，``%L`` 会被当成 printf 的格式符
    # —— 实测把提交标题里的「0.2.11」改成了「2026.11」。
    # 所以这里用 ``LOCALAPPDATA``（不带百分号）这种泛指写法。
    (
        "``LOCALAPPDATA\PhotonMap\build``",
        "``LOCALAPPDATA\\PhotonMap\\build``",
    ),
    (
        "``…``\\AppData\\\\Local\\\\PhotonMap\\\\build",
        "``LOCALAPPDATA\\PhotonMap\\build``",
    ),
    (
        "``LOCALAPPDATA\PhotonMap``",
        "``LOCALAPPDATA\\PhotonMap``",
    ),
    (
        "``…``\\AppData\\\\Local\\\\PhotonMap",
        "``LOCALAPPDATA\\PhotonMap``",
    ),
    # 剩下的用户名一律换成泛指写法（扫描器认「…」这种占位）
    ("``…``\", "``…``\\"),
    ("``…``\\", "``…``\\"),
    ("``…``", "``…``"),
    ("``…``", "``…``"),
]


def rewrite(text: str) -> str:
    for old, new in REPLACEMENTS:
        text = text.replace(old, new)
    return text


def main() -> int:
    if len(sys.argv) >= 2:
        path = Path(sys.argv[1])
        if not path.is_file():
            return 0
        original = path.read_text(encoding="utf-8")
        updated = rewrite(original)
        if updated != original:
            path.write_text(updated, encoding="utf-8")
        return 0
    # stdin 模式
    sys.stdout.write(rewrite(sys.stdin.read()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
