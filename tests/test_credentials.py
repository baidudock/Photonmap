# -*- coding: utf-8 -*-
"""地图密钥持久化：落 launcher.json，重启与清 localStorage 都不丢。"""

from __future__ import annotations

import http.client
import json
import re
import urllib.error
import urllib.request

import pytest

import photonmap.launcher as launcher
from photonmap.credentials import load_saved_credentials, save_credentials
from photonmap.launcher import LauncherServer

from test_helpers import _running


def _post_json(base: str, path: str, payload: dict):
    req = urllib.request.Request(
        base + path,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            return res.status, json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(body)
        except ValueError:
            data = {"raw": body}
        return exc.code, data


def _config_json(html: str) -> dict:
    m = re.search(r'<script type="application/json" id="pm-config">(.*?)</script>', html, re.S)
    assert m, "shell 里找不到 pm-config"
    return json.loads(m.group(1))


def test_save_load_roundtrip_preserves_other_config(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    folder = tmp_path / "photos"
    sub = folder / "skip"
    sub.mkdir(parents=True)
    cfg = tmp_path / "photonmap" / "launcher.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({
        "folders": [str(folder)],
        "exclude_dirs": [str(sub)],
        "custom": 7,
    }), encoding="utf-8")

    saved = save_credentials({
        "ak": "  test-baidu-ak  ",
        "amap_js_key": "test-amap-key",
        "amap_js_code": "test-amap-code",
    })
    assert saved["ak"] == "test-baidu-ak"
    assert load_saved_credentials() == {
        "ak": "test-baidu-ak",
        "amap_js_key": "test-amap-key",
        "amap_js_code": "test-amap-code",
    }
    raw = json.loads(cfg.read_text(encoding="utf-8"))
    assert raw["folders"] == [str(folder)]
    assert raw["exclude_dirs"] == [str(sub)]
    assert raw["custom"] == 7

    # 部分更新只清指定的项，其它项不动
    save_credentials({"amap_js_code": ""})
    assert load_saved_credentials() == {
        "ak": "test-baidu-ak",
        "amap_js_key": "test-amap-key",
    }

    # 旧的「保存照片目录」也不能把 credentials 抹掉
    launcher._save_folders([folder], [sub])
    assert load_saved_credentials()["ak"] == "test-baidu-ak"


def test_launcher_server_loads_saved_credentials_and_survives_restart(
    photo_dir, tmp_path, monkeypatch
):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    save_credentials({
        "ak": "saved-baidu-ak",
        "amap_js_key": "saved-amap-key",
        "amap_js_code": "saved-amap-code",
    })

    for work_name in ("work1", "work2"):
        srv = LauncherServer(photo_dir, port=0, workdir=tmp_path / work_name, poll_seconds=0.5)
        srv.start()
        try:
            opts = srv.server.engine_options
            assert opts["ak"] == "saved-baidu-ak"
            assert opts["amap_js_key"] == "saved-amap-key"
            assert opts["amap_js_code"] == "saved-amap-code"
            cfg = _config_json(srv.server.shell.decode("utf-8"))
            assert cfg["keys"]["baidu"] == "saved-baidu-ak"
            assert cfg["keys"]["amap_js_key"] == "saved-amap-key"
            assert cfg["keys"]["amap_js_code"] == "saved-amap-code"
            by_id = {e["id"]: e for e in cfg["engines"]}
            assert by_id["baidu"]["available"] is True
            assert by_id["amap-js"]["available"] is True
        finally:
            srv.stop()


def test_credentials_api_persists_updates_shell_and_keeps_folders(
    photo_dir, tmp_path, monkeypatch
):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    folder = tmp_path / "keep-dir"
    folder.mkdir()
    cfg_path = tmp_path / "photonmap" / "launcher.json"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text(json.dumps({"folders": [str(folder)], "custom": "keep"}), encoding="utf-8")

    with _running(photo_dir, tmp_path, baidu_ak="") as (server, base):
        status, body = _post_json(base, "/api/credentials", {
            "session": server.session,
            "credentials": {
                "ak": "api-baidu-ak",
                "amap_js_key": "api-amap-key",
                "amap_js_code": "api-amap-code",
            },
        })
        assert status == 200 and body["ok"] is True
        assert "api-baidu-ak" not in json.dumps(body), "响应里不该回传密钥原文"

        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert raw["folders"] == [str(folder)]
        assert raw["custom"] == "keep"
        assert raw["credentials"]["ak"] == "api-baidu-ak"

        with urllib.request.urlopen(base + "/", timeout=10) as res:
            shell_html = res.read().decode("utf-8")
        cfg = _config_json(shell_html)
        assert cfg["keys"]["baidu"] == "api-baidu-ak"
        assert {e["id"]: e for e in cfg["engines"]}["baidu"]["available"] is True

        # 不带 query 直接请求地图页也带上新保存的密钥
        with urllib.request.urlopen(base + "/map/baidu", timeout=10) as res:
            baidu_html = res.read().decode("utf-8")
        assert "api-baidu-ak" in baidu_html


def test_credentials_api_rejects_bad_requests_and_keeps_connection_usable(
    photo_dir, tmp_path, monkeypatch
):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    with _running(photo_dir, tmp_path) as (server, base):
        cfg_path = tmp_path / "photonmap" / "launcher.json"
        before = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else None

        status, _ = _post_json(base, "/api/credentials", {
            "session": "wrong-session",
            "credentials": {"ak": "should-not-save"},
        })
        assert status == 409

        status, _ = _post_json(base, "/api/credentials", {
            "session": server.session, "credentials": {},
        })
        assert status == 400
        status, _ = _post_json(base, "/api/credentials", {
            "session": server.session, "credentials": {"ak": 123},
        })
        assert status == 400
        assert load_saved_credentials() == {}
        after = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else None
        assert after == before

        # 409 提前返回前已读掉请求体：同一 HTTP/1.1 连接上的下一个请求仍然正常
        port = server.server_address[1]
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            body = json.dumps({
                "session": "bad", "credentials": {"ak": "x" * 4000}
            }).encode("utf-8")
            conn.request("POST", "/api/credentials", body=body,
                         headers={"Content-Type": "application/json"})
            res = conn.getresponse()
            res.read()
            assert res.status == 409
            conn.request("GET", "/api/loading")
            res2 = conn.getresponse()
            res2.read()
            assert res2.status == 200
        finally:
            conn.close()

        req = urllib.request.Request(
            base + "/api/credentials", data=b"ak=plain",
            method="POST", headers={"Content-Type": "text/plain"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req, timeout=10)
        assert exc_info.value.code == 415
