"""起一个真实的 serve 实例，供浏览器验证侧栏交互。"""

import shutil
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402
import piexif  # noqa: E402

from photonmap.server import build_server  # noqa: E402

TILES = [
    {
        "name": "测试底图",
        "url": "https://tile.example/{z}/{x}/{y}.png",
        "attribution": "test",
        "maxZoom": 18,
    }
]

# 端到端专用底图：1×1 透明 PNG 的 data URI，零网络请求。
# CI runner 连不上高德的瓦片 CDN（is.autonavi.com），外网瓦片会让 iframe
# 的 load 事件一直不来（readyState 停在 interactive）。e2e 根本不关心底图
# 长什么样，只要它别等外网，所以给一张本地的空白图顶上。
# 用 data URI 而不是指向测试服务的 /tile/...：省一条路由，也不会因为
# 端口是系统分配而拼错地址。
OFFLINE_TILES = [
    {
        "name": "离线测试底图",
        "url": "data:image/png;base64,"
               "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGNgYGBgAAAABQABpfZFQAAAAABJRU5ErkJggg==",
        "attribution": "offline",
        "maxZoom": 18,
    }
]


def make_photos(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    # 两个文件夹配不同的海拔与拍摄时间：
    # 统计面板要验总里程、爬升、时间跨度，数据得「有变化」才有意义。
    for folder, altitude, month, day in (
        ("2024春/西湖", 12, 4, 5),
        ("2024夏/青岛", 88, 7, 20),
    ):
        d = root / folder
        d.mkdir(parents=True, exist_ok=True)
        for i in range(3):
            img = Image.new("RGB", (640, 480), (40 + i * 20, 90, 160))
            exif = {
                "0th": {piexif.ImageIFD.Orientation: 6},
                # 拍摄时间：按 i 递增，否则时间跨度恒为 0
                "Exif": {
                    piexif.ExifIFD.DateTimeOriginal: (datetime(2024, month, day, 9 + i, 30, 0)
                                                      .strftime("%Y:%m:%d %H:%M:%S")),
                },
                # 给每张照片一个位置，好让它进「已定位」并按文件夹分组
                "GPS": {
                    piexif.GPSIFD.GPSLatitudeRef: "N",
                    # 经纬度逐张递增，否则总里程恒为 0，验不出轨迹统计
                    piexif.GPSIFD.GPSLatitude: ((30, 1), (15 + i, 1), (0, 1)),
                    piexif.GPSIFD.GPSLongitudeRef: "E",
                    piexif.GPSIFD.GPSLongitude: ((120, 1), (10 + i, 1), (0, 1)),
                    # 海拔（米）：给每张不同的值，爬升/下降才算得出来
                    piexif.GPSIFD.GPSAltitudeRef: 0,
                    piexif.GPSIFD.GPSAltitude: (altitude + i * 30, 1),
                },
            }
            img.save(d / f"p{i}.jpg", exif=piexif.dump(exif))

    # 再造几十个文件夹：真实数据里文件夹有两三百个，
    # 侧栏能不能扛住这种量级，光看两个文件夹是看不出来的。
    for n in range(40):
        d = root / f"合集{n:02d}" / f"子目录{n % 5}"
        d.mkdir(parents=True, exist_ok=True)
        for i in range(2):
            img = Image.new("RGB", (320, 240), (60 + n, 120, 90))
            exif = {
                "GPS": {
                    piexif.GPSIFD.GPSLatitudeRef: "N",
                    piexif.GPSIFD.GPSLatitude: ((30, 1), (15, 1), (0, 1)),
                    piexif.GPSIFD.GPSLongitudeRef: "E",
                    piexif.GPSIFD.GPSLongitude: ((120, 1), (10, 1), (0, 1)),
                },
            }
            img.save(d / f"p{i}.jpg", exif=piexif.dump(exif))


def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="photonmap_ui_"))
    photos = tmp / "photos"
    make_photos(photos)
    server = build_server(photos, TILES, workdir=tmp / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    print(f"URL={base}/")
    print(f"WORKDIR={tmp}")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
