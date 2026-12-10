"""P3 的规范性清理：钉住几条容易被慢慢破坏掉的约定。

这些都是「改了不会立刻报错、但日子久了会出事」的地方：
私有名从兼容层漏出去、惰性单例的竞态、规范与实现对不上。
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def test_server_module_exports_no_private_names():
    """``photonmap.server`` 只导出公开名。

    下划线前缀表示「模块内部」。兼容层再导出它等于取消这个约定 ——
    下游会开始依赖本不该依赖的东西，以后重构就得一直背着。

    真实模块（``photonmap.library`` / ``photonmap.live``）里仍然有私有名，
    需要的人从那里导入。
    """
    from photonmap import server

    leaked = [
        name
        for name in dir(server)
        if name.startswith("_") and not name.startswith("__")
    ]
    assert leaked == [], f"server.py 漏出了私有名：{leaked}"


def test_private_names_are_reachable_from_their_real_modules():
    """私有名没有消失，只是搬回了各自的模块。

    这条与上一条配对：只查「不导出」不够，得确认它们还在能拿到的地方，
    否则重构会真的把功能删掉。
    """
    from photonmap.library import _entry_from_json, _record_to_json
    from photonmap.live import _FullCache, _PhotosCache, _prune_cache

    assert callable(_entry_from_json)
    assert callable(_record_to_json)
    assert _FullCache is not None
    assert _PhotosCache is not None
    assert callable(_prune_cache)


def test_server_dep_is_defined_in_one_place():
    """``server_dep`` 只在 :mod:`photonmap._deps` 里实现一次。

    之前 library / live / api.common 各写了一遍，行为一样但要改三处。
    """
    from photonmap import _deps

    source = (_deps.__file__ and Path(_deps.__file__)).read_text(encoding="utf-8")
    assert "def server_dep(" in source

    # 其余模块只是转发，不该再有实现
    for rel in (
        "photonmap/library.py",
        "photonmap/live.py",
        "photonmap/api/common.py",
    ):
        text = (REPO / rel).read_text(encoding="utf-8")
        assert "def server_dep(" not in text, f"{rel} 里不该再实现 server_dep"
        assert "server_dep" in text, f"{rel} 应该转发到 _deps.server_dep"


def test_ai_client_is_built_under_a_lock():
    """AI 客户端的「检查-赋值」要在锁里。

    两个线程同时首次调用 ``available()`` 会各建一个客户端 ——
    白费一次连接（要读环境变量、开连接池）。
    """
    from photonmap import ai

    assert hasattr(ai, "_client_lock"), "ai.py 应当有 _client_lock"
    assert isinstance(ai._client_lock, type(threading.Lock()))

    source = Path(ai.__file__).read_text(encoding="utf-8")
    body = source.split("def available(")[1].split("\ndef ")[0]
    assert "with _client_lock:" in body, "available() 里应当用锁圈住临界区"


def test_ffmpeg_probe_is_under_a_lock():
    """ffmpeg 探测同理：两个线程同时首次进来会各探一遍。"""
    from photonmap import ffmpeg_tools

    assert hasattr(ffmpeg_tools, "_ffmpeg_lock"), "ffmpeg_tools 应当有 _ffmpeg_lock"
    assert isinstance(ffmpeg_tools._ffmpeg_lock, type(threading.Lock()))

    source = Path(ffmpeg_tools.__file__).read_text(encoding="utf-8")
    body = source.split("def get_ffmpeg(")[1].split("\ndef ")[0]
    assert "with _ffmpeg_lock:" in body, "get_ffmpeg() 里应当用锁圈住临界区"


def test_concurrent_available_does_not_build_two_clients(monkeypatch):
    """并发调 ``available()`` 时客户端只建一个。

    用一个假的 anthropic 模块顶替真库，数它被实例化了几次。
    """
    from photonmap import ai

    built = []
    lock = threading.Lock()

    class FakeClient:
        def __init__(self):
            with lock:
                built.append(1)

    fake = type("FakeAnthropic", (), {"Anthropic": FakeClient})
    monkeypatch.setitem(__import__("sys").modules, "anthropic", fake)

    # 重置惰性状态，让这次调用重新建
    monkeypatch.setattr(ai, "_client", None)
    monkeypatch.setattr(ai, "_client_checked", False)

    results = []
    barrier = threading.Barrier(8)

    def worker():
        barrier.wait()
        results.append(ai.available())

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert len(results) == 8, "所有线程都该有结果"
    assert all(ok for ok, _ in results), "有客户端时应当都返回可用"
    assert len(built) == 1, f"客户端应当只建一个，实际建了 {len(built)} 个"


def _strip_comments(text: str) -> str:
    """去掉 JS 注释，只留代码。

    行注释 ``//`` 与块注释 ``/* */`` 都要去掉 —— geo_import.js 里
    ``innerHTML`` 只出现在一段说明为什么安全的长注释里。
    """
    import re

    without_block = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    return re.sub(r"(?m)^\s*//.*$", "", without_block)


def test_frontend_text_rules_match_the_code():
    """规范里写的「前端文本两条路」要与代码实际用法一致。

    这条是给规范本身做的体检：哪天有人把大段未转义的插值拼进 innerHTML，
    或者反过来给纯文本也套上转义，都该在这里暴露出来。
    """
    agents = (REPO / "AGENTS.md").read_text(encoding="utf-8")
    assert "textContent" in agents, "规范里应当说明 textContent 的用法"
    assert "PhotoMap.esc()" in agents, "规范里应当说明 esc() 的用法"
    assert "innerHTML" in agents, "规范里应当说明 innerHTML 的用法"

    # geo_import.js 完全不用 innerHTML —— 它是 UMD 形态，最容易出注入问题
    geo = _strip_comments(
        (REPO / "photonmap/templates/geo_import.js").read_text(encoding="utf-8")
    )
    assert "innerHTML" not in geo, "geo_import.js 的代码里不该出现 innerHTML"


# 可能承载用户数据的标识符片段（成员名或变量名里含这些词）。
#
# 判据：把 innerHTML 语句里的字符串字面量与 esc(...) 的参数都剥掉之后，
# 剩下的表达式里不该出现这些名字 —— 出现就意味着有没转义的用户数据
# 直接拼进了 HTML。
#
# 「数字」类的成员（length / count / pending）不在名单里，它们拼进 HTML
# 是安全的。
_USER_DATA_NAMES = (
    "name",
    "title",
    "label",
    "detail",
    "desc",
    "message",
    "query",
    "thumb",
    "media",
    "path",
    "file",
    "url",
    "group",
    "value",
    "content",
    "html",
    "comment",
    "caption",
    "guess",
    "src",
    "href",
)


def _innerhtml_statements(text: str) -> list[tuple[int, str]]:
    """把源码切成「一条 innerHTML 赋值语句」，跨行的也算一条。

    逐行检查是不够的：转义常常写在下一行
    （``x.innerHTML = '前缀' +\\n  esc(v) + '后缀'``），
    那样会把已转义的当成没转义。
    """
    lines = text.splitlines()
    statements: list[tuple[int, str]] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if "innerHTML" not in line or "=" not in line:
            i += 1
            continue
        start = i
        # 往后吃到分号为止（多行拼接）
        chunk = line
        j = i
        while ";" not in chunk and j + 1 < len(lines) and j - start < 40:
            j += 1
            chunk += "\n" + lines[j]
        statements.append((start + 1, chunk))
        i = j + 1
    return statements


@pytest.mark.parametrize(
    "rel",
    [
        "photonmap/templates/shell.js",
        "photonmap/templates/photo_map.js",
    ],
)
def test_dynamic_innerHTML_is_escaped(rel):
    """innerHTML 里的动态插值必须经过 ``esc()``。

    做法：把语句里的字符串字面量与 ``esc(...)`` 的参数都剥掉，
    再看剩下的表达式里有没有「用户数据类」的标识符。
    有就说明有没转义的数据直接拼进了 HTML。
    """
    import re

    text = _strip_comments((REPO / rel).read_text(encoding="utf-8"))
    suspicious = []
    for number, chunk in _innerhtml_statements(text):
        if "=" not in chunk:
            continue
        rhs = chunk.split("=", 1)[1]
        if "+" not in rhs and "[" not in rhs:
            continue  # 纯字面量
        # 剥掉 esc(...) 的参数（已转义，安全）
        stripped = re.sub(r"esc\s*\([^)]*\)", "ESC", rhs)
        # 剥掉字符串字面量
        stripped = re.sub(r"'[^']*'", "''", stripped)
        stripped = re.sub(r'"[^"]*"', '""', stripped)
        stripped = re.sub(r"`[^`]*`", "``", stripped)
        # 剥掉三元的条件部分：``info.thumb ? ... : ...`` 里的 info.thumb
        # 只是判断，不会输出到 HTML（输出的是两个分支，已单独检查）
        stripped = re.sub(
            r"(?:[A-Za-z_$][\w$]*\.)*[A-Za-z_$][\w$]*\s*(?=\?)", "COND", stripped
        )
        # 剩下的标识符
        ids = set(re.findall(r"\b([A-Za-z_$][\w$]*)\b", stripped))
        ids -= {
            "esc",
            "ESC",
            "if",
            "else",
            "true",
            "false",
            "null",
            "undefined",
            "typeof",
            "join",
            "length",
            "innerHTML",
            # 计数措辞的辅助函数：只输出数字 + 固定中文（「8 张照片、2 个视频」），
            # 不含任何用户数据。名字里的 describe 含 "desc"，会被关键词表误判。
            "describeCounts",
            "describeMedia",
            "splitCount",
        }
        hits = sorted(
            i for i in ids
            if any(w in i.lower() for w in _USER_DATA_NAMES)
        )
        if hits:
            suspicious.append(f"{rel}:{number}: 未转义的 {hits}\n    {chunk.strip()[:120]}")
    assert not suspicious, "这些 innerHTML 拼接没有转义：\n" + "\n".join(suspicious)
