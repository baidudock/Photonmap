# -*- coding: utf-8 -*-
"""tools/verify_package.py 的单测。

这个脚本是 CI 的硬门槛：打包产物缺关键依赖就报错。
它本身也得有测试 —— 否则「校验脚本失效」和「包真的坏了」一样不会有人发现。

全部离线：不联网、不碰真实 dist/，用临时目录造假产物。

注意：读 exe 归档要用到 PyInstaller 的 archive reader，
而 pytest 那个 job 只装 `.[dev]`（没有 PyInstaller）——
所以这里在缺 PyInstaller 时**整份跳过**，而不是让 job 变红。
装 PyInstaller 的那个 job（windows-package）反而会真正跑这些用例。
"""
from __future__ import annotations

import importlib.util
import marshal
import struct
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "verify_package.py"

spec = importlib.util.spec_from_file_location("verify_package", SCRIPT)
vp = importlib.util.module_from_spec(spec)
sys.modules["verify_package"] = vp
spec.loader.exec_module(vp)

# 没有 PyInstaller 就没法读 exe 归档 —— 需要读归档的用例跳过。
# pytest job 装的是 [dev]，里面没有 PyInstaller；装了 [build,video] 的
# windows-package job 会真正跑这些用例。
# 注意：只给「确实要读归档」的用例打标记，纯逻辑用例（清单、编码）照常跑，
# 否则它们会被连带跳过，等于没测。
needs_pyinstaller = pytest.mark.skipif(
    importlib.util.find_spec("PyInstaller") is None,
    reason="没装 PyInstaller，读不了 exe 归档（pytest job 只装 [dev]）",
)

# PyInstaller 的 CArchive 格式（见 PyInstaller/archive/readers.py）：
#   cookie: magic[8] + pkg_length + toc_offset + toc_length + pyvers + pylibname[64]
#   TOC entry: entry_length + offset + length + uncompressed_length + flag + typecode + name
_COOKIE_MAGIC = b"MEI\014\013\012\013\016"
_COOKIE_FORMAT = "!8sIIII64s"
_TOC_ENTRY_FORMAT = "!IIIIBc"


def _make_carchive(entries: dict[str, bytes]) -> bytes:
    """造一个最小但**结构合法**的 CArchive。

    格式照抄 PyInstaller 的 readers.py：
      - body 放各条目的数据，TOC 记下每条的偏移与长度
      - 末尾是 cookie，magic 必须是 MEI\\014\\013\\012\\013\\016

    内嵌的 PYZ 也得合法：PYZ 的头是 magic(4) + python magic(4) + TOC 偏移(4)，
    TOC 是 marshal 序列化出来的 dict（模块名 → (类型码, 偏移, 长度)）。
    """
    # ---- 造 PYZ 内部（模块名 TOC）----
    toc_inner = marshal.dumps({m: (1, 0, 0) for m in entries.get("__modules__", [])})
    pyz_body = b"PYZ\0" + b"\x00\x00\x00\x00" + struct.pack("!i", 12) + toc_inner

    # ---- 组装 CArchive 的 body 与 TOC ----
    body = b""
    toc = b""
    name = b"PYZ.pyz"
    entry_length = struct.calcsize(_TOC_ENTRY_FORMAT) + len(name)
    toc += struct.pack(_TOC_ENTRY_FORMAT, entry_length, len(body), len(pyz_body), len(pyz_body), 0, b"z")
    toc += name
    body += pyz_body

    # ---- cookie ----
    # pkg_length 是从归档起点（_start_offset）到 cookie 末尾的总长度，
    # 少了 TOC 那段就会算偏，读取时读到垃圾。
    cookie = struct.pack(
        _COOKIE_FORMAT,
        _COOKIE_MAGIC,
        len(body) + len(toc) + struct.calcsize(_COOKIE_FORMAT),
        len(body),
        len(toc),
        313,
        b"python312".ljust(64, b"\0"),
    )
    return body + toc + cookie


def _make_dist(tmp_path: Path, modules: list[str], binaries: list[str] | None = None) -> Path:
    """造一个假的 dist 目录：exe 带指定模块，_internal 里放指定二进制。

    默认也放上 base_library.zip —— 少了它 exe 起不来，
    校验脚本会（正确地）报错。
    """
    dist = tmp_path / "dist"
    app = dist / "PhotonMap"
    app.mkdir(parents=True)
    (app / "PhotonMapCli.exe").write_bytes(_make_carchive({"__modules__": modules}))

    internal = app / "_internal"
    internal.mkdir()
    (internal / "base_library.zip").write_bytes(b"PK\x03\x04")
    for name in binaries or []:
        (internal / name).write_bytes(b"x")
    return dist


def test_缺产物时报错退出码为1(tmp_path):
    dist = tmp_path / "dist"
    assert vp.main(["--dist", str(dist)]) == 1


@needs_pyinstaller
def test_模块与二进制齐全时通过(tmp_path):
    dist = _make_dist(
        tmp_path,
        modules=list(vp.REQUIRED_MODULES),
        binaries=["Python.Runtime.dll"],
    )
    assert vp.main(["--dist", str(dist)]) == 0


@needs_pyinstaller
def test_缺模块时报错并指出缺哪个(tmp_path, capsys):
    modules = [m for m in vp.REQUIRED_MODULES if m != "piexif"]
    dist = _make_dist(tmp_path, modules=modules, binaries=["Python.Runtime.dll"])
    assert vp.main(["--dist", str(dist)]) == 1
    err = capsys.readouterr().err
    assert "piexif" in err


@needs_pyinstaller
def test_缺pythonnet运行时报错(tmp_path, capsys):
    dist = _make_dist(tmp_path, modules=list(vp.REQUIRED_MODULES), binaries=[])
    assert vp.main(["--dist", str(dist)]) == 1
    err = capsys.readouterr().err
    assert "Python.Runtime.dll" in err


@needs_pyinstaller
def test_没有ffmpeg也算通过(tmp_path, capsys):
    """ffmpeg 改成按需下载了，缺它不能再让打包校验变红。"""
    dist = _make_dist(tmp_path, modules=list(vp.REQUIRED_MODULES), binaries=["Python.Runtime.dll"])
    assert vp.main(["--dist", str(dist)]) == 0
    assert "ffmpeg" not in capsys.readouterr().err


@needs_pyinstaller
def test_不是合法归档时给出一句人话而不是traceback(tmp_path, capsys):
    """打包中断会留下半个 exe。这里不能抛 PyInstaller 的 traceback，
    CI 日志里得能一眼看懂。"""
    dist = tmp_path / "dist"
    app = dist / "PhotonMap"
    app.mkdir(parents=True)
    (app / "PhotonMapCli.exe").write_bytes(b"not a pyinstaller archive")
    (app / "_internal").mkdir()

    assert vp.main(["--dist", str(dist)]) == 1
    err = capsys.readouterr().err
    assert "读不出" in err


def test_必检模块清单包含piexif():
    """piexif 是「把定位写回照片」的依赖，漏检等于漏掉一个功能。

    它一度只在 dev extras 里，打包环境不装它，功能悄悄没了。
    """
    assert "piexif" in vp.REQUIRED_MODULES


def test_必检模块清单包含pillow_heif():
    """缺 pillow_heif 时 HEIC/LIVP 解不了，灯箱大图直接 500。"""
    assert "pillow_heif" in vp.REQUIRED_MODULES


@needs_pyinstaller
def test_缺base_library时报错(tmp_path, capsys):
    """base_library.zip 缺了，exe 会报「Failed to import encodings module」起不来。

    这个文件偶尔在打包中断/并发时漏掉，光看 exe 在不在发现不了。
    """
    dist = _make_dist(
        tmp_path,
        modules=list(vp.REQUIRED_MODULES),
        binaries=["Python.Runtime.dll"],
    )
    (dist / "PhotonMap" / "_internal" / "base_library.zip").unlink()
    assert vp.main(["--dist", str(dist)]) == 1
    err = capsys.readouterr().err
    assert "base_library.zip" in err
    assert "encodings" in err


def test_脚本强制UTF8输出_不受CI的cp1252影响():
    """GitHub Actions Windows runner 默认 cp1252，`print("模块齐备：…")`
    会抛 UnicodeEncodeError —— 逻辑明明对，却因一行提示整个挂掉。
    脚本导入时就得把 stdout/stderr 钉成 UTF-8，不能靠 CI 环境变量兜。
    """
    assert callable(vp._ensure_utf8_stdio)

    # 直接在当前进程里验证：把 stdout 临时换成 cp1252 再调一次
    import io
    import contextlib

    original = sys.stdout
    try:
        sys.stdout = io.TextIOWrapper(
            io.BytesIO(), encoding="cp1252", errors="strict"
        )
        vp._ensure_utf8_stdio()
        # 不抛异常就说明 reconfigure 生效了
        sys.stdout.write("模块齐备：中文测试\n")
        sys.stdout.flush()
    finally:
        sys.stdout = original


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
