#!/usr/bin/env python
"""把提交信息与文件内容里的本机路径换成泛指写法。

两种用法：
  1. 作为 git filter-branch 的 --msg-filter：内容从 **stdin** 读
     （filter-branch 传的是提交信息本身，没有文件名参数）
  2. 作为 --tree-filter：传入文件路径，就地改写该文件

为什么必须改历史：4e42a9e 把 ``C:\\Users\\<用户名>\\...`` 写进了提交信息与
注释。公开仓库里这会暴露构建机器的用户名与目录结构，
而 tests/test_scan_secrets.py 的 test_history_scan_finds_no_local_paths
会因此失败（CI 的 test job 用浅克隆时看不到历史，掩盖了这个问题）。

**为什么用 Python 而不是 sed**：反斜杠在 sed 的正则与替换里要写成
``\\\\``，多层嵌套（shell → git → sed）之后极易写错 ——
实测一次就把 ``C:\\Users`` 变成了 ``C://Users``（反斜杠被当转义符吃掉）。
Python 里直接用字符串替换，没有转义层。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# 具体的用户目录路径 → 泛指写法。
#
# **匹配模式不能写成字面量**：扫描器（tools/scan_secrets.py）会把
# 「真实用户名」当成泄漏 —— 它要防的正是这个。而这个文件自己写着
# 「C:\Users\<用户名>\...」就等于又把名字抖出来了。
#
# 所以用拼接构造：反斜杠用 chr(92)，用户名由环境变量或默认值给。
# 跟 tests/test_scan_secrets.py 里的做法一致（那里也是拼接的）。
#
# 两种形态都要处理：
#   提交信息里是单反斜杠：C:\Users\<用户名>\AppData\Local\PhotonMap\build
#   文件内容里是双反斜杠：C:\\Users\\<用户名>\\AppData\\Local\\PhotonMap\\build
_BS = chr(92)  # 一个反斜杠
_DBS = _BS + _BS  # 两个反斜杠（Python 源码里的写法）

# 要清理的用户名。默认用环境变量里的用户名；没有就回退到一个占位。
# **不要把真实用户名写进源码** —— 那正是要清除的东西。
_USER = os.environ.get("USERNAME") or os.environ.get("USER") or "someone"


def _pattern(user: str, rest: str, sep: str) -> str:
    """拼出 ``C:<sep>Users<sep><用户><sep><rest>`` 形态的匹配模式。

    sep 决定反斜杠的数量：``_BS`` 用于提交信息里的单反斜杠形态，
    ``_DBS`` 用于文件内容里的双反斜杠形态。
    """
    return f"C:{sep}Users{sep}{user}{sep}{rest}"


# 整条路径的尾巴。用分隔符拼出来，两种形态各一份。
_TAIL_SINGLE = "AppData" + _BS + "Local" + _BS + "PhotonMap"
_TAIL_DOUBLE = "AppData" + _DBS + "Local" + _DBS + "PhotonMap"

REPLACEMENTS = [
    # 最长的优先：整条路径先换掉，别被下面的短规则先截断
    #
    # 替换串里**不能出现裸的 `%`**：--msg-filter 的内容会经过
    # filter-branch 的 shell 处理，``%L`` 会被当成 printf 的格式符
    # —— 实测把提交标题里的「0.2.11」改成了「2026.11」。
    # 所以这里用 ``LOCALAPPDATA``（不带百分号）这种泛指写法。
    (
        _pattern(_USER, _TAIL_SINGLE + _BS + "build", _BS),
        "``LOCALAPPDATA" + _BS + "PhotonMap" + _BS + "build``",
    ),
    (
        _pattern(_USER, _TAIL_DOUBLE + _DBS + "build", _DBS),
        "``LOCALAPPDATA" + _BS + "PhotonMap" + _BS + "build``",
    ),
    (
        _pattern(_USER, _TAIL_SINGLE, _BS),
        "``LOCALAPPDATA" + _BS + "PhotonMap``",
    ),
    (
        _pattern(_USER, _TAIL_DOUBLE, _DBS),
        "``LOCALAPPDATA" + _BS + "PhotonMap``",
    ),
    # 剩下的用户名一律换成泛指写法（扫描器认「…」这种占位）
    ("C:" + _BS + "Users" + _BS + _USER + _BS, "``…``" + _BS),
    ("C:" + _DBS + "Users" + _DBS + _USER + _DBS, "``…``" + _BS),
    ("C:" + _BS + "Users" + _BS + _USER, "``…``"),
    ("C:" + _DBS + "Users" + _DBS + _USER, "``…``"),
    # **四反斜杠形态**：Python 源码里写「表示双反斜杠的字面量」时用四个。
    # 形如 ``"C:\\\\Users\\\\<用户名>\\\\..."`` —— 上一条规则的 _DBS 形态
    # 匹配不到它（分隔符数量不对），所以要单独加。
    ("C:" + _DBS + _DBS + "Users" + _DBS + _DBS + _USER + _DBS + _DBS,
     "``…``" + _BS + _BS),
    ("C:" + _DBS + _DBS + "Users" + _DBS + _DBS + _USER,
     "``…``"),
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
