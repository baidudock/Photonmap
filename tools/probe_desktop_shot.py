# -*- coding: utf-8 -*-
"""抓整块桌面（BitBlt）并写成 PNG。

**为什么要单独一个工具**：WebView2 是硬件加速的合成窗口，
`PrintWindow` 常常只能抓到一片空白（看起来像「应用白屏」，其实只是抓不到）。
要判断用户真实看到的东西，必须用 BitBlt 抓真实桌面像素。

坑：
- `biHeight` 传负值 → `GetDIBits` 直接给 top-down（第一行就是屏幕最上一行），
  再倒一次就会上下颠倒（2026-12-29 踩过：图整个是倒的）。
- 桌面分辨率和窗口大小无关，抓桌面时用 `GetSystemMetrics`。

用法: python tools/probe_desktop_shot.py <输出png>
"""
import os
import sys

# 直接 `python tools/probe_desktop_shot.py` 运行时，sys.path[0] 是 tools/ 而不是仓库根，
# `from tools.x import y` 会 ImportError。把仓库根补进去再导入。
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tools.probe_window_shot import grab_desktop  # noqa: E402

if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else "tmp_desktop.png"
    raise SystemExit(grab_desktop(out))
