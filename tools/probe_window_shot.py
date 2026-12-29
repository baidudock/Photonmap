# -*- coding: utf-8 -*-
"""截取运行中的 PhotonMap 窗口（WebView2 桌面窗口）内容为 PNG。

**为什么需要这个工具**：2026-12-29 排查「导入文件夹看不到清单」时，
用户跑的是打包后的桌面版（WebView2 窗口），而 `webview` 走的是
pywebview 自己的窗口 —— 它的 DevTools 通道（page 级 CDP）**不响应
外部客户端的命令**（`Runtime.enable` / `DOM.setFileInputFiles` 全部超时），
pywebview 的 `evaluate_js` 在窗口未完全就绪时又只抛
「Main window failed to start」，两条路都走不通。

最后能取证的只有窗口像素：WebView2 是硬件加速的合成窗口，
`PrintWindow` 常常只能抓到空白，得用 BitBlt 抓真实桌面像素才作数。

用法:
    python tools/probe_window_shot.py <输出png> [窗口标题关键字]
    python tools/probe_desktop_shot.py <输出png>      # 抓整块桌面
"""
import ctypes
import ctypes.wintypes as wt
import struct
import sys
import zlib

user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32
user32.SetProcessDPIAware()


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG),
        ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD),
        ("biClrImportant", wt.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]


def _grab(hwnd):
    """把窗口画到内存位图，返回 (宽, 高, BGRA 像素)。"""
    rect = wt.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    w = rect.right - rect.left
    h = rect.bottom - rect.top

    hdc = user32.GetWindowDC(hwnd)
    memdc = gdi32.CreateCompatibleDC(hdc)
    bmp = gdi32.CreateCompatibleBitmap(hdc, w, h)
    gdi32.SelectObject(memdc, bmp)
    # PW_RENDERFULLCONTENT = 2：能抓到 WebView2 的合成内容
    user32.PrintWindow(hwnd, memdc, 2)

    bi = BITMAPINFO()
    bi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bi.bmiHeader.biWidth = w
    bi.bmiHeader.biHeight = -h          # 负值 = top-down，第一行就是最上一行
    bi.bmiHeader.biPlanes = 1
    bi.bmiHeader.biBitCount = 32
    bi.bmiHeader.biCompression = 0

    buf = ctypes.create_string_buffer(w * h * 4)
    gdi32.GetDIBits(memdc, bmp, 0, h, buf, ctypes.byref(bi), 0)

    gdi32.DeleteObject(bmp)
    gdi32.DeleteDC(memdc)
    user32.ReleaseDC(hwnd, hdc)
    return w, h, buf.raw


def _grab_desktop():
    """抓整块桌面（BitBlt）—— 硬件加速窗口只能这样抓准。"""
    w = user32.GetSystemMetrics(0)
    h = user32.GetSystemMetrics(1)
    hdc = user32.GetDC(0)
    memdc = gdi32.CreateCompatibleDC(hdc)
    bmp = gdi32.CreateCompatibleBitmap(hdc, w, h)
    gdi32.SelectObject(memdc, bmp)
    gdi32.BitBlt(memdc, 0, 0, w, h, hdc, 0, 0, 0x00CC0020)  # SRCCOPY

    bi = BITMAPINFO()
    bi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bi.bmiHeader.biWidth = w
    bi.bmiHeader.biHeight = -h
    bi.bmiHeader.biPlanes = 1
    bi.bmiHeader.biBitCount = 32
    bi.bmiHeader.biCompression = 0

    buf = ctypes.create_string_buffer(w * h * 4)
    gdi32.GetDIBits(memdc, bmp, 0, h, buf, ctypes.byref(bi), 0)
    gdi32.DeleteObject(bmp)
    gdi32.DeleteDC(memdc)
    user32.ReleaseDC(0, hdc)
    return w, h, buf.raw


def _write_png(out_png, w, h, raw_bgra):
    """BGRA 像素（top-down）转 PNG。"""
    stride = w * 4
    rows = []
    for y in range(h):
        row = raw_bgra[y * stride:(y + 1) * stride]
        rgb = bytearray()
        for x in range(w):
            b, g, r, _a = row[x * 4:x * 4 + 4]
            rgb += bytes((r, g, b))
        rows.append(bytes(rgb))
    body = b"".join(b"\x00" + r for r in rows)

    def chunk(tag, data):
        c = tag + data
        return struct.pack(">I", len(data)) + c + struct.pack(">I", zlib.crc32(c) & 0xFFFFFFFF)

    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(body, 6))
    png += chunk(b"IEND", b"")
    with open(out_png, "wb") as f:
        f.write(png)


def _find_window(title_kw):
    found = {}

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(h, _):
        if not user32.IsWindowVisible(h):
            return True
        buf = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(h, buf, 512)
        if title_kw in buf.value:
            found["h"] = h
            return False
        return True

    user32.EnumWindows(cb, 0)
    return found.get("h")


def grab_window(out_png, title_kw):
    hwnd = _find_window(title_kw)
    if not hwnd:
        print("未找到窗口:", title_kw)
        return 1
    w, h, raw = _grab(hwnd)
    print("窗口尺寸:", w, "x", h)
    _write_png(out_png, w, h, raw)
    print("已写出", out_png)
    return 0


def grab_desktop(out_png):
    w, h, raw = _grab_desktop()
    print("桌面尺寸:", w, "x", h)
    _write_png(out_png, w, h, raw)
    print("已写出", out_png)
    return 0


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else "tmp_window.png"
    kw = sys.argv[2] if len(sys.argv) > 2 else "PhotonMap"
    raise SystemExit(grab_window(out, kw))
