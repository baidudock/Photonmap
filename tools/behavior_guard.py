# -*- coding: utf-8 -*-
"""既有行为基线守卫（金标准快照）。

**为什么要有这个脚本**：2026-12-17 / 12-18 连续出过几次「加功能 / 提性能时
把本来好用的功能弄坏了」的事故 —— 自动跳过派生目录把用户照片目录整棵清空、
索引缓存命中后第二次打开页面空白、Watcher 抢跑拖慢启动。当时的单元测试
只覆盖了「新行为」，既有用户旅程没人钉住，于是改了共享的 core 路径也没人
发现。用户明确要求：**没有新要求时，既有功能不能受任何影响**。

做法：用固定夹具（自己生成，不依赖用户照片）把最关键的既有用户旅程跑两遍 ——
1. 第一次打开：服务先起来 → 后台扫描 → 列表 / 文件夹 / 分组 / 导出相关接口；
2. 第二次打开（复用同一工作目录：索引缓存、指纹缓存、缩略图都在）——
   这是 12-18 事故的直接复现路径，必须和第一次看到的内容完全一样。
把接口返回归一化（去掉临时路径、随机 session、耗时等易变字段）后与
`tests/golden/behavior_baseline.json` 逐字段比对。**任何一处不同都算回归**，
退出码 1 并打印差异。

场景里的夹具故意包含这些历史事故点：
- 目录名 `thumbs`（2026-12-17 事故：按目录结构猜派生资源会把照片整棵跳过）；
- Apple Double 垃圾文件 `._*.jpg` 与空目录（扫描过滤规则）；
- 同一张图的副本（副本分组与 `dup_of` 字段）；
- 有 GPS / 只有时间 / 相机原片 / 中间夹着的无 GPS 照片（时间插值候选）；
- 坐标同时抓 WGS-84 与 GCJ-02 两份（坐标换算不能变）。

**只有用户明确要求改变既有行为时才允许更新基线**：
    python tools/behavior_guard.py --update --reason "用户要求：……"
随便改基线等于把底线作废 —— 差异必须先给用户看过。

用法：
    python tools/behavior_guard.py                 # 与基线比对
    python tools/behavior_guard.py --keep-temp     # 出错时保留夹具目录便于排查
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# **被测代码根目录**：默认是本仓库；`tools/bisect_regress.py` 把它指向
# 某个历史检出的 worktree，于是一份基线能拿去测任意历史版本。
# 必须在 import photonmap 之前设好，否则会 import 到本仓库的版本。
#
# **必须插到 sys.path 最前面**：本仓库本身也在 sys.path 里（脚本所在目录
# 的上级），而它排在前面时 import photonmap 会拿到**当前**代码而不是
# 被测版本 —— 表现是「旧提交也通过判定」的假阳性，二分直接废掉。
PKG_ROOT = Path(os.environ.get("PHOTONMAP_PKG_ROOT") or ROOT).resolve()
while str(PKG_ROOT) in sys.path:
    sys.path.remove(str(PKG_ROOT))
sys.path.insert(0, str(PKG_ROOT))

# **基线文件**：始终读主仓库的（固定路径；不随被测版本变）。
GOLDEN = Path(
    os.environ.get("PHOTONMAP_GOLDEN")
    or (ROOT / "tests" / "golden" / "behavior_baseline.json")
)
SCENARIO = "behavior_guard@1"
# 扫描 / 后台加载的等待上限（夹具只有几张图，正常一两秒内完成）
READY_TIMEOUT = 90.0
# 单次打开（服务起来 → 后台扫描完成）的时间预算。
# 夹具只有 6 张图，正常 < 2 秒；给 20 秒余量容忍慢机器，但能抓住
# 「每次启动全量重算指纹 / 索引缓存失效 / Watcher 抢跑」那类灾难性性能回归。
OPEN_BUDGET = 20.0

# 与线上 serve 用的结构一致即可；快照比对不访问这些瓦片
TILES = [
    {
        "name": "测试底图",
        "url": "https://tile.example/{z}/{x}/{y}.png",
        "attribution": "test",
        "maxZoom": 18,
    }
]

# 行里这些字段跟运行环境有关（JPEG 编码器版本不同，字节数就不同），
# 不属于「用户看到的行为」，归一化时去掉。
_DROP_ROW_FIELDS = frozenset({"size"})


# ---------------------------------------------------------------------------
# 夹具：确定性生成，绝不碰用户照片
# ---------------------------------------------------------------------------


def _dms(value: float) -> tuple:
    """十进制度 → EXIF 度分秒三元组（与 tests/conftest.py 同算法）。"""
    a = abs(value)
    total = a * 3600
    d = int(total // 3600)
    m = int((total - d * 3600) // 60)
    s = total - d * 3600 - m * 60
    return ((d, 1), (m, 1), (int(round(s * 10000)), 10000))


def _texture(seed: int, size: tuple[int, int] = (200, 150)):
    """生成一张「像照片」的渐变 + 噪声纹理。

    不用纯色：纯色图会被结构签名判成互相重复（见 AGENTS.md），
    夹具要能让每张图各归各的；同一 seed 的生成结果逐字节确定。
    """
    from PIL import Image

    rng = random.Random(seed)
    img = Image.new("RGB", size)
    px = img.load()
    r0 = (40 + seed * 37) % 180 + 30
    g0 = (60 + seed * 53) % 160 + 40
    b0 = (90 + seed * 29) % 140 + 50
    for y in range(size[1]):
        for x in range(size[0]):
            noise = rng.randint(-16, 16)
            px[x, y] = (
                max(0, min(255, r0 + x * 3 // 4 + noise)),
                max(0, min(255, g0 + y * 3 // 4 + noise)),
                max(0, min(255, b0 + ((x + y) * 2 // 3) + noise)),
            )
    return img


def _write_photo(path: Path, *, seed: int, taken: datetime, lat=None, lon=None) -> None:
    """写一张带拍摄时间（可选 GPS）的相机原片命名 JPEG。"""
    import piexif

    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = taken.strftime("%Y:%m:%d %H:%M:%S")
    exif = {
        "0th": {
            piexif.ImageIFD.Make: b"GuardCam",
            piexif.ImageIFD.Model: b"GuardCam X1",
            piexif.ImageIFD.DateTime: stamp.encode(),
        },
        "Exif": {piexif.ExifIFD.DateTimeOriginal: stamp.encode()},
    }
    if lat is not None and lon is not None:
        exif["GPS"] = {
            piexif.GPSIFD.GPSLatitudeRef: b"N" if lat >= 0 else b"S",
            piexif.GPSIFD.GPSLatitude: _dms(lat),
            piexif.GPSIFD.GPSLongitudeRef: b"E" if lon >= 0 else b"W",
            piexif.GPSIFD.GPSLongitude: _dms(lon),
        }
    _texture(seed).save(path, exif=piexif.dump(exif), quality=88)


def _write_video_without_gps(path: Path) -> None:
    """写一个**没有 GPS** 的最小 MOV（不是可播放的真实视频）。

    为什么夹具里要放它（2026-12-20）：
    无 GPS 的视频以前被 ``library._read_record`` 直接丢掉 —— 目录里 32% 的
    视频在界面上完全不存在。现在它们进待确认区（可见、可人工标位置），
    这条行为必须有守卫，否则以后改回去没人知道。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    # 最小 MOV：ftyp + 一个空的 moov（没有 udta → 解析不出坐标）
    ftyp = b"\x00\x00\x00\x14ftypqt  \x00\x00\x00\x00qt  "
    moov = b"\x00\x00\x00\x08moov"
    path.write_bytes(ftyp + moov)


def build_fixture(fixture: Path) -> Path:
    """搭一套固定照片目录，返回照片根目录。"""
    photos = fixture / "photos"
    album_a = photos / "album-a"
    album_b = photos / "album-b"

    # 已定位的相机原片（带 GPS、EXIF 时间；来源判别应为 camera / high）
    w1 = album_a / "DSC_1001.jpg"
    _write_photo(w1, seed=1, taken=datetime(2024, 1, 1, 10, 0, 0), lat=30.25, lon=120.15)
    # 同一张图的字节级副本 → 副本分组（representative + dup_of）
    shutil.copyfile(w1, album_a / "DSC_1001_copy.jpg")
    _write_photo(
        album_a / "DSC_1002.jpg", seed=2, taken=datetime(2024, 1, 1, 10, 5, 0), lat=30.26, lon=120.16
    )
    # 无 GPS、只有时间（夹在两张已定位照片之间）→ 待确认 + 时间插值候选
    _write_photo(album_a / "DSC_1003.jpg", seed=3, taken=datetime(2024, 1, 1, 10, 2, 0))
    # 另一个文件夹里的无 GPS 照片 → 待确认（附近没有可插值的对）
    _write_photo(album_b / "DSC_2001.jpg", seed=4, taken=datetime(2024, 1, 2, 9, 0, 0))
    # 目录名就叫 thumbs —— 用户自己的照片，默认必须照样扫到（2026-12-17 事故点）
    _write_photo(
        album_b / "thumbs" / "DSC_2002.jpg",
        seed=5,
        taken=datetime(2024, 1, 3, 12, 0, 0),
        lat=30.30,
        lon=120.20,
    )
    # Apple Double 垃圾文件与非媒体文件：必须被扫描跳过
    (album_b / "._DSC_9999.jpg").write_bytes(b"not a real jpeg")
    (album_b / "notes.txt").write_text("not media", encoding="utf-8")
    # 无 GPS 的视频 → 必须进待确认区（以前被直接丢掉，界面上完全看不见，
    # 2026-12-20 改的）
    _write_video_without_gps(album_a / "VID_3001.mov")
    # 空目录：不应产生任何照片或文件夹
    (photos / "empty").mkdir(parents=True)
    return photos


# ---------------------------------------------------------------------------
# 归一化：把环境相关字段换成占位符，留下「行为」
# ---------------------------------------------------------------------------


class _Ctx:
    """一次快照的替换表（路径、资源 key 都随临时目录变化）。"""

    def __init__(self, photos_root: Path, fixture_root: Path, workdir: Path, server):
        library = server.library
        self.path_pairs: list[tuple[str, str]] = []
        for raw, label in (
            (str(photos_root), "<ROOT>"),
            (str(fixture_root), "<FIXTURE>"),
            (str(workdir), "<WORK>"),
        ):
            self.path_pairs.append((raw, label))
            alt = raw.replace("\\", "/")
            if alt != raw:
                self.path_pairs.append((alt, label))
            # Windows 路径在 JSON / URL 里的转义形式
            esc = raw.replace("\\", "\\\\")
            if esc != raw:
                self.path_pairs.append((esc, label))
        self.path_pairs.sort(key=lambda item: -len(item[0]))

        # 资源 key：{10位sha1}_{安全文件名}。完整 key 与它前 10 位的哈希前缀
        # 都可能出现在响应里（key / dup_of / members / thumb URL / 分组 id）。
        key_pairs: list[tuple[str, str]] = []
        keys = set()
        for rows in (library.rows().get("photos", []), library.rows().get("pending", [])):
            for row in rows:
                if isinstance(row.get("key"), str):
                    keys.add(row["key"])
        for key in keys:
            path = library.source_of(key)
            if path is None:
                continue
            try:
                rel = path.relative_to(photos_root).as_posix()
            except ValueError:
                rel = f"<outside:{path.name}>"
            key_pairs.append((key, f"<key:{rel}>"))
            prefix = key.split("_", 1)[0]
            if len(prefix) == 10:
                key_pairs.append((prefix, f"<h:{rel}>"))
        # 长串先换，避免前缀先把完整 key 截断
        key_pairs.sort(key=lambda item: -len(item[0]))
        self.key_pairs = key_pairs


def _norm_str(text: str, ctx: _Ctx) -> str:
    for src, dst in ctx.path_pairs:
        if src and src in text:
            text = text.replace(src, dst)
    for src, dst in ctx.key_pairs:
        if src in text:
            text = text.replace(src, dst)
    # 文件夹标签在 Windows 上是反斜杠、别的平台是正斜杠 —— 归一成 "/"，
    # 同一份基线就能在 Windows 与 Linux 上通用。
    return text.replace("\\", "/")


def _norm_value(value, ctx: _Ctx):
    if isinstance(value, str):
        return _norm_str(value, ctx)
    if isinstance(value, bool) or value is None or isinstance(value, int):
        return value
    if isinstance(value, float):
        return round(value, 7)
    if isinstance(value, list):
        return [_norm_value(item, ctx) for item in value]
    if isinstance(value, dict):
        return {str(k): _norm_value(v, ctx) for k, v in value.items()}
    return value


def _norm_row(row: dict, ctx: _Ctx) -> dict:
    return {
        str(k): _norm_value(v, ctx)
        for k, v in row.items()
        if k not in _DROP_ROW_FIELDS
    }


# ---------------------------------------------------------------------------
# 场景执行
# ---------------------------------------------------------------------------


def _http_get(base: str, path: str) -> tuple[int, bytes]:
    with urllib.request.urlopen(base + path, timeout=20) as res:
        return res.status, res.read()


def _get_json(base: str, path: str):
    return json.loads(_http_get(base, path)[1].decode("utf-8"))


def _clean_loading(payload: dict) -> dict:
    """加载状态快照：去掉随运行时间变化的 elapsed。"""
    return {
        "ok": payload.get("ok"),
        "active": payload.get("active"),
        "started": payload.get("started"),
        "finished": payload.get("finished"),
        "done": payload.get("done"),
        "total": payload.get("total"),
    }


def _wait_finished(server) -> None:
    deadline = time.monotonic() + READY_TIMEOUT
    while time.monotonic() < deadline:
        state = server.library.loading_state()
        if state.get("finished") and not state.get("active"):
            return
        time.sleep(0.05)
    raise RuntimeError(f"后台扫描 {READY_TIMEOUT:.0f}s 内未完成：{server.library.loading_state()}")


def _collect(base: str, server, ctx: _Ctx) -> dict:
    """抓一次「打开页面后」的既有行为快照。"""
    photos = _get_json(base, "/api/photos")
    gcj = _get_json(base, "/api/photos?system=gcj02")
    folders = _get_json(base, "/api/folders")
    groups = _get_json(base, "/api/groups")
    geofiles = _get_json(base, "/api/geofiles")
    trash = _get_json(base, "/api/trash")
    loading = _get_json(base, "/api/loading")

    shell_status, shell_body = _http_get(base, "/")
    js_status, js_body = _http_get(base, "/files/photo_map.js")
    css_status, css_body = _http_get(base, "/files/photo_map.css")

    located = [_norm_row(row, ctx) for row in photos.get("photos", [])]
    pending = [_norm_row(row, ctx) for row in photos.get("pending", [])]
    folder_labels = sorted({row.get("folder", "") for row in located + pending})

    return {
        "loading": _clean_loading(loading),
        "counts": {
            "located": len(located),
            "pending": len(pending),
            "groups": len(groups.get("groups", [])),
            "folders": folder_labels,
        },
        "folders": _norm_value(folders, ctx),
        "photos": {
            "system": photos.get("system"),
            "photos": located,
            "pending": pending,
        },
        "photos_gcj02": {
            "system": gcj.get("system"),
            "photos": [_norm_row(row, ctx) for row in gcj.get("photos", [])],
            "pending": [_norm_row(row, ctx) for row in gcj.get("pending", [])],
        },
        "groups": _norm_value(groups.get("groups", []), ctx),
        "geofiles": _norm_value(geofiles, ctx),
        "trash": _norm_value(trash, ctx),
        "http": {
            "shell_status": shell_status,
            "shell_has_activity": 'id="activity"' in shell_body.decode("utf-8", "replace"),
            "photo_map_js_status": js_status,
            "photo_map_js_nonempty": len(js_body) > 0,
            "photo_map_css_status": css_status,
            "photo_map_css_nonempty": len(css_body) > 0,
        },
    }


def _open_once(photos: Path, workdir: Path, fixture: Path) -> dict:
    """完整走一遍「打开 → 等加载完 → 抓快照 → 关掉」。"""
    from photonmap.live import build_server

    server = build_server(
        photos, TILES, workdir=workdir, port=0, background_scan=True
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        before = _clean_loading(_get_json(base, "/api/loading"))
        started = time.monotonic()
        server.start_deferred_scan()
        _wait_finished(server)
        elapsed = time.monotonic() - started
        if elapsed > OPEN_BUDGET:
            raise RuntimeError(
                f"本次打开耗时 {elapsed:.1f}s，超过预算 {OPEN_BUDGET:.0f}s"
                "（夹具只有 6 张图，多半是索引/指纹缓存没命中或重复扫描）"
            )
        ctx = _Ctx(photos, fixture, workdir, server)
        snap = _collect(base, server, ctx)
        snap["loading_before_scan"] = before
        return snap
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def run_scenario(keep_temp: bool = False) -> dict:
    """跑完整场景，返回归一化快照。"""
    # 目录名地名要查外网 —— 守卫必须离线可复现，这里把 geocoder 钉成「永远查不到」。
    # 其它候选（时间插值、时间邻近、同一张图、同目录、连拍序号）不受影响。
    from photonmap.geocode import Geocoder

    original_search = Geocoder.search
    Geocoder.search = lambda self, *args, **kwargs: []  # type: ignore[assignment]
    fixture = Path(tempfile.mkdtemp(prefix="pm_behavior_guard_"))
    try:
        photos = build_fixture(fixture)
        workdir = fixture / "work"
        first = _open_once(photos, workdir, fixture)
        # 第二次打开：同一工作目录（索引 / 指纹 / 缩略图缓存都在）——
        # 2026-12-18「第二次打开空白」就是这条路径。
        second = _open_once(photos, workdir, fixture)
        return {
            "scenario": SCENARIO,
            "first_open": first,
            "second_open": second,
        }
    finally:
        Geocoder.search = original_search  # type: ignore[assignment]
        if not keep_temp:
            shutil.rmtree(fixture, ignore_errors=True)
        else:
            print(f"夹具保留在：{fixture}", file=sys.stderr)


# ---------------------------------------------------------------------------
# 差异报告
# ---------------------------------------------------------------------------


def _short(value, limit: int = 140) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def diff_snapshots(old, new, path: str = "", out: list[str] | None = None) -> list[str]:
    """逐字段比较两份快照，返回人类可读的差异行。"""
    if out is None:
        out = []
    if isinstance(old, dict) and isinstance(new, dict):
        for key in sorted(set(old) | set(new)):
            sub = f"{path}.{key}" if path else str(key)
            if key not in old:
                out.append(f"+ {sub} = {_short(new[key])}")
            elif key not in new:
                out.append(f"- {sub}（基线有，现在没了：{_short(old[key])}）")
            else:
                diff_snapshots(old[key], new[key], sub, out)
    elif isinstance(old, list) and isinstance(new, list):
        if len(old) != len(new):
            out.append(f"~ {path}：列表长度 {len(old)} → {len(new)}")
        for i in range(min(len(old), len(new))):
            diff_snapshots(old[i], new[i], f"{path}[{i}]", out)
    elif old != new:
        out.append(f"~ {path}：基线 {_short(old)} → 当前 {_short(new)}")
    return out


def _load_golden(path: Path) -> dict | None:
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

    parser = argparse.ArgumentParser(description="PhotonMap 既有行为基线守卫")
    parser.add_argument("--update", action="store_true", help="重写基线（必须同时给 --reason）")
    parser.add_argument("--reason", default="", help="为什么允许既有行为变化（用户明确要求的内容）")
    parser.add_argument("--golden", default=str(GOLDEN), help="基线文件路径（默认 tests/golden/behavior_baseline.json）")
    parser.add_argument("--keep-temp", action="store_true", help="保留临时夹具目录")
    args = parser.parse_args(argv)

    golden_path = Path(args.golden)
    if args.update and not args.reason.strip():
        print(
            "拒绝更新基线：必须用 --reason 写明「用户明确要求改变哪一项既有行为」。\n"
            "没有用户的新要求，既有行为就是冻结的 —— 差异应当当作回归来修。",
            file=sys.stderr,
        )
        return 2

    try:
        snapshot = run_scenario(keep_temp=args.keep_temp)
    except Exception as exc:  # noqa: BLE001 - 场景本身跑挂了要报清楚
        print(f"行为基线场景执行失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    old = _load_golden(golden_path)

    if args.update:
        record = {
            "meta": {
                "scenario": SCENARIO,
                "updated_at": datetime.now().strftime("%Y-%m-%d"),
                "reason": args.reason.strip(),
            },
            "snapshot": snapshot,
        }
        golden_path.parent.mkdir(parents=True, exist_ok=True)
        golden_path.write_text(
            json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        changed = diff_snapshots(old.get("snapshot", {}) if old else {}, snapshot)
        print(f"已更新行为基线：{golden_path.relative_to(ROOT) if golden_path.is_relative_to(ROOT) else golden_path}")
        print(f"理由：{args.reason.strip()}")
        print(f"相对旧基线的差异：{len(changed)} 处")
        for line in changed[:40]:
            print("  " + line)
        if len(changed) > 40:
            print(f"  …… 其余 {len(changed) - 40} 处省略")
        return 0

    if old is None:
        print(
            f"找不到行为基线：{golden_path}\n"
            "先跑 python tools/behavior_guard.py --update --reason \"<建立基线的原因>\"",
            file=sys.stderr,
        )
        return 1

    changed = diff_snapshots(old.get("snapshot", {}), snapshot)
    if not changed:
        first = snapshot.get("first_open", {}).get("counts", {})
        print(
            "行为基线一致："
            f"{first.get('located', 0)} 张已定位 / {first.get('pending', 0)} 张待确认 / "
            f"{first.get('groups', 0)} 个分组 / 两次打开（含索引缓存命中）结果相同"
        )
        return 0

    print(f"检测到既有行为变化（{len(changed)} 处）—— 没有用户新要求就不该改既有行为：")
    for line in changed[:60]:
        print("  " + line)
    if len(changed) > 60:
        print(f"  …… 其余 {len(changed) - 60} 处省略")
    print(
        "\n如果这不是你想要的：修代码，别动基线。\n"
        "如果用户明确要求了这项变化：python tools/behavior_guard.py --update --reason \"用户要求：……\""
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
