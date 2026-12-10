"""用 git commit-tree 逐个重建提交，清除历史里的本机路径。

**为什么不用 git filter-branch --msg-filter**：它的内容要经过 shell，
而提交信息里本来就有 ``%TEMP%`` 这种环境变量写法 ——
shell 的 printf 语义会把 ``%L`` / ``%f`` 当格式符。实测：
  - ``%LOCALAPPDATA%`` 里的 ``%L``  → 提交标题「0.2.11」变成「2026.11」
  - 标题里的 ``filevers/prodvers`` 变成「filedocs/ocsdvers」、
    ``fix(http)`` 变成「console(http)」
**任何把文本交给 shell 处理的方案都会破坏提交信息。**

**为什么不用 ``git mktree`` 重建 tree**：
  1. ``git ls-tree -r`` 给的是扁平列表，``git mktree`` 只接受一层条目 ——
     拿扁平列表喂它会得到结构错误的 tree（文件名后面还多出 ``\\r``）。
     正确做法是**临时索引 + git update-index** 改单个文件。
  2. ``core.autocrlf=true`` 时 ``hash-object`` 会做行尾转换，
     原本 LF 的文件被写成 CRLF，于是整个文件「每一行都变了」。

**为什么全程走字节通道**：Python 的文本模式会做 universal newlines
（``\\r\\n`` → ``\\n``），文本内容一旦经过它再写回，行尾就变了。
git 的对象是字节，字节进字节出才不会失真。

用法：
    python tools/rewrite_history.py <起点提交>          # 重建该提交及其后所有提交

**使用前提**（照做，否则会出事）：
1. **先在独立 worktree 里演练**：
   ``git worktree add --detach tmp/演练 <起点提交>`` →
   跑本脚本 → 校验（提交标题逐条对比、树哈希对比、
   ``git log -p <新历史> | grep -c <泄漏关键词>`` 应为 0）→
   确认无误再动主分支。
2. **发布要用 ``--force-with-lease``**，并先确认远端没有别人的新提交：
   ``git fetch origin && git log --oneline main..origin/main``。
3. **推送后删掉本地备份 tag** —— 它会让旧历史仍可达，
   ``git log -p --all`` 就还会扫到，``scan_secrets.py`` 会继续报错。
   （git 不会立刻 gc 旧对象，但只要没有 ref 指向它们就不可达。）
4. 已发布的 tag 需要一并重建（``git tag -f -a <tag> <新提交>``），
   否则 tag 仍指向含泄漏的旧历史。
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from rewrite_local_paths import rewrite  # noqa: E402

# 要改的文件 —— 历史里泄漏的就在这些文件里。
# 默认改打包脚本（4e42a9e 的泄漏在那儿）。
# 可以传多个：``python tools/rewrite_history.py <起点> <文件1> <文件2>``
DEFAULT_TARGETS = ("packaging/create_master_setup.py",)


def git_bytes(*args: str, input_bytes: bytes | None = None, env: dict | None = None) -> bytes:
    """跑一条 git 命令，返回**原始字节**。

    全程字节通道：文本模式会做 universal newlines（``\\r\\n`` → ``\\n``），
    行尾一旦被转换，git 对象就失真了。
    """
    proc = subprocess.run(
        ["git", *args],
        cwd=ROOT, capture_output=True, input=input_bytes, env=env,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} 失败：{proc.stderr.decode('utf-8', errors='replace')}"
        )
    return proc.stdout


def read_commit(sha: str) -> tuple[bytes, str, list[str]]:
    """取 (原始信息字节, tree, 父提交列表)。"""
    raw = git_bytes("cat-file", "commit", sha)
    head, _, message = raw.partition(b"\n\n")
    tree = ""
    parents: list[str] = []
    for line in head.split(b"\n"):
        if line.startswith(b"tree "):
            tree = line[5:].decode().strip()
        elif line.startswith(b"parent "):
            parents.append(line[7:].decode().strip())
    return message, tree, parents


def tree_with_fixed_files(
    tree: str, contents: dict[str, bytes], index_file: Path,
) -> str:
    """用临时索引把 tree 里的若干文件换成新内容，返回新 tree 的哈希。"""
    env = {**os.environ, "GIT_INDEX_FILE": str(index_file)}
    git_bytes("read-tree", tree, env=env)
    # --no-filters 必须加：core.autocrlf=true 时 hash-object 会做行尾转换，
    # 原本 LF 的文件被写成 CRLF，于是整个文件「每一行都变了」。
    for target, content in contents.items():
        blob = git_bytes(
            "hash-object", "-w", "--stdin", "--no-filters",
            input_bytes=content, env=env,
        ).strip().decode()
        git_bytes("update-index", "--cacheinfo", f"100644,{blob},{target}", env=env)
    return git_bytes("write-tree", env=env).strip().decode()


def main() -> int:
    start = sys.argv[1] if len(sys.argv) > 1 else ""
    if not start:
        print("用法：rewrite_history.py <起点提交> [要改的文件...]", file=sys.stderr)
        return 2
    targets = tuple(sys.argv[2:]) or DEFAULT_TARGETS

    rev_list = git_bytes("rev-list", "--reverse", f"{start}^..HEAD").decode().split()
    if not rev_list:
        print(f"没找到 {start} 之后的提交", file=sys.stderr)
        return 1

    remap: dict[str, str] = {}
    changed_files = 0
    changed_messages = 0

    with tempfile.TemporaryDirectory(prefix="pm_rewrite_") as tmp_dir:
        index_file = Path(tmp_dir) / "index"

        for sha in rev_list:
            message_bytes, tree, parents = read_commit(sha)
            message = message_bytes.decode("utf-8", errors="surrogateescape")
            new_message = rewrite(message)
            new_parents = [remap.get(p, p) for p in parents]

            new_tree = tree
            updates: dict[str, bytes] = {}
            for target in targets:
                # 文件可能在这个提交里还不存在（后面才加进来的）
                try:
                    content = git_bytes("show", f"{sha}:{target}")
                except RuntimeError:
                    continue
                fixed = rewrite(content.decode("utf-8", errors="surrogateescape"))
                fixed_bytes = fixed.encode("utf-8", errors="surrogateescape")
                if fixed_bytes != content:
                    updates[target] = fixed_bytes
                    changed_files += 1
            if updates:
                new_tree = tree_with_fixed_files(tree, updates, index_file)
            if new_message != message:
                changed_messages += 1

            args = ["commit-tree", new_tree]
            for p in new_parents:
                args += ["-p", p]
            args += ["-F", "-"]
            new_sha = git_bytes(
                *args,
                input_bytes=new_message.encode("utf-8", errors="surrogateescape"),
            ).strip().decode()
            remap[sha] = new_sha
            print(f"{sha[:8]} → {new_sha[:8]}  {new_message.splitlines()[0][:60]}")

    print(f"\n重建了 {len(rev_list)} 个提交")
    print(f"  文件内容被改：{changed_files} 个")
    print(f"  提交信息被改：{changed_messages} 个")
    print(f"新 HEAD：{remap[rev_list[-1]]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
