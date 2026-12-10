# -*- coding: utf-8 -*-
"""密钥扫描器的用例。

这个扫描器是 CI 里唯一拦「密钥进仓库」的关卡，它自己退化了就成了摆设。
所以既测「能抓到」，也测「不会误报」。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

from scan_secrets import PLACEHOLDER, scan_text  # noqa: E402


@pytest.mark.parametrize(
    "text,label",
    [
        ('key = "sk-ant-api03-' + "a" * 40 + '"', "Anthropic API key"),
        ('token = "ghp_' + "b" * 36 + '"', "GitHub token"),
        ('aws = "AKIA' + "C" * 16 + '"', "AWS access key id"),
        ('k = "AIza' + "d" * 35 + '"', "Google API key"),
        ('t = "gitee_' + "e" * 32 + '"', "Gitee token"),
        ('s = "xoxb-' + "f" * 12 + '"', "Slack token"),
    ],
)
def test_detects_real_looking_keys(text, label):
    """像真密钥的必须抓到。"""
    hits = scan_text(text)
    assert hits, f"没抓到：{text[:40]}"
    assert any(label in h for h, _ in hits), f"抓到了但标签不对：{hits}"


@pytest.mark.parametrize(
    "text",
    [
        'key = "TESTKEY"',
        'key = "your-api-key-here"',
        'ak = "<AMAP_KEY>"',
        'token = "{{ GITHUB_TOKEN }}"',
        "ak = ''",
        '# 密钥走环境变量，不写进代码',
        'cookie = "REDACTED"',
    ],
)
def test_ignores_placeholders(text):
    """占位符不该报警 —— 否则 CI 天天红，就没人看了。"""
    assert scan_text(text) == [], f"误报：{text[:40]} -> {scan_text(text)}"


def test_placeholder_pattern_covers_common_words():
    """占位符词表要覆盖常见的那些。"""
    for word in ("test", "dummy", "fake", "example", "placeholder", "redacted"):
        assert PLACEHOLDER.search(f"value={word}")


def test_ignores_short_hex_strings():
    """短的十六进制串（路径哈希之类）不是密钥。"""
    # asset_key 用的是路径哈希，16 位短，不该命中 32 位的规则
    assert scan_text('asset = "a1b2c3d4e5f6a7b8"') == []


def test_history_scan_finds_no_secrets():
    """扫当前仓库的历史不该有密钥 —— 有就说明仓库不干净。"""
    from scan_secrets import scan_history

    problems = scan_history()
    secrets = [text for severity, text in problems if severity == "secret"]
    assert secrets == [], "历史里有疑似密钥：" + "; ".join(secrets[:5])


def test_history_scan_finds_no_local_paths():
    """历史里也不该有本机路径。

    这条是 2026-12-04 加的：有个提交的信息里写了
    ``C://Users//<本机用户名>//AppData//...``，公开仓库里谁都能看到。
    工具脚本里的默认输出目录也该参数化，别写死盘符。
    """
    from scan_secrets import scan_history

    problems = scan_history()
    paths = [text for severity, text in problems if severity == "path"]
    assert paths == [], "历史里有本机路径：" + "; ".join(paths[:5])


def test_detects_local_paths():
    """本机绝对路径要被认出来（级别是 path，不是 secret）。

    示例路径用拼接拼出来 —— 写成字面量的话，这个测试文件自己会被扫成命中。
    """
    sample = "C:" + chr(92) + "Users" + chr(92) + "someone" + chr(92) + "AppData"
    hits = scan_text(f'ROOT = Path(r"{sample}")')
    assert hits, "没抓到 Windows 用户目录路径"
    assert hits[0][1] == "path", f"级别不对：{hits}"
    assert "路径" in hits[0][0], f"标签不对：{hits}"


def test_ignores_generic_user_path_wording():
    """``C:\\Users\\…\\Temp`` 这种泛指写法不算泄漏。

    文档里说明「用户目录长什么样」时会这么写 —— 它没有抖出任何人的
    真实用户名，不该报警，否则误报多了就没人看这个检查了。
    """
    ellipsis = chr(8230)
    sample = "C:" + chr(92) + "Users" + chr(92) + ellipsis + chr(92) + "Temp"
    assert scan_text(f"路径形如 {sample}") == []

    dots = "C:" + chr(92) + "Users" + chr(92) + "..." + chr(92) + "Temp"
    assert scan_text(f"路径形如 {dots}") == []


def test_worktree_has_no_hardcoded_local_paths():
    """工作树里不该有硬编码的本机路径。

    工具脚本的默认输出目录应该用 ``Path.home()`` 之类，或者干脆做成参数。
    """
    from scan_secrets import scan_worktree

    problems = scan_worktree()
    paths = [text for severity, text in problems if severity == "path"]
    assert paths == [], "工作树里有本机路径：" + "; ".join(paths[:5])


def test_main_returns_nonzero_when_paths_found(monkeypatch, capsys):
    """发现本机路径时 main() 必须返回非零 —— 否则 CI 会被掩盖。

    以前这里返回 0（注释写「路径不阻塞 CI」），于是：
      - CI 的 security job 报了问题却是绿的；
      - tests/test_scan_secrets.py 的断言又要求路径必须为空。
    **两处规则自相矛盾**：CI 看不出来，本地 pytest 却红。
    2026-12-10 的 CI 里就有过这种情况 —— 三个 Python job 全红，
    security job 反而绿着，排查方向被带偏了。

    这里直接钉住退出码，别再让它回到 0。
    """
    import scan_secrets

    sample = "C:" + chr(92) + "Users" + chr(92) + "someone" + chr(92) + "AppData"
    monkeypatch.setattr(
        scan_secrets, "scan_worktree",
        lambda: [("path", f"假命中 {sample}")],
    )
    monkeypatch.setattr(scan_secrets, "scan_history", lambda: [])

    assert scan_secrets.main() == 1
    assert "本机路径" in capsys.readouterr().err


def test_main_returns_zero_when_clean(monkeypatch):
    """没发现问题就返回 0。"""
    import scan_secrets

    monkeypatch.setattr(scan_secrets, "scan_worktree", lambda: [])
    monkeypatch.setattr(scan_secrets, "scan_history", lambda: [])

    assert scan_secrets.main() == 0


def test_git_output_is_decoded_as_utf8(monkeypatch):
    """读 Git 历史必须显式按 UTF-8 解码，不能依赖系统默认编码。

    2026-12-04 的 CI 曾因此挂掉：Windows runner 用 cp936 解 Git 输出，
    提交信息里的省略号（U+2026，UTF-8 是 E2 80 A6）被解成乱码甚至直接
    抛 UnicodeDecodeError，泛指路径的判断随之失效、误报本机路径。
    """
    import types

    import scan_secrets

    captured: dict[str, object] = {}

    def fake_run(*args, **kwargs):
        captured.update(kwargs)
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(scan_secrets.subprocess, "run", fake_run)
    scan_secrets.scan_history()
    scan_secrets.scan_commit_messages()
    assert captured.get("encoding") == "utf-8"
    assert captured.get("errors") == "replace"


def test_scan_history_error_returns_severity_pairs(monkeypatch):
    """Git 读失败时也得返回 (级别, 说明) 二元组，不能返回裸字符串。

    main() 会把每条问题解成两个字段；异常路径若返回字符串，就会在
    「本来已经出错」的当口再抛一次 ValueError，把真正的错误吞掉。
    """

    import scan_secrets

    def fake_run(*args, **kwargs):
        raise OSError("git 不存在")

    monkeypatch.setattr(scan_secrets.subprocess, "run", fake_run)
    problems = scan_secrets.scan_history()
    assert problems, "Git 读失败应该记录成问题，不该假装没事"
    for problem in problems:
        severity, message = problem
        assert severity in ("secret", "path")
        assert message
