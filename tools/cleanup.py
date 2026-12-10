"""定期清理 PhotonMap 的残留文件。

**为什么需要**：PhotonMap 会在工作目录里攒下不少东西 ——
每个照片目录一份（``%LOCALAPPDATA%\\photonmap\\<目录哈希>\\``），
里面有缩略图、标记图、地理文件副本、索引文件。照片被删了之后，
对应的缩略图不会自动消失（索引里不再引用它，但它还在磁盘上）。
几千张照片的目录能攒出几百 MB 的孤儿资源。

另外还有几处会留垃圾：
- ``*.part`` —— ffmpeg 抽帧/转码中途失败留下的半成品；
- ``geofiles.json.backup`` —— 某次迁移时留的备份；
- 照片目录已经不存在了的工作目录（整个目录都是死的）；
- 仓库里的 ``dist/`` ``build/`` 旧构建产物。

**安全第一**：
- 默认只**报告**不删（``--dry-run`` 是默认行为，要真删得显式加 ``--apply``）；
- 删文件走**回收站**（``send2trash``），不是真删 —— 误判了还能捞回来；
- 绝不碰照片原目录里的任何东西，只清工作目录与构建产物；
- 每个动作都打出来，让人知道删了什么。

用法：
    python tools/cleanup.py                  # 只报告
    python tools/cleanup.py --apply          # 真清（进回收站）
    python tools/cleanup.py --apply --workdir-only   # 只清工作目录，不碰仓库
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

# Windows 保留设备名：CON、PRN 之类的名字建不出文件
_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {
    f"{prefix}{index}" for prefix in ("COM", "LPT") for index in range(1, 10)
}

# 派生资源的后缀（缩略图、标记图）
_DERIVED_DIRS = ("thumbs", "markers")

# 半成品文件的特征：抽帧/转码中途失败留下的
_PART_PATTERNS = (".part.",)


@dataclass
class Finding:
    """一条待清理的记录。"""

    path: Path
    reason: str
    size: int = 0
    kind: str = "file"

    def describe(self) -> str:
        size = f"{self.size / 1024:.0f} KB" if self.size else "-"
        return f"[{self.kind}] {self.path}  ({self.reason}, {size})"


@dataclass
class Report:
    """清理报告。"""

    findings: list[Finding] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    @property
    def total_size(self) -> int:
        return sum(item.size for item in self.findings)

    def add(self, path: Path, reason: str, kind: str = "file") -> None:
        size = 0
        try:
            if path.is_dir():
                size = sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
            elif path.exists():
                size = path.stat().st_size
        except OSError:
            size = 0
        self.findings.append(Finding(path=path, reason=reason, size=size, kind=kind))

    def describe(self) -> str:
        if not self.findings:
            return "没发现要清理的东西。"
        lines = [f"发现 {len(self.findings)} 项可清理，共 {self.total_size / 1024 / 1024:.1f} MB："]
        lines.extend("  " + item.describe() for item in self.findings)
        return "\n".join(lines)


# ------------------------------------------------------------------ 工具


def _send_to_trash_win(path: Path) -> bool:
    """用 Windows 原生的 SHFileOperationW 把文件/目录送进回收站。

    FOF_ALLOWUNDO 是关键 —— 没有它就是真删。
    返回 False 表示送不进去（调用方要**拒绝删除**，不能退回真删）。
    """
    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR),
            ("fFlags", ctypes.c_uint16),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    FO_DELETE = 0x0003
    FOF_ALLOWUNDO = 0x0040
    FOF_NOCONFIRMATION = 0x0010
    FOF_SILENT = 0x0004
    FOF_NOERRORUI = 0x0400

    op = SHFILEOPSTRUCTW()
    op.wFunc = FO_DELETE
    op.pFrom = str(path) + "\0\0"   # 双 NUL 结尾 —— SHFileOperation 的要求
    op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI
    shell32 = ctypes.windll.shell32
    shell32.SHFileOperationW.restype = ctypes.c_int
    result = shell32.SHFileOperationW(ctypes.byref(op))
    return result == 0 and not op.fAnyOperationsAborted


def _send_to_trash(path: Path) -> bool:
    """把文件/目录送进回收站。

    **送不进去就返回 False** —— 调用方必须拒绝删除，绝不能退回真删。
    文档与行为不一致是安全红线：用户看到「进回收站」就以为还能捞回来。
    """
    if os.name == "nt":
        try:
            return _send_to_trash_win(path)
        except Exception as exc:  # noqa: BLE001 —— 回收站不可用时不该崩
            print(f"  送回收站失败（{exc}）：{path}", file=sys.stderr)
            return False
    try:
        import send2trash
    except ImportError:
        print("  没有 send2trash，无法送回收站", file=sys.stderr)
        return False
    try:
        send2trash.send2trash(str(path))
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"  送回收站失败（{exc}）：{path}", file=sys.stderr)
        return False


def _read_index(workdir: Path) -> dict:
    """读工作目录的索引；读不到就当空的（保守起见不清理派生资源）。"""
    index_file = workdir / "index.json"
    try:
        raw = index_file.read_bytes()
        return json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return {}


def _referenced_names(index: dict) -> set[str]:
    """索引里还在用哪些派生资源的名字（不含扩展名）。"""
    names: set[str] = set()
    entries = index.get("entries")
    if isinstance(entries, dict):
        for value in entries.values():
            if isinstance(value, dict):
                name = value.get("name")
                if isinstance(name, str) and name:
                    names.add(name)
    return names


def _roots_alive(index: dict) -> bool:
    """索引里记的照片目录还在不在。"""
    roots = index.get("roots")
    if not isinstance(roots, list) or not roots:
        return True
    for item in roots:
        try:
            if not Path(str(item)).exists():
                return False
        except OSError:
            return False
    return True


def _dir_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


# ------------------------------------------------------------------ 各项检查


def scan_workdir(workdir: Path, report: Report, stale_days: int) -> None:
    """扫一个工作目录：孤儿派生资源、半成品、备份文件。"""
    if not workdir.is_dir():
        return

    index = _read_index(workdir)
    referenced = _referenced_names(index)
    index_ok = bool(index)

    # 1. 孤儿派生资源：索引里不再引用，但文件还在
    files_dir = workdir / "files"
    for sub in _DERIVED_DIRS:
        folder = files_dir / sub
        if not folder.is_dir():
            continue
        for item in folder.iterdir():
            if not item.is_file():
                continue
            stem = item.stem
            if stem in referenced:
                continue
            # 索引读不出来时不能断定它是孤儿 —— 保守起见跳过
            if not index_ok:
                report.skipped.append(str(item))
                continue
            report.add(item, f"索引里已不再引用（{sub}）")

    # 2. 半成品：*.part.* 之类的临时文件
    for item in files_dir.rglob("*"):
        if item.is_file() and any(p in item.name for p in _PART_PATTERNS):
            report.add(item, "中途失败留下的半成品文件")

    # 3. 备份文件
    for item in workdir.glob("*.backup"):
        report.add(item, "备份文件")

    # 4. 整个工作目录已经死了（照片目录不存在了）
    if not _roots_alive(index):
        age_days = (time.time() - _dir_mtime(workdir)) / 86400
        if age_days >= stale_days:
            report.add(workdir, f"照片目录已不存在，且 {age_days:.0f} 天没动过", kind="dir")
        else:
            report.skipped.append(
                f"{workdir}（照片目录已不存在，但才 {age_days:.0f} 天，"
                f"不到 {stale_days} 天，先留着）"
            )


def current_version(root: Path) -> tuple:
    """读 pyproject.toml 里的版本号，返回可比较的元组。

    读不到就返回空元组 —— **宁可不清发布资产**，也不猜。
    """
    try:
        text = (root / "pyproject.toml").read_bytes().decode("utf-8")
    except OSError:
        return ()
    match = re.search(r'^\s*version\s*=\s*"([^"]+)"', text, re.M)
    if not match:
        return ()
    parts = []
    for chunk in match.group(1).split("."):
        try:
            parts.append(int(chunk))
        except ValueError:
            parts.append(0)
    return tuple(parts)


def _asset_version(name: str) -> tuple:
    """从文件名里抠出版本号：PhotonMap-0.2.10-win32-x64-portable.zip → (0,2,10)。"""
    match = re.search(r"(\d+(?:\.\d+)*)", name)
    if not match:
        return ()
    parts = []
    for chunk in match.group(1).split("."):
        try:
            parts.append(int(chunk))
        except ValueError:
            parts.append(0)
    return tuple(parts)


def scan_workspace(root: Path, report: Report) -> None:
    """扫仓库里可清理的东西：构建产物、旧包。

    **当前版本的发布资产不能删** —— 它是 ``release_sync.py`` 上传用的输入。
    只删版本号比当前版本**小**的。
    """
    current = current_version(root)
    dist = root / "dist"
    if dist.is_dir():
        for item in dist.iterdir():
            if item.is_file() and item.suffix in (".zip", ".exe"):
                if not current:
                    report.skipped.append(
                        f"{item.name}（读不到当前版本号，不敢确定它是不是旧包）"
                    )
                    continue
                version = _asset_version(item.name)
                if not version:
                    report.skipped.append(f"{item.name}（名字里看不出版本号）")
                    continue
                if version >= current:
                    # 当前版本（或更高）：发版要用，留着
                    report.skipped.append(f"{item.name}（当前版本 {current} 的发布资产）")
                    continue
                label = "安装包" if item.suffix == ".exe" else "绿色版压缩包"
                report.add(item, f"旧版本的{label}")
            elif item.is_dir() and item.name.startswith("PhotonMap-"):
                report.add(item, "旧的构建输出目录", kind="dir")
    build = root / "build"
    if build.is_dir():
        report.add(build, "PyInstaller 的中间产物目录", kind="dir")


def scan_tmp(root: Path, report: Report, older_than_hours: float) -> None:
    """扫仓库里的 tmp/：e2e 遗留的临时目录与散落文件。"""
    tmp = root / "tmp"
    if not tmp.is_dir():
        return
    cutoff = time.time() - older_than_hours * 3600
    for item in tmp.iterdir():
        try:
            mtime = item.stat().st_mtime
        except OSError:
            continue
        if mtime > cutoff:
            continue
        if item.name.startswith("pm-") or item.name.startswith("pm_"):
            report.add(item, "e2e 遗留的临时目录", kind="dir")
        elif item.suffix in (".log", ".txt"):
            report.add(item, "临时日志")


# ------------------------------------------------------------------ 主流程


def default_workdir_root() -> Path:
    """工作目录的根：%LOCALAPPDATA%\\photonmap（Linux/macOS 用 ~/.cache/photonmap）。"""
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "photonmap"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="清理 PhotonMap 的残留文件（默认只报告，不删）",
    )
    parser.add_argument(
        "--apply", action="store_true",
        help="真清（文件进回收站）。不给这个就只报告。",
    )
    parser.add_argument(
        "--workdir-root", type=Path, default=None,
        help=f"工作目录的根，默认 {default_workdir_root()}",
    )
    parser.add_argument(
        "--workspace", type=Path, default=Path(__file__).resolve().parent.parent,
        help="仓库根目录（用来扫 dist/build/tmp），默认取脚本所在仓库",
    )
    parser.add_argument(
        "--workdir-only", action="store_true",
        help="只清工作目录，不碰仓库里的 dist/build/tmp",
    )
    parser.add_argument(
        "--stale-days", type=int, default=30,
        help="照片目录已不存在的工作目录，闲置多少天后清掉（默认 30 天）",
    )
    parser.add_argument(
        "--tmp-hours", type=float, default=24.0,
        help="tmp/ 里超过多少小时的临时目录算残留（默认 24 小时）",
    )
    args = parser.parse_args(argv)

    root = args.workdir_root or default_workdir_root()
    workspace = args.workspace

    report = Report()

    # 工作目录：每个照片目录一份
    if root.is_dir():
        for item in sorted(root.iterdir()):
            if not item.is_dir():
                continue
            if item.name.startswith("_"):
                # _rescue-* 之类的备份目录：单独处理
                if (time.time() - _dir_mtime(item)) / 86400 >= args.stale_days:
                    report.add(item, "历史遗留的备份目录", kind="dir")
                else:
                    report.skipped.append(str(item))
                continue
            scan_workdir(item, report, args.stale_days)
    else:
        print(f"工作目录根不存在（跳过）：{root}")

    if not args.workdir_only:
        scan_workspace(workspace, report)
        scan_tmp(workspace, report, args.tmp_hours)

    print(report.describe())
    if report.skipped:
        print(f"\n另有 {len(report.skipped)} 项出于安全考虑跳过了（索引读不出来 / 还不算旧）：")
        for item in report.skipped[:10]:
            print("  " + item)
        if len(report.skipped) > 10:
            print(f"  …还有 {len(report.skipped) - 10} 项")

    if not args.apply:
        print("\n（这是预览。要真清就加 --apply）")
        return 0

    if not report.findings:
        print("\n没有要清的东西。")
        return 0

    print("\n开始清理（文件进回收站，可以捞回来）…")
    ok = 0
    failed = 0
    for item in report.findings:
        if not item.path.exists():
            continue
        # **送不进回收站就不删** —— 绝不静默真删
        if not _send_to_trash(item.path):
            failed += 1
            print(f"  没能送进回收站，跳过：{item.path}", file=sys.stderr)
            continue
        ok += 1
        print(f"  已移到回收站 {item.path}")

    print(f"\n清完：成功 {ok} 项，失败 {failed} 项。")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
