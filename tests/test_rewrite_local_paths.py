"""tools/rewrite_local_paths.py 的替换规则单测。

**为什么要测**：这个工具用来清除 Git 历史里的本机路径泄漏。
它自己的源码里写着匹配模式 —— 写错了就清不掉真实泄漏，
而且「清不掉」是静默的（工具跑完了，历史里还留着）。

另外有一条硬约束：**这个文件自己不能被扫描器判为泄漏**。
tools/scan_secrets.py 的规则会认出「真实用户名」——
所以匹配模式必须用拼接构造，不能写字面量。
（tests/test_scan_secrets.py 里也是这么做的。）
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import rewrite_local_paths as rlp  # noqa: E402

BS = chr(92)
DBS = BS + BS


def _sample(user: str, tail: str, sep: str) -> str:
    return f"C:{sep}Users{sep}{user}{sep}{tail}"


class TestReplacement:
    def test_single_backslash_full_path(self):
        user = rlp._USER
        tail = "AppData" + BS + "Local" + BS + "PhotonMap" + BS + "build"
        src = _sample(user, tail, BS)
        out = rlp.rewrite(src)
        assert user not in out, "用户名没被替换掉"
        assert "LOCALAPPDATA" in out
        assert "PhotonMap" in out and "build" in out

    def test_double_backslash_full_path(self):
        """文件内容里的形态是双反斜杠 —— 也必须整个替换掉。

        之前这条只替换了前半截（``C:\\Users\\<用户>\\`` 变成 ``…``\\``），
        剩下 ``AppData\\\\Local\\\\PhotonMap\\\\build`` 还留着 ——
        看起来像替换过了，其实没清干净。
        """
        user = rlp._USER
        tail = "AppData" + DBS + "Local" + DBS + "PhotonMap" + DBS + "build"
        src = _sample(user, tail, DBS)
        out = rlp.rewrite(src)
        assert user not in out
        assert "AppData" not in out, "尾巴没被替换掉：" + out
        assert "LOCALAPPDATA" in out

    def test_double_backslash_photomap_only(self):
        user = rlp._USER
        tail = "AppData" + DBS + "Local" + DBS + "PhotonMap"
        out = rlp.rewrite(_sample(user, tail, DBS))
        assert user not in out
        assert "AppData" not in out

    def test_username_only(self):
        user = rlp._USER
        for sep in (BS, DBS):
            out = rlp.rewrite(f"C:{sep}Users{sep}{user}{sep}")
            assert user not in out
            assert "…" in out, "泛指写法不对：" + out

    def test_four_backslash_form(self):
        """四反斜杠形态：Python 源码里写「表示双反斜杠的字面量」时用。

        形如 ``"C:\\\\\\\\Users\\\\\\\\<用户名>\\\\\\\\..."``。
        只加单/双反斜杠的规则匹配不到它 —— 上一版就是漏在这里，
        重写工具自己的历史版本清不掉。
        """
        user = rlp._USER
        quad = BS * 4
        out = rlp.rewrite(f"C:{quad}Users{quad}{user}{quad}")
        assert user not in out, "四反斜杠形态没清掉：" + out
        assert "…" in out

    def test_all_forms_are_cleared(self):
        """一个提交里可能同时出现好几种形态 —— 必须全都清掉。

        真实场景：tools/rewrite_local_paths.py 的源码里同时有
        单反斜杠（注释）、双反斜杠（普通字面量）、
        四反斜杠（表示双反斜杠的字面量）三种形态。
        """
        user = rlp._USER
        for sep in (BS, BS * 2, BS * 4):
            for tail in ("AppData", "AppData" + BS + "Local"):
                src = f"C:{sep}Users{sep}{user}{sep}{tail}"
                out = rlp.rewrite(src)
                assert user not in out, f"分隔符 {len(sep)} 个时没清掉：" + out

    def test_generic_wording_is_untouched(self):
        """泛指写法不该被改 —— 它本来就没泄漏。"""
        generic = f"C:{BS}Users{BS}…{BS}Temp"
        assert rlp.rewrite(generic) == generic

    def test_unrelated_path_is_untouched(self):
        unrelated = f"C:{BS}Windows{BS}System32"
        assert rlp.rewrite(unrelated) == unrelated

    def test_percent_sign_is_not_in_replacement(self):
        """替换串里不能有裸的 `%`。

        --msg-filter 的内容会过 shell，``%L`` 会被当成 printf 的格式符。
        """
        for old, new in rlp.REPLACEMENTS:
            assert "%" not in new, "替换串里有裸 %：" + new


class TestNoLiteralUsername:
    def test_source_does_not_contain_a_literal_user_path(self):
        """这个文件自己不能被判为泄漏。

        匹配模式必须是拼接出来的 —— 写死用户名等于又抖出去一次。
        """
        source = (ROOT / "tools" / "rewrite_local_paths.py").read_text(encoding="utf-8")
        # 拼出「盘符: + Users + 反斜杠 + 用户名」的形态，看源码里有没有
        for sep in (BS, DBS):
            needle = f"C:{sep}Users{sep}{rlp._USER}"
            assert needle not in source, "源码里写了字面的用户名路径"

    def test_scanner_does_not_flag_this_file(self):
        """用真实的扫描器验一遍 —— 这才是权威判据。"""
        sys.path.insert(0, str(ROOT / "tools"))
        try:
            import scan_secrets
        finally:
            sys.path.pop(0)

        hits = [
            text for severity, text in scan_secrets.scan_worktree()
            if severity == "path"
            and "rewrite_local_paths" in text
        ]
        assert hits == [], "扫描器把工具自己判成泄漏了：" + "; ".join(hits)


class TestUserResolution:
    def test_user_comes_from_environment(self):
        """用户名从环境变量取，不写死在源码里。"""
        expected = os.environ.get("USERNAME") or os.environ.get("USER")
        if expected:
            assert rlp._USER == expected

    def test_fallback_when_no_env(self):
        """没有环境变量时回退到占位符 —— 不能是空串（那会匹配一切）。"""
        assert rlp._USER
        assert len(rlp._USER) > 0
