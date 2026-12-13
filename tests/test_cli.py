import pytest

import json

from photonmap.cli import main


def test_scan_lists_photos(photo_dir, capsys):
    code = main(["scan", str(photo_dir)])
    out = capsys.readouterr().out
    assert code == 0
    assert "找到 3 张带 GPS 的照片" in out
    assert "IMG_0001.jpg" in out


def test_scan_in_gcj02(photo_dir, capsys):
    main(["scan", str(photo_dir), "--coord-system", "gcj02"])
    out = capsys.readouterr().out
    # GCJ-02 下上海坐标会偏移
    assert "31.2304" not in out


def test_export_kml_and_geojson(photo_dir, tmp_path, capsys):
    out_dir = tmp_path / "out"
    code = main(["export", str(photo_dir), "-o", str(out_dir), "-f", "kml", "-f", "geojson"])
    assert code == 0
    assert (out_dir / "photos.kml").exists()
    assert (out_dir / "photos.kmz").exists()
    assert (out_dir / "photos.geojson").exists()

    data = json.loads((out_dir / "photos.geojson").read_text(encoding="utf-8"))
    assert len(data["features"]) == 3


def test_export_failure_returns_nonzero_but_keeps_going(photo_dir, tmp_path, monkeypatch, caplog, capsys):
    """一个格式炸了不能吞掉；其它格式照常导出，退出码必须是 1。"""
    from photonmap.exporters import KmlExporter

    def boom(self, photos, out_dir):
        raise RuntimeError("磁盘满了")

    monkeypatch.setattr(KmlExporter, "export", boom)
    out_dir = tmp_path / "out"
    code = main(["export", str(photo_dir), "-o", str(out_dir), "-f", "kml", "-f", "geojson"])
    assert code == 1
    assert (out_dir / "photos.geojson").exists()
    assert "导出 kml 失败: 磁盘满了" in caplog.text
    captured = capsys.readouterr()
    assert "1 个格式导出失败：kml" in captured.err
    assert "共导出 3 张照片" in captured.out


def test_export_all_formats_failed_lists_them(photo_dir, tmp_path, monkeypatch, capsys):
    from photonmap.exporters import GeoJsonExporter, KmlExporter

    def boom(self, photos, out_dir):
        raise RuntimeError("炸了")

    monkeypatch.setattr(KmlExporter, "export", boom)
    monkeypatch.setattr(GeoJsonExporter, "export", boom)
    code = main([
        "export", str(photo_dir), "-o", str(tmp_path / "out"),
        "-f", "kml", "-f", "geojson",
    ])
    assert code == 1
    assert "2 个格式导出失败：kml, geojson" in capsys.readouterr().err


def test_export_default_format_is_kml(photo_dir, tmp_path):
    out_dir = tmp_path / "out"
    main(["export", str(photo_dir), "-o", str(out_dir)])
    assert (out_dir / "photos.kmz").exists()


def test_export_no_gps_photos(tmp_path, capsys):
    from PIL import Image

    empty = tmp_path / "empty"
    empty.mkdir()
    Image.new("RGB", (16, 16)).save(empty / "a.jpg")
    code = main(["export", str(empty), "-o", str(tmp_path / "out")])
    assert code == 1


def test_locate_set_writes_sidecar(photo_dir, capsys):
    """--set 给指定文件钉一个点。"""
    code = main([
        "locate", str(photo_dir),
        "--set", "30.1,120.2",
        "--files", "IMG_0001.jpg",
    ])
    assert code == 0
    from photonmap.locate import read_sidecar

    assert read_sidecar(photo_dir / "IMG_0001.jpg") == pytest.approx((30.1, 120.2))


def test_locate_set_all(photo_dir):
    """--all 给目录里所有照片钉一个点。"""
    code = main(["locate", str(photo_dir), "--set", "30.1,120.2", "--all"])
    assert code == 0
    from photonmap.locate import read_sidecar

    for name in ("IMG_0001.jpg", "IMG_0002.jpg", "IMG_0003.jpg"):
        assert read_sidecar(photo_dir / name) == pytest.approx((30.1, 120.2))


def test_locate_clear_removes_sidecar(photo_dir):
    """--clear 删掉旁车文件。"""
    main(["locate", str(photo_dir), "--set", "30.1,120.2", "--all"])
    code = main(["locate", str(photo_dir), "--clear", "--files", "IMG_0001.jpg"])
    assert code == 0
    from photonmap.locate import read_sidecar, sidecar_path

    assert read_sidecar(photo_dir / "IMG_0001.jpg") is None
    assert not sidecar_path(photo_dir / "IMG_0001.jpg").exists()
    # 其它照片不动
    assert read_sidecar(photo_dir / "IMG_0002.jpg") is not None


def test_locate_apply_candidates(photo_dir, capsys):
    """--apply-candidates 按各自的最佳候选批量补位置。"""
    from datetime import datetime

    from conftest import write_timed_photo
    from photonmap.locate import read_sidecar

    write_timed_photo(photo_dir / "no_gps.jpg", datetime(2024, 5, 1, 12, 40, 0))
    code = main(["locate", str(photo_dir), "--apply-candidates"])
    assert code == 0
    out = capsys.readouterr().out
    assert "no_gps.jpg" in out
    lat, lon = read_sidecar(photo_dir / "no_gps.jpg")
    # 夹在 12:30 与 13:00 两张已定位照片之间的 12:40 → 按时间插值
    ratio = 10 / 30
    assert lat == pytest.approx(31.2304 + (31.2400 - 31.2304) * ratio, abs=1e-4)
    assert lon == pytest.approx(121.4737 + (121.4800 - 121.4737) * ratio, abs=1e-4)


def test_locate_dry_run_writes_nothing(photo_dir, capsys):
    """--dry-run 只打印将要做什么，不写盘。"""
    from datetime import datetime

    from conftest import write_timed_photo
    from photonmap.locate import read_sidecar

    write_timed_photo(photo_dir / "no_gps.jpg", datetime(2024, 5, 1, 12, 40, 0))
    code = main(["locate", str(photo_dir), "--apply-candidates", "--dry-run"])
    assert code == 0
    out = capsys.readouterr().out
    assert "no_gps.jpg" in out
    assert read_sidecar(photo_dir / "no_gps.jpg") is None


def test_locate_missing_directory(tmp_path):
    code = main(["locate", str(tmp_path / "不存在"), "--set", "30,120", "--all"])
    assert code == 2


def test_locate_clear_dry_run_keeps_sidecar(photo_dir):
    """--dry-run 不能真删文件：用户以为没动，位置却已经被抹掉。"""
    from photonmap.locate import read_sidecar, write_sidecar

    write_sidecar(photo_dir / "IMG_0001.jpg", 30.5, 120.5)
    code = main([
        "locate", str(photo_dir), "--clear", "--files", "IMG_0001.jpg", "--dry-run",
    ])
    assert code == 0
    assert read_sidecar(photo_dir / "IMG_0001.jpg") == pytest.approx((30.5, 120.5))


def test_locate_apply_candidates_keeps_manual_position(photo_dir):
    """人工标定过的位置不能被候选推断覆盖。"""
    from datetime import datetime

    from conftest import write_timed_photo
    from photonmap.locate import read_sidecar, write_sidecar

    photo = photo_dir / "no_gps.jpg"
    write_timed_photo(photo, datetime(2024, 5, 1, 12, 40, 0))
    write_sidecar(photo, 22.5, 114.0)
    main(["locate", str(photo_dir), "--apply-candidates"])
    assert read_sidecar(photo) == pytest.approx((22.5, 114.0))


def test_locate_apply_candidates_respects_files(photo_dir):
    """--apply-candidates 也要认 --files：只处理选中的照片。"""
    from datetime import datetime

    from conftest import write_timed_photo
    from photonmap.locate import read_sidecar

    write_timed_photo(photo_dir / "a.jpg", datetime(2024, 5, 1, 12, 40, 0))
    write_timed_photo(photo_dir / "b.jpg", datetime(2024, 5, 1, 12, 50, 0))
    main(["locate", str(photo_dir), "--apply-candidates", "--files", "a.jpg"])
    assert read_sidecar(photo_dir / "a.jpg") is not None
    assert read_sidecar(photo_dir / "b.jpg") is None


def test_locate_embed_sidecars_writes_exif(photo_dir, tmp_path, capsys):
    """--embed-sidecars 把旁车坐标写进 EXIF，并留下备份。"""
    from photonmap.exif_reader import read_exif

    main(["locate", str(photo_dir), "--set", "30.5555,120.6666", "--files", "IMG_0001.jpg"])
    code = main([
        "locate", str(photo_dir), "--embed-sidecars",
        "--files", "IMG_0001.jpg", "--backup-dir", str(tmp_path / "bk"),
    ])
    assert code == 0
    data = read_exif(photo_dir / "IMG_0001.jpg")
    assert round(data.lat, 4) == 30.5555
    assert round(data.lon, 4) == 120.6666
    assert list((tmp_path / "bk").glob("*")), "应该留下原图备份"
    assert "已写入 EXIF 1 张" in capsys.readouterr().out


def test_locate_embed_sidecars_dry_run(photo_dir, tmp_path, capsys):
    from photonmap.exif_reader import read_exif

    main(["locate", str(photo_dir), "--set", "30.5555,120.6666", "--files", "IMG_0001.jpg"])
    before = read_exif(photo_dir / "IMG_0001.jpg")
    code = main([
        "locate", str(photo_dir), "--embed-sidecars",
        "--files", "IMG_0001.jpg", "--backup-dir", str(tmp_path / "bk"), "--dry-run",
    ])
    assert code == 0
    after = read_exif(photo_dir / "IMG_0001.jpg")
    assert after.lat == before.lat, "dry-run 不应改写原图"
    assert "[dry-run]" in capsys.readouterr().out


def test_locate_prune_sidecars_removes_matching(photo_dir):
    from photonmap.exif_reader import read_exif
    from photonmap.locate import read_sidecar

    original = read_exif(photo_dir / "IMG_0001.jpg")
    main([
        "locate", str(photo_dir), "--set", f"{original.lat},{original.lon}",
        "--files", "IMG_0001.jpg",
    ])
    assert read_sidecar(photo_dir / "IMG_0001.jpg") is not None
    code = main([
        "locate", str(photo_dir), "--prune-sidecars", "--files", "IMG_0001.jpg"
    ])
    assert code == 0
    assert read_sidecar(photo_dir / "IMG_0001.jpg") is None


def test_locate_prune_sidecars_keeps_mismatched(photo_dir):
    from photonmap.locate import read_sidecar

    main(["locate", str(photo_dir), "--set", "1.0,2.0", "--files", "IMG_0001.jpg"])
    code = main([
        "locate", str(photo_dir), "--prune-sidecars", "--files", "IMG_0001.jpg"
    ])
    assert code == 0
    assert read_sidecar(photo_dir / "IMG_0001.jpg") is not None


def test_中文输出不受cp1252控制台影响():
    """GitHub Actions 的 Windows runner 控制台是 cp1252，中文编不进去。

    程序里到处 print 中文（`serve` 的启动横幅、`scan` 的结果表……），
    一行 print("照片地图服务已启动：…") 就会抛 UnicodeEncodeError ——
    2026-12-08 的 CI 冒烟测试就是这么炸的，报错位置 0-9 正好是那 10 个字。

    这个坑在中文 Windows 上永远复现不出来（控制台本来就是 UTF-8），
    所以必须靠测试把它钉住：把 stdout 换成 cp1252 再调一次。
    """
    import io
    import sys

    from photonmap import cli

    original = sys.stdout
    try:
        sys.stdout = io.TextIOWrapper(
            io.BytesIO(), encoding="cp1252", errors="strict"
        )
        cli._ensure_utf8_stdio()
        # 不抛异常就说明 reconfigure 生效了
        sys.stdout.write("照片地图服务已启动：http://127.0.0.1:8765/\n")
        sys.stdout.flush()
    finally:
        sys.stdout = original


def test_ensure_utf8_stdio存在且可调用():
    """入口脚本（packaging/cli_entry.py）靠它兜住非 UTF-8 控制台。

    打包入口不再自己实现一份 —— 统一调 cli._ensure_utf8_stdio，
    免得两处实现漂移。这里锁住「这个函数必须还在」。
    """
    from photonmap import cli

    assert callable(cli._ensure_utf8_stdio)


def test_中文输出不受cp1252控制台影响():
    """GitHub Actions 的 Windows runner 控制台是 cp1252，中文编不进去。

    程序里到处 print 中文（`serve` 的启动横幅、`scan` 的结果表……），
    一行 print("照片地图服务已启动：…") 就会抛 UnicodeEncodeError ——
    2026-12-08 的 CI 冒烟测试就是这么炸的，报错位置 0-9 正好是那 10 个字。

    这个坑在中文 Windows 上永远复现不出来（控制台本来就是 UTF-8），
    所以必须靠测试把它钉住：把 stdout 换成 cp1252 再调一次。
    """
    import io
    import sys

    from photonmap import cli

    original = sys.stdout
    try:
        sys.stdout = io.TextIOWrapper(
            io.BytesIO(), encoding="cp1252", errors="strict"
        )
        cli._ensure_utf8_stdio()
        # 不抛异常就说明 reconfigure 生效了
        sys.stdout.write("照片地图服务已启动：http://127.0.0.1:8765/\n")
        sys.stdout.flush()
    finally:
        sys.stdout = original


def test_ensure_utf8_stdio存在且可调用():
    """入口脚本（packaging/cli_entry.py）靠它兜住非 UTF-8 控制台。

    打包入口不再自己实现一份 —— 统一调 cli._ensure_utf8_stdio，
    免得两处实现漂移。这里锁住「这个函数必须还在」。
    """
    from photonmap import cli

    assert callable(cli._ensure_utf8_stdio)
