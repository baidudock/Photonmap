"""压缩说明书截图：PNG → WebP。

用法：
    python tools/compress_manual_images.py [--quality 88] [--keep-png]

界面截图里既有地图卫星影像（照片性质，颜色多），又有纯色面板，
WebP 比「转 256 色调色板 PNG」更划算：同样画质下更小，也没有色带。
"""

from __future__ import annotations

import argparse
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
IMAGE_DIR = ROOT / "docs" / "images" / "manual" / "_raw"
OUTPUT_DIR = ROOT / "docs" / "images" / "manual"


def compress(path: Path, quality: int, keep_png: bool) -> tuple:
    """把一个 PNG 转成 WebP；返回 (原大小, 新大小)。

    PNG 是截图脚本 ``shoot_manual.mjs`` 产出的中间文件，放在 ``_raw/``；
    成品 WebP 直接落到 ``docs/images/manual/`` —— 说明书引用的就是那里，
    不用再手动搬一次。
    """
    original = path.stat().st_size
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    target = OUTPUT_DIR / (path.stem + ".webp")
    with Image.open(path) as img:
        img.convert("RGB").save(target, "WEBP", quality=quality, method=6)
    if not keep_png:
        path.unlink()
    return original, target.stat().st_size


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--quality", type=int, default=88, help="WebP 质量（默认 88）")
    parser.add_argument("--keep-png", action="store_true", help="保留原 PNG 不删")
    args = parser.parse_args()

    if not IMAGE_DIR.is_dir():
        print(f"没有找到 {IMAGE_DIR}")
        return 1

    before = after = 0
    for png in sorted(IMAGE_DIR.glob("*.png")):
        old, new = compress(png, args.quality, args.keep_png)
        before += old
        after += new
        print(f"{png.name} → {png.with_suffix('.webp').name}: "
              f"{old / 1024:.0f}KB → {new / 1024:.0f}KB")
    print(f"合计: {before / 1024 / 1024:.1f}MB → {after / 1024 / 1024:.1f}MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
