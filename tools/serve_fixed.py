# -*- coding: utf-8 -*-
"""起一个固定端口的 PhotonMap 测试服务，供端到端脚本连。

`serve_for_ui.py` 用随机端口，脚本得去猜哪个端口是它的 —— 本机同时还跑着
别的服务（MusicFree 等），猜错就会连到完全不相干的东西上。这里固定端口，
并把 URL 打到 stdout，脚本直接读。

**端口被占用时改用系统分配的空闲端口**，并把真实地址打到 stdout。
2026-12-08 踩过一次：上一轮跑批被杀后留下孤儿服务占着 8799，
新跑批的服务绑不上，runner 的「等服务就绪」却连上了那个旧进程 ——
整套 e2e 静默地测着几小时前的代码，报出来的失败与代码毫无关系。
排查花了大半天。所以这里宁可换端口，也不假装自己起来了。

用法：
    python tools/serve_fixed.py 8799
"""

from __future__ import annotations

import shutil
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from photonmap.live import build_server  # noqa: E402
from tools.serve_for_ui import OFFLINE_TILES, TILES, make_photos  # noqa: E402


def _port_free(port: int) -> bool:
    """能不能连上 —— 连得上就说明已经有东西在监听。"""
    if not port:
        return True
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return False
    except OSError:
        return True


def main() -> int:
    positional = [a for a in sys.argv[1:] if not a.startswith("--")]
    # --online：给「重拍说明书截图」用。截图要有真实底图，不能用那张
    # 1x1 透明图；关掉 offline_tiles 后引擎自带底图（高德/Google）就会生效。
    # 默认仍是离线 —— e2e 在 CI runner 上连不上外网瓦片 CDN，别改它。
    online = "--online" in sys.argv[1:]
    want = int(positional[0]) if positional else 8799
    port = want if _port_free(want) else 0
    if port == 0 and want:
        print(f"WARN=端口 {want} 已被占用，改用系统分配的空闲端口", flush=True)
    tmp = Path(tempfile.mkdtemp(prefix="photonmap_fixed_"))
    photos = tmp / "photos"
    make_photos(photos)
    # 离线（默认）：连引擎自带的外网瓦片（高德/Google）也换成空白本地图。
    # 引擎 id 与坐标基准不变，用例断言照样成立。
    # --online：不替换底图，专供需要真实地图的截图脚本。
    server = build_server(
        photos,
        TILES if online else OFFLINE_TILES,
        workdir=tmp / "work",
        port=port,
        offline_tiles=not online,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    print(f"URL=http://127.0.0.1:{server.server_address[1]}/", flush=True)
    print(f"WORKDIR={tmp}", flush=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
