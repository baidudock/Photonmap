# -*- coding: utf-8 -*-
"""给打包产物打「源码指纹」，之后能精确回答：这个 exe 是哪版代码打的？

**为什么需要**：2026-12-18 用户报「浏览器里能打开，封装软件里打不开」。
排查发现他双击的 `dist/PhotonMap/PhotonMap.exe` 是**上一次打包的旧版本** ——
今天的修复根本没进去。这种「源码是新的、产物是旧的」没有任何自动检查能拦住，
于是同一个问题被反复复现好几轮。

现有的 `check_templates.py --check-head` 只比**模板**（前端 js/html/css），
而当天的修复全在 Python 代码里（`library.py` / `live.py`），模板一个字没变 →
检查全绿 → 用户拿到的还是旧版。

这里补上：**打包时把「所有会进包的源码」的哈希写进产物**（`build_stamp.json`），
产物旁边还有一份（`dist/PhotonMap/build_stamp.json`）。之后：
- `tools/check_dist_fresh.py` 直接读产物里的指纹，与当前源码比对 → 精确、不会误报；
- 不用再依赖「文件修改时间」这种靠不住的间接证据。

用法：
    python tools/write_build_stamp.py --dist-dir dist/PhotonMap   # 打包后调用
    python tools/write_build_stamp.py --check                     # 只检查，不写
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STAMP_NAME = "build_stamp.json"
# 会进包的源码：Python 包 + 模板
SOURCE_PATTERNS = ("photonmap/**/*.py", "photonmap/templates/**/*")


def _reconfigure_stdio() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


def _git(*args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.stdout.strip() if proc.returncode == 0 else ""


def source_fingerprint() -> dict:
    """当前源码的指纹：每个文件的 sha256 + 一个总的摘要。"""
    files: dict[str, str] = {}
    for pattern in SOURCE_PATTERNS:
        for path in sorted(ROOT.glob(pattern)):
            if not path.is_file():
                continue
            # spec 明确把 .md 排除在包外
            if path.suffix.lower() == ".md":
                continue
            rel = path.relative_to(ROOT).as_posix()
            files[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    blob = "\n".join(f"{k}:{v}" for k, v in sorted(files.items()))
    return {
        "files": files,
        "total": hashlib.sha256(blob.encode("utf-8")).hexdigest(),
        "count": len(files),
    }


def build_stamp(dist_dir: Path) -> dict:
    fp = source_fingerprint()
    return {
        "built_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "commit": _git("rev-parse", "HEAD"),
        "commit_short": _git("rev-parse", "--short", "HEAD"),
        "commit_subject": _git("log", "-1", "--format=%s"),
        "dirty": bool(_git("status", "--short")),
        "source_total": fp["total"],
        "source_count": fp["count"],
    }


def write_stamp(dist_dir: Path) -> Path:
    dist_dir.mkdir(parents=True, exist_ok=True)
    target = dist_dir / STAMP_NAME
    payload = build_stamp(dist_dir)
    target.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return target


def read_stamp(dist_dir: Path) -> dict | None:
    path = dist_dir / STAMP_NAME
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def compare(dist_dir: Path) -> list[str]:
    """对比产物指纹与当前源码，返回问题列表。"""
    issues: list[str] = []
    stamp = read_stamp(dist_dir)
    if stamp is None:
        issues.append(
            f"产物里没有 {STAMP_NAME} —— 这个包是旧流程打的（2026-12-18 之前），"
            "无法证明它对应哪版代码；重跑 .\\build_exe.ps1 即可带上指纹"
        )
        return issues

    current = source_fingerprint()
    if stamp.get("source_total") != current["total"]:
        changed = [
            name
            for name, digest in current["files"].items()
            if stamp.get("files", {}).get(name) != digest
        ] if stamp.get("files") else []
        detail = ("；与产物相比这些文件变了：" + ", ".join(changed[:8])) if changed else ""
        issues.append(
            f"产物是用另一版源码打的：指纹 {str(stamp.get('source_total'))[:12]} → "
            f"当前 {current['total'][:12]}{detail}"
        )
    if stamp.get("dirty"):
        issues.append(
            f"打包时工作区有未提交改动（提交 {stamp.get('commit_short')}）—— "
            "那个状态没被验证过，别把它当成安全点"
        )
    return issues


def main(argv: list[str] | None = None) -> int:
    _reconfigure_stdio()
    parser = argparse.ArgumentParser(description="打包产物源码指纹")
    parser.add_argument("--dist-dir", default=str(ROOT / "dist" / "PhotonMap"))
    parser.add_argument("--check", action="store_true", help="只检查，不写指纹")
    args = parser.parse_args(argv)

    dist_dir = Path(args.dist_dir)

    if args.check:
        issues = compare(dist_dir)
        if not issues:
            stamp = read_stamp(dist_dir)
            print(
                "产物指纹与当前源码一致："
                f"{stamp.get('source_count')} 个文件，"
                f"打包于 {stamp.get('built_at')}，提交 {stamp.get('commit_short')}"
            )
            return 0
        print("打包产物不是当前源码打的：", file=sys.stderr)
        for item in issues:
            print(f"  - {item}", file=sys.stderr)
        print("\n修复：重跑 .\\build_exe.ps1", file=sys.stderr)
        return 1

    target = write_stamp(dist_dir)
    payload = json.loads(target.read_text(encoding="utf-8"))
    print(f"已写入产物指纹：{target}")
    print(f"  打包时间：{payload['built_at']}")
    print(f"  对应提交：{payload['commit_short']} {payload['commit_subject']}")
    print(f"  源码指纹：{payload['source_total'][:16]}（{payload['source_count']} 个文件）")
    if payload["dirty"]:
        print("  ⚠ 打包时工作区有未提交改动 —— 这个产物没被验证过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
