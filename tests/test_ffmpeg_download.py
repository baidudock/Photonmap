"""ffmpeg 按需下载：不联网也能验证校验、缓存与降级。"""

from __future__ import annotations

import hashlib
import io
import subprocess
import zipfile

import photonmap.ffmpeg_download as dl
import photonmap.ffmpeg_tools as tools


def _zip_payload() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("build/bin/ffmpeg.exe", b"fake-exe")
        archive.writestr("build/lib/avcodec-61.dll", b"fake-dll")
        # 不该被解压的东西
        archive.writestr("build/README.txt", b"doc")
    return buffer.getvalue()


class _Opener:
    def __init__(self, payload: bytes, digest: str | None = None):
        self.payload = payload
        self.digest = digest if digest is not None else hashlib.sha256(payload).hexdigest()
        self.urls: list[str] = []

    def open(self, url, timeout=None):
        self.urls.append(url)
        if url.endswith("checksums.sha256"):
            return io.BytesIO(f"{self.digest}  {dl.ASSET}\n".encode())
        return io.BytesIO(self.payload)


def test_install_verifies_and_caches(tmp_path, monkeypatch):
    monkeypatch.setattr(dl, "cache_dir", lambda: tmp_path / "cache")
    payload = _zip_payload()
    opener = _Opener(payload)

    exe = dl.ensure_installed(force=True, allow_auto=True, opener=opener)
    assert exe and (tmp_path / "cache" / "ffmpeg.exe").read_bytes() == b"fake-exe"
    assert (tmp_path / "cache" / "avcodec-61.dll").read_bytes() == b"fake-dll"
    assert not (tmp_path / "cache" / "README.txt").exists()
    assert any("checksums.sha256" in url for url in opener.urls)

    # 第二次直接用缓存，连 checksums 都不取
    again = _Opener(b"")
    assert dl.ensure_installed(opener=again) == exe
    assert again.urls == []


def test_checksum_mismatch_refuses_to_extract(tmp_path, monkeypatch):
    monkeypatch.setattr(dl, "cache_dir", lambda: tmp_path / "cache")
    opener = _Opener(_zip_payload(), digest="0" * 64)
    assert dl.ensure_installed(force=True, allow_auto=True, opener=opener) is None
    assert not (tmp_path / "cache" / "ffmpeg.exe").exists()


def test_source_environment_never_downloads(tmp_path, monkeypatch):
    monkeypatch.setattr(dl, "cache_dir", lambda: tmp_path / "cache")

    def boom(*_args, **_kwargs):
        raise AssertionError("源码环境不该联网")

    opener = type("O", (), {"open": staticmethod(boom)})()
    assert dl.ensure_installed(allow_auto=False, opener=opener) is None


def test_run_uses_downloaded_ffmpeg(monkeypatch, tmp_path):
    fake = tmp_path / "ffmpeg.exe"
    fake.write_bytes(b"x")
    calls = []

    monkeypatch.setattr(tools, "_ffmpeg_path", False)
    monkeypatch.setattr(tools, "get_ffmpeg", lambda: None)
    monkeypatch.setattr(tools.ffmpeg_download, "ensure_installed", lambda: str(fake))

    def fake_run(args, **_kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(tools.subprocess, "run", fake_run)
    assert tools._run(["-version"], tmp_path / "part.jpg") is True
    assert calls[0][0] == str(fake)
