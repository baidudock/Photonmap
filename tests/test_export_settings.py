"""导出文件位置与桌面导出落盘（/api/export/* 与 export_settings 模块）。

重点验：
1. 导出目录持久化在 launcher.json，保留 folders / credentials 等其它配置
2. 默认用系统「下载」目录；清成空串恢复默认；ask_each_time 缺省不改动
3. 文件名清洗防目录穿越，只放行 .kml / .geojson / .json
4. 同名排他创建不覆盖旧文件（自动 -2 序号）
5. session 校验、中文错误走 JSON（不触发状态行编码异常）
6. 「打开所在文件夹」只允许当前导出目录内的文件，越界拒绝且不弹窗
"""

from __future__ import annotations

import json
import subprocess
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from photonmap import export_settings
from photonmap.credentials import config_path
from photonmap.live import build_server

TILES = []


def _serve(photo_dir, tmp_path):
    server = build_server(photo_dir, TILES, workdir=tmp_path / "work", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _stop(server, thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def _http(base: str, path: str, payload: dict | None = None):
    """带超时与连接层重试的请求；返回 (status, dict_or_None, raw_bytes)。"""
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"} if body is not None else {}
    last_exc = None
    for attempt in range(3):
        req = urllib.request.Request(base + path, data=body, method="POST" if body is not None else "GET", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as res:
                raw = res.read()
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                except ValueError:
                    parsed = None
                return res.status, parsed, raw
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except ValueError:
                parsed = None
            return exc.code, parsed, raw
        except OSError as exc:
            last_exc = exc
    raise AssertionError(f"连接失败重试 3 次仍不成功：{last_exc}")


def _session(base: str) -> str:
    status, data, _ = _http(base, "/api/photos")
    assert status == 200 and data
    return data["session"]


# ---------------------------------------------------------------- 纯函数 / 配置


def test_default_prefs_use_system_download_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "la"))
    prefs = export_settings.load_export_prefs()
    assert prefs["configured_dir"] == ""
    assert prefs["ask_each_time"] is False
    assert Path(prefs["export_dir"]) == export_settings.default_download_dir()


def test_save_prefs_preserves_other_launcher_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "la"))
    cfg = config_path()
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps({
        "folders": ["D:\\Photos"], "exclude_dirs": ["thumbs"],
        "credentials": {"ak": "TESTKEY_PRESERVE"},
    }, ensure_ascii=False), encoding="utf-8")

    target = tmp_path / "我的导出" / "地图"
    saved = export_settings.save_export_prefs(export_dir=str(target), ask_each_time=True)
    assert saved["configured_dir"] == str(target.resolve())
    assert Path(saved["export_dir"]).is_dir()
    assert saved["ask_each_time"] is True

    # 只改开关不传目录：目录不动
    saved2 = export_settings.save_export_prefs(ask_each_time=False)
    assert saved2["configured_dir"] == str(target.resolve())
    assert saved2["ask_each_time"] is False

    raw = json.loads(cfg.read_text(encoding="utf-8"))
    assert raw["folders"] == ["D:\\Photos"]
    assert raw["exclude_dirs"] == ["thumbs"]
    assert raw["credentials"] == {"ak": "TESTKEY_PRESERVE"}

    # 清成空串：恢复默认下载目录
    saved3 = export_settings.save_export_prefs(export_dir="")
    assert saved3["configured_dir"] == ""
    assert Path(saved3["export_dir"]) == export_settings.default_download_dir()


def test_clean_export_filename_blocks_traversal_and_extensions():
    assert export_settings.clean_export_filename("../../evil.kml") == "evil.kml"
    assert export_settings.clean_export_filename("C:\\photos\\西湖 景点.kml") == "西湖 景点.kml"
    assert export_settings.clean_export_filename('a:b*c?".geojson') == "abc.geojson"
    for bad in ("evil.exe", "evil.kml.exe", "run.py", "x.bat", "", None):
        with pytest.raises(ValueError):
            export_settings.clean_export_filename(bad)


def test_write_export_file_never_overwrites(tmp_path):
    target = tmp_path / "out"
    first = export_settings.write_export_file("西湖.kml", "<kml>第一份</kml>", target_dir=target)
    second = export_settings.write_export_file("西湖.kml", "<kml>第二份</kml>", target_dir=target)
    assert first.name == "西湖.kml"
    assert second.name == "西湖-2.kml"
    assert first.read_text(encoding="utf-8") == "<kml>第一份</kml>"
    assert second.read_text(encoding="utf-8") == "<kml>第二份</kml>"


# ---------------------------------------------------------------- HTTP 接口


def test_export_api_end_to_end(photo_dir, tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "la"))
    out_dir = tmp_path / "export_dir_a"
    server, thread = _serve(photo_dir, tmp_path)
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        session = _session(base)

        # 初始设置读取
        status, prefs, _ = _http(base, "/api/export/settings")
        assert status == 200 and prefs["ok"] is True
        assert prefs["desktop"] is False
        assert prefs["ask_each_time"] is False

        # 错 session 一律 409
        st, _, _ = _http(base, "/api/export/settings", {"session": "wrong", "export_dir": str(out_dir)})
        assert st == 409
        st, _, _ = _http(base, "/api/export/save", {"session": "wrong", "filename": "a.kml", "content": "x"})
        assert st == 409

        # 保存自定义目录 + 每次询问
        st, prefs, _ = _http(base, "/api/export/settings", {
            "session": session, "export_dir": str(out_dir), "ask_each_time": True,
        })
        assert st == 200 and prefs["configured_dir"] == str(out_dir.resolve())
        assert prefs["ask_each_time"] is True

        # 保存 KML（带目录穿越的文件名被收敛到导出目录内）
        kml_text = '<?xml version="1.0" encoding="UTF-8"?><kml><Document><Placemark><name>p1</name></Placemark></Document></kml>'
        st, saved, _ = _http(base, "/api/export/save", {
            "session": session, "filename": "../视野.kml", "content": kml_text,
        })
        assert st == 200 and saved["ok"] is True
        p1 = Path(saved["path"])
        assert p1.parent == out_dir.resolve() and p1.name == "视野.kml"
        assert p1.read_text(encoding="utf-8") == kml_text
        assert not (tmp_path / "视野.kml").exists()

        # 同名再导一份：自动 -2 不覆盖
        st, saved2, _ = _http(base, "/api/export/save", {
            "session": session, "filename": "视野.kml", "content": kml_text,
        })
        assert st == 200
        assert Path(saved2["path"]).name == "视野-2.kml"
        assert Path(saved2["path"]).is_file()

        # 危险后缀拒绝且返回中文 JSON 错误（非 HTML 状态行异常）
        st, err, raw = _http(base, "/api/export/save", {
            "session": session, "filename": "evil.exe", "content": "MZ",
        })
        assert st == 400 and err and err["ok"] is False
        assert "导出保存失败" in err["error"]
        assert raw and isinstance(err["error"], str) and len(err["error"]) > 4

        # 导出目录指到已有普通文件：400 中文 JSON
        st, err, _ = _http(base, "/api/export/settings", {
            "session": session, "export_dir": str(p1),
        })
        assert st == 400 and err and "导出位置保存失败" in err["error"]

        # reveal：目录内合法文件允许，目录外文件拒绝且不调用 Popen
        popen_calls = []
        monkeypatch.setattr(subprocess, "Popen", lambda args, **kw: popen_calls.append(args))
        st, rv, _ = _http(base, "/api/export/reveal", {"session": session, "path": str(p1)})
        assert st == 200 and rv["ok"] is True
        assert len(popen_calls) == 1 and len(popen_calls[0]) >= 1

        outside = tmp_path / "outside.kml"
        outside.write_text("<kml/>", encoding="utf-8")
        st, rv_err, _ = _http(base, "/api/export/reveal", {"session": session, "path": str(outside)})
        assert st == 400 and rv_err and "打开所在文件夹失败" in rv_err["error"]
        assert len(popen_calls) == 1

        # 清掉自定义目录恢复默认，不影响其它配置
        st, prefs, _ = _http(base, "/api/export/settings", {"session": session, "export_dir": ""})
        assert st == 200 and prefs["configured_dir"] == ""
        assert prefs["ask_each_time"] is True  # 未传 ask_each_time 保持原值
    finally:
        _stop(server, thread)
