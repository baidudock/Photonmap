"""命令行入口。

    photonmap scan   <目录>
    photonmap export <目录> -o 输出目录 [--format kml geojson leaflet google baidu]
    photonmap serve  <目录> [--tile 名称=URL]
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

from . import __version__, coords
from .exif_reader import filename_timestamp, read_exif, read_photo, resolve_taken_at
from .evidence import EvidenceIndex
from .geo import prepare_timeline, suggest_sorted
from .locate import read_sidecar, remove_sidecar, write_exif_gps, write_sidecar
from .locations import load_locations, parse_location
from .models import PhotoRecord
from .scanner import scan_directory
from .tiles import tiles_with_max_zoom

log = logging.getLogger("photonmap")

FORMATS = ("kml", "geojson", "earth_web", "leaflet", "google", "baidu", "amap")


def _ensure_utf8_stdio() -> None:
    """强制 stdout/stderr 用 UTF-8，别让非 UTF-8 控制台把中文输出打死。

    Windows 控制台的代码页跟着系统 locale 走：英文版 / 区域设置非中文的机器
    是 cp1252，中文根本编不进去。程序里到处 print 中文 ——
    `serve` 的启动横幅（"照片地图服务已启动：…"）、`scan` 的结果表、
    `locate` 的提示……于是一行 print 就抛 UnicodeEncodeError。

    2026-12-08 的 CI 冒烟测试就是这么炸的：GitHub Actions 的 Windows runner
    默认 cp1252，`serve` 子进程刚启动就 UnicodeEncodeError 退出（code 2），
    报错位置 0-9 正好是那行 10 个字的横幅。

    这个坑本地复现不出来 —— 中文 Windows 控制台本来就是 UTF-8。
    所以不能靠「换个环境就好了」，得在程序里自己兜住。

    放在 main() 里而不是各入口脚本里：这样 `python -m photonmap`、
    打包后的 PhotonMapCli.exe、交互式菜单全都覆盖到，不会漏。

    reconfigure 只改编码不改 errors；万一拿不到（被重定向成不支持的对象），
    就退回 errors="replace"，至少不抛异常。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(levelname)s %(message)s",
    )


def collect_photos(
    src: Path,
    recursive: bool = True,
    default_location: tuple[float, float] | None = None,
    location_table: dict[str, tuple[float, float]] | None = None,
    exclude_dirs=None,
) -> tuple[list[PhotoRecord], int]:
    """扫描目录并解析照片，返回 (照片列表, 跳过数量)。

    EXIF 没有 GPS 的照片，优先用 location_table 里按文件名给的坐标，
    其次用 default_location；都没有则跳过。

    `exclude_dirs` 是要跳过的目录（比如工作目录——用户把它放在照片目录里时，
    里面的缩略图、标记图、导出产物会被当成照片）。
    """
    files = scan_directory(src, recursive=recursive, exclude_dirs=exclude_dirs)
    photos: list[PhotoRecord] = []
    skipped = 0
    for path in files:
        fallback = (location_table or {}).get(path.name) or default_location
        try:
            record = read_photo(path, fallback=fallback)
        except Exception as exc:
            log.warning("读取失败 %s: %s", path, exc)
            skipped += 1
            continue
        if record is None:
            skipped += 1
            continue
        photos.append(record)
    return photos, skipped


def _resolve_locations(args) -> tuple[tuple[float, float] | None, dict]:
    """把 --location / --locations 解析成 (默认坐标, 按文件名的坐标表)。"""
    default_location = None
    if getattr(args, "location", None):
        default_location = parse_location(args.location)
    table = load_locations(args.locations) if getattr(args, "locations", None) else {}
    return default_location, table


def _excluded_dirs(src: Path) -> list[Path]:
    """扫描照片时要跳过的目录。

    工作目录（缩略图、标记图、导出产物）默认在 `%LOCALAPPDATA%` 下，
    但用户可以把它设在照片目录里——那样里面的图片会被当成照片扫进来。
    """
    from .server import default_workdir

    excluded = [default_workdir(src)]
    # 备份目录也在工作目录底下，但一起排除更保险
    excluded.append(default_workdir(src) / "backups")
    return excluded


def cmd_scan(args) -> int:
    default_location, table = _resolve_locations(args)
    src = Path(args.source)
    photos, skipped = collect_photos(
        src, not args.no_recursive, default_location, table,
        exclude_dirs=_excluded_dirs(src),
    )
    if not photos:
        print(f"没有找到带 GPS 信息的照片（共检查 {skipped} 个文件）")
        print("提示：照片被相册重新导出后可能丢失定位，可用 --location 纬度,经度 手动指定位置")
        return 1

    print(f"找到 {len(photos)} 张带 GPS 的照片，跳过 {skipped} 个")
    for photo in photos:
        lat, lon = photo.coordinates(args.coord_system)
        extra = f"  {photo.taken_at:%Y-%m-%d %H:%M:%S}" if photo.taken_at else ""
        print(f"  {photo.name:<32} {lat:10.6f}, {lon:11.6f}{extra}")
    return 0


def _build_exporters(args) -> list:
    from .exporters import (
        AmapMapExporter,
        BaiduMapExporter,
        EarthWebExporter,
        GeoJsonExporter,
        GoogleMapsExporter,
        KmlExporter,
        LeafletExporter,
    )

    exporters = []
    for fmt in args.format:
        if fmt == "kml":
            exporters.append(
                KmlExporter(group_by_date=not args.no_group_by_date, with_route=not args.no_route)
            )
        elif fmt == "earth_web":
            exporters.append(
                EarthWebExporter(
                    image_mode=getattr(args, "image_mode", "url"),
                    image_base_url=getattr(args, "image_base_url", None),
                    group_by_date=not args.no_group_by_date,
                    with_route=not args.no_route,
                    verify_image_url=not getattr(args, "skip_image_url_check", False),
                )
            )
        elif fmt == "geojson":
            exporters.append(GeoJsonExporter(embed_thumbnails=args.embed_thumbnails))
        elif fmt == "leaflet":
            exporters.append(LeafletExporter())
        elif fmt == "google":
            exporters.append(GoogleMapsExporter(api_key=args.google_key))
        elif fmt == "baidu":
            exporters.append(BaiduMapExporter(ak=args.baidu_ak))
        elif fmt == "amap":
            exporters.append(
                AmapMapExporter(
                    amap_js_key=args.amap_js_key,
                    amap_js_code=args.amap_js_code,
                )
            )
    return exporters


def cmd_export(args) -> int:
    src = Path(args.source)
    out_dir = Path(args.output)
    default_location, table = _resolve_locations(args)
    photos, skipped = collect_photos(
        src, not args.no_recursive, default_location, table,
        exclude_dirs=_excluded_dirs(src),
    )
    if not photos:
        print(f"没有找到带 GPS 信息的照片（共检查 {skipped} 个文件）", file=sys.stderr)
        print(
            "提示：照片被相册重新导出后可能丢失定位，可用 --location 纬度,经度 手动指定位置",
            file=sys.stderr,
        )
        return 1

    # 参数组合由导出器自己校验（比如 earth_web 的 url 模式缺图片地址），
    # 在这里转成一句人话退出，别让 traceback 糊到用户脸上
    try:
        exporters = _build_exporters(args)
    except ValueError as exc:
        print(f"导出参数有误：{exc}", file=sys.stderr)
        return 2

    out_dir.mkdir(parents=True, exist_ok=True)
    failed: list[str] = []
    # 用 -f 传进来的格式名报错，不要用 exporter.name：
    # KmlExporter 和 GeoJsonExporter 都叫 "photos"，分不清是哪一个炸了。
    for fmt, exporter in zip(args.format, exporters):
        try:
            path = exporter.export(photos, out_dir)
        except Exception as exc:
            log.error("导出 %s 失败: %s", fmt, exc)
            failed.append(fmt)
            continue
        print(f"  {exporter.name:<12} → {path}")
        base_url = getattr(exporter, "image_base_url", None)
        if base_url:
            print(f"    还需要：把 {out_dir / 'files'} 里的图片传到 {base_url} 才能看到照片")
        check = getattr(exporter, "image_url_check", None)
        if check is not None:
            if check.ok:
                print(f"    图片地址自检通过：{check.message}（{check.url}）")
            else:
                print(f"    注意：图片地址自检未通过 —— {check.message}")
                print(f"    检查地址：{check.url}")
                print("    文件已照常生成；确认能匿名打开这张图后再导入 Google Earth 网页版")

    suffix = f"，跳过 {skipped} 个无位置的文件" if skipped else ""
    print(f"共导出 {len(photos)} 张照片{suffix}")
    if failed:
        # 部分成功也要让脚本/CI 看见：以前这里永远 return 0，
        # 0.2.14 的 base64 导出异常因此潜伏了很久才被发现。
        print(f"有 {len(failed)} 个格式导出失败：{', '.join(failed)}", file=sys.stderr)
        return 1
    return 0


# 不带 --tile 时的默认底图
# 默认底图：ArcGIS 卫星 + 街道（免密钥、WGS-84）。
# 以前用 OSM 官方公共瓦片，但那套瓦片不许应用嵌入，会被 403 拦截。
DEFAULT_TILES = tiles_with_max_zoom(18)


def _split_system(url: str) -> tuple[str, str]:
    """从 URL 末尾拆出可选的坐标基准：--tile "名称=URL@gcj02"。

    只认 wgs84/gcj02/bd09 三个值，免得把 URL 里本来就有的 @ 误当成基准。
    """
    head, sep, tail = url.rpartition("@")
    if sep and tail in coords.SYSTEMS:
        return head, tail
    return url, "wgs84"


def _build_tiles(args) -> list[dict]:
    """把 --tile / --tiles 解析成底图配置列表。"""
    tiles: list[dict] = []
    for spec in getattr(args, "tile", None) or []:
        name, sep, url = spec.partition("=")
        if not sep:
            name, url = "底图", name
        url, system = _split_system(url.strip())
        tiles.append(
            {
                "name": name.strip() or "底图",
                "url": url,
                "attribution": args.attribution or "",
                "maxZoom": args.tile_max_zoom,
                "coord_system": system,
            }
        )

    if getattr(args, "tiles", None):
        url, system = _split_system(args.tiles.strip())
        tiles.append(
            {
                "name": "底图",
                "url": url,
                "attribution": args.attribution or "",
                "maxZoom": args.tile_max_zoom,
                "coord_system": system,
            }
        )

    if not tiles:
        tiles.extend(tiles_with_max_zoom(args.tile_max_zoom))
    return tiles


def cmd_locate(args) -> int:
    """批量确定或修改照片位置。

    三种动作：
    - ``--apply-candidates``：按各自的最佳候选给没有 GPS 的照片补位置；
    - ``--set 纬度,经度``：把选中的照片钉在指定的点；
    - ``--clear``：删掉选中的照片的人工定位（退回相机 GPS 或待确认）。

    写的都是旁车文件，原图一个字节不动。
    """
    src = Path(args.source)
    if not src.exists():
        print(f"错误: 目录不存在: {src}", file=sys.stderr)
        return 2

    files = scan_directory(
        src, recursive=not args.no_recursive, exclude_dirs=_excluded_dirs(src)
    )
    if not files:
        print("目录里没有照片")
        return 1

    dry_run = bool(args.dry_run)

    if not (
        args.apply_candidates
        or args.set
        or args.clear
        or args.embed_sidecars
        or args.prune_sidecars
    ):
        print(
            "错误: 至少要指定一种动作：--apply-candidates / --set / --clear / "
            "--embed-sidecars / --prune-sidecars",
            file=sys.stderr,
        )
        return 2

    if args.prune_sidecars:
        selected = _select_files(files, args.files, args.all or not args.files)
        if not selected:
            print("没有匹配到照片", file=sys.stderr)
            return 1
        removed = 0
        kept = 0
        for path in selected:
            sidecar = read_sidecar(path)
            if sidecar is None:
                continue
            exif = read_exif(path)
            if not exif.has_gps:
                kept += 1
                if dry_run:
                    print(f"[dry-run] 保留旁车 {path.name}（EXIF 里没有坐标）")
                continue
            if abs(exif.lat - sidecar[0]) > 1e-5 or abs(exif.lon - sidecar[1]) > 1e-5:
                kept += 1
                if dry_run:
                    print(f"[dry-run] 保留旁车 {path.name}（EXIF 与旁车坐标不一致）")
                continue
            if dry_run:
                print(f"[dry-run] 删除旁车 {path.name}")
                removed += 1
                continue
            if remove_sidecar(path):
                removed += 1
            else:
                kept += 1
        verb = "将删除" if dry_run else "已删除"
        extra = f"，保留 {kept} 个（EXIF 没有坐标或不一致）" if kept else ""
        print(f"{verb}旁车 {removed} 个{extra}")
        return 0

    if args.embed_sidecars:
        selected = _select_files(files, args.files, args.all or not args.files)
        if not selected:
            print("没有匹配到照片", file=sys.stderr)
            return 1
        if args.backup_dir:
            backup_dir = Path(args.backup_dir)
        else:
            from .server import default_workdir

            backup_dir = default_workdir(src) / "backups"
        embedded = 0
        skipped = 0
        for path in selected:
            sidecar = read_sidecar(path)
            if sidecar is None:
                skipped += 1
                continue
            if dry_run:
                print(f"[dry-run] {path.name}: {sidecar[0]:.6f}, {sidecar[1]:.6f}")
                embedded += 1
                continue
            if write_exif_gps(path, sidecar[0], sidecar[1], backup_dir=backup_dir):
                embedded += 1
                if args.delete_sidecar:
                    remove_sidecar(path)
            else:
                skipped += 1
        verb = "将写入" if dry_run else "已写入"
        extra = f"，跳过 {skipped} 张（没有旁车或不支持该格式）" if skipped else ""
        print(f"{verb} EXIF {embedded} 张{extra}")
        return 0

    if args.apply_candidates:
        # --apply-candidates 不指定范围时，默认处理目录里的全部照片
        selected = _select_files(files, args.files, args.all or not args.files)
        if not selected:
            print("没有匹配到照片", file=sys.stderr)
            return 1
        # 推断的**参照**要用全库的已定位照片——只选一张照片不代表
        # 其它照片就不该拿来当锚点；--files 只限制写哪些照片。
        located, pending = _split_records(files)
        wanted = {path for path in selected}
        timeline = prepare_timeline(located)
        # 证据索引（序号/图像副本/目录/人工确认）也要一起建，
        # 这样时间不可信的照片（截图、转发件）也能有候选。
        evidence = EvidenceIndex(located)
        written = 0
        for photo in pending:
            if photo.path not in wanted:
                continue
            info = photo.source_info
            time_usable = info is None or info.time_trust.usable
            if time_usable:
                candidates = evidence.suggest(photo, timeline=timeline)
            else:
                candidates = evidence.suggest(photo, timeline=None)
            if not candidates:
                print(f"  {photo.name:<32} 没有可推断的候选，跳过")
                continue
            best = candidates[0]
            if not dry_run:
                write_sidecar(photo.path, best.lat, best.lon)
            print(
                f"  {photo.name:<32} → {best.lat:10.6f}, {best.lon:11.6f}"
                f"（{best.confidence}·{best.kind}）{'  [试运行]' if dry_run else ''}"
            )
            written += 1
        if not written:
            print("没有可以补上位置的照片")
            return 1
        print(f"共处理 {written} 张" + ("（试运行，没有写盘）" if dry_run else ""))
        return 0

    selected = _select_files(files, args.files, args.all)
    if not selected:
        print("没有匹配到照片", file=sys.stderr)
        return 1

    if args.clear:
        removed = 0
        for path in selected:
            if dry_run:
                # 试运行只看不写：真删了文件，用户却以为没动
                print(f"  将清除位置：{path.name}")
                continue
            if remove_sidecar(path):
                removed += 1
                print(f"  已清除位置：{path.name}")
            else:
                print(f"  {path.name:<32} 本来就没有人工定位")
        if dry_run:
            print("（试运行，没有写盘）")
        else:
            print(f"共清除 {removed} 张的人工定位")
        return 0

    lat, lon = parse_location(args.set)
    for path in selected:
        if not dry_run:
            write_sidecar(path, lat, lon)
        print(f"  {path.name:<32} → {lat:10.6f}, {lon:11.6f}")
    print(f"共处理 {len(selected)} 张" + ("（试运行，没有写盘）" if dry_run else ""))
    return 0


def _split_records(files: list[Path]) -> tuple[list[PhotoRecord], list[PhotoRecord]]:
    """把照片分成已定位与待确认两堆。

    判定口径要和 `server.PhotoLibrary._read_record()` 一致：
    **旁车文件优先于 EXIF**——人工标定过的位置不能被当成「没有位置」，
    否则 --apply-candidates 会把人工标定的位置覆盖成推断值。
    """
    located: list[PhotoRecord] = []
    pending: list[PhotoRecord] = []
    for path in files:
        sidecar = read_sidecar(path)
        if sidecar is not None:
            exif = read_exif(path)
            located.append(
                PhotoRecord(
                    path=path,
                    lat=sidecar[0],
                    lon=sidecar[1],
                    altitude=exif.altitude,
                    taken_at=resolve_taken_at(path, exif.taken_at),
                    source="sidecar",
                )
            )
            continue
        record = read_photo(path)
        if record is not None:
            located.append(record)
            continue
        exif = read_exif(path)
        pending.append(
            PhotoRecord(
                path=path,
                lat=0.0,
                lon=0.0,
                altitude=exif.altitude,
                taken_at=resolve_taken_at(path, exif.taken_at),
                source="none",
            )
        )
    return located, pending


def _select_files(files: list[Path], names: str | None, everything: bool) -> list[Path]:
    """按 --files（逗号分隔的文件名）或 --all 选出照片。"""
    if everything:
        return list(files)
    wanted = {part.strip() for part in (names or "").replace("，", ",").split(",") if part.strip()}
    if not wanted:
        return []
    return [path for path in files if path.name in wanted]


def cmd_serve(args) -> int:
    if not args.tile_max_zoom:
        args.tile_max_zoom = 18
    default_location, table = _resolve_locations(args)
    tiles = _build_tiles(args)

    from .server import serve

    try:
        serve(
            Path(args.source),
            tiles=tiles,
            workdir=Path(args.workdir) if args.workdir else None,
            host=args.host,
            port=args.port,
            coord_system=args.coord_system,
            recursive=not args.no_recursive,
            default_location=default_location,
            location_table=table,
            poll_ms=int(args.interval * 1000),
            api_key=args.google_key or os.environ.get("GOOGLE_MAPS_API_KEY"),
            baidu_ak=args.baidu_ak or os.environ.get("BAIDU_MAP_AK"),
            amap_key=args.amap_key or os.environ.get("AMAP_API_KEY"),
            amap_js_key=args.amap_js_key or os.environ.get("AMAP_JS_KEY"),
            amap_js_code=args.amap_js_code or os.environ.get("AMAP_JS_CODE"),
            write_exif=args.write_exif,
            open_browser=not args.no_open,
        )
    except FileNotFoundError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2
    return 0


def _read_cookie(args) -> str:
    """拿一刻相册的 Cookie。

    优先级：--cookie-file > --cookie > 环境变量 YIKE_COOKIE_FILE > YIKE_COOKIE。
    """
    if getattr(args, "cookie_file", None):
        path = Path(args.cookie_file)
        try:
            return path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ValueError(f"读不了 Cookie 文件 {path}：{exc}") from exc
    if getattr(args, "cookie", None):
        return args.cookie.strip()
    env_file = os.environ.get("YIKE_COOKIE_FILE")
    if env_file:
        try:
            return Path(env_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ValueError(f"读不了 Cookie 文件 {env_file}：{exc}") from exc
    env_cookie = os.environ.get("YIKE_COOKIE")
    if env_cookie:
        return env_cookie.strip()
    raise ValueError(
        "没给 Cookie。取法：① 浏览器登录 https://photo.baidu.com "
        "② F12 → Network → 刷新页面 → 点任意一个请求 → Request Headers → "
        "复制整串 Cookie（要含 BDUSS）③ 存成文本文件，用 --cookie-file 指向它"
        "（别把 Cookie 直接写在命令行里，会进命令历史）"
    )


def cmd_yike(args) -> int:
    """从一刻相册拉一个相册到本地目录，并体检 EXIF GPS。"""
    from .cloud import yike

    cookie = _read_cookie(args)
    client = yike.YikeClient(cookie, bdstoken=args.bdstoken or "")

    if args.list_albums:
        albums = client.list_albums()
        if not albums:
            print("一个相册都没有")
            return 1
        print(f"共 {len(albums)} 个相册：")
        for album in albums:
            print(f"  {album.album_id}  {album.title}（{album.file_count} 张）")
        return 0

    if not args.album:
        print("错误: 要么用 --list-albums 看相册，要么用 --album 指定相册", file=sys.stderr)
        return 2
    if not args.output:
        print("错误: --album 拉取时必须给 -o/--output 输出目录", file=sys.stderr)
        return 2

    album = yike.resolve_album(client, args.album)
    print(f"相册「{album.title}」（{album.album_id}）")

    def progress(done: int, total: int, path, action: str) -> None:
        if action == "download":
            print(f"  [{done}/{total}] 下载 {path.name}")

    report = yike.sync_album(
        client,
        album,
        Path(args.output),
        limit=args.limit,
        skip_existing=not args.force,
        progress=progress,
    )
    print(report.summary())
    for message in report.errors[:10]:
        print(f"  失败：{message}", file=sys.stderr)
    if report.errors:
        print(f"  （另有 {len(report.errors) - 10} 条失败没显示）", file=sys.stderr)

    if args.no_verify:
        return 0

    exif = yike.verify_exif(Path(args.output), limit=args.verify_limit)
    print(f"EXIF 体检：{exif.summary()}")
    for name, lat, lon in exif.samples:
        print(f"  {name:<32} {lat:10.6f}, {lon:11.6f}")
    if exif.total and exif.with_gps == 0:
        print(
            "提示：这些照片没有 GPS。可以试试云端的「地点相册」，"
            "或者用 locate 子命令人工补录位置。"
        )
    return 0


def _cmd_interactive(args) -> int:
    """交互式菜单。延迟导入，免得和 interactive 模块绕成循环。"""
    from .interactive import run_interactive

    return run_interactive()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="photonmap",
        description="把带 GPS 信息的照片导出成 Google Earth / Google Maps / 百度地图能看的文件",
    )
    parser.add_argument("--version", action="version", version=f"photonmap {__version__}")
    parser.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")
    sub = parser.add_subparsers(dest="command", required=True)

    p_interactive = sub.add_parser(
        "interactive", help="交互式菜单（双击 PhotonMapCli.exe 时默认进入）"
    )
    p_interactive.set_defaults(func=_cmd_interactive)

    p_scan = sub.add_parser("scan", help="扫描目录，列出带 GPS 的照片及其坐标")
    p_scan.add_argument("source", help="照片目录")
    p_scan.add_argument("--no-recursive", action="store_true", help="不递归子目录")
    p_scan.add_argument(
        "--coord-system",
        default="wgs84",
        choices=list(coords.SYSTEMS),
        help="显示时使用的坐标系（默认 wgs84）",
    )
    p_scan.set_defaults(func=cmd_scan)

    p_export = sub.add_parser("export", help="导出为地图可读的文件")
    p_export.add_argument("source", help="照片目录")
    p_export.add_argument("-o", "--output", required=True, help="输出目录")
    p_export.add_argument(
        "-f",
        "--format",
        action="append",
        choices=list(FORMATS),
        help="导出格式，可重复指定（默认 kml）",
    )
    p_export.add_argument("--no-recursive", action="store_true", help="不递归子目录")
    p_export.add_argument(
        "--no-group-by-date", action="store_true", help="KML / earth_web 不按日期分组"
    )
    p_export.add_argument("--no-route", action="store_true", help="KML / earth_web 不画拍摄轨迹")
    p_export.add_argument(
        "--image-mode",
        choices=["url", "base64", "none"],
        default="url",
        help=(
            "earth_web 格式的图片形态：url 指向公网地址（默认，需配 --image-base-url）；"
            "base64 把缩略图编进 KML（照片不出本机，网页版是否显示尚待实测）；none 只出点位"
        ),
    )
    p_export.add_argument(
        "--image-base-url",
        default=None,
        metavar="URL",
        help="earth_web 的 url 模式用：图片所在目录的公开地址，如 https://example.com/photos/",
    )
    p_export.add_argument(
        "--skip-image-url-check",
        action="store_true",
        help=(
            "跳过图片直链自检（默认会 HEAD 一张真实缩略图，确认地址能匿名访问且返回的是图片；"
            "离线或图床不吃 HEAD 时可关掉，自检失败只警告不拦导出）"
        ),
    )
    p_export.add_argument(
        "--embed-thumbnails", action="store_true", help="GeoJSON 内嵌缩略图（文件会变大）"
    )
    p_export.add_argument("--google-key", default=None, help="Google Maps API Key（默认读环境变量）")
    p_export.add_argument("--baidu-ak", default=None, help="百度地图 AK（默认读环境变量）")
    p_export.set_defaults(func=cmd_export)

    p_serve = sub.add_parser("serve", help="启动本地服务，实时显示目录里的照片")
    p_serve.add_argument("source", help="照片目录")
    p_serve.add_argument(
        "--tile",
        action="append",
        metavar="名称=URL",
        help=(
            "瓦片底图，形如 名称=https://.../{z}/{x}/{y}.png，可重复指定；"
            "URL 末尾可加 @wgs84/@gcj02/@bd09 指定该底图的坐标基准（默认 wgs84）"
        ),
    )
    p_serve.add_argument(
        "--tiles",
        metavar="URL",
        help="单个瓦片 URL 模板（等价于 --tile 底图=URL），末尾同样可加 @基准",
    )
    p_serve.add_argument(
        "--tile-max-zoom", type=int, default=18, help="瓦片的最大缩放层级（默认 18）"
    )
    p_serve.add_argument("--attribution", default="", help="底图版权署名")
    p_serve.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    p_serve.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    p_serve.add_argument(
        "--interval", type=float, default=2.0, help="目录轮询间隔秒数（默认 2）"
    )
    p_serve.add_argument("--workdir", default=None, help="缩略图等派生资源的存放目录")
    p_serve.add_argument(
        "--coord-system",
        default="wgs84",
        choices=list(coords.SYSTEMS),
        help="底图使用的坐标系（默认 wgs84）",
    )
    p_serve.add_argument("--no-recursive", action="store_true", help="不递归子目录")
    p_serve.add_argument("--no-open", action="store_true", help="启动后不自动打开浏览器")
    p_serve.add_argument(
        "--write-exif",
        action="store_true",
        help="确认位置时改写原文件的 EXIF（先备份到工作目录的 backups/）",
    )
    p_serve.add_argument("--google-key", default=None, help="Google Maps API Key（默认读环境变量）")
    p_serve.add_argument("--baidu-ak", default=None, help="百度地图 AK（默认读环境变量）")
    p_serve.add_argument(
        "--amap-key",
        default=None,
        help="高德 Web 服务 key（默认读环境变量 AMAP_API_KEY）；给了它地址搜索在境内更准",
    )
    for p in (p_serve, p_export):
        p.add_argument(
            "--amap-js-key",
            default=None,
            help="高德 JS API Key（默认读环境变量 AMAP_JS_KEY）；「高德官方」引擎要用",
        )
        p.add_argument(
            "--amap-js-code",
            default=None,
            help="高德安全密钥（默认读环境变量 AMAP_JS_CODE）；2021-12-02 之后申请的 key 必须配",
        )
    for p in (p_scan, p_export, p_serve):
        p.add_argument(
            "--location",
            default=None,
            metavar="LAT,LON",
            help="给没有 GPS 的照片使用的默认坐标，例如 31.2304,121.4737",
        )
        p.add_argument(
            "--locations",
            default=None,
            metavar="CSV",
            help="逐张指定坐标的 CSV（文件名,纬度,经度），优先于 --location",
        )
    p_serve.set_defaults(func=cmd_serve)

    p_locate = sub.add_parser("locate", help="批量确定或修改照片位置")
    p_locate.add_argument("source", help="照片目录")
    p_locate.add_argument(
        "--apply-candidates",
        action="store_true",
        help="按各自的最佳候选给没有 GPS 的照片补上位置",
    )
    p_locate.add_argument(
        "--set",
        dest="set",
        default=None,
        metavar="LAT,LON",
        help="把选中的照片钉在指定的点，例如 --set 30.1,120.2",
    )
    p_locate.add_argument(
        "--clear",
        action="store_true",
        help="清除选中的照片的人工定位（退回相机 GPS 或待确认）",
    )
    p_locate.add_argument(
        "--embed-sidecars",
        action="store_true",
        help="把旁车文件里的坐标写进照片 EXIF（会先备份原图）",
    )
    p_locate.add_argument(
        "--delete-sidecar",
        action="store_true",
        help="与 --embed-sidecars 配合：写入成功后删掉旁车文件",
    )
    p_locate.add_argument(
        "--prune-sidecars",
        action="store_true",
        help="删除「EXIF 坐标与旁车一致」的照片的旁车文件（不改原图）",
    )
    p_locate.add_argument(
        "--backup-dir",
        default=None,
        help="改写 EXIF 前的备份目录（默认放在工作目录的 backups 下）",
    )
    p_locate.add_argument(
        "--files",
        default=None,
        metavar="A.JPG,B.JPG",
        help="逗号分隔的文件名，指定要处理哪些照片",
    )
    p_locate.add_argument("--all", action="store_true", help="处理目录里的所有照片")
    p_locate.add_argument(
        "--dry-run",
        action="store_true",
        help="只打印将要做什么，不写盘",
    )
    p_locate.add_argument("--no-recursive", action="store_true", help="不递归子目录")
    p_locate.set_defaults(func=cmd_locate)

    p_yike = sub.add_parser(
        "yike", help="从一刻相册（百度网盘云相册）拉相册到本地，并体检 EXIF GPS"
    )
    p_yike.add_argument(
        "--cookie",
        default=None,
        help="浏览器登录 photo.baidu.com 后的整串 Cookie（也可用环境变量 YIKE_COOKIE）",
    )
    p_yike.add_argument(
        "--cookie-file",
        default=None,
        help="存放 Cookie 的文本文件（推荐，别把 Cookie 写进命令历史；"
        "也可用环境变量 YIKE_COOKIE_FILE）",
    )
    p_yike.add_argument("--bdstoken", default=None, help="不给就用 Cookie 自动换一个")
    p_yike.add_argument("--list-albums", action="store_true", help="只列出所有相册")
    p_yike.add_argument("--album", default=None, help="相册 id 或标题")
    p_yike.add_argument("-o", "--output", default=None, help="下载到哪个目录")
    p_yike.add_argument("--limit", type=int, default=0, help="最多拉几个文件（先小试就用它）")
    p_yike.add_argument("--force", action="store_true", help="忽略清单，重新下载")
    p_yike.add_argument("--no-verify", action="store_true", help="拉完不做 EXIF 体检")
    p_yike.add_argument(
        "--verify-limit", type=int, default=0, help="体检时最多检查几个文件（默认全查）"
    )
    p_yike.set_defaults(func=cmd_yike)
    return parser


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    _setup_logging(args.verbose)
    if getattr(args, "format", None) is None:
        args.format = ["kml"]
    try:
        return args.func(args)
    except (FileNotFoundError, ValueError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
