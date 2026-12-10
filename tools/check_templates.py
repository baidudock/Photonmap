# -*- coding: utf-8 -*-
"""离线校验 Jinja2 模板：真的渲染一遍，而不是只 parse。

为什么不用 `Environment().parse()`：它只认标签拼写错误，
`{% if %}` 忘了 `{% endif %}` 这类块不配对照样通过 —— 而那正是改模板时
最常犯的错。只有真正渲染才会暴露。

另外还会核对「源码模板」与「打包副本模板」是否一致：
PyInstaller 的 onedir 产物把模板复制进 `dist/PhotonMap/_internal/`，
改了源码却不重建，用户跑 exe 看到的还是旧页面（这次「地点移出设置面板」
就踩过）。**CI 上没有 dist/ 会自动跳过这一步**，本地构建后才检查。

用法：
    python tools/check_templates.py
    python tools/check_templates.py --dist-dir <另一个副本的 templates 目录>
    python tools/check_templates.py --no-dist-check
退出码非 0 表示模板坏了，或打包副本与源码不一致。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TEMPLATE_SOURCE = ROOT / "photonmap" / "templates"
# PyInstaller onedir 里模板的落点（见 packaging/photonmap.spec 的 datas）
DEFAULT_DIST_TEMPLATES = ROOT / "dist" / "PhotonMap" / "_internal" / "photonmap" / "templates"

# spec 明确把 .md 排除在包外；其余是编辑器 / Python 可能留下的垃圾
_IGNORE_SUFFIXES = (".md",)
_IGNORE_PARTS = frozenset({"__pycache__", ".DS_Store", "Thumbs.db"})

from jinja2 import TemplateError  # noqa: E402

from photonmap.api.common import (  # noqa: E402
    AMAP_TILES,
    ENGINES,
    GOOGLE_TILES,
)
from photonmap.library import ASSET_PREFIX  # noqa: E402
from photonmap.live import make_env  # noqa: E402

# 渲染每个模板要用的假上下文。
# 故意给空列表 / 空字典：模板里的循环与条件分支都要真的走到，
# 否则某些分支里的语法错误仍然抓不到。
FAKE_OPTIONS = {
    "live": True,
    "api_key": "TESTKEY",
    "ak": "TESTAK",
    "amap_js_key": "TESTAMAPKEY",
    "amap_js_code": "TESTAMAPCODE",
    "coord_system": "wgs84",
    "coord_label": "WGS-84",
    "pending": [],
}

FAKE_PHOTOS = [
    {
        "key": "k0",
        "name": "p0.jpg",
        "title": "p0.jpg",
        "lat": 30.0,
        "lon": 120.0,
        "wgs_lat": 30.0,
        "wgs_lon": 120.0,
        "thumb": "/files/thumbs/k0.jpg",
        "marker": "/files/markers/k0.jpg",
        "full": "/files/full/k0",
        "kind": "photo",
        "status": "located",
        "source": "exif",
        "taken_at": "2024-05-01 10:00:00",
        "folder": "旅行/2024",
        "size": 1024,
        "altitude": None,
        "livp": False,
        "livp_media": "",
        "original": "api/original/k0",
        "media": "/api/transcode/k0",
    }
]

FAKE_PENDING = [
    {
        "key": "k1",
        "name": "p1.jpg",
        "title": "p1.jpg",
        "candidate": {"lat": 30.1, "lon": 120.1},
        "thumb": "/files/thumbs/k1.jpg",
        "marker": "/files/markers/k1.jpg",
        "kind": "photo",
        "taken_at": "2024-05-01 11:00:00",
        "folder": "",
    }
]


def _base_context() -> dict:
    """所有模板都要的公共变量。"""
    return {
        "photos": FAKE_PHOTOS,
        "pending": FAKE_PENDING,
        "version": 1,
        "options": dict(FAKE_OPTIONS),
        "asset_prefix": ASSET_PREFIX,
        "poll_ms": 2000,
        "coord_label": "WGS-84",
        "coord_system": "wgs84",
        "session": "TESTSESSION",
        "keys": {"google": "", "baidu": "", "amap": "", "amap_js": "", "amap_js_code": ""},
        "ai_available": False,
        "engines": [
            {
                "id": "leaflet",
                "name": "Leaflet",
                "available": True,
                "reason": "",
                "option": [],
            }
        ],
        "tiles": [],
        "amap_tiles": AMAP_TILES,
        "google_tiles": GOOGLE_TILES,
    }


def render_all() -> list[str]:
    """渲染每一个模板，返回错误信息列表（空列表 = 全过）。"""
    env = make_env()
    problems: list[str] = []

    # 壳页面
    try:
        env.get_template("shell.html").render(**_base_context())
    except TemplateError as err:
        problems.append(f"shell.html: {err}")

    # 四个地图引擎页面
    for engine, spec in ENGINES.items():
        template_name = spec.get("template")
        if not template_name:
            continue
        ctx = _base_context()
        # 各引擎页的 options 字段不一样，逐个补齐
        ctx["options"] = dict(FAKE_OPTIONS)
        try:
            env.get_template(template_name).render(**ctx)
        except TemplateError as err:
            problems.append(f"{template_name}（引擎 {engine}）: {err}")

    return problems


def _template_files(root: Path) -> dict[str, Path]:
    """收集目录下要参与比对的文件：相对路径 -> 绝对路径。

    按相对路径（POSIX 风格）做键，Windows 与 CI 上结果一致；
    文档、缓存目录这些本来就不进包的东西一律跳过。
    """
    out: dict[str, Path] = {}
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(root).parts
        rel = "/".join(rel_parts)
        if rel.lower().endswith(_IGNORE_SUFFIXES):
            continue
        if any(part in _IGNORE_PARTS or part.endswith(".pyc") for part in rel_parts):
            continue
        out[rel] = path
    return out


def _short_label(path: Path) -> str:
    """报错里显示相对仓库根目录的路径，绝对路径只在仓库外才用。"""
    try:
        return path.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


def check_dist_templates(
    dist_dir: Path, source_dir: Path | None = None,
) -> list[str]:
    """比对打包副本与源码模板，返回问题描述列表（空列表 = 一致）。

    只做「字节是否一致」这一件事，不重复判断模板内容对不对 ——
    内容正确性由真实渲染与 tests/test_shell_html.py 的 DOM 断言负责。
    只要副本与源码一致，源码对了副本就对了。
    """
    source = source_dir or TEMPLATE_SOURCE
    if not source.is_dir():
        return [f"源码模板目录不存在：{source}"]
    if not dist_dir.is_dir():
        return [f"打包副本模板目录不存在：{dist_dir}"]

    src = _template_files(source)
    dst = _template_files(dist_dir)
    problems: list[str] = []

    for rel in sorted(src.keys() - dst.keys()):
        problems.append(f"{rel}: 副本缺少该文件")
    for rel in sorted(dst.keys() - src.keys()):
        problems.append(f"{rel}: 副本多出该文件（源码里没有，可能是旧产物残留）")
    for rel in sorted(src.keys() & dst.keys()):
        a = src[rel].read_bytes()
        b = dst[rel].read_bytes()
        if a != b:
            problems.append(f"{rel}: 内容不一致（源码 {len(a)} B / 副本 {len(b)} B）")
    return problems


# --------------------------------------------------------------------------
# 与 Git HEAD 比对 —— 抓「产物里混进了未提交的工作区版本」
# --------------------------------------------------------------------------
#
# 2026-12-09 踩过：另一个会话为了验证自己的新测试，在 shell.js 里**故意
# 注入了一个 bug**（注释写着「BUG 模拟」）。这边在它提交之前打了包，
# 产物里就是那份带 bug 的版本。随后对方提交并撤销了 bug，工作区又变干净 ——
# 于是 `check_dist_templates`（比的是工作区）说「一致」，而产物其实有问题。
#
# 光比工作区不够：**产物必须与「已提交的状态」一致**，因为发布出去的包
# 对应的是某个 tag，而不是某一刻的工作区快照。
#
# 比对方式：从 git 取出 HEAD 里每个模板文件的 blob，逐一比对。
# 工作区里未提交但已修改的文件会让这里报「产物与 HEAD 不一致」——
# 这正是要报的：**你打的是没提交的东西**。

_GIT_TIMEOUT = 30

# 哪些后缀按「文本」处理 —— 比对时忽略行尾差异。
#
# 为什么需要：.gitattributes 把 *.js/*.html/*.css 等固定成 eol=lf，
# 而 PyInstaller 是从**工作区**复制模板的。Windows 上
# core.autocrlf=true 会让工作区的行尾变成 CRLF，于是：
#   git 里（HEAD）的文件是 LF
#   打包副本里的文件是 CRLF
# 逐字节比必然报「不一致」，但内容其实一模一样。
# tools/smoke_install.ps1 的模板比对早就有同样的归一化处理。
#
# 二进制文件（png/ico/woff…）不能这么做 —— 它们的字节必须是精确的。
_TEXT_SUFFIXES = frozenset({
    ".js", ".mjs", ".css", ".html", ".json", ".md", ".txt",
    ".py", ".xml", ".svg", ".map",
})


def _same_bytes(a: bytes, b: bytes, rel: str) -> bool:
    """判断两个文件内容是否一致（文本忽略行尾，二进制严格比）。"""
    if a == b:
        return True
    if Path(rel).suffix.lower() in _TEXT_SUFFIXES:
        return a.replace(b"\r\n", b"\n") == b.replace(b"\r\n", b"\n")
    return False


def _git(*args: str, repo_root: Path | None = None) -> str:
    """跑一条 git 命令，返回 stdout（文本，失败时抛异常）。"""
    return _git_bytes(*args, repo_root=repo_root).decode("utf-8", errors="replace")


def _git_bytes(*args: str, repo_root: Path | None = None) -> bytes:
    """跑一条 git 命令，返回 stdout 的**原始字节**。

    取文件内容必须走字节通道 —— 走文本通道会经过编码转换，
    二进制文件（png/woff）会被弄坏，比对就失去意义了。
    """
    import subprocess

    proc = subprocess.run(
        ["git", *args],
        cwd=repo_root or ROOT, capture_output=True,
        timeout=_GIT_TIMEOUT,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} 失败（{proc.returncode}）："
            f"{proc.stderr.decode('utf-8', errors='replace').strip()}"
        )
    return proc.stdout


def _head_template_blobs(
    ref: str = "HEAD", repo_root: Path | None = None,
) -> dict[str, bytes]:
    """取 ref 里 photonmap/templates/ 下的所有文件内容。

    走 `git ls-tree -r` 拿 blob 清单，再 `git cat-file` 取内容 ——
    不 checkout、也不碰工作区，所以**不影响任何人的未提交改动**。
    """
    prefix = "photonmap/templates/"
    # ls-tree 的输出也要走字节通道：路径里可能有非 ASCII 字符，
    # 经 decode(errors="replace") 会把路径改掉，导致后面的 cat-file 取错文件。
    listing = _git_bytes(
        "ls-tree", "-r", "--full-tree", ref, "--", prefix, repo_root=repo_root,
    )
    blobs: dict[str, bytes] = {}
    for raw in listing.split(b"\n"):
        if not raw.strip():
            continue
        # 格式：<mode> <type> <object> <size>\t<path>
        meta, _, path_bytes = raw.partition(b"\t")
        parts = meta.split()
        if len(parts) < 3:
            continue
        obj = parts[2].decode("ascii")
        path = path_bytes.decode("utf-8", errors="surrogateescape")
        rel = path[len(prefix):] if path.startswith(prefix) else path
        if not rel:
            continue
        # .md 不进包（spec 里排除了），比它没意义
        if rel.lower().endswith(_IGNORE_SUFFIXES):
            continue
        if any(part in _IGNORE_PARTS or part.endswith(".pyc")
               for part in rel.split("/")):
            continue
        blobs[rel] = _git_bytes("cat-file", "blob", obj, repo_root=repo_root)
    return blobs


def check_dist_against_head(
    dist_dir: Path, ref: str = "HEAD", repo_root: Path | None = None,
) -> list[str]:
    """比对打包副本与 git ref（默认 HEAD）里的模板，返回问题列表。

    与 `check_dist_templates` 的区别：那边比的是**工作区**，
    这边比的是**已提交的状态**。工作区有未提交改动时，
    两者会给出不同结论 —— 这正是我们要抓的情况。

    `repo_root` 指定在哪个 git 仓库里查（默认本仓库）；测试用它指向
    tmp_path 下的临时仓库，不碰真实仓库。
    """
    if not dist_dir.is_dir():
        return [f"打包副本模板目录不存在：{dist_dir}"]
    try:
        head = _head_template_blobs(ref, repo_root=repo_root)
    except Exception as exc:  # git 不可用、ref 不存在等
        return [f"读不到 {ref} 里的模板（{exc}）"]
    if not head:
        return [f"{ref} 里没有 photonmap/templates/ 下的文件"]

    dst = _template_files(dist_dir)
    problems: list[str] = []

    for rel in sorted(head.keys() - dst.keys()):
        problems.append(f"{rel}: 副本缺少该文件（{ref} 里有）")
    for rel in sorted(dst.keys() - head.keys()):
        problems.append(f"{rel}: 副本多出该文件（{ref} 里没有，可能是旧产物残留）")
    for rel in sorted(head.keys() & dst.keys()):
        a = head[rel]
        b = dst[rel].read_bytes()
        if not _same_bytes(a, b, rel):
            problems.append(
                f"{rel}: 副本与 {ref} 不一致"
                f"（{ref} {len(a)} B / 副本 {len(b)} B）"
            )
    return problems


def check_wheel_against_head(
    wheel_path: Path, ref: str = "HEAD", repo_root: Path | None = None,
) -> list[str]:
    """校验 wheel 里的模板与 git ref 里的完全一致，返回问题列表。

    为什么 wheel 也要查：wheel 是 pip 安装用的产物，里面也带着
    `photonmap/templates/`。**构建时混进了未提交的改动**，装出来的就是
    旧前端 —— 这跟 exe 的情况一样，只是发生在另一条路径上。

    直接从 zip 里读，不解压到磁盘 —— 少一堆临时文件，也不怕路径穿越。

    路径前缀不固定：wheel 里是 `photonmap/templates/...`，
    绿色版 zip 里是 `PhotonMap/_internal/photonmap/templates/...`。
    所以按**后缀**匹配 `photonmap/templates/` 之后的相对路径，
    两种包都能用同一个函数校验。
    """
    import zipfile

    if not wheel_path.is_file():
        return [f"找不到 wheel：{wheel_path}"]

    try:
        head = _head_template_blobs(ref, repo_root=repo_root)
    except Exception as exc:
        return [f"读不到 {ref} 里的模板（{exc}）"]
    if not head:
        return [f"{ref} 里没有 photonmap/templates/ 下的文件"]

    problems: list[str] = []
    # 路径前缀有两种形态：
    #   wheel      —— photonmap/templates/vendor/leaflet.js
    #   绿色版 zip —— PhotonMap/_internal/photonmap/templates/vendor/leaflet.js
    # 所以按**后缀**定位：找到 "photonmap/templates/" 这一段之后的部分
    # 就是相对路径（用 rfind 取最后一次出现，避免目录名里再含同名段）。
    marker = "photonmap/templates/"
    try:
        with zipfile.ZipFile(wheel_path) as archive:
            members: dict[str, str] = {}
            for name in archive.namelist():
                idx = name.rfind(marker)
                if idx < 0:
                    continue
                rel = name[idx + len(marker):]
                if not rel or rel.endswith("/"):
                    continue
                members[rel] = name
            for rel in sorted(head.keys()):
                member = members.get(rel)
                if member is None:
                    problems.append(f"{rel}: 包里缺少该文件")
                    continue
                data = archive.read(member)
                if not _same_bytes(head[rel], data, rel):
                    problems.append(
                        f"{rel}: 包里的内容与 {ref} 不一致"
                        f"（{ref} {len(head[rel])} B / 包 {len(data)} B）"
                    )
    except (OSError, zipfile.BadZipFile) as exc:
        return [f"读不了包 {wheel_path.name}：{exc}"]
    return problems


def _resolve_wheels(paths: list[Path]) -> list[Path]:
    """把 --wheel 的参数展开成实际的 wheel 文件列表。

    允许传目录（里面找 *.whl）—— CI 里 `$(ls dist-check/*.whl)` 这种
    shell 展开在多个文件时会传成多个参数，容易出错；让脚本自己找更稳。
    """
    out: list[Path] = []
    for path in paths:
        if path.is_dir():
            found = sorted(path.glob("*.whl"))
            if not found:
                raise FileNotFoundError(f"{path} 里没有 *.whl")
            out.extend(found)
        else:
            out.append(path)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="真渲染所有 Jinja2 模板，并核对打包副本与源码是否一致"
    )
    parser.add_argument(
        "--dist-dir", type=Path, action="append", default=None,
        help="额外指定要核对的打包副本 templates 目录，可多次；"
             "不指定时自动检查 dist/PhotonMap/_internal/photonmap/templates",
    )
    parser.add_argument(
        "--no-dist-check", action="store_true",
        help="只做模板渲染，跳过源码与打包副本的一致性检查",
    )
    parser.add_argument(
        "--check-head", action="store_true",
        help="额外把打包副本与 git HEAD（已提交的状态）比对。"
             "工作区有未提交改动时，这一项才会发现问题 —— "
             "产物里混进了没提交的代码，光比工作区是查不出来的。"
             "可用 --head-ref 指定别的 ref。",
    )
    parser.add_argument(
        "--head-ref", default="HEAD",
        help="配合 --check-head 使用，要比对的 git ref（默认 HEAD）",
    )
    parser.add_argument(
        "--wheel", type=Path, action="append", default=None,
        help="校验 wheel 里的模板与 --head-ref 一致，可多次。"
             "wheel 是 pip 安装用的产物，里面也带着前端模板 —— "
             "构建时混进未提交的改动，装出来就是旧前端。"
             "也可以给一个目录（里面找 *.whl）。",
    )
    args = parser.parse_args(argv)

    problems = render_all()
    checked: list[Path] = []
    skipped: str | None = None

    if args.no_dist_check:
        skipped = "已通过 --no-dist-check 跳过"
    elif args.dist_dir:
        # 显式指定就必须真的检查：路径不存在要报错，不能静默跳过，
        # 否则用户会以为「查过了、没问题」。
        for path in args.dist_dir:
            if path.is_dir():
                checked.append(path)
            else:
                problems.append(f"指定的副本目录不存在：{path}")
    elif DEFAULT_DIST_TEMPLATES.is_dir():
        checked.append(DEFAULT_DIST_TEMPLATES)
    else:
        # CI（Ubuntu runner）没有构建过 dist，这是正常状态，不算失败。
        skipped = "未发现 dist/PhotonMap 构建副本（CI / 未打包时正常），跳过"

    for path in checked:
        for issue in check_dist_templates(path):
            problems.append(f"[副本 {_short_label(path)}] {issue}")
        if args.check_head:
            for issue in check_dist_against_head(path, args.head_ref):
                problems.append(
                    f"[副本 {_short_label(path)} vs {args.head_ref}] {issue}"
                )

    for wheel in _resolve_wheels(args.wheel or []):
        for issue in check_wheel_against_head(wheel, args.head_ref):
            problems.append(
                f"[wheel {wheel.name} vs {args.head_ref}] {issue}"
            )

    if problems:
        print("模板校验失败：", file=sys.stderr)
        for item in problems:
            print(f"  - {item}", file=sys.stderr)
        if any("副本" in item or "目录不存在" in item for item in problems):
            print(
                "\n修复：重跑 .\\build_exe.ps1 重新生成 onedir；"
                "若只想临时同步，把 photonmap/templates/ 下改动的文件"
                "复制到 dist/PhotonMap/_internal/photonmap/templates/。",
                file=sys.stderr,
            )
        if args.check_head and any(args.head_ref in item for item in problems):
            print(
                f"\n注意：产物与 {args.head_ref} 不一致 —— "
                "最可能的原因是**打包时混进了未提交的工作区改动**。"
                "并行会话在同一个仓库里改同一份代码时尤其容易发生："
                "对方还没提交，你就把那份中间状态打进了包。"
                "\n处理：确认工作区改动该由谁提交/撤销，"
                f"然后重新打包（产物必须与 {args.head_ref} 一致）。",
                file=sys.stderr,
            )
        return 1

    print("全部模板渲染正常")
    if skipped:
        print(f"模板一致性：{skipped}")
    else:
        extra = f"，并与 {args.head_ref} 一致" if args.check_head else ""
        print(f"模板一致性：{len(checked)} 个副本与源码一致{extra}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
