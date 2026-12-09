"""`tools/serve_fixed.py` 的命令行参数解析。

**为什么要单独测这个**：参数解析藏在 `main()` 里就只能靠手动起服务验证 ——
要占端口、起线程，代价高；而且它是「顺序敏感」的逻辑，
`--online 8877` 和 `8877 --online` 必须给出一致结果，
一旦写错（把 `--online` 当端口去 `int()`）报错信息还很难懂。

顺带钉住一条硬约束：**默认必须仍是离线**（`OFFLINE_TILES`）——
CI runner 连不上高德瓦片 CDN，有人顺手把默认值改成真实底图，
e2e 就会在 CI 上超时，而本地因为有网完全看不出来。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tools import serve_fixed  # noqa: E402


class TestDefault:
    def test_no_args_uses_default_port_and_offline(self) -> None:
        assert serve_fixed.parse_args([]) == (serve_fixed.DEFAULT_PORT, False)

    def test_default_port_is_8799(self) -> None:
        # 端到端脚本默认连这个端口；改了要同步改 tools/run_e2e.mjs
        assert serve_fixed.DEFAULT_PORT == 8799

    def test_port_only_stays_offline(self) -> None:
        assert serve_fixed.parse_args(["8877"]) == (8877, False)


class TestOnlineFlag:
    def test_online_flag_enables_real_tiles(self) -> None:
        assert serve_fixed.parse_args(["--online"]) == (serve_fixed.DEFAULT_PORT, True)

    def test_online_with_port(self) -> None:
        assert serve_fixed.parse_args(["8877", "--online"]) == (8877, True)

    def test_online_before_port(self) -> None:
        """开关在前在后等价 —— 之前直接把 sys.argv[1] 当端口，
        传 `--online 8877` 会把 '--online' 丢给 int() 崩掉。"""
        assert serve_fixed.parse_args(["--online", "8877"]) == (8877, True)
        assert serve_fixed.parse_args(["--online", "8877"]) == serve_fixed.parse_args(
            ["8877", "--online"]
        )

    def test_unknown_flag_is_ignored_not_treated_as_port(self) -> None:
        """未知开关要忽略，不能当端口去 int()。"""
        assert serve_fixed.parse_args(["--whatever", "8877"]) == (8877, False)


class TestTilesConstants:
    """两个常量都是 list[dict]（瓦片描述），不是字符串。

    离线瓦片是 1x1 透明 PNG 的 data URI —— 零网络请求；
    真实底图是外网 URL，--online 时才用。
    """

    def test_offline_tiles_is_transparent_one_by_one(self) -> None:
        """离线瓦片必须是 data URI，换成外网会拖死 CI 的 e2e。"""
        from tools.serve_for_ui import OFFLINE_TILES

        assert isinstance(OFFLINE_TILES, list) and OFFLINE_TILES
        for tile in OFFLINE_TILES:
            assert tile["url"].startswith("data:image/png;base64,")

    def test_offline_tiles_is_a_single_pixel(self) -> None:
        """1x1 透明图 —— 断言它真的是单像素，别哪天换成大图把仓库撑爆。"""
        import base64
        import io

        from PIL import Image

        from tools.serve_for_ui import OFFLINE_TILES

        raw = base64.b64decode(OFFLINE_TILES[0]["url"].split(",", 1)[1])
        with Image.open(io.BytesIO(raw)) as img:
            assert img.size == (1, 1)

    def test_tiles_constant_is_not_a_data_uri(self) -> None:
        """真实底图必须是外网 URL，--online 时才能真的取到瓦片。"""
        from tools.serve_for_ui import TILES

        assert isinstance(TILES, list) and TILES
        for tile in TILES:
            assert tile["url"].startswith("http")

    def test_offline_and_real_tiles_are_different(self) -> None:
        """两个常量不能指向同一个东西 —— 否则 --online 开关形同虚设。"""
        from tools.serve_for_ui import OFFLINE_TILES, TILES

        assert OFFLINE_TILES[0]["url"] != TILES[0]["url"]


class TestMainUsesParsedArgs:
    def test_main_reads_parse_args(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """main() 必须真的走 parse_args，不能另起一套解析。

        用源码断言而不是跑 main()：跑一次要起真实服务线程。
        """
        import inspect

        src = inspect.getsource(serve_fixed.main)
        assert "parse_args(sys.argv[1:])" in src
        assert "sys.argv[1]" not in src
