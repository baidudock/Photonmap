# -*- coding: utf-8 -*-
"""earth_web 的 --image-base-url 自检。

回归点：填错图片前缀时，导出的 KML 结构完全合法、导入也不报错，只是所有弹窗
空白，用户根本不知道去哪儿查。所以导出时挑一张**真的会写进 KML 的缩略图**
探一下，失败给一句人话；但绝不因为网络问题让本地文件生成不了。
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.error import HTTPError, URLError
from xml.etree import ElementTree as ET

import pytest

from photonmap.cli import main
from photonmap.exif_reader import read_photo
from photonmap.exporters import earth_web
from photonmap.exporters.earth_web import (
    IMAGE_URL_TIMEOUT,
    EarthWebExporter,
    ImageUrlCheck,
    check_image_url,
)

KML_NS = "http://www.opengis.net/kml/2.2"
BASE = "https://cdn.example.com/photos/"


class FakeResponse:
    def __init__(self, status: int = 200, content_type: str = "image/jpeg"):
        self._status = status
        self.headers = {"Content-Type": content_type}

    def getcode(self):
        return self._status

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class RecordingOpener:
    """按序返回结果或抛异常，并记下每次请求的方法 / URL / 超时。"""

    def __init__(self, *results):
        self.results = list(results)
        self.calls: list[tuple[str, str, float | None]] = []

    def __call__(self, request, timeout=None):
        self.calls.append((request.get_method(), request.full_url, timeout))
        item = self.results.pop(0) if self.results else FakeResponse()
        if isinstance(item, BaseException):
            raise item
        return item


def _photos(photo_dir: Path):
    return [p for p in (read_photo(f) for f in sorted(photo_dir.glob("*.jpg"))) if p]


def _img_srcs(kml_path: Path) -> list[str]:
    root = ET.fromstring(kml_path.read_text(encoding="utf-8"))
    return [
        match.group(1)
        for node in root.iter(f"{{{KML_NS}}}description")
        for match in re.finditer(r'<img src="([^"]+)"', node.text or "")
    ]


# ------------------------------------------------------------- check_image_url
def test_ok_for_image_response():
    opener = RecordingOpener(FakeResponse(200, "image/jpeg"))
    result = check_image_url(BASE + "a.jpg", opener=opener)
    assert result.ok and result.status == 200 and result.content_type == "image/jpeg"
    assert "可达" in result.message
    assert [call[0] for call in opener.calls] == ["HEAD"]
    assert opener.calls[0][2] == IMAGE_URL_TIMEOUT


def test_content_type_charset_is_stripped():
    opener = RecordingOpener(FakeResponse(200, "image/svg+xml; charset=utf-8"))
    assert check_image_url(BASE + "a.svg", opener=opener).content_type == "image/svg+xml"


def test_404_is_reported_not_raised():
    opener = RecordingOpener(HTTPError(BASE + "a.jpg", 404, "Not Found", None, None))
    result = check_image_url(BASE + "a.jpg", opener=opener)
    assert not result.ok and result.status == 404
    assert "404" in result.message
    # 404 不是「不支持 HEAD」，不该再发一次 GET
    assert [call[0] for call in opener.calls] == ["HEAD"]


def test_html_login_page_is_rejected():
    opener = RecordingOpener(FakeResponse(200, "text/html; charset=utf-8"))
    result = check_image_url(BASE + "a.jpg", opener=opener)
    assert not result.ok and "不是图片" in result.message and "text/html" in result.message


@pytest.mark.parametrize("code", [405, 501])
def test_head_unsupported_falls_back_to_get(code):
    opener = RecordingOpener(
        HTTPError(BASE + "a.jpg", code, "nope", None, None),
        FakeResponse(200, "image/png"),
    )
    result = check_image_url(BASE + "a.jpg", opener=opener)
    assert result.ok and result.content_type == "image/png"
    assert [call[0] for call in opener.calls] == ["HEAD", "GET"]


@pytest.mark.parametrize("error", [URLError("dns broken"), TimeoutError("slow")])
def test_network_failure_never_raises(error):
    opener = RecordingOpener(error)
    result = check_image_url(BASE + "a.jpg", opener=opener)
    assert not result.ok and result.status is None
    assert "连不上或超时" in result.message


def test_timeout_can_be_overridden():
    opener = RecordingOpener(FakeResponse())
    check_image_url(BASE + "a.jpg", timeout=0.5, opener=opener)
    assert opener.calls[0][2] == 0.5


# ------------------------------------------------------------------- exporter
def test_direct_exporter_does_not_touch_network_by_default(photo_dir, tmp_path, monkeypatch):
    """库调用者不该被顺手塞一个网络请求；只有 CLI 显式开启自检。"""

    def boom(*_args, **_kwargs):
        raise AssertionError("不该发请求")

    monkeypatch.setattr(earth_web, "check_image_url", boom)
    exporter = EarthWebExporter(image_mode="url", image_base_url=BASE)
    exporter.export(_photos(photo_dir), tmp_path / "out")
    assert exporter.image_url_check is None


def test_exporter_checks_real_thumbnail_url(photo_dir, tmp_path, monkeypatch):
    """探针 URL 必须是 KML 里真的会出现的那个地址，不是随便拼一个。"""
    seen: list[str] = []

    def fake_check(url, **_kwargs):
        seen.append(url)
        return ImageUrlCheck(url, True, 200, "image/jpeg", "可达")

    monkeypatch.setattr(earth_web, "check_image_url", fake_check)
    out = tmp_path / "out"
    exporter = EarthWebExporter(image_mode="url", image_base_url=BASE, verify_image_url=True)
    kml = exporter.export(_photos(photo_dir), out)
    assert seen == [_img_srcs(kml)[0]]
    assert exporter.image_url_check is not None and exporter.image_url_check.ok


def test_exporter_warns_but_still_writes_kml(photo_dir, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(
        earth_web,
        "check_image_url",
        lambda url, **_kwargs: ImageUrlCheck(url, False, 404, "", "返回 HTTP 404"),
    )
    out = tmp_path / "out"
    exporter = EarthWebExporter(image_mode="url", image_base_url=BASE, verify_image_url=True)
    kml = exporter.export(_photos(photo_dir), out)
    assert kml.exists() and _img_srcs(kml)
    assert "自检未通过" in caplog.text


# ------------------------------------------------------------------------ CLI
def _cli_argv(photo_dir, out, *extra):
    return [
        "export",
        str(photo_dir),
        "-o",
        str(out),
        "-f",
        "earth_web",
        "--image-base-url",
        BASE,
        *extra,
    ]


def test_cli_warns_when_check_fails(photo_dir, tmp_path, monkeypatch, capsys):
    seen: list[str] = []

    def fake_check(url, **_kwargs):
        seen.append(url)
        return ImageUrlCheck(url, False, 404, "", "返回 HTTP 404，导入后弹窗会是空白")

    monkeypatch.setattr(earth_web, "check_image_url", fake_check)
    out = tmp_path / "out"
    assert main(_cli_argv(photo_dir, out)) == 0
    captured = capsys.readouterr()
    assert (out / "earth_web.kml").exists()
    assert "注意：图片地址自检未通过" in captured.out
    assert "404" in captured.out
    assert "文件已照常生成" in captured.out
    assert seen == [_img_srcs(out / "earth_web.kml")[0]]


def test_cli_reports_passing_check(photo_dir, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        earth_web,
        "check_image_url",
        lambda url, **_kwargs: ImageUrlCheck(url, True, 200, "image/jpeg", "可达（HTTP 200）"),
    )
    assert main(_cli_argv(photo_dir, tmp_path / "out")) == 0
    assert "图片地址自检通过" in capsys.readouterr().out


def test_cli_skip_flag_disables_check(photo_dir, tmp_path, monkeypatch, capsys):
    def boom(*_args, **_kwargs):
        raise AssertionError("skip 之后不该发请求")

    monkeypatch.setattr(earth_web, "check_image_url", boom)
    assert main(_cli_argv(photo_dir, tmp_path / "out", "--skip-image-url-check")) == 0
    assert "自检" not in capsys.readouterr().out


@pytest.mark.parametrize("mode", ["base64", "none"])
def test_check_not_run_for_non_url_modes(photo_dir, tmp_path, monkeypatch, caplog, mode):
    """base64 / none 没有公网地址，别去探，更不能拿 None 去拼 URL。"""

    def boom(*_args, **_kwargs):
        raise AssertionError(f"{mode} 模式不该发请求")

    monkeypatch.setattr(earth_web, "check_image_url", boom)
    out = tmp_path / "out"
    assert (
        main(
            [
                "export",
                str(photo_dir),
                "-o",
                str(out),
                "-f",
                "earth_web",
                "--image-mode",
                mode,
            ]
        )
        == 0
    )
    # 这里只有「自检未通过」，文件照常生成、退出码仍是 0；
    # 真正的导出异常现在会让退出码变 1，见 tests/test_cli.py。
    assert (out / "earth_web.kml").exists(), caplog.text
    assert "导出 earth_web 失败" not in caplog.text
