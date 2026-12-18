# -*- coding: utf-8 -*-
"""CI workflow 文件的静态检查。

**为什么要有这个**：2026-12-18 发 v0.2.18 时，`test` job（Windows + PowerShell）
里内联了 `python - <<'PY'` —— 那是 bash 的 heredoc 语法，PowerShell 直接报
「ParserError: Missing file specification after redirection operator」，
三个 Python 版本的 job 全红，而本地（Git Bash）跑得好好的。

这类问题只有 CI 才暴露，所以要在提交前就挡住。

**不用 PyYAML**：CI 的 `test` job 只装 `[dev]` 依赖（pytest + piexif），
PyYAML 不在里面 —— 2026-12-18 第一次写这个文件时就因此报
`ModuleNotFoundError: No module named 'yaml'`。这里用标准库做文本级检查，
不引入新依赖（与项目「标准库优先」的约定一致）。
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
CI = WORKFLOWS / "ci.yml"


def _text() -> str:
    return CI.read_text(encoding="utf-8")


def _job_blocks() -> list[tuple[str, str]]:
    """按 job 切分文本，返回 [(job 名, job 体), ...]。

    只做文本级切分，不解析 YAML —— 目的只是「找出某个 job 里的 run 脚本」。
    """
    text = _text()
    # job 名与 runs-on 之间的部分就是 job 体
    parts = re.split(r"\n  (?=\S)", text)
    out = []
    for part in parts:
        m = re.match(r"([\w\-]+):", part)
        if not m:
            continue
        name = m.group(1)
        if "runs-on" in part:
            out.append((name, part))
    return out


def _strip_comments(text: str) -> str:
    """去掉 YAML 注释行与行内注释。

    必须剥注释再检查：workflow 里写着「`python - <<'PY'` 是 bash 的 heredoc」
    这种**说明性文字**，本身不是真实用法 —— 不剥会把注释当成违规。
    """
    out = []
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("#"):
            continue
        # 行内注释：# 前不在引号里就算注释（workflow 里不会在引号内写 # 号）
        hash_pos = line.find(" #")
        if hash_pos != -1:
            line = line[:hash_pos]
        out.append(line)
    return "\n".join(out)


def _runs_of(job_body: str) -> list[tuple[str, str]]:
    """返回 [(step 名, run 脚本文本), ...]。"""
    out = []
    job_body = _strip_comments(job_body)
    # step 头：- name: xxx
    for m in re.finditer(
        r"- name:\s*(.+?)\n((?:\s+(?:run|uses|with|shell|env|if):.*\n|\s+.*\n)*)",
        job_body,
    ):
        name = m.group(1).strip().strip('"')
        body = m.group(2) or ""
        run = re.search(r"\n\s+run:\s*\|\n((?:\s+.*\n)+)", body)
        if run:
            out.append((name, run.group(1)))
        else:
            run_inline = re.search(r"\n\s+run:\s*(.+)", body)
            if run_inline:
                out.append((name, run_inline.group(1)))
    return out


def test_no_bash_heredoc_in_windows_jobs():
    """Windows runner 的 job 里不许出现 `python - <<'PY'`（PowerShell 不支持）。

    2026-12-18 实测：v0.2.18 第一次推送时三个 Python 版本全红在这上面。
    要在 Windows job 里跑多行 Python，请写成独立 .py 脚本再调用。
    """
    checked = 0
    for name, body in _job_blocks():
        if "windows" not in body:
            continue
        for step_name, script in _runs_of(body):
            assert not re.search(r"python\s+-\s*<<", script), (
                f"job「{name}」的步骤「{step_name}」里用了 bash heredoc "
                "(python - <<'PY')，但这个 job 跑在 Windows + PowerShell 上，"
                "会报 ParserError。写成独立 .py 脚本再调用。"
            )
            checked += 1
    assert checked, "没解析到任何 Windows job 的 run 步骤 —— 解析逻辑坏了，测试会假通过"


def test_behavior_guard_runs_in_ci():
    """CI 必须跑行为基线 —— 既有功能冻结靠它守住。"""
    text = _text()
    assert "行为基线" in text, "CI 里没有跑行为基线的步骤"
    assert "tools/behavior_guard.py" in text


def test_build_stamp_selfcheck_is_a_script_file():
    """指纹自检必须是独立脚本（Windows job 跑不了内联 heredoc）。"""
    script = ROOT / "tools" / "selfcheck_build_stamp.py"
    assert script.exists(), "缺少 tools/selfcheck_build_stamp.py"
    text = _text()
    assert "tools/selfcheck_build_stamp.py" in text
    # 剥掉注释再查 —— 注释里提到 heredoc 是正常的说明文字。
    # 注意只查 Windows job：ubuntu job（package）里用 heredoc 是合法的。
    for name, body in _job_blocks():
        if "windows" not in body:
            continue
        for step_name, run_script in _runs_of(body):
            assert "<<'PY'" not in run_script, (
                f"job「{name}」的步骤「{step_name}」里仍有内联 heredoc"
            )


def test_ci_does_not_require_optional_dependencies():
    """CI 的 test job 不能依赖 `[dev]` 之外的包。

    2026-12-18 实测：新写的测试用了 PyYAML，而 test job 只装 `[dev]`
    （pytest + piexif）→ 三个版本全红 `ModuleNotFoundError: No module named 'yaml'`。
    """
    dev = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    m = re.search(r"dev\s*=\s*\[(.*?)\]", dev, re.S)
    assert m, "找不到 dev 依赖定义"
    allowed = {pkg.strip().split(">")[0].split("=")[0].strip() for pkg in m.group(1).split(",") if pkg.strip()}
    for path in sorted((ROOT / "tests").glob("test_*.py")):
        text = path.read_text(encoding="utf-8")
        for mod in re.findall(r"^\s*(?:import|from)\s+(yaml|requests|numpy|scipy)\b", text, re.M):
            assert mod in allowed, (
                f"{path.name} 用了 {mod}，但它不在 dev 依赖里 —— "
                f"CI 的 test job 只装 [dev]（{sorted(allowed)}），会报 ModuleNotFoundError"
            )
